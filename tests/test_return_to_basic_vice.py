"""Live VICE test of the return-to-BASIC recipe after direct ``jsr()`` calls.

``.claude/skills/c64-test/PATTERNS.md`` ("Program State After jsr()")
teaches: after direct ``jsr()`` calls into a program that is running its own
loop, return to BASIC through the warm start (``CLI; JMP ($A002)`` run with
``goto()``) before typing ``RUN``; a bare ``resume()`` continues the
program's own loop, which ignores the typing (#552, #603).

The positive test follows that recipe as written.  The control does what the
recipe warns against (plain ``resume()``) and records what happens.

Requires ``x64sc`` on PATH.
"""

from __future__ import annotations

import pytest

from c64_test_harness import goto, jsr, send_key, send_text, wait_for_stable
from c64_test_harness.backends.vice_lifecycle import ViceConfig
from c64_test_harness.backends.vice_manager import ViceInstanceManager
from c64_test_harness.screen import ScreenGrid, wait_for_text

pytestmark = pytest.mark.vice_live

LOOP = 0xC100       # JMP LOOP: stands in for a program's own main loop
ROUTINE = 0xC200    # RTS: the routine the test calls with jsr()
STUB = 0xCF00       # the recipe's four-byte stub
# The program prints MARK+ER, so the output ("MARKER") is not on screen
# from the typed source line ('"MARK"+"ER"').
MARKER = "MARKER"


@pytest.fixture(scope="module")
def vice_mgr():
    config = ViceConfig(warp=True, sound=False)
    with ViceInstanceManager(config=config) as mgr:
        yield mgr


def _program_in_a_loop_after_jsr(t) -> None:
    """BASIC program loaded, CPU in a machine-language loop, one jsr() made."""
    wait_for_text(t, "READY.", timeout=30.0)
    send_text(t, '10 PRINT "MARK"+"ER"')
    send_key(t, "\r")
    wait_for_stable(t, timeout=5.0)
    assert not ScreenGrid.from_transport(t).has_text(MARKER), "marker on screen before RUN"

    t.write_memory(LOOP, bytes([0x4C, LOOP & 0xFF, LOOP >> 8]))
    t.write_memory(ROUTINE, bytes([0x60]))
    goto(t, LOOP)
    jsr(t, ROUTINE)  # default preserve_state=True: parked back in the loop


def test_recipe_returns_to_basic_and_run_works(vice_mgr) -> None:
    with vice_mgr.instance() as vm:
        t = vm.transport
        _program_in_a_loop_after_jsr(t)

        # The recipe, as PATTERNS.md states it.
        t.write_memory(STUB, bytes([0x58, 0x6C, 0x02, 0xA0]))   # CLI ; JMP ($A002)
        goto(t, STUB)
        wait_for_stable(t, timeout=5.0)
        send_text(t, "RUN")
        send_key(t, "\r")

        assert wait_for_text(t, MARKER, timeout=30.0), (
            "BASIC did not run the program after the recipe:\n"
            + ScreenGrid.from_transport(t).text()
        )


def test_control_bare_resume_ignores_run(vice_mgr) -> None:
    """What the skill warns against: resume(), then type RUN."""
    with vice_mgr.instance() as vm:
        t = vm.transport
        _program_in_a_loop_after_jsr(t)

        t.resume()
        send_text(t, "RUN")
        send_key(t, "\r")

        assert not wait_for_text(t, MARKER, timeout=5.0), (
            "RUN worked after a bare resume(): #552 is not reproduced"
        )
        # The cause, not just the absence: the CPU is still in the loop.
        pc = t.read_registers()["PC"]
        assert pc == LOOP, f"PC=${pc:04X}, expected the loop at ${LOOP:04X}"
