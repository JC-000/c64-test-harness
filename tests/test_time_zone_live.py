"""Live check of the runtime time-zone helpers (#631). Not run by default.

Sets ``Network Settings`` / ``TimeZone`` to the recommended UTC+0 zone,
reads it back, and puts the previous value back. Memory-only: it never
saves to flash and never restarts anything (the guarded flash save needs a
bench restart step and has no live test here).

Gates (everything unset -> skips cleanly):

* ``TIME_ZONE_LIVE=1``   -- master switch.
* ``U64_HOST``           -- device host.
* ``U64_PASSWORD``       -- optional.
* ``U64_ALLOW_MUTATE=1`` -- required: it writes a config item.

Applying the zone restarts SNTP only (``NetworkConfig::effectuate_settings``,
source-read); it does not touch the network link.
"""
from __future__ import annotations

import os

import pytest

from c64_test_harness.backends.device_lock import DeviceLock, DeviceLockTimeout
from c64_test_harness.backends.ultimate64_client import Ultimate64Client
from c64_test_harness.backends.ultimate64_time import (
    RECOMMENDED_UTC_TIME_ZONE,
    get_time_zone,
    time_zone,
)
from live_fixture_teardown import raise_teardown_failures, teardown_then_release

_LIVE = os.environ.get("TIME_ZONE_LIVE")
_HOST = os.environ.get("U64_HOST")
_PW = os.environ.get("U64_PASSWORD")
_ALLOW_MUTATE = os.environ.get("U64_ALLOW_MUTATE")

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason="TIME_ZONE_LIVE not set"),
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


def test_set_read_back_and_restore(client: Ultimate64Client) -> None:
    before = get_time_zone(client)
    with time_zone(client, RECOMMENDED_UTC_TIME_ZONE) as stored:
        assert get_time_zone(client) == stored
    assert get_time_zone(client) == before
