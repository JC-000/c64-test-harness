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
    """A completed routine: *reply* at ``$C200``, *status* at ``$C300``.

    ``$C200`` past the reply reads ``$07``: whatever an earlier command left.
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
    t.read_memory.side_effect = lambda addr, length: ram.get(addr, bytes(length))[:length]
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
