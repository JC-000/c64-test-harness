"""Device time zone: runtime set/restore, a UCI clock read, guarded flash save (#631).

**Scope of the firmware facts.** Everything below was read from upstream
GideonZ/1541ultimate at ``master`` as of December 2026 (``software/network/
network_config.cc``, ``software/io/rtc/timezones.cc``, ``software/network/
sntp_time.cc``, ``software/api/route_configs.cc``, ``software/filemanager/
dos.cc``). Device measurements are noted per function below. The zone table
was rewritten upstream in October 2026 ("Correct the SNTP time zone rules
against tzdb"): on older builds the UTC+0 entry's rule string differs (it
was ``GMT`` without an offset) and its behaviour is not established; the
item name, the entry names and the default's index did not change. Neither
bench build has been checked for the current table, and the 1.1.0 C64 Ultimate
route sources are not public, so whether that build has this item at all is
unread.

**Where the zone lives.** Category ``Network Settings``, item ``TimeZone``
(:data:`TIME_ZONE_CATEGORY`, :data:`TIME_ZONE_ITEM`), an enum whose values
are location names such as ``"Iceland"`` and ``"Western Europe"``. There is
no entry called ``UTC``. At master ``"Iceland"`` is ``UTC 0`` with the POSIX
rule ``GMT0``, so it has no daylight saving: the clock a test reads would be
UTC all year (:data:`RECOMMENDED_UTC_TIME_ZONE`). ``"UK"`` and ``"Ireland,
Portugal"`` are UTC+0 in winter only. The default is ``"Western Europe"``.

**What applying it does (at master).** ``NetworkConfig::effectuate_settings``
only calls ``start_sntp()``, which stops SNTP and, when ``SNTP Enable`` is on,
sets the ``TZ`` environment variable and restarts SNTP. It does not touch the
network link. With ``SNTP Enable`` off ``start_sntp()`` returns before
setting ``TZ``, so the zone is stored but not applied until SNTP is enabled.
The RTC holds local time in the configured zone (``Rtc::set_time_utc`` goes
through ``localtime_r``). The C64 Ultimate has no ``Clock Settings`` store;
the Ultimate line has one (never touched here).

**Reading the time.** There is no REST route for it. The UCI DOS target
answers ``GET_TIME`` (command ``$26``, ``dos.cc``) with ``YYYY/MM/DD
HH:MM:SS`` in the RTC's (local) time: :func:`uci_get_device_time`. Measured
2026-12-14 on 3.15a development builds only: it passed on a U64 Elite; on C64
Ultimate hardware it timed out once at an early head, then passed on both
hardware models once the live test enabled the Command Interface, reset to
BASIC and settled first (which of the two open causes it was is not
established); official 1.x firmware is not measured.

**Setting the time** (:func:`uci_set_device_time`, #638) uses UCI DOS
``SET_TIME`` (``$27``, ``dos.cc``): six parameter bytes (year minus 1900,
month, day, hour, minute, second) in the RTC's local time, and a reply
``Www YYYY/MM/DD HH:MM:SS`` with what the RTC then holds. The caller gives an
aware datetime; it is converted to the device's zone (the zone name read from
the device, mapped to an IANA zone, or an explicit ``tz``). The firmware lane
reported a bench measurement, on a development build, not made by this
repository: on a C64 Ultimate (its dummy RTC driver), in a zone with daylight
saving, a ``SET_TIME`` of a winter date is stored one hour early (set
12:00:00, reads 11:00:00); in a no-DST zone such as ``"Iceland"`` it is exact,
and a U64 Elite is exact everywhere. The defect is fixed upstream in GideonZ/1541ultimate#1197 (merged December
2026, ``tm_isdst`` set before ``mktime`` in that driver); official 1.x
firmware and builds before it are unmeasured, and whether a bench build
carries the fix is not established here, so the offset check below may be
unreachable there. So the setter
never trusts the write: the reply and a second read must agree with the
request, and an offset of about an hour raises
:class:`DeviceTimeOffsetError` instead of reporting success.

**SNTP (read from upstream source, not measured here).** With ``SNTP Enable``
on, every SNTP reply overwrites the RTC (``sntp_time_received`` ->
``Rtc::set_time_utc``), so a set lasts only until the next reply, and a reply
landing between the SET and the verifying read makes a correct set raise
:class:`DeviceTimeMismatchError`; retry the pair. With ``SNTP Enable`` off the
zone never reaches the C library (``start_sntp()`` returns before ``setenv("TZ")``)
and, on the models that build the dummy RTC driver (C64 Ultimate, Elite II),
``Rtc::set_time`` runs ``mktime`` under UTC. Writing zone-local wall time then
sets the device's epoch (``RTC_TIMER_SECONDS``) off by the zone offset, while
the wall clock the menu shows is right. The harness targets the firmware's
defaults, which have ``SNTP Enable`` on; with SNTP off the setter still writes
zone-local wall time (#638). The state read is returned as
:attr:`DeviceTimeSetResult.sntp_enabled`.

Runtime calls (:func:`get_time_zone`, :func:`set_time_zone`,
:func:`time_zone`) are bodyless per-item config requests: zero ``/Temp``
attachments on any firmware. Config PUTs are memory-only until saved.

**Guarded save** (:func:`save_time_zone_to_flash`). The existing
:func:`~c64_test_harness.backends.ultimate64_flash.save_config_item_to_flash`
refuses ``Network Settings`` because proving "this key is the only RAM/flash
difference" means loading the store from flash, and a differing flash
Network Password would lock the client out before RAM could be put back. This
function never loads. The caller supplies a restart that reloads flash into
RAM (a power-on; ``machine:reboot`` does not), so RAM equals flash by
construction. On a device whose task menu has a "Power Cycle" item,
``functools.partial(power_cycle_via_menu, client)`` is such a step
(:func:`~c64_test_harness.backends.ultimate64_remote_menu.power_cycle_via_menu`,
#639); the U64 Elite has none. **The harness does not trust that the restart
happened.** Before each restart it writes a marker zone into RAM that a
reload must undo, and after it requires the marker gone:

* first restart: RAM is set to a marker ``M1`` different from the zone found;
  after the restart the zone must not read ``M1``. If it does, that is
  ambiguous (flash may hold ``M1``), so a second marker is tried; if the
  second also survives, the save is refused with
  :class:`TimeZoneRestartNotObservedError` and nothing is saved;
* second restart (after the save): RAM is set to a marker different from the
  saved zone; after the restart the zone must read the saved zone. A marker
  that survives means the restart did not happen and flash is unverified.

Identity: the ``unique_id`` from ``GET /v1/info`` is read before the first
restart and required to be the same after every wait, before anything else
is sent (a power-on can move a DHCP address); a missing or different id
refuses (:class:`TimeZoneDeviceChangedError`), and nothing is put back,
because the answering device is not the locked one. A wait that gets HTTP
401/403 says the flash Network Password may differ from this client's.

Then, using only the verbs of :class:`_BodylessVerbs`, it reports every item
that differs from its default, sets the zone, saves only this category with
``PUT /v1/configs/Network Settings:save_to_flash`` (``route_configs.cc``
matches the category by pattern and writes only stale stores; the store has
its own flash page, ``0x4E455400``), restarts again and reads the zone back.
The firmware lets a store write every item of its own page, so any item in
RAM that flash did not hold would be persisted too; a verified restart
before the set is what makes that empty.

Every failure after the save verb was sent raises a
:class:`TimeZoneSaveError` with ``save_issued=True`` and the known and
unknown state of flash and RAM in ``flash`` and ``ram``.

Limits: :class:`_BodylessVerbs` guards this function's own calls only
(``c._client`` is reachable; it is not a security boundary). Another thread
of the same process, which also counts as holding the lock, can still send
an attachment-creating request mid-sequence; on a leak-prone grade that can
trigger the ``/Temp`` hygiene's FTP enable, a ``Network Settings`` write
that the save would then persist. Another process can send bodyless config
writes at any time. The caller must run nothing else against the device
during the save.

Side effects: the restarts discard every unsaved RAM change on the device, in
every category, and interrupt whatever the device was running. The call needs
the caller's ``DeviceLock``.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Callable, Iterator

from .ultimate64_client import (
    Ultimate64AuthError,
    Ultimate64Client,
    Ultimate64Error,
    Ultimate64ProtocolError,
    _config_values_match,
)
from .ultimate64_remote_menu import PowerCycleIdentityError

_log = logging.getLogger(__name__)

__all__ = [
    "DeviceTimeError",
    "DeviceTimeMismatchError",
    "DeviceTimeOffsetError",
    "DeviceTimeSetResult",
    "RECOMMENDED_UTC_TIME_ZONE",
    "TIME_ZONE_CATEGORY",
    "TIME_ZONE_ITEM",
    "TimeZoneDeviceChangedError",
    "TimeZoneRestartNotObservedError",
    "TimeZoneSaveError",
    "TimeZoneSaveRefusedError",
    "TimeZoneSaveResult",
    "TimeZoneSaveVerifyError",
    "get_time_zone",
    "save_time_zone_to_flash",
    "set_time_zone",
    "time_zone",
    "uci_get_device_time",
    "uci_set_device_time",
]

TIME_ZONE_CATEGORY = "Network Settings"
TIME_ZONE_ITEM = "TimeZone"
#: The UTC+0 entry without daylight saving (``GMT0``); there is no ``UTC`` entry.
RECOMMENDED_UTC_TIME_ZONE = "Iceland"

_DOS_CMD_GET_TIME = 0x26
_DOS_CMD_SET_TIME = 0x27


# --------------------------------------------------------------------------
# Runtime
# --------------------------------------------------------------------------

def _zone_values(client: Ultimate64Client) -> tuple[dict, list[str]]:
    item_map = client.get_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM)
    values = item_map.get("values")
    if not isinstance(values, list) or not values:
        raise Ultimate64ProtocolError(
            f"{TIME_ZONE_CATEGORY!r}/{TIME_ZONE_ITEM!r} is not an enum item "
            f"on this device: {item_map!r}"
        )
    return item_map, [str(v) for v in values]


def _resolve_zone(values: list[str], zone: str) -> str:
    if isinstance(zone, str):
        for v in values:
            if v.casefold() == zone.strip().casefold():
                return v
    raise ValueError(
        f"{zone!r} is not a time zone this device lists; valid values: "
        + ", ".join(repr(v) for v in values)
    )


def get_time_zone(client: Ultimate64Client) -> str:
    """The device's current time zone name (one bodyless GET)."""
    item_map = client.get_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM)
    if "current" not in item_map:
        raise Ultimate64ProtocolError(f"no 'current' in {item_map!r}")
    return str(item_map["current"])


