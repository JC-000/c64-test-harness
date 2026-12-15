"""The tap observer's routine run on a 6502 interpreter, and its decoder.

The routine (``c64_test_harness.input_tap_observer.build_tap_observer``) is
executed by ``tests/cs8900a_sim.Cpu6502`` with a fake CIA2 timer pair and a
scripted CIA1 line.  The model is cycle-approximate: each opcode costs its
documented cycles (taken branches +1, no page-cross penalty), and a read
sees the timers as they stood when its instruction began.  So widths are
checked within a tolerance, not exactly.

Not modelled: VIC bad-line stolen cycles, the one-cycle cascade delay between
timer A's underflow and timer B's decrement, real CIA edge/IRQ behaviour.
Nothing here is evidence about the firmware: that is the live module's job.
"""
from __future__ import annotations

import pytest

from cs8900a_sim import Cpu6502, SimError

from c64_test_harness import input_tap_observer as obs
from c64_test_harness.backends.ultimate64_schema import TURBO_CONTROL_VALUES
from c64_test_harness.input_tap_observer import (
    OFF_ARM,
    OFF_COUNT,
    OFF_STATUS,
    OFF_TAPS,
    STATUS_ARMED,
    STATUS_DONE,
    STATUS_LINE_STUCK_LOW,
    STATUS_TIMEOUT_FIRST,
    STATUS_TIMEOUT_HELD,
    STATUS_TIMER_BUSY,
    build_tap_observer,
    decode_tap_result,
    keyboard_matrix_line,
    result_size,
    stamp_elapsed,
)

CODE = 0xC600
RES = 0xCC00

_CYCLES = {
    0x08: 3, 0x78: 2, 0xAD: 4, 0x0D: 4, 0x29: 2, 0xF0: 2, 0xD0: 2, 0xA2: 2,
    0x8E: 4, 0x28: 4, 0x60: 6, 0xA9: 2, 0x8D: 4, 0x48: 3, 0x68: 4, 0x38: 2,
    0xE9: 2, 0xAE: 4, 0xCD: 4, 0xAC: 4, 0xCC: 4, 0x8C: 4, 0x4C: 3, 0x9D: 5,
    0xEE: 6, 0x18: 2, 0x69: 2, 0xC9: 2,
}


class ObserverCpu(Cpu6502):
    """The simulator plus PHP/PLP/SEI/PHA/PLA, cycle counting, CIA1/CIA2."""

    def __init__(self, line_bit: int, port: int, *, low: list[tuple[int, int]],
                 counter_start: int = 0xFFFFFF, cra: int = 0, crb: int = 0,
                 low_from_start: bool = False) -> None:
        super().__init__(chip=None)  # type: ignore[arg-type]
        self.cycles = 0
        self.i = False
        self.line_bit = line_bit
        self.port = port
        self.low = low                    # [(fall_cycle, rise_cycle)], absolute
        self.low_from_start = low_from_start
        self.counter_start = counter_start
        self.t0: int | None = None
        self.t_started = 0                # cycle of the (first) timer start
        self.regs = {0xDD0E: cra, 0xDD0F: crb, 0xDC00: 0xFF, 0xDC02: 0x12,
                     0xDC03: 0x34}
        self.icr = 0
        self.icr_values: list[int] = []
        self.writes: list[tuple[int, int, int]] = []     # (cycle, addr, value)
        self.line_reads_with_i_clear = 0
        self.icr_reads: list[int] = []

    # -- the machine ----------------------------------------------------
    def _v(self) -> int:
        assert self.t0 is not None
        return (self.counter_start - (self.cycles - self.t0)) % (1 << 24)

    def _flag_underflows(self) -> None:
        """CIA2 sets an ICR flag when a running timer underflows.

        A underflows after ``counter_start & 0xFFFF`` + 1 cycles, B (the
        cascade) when the whole 24-bit counter wraps.
        """
        if self.t0 is None:
            return
        elapsed = self.cycles - self.t0
        if elapsed > (self.counter_start & 0xFFFF):
            self.icr |= 0x01
        if elapsed > self.counter_start:
            self.icr |= 0x02

    def _line_low(self) -> bool:
        if self.low_from_start and not self.low:
            return True
        return any(f <= self.cycles < r for f, r in self.low)

    def read(self, addr: int) -> int:
        addr &= 0xFFFF
        if addr in (0xDC00, 0xDC01):
            if not self.i:
                self.line_reads_with_i_clear += 1
            if addr == self.port:
                return 0xFF & ~(self.line_bit if self._line_low() else 0)
            return 0xFF
        if 0xDD04 <= addr <= 0xDD07:
            assert self.t0 is not None, "timer read before it was started"
            v = self._v()
            return {0xDD04: v & 0xFF, 0xDD05: (v >> 8) & 0xFF,
                    0xDD06: (v >> 16) & 0xFF, 0xDD07: 0xFF}[addr]
        if addr == 0xDD0D:
            self._flag_underflows()
            self.icr_reads.append(self.cycles)
            v, self.icr = self.icr, 0
            self.icr_values.append(v)
            return v
        if addr in self.regs:
            return self.regs[addr]
        return self.mem[addr]

    def write(self, addr: int, value: int) -> None:
        addr &= 0xFFFF
        value &= 0xFF
        self.writes.append((self.cycles, addr, value))
        if addr in (0xDD0E, 0xDD0F):
            self.regs[addr] = value & ~0x10
            if addr == 0xDD0E and value & 1 and self.t0 is None:
                self.t0 = self.t_started = self.cycles
            if addr == 0xDD0E and not value & 1:
                self.t0 = None
            return
        if addr in (0xDC00, 0xDC02, 0xDC03):
            self.regs[addr] = value
            return
        self.mem[addr] = value

    def begin(self, addr: int) -> None:
        self.pc = addr
        self._push(0xFF)
        self._push(0xFE)

    @property
    def finished(self) -> bool:
        return self.pc == 0xFFFF

    def advance(self, cycles: int) -> None:
        target = self.cycles + cycles
        while not self.finished and self.cycles < target:
            self.step()

    def step(self) -> None:
        op = self.mem[self.pc]
        pc0 = self.pc
        if op == 0x08:                     # PHP
            self._fetch()
            self._push(0x30 | (0x04 if self.i else 0))
        elif op == 0x78:                   # SEI
            self._fetch()
            self.i = True
        elif op == 0x28:                   # PLP
            self._fetch()
            self.i = bool(self._pop() & 0x04)
        elif op == 0x48:                   # PHA
            self._fetch()
            self._push(self.a)
        elif op == 0x68:                   # PLA
            self._fetch()
            self.a = self._nz(self._pop())
        else:
            super().step()
        cost = _CYCLES[op]
        if op in (0xF0, 0xD0) and self.pc != (pc0 + 2) & 0xFFFF:
            cost += 1
        self.cycles += cost
        self._flag_underflows()


