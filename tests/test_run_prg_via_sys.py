"""Tests for ``run_prg_via_sys`` and its BASIC-stub parser (issue #211).

Why this load path exists at all: on the U64, ``client.run_prg()``'s
DMA-load drops an external cartridge.  A program it loads reads the whole
``$DE00`` window as zeros even while ``Cartridge Preference`` still says
``External``, so a cartridge driver fails at its first register read --
stock ip65 reports ``INIT DRIVER: FAILED``.  Writing the program into RAM
and typing ``SYS`` keeps the cartridge on the bus.

The hardware behaviour is not reproducible without a U64 and a cartridge;
what is testable here is that the helper writes the right bytes to the
right address and types the right entry point.
"""

from __future__ import annotations

import pytest

import re
import time

from c64_test_harness import execute as _execute
from c64_test_harness.backends.ultimate64_helpers import (
    CARTRIDGE_PREFERENCE_ITEM,
    CARTRIDGE_SETTINGS_CATEGORY,
)
from c64_test_harness.execute import parse_basic_sys_address, run_prg_via_sys
from c64_test_harness.transport import TimeoutError, TransportError
from conftest import MockTransport

# "10 SYS2061" as cc65 emits it, then a two-byte payload at $080D.
CC65_STUB = bytes([0x01, 0x08, 0x0B, 0x08, 0x0A, 0x00, 0x9E]) + b"2061" + bytes(
    [0x00, 0x00, 0x00]
)
PAYLOAD = bytes([0xA9, 0x2A, 0x60])          # LDA #$2A / RTS
CC65_PRG = CC65_STUB + PAYLOAD

_READY = [18, 5, 1, 4, 25, 46]               # "READY." in screen codes


def _ready_screen() -> list[int]:
    codes = [32] * 1000
    codes[:len(_READY)] = _READY
    return codes


class _ReflectingTransport(MockTransport):
    """A MockTransport whose reads see its own writes -- the helper verifies
    the program head by reading it back, so a mock that reads zeros would
    fail every test for the wrong reason."""

    #: Polls of the ``$A0-$FE`` watch window that still see the pre-reset
    #: machine (sentinel intact, jiffy running) after ``reset()`` -- the
    #: KERNAL RAM test on a real device (#633).  0 = boots at once.
    boot_polls = 0
    watch_window_reads = 0

    def reset(self, *a, **k):
        super().reset(*a, **k)
        self._boot_polls_left = self.boot_polls
        self.watch_reads_before_boot = 0

    def write_memory(self, addr, data, *, override=None):
        super().write_memory(addr, data, override=override)
        buf = self.memory.setdefault(addr, [])
        data = list(data)
        buf[:len(data)] = data

    def read_memory(self, addr, length):
        if addr == 0x00A0 and length == 0x5F:
            self.watch_window_reads += 1
            return _boot_window(self, (self.memory.get(0xFE) or [0])[0])
        return super().read_memory(addr, length)


def _boot_window(t, sentinel: int) -> bytes:
    """The ``$A0-$FE`` window ``run_prg_via_sys`` watches after a reset.

    Pre-reset (``boot_polls`` polls after the reset call): jiffy running,
    sentinel as planted -- the old machine, old prompt still on screen.
    After the RAM test: sentinel cleared, jiffy counting again after CINT.

    The KERNAL's UDTIM increments the *low* byte ``$A2`` first, so on a real
    machine ``$A0`` and ``$A1`` stay 0 for minutes after boot: a running
    clock is a small non-zero ``$A2`` only."""
    left = getattr(t, "_boot_polls_left", 0)
    win = bytearray(0x5F)
    if left < 0:
        # RAM test has zeroed the sentinel and the jiffy clock; CINT has
        # not started the IRQ yet.
        t._boot_polls_left = left + 1
        t.watch_reads_before_boot += 1
    elif left > 0:
        t._boot_polls_left = left - 1
        t.watch_reads_before_boot += 1
        win[2] = 0x07
        win[0xFE - 0xA0] = sentinel
    else:
        win[2] = 0x01
    return bytes(win)


