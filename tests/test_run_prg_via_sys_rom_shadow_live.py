"""Live U64: PRG bodies that reach under BASIC and KERNAL ROM arrive intact (#532).

``run_prg_via_sys`` writes the whole body but cannot read back the part under
ROM (a host read at the default map returns ROM there -- asserted below, not
assumed), so it skips that range with a WARNING.  This module proves the
skipped bytes actually landed in RAM: the PRG's own 6510 code banks the ROM
out, copies the RAM underneath to plain RAM, restores ``$01`` and returns to
BASIC, and the host reads the copy.

Three legs, one run each:

* BASIC leg: PRG at ``$9F00`` (code, fixed filler to ``$9FFF``, then 256
  random bytes at ``$A000-$A0FF``).  ``$01 = $36`` (BASIC out, KERNAL and I/O
  in) so no interrupt or NMI vector goes through uninitialised RAM.
* KERNAL leg: a second PRG of 256 random bytes at ``$E000-$E0FF``, started
  with ``reset=False`` at the first PRG's second routine, which does SEI,
  ``$01 = $35`` (KERNAL out), copy, ``$01 = $37``, CLI.

* RESET leg: a body that STARTS at ``$A000`` (so no head is written before
  the ROM-shadowed span), loaded with ``reset=True``.  Only the settle sleep
  in front of the second under-ROM write protects it from the reset's own RAM
  test (#633).  The copy routine left at ``$9F00`` by the BASIC leg survives
  the reset (the KERNAL RAM test restores every byte below ``$A000``), is
  host-read against ``CODE_BASIC`` before the SYS, and copies the same 256
  bytes to ``$C200``.  The done flag (``$C1F0``) and buffer (``$C200``) live
  above the ``$0000-$03FF`` area a reset clears, so they are zeroed on the
  host before the call and stay zero until the routine runs.

The under-ROM bytes come from ``os.urandom`` per run: RAM under ROM is not
cleared by a reset, so a fixed payload from an earlier run could be copied
back and pass without this run's writes landing.

While KERNAL is banked out SEI does not mask an NMI, and the NMI vector at
``$FFFA`` is uninitialised RAM for the few milliseconds of the copy;
accepted.

Gates (all unset -> the module skips cleanly):

* ``ROMSHADOW_LIVE=1`` -- master switch.
* ``U64_HOST``         -- the device (no IPs are committed).

The test writes no configuration item (``reselect_cartridge=False``); the
manager's entry baseline may reset config items to their defaults when it
acquires the device.  The machine is reset and RAM is written, which
``U64_HOST`` alone permits (#333).  The ``DeviceLock`` is held by the autouse
conftest guard and ``create_manager``.
Never: ``poweroff``, ``reboot``, ``save_config_to_flash``.

Device record: on a U64 Elite (3.15a development build, 2026-12-14) the
module failed once at an early head (the byte at ``$A000`` read ``$55``),
passed 3 of 3 at the next head, and passed 3 of 3 on the final head with the
reset leg.  Unpaired; the cause (the old prompt readable about 2.19 s
after the reset call, so the `READY.` wait returned early) was measured
separately and fixed in PR #654 (#633).  Not run on C64 Ultimate hardware.  Run on a
U64E (the 6502 bytes below are hand-assembled)::

    ROMSHADOW_LIVE=1 U64_HOST=<u64e address> \\
        ~/.local/share/c64-test-harness/venv/bin/pytest \\
        tests/test_run_prg_via_sys_rom_shadow_live.py -v
"""

from __future__ import annotations

import logging
import os
import time

import pytest

from c64_test_harness import create_manager, run_prg_via_sys
from c64_test_harness.memory import read_bytes, write_bytes

_HOST = os.environ.get("U64_HOST")

