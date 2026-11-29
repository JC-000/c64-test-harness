"""``jsr()`` hands a loop it interrupted its own ``A``/``X``/``Y`` back.

Issue #556.  The binary monitor halts the 6510 wherever it happens to be,
and now and then that is the middle of a loop holding a live index.  A
``jsr()`` that puts ``PC`` back but leaves the called routine's ``X`` on
the machine makes ``STA table,X`` store through a foreign index when the
loop carries on.

The workload here is such a loop, and it checks itself.  It fills a
16-byte table with ``table[X] = X``, re-reads each byte it stored, and
keeps ``Y`` at a constant; any disagreement bumps a fail counter.  The
rest of the table's page is a guard pattern.  The routine ``jsr()`` calls
does nothing but leave ``A=$42``, ``X=$FF``, ``Y=$99`` -- so a loop that
resumes with those registers stores at ``table+$FF``, the last guard byte.

Two arms.  The first stops the CPU with a checkpoint on each instruction
of the loop body in turn, so every halt position is covered every run,
whatever the emulator's frame phase.  The second lets the monitor halt
the machine where it likes, IRQ handler included, a few hundred times.
"""

from __future__ import annotations

import time

import pytest

from c64_test_harness.execute import (
    delete_breakpoint,
    goto,
    jsr,
    load_code,
    set_breakpoint,
    wait_for_pc,
)
from c64_test_harness.screen import wait_for_text

pytestmark = pytest.mark.vice_live

#: The loop's 16-byte target range, and the page it sits in.
TABLE_ADDR = 0xC200
TABLE_LEN = 0x10
PAGE_LEN = 0x100
#: Pass counter (low, high) and fail counter, inside the page.
PASS_LO = 0xC2F0
PASS_HI = 0xC2F1
FAIL_ADDR = 0xC2F2
COUNTER_OFFSETS = (0xF0, 0xF1, 0xF2)
GUARD = 0xEE

LOOP_ADDR = 0xC900
CLOBBER_ADDR = 0xC980

#: Y's constant for the life of the loop.
LOOP_Y = 0xA5

LOOP = bytes([
    0xA0, LOOP_Y,        # C900  LDY #$A5
    0xA2, 0x00,          # C902  LDX #$00
    0x8A,                # C904  TXA                 <- body
    0x9D, 0x00, 0xC2,    # C905  STA $C200,X
    0xDD, 0x00, 0xC2,    # C908  CMP $C200,X
    0xD0, 0x14,          # C90B  BNE fail
    0xC0, LOOP_Y,        # C90D  CPY #$A5
    0xD0, 0x10,          # C90F  BNE fail
    0xE8,                # C911  INX
    0xE0, TABLE_LEN,     # C912  CPX #$10
    0xD0, 0xEE,          # C914  BNE body
    0xEE, 0xF0, 0xC2,    # C916  INC $C2F0
    0xD0, 0xE7,          # C919  BNE $C902
    0xEE, 0xF1, 0xC2,    # C91B  INC $C2F1
    0x4C, 0x02, 0xC9,    # C91E  JMP $C902
    0xEE, 0xF2, 0xC2,    # C921  fail: INC $C2F2
    0x4C, 0x00, 0xC9,    # C924  JMP $C900
])

#: Every instruction boundary of the loop body, by what sits there.
BODY_STOPS = {
    "TXA": 0xC904,
    "STA table,X": 0xC905,
    "CMP table,X": 0xC908,
    "BNE fail (after CMP)": 0xC90B,
    "CPY": 0xC90D,
    "BNE fail (after CPY)": 0xC90F,
    "INX": 0xC911,
    "CPX": 0xC912,
    "BNE body": 0xC914,
}
LOOP_LO = LOOP_ADDR
LOOP_HI = LOOP_ADDR + len(LOOP) - 1

#: LDA #$42; LDX #$FF; LDY #$99; RTS
CLOBBER = bytes([0xA9, 0x42, 0xA2, 0xFF, 0xA0, 0x99, 0x60])
CLOBBER_REGS = {"A": 0x42, "X": 0xFF, "Y": 0x99}

POST_RTS_LANDING = 0x0337
CPU_REGS = ("PC", "SP", "FL", "A", "X", "Y")


def _cpu(regs: dict[str, int]) -> dict[str, int]:
    return {k: regs[k] for k in CPU_REGS}


def _fresh_page() -> bytes:
    page = bytearray([GUARD]) * PAGE_LEN
    for off in COUNTER_OFFSETS:
        page[off] = 0
    return bytes(page)


def _start_loop(t) -> None:
    """Boot to READY, install the workload, and set it running."""
    t.resume()
    assert wait_for_text(t, "READY.", timeout=15.0, poll_interval=0.2,
                         verbose=False) is not None, "C64 never reached READY."
    load_code(t, LOOP_ADDR, LOOP)
    load_code(t, CLOBBER_ADDR, CLOBBER)
    t.write_memory(TABLE_ADDR, _fresh_page())
    assert t.read_memory(LOOP_ADDR, len(LOOP)) == LOOP, "loop did not land"
    assert t.read_memory(CLOBBER_ADDR, len(CLOBBER)) == CLOBBER
    # A full stack page, I and D clear: the loop runs with the KERNAL
    # interrupt live, as a real program's main loop does.
    goto(t, LOOP_ADDR, cold=True)
    time.sleep(0.1)


