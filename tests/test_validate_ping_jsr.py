"""validate_ping.py drives its 6502 routines through ``execute.jsr`` (#597).

The script is Linux-only (tap networking) and is never run here. It is loaded
by path and its routine wrappers are driven against a fake machine that
behaves like one: memory stores writes, and a ``resume`` only produces the
routine's effects if the trampoline at $0334 is a ``JSR`` to the address the
routine was loaded at, with the routine's bytes present there. A wrapper that
calls the wrong address, skips the load, or reads its result before the call
therefore gets stale memory. No VICE, no device.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from c64_test_harness.transport import TimeoutError as TransportTimeout
from conftest import MockTransport

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate_ping.py"

# What the interrupted program held when the monitor halted it.
_PARKED = {"PC": 0xEA31, "A": 0x11, "X": 0x22, "Y": 0x33, "SP": 0xF4, "FL": 0x24}
# What the routine leaves behind after its RTS.
_AFTER = {"A": 0x99, "X": 0x88, "Y": 0x77, "SP": 0xF6, "FL": 0x03}

# rx_only's RX countdown (the "p" loop in _make_rx_only), PAL x64sc at 100 %
# (the script runs warp=False): counters $FD=$FF, $FE=$FF, $FF=$10 give
# 16 * 255 * 255 passes of LDA abs (4) + AND # (2) + BNE not taken (2) +
# DEC zp (5) + BNE taken (3) = 16 cycles = 16,646,400 cycles / 985,248 Hz.
_RX_COUNTDOWN_PAL_S = 16 * 255 * 255 * 16 / 985_248


@pytest.fixture(scope="module")
def vp():
    spec = importlib.util.spec_from_file_location("validate_ping_under_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    saved_path = list(sys.path)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = saved_path
    return mod


class FakeMachine(MockTransport):
    """A binary-monitor fake whose memory is real and whose resume is gated.

    ``resume`` runs the routine only if the trampoline and the routine are
    where ``jsr`` promises; ``effect(machine)`` then writes the routine's
    results into memory. ``routine_seconds`` is how long the routine runs;
    ``wait_for_stopped`` raises when the caller's budget is shorter.
    """

    def __init__(self, vp, effect=None, expect_routine=None,
                 hang=False, routine_seconds=0.0):
        super().__init__()
        self.vp = vp
        self.mem = bytearray(0x10000)
        self.regs = dict(_PARKED)
        self.log: list[tuple] = []
        self.hang = hang
        self.effect = effect
        self.expect_routine = expect_routine
        self.routine_seconds = routine_seconds
        self.ran = 0
        self.waits: list[float | None] = []
        self._cps: dict[int, int] = {}
        self._n = 0
        self._pending = False

    # -- memory -------------------------------------------------------------
    def write_memory(self, addr, data, *, override=None):
        self.written_memory.append((addr, list(data)))
        self.mem[addr:addr + len(data)] = bytes(data)

    def read_memory(self, addr, length):
        return bytes(self.mem[addr:addr + length])

    # -- registers / monitor ------------------------------------------------
    def read_registers(self):
        return dict(self.regs)

    def set_registers(self, regs):
        self.log.append(("set_registers", dict(regs)))
        self.regs.update(regs)

    def set_checkpoint(self, addr, **kw):
        self._n += 1
        self._cps[self._n] = addr
        return self._n

    def delete_checkpoint(self, n):
        self._cps.pop(n, None)

    def resume(self):
        self.log.append(("resume",))
        tramp = bytes(self.mem[0x0334:0x0339])
        target = tramp[1] | (tramp[2] << 8)
        assert tramp[0] == 0x20 and tramp[3:] == b"\xEA\xEA", f"bad trampoline {tramp.hex()}"
        assert self.regs["PC"] == 0x0334, "PC was not pointed at the trampoline"
        assert 0x0337 in self._cps.values(), "no checkpoint on the trampoline's NOP"
        assert target == self.vp.CODE, f"JSR ${target:04X}, routine is at ${self.vp.CODE:04X}"
        routine = self.expect_routine
        if routine is not None:
            assert bytes(self.mem[target:target + len(routine)]) == routine, \
                "routine bytes are not at the JSR target"
        else:
            assert any(self.mem[target:target + 16]), "nothing loaded at the JSR target"
        self.ran += 1
        if self.hang:
            self._pending = False
            return
        if self.effect:
            self.effect(self)
        self.regs.update(_AFTER)
        self.regs["PC"] = 0x0337
        self._pending = True

    def wait_for_stopped(self, timeout=None):
        self.waits.append(timeout)
        if self.hang or timeout is None or self.routine_seconds > timeout:
            raise TransportTimeout("No stopped event")
        return self.regs["PC"]

    def restores(self):
        return [c[1] for c in self.log
                if c[0] == "set_registers" and c[1].get("PC") != 0x0334]


def _pp_operands(m, routine_at):
    """(pp_addr, data) a pp_* routine loads, decoded from the stored bytes."""
    code = bytes(m.mem[routine_at:routine_at + 64])
    skip = len(m.vp._cp_enable())
    i = code.index(bytes([0x8D, 0x02, 0xDE]), skip)  # STA PPTR_LO
    addr = code[i - 1] | (code[i + 4] << 8)
    j = code.find(bytes([0x8D, 0x04, 0xDE]), skip)   # STA PPDATA_LO (writes only)
    data = None if j < 0 else code[j - 1] | (code[j + 4] << 8)
    return addr, data


def _chip_machine(vp, chip):
    def effect(m):
        addr, data = _pp_operands(m, vp.CODE)
        if data is not None:
            chip[addr] = data
        else:
            v = chip.get(addr, 0)
            m.mem[0xC081] = v & 0xFF
            m.mem[0xC082] = v >> 8
    m = FakeMachine(vp, effect=effect)
    m.mem[0xC081] = 0xEE  # stale
    m.mem[0xC082] = 0xEE
    return m


def _frame_machine(vp, routine, frame):
    def effect(m):
        if frame is None:
            m.mem[vp.RESULT] = 0xFF
            return
        n = len(frame)
        m.mem[vp.RESULT] = 0x01
        m.mem[vp.RX_META:vp.RX_META + 4] = bytes([0, 0, n & 0xFF, n >> 8])
        m.mem[vp.RX_BUF:vp.RX_BUF + n] = frame
    m = FakeMachine(vp, effect=effect, expect_routine=routine)
    m.mem[vp.RESULT] = 0x01          # stale "success" from an earlier run
    m.mem[vp.RX_BUF:vp.RX_BUF + 4] = b"\xDE\xAD\xBE\xEF"
    return m


# -- register restore --------------------------------------------------------

def _assert_parked_again(m):
    assert m.restores() == [{k: _PARKED[k] for k in ("PC", "SP", "FL", "A", "X", "Y")}]
    assert m.regs["PC"] == _PARKED["PC"] and m.regs["SP"] == _PARKED["SP"]


def test_pp_write_runs_its_routine_and_restores_parked_cpu(vp):
    chip = {}
    m = _chip_machine(vp, chip)
    vp.pp_write(m, 0x0104, 0x0D85)
    assert m.ran == 1
    assert chip == {0x0104: 0x0D85}
    _assert_parked_again(m)


def test_pp_read_returns_the_value_the_routine_produced(vp):
    chip = {0x0000: 0x630E}
    m = _chip_machine(vp, chip)
    assert vp.pp_read(m, 0x0000) == 0x630E   # stale $C081 holds $EEEE
    assert m.ran == 1
    _assert_parked_again(m)


def test_pp_read_asks_the_chip_for_the_register_requested(vp):
    chip = {0x0112: 0x1234, 0x0158: 0x5678}
    m = _chip_machine(vp, chip)
    assert vp.pp_read(m, 0x0158) == 0x5678


def test_tx_rx_runs_its_routine_and_returns_the_frame(vp):
    frame = bytes(range(1, 9))
    m = _frame_machine(vp, vp._make_tx_then_rx(8), frame)
    assert vp.tx_rx(m, b"\x07" * 8, timeout=7) == frame
    assert bytes(m.mem[vp.FRAME_BUF:vp.FRAME_BUF + 8]) == b"\x07" * 8
    _assert_parked_again(m)


def test_tx_rx_reports_no_frame_as_none(vp):
    m = _frame_machine(vp, vp._make_tx_then_rx(4), None)
    assert vp.tx_rx(m, b"\x00" * 4, timeout=7) is None
    assert m.ran == 1


def test_rx_only_runs_its_routine_and_returns_the_frame(vp):
    frame = bytes([9, 8, 7, 6, 5, 4])
    m = _frame_machine(vp, vp._make_rx_only(), frame)
    assert vp.rx_only(m, timeout=3) == frame
    _assert_parked_again(m)


def test_rx_only_reports_no_frame_as_none(vp):
    m = _frame_machine(vp, vp._make_rx_only(), None)
    assert vp.rx_only(m, timeout=3) is None
    assert len(m.restores()) == 1


# -- wait budgets ------------------------------------------------------------

@pytest.mark.parametrize("call, expected", [
    (lambda vp, m: vp.pp_write(m, 0x0104, 1), 10.0),
    (lambda vp, m: vp.pp_read(m, 0x0000), 10.0),
    (lambda vp, m: vp.tx_rx(m, b"\x00\x00", timeout=42), 42),
    (lambda vp, m: vp.rx_only(m, timeout=17), 17),
])
def test_wait_budget_is_what_the_old_helper_used(vp, call, expected):
    m = _chip_machine(vp, {})
    m.expect_routine = None
    m.effect = lambda mm: mm.mem.__setitem__(vp.RESULT, 0xFF)
    call(vp, m)
    # The old private helper defaulted to 10 s; execute.jsr defaults to 5 s.
    assert m.waits == [expected]


def test_timeout_surfaces_and_restores_nothing(vp):
    m = FakeMachine(vp, hang=True)
    with pytest.raises(TransportTimeout):
        vp.tx_rx(m, b"\x00\x00", timeout=1)
    assert m.ran == 1
    assert m.restores() == []
    assert m._cps == {}  # checkpoint still deleted


# -- rx_only's own countdown must finish before the host gives up -------------

def test_rx_only_default_budget_outlasts_the_routines_countdown(vp):
    """A quiet wire: the routine reports RESULT=$FF after ~16.9 s (PAL). The
    host must still be waiting, so the script sees ``None`` ("RX timeout"),
    not a TimeoutError traceback."""
    m = _frame_machine(vp, vp._make_rx_only(), None)
    m.routine_seconds = _RX_COUNTDOWN_PAL_S
    assert vp.rx_only(m) is None


def test_the_old_fifteen_second_budget_would_have_raised(vp):
    m = _frame_machine(vp, vp._make_rx_only(), None)
    m.routine_seconds = _RX_COUNTDOWN_PAL_S
    with pytest.raises(TransportTimeout):
        vp.rx_only(m, timeout=15)