def set_time_zone(client: Ultimate64Client, zone: str, *, verify: bool = True) -> str:
    """Set the time zone in RAM (memory-only until saved); return the stored name.

    *zone* is matched case-insensitively against the device's own list of
    values, read first; no request that writes is sent for a name not in it
    (:class:`ValueError` naming the valid values).
    """
    _, values = _zone_values(client)
    stored = _resolve_zone(values, zone)
    client.set_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM, stored, verify=verify)
    return stored


@contextlib.contextmanager
def time_zone(client: Ultimate64Client, zone: str) -> Iterator[str]:
    """Set the zone for the body and put the previous value back on exit.

    The restore is attempted whatever the body did. A failed restore is
    logged and never replaces the body's exception; with no body exception it
    is raised. Yields the stored zone name.
    """
    previous = get_time_zone(client)
    body_failed = False
    try:
        yield set_time_zone(client, zone)
    except BaseException:
        body_failed = True
        raise
    finally:
        try:
            client.set_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM, previous, verify=True)
        except Exception:
            if not body_failed:
                raise
            _log.warning("could not put time zone %r back", previous, exc_info=True)


_TIME_RE = re.compile(rb"(\d{4})/(\d{2})/(\d{2}) (\d{2}):(\d{2}):(\d{2})")


def uci_get_device_time(transport: Any, *, timeout: float = 5.0,
                        turbo_safe: bool = False) -> datetime:
    """Read the device clock through UCI DOS ``GET_TIME``; a naive local datetime.

    The value is the RTC's, i.e. in the configured zone. Rules of
    :func:`~c64_test_harness.uci_network.uci_control_command` apply: the
    caller holds the ``DeviceLock``, the Command Interface is enabled, the
    machine is at a BASIC prompt. Zero ``/Temp`` attachments on leak-prone
    firmware. Measured 2026-12-14 on 3.15a development builds only: it passed on a
    U64 Elite; on C64 Ultimate hardware it timed out once at an early head
    ("sentinel never set"; cause open: the machine may not have been at a BASIC
    prompt, or the Command Interface had just been enabled), then passed on both
    hardware models once the live test enabled the Command Interface, reset to
    BASIC and settled first. Official 1.x firmware is not measured.
    """
    from .. import uci_network as u

    u._require_device_lock(transport, "a UCI DOS GET_TIME")
    code = u.build_uci_command(
        target=u.TARGET_DOS1, cmd=_DOS_CMD_GET_TIME, params=b"",
        turbo_safe=turbo_safe, count_reply_overflow=True,
    )
    reply = u._run_control_routine(transport, _DOS_CMD_GET_TIME, code, timeout)
    if not reply.ok:
        raise u.UCIError(f"UCI GET_TIME failed: status {reply.status!r}")
    m = _TIME_RE.fullmatch(reply.data.rstrip(b"\x00 \r\n"))
    if m is None:
        raise u.UCIError(f"UCI GET_TIME reply is not a date and time: {reply.data!r}")
    try:
        return datetime(*(int(g) for g in m.groups()))
    except ValueError as e:  # an unset RTC reads 1980/00/00
        raise u.UCIError(
            f"UCI GET_TIME reply is not a valid date and time (RTC unset?): {reply.data!r}"
        ) from e