def run(taps: int, low: list[tuple[int, int]], *, mask: int = 0x10,
        port: int = 0xDC00, units: int = 15, ddra: int | None = 0,
        ddrb: int | None = 0, select: int | None = None,
        counter_start: int = 0xFFFFFF, cra: int = 0, crb: int = 0,
        low_from_start: bool = False, max_steps: int = 3_000_000,
        ) -> tuple[ObserverCpu, bytes]:
    cpu = ObserverCpu(mask, port, low=low, counter_start=counter_start,
                      cra=cra, crb=crb, low_from_start=low_from_start)
    code = build_tap_observer(CODE, RES, taps=taps, mask=mask, port=port,
                              ddra=ddra, ddrb=ddrb, select=select,
                              timeout_units=units)
    cpu.load(CODE, code)
    cpu.jsr(CODE, max_steps=max_steps)
    return cpu, bytes(cpu.mem[RES:RES + result_size(taps)])


# Tolerance on a width or a gap: two edges, each seen up to 19 cycles late.
TOL = 40


# --------------------------------------------------------------- the routine
def test_three_taps_are_measured_and_everything_is_put_back() -> None:
    start = 3000
    low = [(start, start + 20000),
           (start + 50000, start + 51000),
           (start + 56000, start + 126000)]
    cpu, block = run(3, low)
    o = decode_tap_result(block, clock_hz=obs.CLOCK_HZ_PAL)
    assert o.status == STATUS_DONE and o.complete
    assert [t.width_cycles for t in o.taps] == pytest.approx([20000, 1000, 70000], abs=TOL)
    assert [t.gap_cycles for t in o.taps[1:]] == pytest.approx([30000, 5000], abs=TOL)
    assert o.taps[0].gap_cycles is None
    assert o.arm_to_first_edge_cycles == pytest.approx(start - cpu.t_started, abs=400)
    # put back: timers stopped, direction registers as found, I flag as found,
    # stack balanced, ICR flags acknowledged, and no write to $DC00 (no select)
    assert cpu.regs[0xDD0E] == 0 and cpu.regs[0xDD0F] == 0
    assert (cpu.regs[0xDC02], cpu.regs[0xDC03]) == (0x12, 0x34)
    assert cpu.i is False and cpu.sp == 0xFF
    # the timers had underflowed (flags pending) and the ICR read cleared them,
    # as the very last CIA2 access, so none is set again once the timers stop
    assert cpu.icr_values[-1] != 0
    assert cpu.icr == 0
    last_cia2_write = max(c for c, a, _ in cpu.writes if 0xDD00 <= a <= 0xDDFF)
    assert cpu.icr_reads[-1] > last_cia2_write
    assert not [w for w in cpu.writes if w[1] == 0xDC00]
    assert cpu.line_reads_with_i_clear == 0


