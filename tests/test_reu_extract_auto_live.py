"""Live: ``extract_reu_contents(method="auto")`` from the device's default
state, ``Command Interface`` Disabled (#678).

On Ultimate hardware and a REU of 512 KB or more ``auto`` enables the Command
Interface in RAM for the save and puts it back; with
``C64H_REU_EXTRACT_NO_ENABLE=1`` it does not and stages. Each round runs the
three arms in one go (file path, staging, opt-out), the order of the first
two alternating from round to round, so an order effect shows up as a
difference between even and odd rounds. After every arm the Command
Interface reads Disabled again and the whole ``C64 and Cartridge Settings``
category equals what it was before the arm.

Env gates (any unset -> skips cleanly):

* ``REU_EXTRACT_AUTO_LIVE=1`` -- master switch for this module.
* ``U64_HOST``                -- the device.
* ``U64_ALLOW_MUTATE=1``      -- config writes (REU on, size, Command Interface,
  ``REU Preload Image``), all in memory only.
* ``REU_EXTRACT_AUTO_LOG``    -- optional path; one JSON line per timed arm is
  appended there.
* ``REU_EXTRACT_AUTO_ROUNDS`` -- rounds per size (default 3).

FTP File Service must already be enabled. The file path creates and removes
``/<volume>/c64h-reu/`` itself. Teardown writes the four items it owns back
to the defaults the device reports and resets the C64. It resets the C64 at
the start too.
"""
from __future__ import annotations

import json
import logging
import os
import time

import pytest

from c64_test_harness import create_manager
from c64_test_harness.backends.ultimate64_helpers import CAT_CART, set_reu
from c64_test_harness.backends.ultimate64_storage import (
    storage_list_dir,
    storage_writable_volumes,
)
from c64_test_harness.screen import wait_for_text
from c64_test_harness.snapshot import (
    _REC_CMD_C64_TO_REU,
    _REU_STAGING_BASE,
    _rec_transfer,
    extract_reu_contents,
)
from c64_test_harness.uci_reu_file import REU_IMAGE_ITEM, extract_reu_via_file
from live_fixture_teardown import (
    attempt_steps,
    raise_teardown_failures,
    read_restore_defaults,
    restore_default_steps,
)

_LIVE = os.environ.get("REU_EXTRACT_AUTO_LIVE")
_HOST = os.environ.get("U64_HOST")
_ALLOW_MUTATE = os.environ.get("U64_ALLOW_MUTATE")
_LOG = os.environ.get("REU_EXTRACT_AUTO_LOG")
_ROUNDS = int(os.environ.get("REU_EXTRACT_AUTO_ROUNDS", "3"))

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason="REU_EXTRACT_AUTO_LIVE not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
    pytest.mark.skipif(not _ALLOW_MUTATE, reason="U64_ALLOW_MUTATE not set: config writes"),
]

_CI = "Command Interface"
_OPT_OUT = "C64H_REU_EXTRACT_NO_ENABLE"
_OWNED = ["RAM Expansion Unit", "REU Size", _CI, REU_IMAGE_ITEM]


def _pattern(n: int, seed: int) -> bytes:
    return bytes((i * 29 + (i >> 8) * 11 + seed) & 0xFF for i in range(n))


def _ready(transport, timeout: float = 25.0) -> None:
    transport.reset()
    if wait_for_text(transport, "READY.", timeout=timeout, poll_interval=0.3,
                     verbose=False) is None:
        pytest.fail(f"machine did not reach READY. within {timeout}s")
    time.sleep(5.0)   # the U64 rewrites $0801 a few seconds after the banner


def _stash(transport, reu_offset: int, data: bytes) -> None:
    saved = transport.read_memory(_REU_STAGING_BASE, len(data))
    try:
        transport.write_memory(_REU_STAGING_BASE, data)
        _rec_transfer(transport, reu_offset=reu_offset, length=len(data),
                      command=_REC_CMD_C64_TO_REU)
        time.sleep(0.1)
    finally:
        transport.write_memory(_REU_STAGING_BASE, saved)


