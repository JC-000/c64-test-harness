"""VICE test of ``type_command``: a typed command on a dirty BASIC line (#658).

Typed keys are appended to whatever is already on the cursor line.  One
stray character (the input-route live tests tap keys without RETURN) turned
``SYS49152`` into ``XSYS49152``: ``?SYNTAX  ERROR``, routine never called.
The KERNAL screen editor is the subject, so this runs in VICE.

* stray text, a stray quote (quote mode), and stray text that would do harm
  if executed (a ``POKE``) are each followed by a typed ``SYS`` of a routine
  that stores ``$42`` at ``$C100``;
* ``send_text`` is the control: it fails on the same lines.

Requires ``x64sc`` on PATH.
"""

from __future__ import annotations

import pytest

from c64_test_harness import send_text, wait_for_memory
from c64_test_harness.backends.vice_lifecycle import ViceConfig
from c64_test_harness.backends.vice_manager import ViceInstanceManager
from c64_test_harness.keyboard import type_command
from c64_test_harness.screen import ScreenGrid, wait_for_text

pytestmark = pytest.mark.vice_live

ROUTINE = 0xC000   # LDA #$42 ; STA $C100 ; RTS
MARK = 0xC100
TRAP = 0xC101      # what a stray "POKE 49409,7" would write if it were run
CODE = bytes([0xA9, 0x42, 0x8D, 0x00, 0xC1, 0x60])

STRAYS = [
    pytest.param("", id="clean-line"),
    pytest.param("X", id="one-character"),
    pytest.param('"', id="open-quote"),
    pytest.param('A"B', id="text-then-quote"),
    pytest.param("POKE 49409,7", id="would-run-if-entered"),
]


@pytest.fixture(scope="module")
def vice_mgr():
    with ViceInstanceManager(config=ViceConfig(warp=True, sound=False)) as mgr:
        yield mgr


def _start(t, stray: str, typer) -> bytes | None:
    wait_for_text(t, "READY.", timeout=30.0)
    t.write_memory(ROUTINE, CODE)
    t.write_memory(MARK, bytes([0, 0]))
    send_text(t, stray)             # no RETURN: the line stays dirty
    typer(t, f"SYS{ROUTINE}\r")
    return wait_for_memory(t, MARK, 0x42, timeout=8.0)


@pytest.mark.parametrize("stray", STRAYS)
def test_type_command_starts_the_routine_on_a_dirty_line(vice_mgr, stray) -> None:
    with vice_mgr.instance() as vm:
        t = vm.transport
        assert _start(t, stray, type_command) is not None, (
            "routine did not run:\n" + ScreenGrid.from_transport(t).text()
        )
        assert t.read_memory(TRAP, 1) == bytes([0]), "the stray line was executed"


@pytest.mark.parametrize("stray", ["X", '"'])
def test_send_text_is_the_control_that_fails(vice_mgr, stray) -> None:
    with vice_mgr.instance() as vm:
        assert _start(vm.transport, stray, send_text) is None
