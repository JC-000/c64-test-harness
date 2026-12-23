"""Live check of the runtime time-zone helpers (#631). Skips unless gated.

Sets ``Network Settings`` / ``TimeZone`` to the recommended UTC+0 zone,
reads it back, and puts the previous value back. Memory-only: it never
saves to flash and never restarts anything (the guarded flash save needs a
bench restart step and has no live test here; it was run on the bench on a U64 Elite and
on C64 Ultimate hardware (both 3.15a development builds, one firmware
generation; 1.x firmware not measured) on 2026-12-14).

Gates (everything unset -> skips cleanly):

* ``TIME_ZONE_LIVE=1``   -- master switch.
* ``U64_HOST``           -- device host.
* ``U64_PASSWORD``       -- optional.
* ``U64_ALLOW_MUTATE=1`` -- required: it writes a config item.
* ``TIME_ZONE_UCI_LIVE=1`` -- additionally, for the UCI clock read. That test
  follows the other UCI live modules: it reads ``Command Interface``, enables
  it if it was off, resets the 6510, waits for ``READY.`` and settles 3 s, then
  reads the clock; ``Command Interface`` goes back to the value it was read at
  in a ``finally``.

* ``TIME_ZONE_SET_LIVE=1`` -- additionally (with ``TIME_ZONE_UCI_LIVE=1``), for
  the clock SET (#638): reads the device clock and ``SNTP Enable``, sets the
  clock three times to host UTC minus 2 days, plus 17 min 23 s through
  ``uci_set_device_time`` (a positive control: each must read back there and
  more than a day from the clock found), then in a ``finally`` sets it to host
  UTC three times and checks it. A pair that an SNTP reply overwrote is
  retried. The time zone is read, never changed, and nothing is saved. Same Command Interface handling as the read test.

Applying the zone restarts SNTP only (``NetworkConfig::effectuate_settings``,
source-read); it does not touch the network link.
"""
from __future__ import annotations

import os
import time

import pytest

from c64_test_harness.backends.device_lock import DeviceLock, DeviceLockTimeout
from c64_test_harness.backends.ultimate64_client import Ultimate64Client
from c64_test_harness.backends.ultimate64_time import (
    RECOMMENDED_UTC_TIME_ZONE,
    TIME_ZONE_CATEGORY,
    TIME_ZONE_ITEM,
    get_time_zone,
    time_zone,
    uci_get_device_time,
    uci_set_device_time,
)
from c64_test_harness.screen import wait_for_text
from c64_test_harness.uci_network import disable_uci, enable_uci, get_uci_enabled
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
    values = client.get_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM)["values"]
    # A target different from the one found, so the test proves a change.
    target = (RECOMMENDED_UTC_TIME_ZONE if before != RECOMMENDED_UTC_TIME_ZONE
              else next(v for v in values if v != before))
    with time_zone(client, target) as stored:
        assert stored == target
        assert get_time_zone(client) == target != before
    assert get_time_zone(client) == before


@pytest.mark.skipif(not os.environ.get("TIME_ZONE_UCI_LIVE"),
                    reason="TIME_ZONE_UCI_LIVE not set")
def test_uci_clock_read_is_plausible(client: Ultimate64Client) -> None:
    from c64_test_harness.backends.ultimate64 import Ultimate64Transport

    t = Ultimate64Transport(host=_HOST, password=_PW, timeout=10.0)
    # Read before the first write (#268); None means nothing was written.
    uci_prior: bool | None = None
    try:
        uci_prior = get_uci_enabled(client)
        if not uci_prior:
            enable_uci(client)
        t.reset()
        if wait_for_text(t, "READY.", timeout=25.0, poll_interval=0.3,
                         verbose=False) is None:
            pytest.fail("machine did not reach READY. within 25 s")
        time.sleep(3.0)  # the documented UCI settle
        now = uci_get_device_time(t)
    finally:
        try:
            if uci_prior is False:
                disable_uci(client)
        finally:
            t.close()
    assert 2020 <= now.year <= 2100  # parses and is not an unset RTC's 1980


