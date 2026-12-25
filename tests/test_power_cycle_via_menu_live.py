"""Live check of ``power_cycle_via_menu`` (#639): ONE real power cycle.

**This restarts the device.** Everything unsaved in its RAM config is lost,
``/Temp`` is emptied, and whatever it was running ends. Nothing is saved to
flash. On a device whose task menu has no Power Cycle item (the U64 Elite) it
skips, having pressed nothing.

It sets ``Network Settings`` / ``TimeZone`` in RAM to a value other than the
one found, so that the reload from flash has something visible to undo. If the
cycle did not happen, the value found is put back.

Gates (any unset -> skips cleanly):

* ``U64_POWER_CYCLE_LIVE=1`` -- master switch.
* ``U64_HOST``               -- device host.
* ``U64_PASSWORD``           -- optional.
* ``U64_ALLOW_MUTATE=1``     -- required: it writes a config item, and the
  restart discards unsaved config.
"""
from __future__ import annotations

import os

import pytest

from c64_test_harness.backends.device_lock import DeviceLock, DeviceLockTimeout
from c64_test_harness.backends.ultimate64_client import Ultimate64Client
from c64_test_harness.backends.ultimate64_remote_menu import (
    PowerCycleItemNotFoundError,
    power_cycle_via_menu,
)
from c64_test_harness.backends.ultimate64_time import (
    TIME_ZONE_CATEGORY,
    TIME_ZONE_ITEM,
    get_time_zone,
    set_time_zone,
)
from live_fixture_teardown import raise_teardown_failures, teardown_then_release

_LIVE = os.environ.get("U64_POWER_CYCLE_LIVE")
_HOST = os.environ.get("U64_HOST")
_PW = os.environ.get("U64_PASSWORD")
_ALLOW_MUTATE = os.environ.get("U64_ALLOW_MUTATE")

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason="U64_POWER_CYCLE_LIVE not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
    pytest.mark.skipif(not _ALLOW_MUTATE, reason="U64_ALLOW_MUTATE not set"),
]


@pytest.fixture(scope="module")
def client() -> Ultimate64Client:
    assert _HOST is not None
    lock = DeviceLock(_HOST, allow_nested=True)
    try:
        lock.acquire_or_raise(timeout=120.0, progress_window=60.0)
    except DeviceLockTimeout as exc:
        pytest.skip(str(exc))
    c = None
    try:
        c = Ultimate64Client(host=_HOST, password=_PW, timeout=10.0)
        yield c
    finally:
        steps = [] if c is None else [("client.close()", c.close)]
        failures = teardown_then_release(steps, lock.release)
    raise_teardown_failures("client teardown", failures)


def test_one_power_cycle_reloads_flash_and_brings_the_same_device_back(
        client: Ultimate64Client) -> None:
    uid = client.get_info().get("unique_id")
    assert uid, "the device reports no unique_id"
    found = get_time_zone(client)
    values = client.get_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM)["values"]
    marker = next(v for v in values if v != found)
    result = None
    try:
        assert set_time_zone(client, marker) == marker
        try:
            result = power_cycle_via_menu(client)
        except PowerCycleItemNotFoundError as exc:
            pytest.skip(f"this device has no Power Cycle item: {exc}")
        print(f"power cycle via {result.category!r}: outage {result.outage_seconds:.1f} s")
        assert result.outage_seconds > 0
        assert result.unique_id == str(uid)
        assert client.get_info().get("unique_id") == uid
        assert get_time_zone(client) != marker, "RAM was not reloaded from flash"
    finally:
        # After a proven cycle RAM holds flash's value and is left alone.
        if result is None:
            set_time_zone(client, found)