def test_the_status_byte_is_the_last_write_and_armed_comes_before_the_first_edge() -> None:
    cpu, block = run(2, [(4000, 4500), (9000, 9300)])
    block_writes = [w for w in cpu.writes if RES <= w[1] < RES + 256]
    last = block_writes[-1]
    assert (last[1], last[2]) == (RES + OFF_STATUS, STATUS_DONE)
    armed = [w for w in block_writes if w[1] == RES + OFF_STATUS and w[2] == STATUS_ARMED]
    assert len(armed) == 1 and armed[0][0] < 4000
    # the finishing status is written after the CIA registers were put back
    cia = [w for w in cpu.writes if 0xDC00 <= w[1] <= 0xDD0F]
    assert cia[-1][0] < last[0]
    assert cpu.icr_reads and cpu.icr_reads[-1] < last[0]


def test_timers_are_set_up_as_a_cascade_on_the_system_clock() -> None:
    """B counts A's underflows (CRB bits 6-5 = 10), A counts system cycles."""
    cpu, _ = run(1, [(4000, 4500)])
    cra = [w for w in cpu.writes if w[1] == 0xDD0E]
    crb = [w for w in cpu.writes if w[1] == 0xDD0F]
    start_b = [w for w in crb if w[2] & 1][0]
    start_a = [w for w in cra if w[2] & 1][0]
    assert start_b[2] & 0x60 == 0x40            # TA underflow input
    assert start_a[2] & 0x60 == 0x00            # system clock input
    assert start_a[2] & 0x08 == 0               # continuous, not one-shot
    assert start_b[0] < start_a[0]              # B runs before A can underflow
    latches = {w[1]: w[2] for w in cpu.writes if 0xDD04 <= w[1] <= 0xDD07}
    assert latches == {0xDD04: 0xFF, 0xDD05: 0xFF, 0xDD06: 0xFF, 0xDD07: 0xFF}


def test_counter_wrap_between_and_inside_taps() -> None:
    """The 24-bit counter wraps (B and A both) while a tap is measured."""
    cpu, block = run(2, [(3000, 3000 + 70000), (3000 + 140000, 3000 + 140300)],
                     counter_start=0x00FF00)
    o = decode_tap_result(block, clock_hz=obs.CLOCK_HZ_PAL)
    assert o.status == STATUS_DONE
    assert [t.width_cycles for t in o.taps] == pytest.approx([70000, 300], abs=TOL)
    assert o.taps[1].gap_cycles == pytest.approx(70000, abs=TOL)


def test_a_wrap_of_the_low_counter_byte_between_two_reads_does_not_tear_a_stamp() -> None:
    """Sweep the edge across an A-high boundary: every width stays right."""
    for shift in range(0, 160, 3):
        edge = 3000 + shift
        _, block = run(1, [(edge, edge + 600)], counter_start=0x0100 + 3000)
        o = decode_tap_result(block, clock_hz=obs.CLOCK_HZ_PAL)
        assert o.taps[0].width_cycles == pytest.approx(600, abs=TOL), shift


def test_no_press_ends_in_a_timeout_after_the_requested_units() -> None:
    cpu, block = run(2, [], units=2)
    o = decode_tap_result(block, clock_hz=obs.CLOCK_HZ_PAL)
    assert (o.status, len(o.taps)) == (STATUS_TIMEOUT_FIRST, 0)
    waited = cpu.cycles - cpu.t_started
    assert 65536 <= waited <= 2 * 65536 + 400
    assert cpu.regs[0xDD0E] == 0 and cpu.i is False


def test_a_press_that_is_never_released_is_a_held_timeout() -> None:
    _, block = run(2, [(3000, 10_000_000)], units=1)
    o = decode_tap_result(block, clock_hz=obs.CLOCK_HZ_PAL)
    assert o.status == STATUS_TIMEOUT_HELD and o.held_at_timeout
    assert len(o.taps) == 0


def test_a_complete_tap_before_a_held_one_is_kept() -> None:
    _, block = run(3, [(3000, 4000), (9000, 10_000_000)], units=1)
    o = decode_tap_result(block, clock_hz=obs.CLOCK_HZ_PAL)
    assert o.status == STATUS_TIMEOUT_HELD and len(o.taps) == 1
    assert o.taps[0].width_cycles == pytest.approx(1000, abs=TOL)


