"""Every typed start into BASIC begins on a clean logical line (#658).

``SYS49152`` typed after a stray character on the cursor line became
``XSYS49152``: ``?SYNTAX  ERROR``, routine never called.  ``type_command``
leads with SHIFT+RETURN, and ``_execute_uci_routine`` does the same through
its direct keyboard-buffer write.  The KERNAL editor's reaction is tested
in ``tests/test_typed_command_vice.py``; here, what the harness sends and
what a timeout says.
"""
from __future__ import annotations

import pytest

from c64_test_harness import uci_network as u
from c64_test_harness.encoding.screen_codes import SCREEN_CODE_TABLE
from c64_test_harness.encoding.petscii import char_to_petscii
from c64_test_harness.execute import run_prg_via_sys
from c64_test_harness.keyboard import KEYBUF_MAX, SHIFT_RETURN, type_command
from c64_test_harness.transport import TimeoutError as HarnessTimeout
from conftest import MockTransport
from test_run_prg_via_sys import CC65_PRG, _transport as _prg_transport


def _screen(rows: list[str]) -> list[int]:
    inverse = {ch: code for code, ch in enumerate(SCREEN_CODE_TABLE)}
    codes: list[int] = []
    for row in rows + [""] * (25 - len(rows)):
        codes += [inverse.get(ch, 32) for ch in row.ljust(40)]
    return codes


def test_type_command_leads_with_shift_return() -> None:
    t = MockTransport()
    type_command(t, "SYS49152\r")
    flat = [c for batch in t.injected_keys for c in batch]
    assert flat == [SHIFT_RETURN] + [char_to_petscii(c) for c in "SYS49152\r"]
    assert SHIFT_RETURN == 0x8D


def test_type_command_still_batches_to_the_keyboard_buffer() -> None:
    t = MockTransport()
    type_command(t, "A" * KEYBUF_MAX)
    assert [len(b) for b in t.injected_keys] == [KEYBUF_MAX, 1]


def test_run_prg_via_sys_types_its_sys_on_a_clean_line() -> None:
    t = _prg_transport()
    run_prg_via_sys(t, CC65_PRG)
    flat = [c for batch in t.injected_keys for c in batch]
    assert flat[0] == SHIFT_RETURN
    assert bytes(flat[1:]).upper().startswith(b"SYS")


class _Hung(MockTransport):
    """Sentinel never set; the screen shows BASIC rejecting the typed line."""

    def __init__(self, screen) -> None:
        super().__init__(screen_codes=screen)
        self.order: list[str] = []

    def read_memory(self, addr, length):
        return bytes(length)

    def write_memory(self, addr, data):
        pass

    def reset(self, scope="cpu"):
        # A reset clears the screen: reading it afterwards finds nothing.
        self.order.append("reset")
        self._screen_codes = [32] * 1000


def test_timeout_message_shows_the_screen_before_the_reset(monkeypatch) -> None:
    monkeypatch.setattr(u, "_TIMEOUT_RESET_SETTLE", 0.0)
    t = _Hung(_screen([
        "OLD1", "OLD2", "OLD3", "READY.", "XSYS49152", "?SYNTAX  ERROR", "READY.",
    ]))
    with pytest.raises(HarnessTimeout) as ei:
        u._execute_uci_routine(t, b"\xEA\x60", timeout=0.05)
    msg = str(ei.value)
    assert "XSYS49152" in msg and "?SYNTAX  ERROR" in msg
    assert "reset" in msg and t.order == ["reset"]
    # The last rows, not the first: older rows are left out.
    assert "OLD1" not in msg


def test_timeout_without_a_readable_screen_keeps_the_plain_message(monkeypatch) -> None:
    monkeypatch.setattr(u, "_TIMEOUT_RESET_SETTLE", 0.0)
    t = _Hung(_screen([]))
    with pytest.raises(HarnessTimeout) as ei:
        u._execute_uci_routine(t, b"\xEA\x60", timeout=0.05)
    assert "screen rows" not in str(ei.value)
    assert t.order == ["reset"]
