"""Live, read-only: a device against its recorded category/item-count table (#342).

``BASELINE_RECORDED_CATEGORY_SETS`` in
``src/c64_test_harness/backends/ultimate64_baseline.py`` records, per
hardware type, the category list ``GET /v1/configs`` returns and the item count
of every category, with each count's basis.  Those are compile-time
properties of a firmware build, so this module exists to make the next
firmware flash show up as a failing test with a diff, rather than as a
figure somebody restates from memory.

What it compares, for the generation the device reports:

* the firmware version ``GET /v1/info`` reports against the record's;
* the category list ``GET /v1/configs`` returns against the record's;
* per category, the number of items one ``GET /v1/configs/<category>``
  returns against the record's count, and the covered / never-touch /
  neither / all totals recomputed from those live counts against the
  record's totals.

**Read-only, bodyless GETs only**: ``/v1/info``, ``/v1/configs`` and one
category GET per listed category.  Nothing is PUT or POSTed, so it costs
zero ``/Temp`` attachments even on the leak-prone C64 Ultimate, and it
needs no ``U64_ALLOW_MUTATE``.  The ``DeviceLock`` is held: the autouse
``device_lock_guard`` holds it per test and the module fixture takes a
nested hold for the module's client.  A static scan in
``tests/test_entry_baseline.py`` fails if a writing client call is added.

Env gates (all unset -> everything skips cleanly):

* ``BASELINE_TABLE_LIVE=1``      -- master switch for this module.
* ``U64_HOST``                   -- device hostname/IP (no IPs are committed).
* ``U64_PASSWORD``               -- optional; sent as ``X-Password`` when set.
* ``BASELINE_TABLE_LIVE_C64U=1`` -- required **in addition** when the host
  answers as the C64 Ultimate (generation ``cbm``).  Without it the module
  skips on that device.  The read is free there, but the device is shared
  and leak-prone, and nobody should send it traffic as a side
  effect: somebody has to have meant it.

A device whose generation grades ``unknown`` skips: there is no record to
compare against, and guessing one would report a diff that is not one.

**Reading a failure.**  A category or count diff after a flash means the
build changed; re-read and update the record with its new firmware and
date, and re-derive from source where the record's basis says
``source-derived``.  The C64 Ultimate 1.1.0 record's counts are
source-derived only, so a first successful run on 1.1.0 is also the first
device read of them: on a match, add ``device-read`` to that record's basis.
The official 1.2.1 record is already device-read.  A listing that has gained a
store registered at runtime (the monitor-bookmarks store after the
machine-code monitor has been opened, the per-device SID stores) fails
here too; that is a diff to read, not a record to update.
"""
from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import pytest

from c64_test_harness.backends.device_lock import DeviceLock, DeviceLockTimeout
from c64_test_harness.backends.u64_capabilities import DeviceCapabilities
from c64_test_harness.backends.ultimate64_baseline import (
    BASELINE_CATEGORIES,
    BASELINE_NEVER_TOUCH,
    BASELINE_RECORDED_CATEGORY_SETS,
    RecordedCategorySet,
    recorded_set_for,
)
from c64_test_harness.backends.ultimate64_client import Ultimate64Client

LIVE_ENV = "BASELINE_TABLE_LIVE"
C64U_ENV = "BASELINE_TABLE_LIVE_C64U"

_LIVE = os.environ.get(LIVE_ENV)
_HOST = os.environ.get("U64_HOST")
_PW = os.environ.get("U64_PASSWORD")

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason=f"{LIVE_ENV} not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
]


def recorded_set_for_candidates(generation: str) -> list[RecordedCategorySet]:
    return [r for r in BASELINE_RECORDED_CATEGORY_SETS.values()
            if r.generation == generation]


