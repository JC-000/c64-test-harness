"""Commands to the UCI control target (issue #594), offline.

Functional: ``uci_control_command`` runs over a real ``Ultimate64Transport``
and ``Ultimate64Client`` whose ``_request`` is a recorder with a 64 KiB
memory behind it. When the ``SYS`` is typed, the uploaded routine is executed
by the 6502 + UCI model the other UCI tests use (``_WindowUci``), in front of
a small model of the control target: target 4 and IDENTIFY (``$01``) as read
from firmware source (1541ultimate upstream master 9709c50b2,
``control_target.cc`` / ``control_target.h``); every other command number
answers what the test scripts for it. So the bytes that reach ``$DF1D`` are
the routine's own, and the status and reply come back through the routine's
drains.

Safety: the ``DeviceLock`` is required before anything is read or written;
a transport that is not an Ultimate's is refused; a command other than
IDENTIFY needs ``allow_unlisted=True`` exactly; a reply too long for the
buffer is an error, not an empty answer; nothing is POSTed, so the call
costs no ``/Temp`` attachment on leak-prone firmware.

No device, no VICE. The host is a documentation address; nothing is sent.
"""
from __future__ import annotations

import time

import pytest

from c64_test_harness import uci_network as u
from c64_test_harness.backends.device_lock import DeviceLock
from c64_test_harness.backends.ultimate64 import Ultimate64Transport
from c64_test_harness.backends.ultimate64_client import Ultimate64Client
from c64_test_harness.transport import TimeoutError as HarnessTimeout
from c64_test_harness.uci_network import (
    CMD_PUSH,
    TARGET_CONTROL,
    UCI_CMD_DATA_REG,
    UCI_CONTROL_STATUS_REG,
    UCI_IDENTIFIER,
    UCIError,
    UCIInterfaceAbsentError,
)
from test_uci_reply_valid_wait import _WindowUci

_HOST = "198.51.100.9"  # TEST-NET-2; nothing is there, nothing is sent.
IDENT = b"CONTROL TARGET V1.1"


class _ControlTargetUci(_WindowUci):
    """``_WindowUci`` whose reply is chosen at PUSH from the command bytes.

    The control target as read: target 4; ``$01`` answers its identification
    with ``00,OK``; a command the test scripted answers that; any other
    answers ``21,UNKNOWN COMMAND``. A command for another target gets a
    marker status no firmware sends, so a routine that addresses the wrong
    target cannot pass for one that addressed this one.
    """

    def __init__(self, device: "_Device") -> None:
        super().__init__(b"")
        self.device = device

    def write(self, addr: int, val: int) -> None:
        if addr == UCI_CONTROL_STATUS_REG and (val & 0xFF) == CMD_PUSH:
            cmd = list(self.cmd_bytes)
            self.device.commands.append(bytes(cmd))
            data, status = b"", b"21,UNKNOWN COMMAND"
            if len(cmd) < 2 or cmd[0] != TARGET_CONTROL:
                status = b"99,FAKE: NOT THE CONTROL TARGET"
            elif cmd[1] == 0x01:
                data, status = IDENT, b"00,OK"
            elif cmd[1] in self.device.extra:
                data, status = self.device.extra[cmd[1]]
            self._reply_data = list(data)
            self._reply_status = list(status)
            self.push_error = self.device.push_error
        super().write(addr, val)


class _Device:
    """The REST side: memory, the identifier, and a 6510 that runs the
    routine when the ``SYS`` lands in the keyboard buffer."""

    def __init__(self, *, identifier: int = UCI_IDENTIFIER, runs: bool = True,
                 push_error: bool = False) -> None:
        self.mem = bytearray(0x10000)
        self.identifier = identifier
        self.runs = runs
        self.push_error = push_error
        self.calls: list[tuple[str, str]] = []
        self.commands: list[bytes] = []
        self.extra: dict[int, tuple[bytes, bytes]] = {}

    def __call__(self, method, path, *, body=None, content_type=None, query=None, **kw):
        self.calls.append((method, path))
        if path == "/v1/machine:readmem":
            addr, n = int(query["address"], 16), int(query["length"])
            if addr == UCI_CMD_DATA_REG:
                return 200, bytes([self.identifier]) * n
            return 200, bytes(self.mem[addr:addr + n])
        if path == "/v1/machine:writemem" and method == "PUT":
            addr, data = int(query["address"], 16), bytes.fromhex(query["data"])
            if not 0xDF00 <= addr <= 0xDFFF:
                self.mem[addr:addr + len(data)] = data
            if addr == 0x00C6 and self.runs:
                typed = bytes(self.mem[0x0277:0x0277 + data[0]])
                assert typed == b"\x8dSYS49152\r"
                cpu = _ControlTargetUci(self)
                cpu.mem[:] = self.mem
                cpu.run(max_steps=3_000_000)
                self.mem[:] = cpu.mem
            return 200, b""
        if path.startswith("/v1/configs/"):
            return 200, b'{"errors": []}'
        return 200, b""

    def sent(self, method: str) -> int:
        return sum(1 for m, _ in self.calls if m == method)