class _HeadClobberedOnceTransport(_ReflectingTransport):
    """First read of the program head does not match what was written, as
    on a U64 that is still walking RAM after reset; subsequent reads are
    faithful.  The trials showed it deterministic within the window, so
    one rewrite is the expected middle case."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.head_reads = 0

    def read_memory(self, addr, length):
        if addr == 0x0801:
            self.head_reads += 1
            if self.head_reads == 1:
                return bytes(length)
        return super().read_memory(addr, length)


class _NeverIntactTransport(_ReflectingTransport):
    def read_memory(self, addr, length):
        if addr == 0x00A0 and length == 0x5F:
            return super().read_memory(addr, length)
        return bytes(length)


def _transport() -> MockTransport:
    return _ReflectingTransport(screen_codes=_ready_screen())


# --- stub parsing ----------------------------------------------------------

def test_parses_cc65_stub() -> None:
    assert parse_basic_sys_address(CC65_PRG) == 2061


def test_parses_stub_with_a_space_after_sys() -> None:
    prg = bytes([0x01, 0x08, 0x0B, 0x08, 0x0A, 0x00, 0x9E]) + b" 4096" + bytes(3)
    assert parse_basic_sys_address(prg) == 4096


def test_returns_none_when_there_is_no_sys_token() -> None:
    assert parse_basic_sys_address(bytes([0x01, 0x08]) + b"\x00" * 8) is None


def test_stops_at_the_first_non_digit() -> None:
    """A trailing ``:`` or REM must not be swallowed into the address."""
    prg = bytes([0x01, 0x08, 0x0B, 0x08, 0x0A, 0x00, 0x9E]) + b"2061:" + bytes(3)
    assert parse_basic_sys_address(prg) == 2061


# --- the load path ---------------------------------------------------------

def test_writes_the_body_at_the_load_address_and_types_sys() -> None:
    t = _transport()
    used = run_prg_via_sys(t, CC65_PRG)

    assert used == 2061
    assert (0x0801, list(CC65_PRG[2:])) in t.written_memory, (
        "PRG body must land at the load address from its first two bytes, "
        "with those two bytes stripped"
    )
    typed = "".join(chr(c) for batch in t.injected_keys for c in batch)
    assert "SYS2061" in typed.upper()
    assert typed.endswith("\r"), "the SYS line must be submitted"


def test_resets_and_waits_for_ready_by_default() -> None:
    t = _transport()
    run_prg_via_sys(t, CC65_PRG)
    assert t.reset_calls, "must reset before typing into BASIC"


def test_reset_can_be_skipped() -> None:
    t = _transport()
    run_prg_via_sys(t, CC65_PRG, reset=False)
    assert not t.reset_calls
    assert t.written_memory and t.injected_keys


def test_explicit_sys_addr_overrides_the_stub() -> None:
    t = _transport()
    used = run_prg_via_sys(t, CC65_PRG, sys_addr=49152)
    assert used == 49152
    typed = "".join(chr(c) for batch in t.injected_keys for c in batch)
    assert "SYS49152" in typed.upper()


def test_refuses_a_stubless_prg_without_an_explicit_entry_point() -> None:
    t = _transport()
    stubless = bytes([0x00, 0xC0]) + PAYLOAD
    with pytest.raises(ValueError, match="no SYS token"):
        run_prg_via_sys(t, stubless)
    assert not t.injected_keys, "must not type anything it could not aim"


def test_refuses_a_truncated_prg() -> None:
    with pytest.raises(ValueError, match="too short"):
        run_prg_via_sys(_transport(), bytes([0x01, 0x08]))


def test_raises_when_the_machine_never_reaches_ready() -> None:
    t = MockTransport(screen_codes=[32] * 1000)     # blank screen, no READY.
    with pytest.raises(TimeoutError, match="READY"):
        run_prg_via_sys(t, CC65_PRG, boot_timeout=0.3)
    assert not t.injected_keys, "must not type into a machine that never booted"


# --- parser defects found by adversarial review (2026-09-05) ---------------
#
# The original parser took the FIRST $9E byte anywhere in the PRG body with
# no BASIC-line structure.  Each case below was probed live against that
# implementation and produced the wrong answer noted in its docstring.

def _basic_prg(lines: list[tuple[int, bytes]], load: int = 0x0801) -> bytes:
    """Assemble a tokenised BASIC program: (line_number, token_bytes)."""
    out = bytearray()
    addr = load
    for lineno, toks in lines:
        nxt = addr + 4 + len(toks) + 1
        out += bytes([nxt & 0xFF, nxt >> 8, lineno & 0xFF, lineno >> 8]) + toks + b"\x00"
        addr = nxt
    out += b"\x00\x00"
    return bytes([load & 0xFF, load >> 8]) + bytes(out)


def test_stubless_prg_whose_code_contains_9e_is_not_a_sys() -> None:
    """Old parser returned 12 -> ``SYS12`` -> a jump into zero page."""
    stubless = bytes([0x00, 0xC0]) + bytes([0xA2, 0x9E, 0x31, 0x32, 0x60])
    assert parse_basic_sys_address(stubless) is None


def test_line_number_158_does_not_masquerade_as_the_sys_token() -> None:
    """Line 158 is stored as ``9E 00``; the old parser found it and returned None."""
    prg = _basic_prg([(158, b"\x9e" + b"2061")])
    assert parse_basic_sys_address(prg) == 2061


def test_sys_with_parenthesised_operand() -> None:
    """``SYS(2061)`` is valid BASIC; old parser returned None."""
    prg = _basic_prg([(10, b"\x9e" + b"(2061)")])
    assert parse_basic_sys_address(prg) == 2061


def test_rem_line_before_the_sys_line_is_skipped() -> None:
    """A REM containing $9E followed by a digit fooled the old parser (returned 5)."""
    prg = _basic_prg([(5, b"\x8f" + b"\x9e5 note"), (10, b"\x9e" + b"2061")])
    assert parse_basic_sys_address(prg) == 2061


def test_non_ascii_bytes_after_sys_do_not_raise() -> None:
    """``chr(0xB2).isdigit()`` is True ('²'); old parser raised ValueError from int()."""
    prg = _basic_prg([(10, b"\x9e" + b"\xb22061")])
    assert parse_basic_sys_address(prg) is None


def test_prg_not_loading_at_basic_start_is_not_parsed_as_basic() -> None:
    """A machine-code PRG at $C000 is not a BASIC program, whatever bytes it holds."""
    prg = bytes([0x00, 0xC0]) + bytes([0x0B, 0x08, 0x0A, 0x00, 0x9E]) + b"2061" + bytes(3)
    assert parse_basic_sys_address(prg) is None
    assert parse_basic_sys_address(prg, basic_start=0xC000) == 2061


# --- head clobber after reset (c64-wireguard paired trials, 2026-09-05) ----

def test_head_not_retained_after_reset_is_rewritten_and_sys_still_typed() -> None:
    t = _HeadClobberedOnceTransport(screen_codes=_ready_screen())
    used = run_prg_via_sys(t, CC65_PRG, verify_timeout=5.0)
    assert used == 2061
    writes = [(a, d) for a, d in t.written_memory if a == 0x0801]
    assert len(writes) == 2, "expected the full body, then a head rewrite"
    assert writes[1][1] == list(CC65_PRG[2:66]) or writes[1][1] == list(CC65_PRG[2:]), (
        "the second write must restore the program head"
    )
    assert t.head_reads >= 2, "must re-verify after the rewrite"
    typed = "".join(chr(c) for batch in t.injected_keys for c in batch)
    assert "SYS2061" in typed.upper()


def test_gives_up_loudly_when_the_head_never_reads_back() -> None:
    t = _NeverIntactTransport(screen_codes=_ready_screen())
    with pytest.raises(TransportError, match="never read back intact"):
        run_prg_via_sys(t, CC65_PRG, verify_timeout=0.3)
    assert not t.injected_keys, "must not SYS into a program it could not verify"


def test_clean_write_does_not_retry() -> None:
    t = _transport()
    run_prg_via_sys(t, CC65_PRG)
    assert sum(1 for a, _ in t.written_memory if a == 0x0801) == 1


# --- the post-READY zeroing window (c64-wireguard, no-write control) --------

class _ZeroedOnSecondReadTransport(_ReflectingTransport):
    """Head intact on the first read, zeroed on the second (the event fires
    after the first verification), intact from then on.  This is the shape
    that defeats a single read-back."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.head_reads = 0

    def read_memory(self, addr, length):
        if addr == 0x0801:
            self.head_reads += 1
            if self.head_reads == 2:
                return bytes(length)
        return super().read_memory(addr, length)


def test_settle_window_catches_a_clobber_after_a_clean_first_read() -> None:
    t = _ZeroedOnSecondReadTransport(screen_codes=_ready_screen())
    t0 = time.monotonic()
    run_prg_via_sys(t, CC65_PRG, settle_after_ready=0.6)
    elapsed = time.monotonic() - t0
    writes = [a for a, _ in t.written_memory if a == 0x0801]
    assert len(writes) == 2, "the event fired after the first verification; the head must be rewritten"
    assert t.head_reads >= 3, "must verify again after the rewrite"
    assert elapsed >= 0.6, "must not return before the settle window has closed"
    typed = "".join(chr(c) for batch in t.injected_keys for c in batch)
    assert "SYS2061" in typed.upper()