# IANA zone for each entry of the device's zone list (``timezones.cc`` at
# upstream master; its rules follow tzdb). A name not here needs ``tz=``.
_ZONE_IANA = {
    "US Baker Island": "Etc/GMT+12", "America Samoa": "Pacific/Pago_Pago",
    "Hawaii": "Pacific/Honolulu", "French Polynesia": "Pacific/Tahiti",
    "Alaska": "America/Anchorage", "Los Angeles": "America/Los_Angeles",
    "Denver, Colorado": "America/Denver", "Phoenix, Arizona": "America/Phoenix",
    "Chicago, Illinois": "America/Chicago", "New York": "America/New_York",
    "Argentina": "America/Argentina/Buenos_Aires",
    # Two names differ from the device rule in some windows (upstream
    # timezones.cc, tzdb): "Greenland" springs forward one hour later on the
    # device, and tzdb's Asia/Gaza has Ramadan transitions the device rule
    # lacks. A write inside those windows is an hour off against the device rule.
    "Newfoundland": "America/St_Johns", "Greenland": "America/Nuuk",
    "Cabo Verde": "Atlantic/Cape_Verde", "Iceland": "Atlantic/Reykjavik",
    "UK": "Europe/London", "Western Europe": "Europe/Paris",
    "Greece": "Europe/Athens", "Azerbaijan": "Asia/Baku", "Iran": "Asia/Tehran",
    "Pakistan": "Asia/Karachi", "India": "Asia/Kolkata",
    "Nepal": "Asia/Kathmandu", "Bangladesh": "Asia/Dhaka",
    "Myanmar": "Asia/Yangon", "Indonesia": "Asia/Jakarta", "China": "Asia/Shanghai",
    "Western Australia": "Australia/Perth", "Japan": "Asia/Tokyo",
    "Central Australia": "Australia/Adelaide",
    "Eastern Australia": "Australia/Sydney",
    "Lord Howe Island": "Australia/Lord_Howe",
    "Solomon Islands": "Pacific/Guadalcanal", "New Zealand": "Pacific/Auckland",
    "Chatham Islands": "Pacific/Chatham", "Tonga": "Pacific/Tongatapu",
    "Christmas Island": "Pacific/Kiritimati",
    "Aleutian Islands": "America/Adak", "Marquesas Islands": "Pacific/Marquesas",
    "Gambier Islands": "Pacific/Gambier", "Pitcairn Islands": "Pacific/Pitcairn",
    "Mexico, C. America": "America/Guatemala", "Easter Island": "Pacific/Easter",
    "Colombia, Peru": "America/Bogota", "Cuba": "America/Havana",
    "Venezuela, Caribbean": "America/Caracas",
    "Atlantic Canada": "America/Halifax", "Chile": "America/Santiago",
    "St Pierre, Miquelon": "America/Miquelon",
    "Fernando de Noronha": "America/Noronha", "Azores": "Atlantic/Azores",
    "Ireland, Portugal": "Europe/Lisbon", "West Africa": "Africa/Lagos",
    "South Africa": "Africa/Johannesburg", "Eastern Europe": "Europe/Bucharest",
    "Egypt": "Africa/Cairo", "Israel": "Asia/Jerusalem", "Lebanon": "Asia/Beirut",
    "Palestine": "Asia/Gaza", "Moscow, Istanbul": "Europe/Moscow",
    "Afghanistan": "Asia/Kabul", "Eucla, Australia": "Australia/Eucla",
    "Northern Territory": "Australia/Darwin", "Queensland": "Australia/Brisbane",
    "Norfolk Island": "Pacific/Norfolk", "Fiji": "Pacific/Fiji",
}