@pytest.fixture(scope="module")
def rig():
    assert _HOST is not None
    failures: list = []
    with create_manager(backend="u64", u64_hosts=_HOST, lock_timeout=3600.0) as mgr:
        with mgr.instance() as tgt:
            transport = tgt.transport
            client = transport.client
            plan = None
            try:
                plan = read_restore_defaults(client, {CAT_CART: _OWNED})
                _log = logging.getLogger(__name__)
                _log.info("entry state: %s", {
                    i: client.get_config_item(CAT_CART, i)["current"] for i in _OWNED})
                yield transport, client
            finally:
                failures = attempt_steps([
                    *(restore_default_steps(client, plan) if plan is not None else []),
                    ("reset C64", transport.reset),
                ])
    raise_teardown_failures("REU extract auto rig teardown", failures)


def _record(row: dict) -> None:
    print("TIMING " + json.dumps(row))
    if _LOG:
        with open(_LOG, "a") as fh:
            fh.write(json.dumps(row) + "\n")


@pytest.mark.parametrize("size_label,size_bytes", [
    ("512 KB", 512 * 1024), ("256 KB", 256 * 1024), ("1 MB", 1 << 20)])
def test_auto_from_command_interface_disabled(rig, caplog, monkeypatch, size_label, size_bytes):
    transport, client = rig
    volume = storage_writable_volumes(_HOST)[0]
    set_reu(client, True, size=size_label)
    client.set_config_item(CAT_CART, _CI, "Disabled", verify=True)
    _ready(transport)
    marks = {0: _pattern(256, seed=5), size_bytes // 2: _pattern(256, seed=9),
             size_bytes - 256: _pattern(256, seed=13)}
    for offset, data in marks.items():
        _stash(transport, offset, data)
    cfg_before = client.get_config_category(CAT_CART)
    listing_before = sorted(e.name for e in storage_list_dir(_HOST, f"/{volume}"))
    on_threshold = size_bytes >= 512 * 1024
    reference = None

    def check_after(arm):
        assert client.get_config_item(CAT_CART, _CI)["current"] == "Disabled", arm
        assert client.get_config_category(CAT_CART) == cfg_before, arm
        assert sorted(e.name for e in storage_list_dir(_HOST, f"/{volume}")) == listing_before

    def arm_file():
        if on_threshold:
            return extract_reu_contents(transport, size_bytes)
        return extract_reu_via_file(transport, size_bytes, enable_command_interface=True)

    def arm_staging():
        return extract_reu_contents(transport, size_bytes, method="staging")

    def arm_opt_out():
        monkeypatch.setenv(_OPT_OUT, "1")
        try:
            return extract_reu_contents(transport, size_bytes)
        finally:
            monkeypatch.delenv(_OPT_OUT)

    for rnd in range(_ROUNDS):
        order = [("file", arm_file), ("staging", arm_staging)]
        if rnd % 2:
            order.reverse()
        if on_threshold:
            order.append(("opt-out", arm_opt_out))
        for name, fn in order:
            caplog.clear()
            caplog.set_level(logging.INFO)
            assert client.get_config_item(CAT_CART, _CI)["current"] == "Disabled"
            started = time.monotonic()
            data = fn()
            took = time.monotonic() - started
            text = " ".join(r.getMessage() for r in caplog.records)
            if name == "file":
                assert "file path used" in text or not on_threshold, text
            if name == "opt-out":
                assert "command-interface" in text and "staging window used" in text, text
            assert len(data) == size_bytes and type(data) is bytes
            for offset, pat in marks.items():
                assert data[offset:offset + 256] == pat, (name, hex(offset))
            if reference is None:
                reference = data
            assert data == reference, f"{name} disagrees with the first extract"
            check_after(name)
            _record({"size": size_label, "round": rnd, "arm": name, "seconds": round(took, 2)})