def test_a_single_clean_read_back_is_not_trusted_inside_the_window() -> None:
    """Without the settle, the second-read clobber would be missed entirely."""
    t = _ZeroedOnSecondReadTransport(screen_codes=_ready_screen())
    run_prg_via_sys(t, CC65_PRG, settle_after_ready=0.0)
    assert sum(1 for a, _ in t.written_memory if a == 0x0801) == 1, (
        "with settle 0 the helper returns on the first clean read -- which is "
        "exactly why VICE gets 0 and the U64 gets the window"
    )


def test_vice_transport_does_not_wait_out_a_window_it_does_not_have() -> None:
    t = _transport()
    t0 = time.monotonic()
    run_prg_via_sys(t, CC65_PRG)
    assert time.monotonic() - t0 < 0.5


def test_u64_target_gets_the_settle_by_default(monkeypatch) -> None:
    monkeypatch.setattr(_execute, "_is_u64_target", lambda _t: True)
    monkeypatch.setattr(_execute, "_U64_POST_READY_SETTLE", 0.4)
    t = _transport()
    t0 = time.monotonic()
    run_prg_via_sys(t, CC65_PRG)
    assert time.monotonic() - t0 >= 0.4, "an Ultimate 64 after a reset must wait out the zeroing window"


def test_no_settle_when_the_caller_skipped_the_reset(monkeypatch) -> None:
    monkeypatch.setattr(_execute, "_is_u64_target", lambda _t: True)
    monkeypatch.setattr(_execute, "_U64_POST_READY_SETTLE", 5.0)
    t = _transport()
    t0 = time.monotonic()
    run_prg_via_sys(t, CC65_PRG, reset=False)
    assert time.monotonic() - t0 < 0.5, "no reset, no event, no wait"


# --- from the red/green review (c64-test skill test-gap analyst) -----------
# Falsifiable replacements for two assertions that could not fail, plus
# ordering and resume pins.  All were strict-xfail against the old parser;
# the parser is fixed, so they run as plain tests here.

_STUB_HEAD = bytes([0x01, 0x08, 0x0B, 0x08, 0x0A, 0x00, 0x9E])
TOKEN_POKE = 0x97
def test_stops_at_the_first_non_digit_even_when_digits_follow_it() -> None:
    """``10 SYS2061:POKE53280,0`` must give 2061, not 2061532800.

    The existing test pads the colon with zero bytes, so dropping the
    ``break`` in the parser still yields 2061 there; digits after the
    separator are what make the guard bite.
    """
    prg = _STUB_HEAD + b"2061:" + bytes([TOKEN_POKE]) + b"53280,0" + bytes(3)
    assert parse_basic_sys_address(prg) == 2061


def test_leading_spaces_are_skipped_but_embedded_spaces_end_the_number() -> None:
    assert parse_basic_sys_address(_STUB_HEAD + b"  4096" + bytes(3)) == 4096
    assert parse_basic_sys_address(_STUB_HEAD + b"20 61" + bytes(3)) == 20


# --- parser defects (adversarial review + this audit) -----------------------
#
# Every test below is RED on master and marked strict-xfail so the suite
# stays green until the parser is fixed; a fix that makes one pass trips
# the strict marker, which is the signal to delete the marker.  The
# common cause is that the parser scans ``prg[2:]`` for the first $9E byte
# and then trusts ``chr(byte).isdigit()``.

def _stub(line_no: int, after_sys: bytes) -> bytes:
    """``<line_no> SYS<after_sys>`` as a PRG at $0801 with a correct link pointer."""
    body = bytes([line_no & 0xFF, line_no >> 8, 0x9E]) + after_sys + b"\x00"
    link = 0x0801 + 2 + len(body)
    return bytes([0x01, 0x08, link & 0xFF, link >> 8]) + body + b"\x00\x00"


def test_line_number_158_is_not_mistaken_for_the_sys_token() -> None:
    """``158 SYS2061``: the line-number low byte is $9E and sits before the token."""
    assert parse_basic_sys_address(_stub(158, b"2061")) == 2061


def test_link_pointer_low_byte_9e_is_not_mistaken_for_the_sys_token() -> None:
    """A first line 157 bytes long has its next-line link at $089E."""
    padded = b"2061:" + bytes([0x8F]) + b"X" * 145          # 0x8F = REM
    prg = _stub(10, padded)
    assert prg[2:4] == bytes([0x9E, 0x08]), "fixture must put $9E in the link pointer"
    assert parse_basic_sys_address(prg) == 2061


def test_parenthesised_sys_argument_is_parsed() -> None:
    assert parse_basic_sys_address(_stub(10, b"(2061)")) == 2061


@pytest.mark.parametrize("token", [0xB2, 0xB3, 0xB9])
def test_a_basic_token_after_sys_is_not_an_address(token: int) -> None:
    """``SYS`` followed by a token byte is 'no address', not a ValueError.

    ``str.isdigit`` accepts the Latin-1 superscripts chr(0xB2), chr(0xB3),
    chr(0xB9); ``int()`` does not, so the parser raises from inside
    ``run_prg_via_sys`` instead of returning None.  Fix: test
    ``0x30 <= byte <= 0x39`` rather than ``chr(byte).isdigit()``.
    """
    assert parse_basic_sys_address(_stub(10, bytes([token]))) is None


class _OrderedTransport(_ReflectingTransport):
    """Reflecting mock that also records the order of reset / write / keys."""

    def __init__(self, *a, **k) -> None:
        super().__init__(*a, **k)
        self.events: list[str] = []

    def reset(self, *a, **k) -> None:
        self.events.append("reset")
        super().reset(*a, **k)

    def write_memory(self, *a, **k) -> None:
        self.events.append("write")
        super().write_memory(*a, **k)

    def inject_keys(self, *a, **k) -> None:
        self.events.append("keys")
        super().inject_keys(*a, **k)

    def resume(self) -> None:
        self.events.append("resume")
        super().resume()


def test_program_is_written_after_the_reset_and_before_the_sys() -> None:
    """reset -> (READY.) -> write_memory -> SYS.  A write before the reset is
    exposed to whatever the reset path clears; a SYS before the write runs
    garbage.  Nothing in the existing file observes the relative order."""
    t = _OrderedTransport(screen_codes=_transport().screen_codes)
    run_prg_via_sys(t, CC65_PRG)
    kinds = [e for e in t.events if e in ("reset", "write", "keys")]
    # (the first write is the #633 reset sentinel, planted before the reset)
    assert kinds.index("reset") < kinds.index("write", kinds.index("reset")) < kinds.index("keys"), (
        f"expected reset, then write, then keys; got {kinds}"
    )