def _passes(t) -> int:
    lo, hi = t.read_memory(PASS_LO, 2)
    return lo | (hi << 8)


def _assert_loop_undamaged(t, context: str) -> None:
    """The halted machine's page holds only what the loop itself writes."""
    page = bytes(t.read_memory(TABLE_ADDR, PAGE_LEN))
    assert page[FAIL_ADDR - TABLE_ADDR] == 0, (
        f"{context}: the loop saw a foreign A or Y "
        f"(fail counter {page[FAIL_ADDR - TABLE_ADDR]})")
    strays = {
        f"${TABLE_ADDR + off:04X}": f"${page[off]:02X}"
        for off in range(TABLE_LEN, PAGE_LEN)
        if off not in COUNTER_OFFSETS and page[off] != GUARD
    }
    assert not strays, f"{context}: writes outside the loop's range: {strays}"
    for off in range(TABLE_LEN):
        assert page[off] in (off, GUARD), (
            f"{context}: table[{off}] = ${page[off]:02X}")


def _run_on_and_check(t, context: str) -> None:
    """Resume, let the loop make progress, halt, and inspect it."""
    before = _passes(t)
    t.resume()
    deadline = time.monotonic() + 5.0
    while True:
        time.sleep(0.05)
        after = _passes(t)   # halts the machine
        if after != before or time.monotonic() > deadline:
            break
        t.resume()
    assert after != before, f"{context}: the loop stopped making passes"
    _assert_loop_undamaged(t, context)
    assert bytes(t.read_memory(TABLE_ADDR, TABLE_LEN)) == bytes(range(TABLE_LEN)), (
        f"{context}: table is not the loop's own output")
    regs = t.read_registers()
    if LOOP_ADDR + 2 <= regs["PC"] <= 0xC920:
        assert regs["Y"] == LOOP_Y, f"{context}: loop Y is ${regs['Y']:02X}"
        assert regs["X"] <= TABLE_LEN, f"{context}: loop X is ${regs['X']:02X}"


def _stop_at(t, addr: int) -> dict[str, int]:
    """Run until the CPU is about to execute the instruction at *addr*."""
    bp = set_breakpoint(t, addr)
    try:
        t.resume()
        return wait_for_pc(t, addr, timeout=5.0)
    finally:
        delete_breakpoint(t, bp)


def test_a_loop_interrupted_at_any_instruction_resumes_with_its_own_registers(
        binary_transport):
    t = binary_transport
    _start_loop(t)

    for what, addr in BODY_STOPS.items():
        context = f"halted on {what} (${addr:04X})"
        before = _stop_at(t, addr)
        assert before["PC"] == addr

        result = jsr(t, CLOBBER_ADDR, timeout=5.0)

        # The dict is the routine's: it is how a caller reads a result.
        assert {k: result[k] for k in CLOBBER_REGS} == CLOBBER_REGS, context
        assert result["PC"] == POST_RTS_LANDING, context
        # The machine is the loop's again.
        assert _cpu(t.read_registers()) == _cpu(before), context
        _run_on_and_check(t, context)


def test_a_loop_interrupted_wherever_the_monitor_halts_it_is_not_disturbed(
        binary_transport):
    t = binary_transport
    _start_loop(t)

    halts_in_loop = 0
    halts_elsewhere = 0
    for i in range(300):
        t.resume()
        time.sleep(0.001 * (i % 7))
        before = t.read_registers()
        if LOOP_LO <= before["PC"] <= LOOP_HI:
            halts_in_loop += 1
        else:
            halts_elsewhere += 1

        result = jsr(t, CLOBBER_ADDR, timeout=5.0)

        assert {k: result[k] for k in CLOBBER_REGS} == CLOBBER_REGS, i
        assert _cpu(t.read_registers()) == _cpu(before), (
            f"call {i}, halted at ${before['PC']:04X}")

    # The arm is about halts inside the loop; say so if none happened.
    assert halts_in_loop > 0, (
        f"no halt landed in the loop ({halts_elsewhere} elsewhere)")
    _run_on_and_check(t, f"after 300 calls ({halts_in_loop} in the loop, "
                         f"{halts_elsewhere} elsewhere)")


def test_preserve_state_false_leaves_the_routines_registers_on_the_machine(
        binary_transport):
    t = binary_transport
    _start_loop(t)
    _stop_at(t, BODY_STOPS["STA table,X"])

    result = jsr(t, CLOBBER_ADDR, timeout=5.0, preserve_state=False)

    live = t.read_registers()
    assert {k: live[k] for k in CLOBBER_REGS} == CLOBBER_REGS
    assert live["PC"] == POST_RTS_LANDING
    assert _cpu(live) == _cpu(result)