_SET_TIME_RE = re.compile(
    rb"[A-Za-z]{3} (\d{4})/(\d{2})/(\d{2}) (\d{2}):(\d{2}):(\d{2})")


class DeviceTimeError(Ultimate64Error):
    """Base of the errors of :func:`uci_set_device_time` (not UCI transport errors)."""


class DeviceTimeMismatchError(DeviceTimeError):
    """The device holds a time that is not the requested one.

    :ivar requested: the local time that was sent (naive).
    :ivar observed: what the device then held (naive).
    :ivar difference: ``observed - requested``.
    """

    def __init__(self, message: str, requested: datetime, observed: datetime):
        super().__init__(message)
        self.requested = requested
        self.observed = observed
        self.difference = observed - requested


class DeviceTimeOffsetError(DeviceTimeMismatchError):
    """The device holds the requested time off by about an hour.

    This is the signature of the firmware defect in the module docstring (a
    winter ``SET_TIME`` stored one hour early in a daylight-saving zone). The
    clock is left as the device stored it; set the zone to a no-DST one
    (:data:`RECOMMENDED_UTC_TIME_ZONE`) and set again.
    """


@dataclass(frozen=True)
class DeviceTimeSetResult:
    """What :func:`uci_set_device_time` did.

    :ivar requested: the local time sent (naive, in the device's zone).
    :ivar read_back: the clock read by a second ``GET_TIME`` after the set.
    :ivar difference: ``read_back - requested``: the measured error plus the
        seconds that passed between the set and the read.
    :ivar zone: the device zone name used, or ``None`` when ``tz`` was given.
    :ivar reply_time: the clock as the ``SET_TIME`` reply itself reported.
    :ivar sntp_enabled: ``SNTP Enable`` as read before the set (``True`` /
        ``False``), or ``None`` when the item could not be read. See the
        module docstring: with it on, a later SNTP reply overwrites the clock.
    """

    requested: datetime
    read_back: datetime
    difference: timedelta
    zone: str | None
    reply_time: datetime
    sntp_enabled: bool | None = None