def test_leaves_the_cpu_running_after_typing_sys() -> None:
    """The last thing the helper does must be a ``resume()``.

    ``write_memory`` and ``inject_keys`` are binary-monitor commands and
    each halts the 6510; without a trailing resume the typed ``SYS`` sits
    in the keyboard buffer until some later call happens to resume.  On a
    live VICE the program has not run two seconds after the helper returns
    (see tests/test_run_prg_via_sys_vice_live.py); ``wait_for_text`` masks
    it because it resumes between its own polls.  The U64
    does not halt on either command, which is why #211 never saw this.
    Was strict-xfail until the trailing ``_resume_quietly`` landed.
    """
    t = _OrderedTransport(screen_codes=_transport().screen_codes)
    run_prg_via_sys(t, CC65_PRG)
    assert "resume" in t.events[t.events.index("keys"):], (
        f"no resume after the SYS keystrokes; events were {t.events}"
    )


# ---------------------------------------------------------------------------
# Issue #217: re-PUT ``Cartridge Preference`` on the U64 before the reset
# ---------------------------------------------------------------------------
#
# Measured on a U64E (fw 3.15 fork, RR-Net fitted): the firmware's runner
# load path (``load_prg`` and ``run_prg``) deselects an external cartridge
# and the deselection is sticky across ``reset()`` until the preference is
# PUT again (same value; no reset needed).  ``run_prg_via_sys`` therefore
# re-PUTs it on a U64 when it reads ``External``.  These pin the wiring;
# ``tests/test_run_prg_cartridge_visibility_live.py`` pins the hardware.


class _CartridgeClient:
    """Stub of the two config calls the re-PUT uses."""

    def __init__(self, preference: str = "External", fail_get: bool = False):
        self.preference = preference
        self.fail_get = fail_get
        self.puts: list[tuple[str, str, str]] = []

    def get_config_category(self, category):
        if self.fail_get:
            raise RuntimeError("config API busy")
        return {category: {CARTRIDGE_PREFERENCE_ITEM: self.preference}, "errors": []}

    def set_config_item(self, category, item, value):
        self.puts.append((category, item, value))


class _U64LikeTransport(_ReflectingTransport):
    def __init__(self, *a, client=None, **k):
        super().__init__(*a, **k)
        self.client = client if client is not None else _CartridgeClient()


def _u64_transport(monkeypatch, **client_kwargs) -> _U64LikeTransport:
    t = _U64LikeTransport(screen_codes=_ready_screen(), client=_CartridgeClient(**client_kwargs))
    monkeypatch.setattr(_execute, "_is_u64_target", lambda target: True)
    monkeypatch.setattr(_execute, "_U64_POST_READY_SETTLE", 0.0)
    return t


def test_u64_re_puts_external_preference_before_the_reset(monkeypatch):
    t = _u64_transport(monkeypatch)
    order: list[str] = []
    real_reset = t.reset
    monkeypatch.setattr(t, "reset", lambda *a, **k: (order.append("reset"), real_reset(*a, **k)))
    real_put = t.client.set_config_item
    monkeypatch.setattr(
        t.client, "set_config_item",
        lambda *a: (order.append("put"), real_put(*a)),
    )
    assert run_prg_via_sys(t, CC65_PRG) == 2061
    assert t.client.puts == [
        (CARTRIDGE_SETTINGS_CATEGORY, CARTRIDGE_PREFERENCE_ITEM, "External")
    ]
    assert order == ["put", "reset"], "the PUT must precede the reset"


def test_u64_leaves_a_non_external_preference_alone(monkeypatch):
    t = _u64_transport(monkeypatch, preference="Auto")
    run_prg_via_sys(t, CC65_PRG)
    assert t.client.puts == [], "only an External preference is re-PUT"


def test_u64_reselect_can_be_switched_off(monkeypatch):
    t = _u64_transport(monkeypatch)
    run_prg_via_sys(t, CC65_PRG, reselect_cartridge=False)
    assert t.client.puts == []


def test_u64_reselect_also_runs_without_a_reset(monkeypatch):
    """A PUT alone re-selects (measured), so reset=False still gets it."""
    t = _u64_transport(monkeypatch)
    run_prg_via_sys(t, CC65_PRG, reset=False)
    assert len(t.client.puts) == 1


def test_u64_config_failure_is_a_warning_not_an_error(monkeypatch, caplog):
    t = _u64_transport(monkeypatch, fail_get=True)
    with caplog.at_level("WARNING", logger="c64_test_harness.execute"):
        assert run_prg_via_sys(t, CC65_PRG) == 2061
    assert any("re-select the external cartridge" in r.getMessage() for r in caplog.records)
    assert t.client.puts == []


def test_vice_transport_never_touches_the_config():
    """A non-U64 transport is left alone even when it carries a ``client``
    that would accept the calls -- the backend check, not the attribute,
    is the gate (a VICE transport must never see U64 config traffic)."""
    t = _U64LikeTransport(screen_codes=_ready_screen(), client=_CartridgeClient())
    run_prg_via_sys(t, CC65_PRG)          # _is_u64_target is False for a mock
    assert t.client.puts == []


def test_config_failure_warning_names_the_remedy(monkeypatch, caplog):
    t = _u64_transport(monkeypatch, fail_get=True)
    with caplog.at_level("WARNING", logger="c64_test_harness.execute"):
        run_prg_via_sys(t, CC65_PRG)
    msg = "\n".join(r.getMessage() for r in caplog.records)
    assert "'Cartridge Preference', 'External'" in msg


# --- a flag is not an entry point (#390) ------------------------------------
# ``sys_addr=True`` used to reach the keyboard as ``SYSTrue`` -- a BASIC
# syntax error that surfaced as a confusing timeout, after the PRG body had
# already been written and the cartridge re-selected.  The refusal comes
# first: no config call, no reset, no RAM write, no keystroke.

try:  # numpy is not a harness dependency; its bool is tested when present.
    import numpy as _np
except ImportError:  # pragma: no cover
    _np = None

_SYS_FLAGS = [True, False] + ([_np.True_, _np.False_] if _np is not None else [])
_SYS_FLAG_IDS = [f"{type(f).__module__}.{f!r}" for f in _SYS_FLAGS]

_RECORDED = ("reset", "read_memory", "write_memory", "read_screen_codes", "inject_keys", "resume")


