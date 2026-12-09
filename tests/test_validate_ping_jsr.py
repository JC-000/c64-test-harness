"""validate_ping.py drives its 6502 routines through ``execute.jsr`` (#597).

The script is Linux-only (tap networking) and is never run here. It is loaded
by path and its routine wrappers are driven against a fake binary-monitor
transport that records every command. No VICE, no device.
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


class FakeMonitor(MockTransport):
    """Records monitor commands; a resume 'runs' the routine to its checkpoint."""

    def __init__(self, hang: bool = False):
        super().__init__()
        self.regs = dict(_PARKED)
        self.log: list[tuple] = []
        self.hang = hang
        self._cps: dict[int, int] = {}
        self._n = 0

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
        if not self.hang:
            self.regs.update(_AFTER)
            self.regs["PC"] = 0x0337

    def wait_for_stopped(self, timeout=None):
        if self.hang:
            raise TransportTimeout("No stopped event")
        return self.regs["PC"]

    def restores(self):
        return [c[1] for c in self.log
                if c[0] == "set_registers" and c[1].get("PC") != 0x0334]


def test_pp_write_restores_parked_cpu(vp):
    t = FakeMonitor()
    vp.pp_write(t, 0x0104, 0x0D85)
    assert t.restores() == [{k: _PARKED[k] for k in ("PC", "SP", "FL", "A", "X", "Y")}]
    assert t.regs["PC"] == _PARKED["PC"] and t.regs["SP"] == _PARKED["SP"]


def test_pp_read_restores_and_returns_chip_value(vp):
    t = FakeMonitor()
    t.memory[0xC081] = [0x0E, 0x63]
    assert vp.pp_read(t, 0x0000) == 0x630E
    assert len(t.restores()) == 1
    assert t.regs["FL"] == _PARKED["FL"]


def test_tx_rx_restores_and_reads_frame(vp):
    t = FakeMonitor()
    t.memory[vp.RESULT] = [0x01]
    t.memory[vp.RX_META] = [0, 0, 4, 0]
    t.memory[vp.RX_BUF] = [1, 2, 3, 4]
    assert vp.tx_rx(t, b"\x00" * 4, timeout=7)[:4] == bytes([1, 2, 3, 4])
    assert len(t.restores()) == 1


def test_rx_only_restores(vp):
    t = FakeMonitor()
    t.memory[vp.RESULT] = [0xFF]
    assert vp.rx_only(t, timeout=3) is None
    assert len(t.restores()) == 1


@pytest.mark.parametrize("call, expected", [
    (lambda vp, t: vp.pp_write(t, 0x0104, 1), 10.0),
    (lambda vp, t: vp.pp_read(t, 0x0000), 10.0),
    (lambda vp, t: vp.tx_rx(t, b"\x00\x00", timeout=42), 42),
    (lambda vp, t: vp.rx_only(t, timeout=17), 17),
])
def test_wait_budget_is_what_the_old_helper_used(vp, call, expected):
    waits = []
    t = FakeMonitor()
    real = t.wait_for_stopped

    def spy(timeout=None):
        waits.append(timeout)
        return real(timeout)

    t.wait_for_stopped = spy
    call(vp, t)
    # The old private helper defaulted to 10 s; execute.jsr defaults to 5 s.
    assert waits == [expected]


def test_timeout_surfaces_and_restores_nothing(vp):
    t = FakeMonitor(hang=True)
    with pytest.raises(TransportTimeout):
        vp.tx_rx(t, b"\x00\x00", timeout=1)
    assert t.restores() == []
    assert t._cps == {}  # checkpoint still deleted