def record_for(
    generation: str | None,
    categories: list[str] | None = None,
    *,
    c64u_allowed: bool,
    firmware_version: Any = None,
    item_counts: dict[str, int] | None = None,
) -> tuple[RecordedCategorySet | None, str]:
    """The record to compare a device of *generation* against, or why not.

    *categories* is the device's ``GET /v1/configs`` list: the Ultimate line
    has two records (the Elite and C64 Ultimate hardware, told apart by
    their category lists), so the generation alone does not pick one --
    see :func:`recorded_set_for`.  The C64 Ultimate has a record per
    firmware (1.1.0, official 1.2.1): *firmware_version* (``GET /v1/info``)
    picks it, and *item_counts* breaks a tie when the version is unknown.

    Pure (no I/O) so the gating is unit-tested without a device.
    """
    if generation == "cbm" and not c64u_allowed:
        return None, (
            f"device answers as the C64 Ultimate (generation 'cbm'); set "
            f"{C64U_ENV}=1 as well to compare it"
        )
    version = None if firmware_version is None else str(firmware_version).strip()
    record = recorded_set_for(generation, categories, version, item_counts)
    if record is None:
        if generation and len(recorded_set_for_candidates(generation)) > 1:
            return None, (
                f"ambiguous: generation {generation!r} has several records "
                f"and the device's category list "
                f"({sorted(categories) if categories is not None else 'no category listing'}), "
                f"firmware version and item counts do not pick one"
            )
        return None, f"no recorded table for generation {generation!r}"
    return record, ""


def firmware_mismatch(record: RecordedCategorySet, reported: Any) -> str:
    """``""`` when the device's firmware matches the record, else why not.

    Compares the **version string only** -- the first word of
    ``record.firmware`` against ``GET /v1/info``'s ``firmware_version``,
    whitespace-stripped -- **not the build**.  The record's build suffix
    (``"3.15a (development build ...)"``) is not something the device
    reports, so a different build that still reads ``"3.15a"`` is not
    flagged here; the per-category count comparison is what catches a new
    build.  Pure (no I/O) so it is unit-tested without a device.
    """
    recorded = record.firmware.split()[0]
    got = "" if reported is None else str(reported).strip()
    if got == recorded:
        return ""
    return (
        f"{record.generation}: device reports firmware {reported!r}, the record "
        f"is for {record.firmware!r} -- re-read the category list and counts "
        f"and update the record (firmware and date included)"
    )


def totals_for(counts: dict[str, int]) -> dict[str, int]:
    """covered / never_touch / neither / all over *counts*, as the record buckets."""
    return {
        "covered": sum(n for c, n in counts.items() if c in BASELINE_CATEGORIES),
        "never_touch": sum(n for c, n in counts.items() if c in BASELINE_NEVER_TOUCH),
        "neither": sum(n for c, n in counts.items()
                       if c not in BASELINE_CATEGORIES and c not in BASELINE_NEVER_TOUCH),
        "all": sum(counts.values()),
    }


# --------------------------------------------------------------------------- #
# Fixtures                                                                     #
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def client() -> Ultimate64Client:
    """Locked client (``allow_nested``: the autouse guard already holds it)."""
    assert _HOST is not None
    lock = DeviceLock(_HOST, allow_nested=True)
    try:
        lock.acquire_or_raise(timeout=120.0, progress_window=60.0)
    except DeviceLockTimeout as exc:
        pytest.skip(str(exc))
    try:
        yield Ultimate64Client(host=_HOST, password=_PW, timeout=10.0)
    finally:
        lock.release()


@pytest.fixture(scope="module")
def info(client: Ultimate64Client) -> dict[str, Any]:
    payload = client.get_info()
    print(f"[info] {payload!r}")
    return payload


@pytest.fixture(scope="module")
def listed(client: Ultimate64Client) -> list[str]:
    names = [str(c) for c in client.list_configs()]
    print(f"[configs] {len(names)} categories: {names!r}")
    return names


