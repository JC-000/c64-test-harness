"""Live U64: a PRG body that reaches under BASIC ROM arrives intact (issue #532).

``run_prg_via_sys`` writes the whole body but cannot read back the part under
ROM (the host sees ROM there), so it skips that range with a WARNING.  This
module proves the skipped bytes actually landed in RAM: the PRG's own code
banks BASIC out (``$01 = $35``), copies ``$A000-$A0FF`` -- the RAM under
BASIC -- to ``$C200-$C2FF``, restores ``$01`` and returns to BASIC, and the
host then reads the copy from plain RAM.

The PRG loads at ``$9F00`` (code first, then a patterned fill running to
``$A0FF``), so the body straddles ``$A000``: a checked span below and a
skipped span above.  Entry is explicit (``sys_addr=0x9F00``, no BASIC stub).

Gates (all unset -> the module skips cleanly):

* ``ROMSHADOW_LIVE=1`` -- master switch.
* ``U64_HOST``         -- the device (no IPs are committed).

No configuration item is written (``reselect_cartridge=False``); the machine
is reset and RAM is written, which ``U64_HOST`` alone permits (#333).  The
``DeviceLock`` is held by the autouse conftest guard and ``create_manager``.
Never: ``poweroff``, ``reboot``, ``save_config_to_flash``.

Run on a U64E (not run when this was written)::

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
END = 0x0A100                     # exclusive: body covers $9F00-$A0FF
COPY_DST = 0xC200
DONE = 0xC1F0                     # run counter, bumped when the copy finished

CODE = bytes([
    0x78,                         # SEI
    0xA9, 0x35, 0x85, 0x01,       # LDA #$35 / STA $01   (BASIC + KERNAL out)
    0xA2, 0x00,                   # LDX #0
    0xBD, 0x00, 0xA0,             # loop: LDA $A000,X
    0x9D, COPY_DST & 0xFF, COPY_DST >> 8,   # STA $C200,X
    0xE8,                         # INX
    0xD0, 0xF7,                   # BNE loop (-9)
    0xA9, 0x37, 0x85, 0x01,       # LDA #$37 / STA $01
    0xEE, DONE & 0xFF, DONE >> 8,  # INC DONE
    0x58,                         # CLI
    0x60,                         # RTS
])


def _body() -> bytes:
    out = bytearray(CODE)
    out += bytes(0x40 - len(out))                     # pad code to $9F40
    out += bytes((i * 13 + 5) & 0xFF for i in range(END - LOAD - len(out)))
    return bytes(out)


BODY = _body()
PRG = bytes([LOAD & 0xFF, LOAD >> 8]) + BODY


@pytest.fixture(scope="module")
def target():
    with create_manager(backend="u64", u64_hosts=_HOST, lock_timeout=600.0) as mgr:
        with mgr.instance() as tgt:
            yield tgt


def test_bytes_under_basic_rom_arrive_in_ram(target, caplog):
    t = target.transport
    assert len(BODY) == 0x200 and len(CODE) < 0x40
    write_bytes(t, DONE, b"\x00")
    with caplog.at_level(logging.WARNING):
        run_prg_via_sys(target, PRG, sys_addr=LOAD, reselect_cartridge=False)
    assert any("$A000-$A0FF (BASIC ROM)" in r.getMessage()
               for r in caplog.records), "the skipped range must be logged"

    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if read_bytes(t, DONE, 1)[0] != 0:
            break
        time.sleep(0.25)
    else:
        pytest.fail("the PRG never finished its copy ($C1F0 stayed 0)")

    copied = read_bytes(t, COPY_DST, 0x100)
    want = BODY[0xA000 - LOAD:]
    assert copied == want, (
        "bytes written under BASIC ROM did not arrive in RAM: first "
        f"difference at offset {next(i for i in range(256) if copied[i] != want[i])}"
    )
