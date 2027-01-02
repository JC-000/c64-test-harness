"""While a UCI routine runs, host reads stop the 6510 (#705).

On firmware with upstream GideonZ/1541ultimate#1252 a default ``readmem``
reads a running machine without stopping it, and one issued while the 6510
pushes bytes to ``$DF1D`` can duplicate a pushed byte.  So the reads the
harness makes between releasing the ``SYS`` and the sentinel reading done
carry ``mode=stop``.  Firmware that does not declare the argument answers
HTTP 400 (upstream ``v3.15`` / ``v3.16`` route source) and gets the plain
read.

Offline: a real transport over a real client whose wire is a recorder.  No
device, no VICE.
"""
from __future__ import annotations

import importlib.util
import io
import logging
import sys
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from c64_test_harness import uci_network as u
from c64_test_harness.backends.ultimate64 import Ultimate64Transport
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64AuthError,
    Ultimate64Client,
    Ultimate64Error,
    Ultimate64ProtocolError,
    Ultimate64TimeoutError,
)
from c64_test_harness.transport import TimeoutError as HarnessTimeout

_HOST = "198.51.100.7"  # TEST-NET-2; nothing is there, nothing is sent.
CODE = bytes([0xEA] * 20 + [0x60])
_READ = "/v1/machine:readmem"
_LOGGER = "c64_test_harness.backends.ultimate64_client"


class _Wire:
    """``_request`` stand-in. Logs reads and writes in order."""

    def __init__(self, *, polls: int = 3, error: int = 0,
                 refuse: int | None = None) -> None:
        self.polls = polls          # sentinel reads answered "not done" first
        self.error = error
        self.refuse = refuse        # HTTP status for any request naming mode
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, method, path, *, body=None, content_type=None, query=None):
        query = dict(query or {})
        self.calls.append((method, path, query))
        if path != _READ:
            return 200, b""
        if "mode" in query and self.refuse is not None:
            raise Ultimate64Error(
                "Function readmem does not have parameter mode",
                status=self.refuse,
            )
        addr, n = int(query["address"], 16), int(query["length"])
        if addr + n > 0x10000:
            raise Ultimate64Error("exceeds $FFFF", status=400)
        if addr == u.UCI_CMD_DATA_REG:
            return 200, bytes([u.UCI_IDENTIFIER])
        if addr == u._SENTINEL_ADDR:
            if self.polls > 0:
                self.polls -= 1
                return 200, b"\x00"
            return 200, bytes([u._SENTINEL_DONE])
        if addr == u._ERROR_ADDR:
            return 200, bytes([self.error])
        return 200, bytes(n)

    def reads(self, addr: int | None = None) -> list[dict]:
        return [q for _, p, q in self.calls
                if p == _READ and (addr is None or int(q["address"], 16) == addr)]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(u.time, "sleep", lambda s: None)


def _client(wire) -> Ultimate64Client:
    client = Ultimate64Client(_HOST, write_mem_query_threshold=128,
                              warn_unlocked=False, temp_hygiene=False)
    client._request = wire  # type: ignore[method-assign]
    return client


def _u64(wire) -> Ultimate64Transport:
    return Ultimate64Transport(host=_HOST, client=_client(wire))


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and "mode=stop" in r.getMessage()]


# ------------------------------------------------------------- the routine

def test_every_sentinel_poll_is_a_stopped_read():
    wire = _Wire(polls=3)
    u._execute_uci_routine(_u64(wire), CODE, timeout=5.0)
    polls = wire.reads(u._SENTINEL_ADDR)
    assert len(polls) == 4
    assert all(q.get("mode") == "stop" for q in polls)


def test_reads_outside_the_running_window_stay_default():
    wire = _Wire()
    u._execute_uci_routine(_u64(wire), CODE, timeout=5.0)
    assert wire.reads(u.UCI_CMD_DATA_REG) == [{"address": "DF1D", "length": "1"}]
    assert wire.reads(u._ERROR_ADDR) == [
        {"address": f"{u._ERROR_ADDR:04X}", "length": "1"}]