def _sntp_enabled(client: Any) -> bool | None:
    try:
        cur = str(client.get_config_item(TIME_ZONE_CATEGORY, "SNTP Enable")["current"])
    except (Ultimate64Error, KeyError, ValueError):
        return None
    cur = cur.strip().lower()
    if cur in ("enabled", "on", "yes", "1"):
        return True
    if cur in ("disabled", "off", "no", "0"):
        return False
    return None


def _device_tz(client: Any, tz: tzinfo | None) -> tuple[tzinfo, str | None]:
    if tz is not None:
        return tz, None
    from zoneinfo import ZoneInfo

    name = get_time_zone(client)
    iana = _ZONE_IANA.get(name)
    if iana is None:
        raise ValueError(
            f"the device zone {name!r} has no IANA mapping here; pass tz=")
    return ZoneInfo(iana), name


def uci_set_device_time(
    transport: Any,
    when: datetime | None = None,
    *,
    tz: tzinfo | None = None,
    reply_tolerance: float = 2.0,
    read_tolerance: float = 15.0,
    timeout: float = 5.0,
    turbo_safe: bool = False,
) -> DeviceTimeSetResult:
    """Set the device clock through UCI DOS ``SET_TIME``, verify, report the error.

    *when* is an **aware** datetime (default: now, UTC); a naive one is a
    :class:`ValueError` before anything is sent. It is converted to the
    device's zone, which is read first (one bodyless GET of ``Network
    Settings``/``TimeZone``, mapped to an IANA zone) or given as *tz*, and the
    RTC is written in that zone's local time (year 1980..2079). Rules of
    :func:`uci_get_device_time` apply: the caller holds the ``DeviceLock``,
    the Command Interface is enabled (``UCIInterfaceAbsentError`` otherwise),
    the machine is at a BASIC prompt. Nothing here enables it or changes the
    zone. Zero ``/Temp`` attachments on leak-prone and unknown grades (the
    routine is longer than the REST query cutoff, so a post-safe grade sends
    one POST that the firmware collects).

    With ``SNTP Enable`` on a later SNTP reply overwrites the set, and with it
    off the set targets wall time, not the epoch: see the module docstring
    (SNTP). ``SNTP Enable`` is read and returned.

    **Verification.** The ``SET_TIME`` reply (what the RTC holds at once) must
    be within *reply_tolerance* seconds of the request, and a second
    ``GET_TIME`` within *read_tolerance* seconds after it (the seconds the
    routines take count against that one). Otherwise
    :class:`DeviceTimeOffsetError` when the difference is about an hour
    (3600 s, within 60 s: the daylight-saving defect), else
    :class:`DeviceTimeMismatchError`. The RTC holds a wall time only, so
    during the repeated hour of a daylight-saving change the written time is
    ambiguous to a later reader.

    A non-``00`` status is a :class:`~c64_test_harness.uci_network.UCIError`.
    Measured on 3.15a development builds only; see the module docstring.
    """
    from .. import uci_network as u

    if when is not None and (not isinstance(when, datetime) or when.tzinfo is None
                             or when.tzinfo.utcoffset(when) is None):
        raise ValueError(
            "uci_set_device_time needs an aware datetime (a naive one would "
            "silently mean the host's or the device's zone)")
    u._require_device_lock(transport, "a UCI DOS SET_TIME")
    zone_tz, zone_name = _device_tz(transport.client, tz)
    sntp = _sntp_enabled(transport.client)
    if when is None:
        when = datetime.now(timezone.utc)  # sampled after the reads above
    naive = when.astimezone(zone_tz).replace(tzinfo=None)
    if naive.microsecond >= 500000:
        naive += timedelta(seconds=1)
    naive = naive.replace(microsecond=0)
    if not 1980 <= naive.year <= 2079:
        raise ValueError(f"the RTC holds years 1980..2079, not {naive.year}")
    params = bytes([naive.year - 1900, naive.month, naive.day,
                    naive.hour, naive.minute, naive.second])
    code = u.build_uci_command(
        target=u.TARGET_DOS1, cmd=_DOS_CMD_SET_TIME, params=params,
        turbo_safe=turbo_safe, count_reply_overflow=True,
    )
    reply = u._run_control_routine(transport, _DOS_CMD_SET_TIME, code, timeout)
    if not reply.ok:
        raise u.UCIError(f"UCI SET_TIME failed: status {reply.status!r}, "
                         f"data {reply.data!r}")
    m = _SET_TIME_RE.fullmatch(reply.data.rstrip(b"\x00 \r\n"))
    if m is None:
        raise u.UCIError(f"UCI SET_TIME reply is not a weekday, date and time: {reply.data!r}")
    try:
        reply_time = datetime(*(int(g) for g in m.groups()))
    except ValueError as e:
        raise u.UCIError(f"UCI SET_TIME reply is not a valid date: {reply.data!r}") from e
    _check(naive, reply_time, reply_tolerance, "its SET_TIME reply")
    read_back = uci_get_device_time(transport, timeout=timeout, turbo_safe=turbo_safe)
    _check(naive, read_back, read_tolerance, "a GET_TIME read after the set")
    return DeviceTimeSetResult(naive, read_back, read_back - naive, zone_name, reply_time, sntp)


