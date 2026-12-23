"""Reset-on-entry to the factory-default baseline (issue #227).

Setup is verifiable, teardown is not: a killed run restores nothing, and
the next run can always reset.  So a lane that opts in starts by putting
the Ultimate 64's configuration back to the firmware's own factory
defaults and *then* asserting that it got there, instead of trusting the
previous lane's ``restore_state`` to have run.

The contract, as decided by the owner in #227:

* **The baseline is the firmware's factory default.**  Every flash on the
  bench answers YES to Reset Configuration, which is what keeps flash ==
  defaults (except an official C64U image, answered NO, after which
  ``flash_firmware`` resets the non-network categories in RAM only), so power-on and ``reset_to_default`` converge on the same
  state; Reformat Flash Disk is NO by default and YES only when a test
  needs it (owner, 2026-11-14).  There is no
  harness-owned table: each item map carries its own ``default``
  (``get_config_item``, #214) and the check is ``current == default`` per
  item.  Items without a ``default`` key (preset-file and info types) are
  reported, never asserted.
* **Scope of the guard.**  :func:`apply_factory_baseline` refuses the
  :data:`BASELINE_NEVER_TOUCH` names outright, in any casing, before any
  request.  Two boundaries worth knowing, both pre-existing:
  ``Ultimate64Client.reset_config_category_to_default`` type-checks its
  argument and nothing else, so **a direct client call bypasses the
  never-touch list entirely** -- the guard is in this module, not on the
  wire; and :data:`_EXCLUDED_MARKERS` is a spelling guard for those three
  names, not a network-store detector (see its own note).
* **Mechanism:** per-category ``PUT /v1/configs/{category}:reset_to_default``
  over the fixed covered set :data:`BASELINE_CATEGORIES`.  **Never** the
  global route (it iterates every store, network stores included, and each
  network store re-effectuates onto the live stack the device is reached
  over) and
  **never** a store in :data:`BASELINE_NEVER_TOUCH` — the three network
  stores, the SID socket store (its ``effectuate`` powers the socketed
  SIDs off) and the RTC (the next PUT writes the clock chip -- Ultimate
  line only; the C64 Ultimate has no ``Clock Settings`` store at all);
  each entry carries its reason, and
  :data:`BASELINE_NEVER_TOUCH_BY_GENERATION` says whether each store
  exists on each generation and what its reason was read against.
  Categories the device does not list are skipped with a log line — the
  C64 Ultimate's set differs (both devices' lists and per-category item
  counts are recorded, with their basis, in
  :data:`BASELINE_RECORDED_CATEGORY_SETS`).
* **Reset, then assert.**  On a shared device ``current != default`` at
  entry is the ordinary state whenever another lane is mid-run or just
  finished; that pre-reset drift is logged per item at INFO ("inherited
  drift") and is never a failure.  A mismatch *after* the reset means the
  reset did not take (the #204 shape: accepted, not applied) and raises
  :class:`U64BaselineError` naming category, item, current and default.
* **Memory-only.**  ``ConfigStore::reset`` sets ``staleFlash`` and writes
  nothing; a reboot reloads flash.  Applies immediately through each
  store's ``effectuate()`` (~100 ms per category); items the C64 only
  picks up at its own reset (cartridge ``.crt``, kernal, REU enable) take
  effect at the next ``reset()``, which a run does anyway.
* **Default on for the Ultimate line and the CBM line, off for
  unknown** (#266, #533; it was globally opt-in before, then off for the
  CBM line until it was measured).  The
  ``/Temp`` question is answered, and **the argument is the body gate, not
  the route table**: every request this module makes carries **no body at
  all**, and ``attachment_writer`` returns ``NULL`` for a body-less request
  before it constructs any ``TempfileWriter`` -- an explicit zero-length
  branch (``software/api/routes.cc:40-46``), not a property of which route
  was hit.  For this route the writer slot is ``NULL`` anyway
  (``API_CALL(PUT, configs, reset_to_default, NULL, ...)``,
  ``route_configs.cc:473``).  So the hypothetical "a PUT that attaches"
  cannot reach a request with no body, and the reset is free even on the
  leak-prone C64 Ultimate.
  **The residual is closed by source (#436)**: the body gate was first
  read on the 3.15 line, and whether 1.1.0 carried the same five-line
  gate was for a while an inference rather than a read.  The C64U's own
  route table has since been read at tag ``1.1.0``, and
  **every PUT route binds NULL** there -- so no PUT can attach on 1.1.0
  whatever the body gate does, while the upload POSTs bind
  ``&attachment_writer`` (``POST runners:modplay`` binds
  ``&attachment_reu``, a ``REUWriter``, not a ``TempfileWriter``).  The direction of that former residual is kept
  on the record because the counting rule itself has not changed:
  counting POST-with-body only is the **permissive** side,
  not the conservative one: an uncounted attachment never advances
  ``_pending_temp_attachments``, so the budget is never reached, the
  hygiene pass never fires, and the counter reads zero while the device
  accumulates.  That direction is why the table was read rather than
  assumed.  The read establishes only that such a request *creates* an
  attachment; that accumulated attachments crash the firmware is stated in
  ``docs/u64_recovery.md`` § "When power-cycle is the only option", not
  something this citation shows.
  The default was off for the C64 Ultimate from #266 until #533 because
  that device reached the bench over WiFi, whose reconnection after a power
  cycle is known unreliable, and no never-touch store protected it; it was
  measured 2026-12-18 on an official 1.2.1 image (n=1, the unmodified manager
  path with the switch on, over WiFi: the network, WiFi, SID socket and
  clock stores were byte-identical after, #533) and the owner set both
  lines to the same default (2026-12-09), so a test does not have to
  assume a different starting state depending on which device it locked.
  The default consults
  :data:`BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION` rather than being one
  global boolean.  An ``unknown`` generation (an unreadable or timed-out
  probe, #262) resolves **off**: a reset must never arm on a device the
  harness failed to identify.  Above that the switch is tri-state and
  device-independent (:func:`resolve_baseline_on_entry`): an explicit
  ``baseline_on_entry=`` wins, then ``U64_BASELINE_ON_ENTRY`` either way
  -- which is how a lane opts out, or opts an ``unknown`` grade in -- then the
  generation default.  ``HarnessConfig.u64_baseline_on_entry = None`` still
  means "nobody asked".  Opting out means no requests at all, and the
  resolved value is logged at INFO on every acquire with the device, the
  generation and what decided it.  One measurement remains open and is
  *not* what any of this rests on: whether a covered store's
  ``effectuate()`` pulses the C64 reset.
* **Inside the lock.**  ``create_manager(backend="u64")`` runs the reset
  right after the ``DeviceLock`` is acquired and before the transport is
  handed out.  Calling :func:`apply_factory_baseline` directly without the
  lock gets the #194 unlocked-client notice (the same mechanism, not a
  second one); it is a notice, not a refusal.

``snapshot_state``/``restore_state`` (restore-on-exit) are untouched: they
remain the courtesy, this is the correctness mechanism.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ..config import U64_BASELINE_ON_ENTRY_ENV, resolve_baseline_on_entry_env
from .ultimate64_client import Ultimate64Client, Ultimate64Error

try:
    from .device_lock import warn_unlocked_client as _warn_unlocked_client

    _HAS_DEVICE_LOCK = True
except ImportError:  # pragma: no cover
    _HAS_DEVICE_LOCK = False

_log = logging.getLogger(__name__)

__all__ = [
    "BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION",
    "BASELINE_ON_ENTRY_ENV",
    "BASELINE_CATEGORIES",
    "BASELINE_EXCLUDED_CATEGORIES",
    "BASELINE_NEVER_TOUCH",
    "BASELINE_NEVER_TOUCH_BY_GENERATION",
    "BASELINE_RECORDED_CATEGORY_SETS",
    "BASELINE_UNCLASSIFIED_CATEGORIES",
    "BaselineReport",
    "CategoryItemCount",
    "RecordedCategorySet",
    "U64BaselineError",
    "apply_factory_baseline",
    "baseline_default_for_generation",
    "baseline_on_entry_enabled",
    "recorded_set_for",
    "resolve_baseline_on_entry",
]

#: The one environment switch, shared with ``HarnessConfig.from_env``.
#: Both paths resolve it through
#: :func:`c64_test_harness.config.resolve_baseline_on_entry_env`, so the
#: precedence is identical: the convention form
#: ``C64TEST_U64_BASELINE_ON_ENTRY`` wins when both are set.  ``1`` /
#: ``true`` / ``yes`` / ``on``, case-insensitive.
BASELINE_ON_ENTRY_ENV = U64_BASELINE_ON_ENTRY_ENV

#: What a lane gets when **neither** switch is set, **per device
#: generation** (``DeviceCapabilities.generation``).  Not a single global
#: boolean, because ``unknown`` must stay off.
#:
#: * ``"ultimate"`` (the U64E, 3.x) -- **on**.  The entry reset is bodyless
#:   throughout (category GET, bodyless ``reset_to_default`` PUT, item
#:   GETs), so it costs no ``/Temp`` attachment, and the device is on
#:   wired ethernet.
#: * ``"cbm"`` (the C64 Ultimate, 1.x) -- **on** since #533, the same as
#:   the Ultimate line, so a test does not start from a different state
#:   depending on which device it locked.  The reset is bodyless here too
#:   (every PUT route in the 1.1.0 route table binds NULL -- #436, above).
#:   It was off from #266 until #533 because the device reached the bench
#:   over WiFi whose reconnection after a power cycle is known unreliable;
#:   the stores that link depends on are in :data:`BASELINE_NEVER_TOUCH`,
#:   which :func:`apply_factory_baseline` enforces on every call (the
#:   default categories included), and an official 1.2.1 unit left them
#:   byte-identical through the manager path (#533, n=1, over WiFi).
#:   ``U64_BASELINE_ON_ENTRY=0`` is the opt-out.
#: * ``"unknown"`` -- **off**.  An unreadable or timed-out probe (#262)
#:   must never arm a reset on a device the harness failed to identify;
#:   the C64U is exactly the device a slow probe mis-grades.
#:
#: Anything not listed resolves off (:func:`baseline_default_for_generation`).
BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION: dict[str, bool] = {
    "ultimate": True,
    "cbm": True,
    "unknown": False,
}

#: The stores the entry reset covers, by canonical firmware name (the
#: per-category route is a case-insensitive exact match for a name with
#: no glob characters).  Machine, SID addressing, audio, drive, tape,
#: printer, LED, modem and UI stores, plus the two C64U-only stores
#: ``Speaker Mixer`` and ``Keyboard Lighting``.  ``U64 Specific Settings``
#: is included even though its ``effectuate()`` rewrites the CPU-speed
#: registers unconditionally (owner decision, #227; the C64U UCI hazard
#: is unestablished here).  Absent categories are skipped, not errors --
#: which is what makes the two C64U-only stores no-ops on the U64E.
#:
#: ``Speaker Mixer`` and ``Keyboard Lighting`` are covered by owner decision
#: 2026-09-15 (#310), on a source reading at tag 1.1.0 -- not a measurement;
#: nobody has reset either on the device.  ``Speaker Mixer`` is compiled
#: only under ``#if U64 == 2`` (``software/u64/u64_config.cc:433-449``) and
#: its apply step only sets speaker enable, volume and pan
#: (``u64_config.cc:1164-1199``); ``Keyboard Lighting``'s rewrites the
#: keyboard LED registers (``software/u64/bling_board.cc:757-787``).
#: Neither has a network, power-rail, detection or persistent-chip
#: write-back path.  The entry reset now runs on the C64U by default (#533),
#: so they are reset unless ``U64_BASELINE_ON_ENTRY=0`` opts out.
#:
#: Per-store item counts, per recorded device and with their basis, are in
#: :data:`BASELINE_RECORDED_CATEGORY_SETS`.
#: ``SID Sockets Configuration`` and ``Clock Settings`` are **not** here
#: and can never be — see :data:`BASELINE_NEVER_TOUCH`.
BASELINE_CATEGORIES: tuple[str, ...] = (
    "C64 and Cartridge Settings",
    "U64 Specific Settings",
    "SID Addressing",
    "Audio Mixer",
    "Drive A Settings",
    "Drive B Settings",
    "SoftIEC Drive Settings",
    "Tape Settings",
    "Printer Settings",
    "LED Strip Settings",
    "Modem Settings",
    "User Interface Settings",
    "Speaker Mixer",
    "Keyboard Lighting",
)

#: Stores the entry-baseline reset never resets and never asserts, each with
#: the reason it is here (firmware citations are to the 1541ultimate
#: ``v3.15`` line, a local pre-release checkout).  Passing one to
#: :func:`apply_factory_baseline` as a category or in ``exempt=`` raises
#: ``ValueError`` carrying the reason, before any request.  Pinned literally
#: by ``tests/test_entry_baseline.py``.
#:
#: **This is apply_factory_baseline's contract, not a claim that the harness
#: never writes these stores** (owner decision on #263, 2026-09-15).  Two
#: sanctioned writes exist, both of the one item ``Network Settings > FTP
#: File Service = Enabled``: the ``/Temp`` hygiene pass,
#: ``Ultimate64Client._run_temp_hygiene``, at most once per device per
#: process, only for a client that has leaked attachments or for the handover
#: sweep (#511), and only after that sweep failed (FTP refused is the case it
#: exists for -- the service is off by default on C64U 1.1.0); and
#: ``ultimate64_helpers.enable_ftp_service`` (#546), which a ``DeviceLock``
#: holder calls deliberately, and which writes only when the item is not
#: already enabled.  Neither saves to flash; both persist until a firmware
#: power-on and are not restored, so a ``Network Settings`` state found on a
#: device may be one of them rather than anyone's decision.
BASELINE_NEVER_TOUCH: dict[str, str] = {
    "Ethernet Settings": (
        "a reset DROPS THE LEASE MID-REQUEST on a DHCP device.  "
        "ConfigStore::reset is followed by effectuate(), and "
        "NetworkInterface::effectuate_settings, on an initialised, link-up "
        "interface, calls dhcp_stop() -> dhcp_release_and_stop "
        "(lwip/src/core/ipv4/dhcp.c:1325-1390), which sends DHCP_RELEASE and "
        "then netif_set_addr(netif, IP4_ADDR_ANY4, ...): the address the "
        "REST request arrived on is zeroed and DISCOVER re-runs.  On a "
        "statically addressed device the same path takes the else branch, "
        "dhcp_stop() + netif_set_addr(my_ip, ...) -- which is why TESTS MUST "
        "NEVER CONFIGURE A STATIC ADDRESS: it is this code path, reached "
        "through a store that looks inert (pinned by "
        "tests/test_entry_baseline_default_on.py).  On a device reached over "
        "WiFi, whose reconnection is known unreliable (the C64 Ultimate), "
        "that is the device-loss path -- see the "
        "WiFi settings entry.  "
        "TWO RETRACTED READINGS, both of which looked cited and were not: "
        "(1) 'reset_to_default flips a static-addressed device to DHCP "
        "(192.168.2.64/24) and strands it' -- wrong, the device is already "
        "on DHCP and those static fields are unused factory defaults "
        "(net_config[], network_interface.cc:26-38), measured U64E "
        "2026-09-10, all five items already at default.  (2) 'the 3.15 "
        "source only re-starts DHCP when it is not already running, so the "
        "reset is a live no-op' -- that guard is REAL but it is NOT a "
        "property of the whole line: it arrived in 6b5ffc21 (upstream #805, "
        "merged to test-merge 2026-08-27, now on GideonZ master and in the "
        "public v3.15/v3.15a release tags).  Firmware without it releases "
        "the lease: the C64 Ultimate's 1.1.0 and fork builds from before "
        "#805 are examples.  "
        "Upstream (v3.14e checkout, network_interface.cc:406) and the "
        "C64U's 1.1.0 "
        "line call dhcp_stop() UNCONDITIONALLY on a link-up interface.  So "
        "the guard is a property of builds that carry #805, not of the line, "
        "and the category stays never-touch whatever a given build does"
    ),
    "Network Settings": (
        "reset blanks Network Password (default \"\") and the syslog server, "
        "restores Host Name to the product default, and re-ENABLES every "
        "service: Ultimate Ident/DMA, Telnet, FTP, Web and SNTP all default "
        "to 1 = Enabled (network_config.cc:15-36), and "
        "NetworkConfig::effectuate_settings restarts SNTP (:71-75).  "
        "CORRECTED 2026-09-11 from the 3.15 source: the earlier reason said "
        "the reset \"blanks ... the FTP/Telnet/Web/SNTP service flags\", "
        "which has the direction backwards -- it turns them on, which is a "
        "security-shaped change on a shared bench rather than a loss of "
        "function, and it would silently undo a deliberate service-off "
        "state.  It does not touch the addressing, so it is a milder case "
        "than Ethernet Settings; it stays never-touch for the blanked "
        "password"
    ),
    "WiFi settings": (
        "DEVICE-LOSS RISK, not a connectivity inconvenience.  The C64 "
        "Ultimate's reconnection after a "
        "power cycle is KNOWN UNRELIABLE: the owner has seen it fail to "
        "rejoin the wireless network after a hard power cycle, saved a "
        "working WiFi configuration to flash deliberately, and confirmed the "
        "rejoin only by standing at the device (owner testimony, measured "
        "2026-09-11).  reset_to_default here "
        "would discard that saved-and-verified configuration in RAM and "
        "re-effectuate the stack the device is reached over "
        "(NetworkLWIP_WiFi::effectuate_settings, network_esp32.cc:126-147 -> "
        "NetworkInterface::effectuate_settings, network_interface.cc:364-423; "
        "the store carries the same Use DHCP / 192.168.2.64 addressing block, "
        "wifi_config[] :34-58).  If it does not come back there is no remote "
        "remedy AT ALL -- not reboot(), not FTP, not any REST route -- only "
        "someone at the device.  This is why the store stays out of the "
        "covered set now that the entry baseline runs on the cbm generation "
        "by default (#533; measured n=1 on official 1.2.1 over WiFi: the "
        "store was byte-identical after the entry reset).  Read from the 3.15 "
        "source, and for the 1.x line from network_esp32.cc, where on "
        "U64 == 2 the radio "
        "on/off inside that effectuate is commented out, so what a reset "
        "does to a live C64U WiFi link is unmeasured and must stay that way"
    ),
    "SID Sockets Configuration": (
        "ConfigStore::reset sets SID Socket 1/2=Disabled, then "
        "U64SidSockets::effectuate_settings (u64_config.cc:744-800) writes "
        "regulator bits 0 to the PLD SIDCTRL / I2C: the reset cuts socket "
        "power and the detection state (measured U64E, two 8580s, 2026-09-05, "
        "n=3: all six items flip Enabled->Disabled, 8580->None, 22 nF->470 pF) "
        "while the report reads clean, so the socketed SIDs are POWERED OFF "
        "with nothing to say so.  Detection never re-runs over REST (only at "
        "boot or from the on-device menu); recovery is a per-item PUT of the "
        "detected values, which re-effectuates the regulators (both 8580s "
        "alive on the OSC3 stride probe afterwards, 3/3) -- and on a 6581 "
        "bench that PUT applies socket voltage without the human 12 V "
        "approval detection waits for (u64_config.cc:698-705).  The values "
        "are detection results, not reset products ('8580'/'Enabled'/'22 nF' "
        "vs defaults 'None'/'Disabled'/'470 pF', power-cycle-stable, n=1; a "
        "6581 bench also writes the 1K Ohm Resistor items, "
        "u64_config.cc:704/708)"
    ),
    "Clock Settings": (
        "ULTIMATE LINE ONLY (read at 7f6fcb51, the U64E's then flashed fork "
        "build: rtc_i2c.cc:79-80 registers the store, "
        "target/u64/nios2/ultimate/Makefile:67 builds it).  "
        "the RTC (Year..Seconds, defaults 2015-10-13 16:52:55, rtc.cc:26-34). "
        "RtcConfigStore::effectuate is empty, so a reset only sets RAM + "
        "staleEffect and shows neither drift nor mismatch -- the RAM items "
        "already read the 2015 defaults before any reset, because "
        "at_open_config fills them from the chip only when the on-device "
        "menu opens (measured U64E 2026-09-05) -- while arming the rollback: "
        "the next PUT to the category runs at_close_config (rtc.cc:350-409), "
        "which writes every item, 2015 included, to the RTC chip.  "
        "ON THE C64 ULTIMATE THIS STORE DOES NOT EXIST and this reason has "
        "no subject: the u64ii target at tag 1.1.0 builds rtc_dummy.cc "
        "(target/u64ii/riscv/ultimate/Makefile:70), which registers no store "
        "(read from source), and Clock Settings is absent from that device's "
        "GET /v1/configs (measured C64U fw 1.1.0, 2026-09-15, n=1, #287).  "
        "The entry stays: on the C64U its absence is harmless -- "
        "apply_factory_baseline skips unlisted categories, and refusing a "
        "name that cannot be passed costs nothing -- while removing it would "
        "unprotect the U64E, where the rollback argument above holds"
    ),
}

#: The never-touch names as a tuple (the pre-review name; kept as the
#: public alias of :data:`BASELINE_NEVER_TOUCH`'s keys).
BASELINE_EXCLUDED_CATEGORIES: tuple[str, ...] = tuple(BASELINE_NEVER_TOUCH)


@dataclass(frozen=True)
class CategoryItemCount:
    """One category's REST-visible item count, and how it is known.

    ``basis`` is ``("device-read",)``, ``("source-derived",)`` or both.  A
    device read is one bodyless ``GET /v1/configs/<category>``; a source
    derivation preprocesses the store's ``t_cfg_definition[]`` with the
    target's own build flags and counts the five types ``emit_store``
    emits (STRING, STRFUNC, STRPASS, ENUM, VALUE).  The count is a
    compile-time property of the build (items are appended only when a
    store is constructed), so ``firmware`` is part of the claim.
    """

    items: int
    basis: tuple[str, ...]
    firmware: str
    date: str


def _counted(
    counts: Mapping[str, int], *, basis: tuple[str, ...], firmware: str, date: str
) -> dict[str, CategoryItemCount]:
    return {
        cat: CategoryItemCount(items=n, basis=basis, firmware=firmware, date=date)
        for cat, n in counts.items()
    }


@dataclass(frozen=True)
class RecordedCategorySet:
    """One device's ``GET /v1/configs`` category list and item counts.

    The category set and the item counts are compile-time properties of a
    firmware build, so a record is per hardware type *and* firmware: a store
    appearing in a newer build's list, or an item count moving, is exactly
    what these records exist to make visible.

    ``totals`` holds ``covered`` / ``never_touch`` / ``neither`` / ``all``
    item totals over this record's categories, bucketed by
    :data:`BASELINE_CATEGORIES` and :data:`BASELINE_NEVER_TOUCH`;
    ``counts_source`` says how the counts were obtained and ``residuals``
    records what is known to disagree with them and is not resolved.
    """

    generation: str
    device: str
    firmware: str
    date: str
    source: str
    categories: frozenset[str]
    item_counts: Mapping[str, CategoryItemCount]
    totals: Mapping[str, int]
    counts_source: str
    residuals: str = ""


#: **The one place the entry baseline's category lists and item counts
#: live, per hardware type (a record per device, keyed by name; a generation
#: can have more than one).**  Docs cite this table by name instead of
#: restating its figures: the item count moved four times in three days
#: while it lived only in prose (#286, #288, #292; #342).
#:
#: Each record has its category list and source, then per category an item
#: count with basis, firmware and date, then the covered / never-touch /
#: neither / all totals.  The category lists are device listings taken
#: verbatim, never projected from source.  The two Ultimate-line records
#: (``ultimate``, ``ultimate-c64u``) are device-read on 3.15a development
#: builds, and the ``cbm-1.2.1`` record is device-read on the official
#: image; the ``cbm`` (1.1.0) record's counts are **source-derived only,
#: unverified** until a per-category read succeeds.  Re-read the counts
#: from a device (and, for a derivation, with the method the record's
#: ``counts_source`` names) rather than trusting the literal copies in the
#: tests, which only catch an edit, not a wrong count.
#:
#: ``tests/test_entry_baseline.py`` asserts that every name in every record
#: is classified (in :data:`BASELINE_CATEGORIES`, :data:`BASELINE_NEVER_TOUCH`
#: or :data:`BASELINE_UNCLASSIFIED_CATEGORIES`), so a store a device lists
#: without anyone having decided about it fails a test instead of being
#: silently never reset.  It also asserts that each record's totals agree
#: with those lists and with the sum of its per-category counts, and
#: ``tests/test_entry_baseline_table_live.py`` compares a device against
#: its record.  When a firmware update changes a device's list or counts,
#: re-read them (bodyless GETs, zero ``/Temp`` cost) and update the record's
#: firmware and date too.
BASELINE_RECORDED_CATEGORY_SETS: dict[str, RecordedCategorySet] = {
    "ultimate": RecordedCategorySet(
        generation="ultimate",
        device="Ultimate 64 Elite",
        firmware="3.15a (development build based on upstream master, core 1.51)",
        date="2026-12-15",
        source=(
            "one bodyless GET /v1/configs and one bodyless GET per category on "
            "an Ultimate 64 Elite running a 3.15a development build based on "
            "upstream master (GET /v1/info: product 'Ultimate 64 Elite', "
            "firmware_version 3.15a, core 1.51), DeviceLock held, zero /Temp "
            "cost, n=1: 19 categories.  The firmware's item counts are a compile-time property "
            "of the build and were read from a development build, so they "
            "may move with upstream"
        ),
        categories=frozenset({
            "Audio Mixer", "SID Sockets Configuration", "UltiSID Configuration",
            "SID Addressing", "U64 Specific Settings",
            "C64 and Cartridge Settings", "Clock Settings",
            "SoftIEC Drive Settings", "Printer Settings", "Network Settings",
            "Ethernet Settings", "WiFi settings", "Tape Settings",
            "LED Strip Settings", "Drive A Settings", "Drive B Settings",
            "Data Streams", "Modem Settings", "User Interface Settings",
        }),
        item_counts=_counted(
            {
                "Audio Mixer": 21, "SID Sockets Configuration": 8,
                "UltiSID Configuration": 8, "SID Addressing": 8,
                "U64 Specific Settings": 27, "C64 and Cartridge Settings": 19,
                "Clock Settings": 7, "SoftIEC Drive Settings": 4,
                "Printer Settings": 11, "Network Settings": 14,
                "Ethernet Settings": 5, "WiFi settings": 6, "Tape Settings": 1,
                "LED Strip Settings": 8, "Drive A Settings": 14,
                "Drive B Settings": 14, "Data Streams": 4, "Modem Settings": 16,
                "User Interface Settings": 11,
            },
            basis=("device-read",),
            firmware="3.15a (development build based on upstream master, core 1.51)",
            date="2026-12-15",
        ),
        totals={"covered": 154, "never_touch": 40, "neither": 12, "all": 206},
        counts_source=(
            "device-read 2026-12-15: one bodyless per-category GET per listed "
            "category on an Ultimate 64 Elite (3.15a development build based "
            "on upstream master, core 1.51; DeviceLock held).  Source check "
            "2026-12-16 (GideonZ/1541ultimate, read with the GitHub API): each "
            "category's t_cfg_definition[] run through the preprocessor with "
            "the u64 target's flags (-DU64=1; among the Makefile defines only U64 gates items in these tables, DEVELOPER being unset or 0 on every target and CLOCK_FREQ gating items only at 62.5 or 50 MHz) counts the same as this record "
            "in all 19 categories at upstream master ce87e8a9, so the "
            "counts agree with source there.  At public v3.15 (68b78f50) and "
            "v3.15a (dddd29b2) they do not: SoftIEC Drive Settings is 2 and "
            "User Interface Settings is 10.  Master adds the 'Partition "
            "config file' and 'Log Every Operation' items to the first and "
            "'Filename view' to the second; 'Temp Auto Cleanup' and 'Temp "
            "Subfolders' are already among the ten at v3.15 and v3.15a.  So "
            "this record describes a build of upstream master, not a public "
            "release.  Item counts are a compile-time property of the build "
            "and may move with upstream"
        ),
    ),
    "ultimate-c64u": RecordedCategorySet(
        generation="ultimate",
        device="C64 Ultimate hardware on Ultimate-line firmware",
        firmware="3.15a (development build based on upstream master, core 1.51)",
        date="2026-12-15",
        source=(
            "one bodyless GET /v1/configs and one bodyless GET per category on "
            "C64 Ultimate hardware running a 3.15a development build based on "
            "upstream master (GET /v1/info: product 'Ultimate 64-II', "
            "firmware_version 3.15a, core 1.51, which grades generation "
            "'ultimate'), DeviceLock held, zero /Temp cost, n=1: 19 "
            "categories.  Against the Elite's list it has 'Speaker Mixer' and "
            "no 'Clock Settings'; it also has no 'Keyboard Lighting' (the "
            "1.1.0 record does).  The product string is not a key (it is "
            "reported, not verified as stable); "
            "recorded_set_for selects between this record and 'ultimate' by "
            "the category list.  Item counts are a compile-time property of "
            "the build and were read from a development build, so they may "
            "move with upstream"
        ),
        categories=frozenset({
            "Audio Mixer", "Speaker Mixer", "SID Sockets Configuration",
            "UltiSID Configuration", "SID Addressing", "U64 Specific Settings",
            "C64 and Cartridge Settings", "SoftIEC Drive Settings",
            "Printer Settings", "Network Settings", "Ethernet Settings",
            "WiFi settings", "Tape Settings", "LED Strip Settings",
            "Drive A Settings", "Drive B Settings", "Data Streams",
            "Modem Settings", "User Interface Settings",
        }),
        item_counts=_counted(
            {
                "Audio Mixer": 21, "Speaker Mixer": 11,
                "SID Sockets Configuration": 8, "UltiSID Configuration": 8,
                "SID Addressing": 8, "U64 Specific Settings": 29,
                "C64 and Cartridge Settings": 19, "SoftIEC Drive Settings": 4,
                "Printer Settings": 11, "Network Settings": 14,
                "Ethernet Settings": 5, "WiFi settings": 6, "Tape Settings": 1,
                "LED Strip Settings": 8, "Drive A Settings": 14,
                "Drive B Settings": 14, "Data Streams": 4, "Modem Settings": 16,
                "User Interface Settings": 11,
            },
            basis=("device-read",),
            firmware="3.15a (development build based on upstream master, core 1.51)",
            date="2026-12-15",
        ),
        totals={"covered": 167, "never_touch": 33, "neither": 12, "all": 212},
        counts_source=(
            "device-read 2026-12-15: one bodyless per-category GET per listed "
            "category on C64 Ultimate hardware (3.15a development build based "
            "on upstream master, core 1.51; DeviceLock held).  Source check "
            "2026-12-16: the u64ii target's flags (-DU64=2; the same note on the other defines applies) give the same "
            "count as this record in all 19 categories at upstream master "
            "ce87e8a9 (GideonZ/1541ultimate).  At public v3.15 and v3.15a "
            "four differ from this record: 'SoftIEC Drive Settings' 2, 'User "
            "Interface Settings' 10, 'U64 Specific Settings' 28 and 'WiFi "
            "settings' 5, so this record also describes a build of master, "
            "not a public release.  Against the Elite's counts 'U64 Specific "
            "Settings' has 29 items, not 27 (no 'Speaker Enable' or 'Speaker "
            "Volume (SpkDat)'; adds 'HDMI Scan Resolution', 'Power On After "
            "Power Loss', 'Wake On Wi-Fi' and 'Recovery Server'), and "
            "'Speaker Mixer' has 11.  Item counts are a compile-time property "
            "of the build: this is one development build, and they may move "
            "with upstream"
        ),
        residuals=(
            "'SID Sockets Configuration' reads current != default on this "
            "device and on the Elite before any test runs (it reflects the "
            "fitted hardware); every other item read current == default apart "
            "from the saved time zone"
        ),
    ),
    "cbm": RecordedCategorySet(
        generation="cbm",
        device="C64U (C64 Ultimate)",
        firmware="1.1.0 (tag 1.1.0 = 7b628eb1, u64ii target)",
        date="2026-09-15",
        source=(
            "one bodyless GET /v1/configs, DeviceLock held, zero /Temp cost, "
            "n=1, taken by the supervisor and recorded in #287; item counts "
            "per category NOT read"
        ),
        categories=frozenset({
            "Audio Mixer", "Speaker Mixer", "SID Sockets Configuration",
            "UltiSID Configuration", "SID Addressing", "U64 Specific Settings",
            "C64 and Cartridge Settings", "SoftIEC Drive Settings",
            "Printer Settings", "Network Settings", "Ethernet Settings",
            "WiFi settings", "Tape Settings", "LED Strip Settings",
            "Keyboard Lighting", "Drive A Settings", "Drive B Settings",
            "Data Streams", "Modem Settings", "User Interface Settings",
        }),
        item_counts=_counted(
            {
                "Audio Mixer": 20, "Speaker Mixer": 11,
                "SID Sockets Configuration": 8, "UltiSID Configuration": 8,
                "SID Addressing": 8, "U64 Specific Settings": 22,
                "C64 and Cartridge Settings": 19, "SoftIEC Drive Settings": 3,
                "Printer Settings": 11, "Network Settings": 14,
                "Ethernet Settings": 5, "WiFi settings": 5, "Tape Settings": 1,
                "LED Strip Settings": 7, "Keyboard Lighting": 7,
                "Drive A Settings": 13, "Drive B Settings": 13,
                "Data Streams": 4, "Modem Settings": 16,
                "User Interface Settings": 6,
            },
            basis=("source-derived",),
            firmware="1.1.0 (tag 1.1.0 = 7b628eb1, u64ii target)",
            date="2026-09-15",
        ),
        totals={"covered": 157, "never_touch": 32, "neither": 12, "all": 201},
        counts_source=(
            "SOURCE-DERIVED ONLY, UNVERIFIED: the C64U's item lists have never "
            "been read on the device (a bodyless per-category GET costs zero "
            "/Temp attachments; the device was unreachable when last "
            "attempted).  Derived 2026-09-15 for #342 from firmware source at "
            "tag 1.1.0 (7b628eb1): each store's t_cfg_definition[] run through "
            "cc -E -P with the u64ii build flags from "
            "target/u64ii/riscv/ultimate/Makefile:226 (-DRISCV -DU64=2 "
            "-DUSB2513 -DOS -DCLOCK_FREQ=100000000 -DFP_SUPPORT=1 "
            "-DCOMMODORE=1; no DEVELOPER), counting the five REST-visible types "
            "STRING, STRFUNC, STRPASS, ENUM and VALUE.  Drive A and Drive B "
            "each copy the one c1541_config array (drive/c1541.cc:44-65; the "
            "constructor edits defaults, not the item list).  "
            "The 194 quoted for this device before #342 was the same projection "
            "with Keyboard Lighting (7 items, u64/bling_board.cc:42-51) left "
            "out: that store calls cfg->hide(), which hides it from the "
            "on-device menu only -- emit_store and GET /v1/configs do not "
            "consult it, so it is REST-visible and counts.  The flags matter: "
            "without -DCOMMODORE=1 User Interface Settings has 8 items, not 6"
        ),
    ),
    "cbm-1.2.1": RecordedCategorySet(
        generation="cbm",
        device="C64 Ultimate hardware, official 1.2.1 image",
        firmware="1.2.1 (official image, core 1.50)",
        date="2026-12-18",
        source=(
            "one bodyless GET /v1/configs and one bodyless GET per category on "
            "C64 Ultimate hardware running the official 1.2.1 image loaded "
            "volatile (never flashed) (GET /v1/info: product 'C64 Ultimate', "
            "firmware_version 1.2.1, core 1.50, which grades generation "
            "'cbm'), DeviceLock held, zero /Temp cost, n=1: 20 categories, "
            "the same list as the 1.1.0 record.  recorded_set_for selects "
            "between this record and 'cbm' by firmware version, with item "
            "counts as the tie-break when the version is unknown"
        ),
        categories=frozenset({
            "Audio Mixer", "Speaker Mixer", "SID Sockets Configuration",
            "UltiSID Configuration", "SID Addressing", "U64 Specific Settings",
            "C64 and Cartridge Settings", "SoftIEC Drive Settings",
            "Printer Settings", "Network Settings", "Ethernet Settings",
            "WiFi settings", "Tape Settings", "LED Strip Settings",
            "Keyboard Lighting", "Drive A Settings", "Drive B Settings",
            "Data Streams", "Modem Settings", "User Interface Settings",
        }),
        item_counts=_counted(
            {
                "Audio Mixer": 21, "Speaker Mixer": 11,
                "SID Sockets Configuration": 8, "UltiSID Configuration": 8,
                "SID Addressing": 8, "U64 Specific Settings": 29,
                "C64 and Cartridge Settings": 19, "SoftIEC Drive Settings": 3,
                "Printer Settings": 11, "Network Settings": 14,
                "Ethernet Settings": 5, "WiFi settings": 5, "Tape Settings": 1,
                "LED Strip Settings": 7, "Keyboard Lighting": 7,
                "Drive A Settings": 14, "Drive B Settings": 14,
                "Data Streams": 4, "Modem Settings": 16,
                "User Interface Settings": 8,
            },
            basis=("device-read",),
            firmware="1.2.1 (official image, core 1.50)",
            date="2026-12-18",
        ),
        totals={"covered": 169, "never_touch": 32, "neither": 12, "all": 213},
        counts_source=(
            "device-read 2026-12-18: one bodyless per-category GET per listed "
            "category on C64 Ultimate hardware running the official 1.2.1 "
            "image (volatile load, DeviceLock held), two identical pre-run reads in one session (n=2).  Against the 1.1.0 "
            "record five categories differ: 'Audio Mixer' 21 vs 20, 'U64 "
            "Specific Settings' 29 vs 22, 'Drive A Settings' 14 vs 13, 'Drive "
            "B Settings' 14 vs 13 and 'User Interface Settings' 8 vs 6; the "
            "other fifteen agree.  No source reading of 1.2.1 exists here.  "
            "Item counts are a compile-time property of the build"
        ),
    ),
}

def _record_version(record: RecordedCategorySet) -> str:
    """The firmware version word of a record (``"1.1.0"``, ``"3.15a"``)."""
    words = record.firmware.split()
    return words[0] if words else ""


def _count_distance(
    record: RecordedCategorySet, counts: Mapping[str, int]
) -> int:
    """Categories whose item count differs between *record* and *counts*.

    A category present on one side only counts as a difference.
    """
    recorded = {c: n.items for c, n in record.item_counts.items()}
    names = set(recorded) | set(counts)
    return sum(1 for c in names if recorded.get(c) != counts.get(c))


def recorded_set_for(
    generation: str | None,
    categories: Iterable[str] | None = None,
    firmware_version: str | None = None,
    item_counts: Mapping[str, int] | None = None,
) -> RecordedCategorySet | None:
    """The record for a device of *generation* that lists *categories*.

    A generation can have more than one record: the Ultimate line runs on
    the Elite (which lists ``Clock Settings``) and on C64 Ultimate hardware
    (which lists ``Speaker Mixer`` instead), and the C64 Ultimate has one
    record per firmware (1.1.0 and the official 1.2.1 list the same
    categories).  Records are keyed by name; among those whose
    ``generation`` matches, the choice is made in three steps, hardware
    first so that a version can never pick the other hardware's record:

    1. *categories*: the candidates whose category list differs least from
       *categories* are kept, so a new or missing store on a known device
       still selects its record.  Skipped when *categories* is ``None``.
    2. *firmware_version* (``GET /v1/info``'s ``firmware_version``, compared
       with the first word of each record's ``firmware``): when it equals
       some remaining candidates' version only those stay; when it matches
       none (or is ``None``) every remaining candidate stays, so an unknown
       version still selects a record and shows up as a diff.
    3. *item_counts* (``{category: count}``): candidates still tied are
       ranked by how many categories' counts differ.

    A tie that survives every step is ambiguous and answers ``None`` (no
    guess).  ``None`` also when the generation has no record.  Pure: no I/O.
    """
    candidates = [r for r in BASELINE_RECORDED_CATEGORY_SETS.values()
                  if r.generation == (generation or "")]
    if not candidates:
        return None
    if categories is not None and len(candidates) > 1:
        listed = frozenset(str(c) for c in categories)
        best = min(len(r.categories ^ listed) for r in candidates)
        candidates = [r for r in candidates if len(r.categories ^ listed) == best]
    if len(candidates) > 1 and firmware_version is not None:
        wanted = str(firmware_version).strip()
        by_version = [r for r in candidates if _record_version(r) == wanted]
        if by_version:
            candidates = by_version
    if len(candidates) > 1 and item_counts is not None:
        counts = {str(c): int(n) for c, n in item_counts.items()}
        best = min(_count_distance(r, counts) for r in candidates)
        candidates = [r for r in candidates if _count_distance(r, counts) == best]
    return candidates[0] if len(candidates) == 1 else None


#: Categories a recorded device lists that are **in neither list**: not in
#: the covered set (so the entry reset never resets them) and not refused
#: as an argument either.  Recorded explicitly so "nobody has decided" is
#: a stated fact rather than an absence.  Moving one into
#: :data:`BASELINE_CATEGORIES` or :data:`BASELINE_NEVER_TOUCH` is an owner
#: decision (#227), not an edit to make because a test went green.
BASELINE_UNCLASSIFIED_CATEGORIES: dict[str, str] = {
    "UltiSID Configuration": (
        "both generations; outside the #227 covered set and never reviewed "
        "for it.  No firmware reading recorded here"
    ),
    "Data Streams": (
        "both generations; outside the #227 covered set and never reviewed "
        "for it.  No firmware reading recorded here"
    ),
}

#: Per never-touch store, per recorded device: whether the store exists there
#: and what its reason was read against.  The inner keys are *record* names
#: (keys of :data:`BASELINE_RECORDED_CATEGORY_SETS`), not generations; the
#: ``_BY_GENERATION`` in the name is historical and kept for API stability.  Every value starts with
#: ``"present"`` or ``"absent"``, and ``tests/test_entry_baseline.py``
#: checks that word against :data:`BASELINE_RECORDED_CATEGORY_SETS`.  All
#: five reasons in :data:`BASELINE_NEVER_TOUCH` were written from the 3.15
#: line (a local pre-release checkout); on the C64U only *presence* is
#: measured, and a reason has been re-read against the 1.1.0 source only
#: where its value says so.
BASELINE_NEVER_TOUCH_BY_GENERATION: dict[str, dict[str, str]] = {
    "Ethernet Settings": {
        "ultimate": "present; reason read from the 3.15 line",
        "ultimate-c64u": "present (device read 2026-12-15, 3.15a development build); reason read from the 3.15 line",
        "cbm": (
            "present (measured 2026-09-15); reason read from the 3.15 line -- "
            "its note that 1.1.0 calls dhcp_stop() unconditionally is the "
            "only part stated for this line"
        ),
        "cbm-1.2.1": "present (device read 2026-12-18, official 1.2.1); presence device-read; reason not re-read for 1.2.1",
    },
    "Network Settings": {
        "ultimate": "present; reason read from the 3.15 line",
        "ultimate-c64u": "present (device read 2026-12-15, 3.15a development build); reason read from the 3.15 line",
        "cbm": (
            "present (measured 2026-09-15); reason read from the 3.15 line, "
            "not re-read against 1.1.0"
        ),
        "cbm-1.2.1": "present (device read 2026-12-18, official 1.2.1); presence device-read; reason not re-read for 1.2.1",
    },
    "WiFi settings": {
        "ultimate": "present; reason read from the 3.15 line",
        "ultimate-c64u": "present (device read 2026-12-15, 3.15a development build); reason read from the 3.15 line",
        "cbm": (
            "present (measured 2026-09-15); the device-loss reason is C64U "
            "owner testimony (2026-09-11), its code path read from 3.15"
        ),
        "cbm-1.2.1": "present (device read 2026-12-18, official 1.2.1); presence device-read; reason not re-read for 1.2.1",
    },
    "SID Sockets Configuration": {
        "ultimate": "present; reason read from the 3.15 line, measured U64E n=3",
        "ultimate-c64u": "present (device read 2026-12-15, 3.15a development build); reason read from the 3.15 line",
        "cbm": (
            "present (measured 2026-09-15); registered at tag 1.1.0 "
            "software/u64/u64_config.cc:456, effectuate at :673 -- the "
            "power-off consequence was measured on the U64E only"
        ),
        "cbm-1.2.1": "present (device read 2026-12-18, official 1.2.1); presence device-read; reason not re-read for 1.2.1",
    },
    "Clock Settings": {
        "ultimate": "present; reason read at 7f6fcb51 (rtc_i2c.cc, rtc.cc)",
        "ultimate-c64u": "absent (device read 2026-12-15, 3.15a development build) -- C64 Ultimate hardware has no Clock Settings store on Ultimate-line firmware either",
        "cbm": (
            "absent (measured 2026-09-15; source: tag 1.1.0 builds "
            "rtc_dummy.cc, target/u64ii/riscv/ultimate/Makefile:70) -- the "
            "entry protects nothing here and is kept for the U64E"
        ),
        "cbm-1.2.1": "absent (device read 2026-12-18, official 1.2.1); presence device-read; reason not re-read for 1.2.1",
    },
}

#: Extra spelling guard for the three named stores: a caller-supplied
#: ``Ethernet Settings 2`` or ``WiFi Client Settings`` is refused too.
#:
#: **This is not a general network-store filter and must not be described
#: as one.**  It matches four substrings, so every plausibly network-named
#: store that does not contain them is accepted -- measured against the
#: live validator 2026-09-11: ``LAN Settings``, ``IP Configuration``,
#: ``TCP/IP``, ``Wireless``, ``ESP32 Settings`` and ``Modem Settings`` all
#: pass.  A store that must never be reset belongs in
#: :data:`BASELINE_NEVER_TOUCH` by name; this list only stops a near-miss
#: spelling of one already there.
#:
#: There is already one accepted store that touches the network stack, and
#: it is in :data:`BASELINE_CATEGORIES` on purpose: ``Modem Settings``.
#: ``Modem::effectuate_settings`` ends at ``software/io/acia/modem.cc:889-890``
#: with ``listenerSocket->Start(newPort)`` -- it binds a listener on a
#: separate port.  It does **not** call ``dhcp_stop``/``netif_set_addr``,
#: does not touch the interface, and does not disturb the REST path, so it
#: is not the device-loss shape the never-touch list exists for.  Reviewed
#: and kept 2026-09-11; the point of recording it here is that "the marker
#: scan keeps network stores out of the covered set" is false, and the
#: covered set is the thing to check when widening it.
_EXCLUDED_MARKERS: tuple[str, ...] = ("ethernet", "network", "wifi", "wi-fi")


def baseline_default_for_generation(generation: str | None) -> bool:
    """The default for a device of this generation; unknown resolves off.

    Anything that is not a generation name this module has decided about
    -- ``None``, a non-string, a generation a future firmware line
    introduces -- is ``False``.  The failure mode of guessing ``True`` is a
    config reset on an unattended device reached over a link that may not
    come back; the failure mode of guessing ``False`` is a lane inheriting
    the previous lane's config.  Those are not comparable.
    """
    if not isinstance(generation, str):
        return False
    return BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION.get(generation, False)


def resolve_baseline_on_entry(
    generation: str | None = None, *, requested: bool | None = None
) -> tuple[bool, str]:
    """Resolve the entry-reset switch, with the reason, for the INFO line.

    Precedence, highest first:

    1. *requested* -- an explicit ``baseline_on_entry=`` from the caller.
    2. The environment: ``C64TEST_U64_BASELINE_ON_ENTRY`` wins, else
       :data:`BASELINE_ON_ENTRY_ENV`.  Same parser as
       ``HarnessConfig.from_env``, so one name opts both paths in or out.
    3. :func:`baseline_default_for_generation` for *generation*.

    Resolved at call time, not import time, so a long-lived process can
    flip the env var, and per acquire, so the generation is the one the
    device actually reported.

    :returns: ``(enabled, reason)`` -- the reason is a short phrase naming
        which of the three decided it, for the acquire-time log.  A default
        that varies by hardware has to say so out loud or it becomes "it
        worked on my device" a month later.
    """
    if requested is not None:
        return bool(requested), f"explicit baseline_on_entry={bool(requested)}"
    asked = resolve_baseline_on_entry_env()
    if asked is not None:
        return asked, f"{BASELINE_ON_ENTRY_ENV}={'on' if asked else 'off'}"
    enabled = baseline_default_for_generation(generation)
    return enabled, (
        f"default for generation {generation!r}"
        + ("" if enabled else " (only the 'ultimate' and 'cbm' lines default on)")
    )


def baseline_on_entry_enabled(generation: str | None = None) -> bool:
    """:func:`resolve_baseline_on_entry` without the reason.

    Called with no *generation* the answer is the environment's, or off --
    which is the conservative reading and the right one for any caller
    that does not have a device in hand.
    """
    enabled, _why = resolve_baseline_on_entry(generation)
    return enabled


# --------------------------------------------------------------------------- #
# Report / error                                                              #
# --------------------------------------------------------------------------- #

#: category -> item -> (value, default)
_ItemMap = dict[str, dict[str, tuple[Any, Any]]]


@dataclass
class BaselineReport:
    """What :func:`apply_factory_baseline` found and did.

    ``drifted``
        Items whose ``current`` differed from ``default`` *before* the
        reset — the previous lane's leftovers.  Logged, never a failure.
        ``category -> item -> (current_before, default)``.
    ``reset``
        Categories the firmware reports as reset, in request order.
        Empty on ``dry_run``.
    ``mismatched``
        Items still ``current != default`` *after* the reset.  Non-empty
        means the reset did not take; :func:`apply_factory_baseline`
        raises :class:`U64BaselineError` carrying this report.
        ``category -> item -> (current_after, default)``.
    ``skipped``
        Covered categories the device does not list (``GET /v1/configs``).
    ``unasserted``
        Per category, the items whose map carries no ``default`` key
        (preset-file / info types) — reported, not compared.
    ``detection_derived``
        Items the caller passed in ``exempt=`` (the detection-derived
        class: values the firmware measures rather than resets), as read
        after the reset, with their default — listed whatever they read,
        never compared, never PUT.
        ``category -> item -> (current_after, default)``.  Kept apart
        from ``mismatched`` on purpose: one is a detection result, the
        other a reset that did not take.
    ``dry_run``
        ``True`` when nothing was written.
    """

    drifted: _ItemMap = field(default_factory=dict)
    reset: tuple[str, ...] = ()
    mismatched: _ItemMap = field(default_factory=dict)
    skipped: tuple[str, ...] = ()
    unasserted: dict[str, tuple[str, ...]] = field(default_factory=dict)
    dry_run: bool = False
    detection_derived: _ItemMap = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """``True`` when nothing mismatched after the reset."""
        return not self.mismatched

    def drifted_items(self) -> list[tuple[str, str]]:
        """``(category, item)`` pairs that drifted before the reset."""
        return [(cat, item) for cat, items in self.drifted.items() for item in items]

    def mismatched_items(self) -> list[tuple[str, str]]:
        """``(category, item)`` pairs still off after the reset."""
        return [(cat, item) for cat, items in self.mismatched.items() for item in items]

    def detection_derived_items(self) -> list[tuple[str, str]]:
        """``(category, item)`` pairs reported as detection-derived."""
        return [(cat, item) for cat, items in self.detection_derived.items() for item in items]

    def summary(self) -> str:
        """One line for a log: counts, plus the mismatches by name."""
        parts = [
            f"{len(self.reset)} categor{'y' if len(self.reset) == 1 else 'ies'} reset",
            f"{len(self.drifted_items())} item(s) drifted before",
            f"{len(self.mismatched_items())} still off after",
        ]
        if self.detection_derived:
            parts.append(
                f"{len(self.detection_derived_items())} detection-derived (not compared)"
            )
        if self.skipped:
            parts.append(f"{len(self.skipped)} skipped (absent): {', '.join(self.skipped)}")
        if self.dry_run:
            parts.append("dry run")
        return "; ".join(parts)


class U64BaselineError(Ultimate64Error):
    """The per-category reset did not take for at least one item.

    Raised only after every covered category has been reset and read, so
    the rest of the device is at baseline whatever this one item did.
    ``mismatched`` is ``category -> item -> (current, default)``;
    ``report`` is the full :class:`BaselineReport`.
    """

    def __init__(self, report: BaselineReport, *, message: str | None = None) -> None:
        self.report = report
        self.mismatched = report.mismatched
        if message is None:
            detail = "; ".join(
                f"{cat!r}/{item!r}: current={cur!r} default={default!r}"
                for cat, items in report.mismatched.items()
                for item, (cur, default) in items.items()
            )
            message = (
                f"reset did not take: {len(report.mismatched_items())} item(s) "
                f"still differ from the firmware default after the per-category "
                f"reset — {detail}.  If an item's value is derived from "
                f"detection or hardware state (never equals its default on this "
                f"device, stable across a power-cycle), it is not a failed reset: "
                f"exempt it for one run with apply_factory_baseline(..., "
                f"exempt=[(category, item)]); if its whole store is a hardware "
                f"store (a reset there acts on the hardware, as the SID socket "
                f"store and the RTC do), it belongs in BASELINE_NEVER_TOUCH in "
                f"ultimate64_baseline.py with its reason and the measurement "
                f"(pinned by tests/test_entry_baseline.py).  Items exempt in this "
                f"run: {len(report.detection_derived_items())}."
            )
        super().__init__(message)


# --------------------------------------------------------------------------- #
# The entry reset                                                             #
# --------------------------------------------------------------------------- #

def _validate_categories(categories: Iterable[str]) -> tuple[str, ...]:
    """Refuse globs and anything that could reach a network store.

    Checked before the first request so a bad list costs nothing on the
    wire.  The firmware route is a *pattern* match, so ``*`` is the global
    reset by another name and ``Network*`` would widen to the excluded
    stores; neither is ever sent.
    """
    out: list[str] = []
    never = {c.lower(): (c, why) for c, why in BASELINE_NEVER_TOUCH.items()}
    for cat in categories:
        if not isinstance(cat, str) or not cat.strip():
            raise ValueError(f"category must be a non-empty string, got {cat!r}")
        if "*" in cat or "?" in cat:
            raise ValueError(
                f"category {cat!r} is a pattern; the entry reset never sends a "
                f"glob (the firmware route would match every store it covers)"
            )
        folded = cat.lower()
        if folded in never:
            name, why = never[folded]
            raise ValueError(
                f"category {name!r} is never touched by the entry reset: {why} "
                f"(issue #227; never-touch set: {BASELINE_EXCLUDED_CATEGORIES!r})"
            )
        if any(m in folded for m in _EXCLUDED_MARKERS):
            raise ValueError(
                f"category {cat!r} is a near-miss spelling of a never-touch "
                f"network store (matched marker in {_EXCLUDED_MARKERS!r}); those "
                f"stores re-effectuate onto the live stack the device is "
                f"reached over — issue #227; never-touch set: "
                f"{BASELINE_EXCLUDED_CATEGORIES!r}.  Note this marker check is "
                f"a spelling guard, not a general network-store filter: a "
                f"differently named network store would be accepted, so widen "
                f"BASELINE_CATEGORIES by review, not by trusting this."
            )
        out.append(cat)
    if not out:
        raise ValueError("categories must not be empty")
    return tuple(out)


def _resolve_present(name: str, listed: list[str]) -> str | None:
    """Return the device's spelling of *name*, or ``None`` if not listed."""
    if name in listed:
        return name
    folded = [c for c in listed if c.lower() == name.lower()]
    return folded[0] if len(folded) == 1 else None


def _unwrap_category(resp: Any, category: str) -> dict[str, Any]:
    if not isinstance(resp, dict):
        raise Ultimate64Error(
            f"GET config category {category!r}: expected object, got "
            f"{type(resp).__name__}"
        )
    errors = resp.get("errors")
    if errors:
        raise Ultimate64Error(
            f"GET config category {category!r}: device reported errors {errors!r}"
        )
    inner = resp.get(category)
    if inner is None:
        # Firmware keys the response by its canonical name; tolerate case.
        for key, value in resp.items():
            if key != "errors" and isinstance(key, str) and key.lower() == category.lower():
                inner = value
                break
    if not isinstance(inner, dict):
        raise Ultimate64Error(
            f"GET config category {category!r}: category missing from response "
            f"(keys: {sorted(k for k in resp if isinstance(k, str))!r})"
        )
    return inner


def _differs(value: Any, default: Any) -> bool:
    """``current`` vs ``default`` as the firmware emits them.

    Both come from the same ``ConfigItem`` (``route_configs.cc``
    ``emit_store``): enums as the choice string, ranges as ints, free
    strings as strings.  A plain ``!=`` is the comparison; the ``str``
    fallback only papers over an int/str split between the category
    GET (bare values) and the item GET (the map) if a firmware ever
    emits them differently.
    """
    if value == default:
        return False
    return str(value) != str(default)


def _validate_exempt(exempt: Iterable[tuple[str, str]]) -> frozenset[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for entry in exempt:
        if (not isinstance(entry, tuple) or len(entry) != 2
                or not all(isinstance(x, str) and x for x in entry)):
            raise ValueError(
                f"exempt entries are (category, item) string pairs, got {entry!r}"
            )
        _validate_categories((entry[0],))   # never a network store, never a glob
        out.add(entry)
    return frozenset(out)


def apply_factory_baseline(
    client: Ultimate64Client,
    *,
    categories: Iterable[str] = BASELINE_CATEGORIES,
    dry_run: bool = False,
    exempt: Iterable[tuple[str, str]] = (),
) -> BaselineReport:
    """Reset the covered categories to factory default, then assert it.

    Every :data:`BASELINE_CATEGORIES` store is requested; those the device
    does not list are skipped with a log line.  Per category actually
    present: one category GET (the values before), one
    ``PUT /v1/configs/<category>:reset_to_default``, then one item GET per
    item for its ``current`` and ``default``.
    **The total request count is therefore device-dependent and has only
    been observed on the U64E** -- the C64U's category list was read once
    (2026-09-15, 20 categories) but its 1.1.0 item lists have never been read
    (official 1.2.1's were, 2026-12-18), so any figure quoted for the
    Ultimate line does not carry over to the CBM line.  Each record's
    per-category item counts, with their basis (device-read on the U64E,
    the C64 Ultimate hardware and official 1.2.1; source-derived only for
    1.1.0), are in
    :data:`BASELINE_RECORDED_CATEGORY_SETS`.  Every one of
    those requests carries **no body at all**, and ``attachment_writer``
    returns ``NULL`` for a body-less request before constructing any
    ``TempfileWriter`` -- an explicit zero-length branch
    (``software/api/routes.cc:40-46``); this route's writer slot is
    ``NULL`` regardless (``route_configs.cc:473``).  So the call creates no
    ``/Temp`` attachment, on any route binding.
    **The residual is closed by source (#436)**: the body gate was first
    read on the 3.15 line, and whether 1.1.0 carried the same five-line
    gate was for a while an inference rather than a read.  The C64U's own
    route table has since been read at tag ``1.1.0``, and
    **every PUT route binds NULL** there -- so no PUT can attach on 1.1.0
    whatever the body gate does, while the upload POSTs bind
    ``&attachment_writer`` (``POST runners:modplay`` binds
    ``&attachment_reu``, a ``REUWriter``, not a ``TempfileWriter``).  The direction of that former residual is kept
    on the record because the counting rule itself has not changed:
    counting POST-with-body only is the **permissive** side,
    not the conservative one: an uncounted attachment never advances
    ``_pending_temp_attachments``, so the budget is never reached, the
    hygiene pass never fires, and the counter reads zero while the device
    accumulates.  That direction is why the table was read rather than
    assumed.  The read establishes only that such a request *creates* an
    attachment; that accumulated attachments crash the firmware is stated in
    ``docs/u64_recovery.md`` § "When power-cycle is the only option", not
    something this citation shows.
    Pre-reset drift
    is logged at INFO per item; a post-reset mismatch raises
    :class:`U64BaselineError` after every category has been processed.

    Items in *exempt* are **not compared** (the detection-derived class:
    a value the firmware measures rather than resets); they are reported
    under ``report.detection_derived`` with current and default.  Their
    category is still reset.  Nothing is ever PUT by this function.  A
    store whose reset itself acts on hardware is not an exemption case
    but a :data:`BASELINE_NEVER_TOUCH` case, and is refused here.

    :param client: connected :class:`Ultimate64Client` — hold the device's
        ``DeviceLock`` (``create_manager(backend="u64")`` does, and runs
        this for you when opted in).  Without it the #194 unlocked-client
        notice is logged; nothing else changes.
    :param categories: the stores to reset; defaults to
        :data:`BASELINE_CATEGORIES`.  Globs and the network stores are
        refused with ``ValueError`` before any request.
    :param dry_run: read and report only — no reset is sent, ``reset`` is
        empty and ``mismatched`` is empty (nothing was asserted); the
        ``drifted`` map shows what a real run would have reset.
    :param exempt: ``(category, item)`` pairs to list instead of compare
        for this call — a one-off for a script on hardware with a
        detection-derived item in a covered store.  Refused for the
        never-touch stores and globs.
    :returns: :class:`BaselineReport`.
    :raises ValueError: a glob or an excluded category in *categories*
        or *exempt*.
    :raises U64BaselineError: an item still reads ``current != default``
        after its category was reset, or a listed category the firmware
        reports it did not reset.
    :raises Ultimate64Error: wire / protocol failures from the client.
    """
    wanted = _validate_categories(categories)
    exempt_pairs = _validate_exempt(exempt)

    # The client's device key (``device_lock.device_key(host, port)``), not
    # its bare host: the manager locks ``host:port``, so asking about the bare
    # host warns a device on any other port that is in fact locked (#434).
    host = getattr(client, "_device_key", None)
    if not (isinstance(host, str) and host):
        host = getattr(client, "host", None)
    if _HAS_DEVICE_LOCK and isinstance(host, str) and host:
        _warn_unlocked_client(host, what="apply_factory_baseline", logger=_log)

    listed = [str(c) for c in client.list_configs()]

    drifted: _ItemMap = {}
    mismatched: _ItemMap = {}
    detection_derived: _ItemMap = {}
    unasserted: dict[str, tuple[str, ...]] = {}
    reset_done: list[str] = []
    skipped: list[str] = []
    not_reset: list[str] = []

    for requested in wanted:
        category = _resolve_present(requested, listed)
        if category is None:
            skipped.append(requested)
            _log.info(
                "entry baseline: category %r not on this device — skipped "
                "(present: %d categories)", requested, len(listed),
            )
            continue

        before = _unwrap_category(client.get_config_category(category), category)

        if not dry_run:
            names = client.reset_config_category_to_default(category)
            if not names:
                # Listed by /v1/configs but the reset matched nothing:
                # the store did not reset and a post-read would assert on
                # stale state.  Report it with the mismatches.
                not_reset.append(category)
                _log.warning(
                    "entry baseline: reset_to_default of %r matched no store "
                    "on the device", category,
                )
            else:
                reset_done.append(category)
                _log.debug("entry baseline: reset %r -> %r", category, names)

        no_default: list[str] = []
        for item in before:
            item_map = client.get_config_item(category, item)
            if not isinstance(item_map, dict) or "default" not in item_map:
                no_default.append(item)
                continue
            default = item_map["default"]
            current = item_map.get("current")
            if (category, item) in exempt_pairs or (requested, item) in exempt_pairs:
                # Caller-exempt (detection-derived class): what the firmware
                # measured, not what a reset produces.  Listed, never compared.
                detection_derived.setdefault(category, {})[item] = (current, default)
                continue
            if _differs(before[item], default):
                drifted.setdefault(category, {})[item] = (before[item], default)
            if dry_run:
                continue
            if _differs(current, default):
                mismatched.setdefault(category, {})[item] = (current, default)
        if no_default:
            unasserted[category] = tuple(no_default)

    for category, items in drifted.items():
        for item, (value, default) in items.items():
            _log.info(
                "entry baseline: inherited drift %r/%r: current=%r default=%r%s",
                category, item, value, default,
                " (reset)" if not dry_run else " (dry run, left as is)",
            )

    for category, items in detection_derived.items():
        for item, (value, default) in items.items():
            _log.debug(
                "entry baseline: detection-derived %r/%r: current=%r default=%r "
                "(not compared)", category, item, value, default,
            )

    report = BaselineReport(
        drifted=drifted,
        reset=tuple(reset_done),
        mismatched=mismatched,
        skipped=tuple(skipped),
        unasserted=unasserted,
        dry_run=dry_run,
        detection_derived=detection_derived,
    )
    _log.info("entry baseline: %s", report.summary())

    if not_reset:
        raise U64BaselineError(
            report,
            message=(
                "reset did not take: the firmware reports no store reset for "
                f"{not_reset!r} although /v1/configs lists them"
                + (f"; and {report.summary()}" if mismatched else "")
            ),
        )
    if mismatched:
        raise U64BaselineError(report)
    return report