class _RecordingU64Transport(_U64LikeTransport):
    """Every transport and config call the helper can make, in one journal."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.journal: list[str] = []
        for name in _RECORDED:
            real = getattr(self, name, None)
            if real is None:  # MockTransport has no resume(); _resume_quietly skips it
                continue
            setattr(self, name, self._recorded(name, real))
        client = self.client
        for name in ("get_config_category", "set_config_item"):
            setattr(client, name, self._recorded(f"client.{name}", getattr(client, name)))

    def _recorded(self, name, real):
        def call(*a, **k):
            self.journal.append(name)
            return real(*a, **k)
        return call


def _recording_transport(monkeypatch) -> _RecordingU64Transport:
    t = _RecordingU64Transport(screen_codes=_ready_screen(), client=_CartridgeClient())
    monkeypatch.setattr(_execute, "_is_u64_target", lambda target: True)
    monkeypatch.setattr(_execute, "_U64_POST_READY_SETTLE", 0.0)
    return t


@pytest.mark.parametrize("flag", _SYS_FLAGS, ids=_SYS_FLAG_IDS)
def test_a_flag_sys_addr_is_refused_before_any_io(monkeypatch, flag):
    t = _recording_transport(monkeypatch)
    with pytest.raises(ValueError, match=r"^run_prg_via_sys sys_addr must be an int, not bool"):
        run_prg_via_sys(t, CC65_PRG, sys_addr=flag)
    assert t.journal == []
    assert t.injected_keys == []
    assert t.client.puts == []


def test_an_int_sys_addr_still_runs_control(monkeypatch):
    """Control: the same fake records the whole load path for a real int,
    so the empty journal above is the refusal, not a fake that sees nothing."""
    t = _recording_transport(monkeypatch)
    assert run_prg_via_sys(t, CC65_PRG, sys_addr=1) == 1
    assert "client.set_config_item" in t.journal
    assert "reset" in t.journal and "write_memory" in t.journal and "inject_keys" in t.journal
    assert _typed(t).upper().endswith("SYS1\r")


def test_sys_addr_none_still_parses_the_stub_control(monkeypatch):
    t = _recording_transport(monkeypatch)
    assert run_prg_via_sys(t, CC65_PRG, sys_addr=None) == 2061
    assert _typed(t).upper().endswith("SYS2061\r")


def _typed(t) -> str:
    return "".join(chr(c) for batch in t.injected_keys for c in batch)


# --- body mismatch extent (issue #540) --------------------------------------

class _FlatMemoryTransport(MockTransport):
    """64 KiB of flat RAM so a tail read-back sees what was written, with an
    optional corruption applied to every read (address -> wrong byte)."""

    def __init__(self, *a, corrupt=None, **k):
        super().__init__(*a, **k)
        self.ram = bytearray(0x10000)
        self.corrupt = corrupt or {}

    def write_memory(self, addr, data, *, override=None):
        super().write_memory(addr, data, override=override)
        self.ram[addr:addr + len(data)] = bytes(data)

    def reset(self, *a, **k):
        super().reset(*a, **k)
        self._boot_polls_left = 0
        self.watch_reads_before_boot = 0

    def read_memory(self, addr, length):
        if addr == 0x00A0 and length == 0x5F:
            return _boot_window(self, self.ram[0xFE])
        out = bytearray(self.ram[addr:addr + length])
        for a, v in self.corrupt.items():
            if addr <= a < addr + length:
                out[a - addr] = v
        return bytes(out)


# 2-byte load address, the cc65 stub, then a body well past the 64-byte head window.
_BIG_PRG = CC65_STUB + bytes(range(1, 200))
_TAIL_BASE = 0x0801 + 64


def _mismatch(corrupt: dict) -> TransportError:
    t = _FlatMemoryTransport(screen_codes=_ready_screen(), corrupt=corrupt)
    with pytest.raises(TransportError, match="program body mismatch") as ei:
        run_prg_via_sys(t, _BIG_PRG)
    assert not t.injected_keys
    return ei.value


def _flip(addr: int) -> int:
    return _BIG_PRG[2 + addr - 0x0801] ^ 0xFF


def test_body_mismatch_single_byte_reports_count_one_and_extent() -> None:
    a = _TAIL_BASE + 20
    e = _mismatch({a: _flip(a)})
    assert (e.mismatch_count, e.mismatch_first, e.mismatch_last) == (1, a, a)


def test_body_mismatch_contiguous_run_reports_whole_run() -> None:
    a, b = _TAIL_BASE + 30, _TAIL_BASE + 41
    e = _mismatch({x: _flip(x) for x in range(a, b + 1)})
    assert (e.mismatch_count, e.mismatch_first, e.mismatch_last) == (12, a, b)


def test_body_mismatch_separated_bytes_extent_spans_both_count_is_two() -> None:
    a, b = _TAIL_BASE + 5, _TAIL_BASE + 100
    e = _mismatch({a: _flip(a), b: _flip(b)})
    assert (e.mismatch_count, e.mismatch_first, e.mismatch_last) == (2, a, b)


_BODY_LAST = 0x0801 + len(_BIG_PRG) - 3          # $08D5, last byte written


def _msg_numbers(e: TransportError) -> dict:
    """The figures as they appear in the message, parsed by value."""
    m = str(e)
    c = re.search(r"(\d+) of (\d+) byte\(s\) differ, first \$([0-9A-F]{4}), "
                  r"last \$([0-9A-F]{4}); from \$([0-9A-F]{4}) expected "
                  r"([0-9a-f ]*) got ([0-9a-f ]*)$", m)
    assert c, m
    return {
        "count": int(c[1]), "total": int(c[2]), "first": int(c[3], 16),
        "last": int(c[4], 16), "at": int(c[5], 16),
        "expected": bytes.fromhex(c[6]), "got": bytes.fromhex(c[7]),
    }


def test_body_mismatch_first_tail_byte_is_the_reported_first() -> None:
    e = _mismatch({_TAIL_BASE: _flip(_TAIL_BASE)})
    assert (e.mismatch_count, e.mismatch_first, e.mismatch_last) == (
        1, _TAIL_BASE, _TAIL_BASE)


def test_body_mismatch_last_body_byte_is_the_reported_last() -> None:
    e = _mismatch({_BODY_LAST: _flip(_BODY_LAST)})
    assert (e.mismatch_count, e.mismatch_first, e.mismatch_last) == (
        1, _BODY_LAST, _BODY_LAST)


def test_body_mismatch_first_and_last_together_span_the_whole_tail() -> None:
    e = _mismatch({_TAIL_BASE: _flip(_TAIL_BASE), _BODY_LAST: _flip(_BODY_LAST)})
    assert (e.mismatch_count, e.mismatch_first, e.mismatch_last) == (
        2, _TAIL_BASE, _BODY_LAST)


def test_body_mismatch_message_figures_and_bytes_match_the_attributes() -> None:
    a, b = _TAIL_BASE + 12, _TAIL_BASE + 15
    e = _mismatch({a: _flip(a), b: _flip(b)})
    n = _msg_numbers(e)
    tail_len = len(_BIG_PRG) - 2 - 64
    assert (n["count"], n["total"], n["first"], n["last"], n["at"]) == (
        2, tail_len, a, b, a)
    off = a - 0x0801
    want = _BIG_PRG[2 + off:2 + off + 8]
    got = bytearray(want)
    got[0] = _flip(a)
    got[3] = _flip(b)
    assert n["expected"] == e.mismatch_expected == want
    assert n["got"] == e.mismatch_got == bytes(got)
    assert e.mismatch_read_length == tail_len


class _ShortReadTransport(_FlatMemoryTransport):
    """Returns only the first *keep* bytes of the tail read-back."""

    def __init__(self, *a, keep, **k):
        super().__init__(*a, **k)
        self.keep = keep

    def read_memory(self, addr, length):
        data = super().read_memory(addr, length)
        return data[:self.keep] if addr == _TAIL_BASE else data


def test_body_short_read_is_reported_as_short_not_as_a_trailing_clobber() -> None:
    tail_len = len(_BIG_PRG) - 2 - 64
    keep = tail_len - 9
    t = _ShortReadTransport(screen_codes=_ready_screen(), keep=keep)
    with pytest.raises(TransportError, match="program body mismatch") as ei:
        run_prg_via_sys(t, _BIG_PRG)
    e = ei.value
    assert not t.injected_keys
    # missing bytes count as differing: positions keep..tail_len-1
    assert (e.mismatch_count, e.mismatch_first, e.mismatch_last) == (
        9, _TAIL_BASE + keep, _TAIL_BASE + tail_len - 1)
    assert e.mismatch_read_length == keep
    assert e.mismatch_got == b""
    m = re.search(r"read back (\d+) of (\d+) bytes", str(e))
    assert m and (int(m[1]), int(m[2])) == (keep, tail_len)
    assert _msg_numbers(e)["total"] == tail_len


def test_body_full_length_mismatch_does_not_claim_a_short_read() -> None:
    a = _TAIL_BASE + 3
    e = _mismatch({a: _flip(a)})
    assert "read back" not in str(e)


class _LongReadTransport(_FlatMemoryTransport):
    """Returns the tail read-back with 3 surplus bytes appended."""

    def read_memory(self, addr, length):
        data = super().read_memory(addr, length)
        return data + b"\xAA\xBB\xCC" if addr == _TAIL_BASE else data


def test_body_long_read_counts_surplus_and_denominator_is_the_written_length() -> None:
    tail_len = len(_BIG_PRG) - 2 - 64
    t = _LongReadTransport(screen_codes=_ready_screen())
    with pytest.raises(TransportError, match="program body mismatch") as ei:
        run_prg_via_sys(t, _BIG_PRG)
    e = ei.value
    assert (e.mismatch_count, e.mismatch_first, e.mismatch_last) == (
        3, _TAIL_BASE + tail_len, _TAIL_BASE + tail_len + 2)
    n = _msg_numbers(e)
    assert (n["count"], n["total"]) == (3, tail_len)
    m = re.search(r"read back (\d+) of (\d+) bytes", str(e))
    assert m and (int(m[1]), int(m[2])) == (tail_len + 3, tail_len)


# --- ROM-shadowed bodies (issue #532) --------------------------------------

class _RomShadowTransport(MockTransport):
    """Flat 64 KiB RAM; reads of BASIC/KERNAL ROM ranges and the I/O window
    return what the CPU map shows there, never the RAM underneath."""

    def __init__(self):
        super().__init__(screen_codes=_ready_screen())
        self.ram = bytearray(0x10000)
        self.events: list[str] = []

    def reset(self, *a, **k):
        self.events.append("reset")
        self._boot_polls_left = 0
        self.watch_reads_before_boot = 0
        return super().reset(*a, **k)

    def write_memory(self, addr, data, *, override=None):
        self.events.append("write")
        super().write_memory(addr, data, override=override)
        self.ram[addr:addr + len(data)] = bytes(data)

    def read_memory(self, addr, length):
        if addr == 0x00A0 and length == 0x5F:
            return _boot_window(self, self.ram[0xFE])
        out = bytearray(self.ram[addr:addr + length])
        for i in range(len(out)):
            a = addr + i
            if 0xA000 <= a <= 0xBFFF or 0xE000 <= a <= 0xFFFF:
                out[i] = 0xEE          # ROM, whatever was written
            elif 0xD000 <= a <= 0xDFFF:
                out[i] = 0xDD
        return bytes(out)


def _prg(load: int, n: int) -> bytes:
    body = bytes((i * 7 + 1) & 0xFF for i in range(n))
    return bytes([load & 0xFF, load >> 8]) + body


def _sys(t, prg, **k):
    return run_prg_via_sys(t, prg, sys_addr=2061, reset=False, **k)


def test_body_below_a000_is_unchanged_and_fully_checked(caplog) -> None:
    t = _RomShadowTransport()
    with caplog.at_level("WARNING"):
        _sys(t, _prg(0x0801, 0x2000))
    assert bytes(t.ram[0x0801:0x2801]) == _prg(0x0801, 0x2000)[2:]
    assert not [r for r in caplog.records if "not verifying" in r.message]
    # a corrupted byte below $A000 is still refused
    t2 = _RomShadowTransport()
    orig = t2.read_memory
    t2.read_memory = lambda a, n: bytes(
        b ^ 1 if a + i == 0x1800 else b for i, b in enumerate(orig(a, n)))
    with pytest.raises(TransportError, match="program body mismatch at \\$1800"):
        _sys(t2, _prg(0x0801, 0x2000))


def test_body_under_basic_rom_is_written_and_skipped_with_a_warning(caplog) -> None:
    t = _RomShadowTransport()
    prg = _prg(0x9F00, 0x0300)                    # $9F00-$A1FF
    with caplog.at_level("WARNING"):
        _sys(t, prg)
    assert bytes(t.ram[0x9F00:0xA200]) == prg[2:], "bytes under ROM must be written"
    msgs = [r.message for r in caplog.records if "not verifying" in r.message]
    assert len(msgs) == 1 and "$A000-$A1FF (BASIC ROM)" in msgs[0]
    assert "$9F00" not in msgs[0]


def test_checked_spans_around_a_skipped_range_still_catch_corruption() -> None:
    # $9F00-$C100: checked / skipped / checked ($C000-$C100 is RAM)
    prg = _prg(0x9F00, 0x2201)
    for bad in (0x9FF0, 0xC080):
        t = _RomShadowTransport()
        orig = t.read_memory
        t.read_memory = lambda a, n, orig=orig, bad=bad: bytes(
            b ^ 1 if a + i == bad else b for i, b in enumerate(orig(a, n)))
        with pytest.raises(TransportError, match=f"mismatch at \\${bad:04X}"):
            _sys(t, prg)
    t = _RomShadowTransport()
    _sys(t, prg)
    assert bytes(t.ram[0x9F00:0xC101]) == prg[2:]


def test_body_wholly_under_rom_and_ending_at_ffff(caplog) -> None:
    t = _RomShadowTransport()
    prg = _prg(0xE000, 0x2000)                    # $E000-$FFFF
    with caplog.at_level("WARNING"):
        _sys(t, prg)
    assert bytes(t.ram[0xE000:0x10000]) == prg[2:]
    msgs = [r.message for r in caplog.records if "not verifying" in r.message]
    assert len(msgs) == 1 and "$E000-$FFFF (KERNAL ROM)" in msgs[0]


def test_body_spanning_basic_rom_through_kernal_crosses_io_and_is_refused(caplog) -> None:
    t = _RomShadowTransport()
    with pytest.raises(ValueError, match="I/O window"):
        _sys(t, _prg(0xA000, 0x6000))


@pytest.mark.parametrize("load,n", [(0xCF00, 0x200), (0xD000, 1), (0xDFFF, 1),
                                    (0xC000, 0x3000)])
def test_body_touching_the_io_window_is_refused_before_anything_happens(
        load, n) -> None:
    t = _RomShadowTransport()
    with pytest.raises(ValueError, match=r"I/O window"):
        run_prg_via_sys(t, _prg(load, n), sys_addr=2061)   # reset=True
    assert t.events == [], "no reset and no write before the refusal"
    assert t.written_memory == [] and t.injected_keys == []


def test_body_ending_just_below_the_io_window_is_accepted() -> None:
    t = _RomShadowTransport()
    _sys(t, _prg(0xC000, 0x1000))                  # $C000-$CFFF
    assert bytes(t.ram[0xC000:0xD000]) == _prg(0xC000, 0x1000)[2:]


def test_the_writer_itself_refuses_an_io_body_before_writing() -> None:
    """Defence in depth: the verified writer is the one that writes, so it
    must not rely on its caller having refused first."""
    t = _RomShadowTransport()
    with pytest.raises(ValueError, match="I/O window"):
        _execute._write_prg_body_verified(
            t, 0xCFF0, bytes(0x20), ready_at=time.monotonic(),
            settle_after_ready=0.0)
    assert t.events == []


def test_io_window_refusal_precedes_the_cartridge_reselect_put(monkeypatch) -> None:
    """'Before any config PUT': on a U64 the re-select GET/PUT is the first
    thing run_prg_via_sys does, so the refusal must come first."""
    calls: list = []
    monkeypatch.setattr(_execute, "_is_u64_target", lambda _t: True)
    monkeypatch.setattr(_execute, "_reselect_external_cartridge",
                        lambda t: calls.append(t) or True)
    t = _RomShadowTransport()
    with pytest.raises(ValueError, match="I/O window"):
        run_prg_via_sys(t, _prg(0xCF00, 0x200), sys_addr=2061)
    assert calls == [] and t.events == []


@pytest.mark.parametrize("load", [0x9FC1, 0x9FE0, 0x9FFF])
def test_head_check_stops_at_the_first_rom_shadowed_byte(load) -> None:
    """A load address within 64 bytes of $A000: the head must not include
    ROM bytes, or it would rewrite and time out."""
    t = _RomShadowTransport()
    prg = _prg(load, 0x100)
    run_prg_via_sys(t, prg, sys_addr=2061, reset=False, verify_timeout=0.3)
    assert bytes(t.ram[load:0xA000]) == prg[2:2 + 0xA000 - load]
    assert bytes(t.ram[0xA000:load + 0x100]) == prg[2 + 0xA000 - load:]


def test_body_wholly_under_rom_says_nothing_else_is_verified(caplog) -> None:
    t = _RomShadowTransport()
    reads: list = []
    orig = t.read_memory
    t.read_memory = lambda a, n: reads.append((a, n)) or orig(a, n)
    with caplog.at_level("WARNING"):
        _sys(t, _prg(0xE000, 0x100))
    msgs = [r.getMessage() for r in caplog.records if "not verifying" in r.getMessage()]
    assert len(msgs) == 1
    assert "nothing else in the body can be verified" in msgs[0]
    assert "still verified" not in msgs[0]
    assert reads == [], "a wholly shadowed body has nothing to read back"


class _FakeClock:
    """Device time: advances only when the code under test sleeps."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(0.0, seconds)


