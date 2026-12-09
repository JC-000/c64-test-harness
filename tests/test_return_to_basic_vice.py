"""Live VICE test of the return-to-BASIC recipe after direct ``jsr()`` calls.

``.claude/skills/c64-test/PATTERNS.md`` ("Program State After jsr()")
teaches: after direct ``jsr()`` calls into a program that is running its own
loop, return to BASIC through the warm start (``CLI; JMP ($A002)`` run with
``goto()``) before typing ``RUN``; with the default ``preserve_state=True``
the CPU goes back to wherever it was parked, and a typed ``RUN`` is ignored
(#552, #603).

Setup shared by every test: a BASIC program is typed, the CPU is parked in a
machine-language loop with ``goto(cold=True)`` (SP=$FF, as a program that owns
its stack would be), and one ``jsr()`` is made.

What is shown:

* ``test_recipe_returns_to_basic_and_run_works``: after that, the recipe as
  the skill states it makes a typed ``RUN`` run the program.
* ``test_jsr_preserve_state_decides_whether_run_is_ignored``: the same setup
  with only ``jsr(preserve_state=...)`` changed.  Default (True): the CPU is
  back in the loop, ``RUN`` prints nothing and stays unread in the KERNAL
  keyboard buffer (the RETURN is still held in VICE's feed queue).  False (the pre-0.13 behaviour): ``RUN`` prints the
  program's output.  This is the contrast #552 reported, as a paired A/B.
* ``test_e5cd_idle_loop_is_not_a_substitute``: a ``JMP $E5CD`` stub, the path
  the skill warns against, fails where the warm start works.

What is not shown: the downstream project's own suites, or *why* the pre-0.13
path ends in BASIC (only that it does, here).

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
KEYS_USED = 0x00C6  # number of keys waiting in the keyboard buffer
KEYBUF = 0x0277
# The program prints MARK+ER, so the output ("MARKER") is not on screen
# from the typed source line ('"MARK"+"ER"').
MARKER = "MARKER"


@pytest.fixture(scope="module")
def vice_mgr():
    config = ViceConfig(warp=True, sound=False)
    with ViceInstanceManager(config=config) as mgr:
        yield mgr


def _program_in_a_loop_after_jsr(t, *, preserve_state: bool = True) -> None:
    """BASIC program loaded, CPU parked in a loop, one jsr() made."""
    wait_for_text(t, "READY.", timeout=30.0)
    send_text(t, '10 PRINT "MARK"+"ER"')
    send_key(t, "\r")
    wait_for_stable(t, timeout=5.0)
    assert not ScreenGrid.from_transport(t).has_text(MARKER), (
        "marker on screen before RUN"
    )

    t.write_memory(LOOP, bytes([0x4C, LOOP & 0xFF, LOOP >> 8]))
    t.write_memory(ROUTINE, bytes([0x60]))
    goto(t, LOOP, cold=True)
    jsr(t, ROUTINE, preserve_state=preserve_state)


def _type_run(t) -> None:
    send_text(t, "RUN")
    send_key(t, "\r")


def test_recipe_returns_to_basic_and_run_works(vice_mgr) -> None:
    with vice_mgr.instance() as vm:
        t = vm.transport
        _program_in_a_loop_after_jsr(t)

        # The recipe, as PATTERNS.md states it.
        t.write_memory(STUB, bytes([0x58, 0x6C, 0x02, 0xA0]))   # CLI ; JMP ($A002)
        goto(t, STUB)
        wait_for_stable(t, timeout=5.0)
        _type_run(t)

        assert wait_for_text(t, MARKER, timeout=30.0), (
            "BASIC did not run the program after the recipe:\n"
            + ScreenGrid.from_transport(t).text()
        )


def test_e5cd_idle_loop_is_not_a_substitute(vice_mgr) -> None:
    """The path the skill warns against: JMP $E5CD instead of the warm start."""
    with vice_mgr.instance() as vm:
        t = vm.transport
        _program_in_a_loop_after_jsr(t)

        t.write_memory(STUB, bytes([0x4C, 0xCD, 0xE5]))         # JMP $E5CD
        goto(t, STUB)
        wait_for_stable(t, timeout=5.0)
        _type_run(t)

        assert not wait_for_text(t, MARKER, timeout=10.0), (
            "RUN worked through $E5CD with the program's stack"
        )
        # Not vacuous: the editor at $E5CD took the typed keys (and then
        # failed).  A non-zero count means $E5CD never ran, so the negative
        # above proved nothing.
        assert t.read_memory(KEYS_USED, 1)[0] == 0, (
            "keys still unread: the $E5CD stub never reached the editor, "
            "so 'MARKER did not print' says nothing about $E5CD"
        )


@pytest.mark.parametrize("preserve_state", [True, False])
def test_jsr_preserve_state_decides_whether_run_is_ignored(
    vice_mgr, preserve_state: bool
) -> None:
    """No recipe: resume() after jsr(), then type RUN (#552)."""
    with vice_mgr.instance() as vm:
        t = vm.transport
        _program_in_a_loop_after_jsr(t, preserve_state=preserve_state)

        t.resume()
        _type_run(t)

        printed = wait_for_text(t, MARKER, timeout=10.0 if preserve_state else 30.0)
        if not preserve_state:
            assert printed, (
                "pre-0.13 jsr() did not drift back to BASIC:\n"
                + ScreenGrid.from_transport(t).text()
            )
            return
        assert not printed, "RUN worked after a default jsr() and a bare resume()"
        # The direct cause: the CPU never read the keys.
        # On VICE 3.10 the binary monitor's keyboard feed flushes into the
        # KERNAL buffer only while $C6 == 0 (kbdbuf.c): send_text("RUN")
        # lands in $0277 with $C6 == 3, and the separately fed RETURN stays
        # in VICE's own feed queue until a program empties the buffer.
        assert t.read_memory(KEYS_USED, 1)[0] == 3
        assert t.read_memory(KEYBUF, 3) == b"RUN"