pytestmark = [
    pytest.mark.skipif(not os.environ.get("ROMSHADOW_LIVE"),
                       reason="ROMSHADOW_LIVE not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
]

LOAD = 0x9F00
ENTRY_BASIC = 0x9F00
ENTRY_KERNAL = 0x9F80
DONE_BASIC = 0xC1F0              # bumped when a leg's copy finished
DONE_KERNAL = 0xC1F1
DST_BASIC = 0xC200
DST_KERNAL = 0xC300

CODE_BASIC = bytes([
    0xA9, 0x36,                   # 9F00 LDA #$36   BASIC out, KERNAL/IO in
    0x85, 0x01,                   # 9F02 STA $01
    0xA2, 0x00,                   # 9F04 LDX #$00
    0xBD, 0x00, 0xA0,             # 9F06 loop: LDA $A000,X
    0x9D, 0x00, 0xC2,             # 9F09 STA $C200,X
    0xE8,                         # 9F0C INX
    0xD0, 0xF7,                   # 9F0D BNE loop   (-9 -> 9F06)
    0xA9, 0x37,                   # 9F0F LDA #$37
    0x85, 0x01,                   # 9F11 STA $01
    0xEE, 0xF0, 0xC1,             # 9F13 INC $C1F0
    0x60,                         # 9F16 RTS (back to BASIC's SYS)
])

CODE_KERNAL = bytes([
    0x78,                         # 9F80 SEI        before KERNAL goes out
    0xA9, 0x35,                   # 9F81 LDA #$35   BASIC + KERNAL out, I/O in
    0x85, 0x01,                   # 9F83 STA $01
    0xA2, 0x00,                   # 9F85 LDX #$00
    0xBD, 0x00, 0xE0,             # 9F87 loop: LDA $E000,X
    0x9D, 0x00, 0xC3,             # 9F8A STA $C300,X
    0xE8,                         # 9F8D INX
    0xD0, 0xF7,                   # 9F8E BNE loop   (-9 -> 9F87)
    0xA9, 0x37,                   # 9F90 LDA #$37
    0x85, 0x01,                   # 9F92 STA $01
    0xEE, 0xF1, 0xC1,             # 9F94 INC $C1F1
    0x58,                         # 9F97 CLI
    0x60,                         # 9F98 RTS
])


_KERNAL_OFF = ENTRY_KERNAL - LOAD
_FILLER_START = _KERNAL_OFF + len(CODE_KERNAL)


def _prg_basic(nonce: bytes) -> bytes:
    """$9F00-$A0FF: both routines, fixed filler to $9FFF, nonce at $A000."""
    out = bytearray(0x100)
    out[0:len(CODE_BASIC)] = CODE_BASIC
    out[0x80:0x80 + len(CODE_KERNAL)] = CODE_KERNAL
    for i in range(_FILLER_START, 0x100):
        out[i] = (i * 13 + 5) & 0xFF
    return bytes([LOAD & 0xFF, LOAD >> 8]) + bytes(out) + nonce


def _check_layout() -> None:
    """Runs at import: both routines intact, and no overlap with each other
    or the filler."""
    body = _prg_basic(bytes(0x100))[2:]
    assert len(CODE_BASIC) <= _KERNAL_OFF, "BASIC routine overlaps the KERNAL one"
    assert body[:len(CODE_BASIC)] == CODE_BASIC
    assert body[_KERNAL_OFF:_KERNAL_OFF + len(CODE_KERNAL)] == CODE_KERNAL, (
        "KERNAL routine was overwritten (by the filler?)")
    assert _FILLER_START >= _KERNAL_OFF + len(CODE_KERNAL)
    assert _FILLER_START < 0x100 and len(body) == 0x200


_check_layout()


def _prg_kernal(nonce: bytes) -> bytes:
    return bytes([0x00, 0xE0]) + nonce


@pytest.fixture(scope="module")
def target():
    with create_manager(backend="u64", u64_hosts=_HOST, lock_timeout=600.0) as mgr:
        with mgr.instance() as tgt:
            yield tgt


def _wait_done(t, addr: int) -> None:
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if read_bytes(t, addr, 1)[0] != 0:
            return
        time.sleep(0.25)
    pytest.fail(f"the PRG never finished its copy (${addr:04X} stayed 0)")


def _first_diff(a: bytes, b: bytes) -> int:
    return next((i for i in range(min(len(a), len(b))) if a[i] != b[i]), -1)


def test_bytes_under_basic_and_kernal_rom_arrive_in_ram(target, caplog):
    t = target.transport
    nonce_a = os.urandom(0x100)
    nonce_e = os.urandom(0x100)
    write_bytes(t, DONE_BASIC, b"\x00\x00")
    write_bytes(t, DST_BASIC, bytes(0x100))
    write_bytes(t, DST_KERNAL, bytes(0x100))

    # BASIC leg (resets first)
    with caplog.at_level(logging.WARNING):
        run_prg_via_sys(target, _prg_basic(nonce_a), sys_addr=ENTRY_BASIC,
                        reselect_cartridge=False)
    assert any("$A000-$A0FF (BASIC ROM)" in r.getMessage()
               for r in caplog.records), "the skipped range must be logged"
    _wait_done(t, DONE_BASIC)
    # The premise: a bodyless host read at the default map sees ROM, not the
    # nonce that was just written there.
    host_a = read_bytes(t, 0xA000, 0x100)
    assert host_a != nonce_a, "host read of $A000 returned the payload: no ROM shadow"
    copied = read_bytes(t, DST_BASIC, 0x100)
    assert copied == nonce_a, (
        "bytes written under BASIC ROM did not arrive in RAM: first "
        f"difference at offset {_first_diff(copied, nonce_a)}"
    )

    # KERNAL leg: new body at $E000, started in the first PRG's second routine
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        run_prg_via_sys(target, _prg_kernal(nonce_e), sys_addr=ENTRY_KERNAL,
                        reset=False, reselect_cartridge=False)
    assert any("$E000-$E0FF (KERNAL ROM)" in r.getMessage()
               for r in caplog.records)
    _wait_done(t, DONE_KERNAL)
    host_e = read_bytes(t, 0xE000, 0x100)
    assert host_e != nonce_e, "host read of $E000 returned the payload: no ROM shadow"
    copied = read_bytes(t, DST_KERNAL, 0x100)
    assert copied == nonce_e, (
        "bytes written under KERNAL ROM did not arrive in RAM: first "
        f"difference at offset {_first_diff(copied, nonce_e)}"
    )

    # RESET leg: body starting at $A000, reset=True.  Separate block, same
    # function: it reuses the routine at $9F00 left by the BASIC leg, so it
    # cannot stand alone.
    rom_byte = host_a[0]
    nonce_c = os.urandom(0x100)
    while nonce_c[0] in (0x55, rom_byte) or nonce_c == nonce_a:
        nonce_c = os.urandom(0x100)
    write_bytes(t, DONE_BASIC, b"\x00")
    write_bytes(t, DST_BASIC, bytes(0x100))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        run_prg_via_sys(target, bytes([0x00, 0xA0]) + nonce_c,
                        sys_addr=ENTRY_BASIC, reset=True,
                        reselect_cartridge=False)
    assert any("$A000-$A0FF (BASIC ROM)" in r.getMessage()
               for r in caplog.records), "the skipped range must be logged"
    routine = read_bytes(t, LOAD, len(CODE_BASIC))
    rd = _first_diff(routine, CODE_BASIC)
    assert rd == -1, (
        "the copy routine at $9F00 did not survive the reset: first "
        f"difference at offset {rd}, read ${routine[rd]:02X}, "
        f"expected ${CODE_BASIC[rd]:02X}"
    )
    _wait_done(t, DONE_BASIC)
    copied = read_bytes(t, DST_BASIC, 0x100)
    off = _first_diff(copied, nonce_c)
    assert copied == nonce_c, (
        "bytes under BASIC ROM from a body starting at $A000 (reset=True) "
        f"did not arrive in RAM: first difference at offset {off}, read "
        f"${copied[off]:02X}, expected ${nonce_c[off]:02X}"
    )
