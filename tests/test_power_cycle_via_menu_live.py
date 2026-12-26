"""Live checks of ``power_cycle_via_menu`` (#639): a dry run and ONE real cycle.

**The real test restarts the device.** Everything unsaved in its RAM config is
lost, ``/Temp`` is emptied, and whatever it was running ends. Nothing is saved
to flash. On a device whose task menu has no Power Cycle item (the U64 Elite)
it skips, having pressed nothing.

The dry-run test presses nothing and writes no config: it opens the task menu,
puts the highlight on Power Cycle, reads it back and closes. It fails, printing
the screen, where the highlight cannot be read.

The real test sets ``Network Settings`` / ``TimeZone`` in RAM to a value other
than the one found, the default and ``Iceland``, so that the reload from flash
has something visible to undo. Flash has no bodyless read; if it holds that
very value, the last assertion fails although the reload happened. If the
cycle did not happen, the value found is put back, and only on the device that
had it.

Gates (any unset -> skips cleanly):

* ``U64_POWER_CYCLE_LIVE=1`` -- master switch.
* ``U64_HOST``               -- device host.
* ``U64_PASSWORD``           -- optional.
* ``U64_ALLOW_MUTATE=1``     -- the real test only: it writes a config item,
  and the restart discards unsaved config.
"""
from __future__ import annotations

import os

import pytest

from c64_test_harness.backends.device_lock import DeviceLock, DeviceLockTimeout
from c64_test_harness.backends.ultimate64_client import Ultimate64Client
from c64_test_harness.backends.ultimate64_remote_menu import (
    PowerCycleHighlightError,
    PowerCycleItemNotFoundError,
    power_cycle_via_menu,
)
from c64_test_harness.backends.ultimate64_time import (
    RECOMMENDED_UTC_TIME_ZONE,
    TIME_ZONE_CATEGORY,
    TIME_ZONE_ITEM,
    get_time_zone,
    set_time_zone,
)
from live_fixture_teardown import (
    attempt_steps,
    raise_teardown_failures,
    teardown_then_release,
)

_LIVE = os.environ.get("U64_POWER_CYCLE_LIVE")
_HOST = os.environ.get("U64_HOST")
_PW = os.environ.get("U64_PASSWORD")
_ALLOW_MUTATE = os.environ.get("U64_ALLOW_MUTATE")

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason="U64_POWER_CYCLE_LIVE not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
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


def test_a_dry_run_reads_the_highlight_on_power_cycle(
        client: Ultimate64Client) -> None:
    try:
        result = power_cycle_via_menu(client, dry_run=True)
    except PowerCycleItemNotFoundError as exc:
        pytest.skip(f"this device has no Power Cycle item: {exc}")
    except PowerCycleHighlightError as exc:
        print("\n".join(exc.screen or ()))
        raise
    info = result.info
    print(f"dry run: Power Cycle found under {result.category!r} and its highlight "
          f"read back on {info.get('product')!r} {info.get('firmware_version')!r}")
    assert result.dry_run


@pytest.mark.skipif(not _ALLOW_MUTATE, reason="U64_ALLOW_MUTATE not set")
def test_one_power_cycle_reloads_flash_and_brings_the_same_device_back(
        client: Ultimate64Client) -> None:
    uid = client.get_info().get("unique_id")
    assert uid, "the device reports no unique_id"
    item = client.get_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM)
    found = get_time_zone(client)
    # Flash most likely holds the value in RAM, the default, or the zone the
    # harness's own saver recommends: the marker is none of them.
    taken = (found, item.get("default"), RECOMMENDED_UTC_TIME_ZONE)
    marker = next((v for v in item["values"] if v not in taken), None)
    if marker is None:
        pytest.skip(f"no time zone other than {taken}: a reload could not be seen")

    def restore() -> None:
        if client.get_info().get("unique_id") != uid:
            raise RuntimeError(
                f"another device answers: the time zone {found!r} was not written")
        set_time_zone(client, found)

    result = None
    no_item = None
    failures: list[tuple[str, BaseException]] = []
    try:
        assert set_time_zone(client, marker) == marker
        try:
            result = power_cycle_via_menu(client)
        except PowerCycleItemNotFoundError as exc:
            no_item = f"this device has no Power Cycle item: {exc}"
        else:
            print(f"power cycle via {result.category!r}: "
                  f"outage {result.outage_seconds:.1f} s")
            assert result.outage_seconds > 0
            assert result.unique_id == str(uid)
            assert client.get_info().get("unique_id") == uid
            assert get_time_zone(client) != marker, (
                f"the zone is still {marker!r}: RAM was not reloaded from flash "
                "(or flash holds that very zone)")
    finally:
        # After a proven cycle RAM holds flash's value and is left alone. A
        # failed restore is logged and never replaces the test's own error.
        if result is None:
            failures = attempt_steps([(f"restore TimeZone {found!r}", restore)])
    # A skip must not hide a restore that did not happen.
    raise_teardown_failures("time zone restore", failures)
    if no_item:
        pytest.skip(no_item)