@pytest.mark.skipif(not (os.environ.get("TIME_ZONE_UCI_LIVE")
                         and os.environ.get("TIME_ZONE_SET_LIVE")),
                    reason="TIME_ZONE_UCI_LIVE and TIME_ZONE_SET_LIVE not both set")
def test_uci_clock_set_far_from_now_then_back_to_host_utc(client: Ultimate64Client) -> None:
    """Positive control: a set that did something moves the clock by days.

    Three sets to host UTC minus 2 days, plus 17 min 23 s (not a whole hour), each
    required to read back at that time and to differ from the clock found by
    more than a day; then, in a ``finally``, the clock goes back to host UTC
    and is checked. An SNTP reply landing between a set and its read puts the
    clock at host time: that pair is retried (up to 3 times per set), as
    upstream's own E2E test does.
    """
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    from c64_test_harness.backends.ultimate64 import Ultimate64Transport
    from c64_test_harness.backends.ultimate64_time import (
        _ZONE_IANA, DeviceTimeMismatchError)

    t = Ultimate64Transport(host=_HOST, password=_PW, timeout=10.0)
    uci_prior: bool | None = None
    far: list = []
    back: list = []
    resyncs = 0
    zone = sntp = before = after = None

    def set_with_resync(when_fn):
        nonlocal resyncs
        last = None
        for _ in range(3):
            when = when_fn()
            try:
                return uci_set_device_time(t, when)
            except DeviceTimeMismatchError as e:
                last = e
                # A resync is the clock holding HOST time (SNTP overwrote the
                # set): e.observed must be near host now in the device zone.
                # Anything else is a real set failure and is raised.
                iana = _ZONE_IANA.get(zone)
                if iana is None:
                    raise
                host_local = (datetime.now(timezone.utc)
                              .astimezone(ZoneInfo(iana)).replace(tzinfo=None))
                if abs((host_local - e.observed).total_seconds()) < 60:
                    resyncs += 1
                    continue
                raise
        raise last

    try:
        uci_prior = get_uci_enabled(client)
        if not uci_prior:
            enable_uci(client)
        t.reset()
        if wait_for_text(t, "READY.", timeout=25.0, poll_interval=0.3,
                         verbose=False) is None:
            pytest.fail("machine did not reach READY. within 25 s")
        time.sleep(3.0)
        zone = get_time_zone(client)
        try:
            sntp = client.get_config_item("Network Settings", "SNTP Enable")["current"]
        except Exception:  # noqa: BLE001 - recorded, not needed
            sntp = "unreadable"
        before = uci_get_device_time(t)
        try:
            for _ in range(3):
                far.append(set_with_resync(
                    lambda: datetime.now(timezone.utc)
                    - timedelta(days=2, minutes=-17, seconds=-23)))
        finally:
            for _ in range(3):
                back.append(set_with_resync(lambda: datetime.now(timezone.utc)))
        after = uci_get_device_time(t)
    finally:
        try:
            if uci_prior is False:
                disable_uci(client)
        finally:
            t.close()
    print(f"\nSETLIVE zone={zone!r} sntp={sntp!r} before={before} after={after} "
          f"resyncs={resyncs}")
    for r in far:
        print(f"SETLIVE far requested={r.requested} reply={r.reply_time} "
              f"read_back={r.read_back} difference={r.difference}")
    for r in back:
        print(f"SETLIVE back requested={r.requested} reply={r.reply_time} "
              f"read_back={r.read_back} difference={r.difference}")
    assert get_time_zone(client) == zone
    for r in far:
        assert timedelta(0) <= r.difference <= timedelta(seconds=15)
        assert r.reply_time == r.requested or abs(r.reply_time - r.requested) <= timedelta(seconds=2)
        assert abs(r.read_back - before) > timedelta(days=1)
    for r in back:
        assert timedelta(0) <= r.difference <= timedelta(seconds=15)
    assert abs(after - back[-1].requested) <= timedelta(seconds=30)