class _StaleReadyRamTestTransport(_RomShadowTransport):
    """Device model.  The READY. wait matches at once (a prompt left on
    screen from before the reset took effect); the KERNAL RAM test then
    reaches $A000 -- the first byte not reading back $55, BASIC ROM answers
    there -- at a fixed device time after the reset, leaving $55 in the RAM
    underneath, whatever the host is doing."""

    RAMTEST_AT = 0.6          # seconds of device time after the reset

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.reset_at = None
        self.fired = False

    def _device_time(self):
        if (self.reset_at is not None and not self.fired
                and self.clock.now - self.reset_at >= self.RAMTEST_AT):
            self.fired = True
            self.ram[0xA000] = 0x55

    def reset(self, *a, **k):
        self.reset_at = self.clock.now
        return super().reset(*a, **k)

    def write_memory(self, addr, data, *, override=None):
        self._device_time()
        super().write_memory(addr, data, override=override)

    def read_memory(self, addr, length):
        self._device_time()
        return super().read_memory(addr, length)


@pytest.mark.parametrize("load", [0x9F00, 0xA000])
def test_byte_at_a000_survives_a_ram_test_after_the_first_write(
        load, monkeypatch) -> None:
    """The unverifiable shadowed span is rewritten only after the settle
    window, whether or not the body has a verifiable head below $A000."""
    clock = _FakeClock()
    monkeypatch.setattr(_execute, "time", clock)
    t = _StaleReadyRamTestTransport(clock)
    prg = _prg(load, 0x300)
    assert prg[2 + 0xA000 - load] != 0x55
    run_prg_via_sys(t, prg, sys_addr=2061, reset=True,
                    settle_after_ready=1.5, verify_timeout=1.0)
    # The device carries on after the call returns: let its RAM test finish.
    clock.sleep(2.0)
    t._device_time()
    assert t.fired
    assert t.ram[0xA000] == prg[2 + 0xA000 - load], (
        f"$A000 holds ${t.ram[0xA000]:02X}, expected "
        f"${prg[2 + 0xA000 - load]:02X}")