def _check(requested: datetime, observed: datetime, tolerance: float, what: str) -> None:
    diff = observed - requested
    # The clock only runs forward after a set: a negative difference is an error
    # of the same size as a positive one.
    if timedelta(0) <= diff <= timedelta(seconds=tolerance):
        return
    msg = (f"device time {observed} in {what} differs from the requested "
           f"{requested} by {diff}")
    if abs(abs(diff.total_seconds()) - 3600.0) <= 60.0 + tolerance:
        raise DeviceTimeOffsetError(
            msg + " (about an hour: the daylight-saving SET_TIME defect; "
            "use a zone without daylight saving)", requested, observed)
    raise DeviceTimeMismatchError(msg, requested, observed)


# --------------------------------------------------------------------------
# Guarded save
# --------------------------------------------------------------------------


class TimeZoneSaveError(Ultimate64Error):
    """Base of the errors of :func:`save_time_zone_to_flash`.

    :ivar save_issued: ``True`` if the ``save_to_flash`` verb had been sent
        when this was raised. ``False`` means nothing was written to flash.
    :ivar flash: what is known about flash (``"unchanged"``, ``"holds
        <zone>, unverified"``, ``"unknown"``).
    :ivar ram: what is known about RAM's zone and store.
    """

    def __init__(self, message: str, *, save_issued: bool = False,
                 flash: str = "unchanged", ram: str = "unknown") -> None:
        super().__init__(message)
        self.save_issued = save_issued
        self.flash = flash
        self.ram = ram


class TimeZoneSaveRefusedError(TimeZoneSaveError):
    """Refused or failed before anything reached flash."""


class TimeZoneRestartNotObservedError(TimeZoneSaveError):
    """The restart step did not reload configuration from flash.

    A marker zone written into RAM before the restart was still there after
    it (or, for the second restart, the saved zone was not read back).
    """


class TimeZoneDeviceChangedError(TimeZoneSaveError):
    """The address now answers as another device (or reports no ``unique_id``)."""