@pytest.fixture
def sleeps(monkeypatch):
    taken: list[float] = []
    monkeypatch.setattr(u.time, "sleep", taken.append)
    return taken


@pytest.fixture
def held(tmp_path):
    lock = DeviceLock(_HOST, lock_dir=tmp_path / "locks", heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    yield lock
    if lock.held:
        lock.release()


def _u64(device: _Device) -> Ultimate64Transport:
    client = Ultimate64Client(_HOST, write_mem_query_threshold=128,
                              warn_unlocked=False, temp_hygiene=False)
    client._request = device  # type: ignore[method-assign]
    return Ultimate64Transport(host=_HOST, client=client)


PATHS = pytest.mark.parametrize("turbo", [False, True], ids=["plain", "turbo"])


# --------------------------------------------------------------------------- #
# The command that reaches the device, and what comes back                    #
# --------------------------------------------------------------------------- #

@PATHS
def test_identify_sends_target_4_command_1_and_returns_status_and_reply(sleeps, held, turbo):
    dev = _Device()
    reply = u.uci_control_command(_u64(dev), u.CTRL_CMD_IDENTIFY, turbo_safe=turbo)
    assert dev.commands == [bytes([0x04, 0x01])]
    assert reply == u.UCIControlReply(0x01, "00,OK", IDENT)
    assert reply.ok and reply.status_code == 0
    # Zero /Temp attachments: nothing carried a body.
    assert dev.sent("POST") == 0
    # The routine that ran is the fenced one exactly when asked for.
    fence = bytes(u._build_fence())
    assert (fence in bytes(dev.mem[0xC000:0xC200])) is turbo


def test_a_status_other_than_ok_is_returned_not_raised(sleeps, held):
    dev = _Device()
    reply = u.uci_control_command(_u64(dev), 0x7E, allow_unlisted=True)
    assert dev.commands == [bytes([0x04, 0x7E])]
    assert reply.status == "21,UNKNOWN COMMAND"
    assert reply.status_code == 21 and not reply.ok
    assert reply.data == b""


def test_parameters_follow_the_command_byte(sleeps, held):
    dev = _Device()
    dev.extra[0x7D] = (b"\x01\x02\x00\xff", b"")
    reply = u.uci_control_command(_u64(dev), 0x7D, [0x10, 0x00, 0xFF], allow_unlisted=True)
    assert dev.commands == [bytes([0x04, 0x7D, 0x10, 0x00, 0xFF])]
    # Binary reply data comes back as it was; an empty status is not "ok".
    assert reply.data == b"\x01\x02\x00\xff"
    assert reply.status == "" and reply.status_code is None and not reply.ok


def test_each_call_reads_its_own_reply_not_the_previous_one(sleeps, held):
    dev = _Device()
    dev.extra[0x7C] = (b"", b"00,OK")
    t = _u64(dev)
    assert u.uci_control_command(t, u.CTRL_CMD_IDENTIFY).data == IDENT
    again = u.uci_control_command(t, 0x7C, allow_unlisted=True)
    assert again.data == b"" and again.status == "00,OK"


# --------------------------------------------------------------------------- #
# The reply buffer is 255 bytes: more is an error, never an empty answer      #
# --------------------------------------------------------------------------- #

def _blob(n: int) -> bytes:
    return bytes((i * 13 + 5) & 0xFF or 1 for i in range(n))


@PATHS
def test_a_255_byte_reply_comes_back_whole(sleeps, held, turbo):
    dev = _Device()
    dev.extra[0x7B] = (_blob(255), b"00,OK")
    reply = u.uci_control_command(_u64(dev), 0x7B, allow_unlisted=True, turbo_safe=turbo)
    assert reply.data == _blob(255) and reply.ok


@PATHS
@pytest.mark.parametrize("n", [256, 257, 300, 512, 600])
def test_a_reply_of_256_bytes_or_more_is_an_error_not_an_empty_answer(sleeps, held, turbo, n):
    dev = _Device()
    dev.extra[0x7B] = (_blob(n), b"00,OK")
    with pytest.raises(UCIError, match="255"):
        u.uci_control_command(_u64(dev), 0x7B, allow_unlisted=True, turbo_safe=turbo)


@PATHS
def test_the_overflow_count_is_opt_in_and_leaves_the_default_routine_alone(turbo):
    default = u.build_uci_command(target=TARGET_CONTROL, cmd=0x01, turbo_safe=turbo)
    off = u.build_uci_command(target=TARGET_CONTROL, cmd=0x01, turbo_safe=turbo,
                              count_reply_overflow=False)
    on = u.build_uci_command(target=TARGET_CONTROL, cmd=0x01, turbo_safe=turbo,
                             count_reply_overflow=True)
    assert default == off
    assert len(on) - len(off) == (5 if turbo else 3)


def test_an_empty_reply_is_still_an_empty_reply(sleeps, held):
    """The other side of the boundary: zero bytes is an answer."""
    dev = _Device()
    dev.extra[0x7B] = (b"", b"00,OK")
    assert u.uci_control_command(_u64(dev), 0x7B, allow_unlisted=True).data == b""


# --------------------------------------------------------------------------- #
# Refused before anything is sent                                             #
# --------------------------------------------------------------------------- #

def test_without_the_device_lock_nothing_is_sent(sleeps):
    dev = _Device()
    with pytest.raises(u.UCILockError, match="DeviceLock"):
        u.uci_control_command(_u64(dev), u.CTRL_CMD_IDENTIFY)
    assert dev.calls == [] and sleeps == []


def test_a_lock_on_another_device_does_not_count(sleeps, tmp_path):
    other = DeviceLock("198.51.100.10", lock_dir=tmp_path / "locks", heartbeat_interval=None)
    assert other.acquire(timeout=5)
    try:
        dev = _Device()
        with pytest.raises(u.UCILockError):
            u.uci_control_command(_u64(dev), u.CTRL_CMD_IDENTIFY)
        assert dev.calls == []
    finally:
        other.release()


def test_a_transport_that_is_not_an_ultimate_is_refused(sleeps, held):
    class _Ram:
        def __init__(self) -> None:
            self.log: list[tuple] = []

        def write_memory(self, addr, data, **kw):
            self.log.append(("w", addr))

        def read_memory(self, addr, length):
            self.log.append(("r", addr))
            return bytes(length)

    t = _Ram()
    with pytest.raises(u.UCILockError, match="Ultimate64Transport"):
        u.uci_control_command(t, u.CTRL_CMD_IDENTIFY)
    assert t.log == []


def test_the_lock_error_is_a_uci_error(sleeps):
    with pytest.raises(UCIError):
        u.uci_control_command(_u64(_Device()), u.CTRL_CMD_IDENTIFY)


@pytest.mark.parametrize("cmd", [0x00, 0x02, 0x03, 0x7E, 0xFF])
def test_only_identify_goes_out_without_allow_unlisted(sleeps, held, cmd):
    dev = _Device()
    with pytest.raises(ValueError, match="allow_unlisted"):
        u.uci_control_command(_u64(dev), cmd)
    assert dev.calls == [] and dev.commands == []


@pytest.mark.parametrize("allow", [1, "yes", "no", [0], object()],
                         ids=["1", "yes", "no", "list", "object"])
def test_allow_unlisted_must_be_true_itself(sleeps, held, allow):
    """A truthy value that is not ``True`` is not consent."""
    dev = _Device()
    with pytest.raises(ValueError, match="allow_unlisted"):
        u.uci_control_command(_u64(dev), 0x7E, allow_unlisted=allow)
    assert dev.calls == [] and dev.commands == []


@pytest.mark.parametrize("cmd, params", [
    (-1, b""), (0x100, b""), (True, b""), ("3", b""),
    (0x01, [0x100]), (0x01, [-1]), (0x01, [True]),
])
def test_a_value_that_is_not_a_byte_is_refused_before_anything_is_sent(
        sleeps, held, cmd, params):
    dev = _Device()
    with pytest.raises(ValueError):
        u.uci_control_command(_u64(dev), cmd, params, allow_unlisted=True)
    assert dev.calls == []


def test_an_absent_command_interface_is_reported_before_any_write(sleeps, held):
    dev = _Device(identifier=0x00)
    with pytest.raises(UCIInterfaceAbsentError):
        u.uci_control_command(_u64(dev), u.CTRL_CMD_IDENTIFY)
    assert dev.sent("PUT") == 0 and dev.sent("POST") == 0
    assert dev.commands == []


# --------------------------------------------------------------------------- #
# Failure after sending                                                       #
# --------------------------------------------------------------------------- #

def test_a_protocol_error_is_raised_not_returned_as_a_reply(sleeps, held):
    dev = _Device(push_error=True)
    with pytest.raises(UCIError):
        u.uci_control_command(_u64(dev), u.CTRL_CMD_IDENTIFY)


def test_the_callers_timeout_bounds_the_wait_and_the_cpu_is_reset(held, monkeypatch):
    monkeypatch.setattr(u, "_TIMEOUT_RESET_SETTLE", 0.0)
    monkeypatch.setattr(u, "_POLL_INTERVAL", 0.01)
    dev = _Device(runs=False)
    started = time.monotonic()
    with pytest.raises(HarnessTimeout):
        u.uci_control_command(_u64(dev), u.CTRL_CMD_IDENTIFY, timeout=0.3)
    assert time.monotonic() - started < 5.0      # not the 10 s default
    assert ("PUT", "/v1/machine:reset") in dev.calls
