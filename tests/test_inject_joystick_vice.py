"""Live VICE test: ``inject_joystick`` reaches what the 6510 reads (#558).

A program on the 6510 copies CIA1 ``$DC00`` (control port 2) and ``$DC01``
(port 1) into RAM in a loop; the host injects and reads the RAM copy, so the
value shown is what running code saw, not a host-side peek (CLAUDE.md, "The
binary monitor halts the CPU wherever it likes").  The program disables the
KERNAL IRQ keyboard scan and makes both CIA ports inputs first, so the scan
does not drive the lines under test.

Shown: both ports, active-high in / active-low at the CIA, port 1 and port 2
independent, and the refusal on an instance launched without
``ViceConfig(joyport_io_simulation=...)``.

Requires ``x64sc`` on PATH.
"""

from __future__ import annotations

import time

import pytest

from c64_test_harness import goto, wait_for_memory
from c64_test_harness.backends.vice_binary import ViceJoyportNotAttachedError
from c64_test_harness.backends.vice_lifecycle import ViceConfig
from c64_test_harness.backends.vice_manager import ViceInstanceManager
from c64_test_harness.screen import wait_for_text

pytestmark = pytest.mark.vice_live

CODE = 0xC000
SEEN2 = 0xC300  # copy of $DC00 (port 2)
SEEN1 = 0xC301  # copy of $DC01 (port 1)
# SEI; LDA #0; STA $DC02; STA $DC03; loop: LDA $DC00; STA $C300;
# LDA $DC01; STA $C301; JMP loop
PROGRAM = bytes([
    0x78, 0xA9, 0x00, 0x8D, 0x02, 0xDC, 0x8D, 0x03, 0xDC,
    0xAD, 0x00, 0xDC, 0x8D, 0x00, 0xC3,
    0xAD, 0x01, 0xDC, 0x8D, 0x01, 0xC3,
    0x4C, 0x09, 0xC0,
])
LINES = 0x1F  # the five joystick lines in bits 0-4


@pytest.fixture(scope="module")
def vice_mgr():
    cfg = ViceConfig(warp=True, sound=False, joyport_io_simulation=True)
    with ViceInstanceManager(config=cfg) as mgr:
        yield mgr


def _start_reader(t) -> None:
    wait_for_text(t, "READY.", timeout=30.0)
    t.write_memory(CODE, PROGRAM)
    t.write_memory(SEEN2, bytes([0xE0, 0xE0]))  # low five bits 0: no case reads that
    goto(t, CODE)


def _seen(t, addr: int, expected_low5: int) -> int | None:
    got = wait_for_memory(
        t, addr, lambda b: (b[0] & LINES) == expected_low5, timeout=10.0
    )
    return None if got is None else got[0]


CASES = [
    (0x00, 0x1F),  # idle: all lines high
    (0x01, 0x1E),  # up
    (0x02, 0x1D),  # down
    (0x04, 0x1B),  # left
    (0x08, 0x17),  # right
    (0x10, 0x0F),  # fire
    (0x15, 0x0A),  # up + left + fire
]


@pytest.mark.parametrize("port,addr,other", [(2, SEEN2, SEEN1), (1, SEEN1, SEEN2)])
def test_injected_value_is_what_the_6510_reads(vice_mgr, port, addr, other) -> None:
    with vice_mgr.instance() as vm:
        t = vm.transport
        _start_reader(t)
        for value, low5 in CASES:
            t.inject_joystick(port, value)
            assert _seen(t, addr, low5) is not None, (
                f"port {port}: injected {value:#04x}, 6510 never read low bits "
                f"{low5:#04x} (last {t.read_memory(addr, 1)[0]:#04x})"
            )
        # The other port was never injected: still idle.
        t.inject_joystick(port, 0x01)
        assert _seen(t, addr, 0x1E) is not None
        assert _seen(t, other, 0x1F) is not None, (
            "a port nobody injected must read idle (the manager releases "
            "the simulated lines at launch)"
        )


def test_a_fresh_instance_reads_idle(vice_mgr) -> None:
    with vice_mgr.instance() as vm:
        t = vm.transport
        _start_reader(t)
        assert _seen(t, SEEN2, 0x1F) is not None
        assert _seen(t, SEEN1, 0x1F) is not None


def test_both_ports_hold_independent_state(vice_mgr) -> None:
    with vice_mgr.instance() as vm:
        t = vm.transport
        _start_reader(t)
        t.inject_joystick(1, 0x10)
        t.inject_joystick(2, 0x08)
        assert _seen(t, SEEN1, 0x0F) is not None
        assert _seen(t, SEEN2, 0x17) is not None


def test_refused_on_an_instance_without_the_device() -> None:
    with ViceInstanceManager(config=ViceConfig(warp=True, sound=False)) as mgr:
        with mgr.instance() as vm:
            for port in (1, 2):
                with pytest.raises(ViceJoyportNotAttachedError, match="joyport_io_simulation"):
                    vm.transport.inject_joystick(port, 0x01)


# --- per-port option (#558 review): port 2 alone leaves the keyboard clean ---

KBD_CURRENT_KEY = 0x00CB   # $40 = no key
KBD_SHIFT_FLAGS = 0x028D   # 0 = no SHIFT / C= / CTRL


@pytest.fixture(scope="module")
def port2_mgr():
    cfg = ViceConfig(warp=True, sound=False, joyport_io_simulation=(2,))
    with ViceInstanceManager(config=cfg) as mgr:
        yield mgr


def test_port2_only_keeps_the_guest_keyboard_clean(port2_mgr) -> None:
    with port2_mgr.instance() as vm:
        t = vm.transport
        _start_reader(t)
        assert _seen(t, SEEN2, 0x1F) is not None  # port 2 idle
        # Let the KERNAL scan run with nothing pressed, then look.
        wait_for_memory(t, KBD_CURRENT_KEY, 0x40, timeout=5.0)
        time.sleep(0.5)
        assert t.read_memory(KBD_CURRENT_KEY, 1)[0] == 0x40
        assert t.read_memory(KBD_SHIFT_FLAGS, 1)[0] == 0x00


def test_port2_only_injects_port_2_and_refuses_port_1(port2_mgr) -> None:
    with port2_mgr.instance() as vm:
        t = vm.transport
        _start_reader(t)
        t.inject_joystick(2, 0x10)
        assert _seen(t, SEEN2, 0x0F) is not None
        with pytest.raises(ViceJoyportNotAttachedError, match="port 1"):
            t.inject_joystick(1, 0x10)