def test_a_line_already_low_is_reported_and_never_armed() -> None:
    cpu, block = run(1, [], low_from_start=True, units=1)
    assert block[OFF_STATUS] == STATUS_LINE_STUCK_LOW
    assert not [w for w in cpu.writes if w[1] == RES and w[2] == STATUS_ARMED]
    assert cpu.regs[0xDD0E] == 0


def test_a_running_cia2_timer_is_left_alone() -> None:
    cpu, block = run(1, [(4000, 4500)], cra=0x01)
    assert block[OFF_STATUS] == STATUS_TIMER_BUSY
    assert [w for w in cpu.writes if 0xDC00 <= w[1] <= 0xDD0F] == []
    assert cpu.regs[0xDD0E] == 0x01 and cpu.i is False and cpu.sp == 0xFF


def test_a_running_timer_b_alone_is_left_alone() -> None:
    """CRB start bit set, CRA stopped: still refused, nothing touched."""
    cpu, block = run(1, [(4000, 4500)], crb=0x41)
    assert block[OFF_STATUS] == STATUS_TIMER_BUSY
    assert [w for w in cpu.writes if 0xDC00 <= w[1] <= 0xDD0F] == []
    assert cpu.regs[0xDD0F] == 0x41 and cpu.i is False and cpu.sp == 0xFF


def test_keyboard_mode_selects_a_column_and_restores_dc00() -> None:
    line = keyboard_matrix_line("a")
    cpu, block = run(1, [(4000, 7000)], mask=line["mask"], port=line["port"],
                     ddra=line["ddra"], ddrb=line["ddrb"], select=line["select"])
    o = decode_tap_result(block, clock_hz=obs.CLOCK_HZ_PAL)
    assert o.taps[0].width_cycles == pytest.approx(3000, abs=TOL)
    dc00 = [w[2] for w in cpu.writes if w[1] == 0xDC00]
    assert dc00 == [line["select"], 0xFF]          # the select, then put back
    assert (cpu.regs[0xDC02], cpu.regs[0xDC03]) == (0x12, 0x34)


def test_the_mask_picks_the_bit() -> None:
    """A different bit of the same port moving does not register as the tap."""
    cpu = ObserverCpu(0x01, 0xDC00, low=[(4000, 4600)])
    cpu.load(CODE, build_tap_observer(CODE, RES, taps=1, mask=0x10, timeout_units=1))
    cpu.jsr(CODE)
    assert cpu.mem[RES + OFF_STATUS] == STATUS_TIMEOUT_FIRST


def test_the_routine_uses_no_zero_page() -> None:
    cpu, _ = run(1, [(4000, 4500)])
    zp = [w for w in cpu.writes if w[1] < 0x100]
    assert zp == []


@pytest.mark.parametrize("kwargs", [
    {"taps": 0}, {"taps": 41}, {"taps": True}, {"mask": 0}, {"mask": 256},
    {"port": 0xDD00}, {"timeout_units": 0}, {"timeout_units": 251},
    {"select": 256}, {"ddra": -1},
])
def test_builder_refuses_bad_arguments(kwargs) -> None:
    args = {"taps": 1, "mask": 0x10}
    args.update(kwargs)
    with pytest.raises(ValueError):
        build_tap_observer(CODE, RES, **args)


def test_builder_refuses_a_flag_for_an_address_and_a_block_past_ffff() -> None:
    with pytest.raises(ValueError):
        build_tap_observer(True, RES, taps=1, mask=1)
    with pytest.raises(ValueError):
        build_tap_observer(CODE, 0xFFF0, taps=1, mask=1)


def _code_len(taps: int = 1, **kw) -> int:
    return len(build_tap_observer(0x0200, 0x8000, taps=taps, mask=0x10, **kw))