def pick_record(
    info: dict[str, Any],
    listed: list[str],
    *,
    c64u_allowed: bool,
    read_counts: Callable[[], dict[str, int]] | None = None,
) -> tuple[RecordedCategorySet | None, str]:
    """The record for a device's ``GET /v1/info`` and category listing.

    The firmware version picks among records with the same category list.
    When it names none of them (an unrecorded release), the per-category
    item counts, read through *read_counts*, pick the nearest record, so the
    module reports the firmware and count diff rather than failing as
    ambiguous.  Pure apart from what *read_counts* does.
    """
    generation = DeviceCapabilities.from_info(info).generation
    version = info.get("firmware_version")
    rec, why = record_for(generation, listed, c64u_allowed=c64u_allowed,
                          firmware_version=version)
    if rec is None and why.startswith("ambiguous") and read_counts is not None:
        rec, why = record_for(generation, listed, c64u_allowed=c64u_allowed,
                              firmware_version=version,
                              item_counts=read_counts())
    return rec, why


@pytest.fixture(scope="module")
def record(
    client: Ultimate64Client, info: dict[str, Any], listed: list[str]
) -> RecordedCategorySet:
    rec, why = pick_record(
        info, listed, c64u_allowed=bool(os.environ.get(C64U_ENV)),
        read_counts=lambda: {c: _item_count(client, c) for c in listed},
    )
    if rec is None:
        if why.startswith("ambiguous"):
            pytest.fail(why)
        pytest.skip(why)
    return rec


def _item_count(client: Ultimate64Client, category: str) -> int:
    resp = client.get_config_category(category)
    inner = resp.get(category)
    if inner is None:
        inner = next((v for k, v in resp.items()
                      if isinstance(k, str) and k.lower() == category.lower()), None)
    assert isinstance(inner, dict), f"unexpected shape for {category!r}: {resp!r}"
    return len(inner)


# --------------------------------------------------------------------------- #
# Tests                                                                        #
# --------------------------------------------------------------------------- #

def test_firmware_is_the_recorded_build(
    info: dict[str, Any], record: RecordedCategorySet
) -> None:
    why = firmware_mismatch(record, info.get("firmware_version"))
    assert not why, why


def test_category_list_matches_the_record(
    listed: list[str], record: RecordedCategorySet
) -> None:
    extra = sorted(set(listed) - record.categories)
    missing = sorted(record.categories - set(listed))
    assert not extra and not missing, (
        f"{record.generation} ({record.firmware}): device lists {extra!r} not in "
        f"the record, and not {missing!r} which the record has"
    )


def test_item_counts_and_totals_match_the_record(
    client: Ultimate64Client, listed: list[str], record: RecordedCategorySet,
    info: dict[str, Any],
) -> None:
    live = {cat: _item_count(client, cat) for cat in listed if cat in record.categories}
    for cat, n in sorted(live.items()):
        print(f"[count] {cat}: device {n}, record {record.item_counts[cat].items} "
              f"({'+'.join(record.item_counts[cat].basis)})")
    diffs = {cat: (n, record.item_counts[cat].items)
             for cat, n in live.items() if n != record.item_counts[cat].items}
    same_version = not firmware_mismatch(record, info.get("firmware_version"))
    build_note = (
        " The device reports the recorded version string, so this is a "
        "different build of that version: the record's counts equal upstream "
        "master source at the commit named in its counts_source, and do not "
        "equal the public v3.15 / v3.15a tags."
        if same_version else ""
    )
    assert not diffs, (
        f"{record.generation} ({record.firmware}): per-category item counts "
        f"differ, category -> (device, record): {diffs!r}.{build_note}"
    )
    # Vacuity guard: a count comparison over nothing passes.
    assert set(live) == record.categories, (
        f"compared {len(live)} of {len(record.categories)} recorded categories"
    )
    assert totals_for(live) == dict(record.totals), (
        f"{record.generation}: live totals {totals_for(live)!r} != record "
        f"{dict(record.totals)!r}"
    )