# --- #633: the READY. wait must not match the pre-reset prompt --------------

class _StalePromptTransport(_ReflectingTransport):
    """The old prompt stays on screen until the watch window has booted, as on
    both bench devices (old screen readable ~2.2 s after the reset call)."""

    boot_polls = 4

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.screen_codes_at_write: list[bool] = []

    def write_memory(self, addr, data, *, override=None):
        # Is the machine past its RAM test when the program is written?
        self.screen_codes_at_write.append(getattr(self, "_boot_polls_left", 0) == 0)
        super().write_memory(addr, data, override=override)


def test_body_is_not_written_while_the_old_prompt_is_still_on_screen() -> None:
    t = _StalePromptTransport(screen_codes=_ready_screen())
    run_prg_via_sys(t, CC65_PRG)
    # writes[0] is the reset sentinel (before the reset); the body follows
    assert t.screen_codes_at_write[1:] and all(t.screen_codes_at_write[1:]), (
        "the program was written while the reset was still running"
    )
    assert t.watch_reads_before_boot == 4


def test_a_reset_that_never_takes_effect_times_out_not_matches_stale_prompt() -> None:
    t = _StalePromptTransport(screen_codes=_ready_screen())
    t.boot_polls = 10**6
    with pytest.raises(TimeoutError, match="reset had not finished"):
        run_prg_via_sys(t, CC65_PRG, boot_timeout=0.4)
    assert not t.injected_keys, "must not type into a machine still in its RAM test"


