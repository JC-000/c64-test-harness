"""The TCP listener calls must not pass off "no such command" as a result.

Upstream firmware's network target has no commands ``$12``-``$15``; its
``default:`` branch answers ``21,UNKNOWN COMMAND`` with no data.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from c64_test_harness import uci_network as un

UNKNOWN = b"21,UNKNOWN COMMAND"

CALLS = {
    "start": lambda t: un.uci_tcp_listen_start(t, 6400, timeout=1.0),
    "state": lambda t: un.uci_tcp_listen_state(t, timeout=1.0),
    "socket": lambda t: un.uci_tcp_listen_socket(t, timeout=1.0),
    "stop": lambda t: un.uci_tcp_listen_stop(t, timeout=1.0),
}


def _transport(status: bytes, reply: bytes = b"") -> MagicMock:
    """A routine that leaves *reply* at ``$C200`` and *status* at ``$C300``.

    Until the routine's code has been written, the status is the ``00,OK`` an
    earlier command left.  ``$C200`` with no reply reads ``$07``, likewise stale.
    """
    t = MagicMock()
    ram = {
        un._SENTINEL_ADDR: bytes([un._SENTINEL_DONE]),
        un._ERROR_ADDR: b"\x00",
        un._RESP_LEN_ADDR: bytes([len(reply), 0]),
        un._STAT_LEN_ADDR: bytes([len(status), 0]),
        un._STATUS_ADDR: status,
        un._RESP_ADDR: reply or b"\x07",
    }
    before = {un._STAT_LEN_ADDR: b"\x05\x00", un._STATUS_ADDR: b"00,OK"}
    started = []

    def write_memory(addr, data, *args, **kwargs) -> None:
        if addr == un._CODE_ADDR:
            started.append(True)

    def read_memory(addr: int, length: int) -> bytes:
        now = ram if started else {**ram, **before}
        return now.get(addr, bytes(length))[:length]

    t.write_memory.side_effect = write_memory
    t.read_memory.side_effect = read_memory
    return t


@pytest.mark.parametrize("name", list(CALLS))
def test_an_unknown_command_reply_raises(name: str) -> None:
    with pytest.raises(un.UCIError, match="21,UNKNOWN COMMAND"):
        CALLS[name](_transport(UNKNOWN))


@pytest.mark.parametrize("name", list(CALLS))
def test_an_accepted_command_does_not_raise(name: str) -> None:
    CALLS[name](_transport(b"00,OK", reply=b"\x02"))


def test_state_and_socket_return_the_reply_byte() -> None:
    assert CALLS["state"](_transport(b"00,OK", reply=b"\x02")) == un.CONNECTED
    assert CALLS["socket"](_transport(b"00,OK", reply=b"\x05")) == 5