def test_the_screen_read_on_a_timeout_is_stopped():
    """The routine that timed out may still be pushing."""
    wire = _Wire(polls=10**9)
    t = _u64(wire)
    t.reset = MagicMock()  # type: ignore[method-assign]
    with pytest.raises(HarnessTimeout):
        u._execute_uci_routine(t, CODE, timeout=0.01)
    assert wire.reads(0x0400) == [
        {"address": "0400", "length": "1000", "mode": "stop"}]


def test_the_stopped_screen_read_follows_the_screen_base():
    wire = _Wire(polls=10**9)
    t = Ultimate64Transport(host=_HOST, client=_client(wire), screen_base=0x8400)
    t.reset = MagicMock()  # type: ignore[method-assign]
    with pytest.raises(HarnessTimeout):
        u._execute_uci_routine(t, CODE, timeout=0.01)
    assert wire.reads(0x8400) == [
        {"address": "8400", "length": "1000", "mode": "stop"}]
    assert wire.reads(0x0400) == []


def test_a_transport_without_the_stopped_read_is_unchanged():
    t = MagicMock()
    t.read_memory.side_effect = lambda a, n: (
        bytes([u._SENTINEL_DONE]) if a == u._SENTINEL_ADDR else bytes(n))
    u._execute_uci_routine(t, CODE, timeout=1.0)
    assert (u._SENTINEL_ADDR, 1) in [c.args for c in t.read_memory.call_args_list]
    assert t.read_memory_stopped.call_count == 0


def test_a_routine_completes_on_firmware_that_refuses_mode(caplog):
    wire = _Wire(polls=3, refuse=400)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        u._execute_uci_routine(_u64(wire), CODE, timeout=5.0)
    polls = wire.reads(u._SENTINEL_ADDR)
    assert [q.get("mode") for q in polls] == ["stop", None, None, None, None]
    assert len(_warnings(caplog)) == 1


# ------------------------------------------------------------- read_mem

def test_read_mem_queries():
    wire = _Wire()
    client = _client(wire)
    client.read_mem(0x0400, 16)
    client.read_mem(0x0400, 16, mode="stop")
    assert wire.reads() == [
        {"address": "0400", "length": "16"},
        {"address": "0400", "length": "16", "mode": "stop"},
    ]


def test_the_stopped_read_on_the_wire():
    urls: list[str] = []

    def _open(req, timeout=None):
        urls.append(req.full_url)
        resp = MagicMock(status=200)
        resp.read.return_value = bytes(16)
        resp.__enter__.return_value = resp
        return resp

    client = Ultimate64Client(_HOST, write_mem_query_threshold=128,
                              warn_unlocked=False, temp_hygiene=False)
    with patch("urllib.request.urlopen", _open):
        client.read_mem(0x0400, 16)
        client.read_mem(0x0400, 16, mode="stop")
    base = f"http://{_HOST}{_READ}?address=0400&length=16"
    assert urls == [base, base + "&mode=stop"]


def test_a_real_http_400_degrades():
    """Through the client's own status mapping, not the recorder."""
    urls: list[str] = []

    def _open(req, timeout=None):
        urls.append(req.full_url)
        if "mode=" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {}, io.BytesIO(
                    b'{"errors":["Function readmem does not have parameter mode"]}'))
        resp = MagicMock(status=200)
        resp.read.return_value = b"\x01\x02"
        resp.__enter__.return_value = resp
        return resp

    client = Ultimate64Client(_HOST, write_mem_query_threshold=128,
                              warn_unlocked=False, temp_hygiene=False)
    with patch("urllib.request.urlopen", _open):
        assert client.read_mem(0x0400, 2, mode="stop") == b"\x01\x02"
    assert len(urls) == 2 and "mode=" not in urls[1]


@pytest.mark.parametrize("mode", ["live", "STOP", "", True])
def test_an_unknown_mode_is_refused_before_any_request(mode):
    wire = _Wire()
    with pytest.raises(ValueError):
        _client(wire).read_mem(0x0400, 1, mode=mode)
    assert wire.calls == []