def test_the_sentinel_is_planted_before_the_reset() -> None:
    t = _OrderedTransport(screen_codes=_ready_screen())
    run_prg_via_sys(t, CC65_PRG)
    assert t.events.index("write") < t.events.index("reset")
    assert t.written_memory[0] == (0x00FE, [0xA5])


def test_no_reset_plants_no_sentinel_and_reads_no_watch_window() -> None:
    t = _StalePromptTransport(screen_codes=_ready_screen())
    run_prg_via_sys(t, CC65_PRG, reset=False)
    assert all(a != 0x00FE for a, _ in t.written_memory)
    assert t.watch_window_reads == 0, "reset=False must not poll $A0-$FE"


class _RamTestRunningTransport(_StalePromptTransport):
    """After the sentinel clears the jiffy clock stays 0 until CINT."""

    def reset(self, *a, **k):
        super().reset(*a, **k)
        self._boot_polls_left = -3


def test_a_cleared_sentinel_with_a_stopped_jiffy_clock_is_not_a_finished_reset() -> None:
    t = _RamTestRunningTransport(screen_codes=_ready_screen())
    run_prg_via_sys(t, CC65_PRG)
    assert t.watch_reads_before_boot == 3
    assert all(t.screen_codes_at_write[1:]), "written during the RAM test"


def test_a_booted_machine_without_a_prompt_still_times_out_on_ready() -> None:
    t = _ReflectingTransport(screen_codes=[32] * 1000)   # reset done, no READY.
    with pytest.raises(TimeoutError, match="did not reach READY"):
        run_prg_via_sys(t, CC65_PRG, boot_timeout=0.5)
    assert not t.injected_keys


# --- #633: the sentinel write under a MemoryPolicy ---------------------------

class _PolicyTransport(_ReflectingTransport):
    """A fake that enforces ``memory_policy`` the way the real transports do."""

    def __init__(self, *a, policy=None, **k):
        super().__init__(*a, **k)
        self.memory_policy = policy

    def write_memory(self, addr, data, *, override=None):
        if self.memory_policy is not None:
            self.memory_policy.check_write(addr, len(data), override=override)
        super().write_memory(addr, data, override=override)


def test_reset_sentinel_write_is_not_refused_by_a_deny_policy() -> None:
    from c64_test_harness.memory_policy import MemoryPolicy, UnknownPolicy

    t = _PolicyTransport(
        screen_codes=_ready_screen(),
        policy=MemoryPolicy(unknown=UnknownPolicy.DENY),
    )
    # Before this change the sentinel write raised here, before the reset.
    # (Whatever the body write does under DENY is the same as before.)
    try:
        run_prg_via_sys(t, CC65_PRG)
    except Exception:
        pass
    assert t.reset_calls, "the sentinel write was refused before the reset"
    assert any(a == 0x00FE for a, _ in t.written_memory)


def test_reset_sentinel_write_does_not_warn_under_a_warn_policy() -> None:
    import warnings
    from c64_test_harness.memory_policy import MemoryPolicy, UnknownPolicy

    class _Recording(_PolicyTransport):
        warned_addrs: list = []

        def write_memory(self, addr, data, *, override=None):
            with warnings.catch_warnings(record=True) as w:
                warnings.simplefilter("always")
                super().write_memory(addr, data, override=override)
            if addr == 0x00FE and w:
                self.warned_addrs.append(str(w[0].message))

    t = _Recording(
        screen_codes=_ready_screen(),
        policy=MemoryPolicy(unknown=UnknownPolicy.WARN),
    )
    t.warned_addrs = []
    try:
        run_prg_via_sys(t, CC65_PRG)
    except Exception:
        pass
    assert any(a == 0x00FE for a, _ in t.written_memory)
    assert t.warned_addrs == []


# --- #633: the boot_timeout budget is split, not doubled ----------------------

class _SlowBootTransport(_ReflectingTransport):
    """Device time on the fake clock: the watch window reports 'booted' once
    ``boot_after`` seconds have passed since the reset, and READY. is on
    screen from ``ready_after`` seconds."""

    def __init__(self, clock, *, boot_after, ready_after):
        super().__init__(screen_codes=[32] * 1000)
        self.clock = clock
        self.boot_after = boot_after
        self.ready_after = ready_after
        self.reset_at = None

    def reset(self, *a, **k):
        self.reset_at = self.clock.now
        super().reset(*a, **k)

    def read_memory(self, addr, length):
        if addr == 0x00A0 and length == 0x5F:
            win = bytearray(0x5F)
            if self.clock.now - self.reset_at >= self.boot_after:
                win[2] = 0x01
            else:
                win[0xFE - 0xA0] = 0xA5
            return bytes(win)
        return super().read_memory(addr, length)

    def read_screen_codes(self):
        if self.clock.now - self.reset_at >= self.ready_after:
            return _ready_screen()
        return [32] * 1000


def _slow_boot(monkeypatch, *, boot_after, ready_after):
    from c64_test_harness import memory as _memory, screen as _screen

    clock = _FakeClock()
    for mod in (_execute, _memory, _screen):
        monkeypatch.setattr(mod, "time", clock)
    return _SlowBootTransport(clock, boot_after=boot_after, ready_after=ready_after)


def test_ready_may_appear_late_inside_what_is_left_of_boot_timeout(monkeypatch) -> None:
    # The boot polls use 1 s of a 10 s budget; READY. at 5 s is inside it.
    t = _slow_boot(monkeypatch, boot_after=1.0, ready_after=5.0)
    assert run_prg_via_sys(t, CC65_PRG, boot_timeout=10.0, settle_after_ready=0) == 2061


def test_ready_after_the_whole_boot_timeout_is_a_timeout(monkeypatch) -> None:
    # boot at 1 s, READY. at 10.5 s: past the 10 s total, though within
    # 10 s of the end of the boot polls.
    t = _slow_boot(monkeypatch, boot_after=1.0, ready_after=10.5)
    with pytest.raises(TimeoutError, match="did not reach READY"):
        run_prg_via_sys(t, CC65_PRG, boot_timeout=10.0, settle_after_ready=0)
    assert not t.injected_keys