def test_builder_refuses_overlapping_code_and_result_at_both_ends() -> None:
    n = _code_len()
    size = result_size(1)
    ok = [(0x4000, 0x4000 + n),                  # result right after the code
          (0x4000 + size, 0x4000)]               # code right after the result
    for code_a, res in ok:
        assert len(build_tap_observer(code_a, res, taps=1, mask=0x10)) == n
    bad = [(0x4000, 0x4000 + n - 1),             # result's first byte = code's last
           (0x4000, 0x4000),                     # same start
           (0x4000 + size - 1, 0x4000),          # code's first byte = result's last
           (0x4000, 0x4000 + n // 2)]                  # result starts inside the code
    for code_a, res in bad:
        with pytest.raises(ValueError, match="overlaps"):
            build_tap_observer(code_a, res, taps=1, mask=0x10)


def test_builder_refuses_the_default_placement_that_put_code_over_the_result() -> None:
    # code at $CAC2 is 0x19x bytes long, so a result at $CB00 sat inside it
    with pytest.raises(ValueError, match="overlaps"):
        build_tap_observer(0xCAC2, 0xCB00, taps=1, mask=0x10)


def test_builder_refuses_code_running_past_ffff() -> None:
    with pytest.raises(ValueError):
        build_tap_observer(0xFFF0, 0x4000, taps=1, mask=0x10)


# ------------------------------------------------------------------- decoder
def _block(status: int, stamps: list[tuple[int, int]], arm: int = 0xFFFFFF,
           size_taps: int | None = None) -> bytes:
    n = len(stamps)
    b = bytearray(result_size(size_taps if size_taps is not None else max(n, 1)))
    b[OFF_STATUS] = status
    b[OFF_COUNT] = n
    b[OFF_ARM:OFF_ARM + 3] = arm.to_bytes(3, "little")
    for i, (fall, rise) in enumerate(stamps):
        b[OFF_TAPS + 6 * i:OFF_TAPS + 6 * i + 3] = fall.to_bytes(3, "little")
        b[OFF_TAPS + 6 * i + 3:OFF_TAPS + 6 * i + 6] = rise.to_bytes(3, "little")
    return bytes(b)


def test_decode_widths_gaps_and_milliseconds() -> None:
    # a down counter: later stamps are smaller
    blk = _block(STATUS_DONE, [(0xFFF000, 0xFFE000), (0xFFD000, 0xFFC000)],
                 arm=0xFFFF00)
    o = decode_tap_result(blk, clock_hz=1_000_000)
    assert [t.width_cycles for t in o.taps] == [0x1000, 0x1000]
    assert o.taps[1].gap_cycles == 0x1000
    assert o.taps[0].width_ms == pytest.approx(4.096)
    assert o.arm_to_first_edge_cycles == 0xFFFF00 - 0xFFF000
    assert o.width_summary() == {"min": 4.096, "median": 4.096, "max": 4.096}


def test_decode_takes_a_wrap_of_the_24_bit_counter() -> None:
    blk = _block(STATUS_DONE, [(0x000100, 0xFFFF00)])
    o = decode_tap_result(blk, clock_hz=obs.CLOCK_HZ_NTSC)
    assert o.taps[0].width_cycles == 0x200
    assert stamp_elapsed(0x10, 0xFFFFF0) == 0x20


def test_decode_clock_changes_the_milliseconds_only() -> None:
    blk = _block(STATUS_DONE, [(0x5000, 0x1000)])
    pal = decode_tap_result(blk, clock_hz=obs.CLOCK_HZ_PAL)
    ntsc = decode_tap_result(blk, clock_hz=obs.CLOCK_HZ_NTSC)
    assert pal.taps[0].width_cycles == ntsc.taps[0].width_cycles == 0x4000
    assert pal.taps[0].width_ms > ntsc.taps[0].width_ms


def test_decode_a_timeout_status_keeps_the_complete_taps() -> None:
    o = decode_tap_result(_block(STATUS_TIMEOUT_HELD, [(0x5000, 0x4000)]), clock_hz=1)
    assert o.held_at_timeout and not o.complete and len(o.taps) == 1


def test_decode_with_no_taps() -> None:
    o = decode_tap_result(_block(STATUS_TIMEOUT_FIRST, []), clock_hz=1)
    assert o.taps == () and o.arm_to_first_edge_cycles is None
    assert o.width_summary() == {}


def test_decode_refuses_a_short_block_a_lying_count_and_bad_input() -> None:
    with pytest.raises(ValueError):
        decode_tap_result(b"\x00" * 5, clock_hz=1)
    blk = bytearray(_block(STATUS_DONE, [(2, 1)]))
    blk[OFF_COUNT] = 9                       # claims more than the block holds
    with pytest.raises(ValueError):
        decode_tap_result(bytes(blk), clock_hz=1)
    bad = bytearray(_block(STATUS_DONE, []))
    bad[OFF_STATUS] = 0x77
    with pytest.raises(ValueError):
        decode_tap_result(bytes(bad), clock_hz=1)
    with pytest.raises(ValueError):
        decode_tap_result(_block(STATUS_DONE, []), clock_hz=0)


def test_keyboard_matrix_line() -> None:
    assert keyboard_matrix_line("a") == {
        "port": 0xDC01, "mask": 0x04, "select": 0xFD, "ddra": 0xFF, "ddrb": 0x00}
    assert keyboard_matrix_line("inst_del")["select"] == 0xFE
    assert keyboard_matrix_line("run_stop") == {
        "port": 0xDC01, "mask": 0x80, "select": 0x7F, "ddra": 0xFF, "ddrb": 0x00}
    with pytest.raises(ValueError):
        keyboard_matrix_line("restore")
    with pytest.raises(ValueError):
        keyboard_matrix_line("nonsense")


def test_the_simulator_refuses_an_opcode_the_routine_may_not_use() -> None:
    """A guard on the test rig: an unmodelled opcode must fail loudly."""
    cpu = ObserverCpu(0x10, 0xDC00, low=[])
    cpu.load(CODE, bytes([0x0A + 0xF0]))   # 0xFA: not modelled
    with pytest.raises((SimError, KeyError)):
        cpu.jsr(CODE, max_steps=10)


# ------------------------------------------------------------ the host helper
class SimTarget:
    """A transport over the simulated machine: it only runs while read."""

    halts_cpu_on_access = False

    def __init__(self, cpu: ObserverCpu) -> None:
        self.cpu = cpu
        self.events: list[str] = []
        self.started: tuple[bytes, int] | None = None
        self.client = None
        self.host_writes: list[tuple[int, int]] = []     # (addr, length)

    def write_memory(self, addr: int, data) -> None:
        self.host_writes.append((addr, len(data)))
        self.cpu.mem[addr:addr + len(data)] = bytes(data)

    def read_memory(self, addr: int, length: int) -> bytes:
        self.events.append("read")
        self.cpu.advance(200_000)            # time passes while the host reads
        return bytes(self.cpu.mem[addr:addr + length])

    def resume(self) -> None:
        pass

    def start(self, prg: bytes, sys_addr: int) -> None:
        self.started = (prg, sys_addr)
        self.cpu.load(prg[0] | (prg[1] << 8), prg[2:])
        self.cpu.begin(sys_addr)


def test_observe_taps_arms_first_reads_nothing_while_tapping_and_decodes() -> None:
    cpu = ObserverCpu(0x10, 0xDC00, low=[])
    target = SimTarget(cpu)

    def send(i: int) -> None:
        target.events.append(f"tap{i}")
        t = cpu.cycles + 20_000 + i * 60_000
        cpu.low.append((t, t + 15_000 + i * 1000))

    m = obs.observe_taps(
        target, send, taps=3, mask=0x10, clock_hz=obs.CLOCK_HZ_PAL,
        spacing=0.0, quiet=0.0, start=target.start,
    )
    o = m.observation
    assert o.complete
    assert [t.width_cycles for t in o.taps] == pytest.approx([15000, 16000, 17000], abs=TOL)
    first, last = target.events.index("tap0"), target.events.index("tap2")
    assert "read" not in target.events[first:last + 1]       # silent while tapping
    assert "read" in target.events[:first]                   # but armed first
    assert len(m.request_seconds) == 3
    lead_ms = m.armed_seen_to_first_request_seconds * 1000
    assert m.first_request_to_edge_upper_bound_ms == pytest.approx(
        o.arm_to_first_edge_ms - lead_ms)
    assert m.first_request_to_edge_upper_bound_ms > 0
    prg, sys_addr = target.started
    assert prg[:2] == bytes((sys_addr & 0xFF, sys_addr >> 8))


def test_observe_taps_reports_a_refused_start() -> None:
    cpu = ObserverCpu(0x10, 0xDC00, low=[], cra=0x01)        # a timer is running
    target = SimTarget(cpu)
    with pytest.raises(RuntimeError, match="busy"):
        obs.observe_taps(target, lambda i: None, taps=1, mask=0x10,
                         clock_hz=obs.CLOCK_HZ_PAL, spacing=0.0, quiet=0.0,
                         start=target.start)


def test_observe_taps_places_code_and_result_clear_of_harness_scratch() -> None:
    from c64_test_harness.memory_policy import HARNESS_SCRATCH
    cpu = ObserverCpu(0x10, 0xDC00, low=[])
    target = SimTarget(cpu)

    def send(i: int) -> None:
        cpu.low.append((cpu.cycles + 5000, cpu.cycles + 9000))

    obs.observe_taps(target, send, taps=1, mask=0x10, clock_hz=1,
                     spacing=0.0, quiet=0.0, start=target.start)
    prg, sys_addr = target.started
    res = [w for w in cpu.writes if w[2] == 0][0][1]       # the first block write
    spans = [(sys_addr, sys_addr + len(prg) - 2), (res, res + result_size(1))]
    for a, b in spans:
        for r in HARNESS_SCRATCH:
            if not r.transient:
                assert b <= r.start or a >= r.end, (hex(a), r.span)


def test_observe_taps_clears_the_result_block_before_it_starts_the_routine() -> None:
    """A stale armed byte from an earlier run must not read as this run's."""
    cpu = ObserverCpu(0x10, 0xDC00, low=[])
    cpu.mem[0xC000:0xD000] = b"\x01" * 0x1000
    target = SimTarget(cpu)
    seen: list[int] = []

    def start(prg: bytes, sys_addr: int) -> None:
        # every byte of the block the helper chose is zero at this moment
        blk = [i for i in range(0xC000, 0xD000) if cpu.mem[i] == 0]
        seen.append(len(blk))
        target.start(prg, sys_addr)

    def send(i: int) -> None:
        cpu.low.append((cpu.cycles + 5000, cpu.cycles + 9000))

    obs.observe_taps(target, send, taps=1, mask=0x10, clock_hz=1,
                     spacing=0.0, quiet=0.0, start=start)
    assert seen[0] == result_size(1)


def _run_observe(target_cpu_low=None, **kw):
    cpu = ObserverCpu(0x10, 0xDC00, low=[])
    target = SimTarget(cpu)

    def send(i: int) -> None:
        cpu.low.append((cpu.cycles + 5000, cpu.cycles + 9000))

    args = dict(taps=1, mask=0x10, clock_hz=1, spacing=0.0, quiet=0.0,
                start=target.start)
    args.update(kw)
    m = obs.observe_taps(target, send, **args)
    return cpu, target, m


def test_observe_taps_allocates_exactly_the_routines_length(monkeypatch) -> None:
    from c64_test_harness.memory_arbiter import MemoryArbiter
    sizes: list[int] = []
    real = MemoryArbiter.alloc

    def spy(self, size, **kw):
        sizes.append(size)
        return real(self, size, **kw)

    monkeypatch.setattr(MemoryArbiter, "alloc", spy)
    _, target, _ = _run_observe(taps=3, mask=0x10)
    prg, _ = target.started
    assert sorted(sizes) == sorted([len(prg) - 2, result_size(3)])


def test_observe_taps_reserves_an_explicit_result_before_placing_the_code() -> None:
    # a result block where the default code would start ($CAC2)
    cpu, target, _ = _run_observe(result_addr=0xCAC2)
    prg, sys_addr = target.started
    code_end = sys_addr + len(prg) - 2
    res_end = 0xCAC2 + result_size(1)
    assert code_end <= 0xCAC2 or sys_addr >= res_end, (hex(sys_addr), hex(code_end))


def test_observe_taps_reserves_an_explicit_code_before_placing_the_result() -> None:
    cpu, target, _ = _run_observe(code_addr=0xCAC2)
    prg, sys_addr = target.started
    assert sys_addr == 0xCAC2
    res = [w for w in cpu.writes if w[2] == 0 and w[1] != 0xDD0D][0][1]
    code_end = 0xCAC2 + len(prg) - 2
    assert res >= code_end or res + result_size(1) <= 0xCAC2, hex(res)


@pytest.mark.parametrize("kw", [
    {"result_addr": 0xCB00, "code_addr": 0xCAC2},   # result inside the code
    {"code_addr": 0xCC00, "result_addr": 0xCC00},   # same place
    {"result_addr": 0xC100},                        # UCI stub scratch
    {"code_addr": 0xC100},
    {"code_addr": 0x0100},                          # stack page
])
def test_observe_taps_refuses_an_explicit_placement_that_overlaps(kw) -> None:
    cpu = ObserverCpu(0x10, 0xDC00, low=[])
    target = SimTarget(cpu)
    with pytest.raises(ValueError):
        obs.observe_taps(target, lambda i: None, taps=1, mask=0x10, clock_hz=1,
                         spacing=0.0, quiet=0.0, start=target.start, **kw)
    assert target.started is None and target.host_writes == []


def test_observe_taps_refuses_a_block_whose_last_byte_is_in_the_scratch() -> None:
    """The scratch edge, at both blocks: one byte short of it is fine."""
    cpu = ObserverCpu(0x10, 0xDC00, low=[])
    target = SimTarget(cpu)
    n = _code_len()
    size = result_size(1)
    for kw in ({"code_addr": 0xC000 - n + 1}, {"result_addr": 0xC000 - size + 1}):
        with pytest.raises(ValueError):
            obs.observe_taps(target, lambda i: None, taps=1, mask=0x10, clock_hz=1,
                             spacing=0.0, quiet=0.0, start=target.start, **kw)
    assert target.started is None and target.host_writes == []
    _run_observe(code_addr=0xC000 - n)
    _run_observe(result_addr=0xC000 - size)


def test_observe_taps_refuses_a_spacing_longer_than_the_observers_wait() -> None:
    cpu = ObserverCpu(0x10, 0xDC00, low=[])
    target = SimTarget(cpu)
    for spacing in (0.49, 0.6, 5.0):                 # 15 units ~ 0.96 s: limit 0.48
        with pytest.raises(ValueError, match="spacing"):
            obs.observe_taps(target, lambda i: None, taps=2, mask=0x10,
                             clock_hz=1, spacing=spacing, quiet=0.0,
                             start=target.start)
    with pytest.raises(ValueError, match="spacing"):
        obs.observe_taps(target, lambda i: None, taps=2, mask=0x10, clock_hz=1,
                         spacing=0.1, quiet=0.0, timeout_units=1,
                         start=target.start)
    assert target.started is None and target.host_writes == []
    # one tap has no spacing; and the limit is not applied below it
    _run_observe(taps=1, spacing=5.0)
    _run_observe(taps=2, spacing=0.0)


class _FakeClient:
    def __init__(self, turbo: str, speed: str = " 1") -> None:
        self.items = {"Turbo Control": turbo, "CPU Speed": speed}
        self.reads: list[tuple[str, str]] = []

    def get_config_value(self, category: str, item: str):
        self.reads.append((category, item))
        return self.items[item]


@pytest.mark.parametrize("turbo", [v for v in TURBO_CONTROL_VALUES if v != "Off"])
def test_observe_taps_refuses_with_turbo_on_before_touching_the_machine(turbo) -> None:
    cpu = ObserverCpu(0x10, 0xDC00, low=[])
    target = SimTarget(cpu)
    target.client = _FakeClient(turbo, " 16")
    with pytest.raises(obs.TapObserverTurboError, match="Turbo Control"):
        obs.observe_taps(target, lambda i: None, taps=1, mask=0x10,
                         spacing=0.0, quiet=0.0, start=target.start)
    assert target.started is None and target.events == []
    assert cpu.writes == [] and target.host_writes == []
    assert target.client.reads == [("U64 Specific Settings", "Turbo Control"),
                                   ("U64 Specific Settings", "CPU Speed")]


def test_observe_taps_runs_with_turbo_off_or_an_explicit_clock() -> None:
    cpu = ObserverCpu(0x10, 0xDC00, low=[])
    target = SimTarget(cpu)
    target.client = _FakeClient("Off")
    cpu.mem[0x02A6] = 0                                   # NTSC flag, read at the end

    def send(i: int) -> None:
        cpu.low.append((cpu.cycles + 5000, cpu.cycles + 9000))

    m = obs.observe_taps(target, send, taps=1, mask=0x10, spacing=0.0,
                         quiet=0.0, start=target.start)
    assert m.observation.clock_hz == obs.CLOCK_HZ_NTSC and m.observation.complete
    # an explicit rate is the caller's word: turbo is not even read
    cpu2 = ObserverCpu(0x10, 0xDC00, low=[])
    t2 = SimTarget(cpu2)
    t2.client = _FakeClient("Manual")
    cpu2.mem[0x02A6] = 0
    obs.observe_taps(t2, lambda i: cpu2.low.append((cpu2.cycles + 5000, cpu2.cycles + 9000)),
                     taps=1, mask=0x10, clock_hz=1_000_000, spacing=0.0, quiet=0.0,
                     start=t2.start)
    assert t2.client.reads == []


def test_a_negative_latency_bound_is_none_not_zero() -> None:
    cpu = ObserverCpu(0x10, 0xDC00, low=[])

    class Slow(SimTarget):
        def __init__(self, cpu):
            super().__init__(cpu)
            self.armed_reads = 0

        def read_memory(self, addr, length):
            out = super().read_memory(addr, length)
            if out[0:1] == bytes([STATUS_ARMED]) and length == 1:
                import time
                time.sleep(0.2)                     # the host is slow to send
            return out

    target = Slow(cpu)

    def send(i: int) -> None:
        cpu.low.append((cpu.cycles + 5000, cpu.cycles + 9000))

    # at 1 GHz the C64 saw the edge within a fraction of a millisecond
    m = obs.observe_taps(target, send, taps=1, mask=0x10, clock_hz=1_000_000_000,
                         spacing=0.0, quiet=0.0, start=target.start)
    assert m.armed_seen_to_first_request_seconds * 1000 > m.observation.arm_to_first_edge_ms
    assert m.first_request_to_edge_upper_bound_ms is None
    assert m.observation.arm_to_first_edge_ms is not None       # raw parts kept