def test_a_400_is_remembered_and_warned_once(caplog):
    wire = _Wire(refuse=400)
    client = _client(wire)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        for _ in range(3):
            assert client.read_mem(0x0400, 4, mode="stop") == bytes(4)
    assert [q.get("mode") for q in wire.reads()] == ["stop", None, None, None]
    assert len(_warnings(caplog)) == 1


@pytest.mark.parametrize("status", [404, 423, 429])
def test_another_4xx_raises_and_never_reads_live(status, caplog):
    """423 is what #1252 firmware answers when the subsystem is busy: a plain
    read there would be a live one, in the middle of a push."""
    wire = _Wire(refuse=status)
    client = _client(wire)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        for _ in range(2):
            with pytest.raises(Ultimate64Error):
                client.read_mem(0x0400, 4, mode="stop")
    assert [q.get("mode") for q in wire.reads()] == ["stop", "stop"]
    assert _warnings(caplog) == []


def test_a_short_stopped_read_is_a_protocol_error():
    wire = MagicMock(return_value=(200, b"\x00"))
    with pytest.raises(Ultimate64ProtocolError):
        _client(wire).read_mem(0x0400, 2, mode="stop")


def test_a_400_the_plain_read_shares_says_nothing_about_mode(caplog):
    wire = _Wire()
    client = _client(wire)
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        with pytest.raises(Ultimate64Error):
            client.read_mem(0xFFFF, 2, mode="stop")
    assert _warnings(caplog) == []
    client.read_mem(0x0400, 1, mode="stop")
    assert wire.reads(0x0400)[-1]["mode"] == "stop"


@pytest.mark.parametrize("failure", [
    Ultimate64AuthError("no", status=403),
    Ultimate64Error("boom", status=500),
    Ultimate64TimeoutError("slow"),
])
def test_other_failures_propagate_without_a_second_read(failure):
    wire = MagicMock(side_effect=failure)
    with pytest.raises(type(failure)):
        _client(wire).read_mem(0x0400, 1, mode="stop")
    assert wire.call_count == 1


def test_a_power_cycle_forgets_the_refusal(caplog):
    wire = _Wire(refuse=400)
    client = _client(wire)
    client.read_mem(0x0400, 1, mode="stop")
    client.regrade_after_power_cycle(None)
    wire.refuse = None
    client.read_mem(0x0400, 1, mode="stop")
    assert wire.reads()[-1]["mode"] == "stop"
    wire.refuse = 400
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        client.read_mem(0x0400, 1, mode="stop")
    assert len(_warnings(caplog)) == 1


# ------------------------------------------------------------- transport

def test_read_memory_stopped_guards():
    wire = _Wire()
    t = _u64(wire)
    assert t.read_memory_stopped(0x0400, 0) == b""
    with pytest.raises(ValueError):
        t.read_memory_stopped(True, 0)
    assert wire.calls == []


# ------------------------------------------------------------- the script

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "probe_uci_network.py"


def test_the_probe_script_reads_stopped_while_its_routine_runs(monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location("_probe_uci_705", _SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    wire = _Wire()
    sentinel = script.RESULT_BASE + script.OFF_SENTINEL

    def _wire(method, path, **kw):
        status, data = wire(method, path, **kw)
        if path == _READ and int(kw["query"]["address"], 16) == sentinel:
            data = bytes([script.SENTINEL_VALUE])
        return status, data

    client = _client(_wire)
    client.reset = MagicMock()  # type: ignore[method-assign]
    monkeypatch.setattr(script, "Ultimate64Client", lambda **kw: client)
    monkeypatch.setattr(script, "enable_uci", lambda c: None)
    monkeypatch.setattr(script, "disable_uci", lambda c: None)
    monkeypatch.setattr(script.time, "sleep", lambda s: None)

    script._probe(_HOST, None, 1.0)

    assert [q.get("mode") for q in wire.reads(sentinel)] == ["stop"]
    assert [q.get("mode") for q in wire.reads(script.RESULT_BASE)] == ["stop"]
