"""One device, several addresses: the offline alias map and identity records (#519).

A U64E or C64U has two network interfaces. Ethernet and WiFi answer on
different addresses, and a DHCP lease change, a reflash that resets the
config, or a switch between the two moves the address while the device
stays the same. ``DeviceLock`` and the ``/Temp`` ledger key on
:func:`~c64_test_harness.backends.device_lock.normalize_device_host`, so
before this module ``192.0.2.81`` and ``192.0.2.83`` were two queues and
two budgets for one device (#519).

**The alias map** folds every listed spelling into one canonical key,
``uid-<unique_id>``. The id is the one the firmware reports in
``GET /v1/info``; by default ``getProductUniqueId()`` derives it from the
flash chip's serial (``software/system/product.cc``). It survives a
reflash, a DHCP change and a change of interface, and both interfaces
report the same id, which the MAC does not. The map is read from local
configuration only. The lock path must never contact the device (#434):
a probe there can block for seconds and would be aimed at a device that
may already be wedged.

Sources, merged, with the environment winning on conflict:

* the file ``$C64_DEVICE_ALIASES_FILE``, else
  ``${XDG_CONFIG_HOME:-~/.config}/c64-test-harness/devices.toml``.
  It is user-wide, so every project on this machine that uses the
  harness picks it up::

      [devices.abc123]
      hosts = ["192.0.2.81", "192.0.2.83", "u64e.lan"]

* ``C64_DEVICE_ALIASES="abc123=192.0.2.81,192.0.2.83;abcdef=..."``.

A broken configuration is fatal. A spelling listed under two ids, an empty
``hosts`` list, an id that is not a safe filename component, an unknown
key, unreadable TOML, or a file that is present when no TOML parser is
available all raise :class:`DeviceAliasConfigError` before any lock is
tried or device contacted. Silently falling back to per-address keys
would reopen #519 without anyone noticing. A missing file means an empty
map.

**Identity records** are what catch an alias nobody configured. The
client calls :func:`check_device_identity` after it has the lock and a
cached ``unique_id``; that costs no request, because it reuses the probe the
client already made. Each record is a small JSON file in the lock directory
that lists the keys a device has been reached under. If another key for the
same id is held by a live foreign process right now, two lanes are driving
one device. See :func:`check_device_identity` for what happens then.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - exercised on 3.10 only
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]

_log = logging.getLogger(__name__)

__all__ = [
    "ALIASES_ENV",
    "ALIASES_FILE_ENV",
    "CANONICAL_PREFIX",
    "DeviceAliasConfigError",
    "IdentityFinding",
    "aliases_file_path",
    "canonical_key_for_id",
    "check_device_identity",
    "configured_spellings",
    "configured_unique_id",
    "fold_alias",
]

ALIASES_ENV = "C64_DEVICE_ALIASES"
ALIASES_FILE_ENV = "C64_DEVICE_ALIASES_FILE"

#: Prefix of every canonical key. It keeps an id from ever reading as a
#: hostname, and lets a ``DeviceLock("uid-abc123")`` name the device directly.
CANONICAL_PREFIX = "uid-"

#: The firmware's own limit on a hand-entered Unique ID is 16 characters
#: (``network_config.cc``); the default is 6 lowercase hex digits. Only
#: characters that are safe in a lockfile name are accepted.
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,15}$")


class DeviceAliasConfigError(ValueError):
    """The device alias configuration cannot be read as a map (#519).

    Deliberately fatal, never a fall-back to per-address keys: a typo that
    silently dropped a group would put two queues back on one device.
    Raised before any lock is tried and before any device is contacted.
    """


def canonical_key_for_id(unique_id: str) -> str:
    """The lock and ledger key for the device whose ``unique_id`` this is."""
    return CANONICAL_PREFIX + str(unique_id).strip().lower()


def aliases_file_path() -> Path:
    """The alias file this process reads (it need not exist)."""
    explicit = os.environ.get(ALIASES_FILE_ENV)
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "c64-test-harness" / "devices.toml"


def _valid_id(raw: object, where: str) -> str:
    uid = str(raw).strip().lower()
    if not _ID_RE.match(uid):
        raise DeviceAliasConfigError(
            f"{where}: device id {raw!r} is not a unique_id (1-16 of "
            "a-z, 0-9, '-', '_'; the firmware default is 6 hex digits)"
        )
    return uid


#: One configured spelling, as written: ``(unique_id, spelling, where)``.
_Entry = tuple[str, str, str]


def _build(
    entries: list[_Entry], normalize: Callable[[str], str],
) -> dict[str, str]:
    """``{normalize(spelling): unique_id}`` for *entries*, refusing conflicts."""
    out: dict[str, str] = {}
    for uid, spelling, where in entries:
        key = normalize(spelling)
        if not key or key.startswith(CANONICAL_PREFIX):
            raise DeviceAliasConfigError(
                f"{where}: {spelling!r} is not a host spelling"
            )
        prior = out.get(key)
        if prior is not None and prior != uid:
            raise DeviceAliasConfigError(
                f"{where}: {spelling!r} is listed under two devices "
                f"({prior} and {uid}); one address is one device"
            )
        out[key] = uid
    return out


def _parse_file(path: Path) -> list[_Entry]:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise DeviceAliasConfigError(f"{path}: cannot read ({exc})") from exc
    if tomllib is None:
        raise DeviceAliasConfigError(
            f"{path}: reading device aliases requires Python 3.11+ or the "
            "'tomli' package"
        )
    try:
        doc = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise DeviceAliasConfigError(f"{path}: not valid TOML ({exc})") from exc
    unknown = set(doc) - {"devices"}
    if unknown:
        raise DeviceAliasConfigError(
            f"{path}: unknown top-level key(s) {sorted(unknown)}; expected "
            "[devices.<unique_id>] tables"
        )
    devices = doc.get("devices", {})
    if not isinstance(devices, dict):
        raise DeviceAliasConfigError(f"{path}: 'devices' must be a table")
    out: list[_Entry] = []
    for raw_id, table in devices.items():
        where = f"{path} [devices.{raw_id}]"
        uid = _valid_id(raw_id, where)
        if not isinstance(table, dict):
            raise DeviceAliasConfigError(f"{where}: must be a table")
        extra = set(table) - {"hosts"}
        if extra:
            raise DeviceAliasConfigError(
                f"{where}: unknown key(s) {sorted(extra)}; expected 'hosts'"
            )
        hosts = table.get("hosts")
        if (
            not isinstance(hosts, list)
            or not hosts
            or not all(isinstance(h, str) and h.strip() for h in hosts)
        ):
            raise DeviceAliasConfigError(
                f"{where}: 'hosts' must be a non-empty list of host strings"
            )
        out.extend((uid, h, where) for h in hosts)
    return out


def _parse_env(value: str) -> list[_Entry]:
    out: list[_Entry] = []
    for group in value.split(";"):
        if not group.strip():
            continue
        where = f"{ALIASES_ENV} group {group.strip()!r}"
        raw_id, sep, hosts = group.partition("=")
        if not sep:
            raise DeviceAliasConfigError(
                f"{where}: expected '<unique_id>=<host>,<host>'"
            )
        uid = _valid_id(raw_id, where)
        spellings = [h for h in (s.strip() for s in hosts.split(",")) if h]
        if not spellings:
            raise DeviceAliasConfigError(f"{where}: lists no hosts")
        out.extend((uid, h, where) for h in spellings)
    return out


_cache_lock = threading.Lock()
#: The configured spellings as written, ``(file entries, env entries)``,
#: read once per process.  Spelling normalisation is *not* part of it.
_sources: tuple[list[_Entry], list[_Entry]] | None = None
#: ``{id(normaliser): (reference to it, map)}``: the frozen sources as seen
#: through each normaliser a caller has passed, so no caller is handed a map
#: built with another's.  Keyed by identity and checked with ``is`` (never
#: by hash or ``==``: an unhashable callable works, and two callables that
#: compare equal but fold differently stay apart).  Holds at most
#: :data:`_MAPS_MAX` entries, oldest evicted; an evicted map is simply
#: rebuilt from the frozen sources, to the same result.  The callable is
#: held weakly where Python allows it, so a bound method's owner is not
#: kept alive by this memo.
_maps: OrderedDict[int, tuple[Callable[[], object], dict[str, str]]] = OrderedDict()
_MAPS_MAX = 8


def _ref(fn: Callable[[str], str]) -> Callable[[], object]:
    """A callable returning *fn* while it lives (weak if it can be), else ``None``."""
    try:
        if hasattr(fn, "__self__") and hasattr(fn, "__func__"):
            return weakref.WeakMethod(fn)  # type: ignore[arg-type]
        return weakref.ref(fn)
    except TypeError:  # not weak-referenceable (a builtin): held strongly, bounded
        return lambda: fn


def _memo_get(normalize: Callable[[str], str]) -> dict[str, str] | None:
    entry = _maps.get(id(normalize))
    if entry is not None and entry[0]() is normalize:
        return entry[1]
    return None


def _memo_put(normalize: Callable[[str], str], built: dict[str, str]) -> dict[str, str]:
    held = _memo_get(normalize)
    if held is not None:
        return held
    _maps[id(normalize)] = (_ref(normalize), built)
    _maps.move_to_end(id(normalize))
    while len(_maps) > _MAPS_MAX:
        _maps.popitem(last=False)
    return built


#: Bumped by :func:`_reset_alias_cache`, so a read that was already under
#: way when the map was forgotten is thrown away instead of published.
_cache_generation = 0
#: ``.active`` is true on a thread while that thread is reading the map.
_reading = threading.local()


def _alias_map(normalize: Callable[[str], str]) -> dict[str, str]:
    """``{normalize(spelling): unique_id}``, frozen **once per process**.

    The *sources* (file and environment) are read once, on first
    successful use, deliberately: a lock is keyed when it is constructed,
    and its release callbacks, the in-process held registry and the
    client's ledger are looked up again later by host.  A map that
    changed in between would key those lookups differently from the lock
    they belong to -- the release ``/Temp`` drain would silently miss, and
    a broken edit would make ``release()`` raise with the flock still held
    (#519 review, finding 1).  So an edit to the file or the environment
    takes effect in **new** processes only.  A read that fails is not
    cached: every call raises until the configuration is fixed.

    The returned map is the frozen sources normalised with the *caller's*
    *normalize* (#602): it is memoised per normaliser, so two callers that
    pass different normalisers each get keys in their own convention and
    neither sees the other's.  The memo is keyed by the callable's identity
    and holds at most :data:`_MAPS_MAX` maps (oldest evicted, rebuilt to
    the same result when asked for again), so a fresh lambda per call
    costs a rebuild per call and retains nothing beyond that bound.  The
    sources are published only after the first caller's build succeeds: a
    configuration that does not build is not frozen, and every call raises
    until it is fixed.

    The sources are read and *normalize* is called with ``_cache_lock``
    **not** held; the lock covers only the publication (#557).  Two
    consequences:

    * :func:`~c64_test_harness.backends.device_lock.normalize_device_host`
      may be passed although it folds aliases itself.  A lookup made by
      the reading thread from inside its own read finds no aliases,
      because none is established until the read is published; so it
      acts as its spelling rules alone there, and the map comes out the
      same as for the spelling-only normaliser.
    * Threads that race the first read each read the sources, but only the
      first complete read is published and every one of them uses it.
      Nothing partial is ever visible, and a racing read that fails after
      another was published uses the published sources: the process is
      already frozen to them.
    """
    global _sources
    if getattr(_reading, "active", False):
        return {}
    while True:
        with _cache_lock:
            ready = _memo_get(normalize)
            if ready is not None:
                return ready
            sources = _sources
            generation = _cache_generation
        fresh = None
        _reading.active = True
        try:
            if sources is None:
                try:
                    fresh = (
                        _parse_file(aliases_file_path()),
                        _parse_env(os.environ.get(ALIASES_ENV, "")),
                    )
                except DeviceAliasConfigError:
                    with _cache_lock:
                        sources = _sources
                    if sources is None:
                        raise
                else:
                    sources = fresh
            file_entries, env_entries = sources
            merged = _build(file_entries, normalize)
            # The environment wins: a lane can re-point one spelling for a run.
            merged.update(_build(env_entries, normalize))
        finally:
            _reading.active = False
        with _cache_lock:
            if generation != _cache_generation:
                continue  # forgotten (tests only) while read: read again
            if fresh is not None:
                if _sources is not None:
                    continue  # another thread published first: use its sources
                # Published only once the configuration has built, so a
                # configuration that does not build is never frozen.
                _sources = fresh
            return _memo_put(normalize, merged)


def _reset_alias_cache() -> None:
    """Test-only: forget the frozen map so the next call re-reads it.

    A read already under way on another thread is not published; that
    thread reads again.
    """
    global _sources, _cache_generation
    with _cache_lock:
        _sources = None
        _maps.clear()
        _cache_generation += 1


def fold_alias(key: str, normalize: Callable[[str], str]) -> str:
    """*key* (already normalised) folded to its device's canonical key.

    A spelling that is not listed is returned unchanged, and so is a
    canonical key, so folding is idempotent. *normalize* is the
    normaliser used to read the configured hosts the same way *key* was
    produced: the spelling-only normaliser, or
    :func:`~c64_test_harness.backends.device_lock.normalize_device_host`,
    which gives the same map (see :func:`_alias_map`). The map a call
    consults is always built with the *normalize* that call passed
    (#602); only the configured sources are frozen once per process.
    """
    uid = _alias_map(normalize).get(key)
    return canonical_key_for_id(uid) if uid is not None else key


def configured_unique_id(key: str, normalize: Callable[[str], str]) -> str | None:
    """The id *key* (normalised, or canonical) is configured as, else ``None``."""
    if key.startswith(CANONICAL_PREFIX):
        return key[len(CANONICAL_PREFIX):]
    return _alias_map(normalize).get(key)


def configured_spellings(unique_id: str, normalize: Callable[[str], str]) -> list[str]:
    """Every normalised spelling the map lists for *unique_id*, sorted."""
    uid = str(unique_id).strip().lower()
    return sorted(k for k, v in _alias_map(normalize).items() if v == uid)


# --------------------------------------------------------------------------- #
# Identity records: catching an alias nobody configured                       #
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class IdentityFinding:
    """What :func:`check_device_identity` found, for the client to act on.

    *kind* is ``"collision"`` (another key for this device is held by a live
    foreign process now), ``"mismatch"`` (the alias file says this key is a
    different device from the one that answered), or ``"seen"`` (this
    device has been reached under another key before, and nobody holds it
    now).
    """

    kind: str
    message: str


def _identity_path(lock_dir: Path, unique_id: str) -> Path:
    return lock_dir / f"identity-{canonical_key_for_id(unique_id)}.json"


def _read_record(path: Path) -> dict[str, dict]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    keys = data.get("keys") if isinstance(data, dict) else None
    return {k: v for k, v in keys.items() if isinstance(v, dict)} if isinstance(keys, dict) else {}


def _write_record(path: Path, keys: Mapping[str, dict]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps({"keys": dict(keys)}, sort_keys=True))
        os.replace(tmp, path)
    except OSError as exc:  # a record is a diagnostic aid, never a failure
        _log.debug("device identity record %s not written: %s", path, exc)
        try:
            tmp.unlink()
        except OSError:
            pass


def _forget_key_elsewhere(lock_dir: Path, key: str, keep: Path) -> None:
    """*key* now reaches the device recorded in *keep*: drop it from the rest.

    An address can move to another device (DHCP).  Without this, the old
    device's record would keep listing it, and a lane legitimately holding
    it for the new device would read as a collision to the old device's
    lanes.  Best-effort and unlocked: a lost update costs one stale entry.
    """
    try:
        records = list(lock_dir.glob(f"identity-{CANONICAL_PREFIX}*.json"))
    except OSError:
        return
    for other in records:
        if other == keep:
            continue
        keys = _read_record(other)
        if key in keys:
            del keys[key]
            _write_record(other, keys)


def _alias_hint(unique_id: str, spellings: list[str]) -> str:
    hosts = ", ".join(json.dumps(s) for s in sorted(set(spellings)))
    return (
        f"Declare them as one device in {aliases_file_path()}:\n"
        f"    [devices.{unique_id}]\n    hosts = [{hosts}]\n"
        "(see docs/device_locking.md, \"Multi-interface devices\")."
    )


def check_device_identity(
    key: str,
    host: str,
    unique_id: str | None,
    *,
    lock_dir: Path | None = None,
) -> IdentityFinding | None:
    """Record that *key* reached device *unique_id*; report a split queue.

    *key* is the caller's device key (already folded), *host* the spelling
    it connects to, and *unique_id* the id from the client's cached
    ``GET /v1/info`` (``None`` if it never probed, or the device's Unique ID
    config is empty, which omits it).  Never does network I/O.  Call it only
    while holding *key*'s lock: the record says "this key is a way to reach
    this device", and only a holder knows that the answer came from the
    device it locked.

    In order:

    1. **A lane on an older harness** (no alias map) locks the raw address.
       When *key* is a configured ``uid-`` key, the legacy lockfile of every
       configured spelling is probed; a live foreign holder there is a
       ``"collision"``.  Needs no ``unique_id``.
    2. **The wrong device**: the map says *key* is one id and the device
       reports another -- ``"mismatch"``.
    3. **An alias nobody configured**: another key is recorded for this id.
       It is a ``"collision"`` only when that key's lock is held right now
       by the **same process that recorded it**, after it recorded it -- a
       lane that has itself been answered by this device.  A holder that has
       not (an address since handed to another device, a wrapper that only
       locks, a lane that has not uploaded yet) is a ``"seen"`` finding, so
       a stale record can never block a device (#519 review, finding 2).
    """
    from . import device_lock as _dl

    d = lock_dir or _dl._default_lock_dir()
    configured = configured_unique_id(key, _dl._normalize_spelling)
    if configured is not None and key.startswith(CANONICAL_PREFIX):
        legacy = []
        for spelling in configured_spellings(configured, _dl._normalize_spelling):
            path = d / f"device-{_dl._sanitize_device_id(spelling)}.lock"
            try:
                holder = _dl._foreign_holder_at(path, spelling)
            except Exception:  # noqa: BLE001 - a lock query must never fail the caller
                holder = None
            if holder is not None:
                legacy.append((spelling, holder.get("pid")))
        if legacy:
            names = ", ".join(
                f"{s} (pid {pid} per the lockfile record, which a bare flock "
                "never rewrites, so it may be a former holder)"
                if pid is not None
                else f"{s} (pid unknown: the lockfile names no pid, as a "
                     "bare flock leaves a new one)"
                for s, pid in legacy
            )
            return IdentityFinding(
                "collision",
                f"device {configured} is locked by this process as {key}, and "
                f"by another process under its raw address: {names}. Either "
                "that lane runs a harness without the #519 alias map, or a "
                "wrapper -- possibly this process's own parent -- flocks the "
                "raw-address lockfile itself; the two locks do not exclude "
                "each other. Upgrade that lane or wait for it to finish; drop "
                f"a wrapper's raw flock, since {key} already covers every "
                "listed address.",
            )
    if not unique_id:
        return None
    uid = str(unique_id).strip().lower()
    if not _ID_RE.match(uid):
        _log.debug("device at %s reports an unusable unique_id %r", host, unique_id)
        return None
    if configured is not None and configured != uid:
        return IdentityFinding(
            "mismatch",
            f"{host} is configured as device {configured} (key "
            f"{canonical_key_for_id(configured)}) but the device answering "
            f"there reports unique_id {uid}. The lock this process holds "
            "protects a different device from the one it is driving: the "
            "address moved (DHCP, a change of interface), or the device's "
            "Network Settings > Unique ID was set by hand. Fix the alias "
            f"file ({aliases_file_path()}) before continuing.",
        )
    path = _identity_path(d, uid)
    keys = _read_record(path)
    # Rewritten on every call, not only when the pid changes: a collision
    # needs last_seen to postdate the recorder's *current* acquire, and a
    # process re-acquires (per-test locking) without changing pid.
    first_time = keys.get(key, {}).get("pid") != os.getpid()
    keys[key] = {"host": host, "pid": os.getpid(), "last_seen": time.time()}
    _write_record(path, keys)
    if first_time:
        _forget_key_elsewhere(d, key, path)
    # A key that now folds to this one was a spelling the alias map has
    # since joined to it: no longer a separate queue, so not a finding.
    others = {
        k: v for k, v in keys.items()
        if k != key and _dl.normalize_device_host(k) != key
    }
    if not others:
        return None
    held = []
    for other, rec in sorted(others.items()):
        try:
            holder = _dl.DeviceLock.foreign_holder(other, lock_dir=lock_dir)
        except Exception:  # noqa: BLE001 - a lock query must never fail the caller
            holder = None
        if holder is None:
            continue
        ts, seen = holder.get("ts"), rec.get("last_seen")
        if (
            holder.get("pid") == rec.get("pid")
            and isinstance(ts, (int, float))
            and isinstance(seen, (int, float))
            and ts <= seen
        ):
            held.append((other, holder.get("pid")))
    spellings = [host] + [str(v.get("host", k)) for k, v in others.items()]
    if held:
        names = ", ".join(f"{k} (pid {pid})" for k, pid in held)
        return IdentityFinding(
            "collision",
            f"device {uid} is reached as {key} by this process and is locked "
            f"right now under another key by a different process: {names}. "
            "Two lanes are driving one device with two locks and two /Temp "
            "budgets (#519). " + _alias_hint(uid, spellings),
        )
    return IdentityFinding(
        "seen",
        f"device {uid} has been reached under several keys "
        f"({', '.join(sorted([key, *others]))}); each one is a separate "
        "lock and /Temp budget. " + _alias_hint(uid, spellings),
    )