class TimeZoneSaveVerifyError(TimeZoneSaveError):
    """The save ran but the zone read after the restart is not the one saved.

    :ivar expected: the zone that was saved.
    :ivar actual: what the device read back.
    """

    def __init__(self, message: str, expected: str, actual: str | None, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.expected = expected
        self.actual = actual


@dataclass
class TimeZoneSaveResult:
    """What :func:`save_time_zone_to_flash` did.

    :ivar previous: the zone flash held after the first (observed) restart.
    :ivar new: the zone requested (canonical spelling).
    :ivar differing_from_default: ``{item: (current, default)}`` for every
        ``Network Settings`` item whose value differs from its default after
        the first restart, i.e. what flash holds. Passwords are shown as
        ``"<set>"``.
    :ivar dry_run: stopped before the save; the previous zone was put back.
    :ivar saved: the save verb ran.
    :ivar verified: the zone read after the second, observed restart equals
        *new* (``True`` also when flash already held it and nothing was saved).
    :ivar written: the save verb's ``written`` list.
    """

    previous: str
    new: str
    differing_from_default: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    dry_run: bool = False
    saved: bool = False
    verified: bool = False
    written: list[str] = field(default_factory=list)


class _BodylessVerbs:
    """The only client verbs the save uses between its restart and the save.

    Each is a GET or a bodyless PUT; none can create a ``/Temp`` attachment.
    Anything else raises :class:`AttributeError`. This guards this module's
    own calls; it is not a security boundary.
    """

    _ALLOWED = frozenset({
        "get_info", "get_config_item", "get_config_category",
        "set_config_item", "save_config_to_flash",
    })

    def __init__(self, client: Ultimate64Client) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        if name not in _BodylessVerbs._ALLOWED:
            raise AttributeError(f"{name!r} is not a bodyless verb allowed here")
        return getattr(self._client, name)


def _is_secret(name: str) -> bool:
    return "password" in name.casefold()


def _differing_from_default(c: _BodylessVerbs) -> dict[str, tuple[Any, Any]]:
    resp = c.get_config_category(TIME_ZONE_CATEGORY)
    inner = resp.get(TIME_ZONE_CATEGORY, resp)
    out: dict[str, tuple[Any, Any]] = {}
    for name in inner:
        if name == "errors":
            continue
        m = c.get_config_item(TIME_ZONE_CATEGORY, name)
        if "default" not in m or "current" not in m:
            continue
        if not _config_values_match(m, m["default"], m["current"]):
            if _is_secret(name):
                out[name] = ("<set>", "<default>")
            else:
                out[name] = (m["current"], m["default"])
    return out


def _unique_id(info: Any) -> str | None:
    uid = info.get("unique_id") if isinstance(info, dict) else None
    return str(uid) if uid else None


def _marker(values: list[str], *exclude: str) -> str | None:
    for v in values:
        if v not in exclude:
            return v
    return None


def save_time_zone_to_flash(
    client: Ultimate64Client,
    zone: str,
    *,
    restart_from_flash: Callable[[], Any] | None,
    dry_run: bool = False,
    restart_timeout: float = 180.0,
    poll_interval: float = 2.0,
) -> TimeZoneSaveResult:
    """Persist the time zone to flash; see the module docstring for the design.

    :param restart_from_flash: required; a callable that restarts the device
        and returns after the device has gone down and reloaded its
        configuration from flash (a power-on; ``reboot()`` is not enough).
        ``functools.partial(power_cycle_via_menu, client)`` serves on a device
        with a "Power Cycle" menu item.
        The harness proves each restart with a marker zone and refuses when
        the marker survives.
    :param restart_timeout: seconds to wait for the device after each restart.
    :raises TimeZoneSaveRefusedError: no ``DeviceLock``, no restart callable,
        no ``unique_id``, too few zones to build markers, or a failed set
        (RAM put back). Raised before any write for the first three.
    :raises ValueError: *zone* not in the device's list, before any restart.
    :raises TimeZoneRestartNotObservedError: the restart did not reload.
    :raises TimeZoneDeviceChangedError: another device answers.
    :raises TimeZoneSaveError: the device did not come back, authentication
        failed, a restart raised, or (``save_issued=True``) anything after
        the save verb was sent.
    :raises TimeZoneSaveVerifyError: the read-back differs.
    """
    if not client._own_lock_held():
        raise TimeZoneSaveRefusedError(
            f"refusing to save the time zone on {client.host}: this process does "
            "not hold the device's DeviceLock. Take it first, e.g. "
            "DeviceLock(host).acquire_or_raise(timeout=...). A hold joined "
            "from a lock shell does not count here: this gate needs a lock "
            "this process took itself"
        )
    if restart_from_flash is None or not callable(restart_from_flash):
        raise TimeZoneSaveRefusedError(
            "restart_from_flash is required: this function does not choose a "
            "restart (power_cycle_via_menu is one, on a device that has the menu "
            "item), and the save is only safe when RAM equals flash by construction"
        )
    c = _BodylessVerbs(client)
    _, values = _zone_values(c)  # type: ignore[arg-type]
    new = _resolve_zone(values, zone)
    uid = _unique_id(c.get_info())
    if uid is None:
        raise TimeZoneSaveRefusedError(
            "the device reports no unique_id in GET /v1/info, so it cannot be "
            "confirmed to be the same device after a restart; nothing was sent"
        )
    found = get_time_zone(c)  # type: ignore[arg-type]
    m1 = _marker(values, found)
    if m1 is None:
        raise TimeZoneSaveRefusedError(
            "the device lists a single time zone, so a restart cannot be proven")

    state = {"issued": False, "flash": "unchanged"}

    def fail(cls: type[TimeZoneSaveError], msg: str, ram: str = "unknown",
             **kw: Any) -> TimeZoneSaveError:
        if state["issued"]:
            msg = f"the save_to_flash verb WAS sent (flash: {state['flash']}); " + msg
        return cls(msg, save_issued=state["issued"], flash=state["flash"], ram=ram, **kw)

    def wait() -> None:
        deadline = time.monotonic() + restart_timeout
        last: BaseException | None = None
        while True:
            try:
                info = c.get_info()
            except Ultimate64Error as e:
                if isinstance(e, Ultimate64AuthError) or getattr(e, "status", None) in (401, 403):
                    raise fail(
                        TimeZoneSaveError,
                        f"the device answers HTTP {getattr(e, 'status', '401/403')} after "
                        "the restart: flash probably holds a different Network "
                        "Password than this client's",
                    ) from e
                last = e
            except OSError as e:
                last = e
            else:
                got = _unique_id(info)
                if got != uid:
                    raise fail(
                        TimeZoneDeviceChangedError,
                        f"{client.host} now answers as another device (unique_id "
                        f"{got!r}, expected {uid!r}) or reports none. Nothing "
                        "further was sent to it",
                    )
                return
            if time.monotonic() >= deadline:
                raise fail(
                    TimeZoneSaveError,
                    f"the device did not answer within {restart_timeout} s after the "
                    f"restart (last error: {last!r})",
                ) from last
            time.sleep(poll_interval)

    def restart() -> None:
        try:
            restart_from_flash()  # type: ignore[misc]
        except PowerCycleIdentityError as e:
            raise fail(
                TimeZoneDeviceChangedError,
                f"the restart step found another device, or none that can be "
                f"identified ({e}). Nothing further was sent to it",
            ) from e
        except Exception as e:
            raise fail(TimeZoneSaveError, f"the restart step failed: {e!r}") from e
        wait()

    def put_back(to: str) -> None:
        c.set_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM, to, verify=True)

    def best_effort_put_back(to: str) -> str:
        try:
            put_back(to)
            return f"RAM zone put back to {to!r}"
        except Exception as e:  # noqa: BLE001
            _log.warning("could not put the time zone back to %r", to, exc_info=True)
            return f"RAM zone could not be put back to {to!r} ({e!r}); it may hold a marker"

    # ---- phase 1: an observed restart gives RAM == flash.
    try:
        c.set_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM, m1, verify=True)
        restart()
        previous = get_time_zone(c)  # type: ignore[arg-type]
        if previous == m1:  # ambiguous: flash may hold the marker
            read1 = previous
            m2 = _marker(values, m1, found) or _marker(values, m1)
            if m2 is None:
                raise fail(TimeZoneRestartNotObservedError,
                           "the first marker survived the restart and no second marker exists")
            c.set_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM, m2, verify=True)
            restart()
            previous = get_time_zone(c)  # type: ignore[arg-type]
            if previous == m2:
                raise fail(
                    TimeZoneRestartNotObservedError,
                    "restart step did not reload configuration from flash: after the "
                    f"first marker {m1!r} the zone read {read1!r}, after the second "
                    f"marker {m2!r} it read {previous!r}. Nothing was saved",
                )
    except TimeZoneDeviceChangedError:
        raise
    except TimeZoneSaveError as e:
        e.ram = best_effort_put_back(found)
        raise
    except Ultimate64Error as e:
        note = best_effort_put_back(found)
        err = fail(TimeZoneSaveRefusedError,
                   f"a request before the save failed ({e}); nothing was saved; {note}",
                   ram=note)
        raise err from e

    result = TimeZoneSaveResult(
        previous=previous, new=new, dry_run=dry_run,
        differing_from_default=_differing_from_default(c),
    )
    if previous == new:
        result.verified = True
        return result

    # ---- phase 2: set, then (not dry run) save.
    try:
        c.set_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM, new, verify=True)
    except Ultimate64Error as e:
        raise fail(
            TimeZoneSaveRefusedError,
            f"setting the zone failed ({e}); nothing was saved; "
            + best_effort_put_back(previous),
        ) from e

    if dry_run:
        try:
            put_back(previous)
        except Exception as e:
            raise fail(
                TimeZoneSaveError,
                f"dry run: putting {previous!r} back failed ({e!r}); RAM still holds "
                f"{new!r} with the store marked dirty, flash is untouched. Set "
                f"{previous!r} again or power-cycle; a later global save would write it",
                ram=f"holds {new!r}, unsaved, store dirty",
            ) from e
        return result

    state["issued"] = True
    state["flash"] = "unknown, the write may have landed"
    try:
        written = c.save_config_to_flash(TIME_ZONE_CATEGORY)
    except BaseException as e:
        note = best_effort_put_back(previous)
        if not isinstance(e, Exception):
            raise
        raise fail(TimeZoneSaveError, f"the save request failed ({e!r}); {note}",
                   ram=note) from e
    result.written = list(written)
    result.saved = True
    if written != [TIME_ZONE_CATEGORY]:
        raise fail(
            TimeZoneSaveError,
            f"save_to_flash answered written={written!r}, not "
            f"[{TIME_ZONE_CATEGORY!r}]; flash may hold more or less than intended",
        )
    state["flash"] = f"holds {new!r}, unverified"
    _log.warning("saved time zone %r to flash on %s (#631)", new, client.host)

    # ---- phase 3: an observed restart, then the read-back.
    marker = _marker(values, new)
    try:
        if marker is not None:
            c.set_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM, marker, verify=True)
        restart()
        actual = get_time_zone(c)  # type: ignore[arg-type]
    except TimeZoneSaveError:
        raise
    except Exception as e:
        raise fail(TimeZoneSaveError, f"the check after the save failed ({e!r})") from e
    if marker is not None and actual == marker:
        err = fail(
            TimeZoneRestartNotObservedError,
            f"the second restart did not happen (marker zone {marker!r} still in "
            "RAM); the read-back proves nothing",
        )
        err.ram = best_effort_put_back(new)
        raise err
    if actual != new:
        raise fail(
            TimeZoneSaveVerifyError,
            f"after the restart the time zone reads {actual!r}, not {new!r}",
            expected=new, actual=actual,
        )
    result.verified = True
    return result
