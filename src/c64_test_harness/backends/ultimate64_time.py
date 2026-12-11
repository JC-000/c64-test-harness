"""Device time zone: runtime set/restore, a UCI clock read, guarded flash save (#631).

Everything here is source-read at upstream GideonZ/1541ultimate master
(``software/network/network_config.cc``, ``software/io/rtc/timezones.cc``,
``software/network/sntp_time.cc``, ``software/api/route_configs.cc``,
``software/filemanager/dos.cc``). Nothing was measured on a device by this
module.

**Where the zone lives.** Category ``Network Settings``, item ``TimeZone``
(:data:`TIME_ZONE_CATEGORY`, :data:`TIME_ZONE_ITEM`), an enum whose values
are location names such as ``"Iceland"`` and ``"Western Europe"``. There is
no entry called ``UTC``. ``"Iceland"`` is ``UTC 0`` with the POSIX rule
``GMT0``, so it has no daylight saving: the clock a test reads is UTC all
year (:data:`RECOMMENDED_UTC_TIME_ZONE`). ``"UK"`` and ``"Ireland, Portugal"``
are UTC+0 in winter only. The firmware default is ``"Western Europe"``.

**What applying it does.** ``NetworkConfig::effectuate_settings`` only calls
``start_sntp()``, which stops SNTP and, when ``SNTP Enable`` is on, sets the
``TZ`` environment variable and restarts SNTP. It does not touch the network
link. With ``SNTP Enable`` off ``start_sntp()`` returns before setting ``TZ``,
so the zone is stored but not applied until SNTP is enabled. The RTC holds
local time in the configured zone (``Rtc::set_time_utc`` goes through
``localtime_r``), so after SNTP delivers a time the device clock reads
UTC when the zone is ``"Iceland"``. The C64 Ultimate has no ``Clock
Settings`` store; the Ultimate line has one (never touched here).

**Reading the time.** There is no REST route for it. The UCI DOS target
answers ``GET_TIME`` (command ``$26``, ``dos.cc``) with ``YYYY/MM/DD
HH:MM:SS`` in the RTC's (local) time: :func:`uci_get_device_time`. Not run
on a device.

**Setting the time** is deliberately not offered here. A peer measurement on
a C64 Ultimate (its dummy RTC driver): the UCI DOS ``SET_TIME`` stores a
winter time one hour early when the zone has daylight saving; it is exact in
a no-DST zone such as ``"Iceland"``. Set time by SNTP, or use
:data:`RECOMMENDED_UTC_TIME_ZONE` when writing it.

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
construction. Then, using only bodyless config verbs (enforced by
:class:`_BodylessVerbs`, which exposes nothing else), it reports every item
that differs from its default, sets the zone, saves only this category with
``PUT /v1/configs/Network Settings:save_to_flash`` (``route_configs.cc``
matches the category by pattern and writes only stale stores; the store has
its own flash page, ``0x4E455400``), restarts again and reads the zone back.
The firmware lets a store write every item of its own page, so any item in
RAM that flash did not hold would be persisted too; the restart before the
set is what makes that empty, and a RAM-only drift made *before* the call is
discarded by it.

Side effects: the first restart discards every unsaved RAM change on the
device, in every category, and the restarts interrupt whatever the device
was running. The call needs the caller's ``DeviceLock``.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterator

from .ultimate64_client import (
    Ultimate64Client,
    Ultimate64Error,
    Ultimate64ProtocolError,
    _config_values_match,
)

_log = logging.getLogger(__name__)

__all__ = [
    "RECOMMENDED_UTC_TIME_ZONE",
    "TIME_ZONE_CATEGORY",
    "TIME_ZONE_ITEM",
    "TimeZoneSaveError",
    "TimeZoneSaveRefusedError",
    "TimeZoneSaveResult",
    "TimeZoneSaveVerifyError",
    "get_time_zone",
    "save_time_zone_to_flash",
    "set_time_zone",
    "time_zone",
    "uci_get_device_time",
]

TIME_ZONE_CATEGORY = "Network Settings"
TIME_ZONE_ITEM = "TimeZone"
#: The UTC+0 entry without daylight saving (``GMT0``); there is no ``UTC`` entry.
RECOMMENDED_UTC_TIME_ZONE = "Iceland"

_DOS_CMD_GET_TIME = 0x26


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
    firmware. Source-read only; not run on a device.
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
    m = _TIME_RE.search(reply.data)
    if m is None:
        raise u.UCIError(f"UCI GET_TIME reply is not a date and time: {reply.data!r}")
    return datetime(*(int(g) for g in m.groups()))


# --------------------------------------------------------------------------
# Guarded save
# --------------------------------------------------------------------------

class TimeZoneSaveError(Ultimate64Error):
    """Base of the errors of :func:`save_time_zone_to_flash`."""


class TimeZoneSaveRefusedError(TimeZoneSaveError):
    """Refused or failed before anything reached flash."""


class TimeZoneSaveVerifyError(TimeZoneSaveError):
    """The save ran but the zone read back after the restart is not the one saved.

    :ivar expected: the zone that was saved.
    :ivar actual: what the device read back.
    """

    def __init__(self, message: str, expected: str, actual: str | None) -> None:
        super().__init__(message)
        self.expected = expected
        self.actual = actual


@dataclass
class TimeZoneSaveResult:
    """What :func:`save_time_zone_to_flash` did.

    :ivar previous: the zone in RAM and flash after the first restart.
    :ivar new: the zone requested (canonical spelling).
    :ivar differing_from_default: ``{item: (current, default)}`` for every
        ``Network Settings`` item whose value differs from its default after
        the first restart, i.e. what flash holds. Passwords are shown as
        ``"<set>"``.
    :ivar dry_run: stopped before the save; the previous zone was put back.
    :ivar saved: the save verb ran.
    :ivar verified: the zone read back after the second restart equals *new*
        (``True`` also when flash already held it and nothing was saved).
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
    """The only client verbs the save may use between its restart and the save.

    Each is a GET or a bodyless PUT; none can create a ``/Temp`` attachment.
    Anything else raises :class:`AttributeError`, so a later edit cannot send
    a body-carrying request from this sequence without changing this list.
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


def _wait_for_device(c: _BodylessVerbs, timeout: float, poll_interval: float) -> None:
    deadline = time.monotonic() + timeout
    last: BaseException | None = None
    while True:
        try:
            c.get_info()
            return
        except (Ultimate64Error, OSError) as e:
            last = e
        if time.monotonic() >= deadline:
            raise TimeZoneSaveError(
                f"the device did not answer within {timeout} s after the restart "
                f"(last error: {last!r}); nothing further was sent"
            ) from last
        time.sleep(poll_interval)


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

    Sequence: validate *zone* (GETs) -> ``restart_from_flash()`` -> wait until
    the device answers -> read the store and report what differs from default
    -> set the zone -> (dry run: put the previous zone back, stop) -> save
    ``Network Settings`` only -> ``restart_from_flash()`` -> wait -> read the
    zone back. From the first wait until the save, only bodyless config
    requests are sent.

    :param restart_from_flash: required; a callable that restarts the device
        so that RAM is reloaded from flash (a power-on; ``reboot()`` is not
        enough) and returns when it has been started. The harness has none.
    :param restart_timeout: seconds to wait for the device after each restart.
    :raises TimeZoneSaveRefusedError: no ``DeviceLock``, no restart callable,
        or a failed set (RAM put back). Raised before any request for the
        first two.
    :raises ValueError: *zone* not in the device's list, before any restart.
    :raises TimeZoneSaveError: the device did not come back, a restart raised,
        or the save answered something other than the one category (flash
        state then unknown).
    :raises TimeZoneSaveVerifyError: the read-back after the second restart
        differs.
    """
    if not client._temp_lock_held():
        raise TimeZoneSaveRefusedError(
            f"refusing to save the time zone on {client.host}: this process does "
            "not hold the device's DeviceLock. Take it first, e.g. "
            "DeviceLock(host).acquire_or_raise(timeout=...)"
        )
    if restart_from_flash is None or not callable(restart_from_flash):
        raise TimeZoneSaveRefusedError(
            "restart_from_flash is required: the harness has no restart of its "
            "own, and the save is only safe when RAM equals flash by construction"
        )
    c = _BodylessVerbs(client)
    _, values = _zone_values(c)  # type: ignore[arg-type]
    new = _resolve_zone(values, zone)

    def restart() -> None:
        try:
            restart_from_flash()  # type: ignore[misc]
        except Exception as e:
            raise TimeZoneSaveError(f"the restart step failed: {e!r}") from e
        _wait_for_device(c, restart_timeout, poll_interval)

    restart()
    previous = get_time_zone(c)  # type: ignore[arg-type]
    result = TimeZoneSaveResult(
        previous=previous, new=new, dry_run=dry_run,
        differing_from_default=_differing_from_default(c),
    )
    if previous == new:
        result.verified = True
        return result

    def put_back() -> None:
        c.set_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM, previous, verify=True)

    try:
        c.set_config_item(TIME_ZONE_CATEGORY, TIME_ZONE_ITEM, new, verify=True)
    except Ultimate64Error as e:
        try:
            put_back()
        except Ultimate64Error as e2:
            raise TimeZoneSaveRefusedError(
                f"setting the zone failed ({e}) and putting {previous!r} back "
                f"failed too ({e2}); nothing was saved"
            ) from e2
        raise TimeZoneSaveRefusedError(
            f"setting the zone failed ({e}); RAM was put back"
        ) from e

    if dry_run:
        put_back()
        return result

    try:
        written = c.save_config_to_flash(TIME_ZONE_CATEGORY)
    except BaseException:
        try:
            put_back()
        except Exception:
            _log.warning("could not put the time zone back after a failed save",
                         exc_info=True)
        raise
    result.written = list(written)
    result.saved = True
    if written != [TIME_ZONE_CATEGORY]:
        raise TimeZoneSaveError(
            f"save_to_flash answered written={written!r}, not "
            f"[{TIME_ZONE_CATEGORY!r}]; flash may hold more or less than intended"
        )
    _log.warning("saved time zone %r to flash on %s (#631)", new, client.host)

    restart()
    actual = get_time_zone(c)  # type: ignore[arg-type]
    if actual != new:
        raise TimeZoneSaveVerifyError(
            f"after the save and a restart the time zone reads {actual!r}, "
            f"not {new!r}",
            new, actual,
        )
    result.verified = True
    return result
