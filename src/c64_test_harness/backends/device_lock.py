"""File-based cross-process device locking using fcntl.flock.

Provides ``DeviceLock`` for kernel-enforced exclusive access to hardware
devices (e.g. Ultimate 64 units) across independent OS processes.  The
kernel automatically releases flocks when the holding process exits
(even on crash), making this crash-safe without manual cleanup.

Unlike :class:`PortLock` which uses non-blocking acquire, ``DeviceLock``
supports a blocking ``acquire(timeout=...)`` so multiple agents queue up
waiting for a single physical device.

**Queue-depth observability.**  The wait queue is observable without
touching the lock: each waiter registers an intent file in a
``<lockfile>.queue/`` sidecar directory before blocking and removes it
after acquiring (or on timeout/error).  ``lock.queue_depth`` (instance
property) and ``DeviceLock.peek_queue_depth(device_host)`` (classmethod,
no instance or lock required) both return the number of *live* waiters —
entries whose recorded PID is dead are treated as stale, excluded from
the count, and garbage-collected on the spot, so crashed waiters never
inflate the count.  Both return ``None`` when the queue is unobservable
(e.g. the sidecar path is unreadable).  Introspection is strictly
read-only with respect to locking: ``acquire(timeout=...)`` semantics
are unchanged.  The mechanism is plain files, so it is portable across
Linux and macOS; it counts cooperating ``DeviceLock`` waiters (which is
every harness consumer), not arbitrary foreign ``flock()`` callers.

If ``watchdog`` is installed (``pip install c64-test-harness[notify]``),
DeviceLock acquire wakes on filesystem events instead of polling.  The
100ms poll cadence remains active as a backstop for kernel-released
flocks (kill -9 holders) where ``release()`` never runs and therefore
no fs-event is emitted.

**Advisory enforcement.**  Holding the lock is a cooperative contract:
nothing stops a process from driving a device it hasn't locked, and
that is exactly how a locked bench run got rebooted underneath itself
(issue #136).  :func:`advisory_lock_check` is the cheap, network-free
check the client layers call before every destructive operation — it
warns (or raises under ``U64_REQUIRE_DEVICE_LOCK=1``) when *this*
process doesn't hold the device lock and another live process does.
Single-user flows never see it: with no live foreign holder the check
emits at most a debug line.

**The asymmetry that check cannot cover** (issue #194).
``advisory_lock_check`` only fires when the *other* lane took the lock.
A lane that never touches this package is invisible to it, so a careful
lane gets no protection from a careless one and no way to detect the
collision — it just sees a device that appears to degrade.  Two
half-measures narrow that gap:

* :func:`warn_unlocked_client` — once per process per host, at
  construction of a device client, say plainly that this lane is
  driving the device unlocked and name the lockfile.  Suppressed by
  ``U64_UNLOCKED_CLIENT_WARNING=0`` and by
  :func:`suppress_unlocked_warning` (which the harness's own locked
  manager uses, because it builds the client a moment *before* taking
  the lock).
* :func:`device_lock_holder` / :func:`device_lock_path` — the cheap
  "is anyone holding this right now?" query and the path it reads, for
  a runner that wants to check without adopting the rest of the
  package.  See ``docs/device_locking.md`` for the fail-closed wrapper
  both lanes in #194 converged on.

**The trap in reading lock state.**  :meth:`DeviceLock.read_info` names
whoever *last* held the lock; :func:`device_lock_holder` /
:meth:`DeviceLock.foreign_holder` answer who holds it *now*.  Because
:meth:`DeviceLock.release` deliberately leaves the lockfile behind, a
file naming a dead PID is the ordinary state after any completed run —
so a wrapper built on ``read_info`` announces finished runs as current
holders.  Use ``read_info`` for diagnostics only.
"""

from __future__ import annotations

import contextlib
import fcntl
import ipaddress
import json
import logging
import math
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path

_log = logging.getLogger(__name__)

try:  # Optional dependency — see [project.optional-dependencies] notify
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    _HAS_WATCHDOG = True
except Exception:  # pragma: no cover - exercised only when watchdog absent
    _HAS_WATCHDOG = False


def _default_lock_dir(create: bool = True) -> Path:
    """Return the lock directory, creating it if needed.

    Uses the same directory as :func:`port_lock._default_lock_dir` so
    all harness locks live together.

    Pass ``create=False`` for read-only callers (the advisory check) that
    must not have a filesystem side effect just by looking.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        d = Path(runtime) / "c64-test-harness"
    else:
        d = Path(f"/tmp/c64-test-harness-{os.getuid()}")
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d


def _sanitize_device_id(host: str) -> str:
    """Sanitize a hostname/IP into a safe filename component.

    Replaces any character that isn't alphanumeric, dash, or dot with
    an underscore.  Collapses runs of underscores.
    """
    s = re.sub(r"[^a-zA-Z0-9.\-]", "_", host)
    s = re.sub(r"_+", "_", s)
    return s.strip("_") or "unknown"


#: The device's REST port.  A ``host:80`` spelling names the same device
#: as a bare ``host`` (it is ``Ultimate64Client``'s own ``port`` default),
#: so :func:`normalize_device_host` folds that one port and keeps every
#: other.  ``ultimate64_temp_gc.DEFAULT_REST_PORT`` is this constant.
DEFAULT_DEVICE_PORT = 80


def normalize_device_host(host: str) -> str:
    """Canonical form of a host string: **one device, one key** (#434, #519).

    This is the single normaliser shared by the two places that key state
    per device -- the ``DeviceLock`` lockfile (via :func:`_device_lock_key`)
    and the ``/Temp`` ledger (``ultimate64_temp_gc.temp_ledger_key``, which
    is this function).  They must agree: if they disagreed, one spelling of
    a device could take the lock while another spelling spent its own
    ``/Temp`` budget on the same hardware.

    Folds together spellings of one address: surrounding whitespace, case,
    an ``http://``/``https://`` scheme, a trailing path, IPv6 brackets, a
    trailing dot, and the textual forms of one IP address
    (``0:0:0:0:0:0:0:1`` and ``::1``).

    **A non-default port is kept.**  Only :data:`DEFAULT_DEVICE_PORT`
    folds, because ``host:80`` and ``host`` name one device.  ``gw:8080``
    and ``gw:8081`` are two devices, and both the lock and the ledger key
    them apart -- merging them would let two devices behind one name share
    a lock and a budget.  ``DeviceLock`` sees a port only through the host
    string, so every caller holding a separate ``port`` folds it in with
    :func:`device_key`.

    **A name and the address it resolves to are not folded automatically.**
    That would need a DNS lookup in the keying path, which can block for
    seconds and can answer differently over time, and the lock is taken on
    paths that must not do network I/O.  So, unless both are listed in the
    alias map below, ``c64u.lan`` and ``192.0.2.26`` remain two keys for
    one device.  Pinned for the unlisted case by
    ``tests/test_temp_budget_per_device.py::
    test_a_name_and_an_ip_are_not_merged_documented_limit``.  Keying on a
    ``unique_id`` *probed* from ``GET /v1/info`` is rejected for the same
    reason: it would put a network probe, aimed at a device that may be
    wedged, in the path of taking a lock.  The alias map uses the same id
    from local configuration instead.

    **Multi-interface devices** (#519).  A U64E or C64U answers on ethernet
    and WiFi at different addresses, and either address can move (DHCP, a
    reflash, a change of interface) while the device stays the same.  The
    last step of this function folds every spelling listed in the offline
    alias map (:mod:`~c64_test_harness.backends.device_aliases`:
    ``~/.config/c64-test-harness/devices.toml`` or ``C64_DEVICE_ALIASES``)
    into ``uid-<unique_id>``, the device's flash-serial-derived identity.
    That is local configuration, read without network I/O; listing a name
    there is also how a name and its address are joined.  An unlisted
    spelling keeps its own key.  A broken alias configuration raises
    :class:`~c64_test_harness.backends.device_aliases.DeviceAliasConfigError`.
    """
    return _fold_alias(_normalize_spelling(host))


def bound_device_id(host: str, *, normalize: Callable[[str], str] | None = None) -> str | None:
    """The ``unique_id`` the offline alias map binds *host* to, upper-cased, else ``None`` (#592).

    One answer for "which device is this host": *host* goes through
    :func:`normalize_device_host`, and a result of the form ``uid-<id>`` is
    returned as ``<id>`` in upper case (the form ``GET /v1/info`` reports and
    ``bench.toml`` tables are keyed by). The map lists the host when it folds
    to that key. A spelling that is already ``uid-<id>`` is the lock key
    itself and passes through whether or not the map lists that id: it is how
    a caller names a device by id. ``uid-`` with nothing after it, and any
    host that does not fold to a ``uid-`` key, return ``None``; the caller
    decides how to refuse. Reads local configuration only -- no device
    traffic, no lock -- and a broken alias configuration raises
    :class:`~c64_test_harness.backends.device_aliases.DeviceAliasConfigError`
    as it does for every lock path. The bench scripts (``jtag_load``,
    ``ram_run_u64``, ``blaster_load_u64``, ``volatile_load``,
    ``power_outlet``) use this to pick a ``bench.toml`` table. *normalize*
    replaces :func:`normalize_device_host` (the convention of
    :func:`lock_shell_holds`); the scripts pass theirs so a test can fake the keys.
    """
    key = (normalize or normalize_device_host)(host)
    return key[len("uid-"):].upper() if key.startswith("uid-") and len(key) > len("uid-") else None


def _fold_alias(key: str) -> str:
    from .device_aliases import fold_alias

    return fold_alias(key, _normalize_spelling)


def _normalize_spelling(host: str) -> str:
    """:func:`normalize_device_host` without the alias fold: spelling rules only."""
    s = str(host).strip().lower()
    for scheme in ("http://", "https://"):
        if s.startswith(scheme):
            s = s[len(scheme):]
            break
    s = s.split("/", 1)[0]
    port = ""
    if s.startswith("["):
        end = s.find("]")
        if end != -1:
            rest = s[end + 1:]
            s = s[1:end]
            if rest.startswith(":") and rest[1:].isdigit():
                port = rest[1:]
    elif s.count(":") == 1:
        name, _, maybe_port = s.partition(":")
        if maybe_port.isdigit():
            s, port = name, maybe_port
    s = s.rstrip(".")
    try:
        s = str(ipaddress.ip_address(s))
    except ValueError:
        pass
    if not s:
        return str(host)
    if port and int(port) != DEFAULT_DEVICE_PORT:
        # Re-bracket an IPv6 literal so "address" and "port" stay readable
        # (and so ``::1`` with a port cannot collide with a bare address).
        return f"[{s}]:{port}" if ":" in s else f"{s}:{port}"
    return s


def device_key(host: str, port: int = DEFAULT_DEVICE_PORT) -> str:
    """The key for the device at *host* on REST *port*: lock, ledger, callbacks.

    ``DeviceLock`` sees a port only in the host string, so every caller that
    holds a host and a separate ``port`` -- ``Ultimate64Client``, the
    manager's lock, ``liveness_probe`` -- must fold the port in the same way,
    or a lock taken by one never covers the state keyed by another and the
    lock-release ``/Temp`` drain silently misses (#434).  This is that rule.

    The result is :func:`normalize_device_host` of ``host:port``, with an
    IPv6 literal re-bracketed first: ``::1`` on 8080 is ``[::1]:8080``,
    never ``::1:8080``, which is a different (valid) IPv6 address.  The
    default port folds away, so ``device_key(h) == normalize_device_host(h)``.
    *host* is expected to carry no port of its own when *port* is given.
    """
    # Spell the full host:port first and fold once, at the end: folding the
    # base first would merge ``a:8080`` and ``b:8080`` whenever ``a`` and
    # ``b`` are aliases, which no one declared (#519).
    base = _normalize_spelling(host)
    if int(port) == DEFAULT_DEVICE_PORT:
        return _fold_alias(base)
    try:
        is_v6 = ipaddress.ip_address(base).version == 6
    except ValueError:
        is_v6 = False
    return normalize_device_host(f"[{base}]:{port}" if is_v6 else f"{base}:{port}")


def _device_lock_key(host: str) -> str:
    """Filename component identifying *host*'s device lock.

    :func:`normalize_device_host` first, so every spelling it folds (and
    every address the alias map lists for one device) reaches one lockfile,
    then :func:`_sanitize_device_id` to make the
    result safe to put in a filename.  Keying on the raw string is what
    let ``U64.lan``, ``u64.lan``, ``http://u64.lan/`` and ``u64.lan:80``
    take four lockfiles for one device on a case-sensitive filesystem
    (three on case-insensitive APFS, which this bench uses), so two lanes
    could both hold "the lock" and drive the same hardware (#434).
    """
    return _sanitize_device_id(normalize_device_host(host))


# Waiter intent files live in ``<lockfile>.queue/`` and are named
# ``waiter-<pid>-<token>.json`` so the owning PID is recoverable from the
# filename alone (no JSON parse needed for liveness checks).
_WAITER_NAME_RE = re.compile(r"^waiter-(\d+)-[0-9a-f]+\.json$")


#: Lockfile paths this process currently holds, mapped to a reference
#: count.  The count is 1 for the real (flock-owning) holder plus one per
#: live nested holder (see ``allow_nested``).  Consulted by
#: :meth:`DeviceLock.held_by_this_process`, which is how the advisory
#: check tells "we own this device" from "somebody else does".
#: Size of the lockfile's metadata record, in bytes.  The record is
#: padded to this length and rewritten in place so that a reader -- and
#: every reader but ``cleanup_stale`` reads with no lock at all -- sees
#: either the whole previous record or the whole new one.  4096 is
#: chosen to match the ``os.read(fd, 4096)`` cap in ``foreign_holder``
#: and ``cleanup_stale``, and to stay under the ~8 KB threshold above
#: which a reader-side second ``read()`` syscall can land mid-write
#: (issue #161).
_LOCK_RECORD_SIZE = 4096

#: Consecutive ``os.utime`` failures the heartbeat tolerates before it
#: gives up.  A transient filesystem hiccup must not permanently freeze
#: the mtime -- that is the only liveness signal a waiter has, and its
#: absence is reported as "holder may be wedged" (issue #160).
_HEARTBEAT_MAX_CONSECUTIVE_FAILURES = 5

#: How often a waiter that keeps having its deadline extended says so.
#: Extension is silent by default, which is how a starved waiter can sit
#: for hours with nobody able to tell what it is behind (issue #162).
_EXTENSION_LOG_INTERVAL = 30.0

#: How many times the holder's identity may change under a waiter before
#: the deadline stops being extended.  This is a count of *overtakes*,
#: not a duration: a single holder, however long it holds, never changes
#: identity and is never bounded by it.  See :meth:`acquire` for why the
#: two cases need separating and why the bound sits here.
_MAX_HOLDER_HANDOFFS = 3

#: How long an :meth:`acquire` blocked on a lock **its own thread holds**
#: is allowed to wait before giving up, regardless of the caller's
#: ``timeout``.  The waiter cannot resolve this wait itself -- it is the
#: thread that would have to release -- so the only thing the caller's
#: full timeout buys is the same ``False``, later.  Two of the live UCI
#: modules pass 600 s, which is how a 13-test diagnostic run became 22
#: minutes (issue #273).
#:
#: Not zero, because the wait is not *unconditionally* stuck: a second
#: thread holding a reference to the holder can release it.  That rescue
#: is supported **within the grace** -- 2.0 s, this constant -- and no
#: longer: past it :meth:`DeviceLock.acquire` has already logged a
#: WARNING naming the cap, the caller's timeout is capped at 2.0 s, and
#: the acquire returns ``False`` (``acquire_or_raise`` raises
#: ``DeviceLockTimeout``).  Pinned by ``test_device_lock.py::
#: TestBlockingTimeout::test_acquire_succeeds_after_release`` and by
#: ``test_device_lock_self_deadlock.py::TestSelfHeldDoesNotExtendDeadline::
#: test_helper_thread_can_still_rescue_a_self_held_wait``.  This keeps
#: that rescue window open and cuts the pathological case to seconds.
#: Applied as a cap, never a floor: a shorter caller ``timeout`` wins.
#:
#: **2.0 is a chosen trade, not a derived value, and nothing here
#: establishes it as sufficient.**  The rescue window closes exactly at
#: this constant (measured 2026-09-11, no device: a helper releasing at
#: 1.95 s rescues, one releasing at 2.20 s does not, the waiter giving
#: up at 2.00 s).  Both pinned rescue tests release after 0.2 s, so they
#: would pass just as well at 0.5 s or 60 s -- they bound the value from
#: below by two orders of magnitude and no more.  The thing that would
#: fix the value is a real rescuing caller's latency, and none has been
#: demonstrated.  Enumerated rather than asserted, there are **three**
#: cross-thread releases, all of them in the lock tests:
#: ``test_device_lock.py`` (a plain ``Thread``, 0.2 s),
#: ``test_device_lock_self_deadlock.py`` (a ``Timer``, 0.2 s), and
#: ``test_device_lock_self_held_fast_fail.py`` (a ``Timer`` at 1.0 s and
#: 3.0 s).  Only the first two can size anything: the third takes its
#: delays from ``_SELF_HELD_WAIT_GRACE * 0.5`` and ``* 1.5``, derived
#: from this very constant, so it is self-referential and cannot be
#: evidence for the value it is computed from.  So this is "ten times
#: the only rescue latency anyone has demonstrated", chosen against
#: 600 s of certain failure.
#:
#: **Scope of that, stated exactly, because the stronger version was
#: asserted and withdrawn.**  It is a claim about what has been
#: *demonstrated*, not a survey: nobody has established that no
#: longer-latency cross-thread releaser exists.  What is checked is the
#: library surface only -- ``src/`` builds exactly one ``DeviceLock``
#: (``unified_manager.py``, in ``acquire``, with ``allow_nested=True``;
#: the other six ``src/`` hits are docstrings and error-message text).
#: ``tests/`` and ``scripts/`` were **not** swept, and a grep narrow
#: enough to miss ``threading.Thread`` would miss most of what it was
#: looking for anyway -- it already missed
#: ``test_acquire_succeeds_after_release``, which releases cross-thread
#: through a plain ``Thread``.  So if a caller with a longer rescue
#: latency turns up in tests or tooling, this value is too small and the
#: right response is to raise it, not to defend it.  A rescue
#: that needs longer fails where it used to succeed -- the WARNING in
#: :meth:`acquire` names the cap so that failure is diagnosable rather
#: than mysterious.  The cliff is pinned by
#: ``test_device_lock_self_held_fast_fail.py::TestTheRescueWindow``;
#: raise this constant rather than working around it.
#:
#: **#277 decided (owner, 2026-09-14): keep the value and state the
#: budget, no opt-out keyword and no env var.**  Every place the rescue
#: is called a pattern that works now names this value, the WARNING and
#: the cap -- the :meth:`DeviceLock.acquire` docstring and
#: ``docs/device_locking.md`` § "Rescuing a self-held wait from another
#: thread".  Reconsider only if a real consumer needs a
#: rescue slower than the grace.
_SELF_HELD_WAIT_GRACE = 2.0

_PROCESS_HELD: dict[str, int] = {}
#: Thread idents that took a flock for each lockfile path, one entry per
#: outstanding hold.  Only used to spot a thread waiting on a lock it
#: holds itself, which can never be released; guarded by the same lock
#: as :data:`_PROCESS_HELD`.
_PROCESS_HELD_THREADS: dict[str, list[int]] = {}
_PROCESS_HELD_GUARD = threading.Lock()

#: Lock-shell joins (#661).  Lockfile path -> how many ``DeviceLock``
#: instances in this process joined the verified hold of an ancestor lock
#: shell.  Deliberately **not** in :data:`_PROCESS_HELD`: that registry answers
#: "does this process own a flock" from memory, and a join must be answered
#: by a fresh :func:`lock_shell_holds` at every question, because the shell
#: can let go at any time.  An entry with count 0 is a join being drained at
#: its last release.  Guarded by :data:`_PROCESS_HELD_GUARD`.
_SHELL_JOINS: dict[str, int] = {}
#: Lockfile path -> the fd holding ``<lockfile>.join``, the flock that lets
#: one process at a time join a shell's hold.  Guarded like the above.
_SHELL_JOIN_FDS: dict[str, int] = {}
#: Lockfile path -> the mutex that serialises the first join and the last
#: release of joins for that device in this process (and so the drain); held
#: while waiting for another process's join.  Per device, so a wait on one
#: device never blocks a join or release on another.  Guarded by
#: :data:`_PROCESS_HELD_GUARD`.
_SHELL_JOIN_MUTEXES: dict[str, threading.Lock] = {}


def _shell_join_mutex(key: str) -> threading.Lock:
    """The join mutex for lockfile *key* (created on first use)."""
    with _PROCESS_HELD_GUARD:
        mutex = _SHELL_JOIN_MUTEXES.get(key)
        if mutex is None:
            mutex = _SHELL_JOIN_MUTEXES[key] = threading.Lock()
        return mutex


#: Device keys whose unverifiable lock-shell claim has been reported.
_SHELL_CLAIM_WARNED: set[str] = set()

#: Device lock key -> how many times this process has *taken* that device's
#: flock: one per outermost acquire, none for a nested join (issue #511).
#: Each one is the device queue advancing to this process, so whatever
#: another lane did to the device in between is unknown here.  The ``/Temp``
#: ledger compares it with the epoch of its last successful sweep and sweeps
#: again before the next attachment-creating request.  Monotonic, never
#: reset (not even by ``_reset_advisory_state``): a reset could make a stale
#: sweep look current.  Guarded by :data:`_PROCESS_HELD_GUARD`.
_ACQUIRE_EPOCHS: dict[str, int] = {}

#: Sanitized device id -> weak references to (object, method name) pairs
#: to invoke when this process's outermost hold on that device is
#: released.  The hook exists so a device client can hand the device to
#: the next lane clean — see
#: :func:`register_release_callback`.  Weak, so registering never keeps
#: a client alive; guarded by :data:`_RELEASE_CALLBACK_GUARD`.
_RELEASE_CALLBACKS: dict[str, list[tuple[weakref.ref, str]]] = {}
_RELEASE_CALLBACK_GUARD = threading.Lock()

#: Environment variable that upgrades the advisory warning to a raise.
REQUIRE_DEVICE_LOCK_ENV = "U64_REQUIRE_DEVICE_LOCK"

#: Environment variable that sets the acquire **budget**, in seconds,
#: wherever a caller did not pass one explicitly (issue #233).  Unlike
#: every other ``U64_*`` variable in this package it is not a gate or a
#: switch: it changes how long a wait may run, never whether anything
#: runs.  Read at call time by :func:`resolve_lock_timeout`, so a
#: long-lived process sees a change.  An explicit argument always wins.
LOCK_TIMEOUT_ENV = "U64_DEVICE_LOCK_TIMEOUT"

#: :meth:`DeviceLock.acquire` / :meth:`DeviceLock.acquire_or_raise`'s
#: budget when neither the caller nor :data:`LOCK_TIMEOUT_ENV` gives one.
#: Unchanged by #233 (it was the signature default before).  The manager
#: path has its own, ``unified_manager.DEFAULT_LOCK_TIMEOUT``.
DEFAULT_ACQUIRE_TIMEOUT = 30.0

#: How often a blocked :meth:`DeviceLock.acquire` reports progress -- the
#: built-in log line and the ``on_wait`` callback -- whether or not the
#: deadline is being extended (issue #233).
_PROGRESS_LOG_INTERVAL = 30.0


class DeviceLockTimeoutConfigError(ValueError):
    """``U64_DEVICE_LOCK_TIMEOUT`` cannot be read as a budget.

    Deliberately fatal, never a fall-back to the default: the variable
    exists so a lane can say "I know I am behind a long run", and a typo
    (``30m``, ``2 min``) that silently reinstated the default would fail
    that lane much later against a budget nobody asked for.  Raised
    before the lock is tried and before any device is contacted.

    A ``ValueError``, not a ``TimeoutError``: an ``except
    DeviceLockTimeout`` / ``except TimeoutError`` retry arm must not
    swallow a misconfiguration as if it were contention.
    """


def resolve_lock_timeout(timeout: float | None, *, default: float) -> float:
    """The acquire budget: *timeout* if given, else the env, else *default*.

    * *timeout* not ``None`` -> returned unchanged; the variable is not
      read at all, so a malformed value cannot break an explicit caller.
      An explicit value is **not checked** against the rules below, with
      one exception: NaN raises ``ValueError``, because ``nan <= 0`` is
      never true and the wait would never end while looking bounded.
      ``inf`` is a deliberate wait-forever, and ``<= 0`` a single attempt.
    * :data:`LOCK_TIMEOUT_ENV` unset -> *default*, silently.
    * set but empty (or whitespace) -> *default*, with a WARNING: ``VAR=``
      is the shell's spelling of "unset", but a variable that expanded to
      nothing usually meant to expand to something.
    * otherwise parsed as a float; anything unparseable, ``<= 0``, or not
      finite raises :class:`DeviceLockTimeoutConfigError`.  Zero would
      make every queued run an instant failure; infinity would make a
      wedged device indistinguishable from a busy one.

    Read on every call, never cached.
    """
    if timeout is not None:
        if isinstance(timeout, float) and math.isnan(timeout):
            raise ValueError(
                "DeviceLock timeout is NaN: a NaN deadline never expires, so "
                "the wait would be unbounded. Pass a number of seconds, "
                "math.inf to wait for ever, or None for the default."
            )
        return timeout
    raw = os.environ.get(LOCK_TIMEOUT_ENV)
    if raw is None:
        return float(default)
    text = raw.strip()
    if not text:
        _log.warning(
            "%s is set but empty; treating it as unset and using the "
            "default %gs",
            LOCK_TIMEOUT_ENV,
            default,
        )
        return float(default)
    try:
        value = float(text)
    except ValueError:
        raise DeviceLockTimeoutConfigError(
            f"{LOCK_TIMEOUT_ENV}={raw!r} is not a number of seconds. Give a "
            f"positive number (e.g. {LOCK_TIMEOUT_ENV}=1800), or unset it for "
            f"the default {default:g}s."
        ) from None
    if not math.isfinite(value) or value <= 0:
        raise DeviceLockTimeoutConfigError(
            f"{LOCK_TIMEOUT_ENV}={raw!r} is not a positive, finite number of "
            f"seconds. Zero or less would fail every queued run at once, and "
            f"an infinite budget would make a wedged device indistinguishable "
            f"from a busy one; unset it for the default {default:g}s."
        )
    return value

#: Environment variable that silences the once-per-process
#: unlocked-client notice (:func:`warn_unlocked_client`).  Accepts the
#: usual falsey spellings; anything else (or unset) leaves it on.
UNLOCKED_WARNING_ENV = "U64_UNLOCKED_CLIENT_WARNING"

#: (device_host, holder_pid) pairs already warned about, so a chatty
#: caller (write_mem chunking, a config sweep) warns once per holder
#: instead of once per request.
_WARNED_HOLDERS: set[tuple[str, int | None]] = set()

#: Hosts this process has already emitted the unlocked-client notice
#: for.  Keyed by host alone, deliberately: the point is one line per
#: process, not one per client object.
_UNLOCKED_WARNED: set[str] = set()

#: The phrase every unlocked-client notice carries, so a test that
#: counts notices in a log capture matches the real line and not a
#: copy of it (``tests/test_unlocked_notice_live.py``).
UNLOCKED_NOTICE_PHRASE = (
    "built without holding this device's lock in this process"
)

#: Thread-local suppression depth for :func:`warn_unlocked_client`.
#: Thread-scoped rather than process-scoped so suppressing the notice
#: around one manager's client construction cannot silence an unrelated
#: ad-hoc client built concurrently on another thread.
_UNLOCKED_SUPPRESS = threading.local()


class DeviceLockContentionError(RuntimeError):
    """Raised by :func:`advisory_lock_check` under ``U64_REQUIRE_DEVICE_LOCK=1``.

    Signals that a destructive device operation was attempted while
    another live process holds the device lock and this process does
    not.  Deliberately not an ``Ultimate64Error`` subclass: callers that
    blanket-catch device errors to retry should NOT swallow this — the
    fix is to acquire the lock, not to retry.
    """

    def __init__(self, message: str, *, device_host: str, holder_pid: int | None = None) -> None:
        super().__init__(message)
        self.device_host = device_host
        self.holder_pid = holder_pid


class DeviceLockTimeout(TimeoutError):
    """Raised when :meth:`DeviceLock.acquire_or_raise` exceeds its timeout.

    Carries structured diagnostics so callers (and the agents reading the
    error) can distinguish "queued behind a healthy holder" from
    "holder wedged" from "stale metadata" from "device unreachable" — and
    avoid the historical misdiagnosis of "device is broken, reboot it".

    Attributes
    ----------
    device_host:
        The device's host string (as passed to ``DeviceLock``).
    holder_pid:
        PID recorded in the lockfile's metadata, or ``None`` if no
        readable metadata was found.
    pid_alive:
        Whether the recorded holder PID is currently alive
        (``os.kill(pid, 0)``).  ``None`` when ``holder_pid`` is ``None``.
    lockfile_age_seconds:
        Wall-clock seconds since the lockfile mtime was last bumped, or
        ``None`` if the lockfile is missing.
    device_reachable_rest:
        ``True`` if a quick ``GET /v1/version`` against the device's
        REST API returned a 2xx response, ``False`` on connection or
        timeout failure, ``None`` if the probe was skipped or the URL
        could not be built.
    timeout:
        The ``timeout`` argument passed to ``acquire_or_raise``.
    progress_window:
        The ``progress_window`` argument used during the wait — needed
        for the message to compare ``lockfile_age_seconds`` against.
    """

    def __init__(
        self,
        *,
        device_host: str,
        holder_pid: int | None,
        pid_alive: bool | None,
        lockfile_age_seconds: float | None,
        device_reachable_rest: bool | None,
        timeout: float,
        progress_window: float | None = None,
    ) -> None:
        self.device_host = device_host
        self.holder_pid = holder_pid
        self.pid_alive = pid_alive
        self.lockfile_age_seconds = lockfile_age_seconds
        self.device_reachable_rest = device_reachable_rest
        self.timeout = timeout
        self.progress_window = progress_window
        super().__init__(self._build_message())

    def _build_message(self) -> str:
        # Tag for device reachability — appended to the diagnosed-state
        # sentence so agents stop conflating "queued" with "broken".
        if self.device_reachable_rest is True:
            reach = "; device REST API responsive"
        elif self.device_reachable_rest is False:
            reach = "; device REST API unreachable"
        else:
            reach = ""

        host_tag = f" on {self.device_host!r}"

        # No holder metadata at all — race or fresh stale-cleanup
        if self.holder_pid is None:
            return (
                f"DeviceLock acquire timed out after {self.timeout}s{host_tag}: "
                f"no holder metadata found; acquire still failed (race?)"
                f"{reach}"
            )

        # Dead holder PID — cleanup_stale should have removed this, but
        # we hit the timeout anyway (e.g. test monkeypatched it out, or
        # a real race).
        if self.pid_alive is False:
            return (
                f"DeviceLock acquire timed out after {self.timeout}s{host_tag}: "
                f"stale lock from dead PID {self.holder_pid}; will be cleaned "
                f"on next acquire — retry"
                f"{reach}"
            )

        # From here pid is alive.
        age = self.lockfile_age_seconds
        age_text = (
            f"{age:.0f}s" if isinstance(age, (int, float)) else "unknown"
        )
        pw = self.progress_window
        wedged = (
            isinstance(age, (int, float))
            and isinstance(pw, (int, float))
            and age > pw
        )
        if wedged:
            return (
                f"DeviceLock acquire timed out after {self.timeout}s{host_tag}: "
                f"holder PID {self.holder_pid} is alive but the lockfile "
                f"hasn't been touched in {age_text}; holder may be wedged"
                f"{reach}"
            )
        return (
            f"DeviceLock acquire timed out after {self.timeout}s{host_tag}: "
            f"queued behind live, progressing PID {self.holder_pid} "
            f"(lockfile age {age_text}); retry with a larger timeout — "
            f"device is healthy"
            f"{reach}"
        )


class DeviceLock:
    """Cross-process exclusive lock for a hardware device.

    Uses ``fcntl.flock(LOCK_EX)`` on a per-device lockfile keyed by
    :func:`normalize_device_host` (sanitised for a filename): the host
    string's normal form, or ``uid-<unique_id>`` for an address listed in
    the alias map (#519).  The kernel releases
    the lock automatically when the process exits or the file descriptor
    is closed, so this is crash-safe.

    The key difference from :class:`PortLock`: :meth:`acquire` polls
    with ``LOCK_NB`` in a loop up to *timeout* seconds, allowing
    multiple agents to queue for the same physical device.  The queue
    is observable read-only via :attr:`queue_depth` and
    :meth:`peek_queue_depth` (see module docstring).

    Usage::

        lock = DeviceLock("<device>")
        if lock.acquire(timeout=30.0):
            try:
                # device is exclusively ours
                ...
            finally:
                lock.release()

    Or as a context manager (acquires on enter, releases on exit)::

        with DeviceLock("<device>") as lock:
            ...
    """

    def __init__(
        self,
        device_host: str,
        lock_dir: Path | None = None,
        *,
        heartbeat_interval: float | None = 15.0,
        allow_nested: bool = False,
    ) -> None:
        """Construct a device lock.

        :param allow_nested: when ``True``, an :meth:`acquire` on a
            device this *same process* already holds joins the existing
            hold (refcounted) instead of blocking on the flock.  Default
            ``False`` keeps the historical behaviour — two ``DeviceLock``
            instances in one process contend exactly like two processes.

            Opt in only where the caller genuinely owns the device
            already and is re-entering the library (e.g. a pytest
            fixture holds the lock for the whole test and the test body
            then goes through ``create_manager``, which locks again).
            Two independent worker *threads* sharing a device must not
            use it — they are concurrent users, not one nested user.

            It also joins a **verified lock shell's** hold (#661): when
            ``C64U_LOCK_PID`` names a process that is an ancestor of this
            one and is the lockfile's current holder (:func:`lock_shell_holds`),
            the acquire joins that hold instead of queueing behind its own
            parent.  Only the default lock directory is consulted.  A claim
            that does not verify is logged at WARNING (once per process and
            device) and the acquire queues as before.  Joining processes
            take turns on ``<lockfile>.join`` (one at a time, with this
            acquire's timeout), the shell never takes it.  The claim is
            verified at join time and again by every lock question asked of
            a joined process (:meth:`held_by_this_process`,
            :func:`held_by_this_process_in_any_dir`), so a shell that has
            let go stops its child at the next question; an operation
            already in flight is not interrupted.  A join is never a flock
            owned by this process (:func:`owned_by_this_process_in_any_dir`):
            the flash and persistence gates refuse it.
        """
        self._device_host = device_host
        self._device_key = normalize_device_host(device_host)
        self._device_id = _sanitize_device_id(self._device_key)
        self._lock_dir = lock_dir or _default_lock_dir()
        self._lock_path = self._lock_dir / f"device-{self._device_id}.lock"
        self._queue_dir_path = Path(str(self._lock_path) + ".queue")
        self._allow_nested = allow_nested
        self._nested = False
        self._shell_joined = False
        self._join_turn_busy = False
        self._owner_thread: int | None = None
        self._fd: int | None = None
        # Heartbeat: keep the lockfile mtime fresh so waiters using
        # queue-aware acquire() see this holder as "progressing" past
        # their progress_window.  None/0/negative disables.
        self._heartbeat_interval = heartbeat_interval
        self._heartbeat_stop: threading.Event | None = None
        #: False once the heartbeat has given up (issue #160).  Local
        #: to the holder: a waiter in another process cannot see it,
        #: so it distinguishes the two cases in *this* process's logs
        #: only.  Surfacing it cross-process would need a field in the
        #: lockfile record, which is deliberately not done here.
        self._heartbeat_healthy: bool = True
        self._heartbeat_thread: threading.Thread | None = None

    @property
    def device_host(self) -> str:
        """The original device host string."""
        return self._device_host

    @property
    def held(self) -> bool:
        """Whether this instance currently holds the lock.

        ``True`` for a nested holder too (see ``allow_nested``) — it has
        the same right to use the device, it just isn't the instance
        that owns the underlying flock.
        """
        return self._fd is not None or self._nested or self._shell_joined

    def acquire(
        self,
        timeout: float | None = None,
        *,
        progress_window: float | None = 60.0,
        on_wait: Callable[[float, int | None, float | None, int | None], object]
        | None = None,
    ) -> bool:
        """Acquire the lock, blocking up to *timeout* seconds.

        Polls with ``LOCK_EX | LOCK_NB`` every 0.1 seconds.  Returns
        ``True`` on success, ``False`` if the timeout expired.

        Writes JSON metadata (PID, timestamp, device host) to the
        lockfile on success.

        After acquiring the flock, we verify the fd's inode still
        matches the path on disk.  If ``cleanup_stale()`` unlinked the
        file between our ``open()`` and ``flock()``, we'd hold a lock
        on an orphaned inode — another process could create a new file
        at the same path and get an independent lock.  The inode check
        detects this and retries with the new file.

        **Queue-aware semantics (default).**  By default, *timeout* is
        the time spent waiting on **stuck** holders.  A live, progressing
        holder extends the deadline indefinitely: if the holder PID is
        alive AND the lockfile mtime is within *progress_window* seconds,
        the deadline is reset on every poll iteration.  Only time spent
        waiting on dead/stuck holders (dead PID, or mtime older than
        *progress_window*) counts against *timeout*.  Pass
        ``progress_window=None`` for the legacy hard-timeout behavior.

        **Starvation by a handoff chain.**  The extension above is tied
        to the holder's *identity*, not just to its freshness.  A single
        holder, however long it holds, never changes identity and so
        waits indefinitely -- that is the documented behaviour and the
        reason a real REU drain or a full capture does not fail the
        lanes behind it.  A *chain* of short holders is different: each
        release bumps the mtime, and each new holder's metadata write
        bumps it again, so two lanes trading the device read as one
        continuously-progressing holder while a third is starved by
        someone who is never the same process twice.

        The bound is therefore a count of *overtakes*, not a duration:
        ``_MAX_HOLDER_HANDOFFS`` is the number of identity changes
        **tolerated**, so that many still extend and the
        ``_MAX_HOLDER_HANDOFFS`` + 1'th is the one on which the deadline
        stops being re-armed and the caller's ``timeout`` runs out
        normally -- which is the count the runtime WARNING reports
        (issue #232; pinned in both directions by
        ``tests/test_device_lock_starvation.py::TestHandoffBoundary``).
        No literal appears here on purpose: a concrete number in this
        paragraph is what drifted from the code in the first place, and
        only the relation is under test.  Being overtaken once or twice
        is ordinary -- arriving just as a hold ends is a coincidence,
        not a pathology -- so the first few handoffs still extend, and a
        holder that settles in afterwards gets the same indefinite wait
        it would have got had the caller arrived a moment later.
        Repeatedly losing the race is the signal that no single holder
        is accountable.  Nothing
        collapses on the first handoff: when extension does stop, the
        full remaining ``timeout`` is still served.

        A holder whose identity cannot be read is not counted as a
        change; a flaky read must not become a starvation verdict.

        While extending, a waiter logs at WARNING every
        ``_EXTENSION_LOG_INTERVAL`` seconds naming how long it has been
        queued, which PID it believes holds the lock, and whether that
        identity has been changing -- so a starved waiter can say what
        it is behind instead of sitting silently.

        **A lock held by this same thread never extends the deadline,
        and its wait is capped.**  Its heartbeat keeps the mtime fresh and
        its PID is alive by definition, so it would otherwise read as a
        perfectly healthy holder for ever and *timeout would be
        unreachable* -- a permanent hang that looks exactly like a healthy
        queue.  The wait is still allowed, and another thread holding a
        reference to the holder may release it mid-wait: that rescue is
        supported **within the grace**, ``_SELF_HELD_WAIT_GRACE`` = 2.0 s.
        When *timeout* exceeds the grace, the acquire logs a WARNING naming
        the device, the requested timeout and the cap, and the timeout is
        capped at 2.0 s; a rescue that releases later than that is too
        late, and the acquire returns ``False`` (``acquire_or_raise``
        raises :class:`DeviceLockTimeout`).  A *timeout* shorter than the
        grace is served as given -- a cap, never a floor.  There is no
        opt-out (#277).  Pass ``allow_nested=True`` if this is a nested
        hold by the same owner rather than a rescue.  Holders in other
        threads or other processes extend the deadline as before.

        **Progress while blocked** (issue #233).  Every
        ``_PROGRESS_LOG_INTERVAL`` seconds (30) a blocked waiter logs one
        line -- ``still waiting after Ns; holder pid=..., lockfile age=...,
        queue depth=...; <state>`` -- and calls *on_wait* with the same
        fields.  This happens whether or not the deadline is being
        extended; before #233 a wait behind a non-extending holder said
        nothing at all.  The line is INFO while the deadline is being
        extended (the extension WARNING above already speaks for that
        case) and WARNING otherwise.  *State* is derived from this
        iteration's own extend decision, and the lockfile age is compared
        with *progress_window* -- the same criterion that decides
        extension -- only when acquire is *not* extending, so a progress
        line can never call a holder wedged (``STALE``) while acquire is
        still extending behind it.

        :param timeout: maximum wall time (seconds) to wait against
            stuck/dead holders.  With queue-aware semantics, total
            wall time may exceed *timeout* if the holder keeps making
            progress.  ``None`` (the default) reads
            ``U64_DEVICE_LOCK_TIMEOUT`` at call time, else
            :data:`DEFAULT_ACQUIRE_TIMEOUT` (30 s); an explicit value
            always wins.  See :func:`resolve_lock_timeout`.
        :param progress_window: how recently the holder must have touched
            the lockfile (seconds) for it to count as "progressing".
            ``None`` disables queue-aware behavior (legacy mode: hard
            timeout).
        :param on_wait: optional ``on_wait(elapsed, holder_pid,
            lockfile_age, queue_depth)``, called from this thread every
            ``_PROGRESS_LOG_INTERVAL`` seconds while blocked, never on an
            uncontended acquire.  *elapsed* is seconds since blocking
            began; *holder_pid* is the holder's recorded PID or ``None``;
            *lockfile_age* is seconds since the lockfile mtime or
            ``None``; *queue_depth* is :attr:`queue_depth`, which counts
            this waiter too, or ``None``.  An exception it raises
            propagates out of ``acquire`` -- which abandons the wait,
            deregisters this waiter, and leaves the lock unheld -- so a
            caller can use it to cancel.
        :raises DeviceLockTimeoutConfigError: *timeout* is ``None`` and
            ``U64_DEVICE_LOCK_TIMEOUT`` is malformed, non-positive or
            non-finite -- raised before the lock is tried.
        :raises DeviceLockContentionError: never from this method; see
            :meth:`acquire_or_raise` for the raising variant.

        While blocked, the waiter registers an intent file in the
        ``<lockfile>.queue/`` sidecar directory (removed on exit from
        this method, success or not) so :attr:`queue_depth` /
        :meth:`peek_queue_depth` observers can see it.  Registration is
        best-effort and never changes acquire semantics; an uncontended
        acquire takes the fast path and registers nothing.
        """
        # First, before any lock or device state is touched: a malformed
        # U64_DEVICE_LOCK_TIMEOUT is a misconfiguration, and it fails the
        # same way whether or not the lock happens to be free (#233).
        timeout = resolve_lock_timeout(timeout, default=DEFAULT_ACQUIRE_TIMEOUT)
        if self._fd is not None:
            # Already held by us; ensure heartbeat is running (idempotent).
            self._start_heartbeat()
            return True
        if self._nested or self._shell_joined:
            return True

        # This process may already hold the device via another instance —
        # join that hold instead of deadlocking against ourselves.
        if self._allow_nested and self._join_process_hold():
            return True

        # An ancestor lock shell may hold it for us (#661): joined only for
        # a claim that verifies right now.
        self._join_turn_busy = False
        if self._allow_nested and self._join_lock_shell(timeout, on_wait):
            return True
        if self._join_turn_busy:
            # The shell's claim verifies but a sibling has the turn on
            # ``.join``.  The flock queue cannot succeed while the shell
            # holds, so queueing there would only wait out the whole shell
            # (#661 again): fail now, like any acquire timeout.
            return False

        # Best-effort hygiene: a corrupt file shouldn't block legitimate acquirers.
        try:
            self.cleanup_stale(lock_dir=self._lock_dir)
        except Exception:
            pass

        # Fast path: an uncontended acquire never becomes a waiter, so it
        # registers no queue intent.
        if self._try_acquire_once():
            self._start_heartbeat()
            return True

        # A lock this very thread holds cannot be released by this
        # thread, which is about to block here -- so the caller's timeout
        # buys nothing but the same False, later.  Cap it (never extend
        # it) at the grace: a rescue by another thread is supported only
        # within the grace (2.0 s); past it this WARNING has fired and the
        # capped timeout returns False.  Short enough that a 600 s
        # live-test timeout no longer costs 600 s.
        if self._held_by_this_thread() and timeout > _SELF_HELD_WAIT_GRACE:
            _log.warning(
                "DeviceLock %s: acquiring a lock this thread already holds; "
                "only another thread can release it, so the %.0fs timeout is "
                "capped at %.1fs. Pass allow_nested=True if this is a nested "
                "hold by the same owner.",
                self._device_host,
                timeout,
                _SELF_HELD_WAIT_GRACE,
            )
            timeout = _SELF_HELD_WAIT_GRACE

        deadline = time.monotonic() + timeout
        queued_since = time.monotonic()
        # Identity of the holder we are queued behind, and how many times
        # it has changed under us.  See the "Starvation" note in the
        # docstring for why a count of overtakes is the right bound.
        observed_pid: int | None = None
        handoffs = 0
        stopped_extending = False
        last_extension_log = time.monotonic()
        last_progress_report = queued_since
        notifier = _LockNotifier(self._lock_path) if _HAS_WATCHDOG else None
        # We are about to block: register wait intent so queue_depth /
        # peek_queue_depth observers see this waiter.  Best-effort — a
        # failure to register must never affect acquire semantics.
        intent = self._register_wait_intent()
        try:
            while True:
                # This iteration's extend decision and holder identity,
                # handed to the progress report so its verdict can never
                # disagree with what acquire actually did (#233).
                extended_now = False
                iteration_pid: int | None = None
                # Queue-aware: if the current holder is live and recently
                # progressing, extend the deadline -- but only while it is
                # the *same* holder.  Freshness alone cannot tell one long
                # hold from a chain of short ones, because a handoff
                # refreshes the mtime exactly as a live holder does.
                if progress_window is not None:
                    progressing, holder_pid = self._holder_progress(
                        progress_window
                    )
                    iteration_pid = holder_pid
                    if progressing:
                        # An unreadable identity is not evidence of a new
                        # holder; treating it as one would turn a flaky
                        # read into a starvation verdict.
                        if holder_pid is not None:
                            if (
                                observed_pid is not None
                                and holder_pid != observed_pid
                            ):
                                handoffs += 1
                            observed_pid = holder_pid
                        if handoffs <= _MAX_HOLDER_HANDOFFS:
                            deadline = time.monotonic() + timeout
                            extended_now = True
                            now = time.monotonic()
                            if (
                                now - last_extension_log
                                >= _EXTENSION_LOG_INTERVAL
                            ):
                                last_extension_log = now
                                _log.warning(
                                    "DeviceLock %s: still queued after %.0fs, "
                                    "deadline extended behind live holder "
                                    "pid=%s%s",
                                    self._device_host,
                                    now - queued_since,
                                    observed_pid,
                                    (
                                        f"; holder identity has changed "
                                        f"{handoffs} time(s) (handoff chain)"
                                        if handoffs
                                        else ""
                                    ),
                                )
                        elif not stopped_extending:
                            stopped_extending = True
                            _log.warning(
                                "DeviceLock %s: no longer extending the "
                                "deadline -- the holder changed %d times in "
                                "%.0fs (handoff chain, currently pid=%s). "
                                "Waiting out the remaining timeout; nobody "
                                "holds this device long enough to blame.",
                                self._device_host,
                                handoffs,
                                time.monotonic() - queued_since,
                                observed_pid,
                            )
                now = time.monotonic()
                if now - last_progress_report >= _PROGRESS_LOG_INTERVAL:
                    last_progress_report = now
                    self._report_wait(
                        elapsed=now - queued_since,
                        holder_pid=iteration_pid,
                        extended=extended_now,
                        stopped_extending=stopped_extending,
                        progress_window=progress_window,
                        on_wait=on_wait,
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                wait = min(0.1, remaining)
                if notifier is not None:
                    # Wake on fs-event OR after the poll interval (backstop
                    # for kernel-released flocks where release() never ran).
                    notifier.wait(wait)
                else:
                    time.sleep(wait)
                if self._try_acquire_once():
                    self._start_heartbeat()
                    return True
        finally:
            self._deregister_wait_intent(intent)
            if notifier is not None:
                notifier.stop()

    def acquire_or_raise(
        self,
        timeout: float | None = None,
        *,
        progress_window: float | None = 60.0,
        on_wait: Callable[[float, int | None, float | None, int | None], object]
        | None = None,
    ) -> None:
        """Acquire the lock or raise :class:`DeviceLockTimeout` with diagnostics.

        Thin wrapper around :meth:`acquire` that turns the bare ``False``
        return value into a structured exception:

        * holder PID, liveness, and lockfile age (the three signals that
          tell you whether you're queued behind a healthy holder or
          something is wrong)
        * a quick reachability probe against the device's REST API
          (``GET /v1/version``) so the message disambiguates "queued"
          from "device broken"

        ``acquire()``'s contract is unchanged — this method is purely
        additive.  *timeout* ``None`` resolves exactly as in
        :meth:`acquire` (``U64_DEVICE_LOCK_TIMEOUT``, else 30 s), and it is
        resolved here first, so a malformed value raises
        :class:`DeviceLockTimeoutConfigError` before the REST
        reachability probe -- the one device contact in this module --
        can run, and ``DeviceLockTimeout.timeout`` reports the budget
        that was actually served.  *on_wait* is passed through.

        :raises DeviceLockTimeout: when the underlying ``acquire`` returns
            ``False``.
        :raises DeviceLockTimeoutConfigError: see :meth:`acquire`.
        """
        timeout = resolve_lock_timeout(timeout, default=DEFAULT_ACQUIRE_TIMEOUT)
        if self.acquire(
            timeout=timeout, progress_window=progress_window, on_wait=on_wait
        ):
            return
        # Acquire failed — gather diagnostics before raising.
        info = self.read_info()
        holder_pid: int | None = None
        if isinstance(info, dict):
            raw = info.get("pid")
            if isinstance(raw, int):
                holder_pid = raw
        pid_alive: bool | None
        if holder_pid is None:
            pid_alive = None
        else:
            pid_alive = _pid_alive(holder_pid)
        # Lockfile age
        age: float | None
        try:
            st = os.stat(str(self._lock_path))
            age = max(0.0, time.time() - st.st_mtime)
        except OSError:
            age = None
        # Device REST reachability — fast probe, never let it dominate.
        reachable = self._probe_rest_reachable()
        raise DeviceLockTimeout(
            device_host=self._device_host,
            holder_pid=holder_pid,
            pid_alive=pid_alive,
            lockfile_age_seconds=age,
            device_reachable_rest=reachable,
            timeout=timeout,
            progress_window=progress_window,
        )

    def _report_wait(
        self,
        *,
        elapsed: float,
        holder_pid: int | None,
        extended: bool,
        stopped_extending: bool,
        progress_window: float | None,
        on_wait: Callable[[float, int | None, float | None, int | None], object]
        | None,
    ) -> None:
        """One progress report from a blocked :meth:`acquire` (issue #233).

        Filesystem-only: one ``read_info`` when the loop did not learn the
        holder's PID, one ``stat``, and the queue count.

        The verdict is taken from *extended* -- the loop's own decision on
        this iteration -- before the lockfile age is consulted at all, so
        ``STALE`` is reachable only when acquire is not extending.  Age is
        compared with *progress_window*, the threshold ``_holder_progress``
        extends on, never with some other number.
        """
        if holder_pid is None:
            info = self.read_info()
            if isinstance(info, dict) and isinstance(info.get("pid"), int):
                holder_pid = info["pid"]
        try:
            age: float | None = max(
                0.0, time.time() - os.stat(str(self._lock_path)).st_mtime
            )
        except OSError:
            age = None
        depth = self.queue_depth
        level = logging.WARNING
        if extended:
            level = logging.INFO
            state = "deadline extended behind a progressing holder"
        elif self._held_by_this_thread():
            state = (
                f"not extended: held by this thread, wait capped at the "
                f"{_SELF_HELD_WAIT_GRACE:.1f}s grace"
            )
        elif progress_window is None:
            state = "not extended: progress_window=None (hard timeout)"
        elif age is not None and age > progress_window:
            state = (
                f"not extended: lockfile older than "
                f"progress_window={progress_window:g}s -- STALE, holder may "
                f"be wedged"
            )
        elif stopped_extending:
            state = "not extended: handoff chain"
        else:
            state = "not extended: holder not progressing (dead or unreadable)"
        _log.log(
            level,
            "DeviceLock %s: still waiting after %.0fs; holder pid=%s, "
            "lockfile age=%s, queue depth=%s; %s",
            self._device_host,
            elapsed,
            holder_pid,
            "unknown" if age is None else f"{age:.0f}s",
            depth,
            state,
        )
        if on_wait is not None:
            on_wait(elapsed, holder_pid, age, depth)

    def _probe_rest_reachable(self) -> bool | None:
        """Best-effort ``GET /v1/version`` against the device.

        Returns ``True`` on any 2xx response, ``False`` on connection /
        timeout / HTTP error, ``None`` if a URL cannot be built (empty
        host, etc.).  Capped at a 3s budget so it never dominates the
        caller's flow.
        """
        host = (self._device_host or "").strip()
        if not host:
            return None
        try:
            url = f"http://{host}/v1/version"
        except Exception:
            return None
        try:
            with urllib.request.urlopen(url, timeout=3.0) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                return 200 <= int(status) < 300
        except (urllib.error.URLError, TimeoutError, OSError):
            return False
        except Exception:
            # Defensive: don't let a probe oddity hide the timeout.
            return False

    def _held_by_this_thread(self) -> bool:
        """Whether the flock we just failed to take is held by *this thread*.

        Scoped to the thread, not the process, and both halves of that
        matter:

        * Not the lockfile's ``pid`` field, because :meth:`release`
          leaves the lockfile behind on purpose -- a file naming this PID
          routinely outlives the hold that wrote it, so reading it would
          make every acquire/release/acquire cycle look self-held.
        * Not the process-wide count either.  Two worker *threads*
          sharing a device are concurrent users, and one waiting on the
          other is legitimate and terminates: the holding thread can
          still reach :meth:`release`.  A thread waiting on a lock it
          holds itself is the different case -- it cannot end its own
          wait, because the thread that would have to call
          :meth:`release` is the one blocked in ``acquire``.

        That is *not* the same as "unconditionally stuck", and this
        docstring used to say it was (issue #273).  Another thread
        holding a reference to the holder can release it mid-wait: a
        pattern supported within the grace (2.0 s,
        :data:`_SELF_HELD_WAIT_GRACE`) -- past it :meth:`acquire` has
        logged a WARNING and the capped timeout returns ``False`` --
        pinned by
        ``test_device_lock.py::TestBlockingTimeout::test_acquire_succeeds_after_release``
        and by ``test_device_lock_self_deadlock.py::
        TestSelfHeldDoesNotExtendDeadline::
        test_helper_thread_can_still_rescue_a_self_held_wait``.

        So the predicate means "this wait cannot resolve itself", and the
        two things :meth:`acquire` does with it are both bounds rather
        than refusals: it declines to treat the hold as progress, and it
        caps the wait at :data:`_SELF_HELD_WAIT_GRACE`.  Anyone tempted
        to turn it into an immediate failure should read those two tests
        first.
        """
        key = str(self._lock_path)
        me = threading.get_ident()
        with _PROCESS_HELD_GUARD:
            return me in _PROCESS_HELD_THREADS.get(key, ())

    def _holder_is_progressing(self, progress_window: float) -> bool:
        """Whether the holder looks alive and recently active.

        Thin boolean wrapper over :meth:`_holder_progress`, kept because
        callers and tests use this form.
        """
        return self._holder_progress(progress_window)[0]

    def _holder_progress(
        self, progress_window: float
    ) -> tuple[bool, int | None]:
        """``(progressing, holder_pid)`` for the current lockfile holder.

        The PID half is what lets :meth:`acquire` tell one long holder
        from a chain of short ones; freshness alone cannot, because a
        handoff refreshes the mtime just as a live holder does.

        ``holder_pid`` is ``None`` when the record could not be read or
        names no PID -- which is *not* the same as "a different holder",
        and callers must not treat it as one.

        True iff the lockfile holder is alive AND mtime is recent.

        "Alive" uses the same PID-liveness check as :meth:`cleanup_stale`.
        "Recent" means lockfile mtime is within *progress_window* seconds.
        Returns False on any IO/JSON error or missing pid (those are
        treated as stuck so they count against *timeout*), and False for
        a lock held by this same thread -- see the comment below.
        """
        # A lock held by this very thread is the one case where the
        # freshness signal is worthless: our own heartbeat bumps the
        # mtime and our own PID is alive by definition, so the holder
        # looks maximally healthy while the only thread that could
        # release it is the one blocked here.  Left as "progressing",
        # the deadline resets on every poll and *timeout is unreachable*
        # -- a permanent hang indistinguishable from a healthy queue.
        # Refusing to extend makes the wait bounded again.  It does not
        # forbid the wait: another thread holding a reference to the
        # holder can still release it, a tested pattern supported within
        # the grace (2.0 s) -- acquire() caps the timeout there and logs a
        # WARNING when it does.  A hold owned by a *different* thread is a
        # normal queue and still extends the deadline.
        if self._held_by_this_thread():
            return False, None
        try:
            st = os.stat(str(self._lock_path))
        except OSError:
            return False, None
        if (time.time() - st.st_mtime) > progress_window:
            return False, None
        try:
            data = json.loads(self._lock_path.read_text())
        except (OSError, json.JSONDecodeError, ValueError):
            return False, None
        # Valid JSON that is not an object -- "null", "[]", "42" -- parses
        # fine and then raises AttributeError on .get, which is not in the
        # guard above and would escape a routine acquire() (issue #163).
        if not isinstance(data, dict):
            return False, None
        pid = data.get("pid")
        if not isinstance(pid, int):
            return False, None
        return _pid_alive(pid), pid

    def _try_acquire_once(self) -> bool:
        """Single non-blocking acquire attempt with inode verification.

        Retries once internally in case ``cleanup_stale()`` deletes the
        file between ``open()`` and ``flock()``.
        """
        for _attempt in range(2):
            try:
                fd = os.open(
                    str(self._lock_path),
                    os.O_CREAT | os.O_RDWR,
                    0o600,
                )
            except OSError:
                return False
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return False
            # Claim our identity in the file *immediately*.  The flock
            # is already ours, so from here on any unlocked reader --
            # foreign_holder, _holder_is_progressing -- is entitled to
            # believe whatever the body says.  Writing it after the
            # inode recheck left the previous holder's PID in place for
            # the length of two stat() calls, and readers in that window
            # named a process that had released the device some time
            # ago: a confident wrong answer rather than a missing one
            # (issue #165).
            self._fd = fd
            self._write_metadata()
            # Verify our fd still points to the file on disk.
            try:
                fd_stat = os.fstat(fd)
                path_stat = os.stat(str(self._lock_path))
                if (
                    fd_stat.st_ino == path_stat.st_ino
                    and fd_stat.st_dev == path_stat.st_dev
                ):
                    self._register_process_hold()
                    return True
            except OSError:
                pass
            # Inode mismatch or path gone — lock is on a dead inode.
            # The metadata we just wrote went to that dead inode, which
            # is about to be unreachable, so there is nothing to undo
            # beyond dropping our reference to it.
            self._fd = None
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        return False

    def release(self) -> None:
        """Release the lock (best-effort).

        The lockfile is intentionally **not** deleted.  Deleting it would
        race with another process that has already opened the same path
        and is about to ``flock()`` it — the delete would destroy the
        new holder's lock (flocks are per-inode, and re-creating the
        file yields a new inode).  Leftover lockfiles are tiny, live on
        tmpfs, and are harmlessly reused by the next ``acquire()``.

        Bumps the lockfile's mtime as a cooperative wake-up signal for
        watchdog-based notifiers in queued acquirers (best-effort).

        A nested holder (see ``allow_nested``) only drops its reference —
        the flock stays with the outermost holder until that one
        releases.  Release callbacks
        (:func:`register_release_callback`) fire only on that outermost
        release, while the flock is still held, so the device is still
        exclusively ours while they run.

        A holder that joined a lock shell's hold (#661) owns no flock, so
        it never unlocks, rewrites, touches or unlinks the lockfile.  The
        last joined release in this process runs the release callbacks
        (this process's ``/Temp`` drain) first, because the shell's own
        release runs in another process and cannot see this process's
        ledger; they run only while the shell's claim still verifies (a
        shell that has gone would make the drain run unlocked, so it is
        skipped with a WARNING).  Then it drops ``<lockfile>.join``.
        """
        if self._shell_joined:
            self._shell_joined = False
            self._release_shell_join()
            return
        if self._nested:
            self._nested = False
            self._drop_process_hold()
            return
        if self._fd is None:
            return
        # Hand the device on clean: release callbacks run while the flock
        # is still held, so anything they do to the device is still
        # exclusive.  Never raises (see _run_release_callbacks).
        _run_release_callbacks(self._device_host)
        fd = self._fd
        self._fd = None
        # The flock is going away, so the process no longer holds the
        # device even if a nested holder outlived its parent.
        self._drop_process_hold(purge=True)
        # Stop the heartbeat before the mtime bump and the fd close so
        # the thread doesn't race with them.  (The lockfile is
        # deliberately NOT unlinked here — see the docstring above.  An
        # earlier version of this comment said "before unlinking",
        # which sent two sessions hunting a leak that does not exist:
        # a lockfile holding a dead PID is the normal post-run state.)
        self._stop_heartbeat()
        # Cooperative wake-up: bump mtime BEFORE releasing the flock so
        # the fs-event is observed by waiters that immediately retry.
        try:
            os.utime(str(self._lock_path))
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    # -- Process-hold registry (issue #136) --

    def _register_process_hold(self) -> None:
        """Record that this process owns the flock for this lockfile.

        Also advances the device's acquire epoch (:func:`acquire_epoch`):
        this is reached only when the flock itself was taken, never by a
        nested join, so every call is the queue handing the device over.
        """
        key = str(self._lock_path)
        self._owner_thread = threading.get_ident()
        with _PROCESS_HELD_GUARD:
            _ACQUIRE_EPOCHS[self._device_id] = (
                _ACQUIRE_EPOCHS.get(self._device_id, 0) + 1
            )
            _PROCESS_HELD[key] = _PROCESS_HELD.get(key, 0) + 1
            _PROCESS_HELD_THREADS.setdefault(key, []).append(
                self._owner_thread
            )

    def _join_process_hold(self) -> bool:
        """Join an existing in-process hold; ``True`` if there was one."""
        key = str(self._lock_path)
        with _PROCESS_HELD_GUARD:
            count = _PROCESS_HELD.get(key, 0)
            if count <= 0:
                return False
            _PROCESS_HELD[key] = count + 1
        self._nested = True
        _log.debug(
            "DeviceLock %s already held by this process (pid=%d) — nested acquire",
            self._device_host,
            os.getpid(),
        )
        return True

    def _claim_verifies(self) -> bool:
        """Whether a lock shell holds this device for this process, right now.

        ``False`` for every failure.  A claim that is set but does not
        verify is logged at WARNING once per process and device, naming why,
        so a child that falls back to queueing behind its own parent is not
        silent (#661).  Never raises.
        """
        env_pid = os.environ.get("C64U_LOCK_PID")
        mismatch = False
        try:
            if lock_shell_holds(self._device_host):
                return True
            mismatch = True
            why = (
                f"C64U_LOCK_HOST={os.environ.get('C64U_LOCK_HOST')!r} names another "
                f"device than {self._device_host!r}"
            )
        except LockShellClaimError as exc:
            why = str(exc)
        except Exception as exc:  # noqa: BLE001 - an unverifiable claim is no claim
            why = f"the claim could not be checked ({type(exc).__name__}: {exc})"
        if env_pid:
            with _PROCESS_HELD_GUARD:
                first = self._device_key not in _SHELL_CLAIM_WARNED
                _SHELL_CLAIM_WARNED.add(self._device_key)
            if first:
                # A shell bound to another device is normal, not a fault.
                _emit = _log.info if mismatch else _log.warning
                _emit(
                    "DeviceLock %s: C64U_LOCK_PID=%s is set but its claim does not "
                    "verify, so this process queues for the lock instead of joining "
                    "the shell's hold: %s",
                    self._device_host, env_pid, why,
                )
        return False

    def _join_lock_shell(self, timeout: float, on_wait: object = None) -> bool:
        """Join the hold of a verified ancestor lock shell; ``True`` if joined (#661).

        Verified, never trusted (:meth:`_claim_verifies`), before and after
        the wait for ``<lockfile>.join``, the flock that serialises joiners
        (processes join one at a time; *timeout* bounds that wait, with the
        acquire's progress lines and *on_wait*).  Only the default lock
        directory is consulted by the claim check, so a lock with its own
        ``lock_dir`` never joins.

        A first join in this process is treated as a handover for the
        ``/Temp`` hygiene: it advances the acquire epoch, so the ledger
        sweeps before its next attachment, exactly as after consecutive real
        holders.  With joiners serialised, no other joiner has an upload in
        flight while this one sweeps.  Joins are not in the ``_PROCESS_HELD``
        registry: see :data:`_SHELL_JOINS`.
        """
        if self._lock_path != device_lock_path(self._device_host):
            return False
        if not self._claim_verifies():
            return False
        key = str(self._lock_path)
        deadline = time.monotonic() + timeout
        mutex = _shell_join_mutex(key)
        if not mutex.acquire(timeout=max(0.0, timeout)):
            return self._join_turn_timed_out()
        try:
            with _PROCESS_HELD_GUARD:
                count = _SHELL_JOINS.get(key)
            if count is None:
                fd = self._take_join_flock(deadline, on_wait)
                if fd is None:
                    return self._join_turn_timed_out()
                if not self._claim_verifies():
                    os.close(fd)
                    return False
                with _PROCESS_HELD_GUARD:
                    _SHELL_JOIN_FDS[key] = fd
                    _SHELL_JOINS[key] = 1
                    _ACQUIRE_EPOCHS[self._device_id] = _ACQUIRE_EPOCHS.get(self._device_id, 0) + 1
            else:
                with _PROCESS_HELD_GUARD:
                    _SHELL_JOINS[key] = count + 1
        finally:
            mutex.release()
        self._shell_joined = True
        _log.info(
            "DeviceLock %s: joined the hold of lock shell pid=%s (this pid=%d)",
            self._device_host, os.environ.get("C64U_LOCK_PID"), os.getpid(),
        )
        return True

    def _join_turn_timed_out(self) -> bool:
        """The wait for the join turn ran out; always ``False``.

        If the shell's claim still verifies, a sibling holds the turn: set
        ``_join_turn_busy`` so :meth:`acquire` fails instead of queueing
        behind the shell, and say so.  If it no longer verifies, the normal
        queue is right (as for any caller without a shell).
        """
        if self._claim_verifies():
            self._join_turn_busy = True
            _log.warning(
                "DeviceLock %s: timed out waiting for another process under the same "
                "lock shell (a sibling, or this process's own joined parent) to "
                "finish its turn on the shell's hold (pid=%s holds the device and "
                "this process is its descendant); not queueing behind the shell, "
                "which would wait for the whole shell run",
                self._device_host, os.environ.get("C64U_LOCK_PID"),
            )
        return False

    def _take_join_flock(self, deadline: float, on_wait: object) -> int | None:
        """Take ``<lockfile>.join`` exclusively; the fd, or ``None`` on timeout."""
        path = Path(str(self._lock_path) + ".join")
        try:
            fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return None
        started = time.monotonic()
        last_report = started
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return_fd, fd = fd, -1
                    return return_fd
                except OSError:
                    pass
                now = time.monotonic()
                if now >= deadline:
                    return None
                if now - last_report >= _PROGRESS_LOG_INTERVAL:
                    last_report = now
                    _log.info(
                        "DeviceLock %s: still waiting for another process to finish "
                        "using the lock shell's hold (%.0fs)",
                        self._device_host, now - started,
                    )
                    if callable(on_wait):
                        on_wait(now - started, None, None, None)
                time.sleep(min(0.1, max(0.0, deadline - now)))
        finally:
            if fd >= 0:
                os.close(fd)

    def _release_shell_join(self) -> None:
        """Drop this instance's join; the last one in the process drains and lets go of ``.join``."""
        key = str(self._lock_path)
        with _shell_join_mutex(key):
            with _PROCESS_HELD_GUARD:
                count = _SHELL_JOINS.get(key, 0) - 1
                if count > 0:
                    _SHELL_JOINS[key] = count
                    return
                if key not in _SHELL_JOINS:
                    return
                _SHELL_JOINS[key] = 0  # still answers "joined" while it drains
            try:
                unreadable = False
                try:
                    still_held = lock_shell_holds(self._device_host)
                except LockShellAncestryUnreadable:
                    still_held, unreadable = False, True
                except Exception:  # noqa: BLE001
                    still_held = False
                if still_held:
                    _run_release_callbacks(self._device_host)
                else:
                    _log.warning(
                        "DeviceLock %s: %s; this process's /Temp release drain "
                        "was skipped (it would run unlocked)",
                        self._device_host,
                        "this process's ancestry could not be read (ps failed), so "
                        "the lock shell's hold could not be confirmed"
                        if unreadable
                        else "the lock shell no longer holds the lock",
                    )
            finally:
                with _PROCESS_HELD_GUARD:
                    _SHELL_JOINS.pop(key, None)
                    fd = _SHELL_JOIN_FDS.pop(key, None)
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def _drop_process_hold(self, *, purge: bool = False) -> None:
        """Drop this instance's reference in the process-hold registry."""
        key = str(self._lock_path)
        with _PROCESS_HELD_GUARD:
            owners = _PROCESS_HELD_THREADS.get(key)
            if owners and self._owner_thread in owners:
                owners.remove(self._owner_thread)
            if purge:
                _PROCESS_HELD.pop(key, None)
                _PROCESS_HELD_THREADS.pop(key, None)
                return
            if owners is not None and not owners:
                _PROCESS_HELD_THREADS.pop(key, None)
            count = _PROCESS_HELD.get(key, 0) - 1
            if count > 0:
                _PROCESS_HELD[key] = count
            else:
                _PROCESS_HELD.pop(key, None)

    @classmethod
    def held_by_this_process(
        cls, device_host: str, lock_dir: Path | None = None
    ) -> bool:
        """Whether *this OS process* currently holds *device_host*'s lock.

        Answers from the in-process registry, so it costs a dict lookup:
        no filesystem access, no network.  Any ``DeviceLock`` instance
        that acquired successfully and hasn't released registers here,
        which makes this the check destructive-operation callers use to
        decide whether they are a good citizen or a squatter.
        """
        d = lock_dir or _default_lock_dir(create=False)
        key = str(d / f"device-{_device_lock_key(device_host)}.lock")
        with _PROCESS_HELD_GUARD:
            if _PROCESS_HELD.get(key, 0) > 0:
                return True
            joined = key in _SHELL_JOINS
        # A joined lock shell hold (#661) is never answered from memory: the
        # shell may have let go since.  A real flock hold above wins.
        return joined and _lock_shell_covers(device_host)

    @classmethod
    def foreign_holder(
        cls, device_host: str, lock_dir: Path | None = None
    ) -> dict | None:
        """Return metadata for *another live process* holding this device.

        **This is the "who holds it right now?" query.**  It is the one
        to build a wrapper on; :meth:`read_info` is not (see its
        docstring).  :func:`device_lock_holder` is the module-level
        alias, for callers that would rather not import the class.

        ``None`` when the device is unlocked, when the only holder is
        this process, or when the lock state can't be read.  Never
        blocks and never touches the network.

        Liveness is decided by the flock itself, not by the lockfile
        contents: ``release()`` deliberately leaves the lockfile behind,
        so trusting the metadata alone would report a holder long after
        the run finished.  We probe with a *shared*, non-blocking flock —
        if it fails, someone holds the exclusive lock right now.  The
        probe is released immediately and never blocks a real acquirer
        (a waiter that collides just retries on its next 100 ms poll).
        """
        d = lock_dir or _default_lock_dir(create=False)
        path = d / f"device-{_device_lock_key(device_host)}.lock"
        return _foreign_holder_at(path, device_host)

    def read_info(self) -> dict | None:
        """Read metadata from the lockfile without acquiring the lock.

        .. warning::

           **This names whoever held the lock LAST, not whoever holds it
           now.**  :meth:`release` deliberately does not unlink the
           lockfile (unlinking would race a process that has already
           opened the path and is about to ``flock`` it — flocks are
           per-inode), so **a lockfile naming a dead PID is the normal
           state after any completed run**, not a stale or wedged
           holder.  Nothing here consults the flock.

           A wrapper built on this method therefore announces a finished
           run's PID as the current holder — the same class of
           confidently wrong answer the lock exists to prevent, and a
           mistake two independent lanes made before issue #194 was
           filed.  For "is anyone holding this right now?" use
           :meth:`foreign_holder` / :func:`device_lock_holder`, which
           decide by probing the flock.

        Returns the parsed JSON dict, or ``None`` if the file doesn't
        exist or can't be read.  This is for diagnostics only.
        """
        try:
            data = self._lock_path.read_text()
            parsed = json.loads(data)
        except (OSError, json.JSONDecodeError, ValueError):
            return None
        # Only an object is metadata.  Returning a bare list or int here
        # would push the AttributeError into every caller instead
        # (issue #163).
        return parsed if isinstance(parsed, dict) else None

    # -- Queue-depth introspection (issue #130) --

    @property
    def queue_depth(self) -> int | None:
        """Number of live waiters currently queued for this device.

        Lazily computed on each access from the ``<lockfile>.queue/``
        intent directory.  Entries whose recorded PID is dead are
        treated as stale, excluded, and garbage-collected.  Returns
        ``0`` when nobody is waiting (including when the sidecar
        directory doesn't exist yet) and ``None`` when the queue is
        unobservable (sidecar path unreadable or not a directory).

        Read-only: never touches the flock, never blocks.  Note that
        the count reflects *waiters*, not the holder — a held lock with
        no queue reads ``0``.  If this instance is itself blocked in
        :meth:`acquire` (e.g. observed from another thread), its own
        intent entry is included.
        """
        return self._count_live_waiters(self._queue_dir_path)

    @classmethod
    def peek_queue_depth(
        cls, device_host: str, lock_dir: Path | None = None
    ) -> int | None:
        """Pre-acquire peek at the wait-queue depth for *device_host*.

        Classmethod so callers (e.g. a CI bot deciding whether to queue
        or yield) can probe without constructing a lock or holding
        anything.  Same semantics as :attr:`queue_depth`: live waiters
        only, ``0`` for an empty/absent queue, ``None`` when
        unobservable.
        """
        d = lock_dir or _default_lock_dir()
        device_id = _device_lock_key(device_host)
        queue_dir = Path(str(d / f"device-{device_id}.lock") + ".queue")
        return cls._count_live_waiters(queue_dir)

    @staticmethod
    def _count_live_waiters(queue_dir: Path) -> int | None:
        """Count live-PID intent files in *queue_dir*, pruning stale ones.

        Stale-entry hygiene mirrors :meth:`cleanup_stale`: an entry
        whose PID (parsed from the filename, falling back to the JSON
        body) is dead or unparseable is unlinked best-effort and not
        counted, so crashed waiters don't inflate the count forever.
        """
        try:
            entries = list(queue_dir.iterdir())
        except FileNotFoundError:
            return 0
        except OSError:
            # Exists but unreadable / not a directory — unobservable.
            return None
        count = 0
        for entry in entries:
            pid: int | None = None
            m = _WAITER_NAME_RE.match(entry.name)
            if m:
                pid = int(m.group(1))
            else:
                # Foreign filename — try the JSON body before giving up.
                try:
                    data = json.loads(entry.read_text())
                    raw = data.get("pid")
                    if isinstance(raw, int):
                        pid = raw
                except (OSError, json.JSONDecodeError, ValueError):
                    pid = None
            if pid is not None and _pid_alive(pid):
                count += 1
                continue
            # Stale (dead PID) or unparseable — prune best-effort.
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                pass
        return count

    def _register_wait_intent(self) -> Path | None:
        """Create this waiter's intent file; return its path or ``None``.

        Best-effort: any failure returns ``None`` and the caller
        proceeds without queue visibility (acquire semantics are never
        affected).
        """
        try:
            self._queue_dir_path.mkdir(parents=True, exist_ok=True)
            name = f"waiter-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
            path = self._queue_dir_path / name
            meta = {
                "pid": os.getpid(),
                "ts": time.time(),
                "device_host": self._device_host,
            }
            path.write_text(json.dumps(meta))
            return path
        except OSError:
            return None

    @staticmethod
    def _deregister_wait_intent(path: Path | None) -> None:
        """Remove this waiter's intent file (best-effort, ``None``-safe)."""
        if path is None:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    @classmethod
    def cleanup_stale(cls, lock_dir: Path | None = None) -> int:
        """Remove every ``device-*.lock`` in *lock_dir* that nobody holds.

        The rule is **not** "whose holding PID is dead", which is what
        this docstring used to claim.  The recorded PID is read but not
        acted on: a file whose PID is alive is unlinked just the same,
        because being unheld is what makes it removable.  Nor is the
        sweep scoped to this instance's device -- it globs
        ``device-*.lock``, so acquiring one device clears every other
        device's unheld lockfile in the machine-global lock dir.

        Safety comes from the flock, not from the PID: a file is only
        unlinked after this call takes ``LOCK_EX|LOCK_NB`` on it, which
        proves nobody holds the device.  A racing acquirer that opened
        the inode before the unlink and flocks it after is caught by the
        ``st_ino``/``st_dev`` recheck in :meth:`_try_acquire_once`,
        which sees the mismatch and retries.  This is why the sweep is
        safe in a way a manual ``rm`` is not -- a shell has no way to
        prove nobody holds the lock, and unlinking the path while
        another process is blocked on the inode leaves the next acquirer
        locking a *new* inode that excludes nobody.

        Consequence worth knowing: because unheld lockfiles are swept by
        unrelated acquires, and because the record is a single
        last-writer-wins slot, the JSON body is **live status only**.  It
        cannot answer "which lane held this device an hour ago"; there
        is no durable record of a hold anywhere in this package.

        Returns the number of lockfiles removed.
        """
        d = lock_dir or _default_lock_dir()
        removed = 0
        try:
            entries = list(d.glob("device-*.lock"))
        except OSError:
            return 0
        for path in entries:
            try:
                fd = os.open(str(path), os.O_RDWR)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                # Someone holds it — not stale
                os.close(fd)
                continue
            # We hold the flock, which is the whole justification for
            # unlinking: nobody can be using this device.  The recorded
            # PID is read only to log what we are sweeping — alive or
            # dead, the file goes, because an unheld lockfile is debris
            # either way.
            try:
                raw = os.read(fd, 4096)
                data = json.loads(raw) if raw else {}
                pid = data.get("pid") if isinstance(data, dict) else None
                if pid is not None and _pid_alive(pid):
                    _log.debug(
                        "cleanup_stale: %s names live pid %s but is unheld; "
                        "removing (the process released without cleaning up)",
                        path.name,
                        pid,
                    )
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
            except (json.JSONDecodeError, ValueError, OSError):
                # Corrupt metadata — remove while we hold the lock
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(fd)
        return removed

    # -- Context manager --

    def __enter__(self) -> DeviceLock:
        if not self.acquire():
            raise RuntimeError(
                f"Could not acquire lock for device {self._device_host!r}"
            )
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()

    # -- Internal --

    def _write_metadata(self) -> None:
        """Write the metadata record to the lockfile, in place.

        Padded to :data:`_LOCK_RECORD_SIZE` and written at offset 0 with
        no truncation, because the flock excludes other *writers* and
        nothing at all excludes readers: ``read_info`` and
        ``_holder_is_progressing`` both read unlocked, and
        ``_holder_is_progressing`` has to, since it reads while the
        holder holds ``LOCK_EX``.

        The previous form was ``lseek`` + ``ftruncate(0)`` + ``write``,
        which left the file zero bytes between the second and third
        call.  A reader landing there degraded quietly -- ``read_info``
        returned ``None``, and ``acquire_or_raise`` then reported "no
        holder metadata found; acquire still failed (race?)" instead of
        naming the holder.  Rewriting a fixed-length record in place
        removes the window rather than narrowing it: the bytes on disk
        are always one complete record.

        ``json.loads`` ignores the trailing padding, so readers are
        unchanged.  Not write-to-temp-and-rename: the lockfile's
        identity *is* the flock inode, and a rename would orphan the
        holder's flock on the old inode while the next acquirer locks
        the new one -- two simultaneous holders, the hazard
        :meth:`release` documents.
        """
        if self._fd is None:
            return
        meta = {
            "pid": os.getpid(),
            "ts": time.time(),
            "device_host": self._device_host,
            # The folded key (#519): with an alias map, the spelling a
            # holder used and the device it locked are different facts.
            "device_key": self._device_key,
        }
        data = json.dumps(meta).encode()
        try:
            if len(data) > _LOCK_RECORD_SIZE:
                # Should not happen: the record is three small fields.
                # Truncate-and-write rather than silently cutting the
                # record short -- correctness over atomicity, loudly.
                # Readers capped at 4096 bytes will fail to parse this
                # and degrade to "no metadata", which is honest.
                _log.error(
                    "DeviceLock metadata for %s is %d bytes, over the %d-byte "
                    "record; falling back to a truncating write, which is "
                    "briefly observable as empty",
                    self._device_host,
                    len(data),
                    _LOCK_RECORD_SIZE,
                )
                os.lseek(self._fd, 0, os.SEEK_SET)
                os.ftruncate(self._fd, 0)
                os.write(self._fd, data)
                return
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, data.ljust(_LOCK_RECORD_SIZE))
        except OSError:
            pass

    # -- Heartbeat --

    def _start_heartbeat(self) -> None:
        """Start a daemon thread that periodically bumps the lockfile mtime.

        The heartbeat keeps the lockfile mtime fresh so queue-aware waiters
        (``progress_window``) see this holder as "progressing" instead of
        falling back to the hard-timeout deadline.  Only the mtime is
        touched — the JSON metadata is preserved.

        Idempotent: a no-op if a heartbeat thread is already running, or
        if the interval is disabled (``None``, ``0``, or negative).
        """
        interval = self._heartbeat_interval
        if interval is None or interval <= 0:
            return
        if self._heartbeat_thread is not None and self._heartbeat_thread.is_alive():
            return
        self._heartbeat_healthy = True
        stop = threading.Event()
        thread = threading.Thread(
            target=self._heartbeat_loop,
            args=(stop, interval),
            name=f"DeviceLock-heartbeat-{self._device_id}",
            daemon=True,
        )
        self._heartbeat_stop = stop
        self._heartbeat_thread = thread
        thread.start()

    def _stop_heartbeat(self) -> None:
        """Signal the heartbeat thread to exit and join briefly.

        Safe to call when no heartbeat is running.
        """
        stop = self._heartbeat_stop
        thread = self._heartbeat_thread
        self._heartbeat_stop = None
        self._heartbeat_thread = None
        if stop is not None:
            stop.set()
        if thread is not None and thread is not threading.current_thread():
            # Brief join — the loop wakes on the Event every interval.
            thread.join(timeout=2.0)

    def _heartbeat_loop(
        self, stop: threading.Event, interval: float
    ) -> None:
        """Thread body: bump mtime every *interval* seconds until *stop*.

        The mtime bump is the **only** liveness signal a waiter has:
        ``_holder_is_progressing`` reads it, and
        ``DeviceLockTimeout._build_message`` turns its absence into
        "holder may be wedged".  So a heartbeat that dies takes a
        perfectly healthy holder and has every other lane told it is
        stuck -- a diagnosis that is confident, specific and wrong, and
        invisible to the holder itself.

        This used to ``return`` on the first ``OSError``, unlogged, with
        nothing to restart it (``_start_heartbeat`` is only reached from
        ``acquire``).  A single tmpfs hiccup or fd-pressure moment was
        therefore permanent.  Transient errors are now logged and
        retried; only ``_HEARTBEAT_MAX_CONSECUTIVE_FAILURES`` in a row
        give up, loudly, because retrying forever against a genuinely
        broken path is its own bug (issue #160).

        ``FileNotFoundError`` still stops immediately and quietly: the
        lockfile being gone is the documented steady state after a
        release, not a hiccup.

        Never propagates: a misbehaving heartbeat must not crash the
        holder.
        """
        path = str(self._lock_path)
        failures = 0
        while not stop.is_set():
            # Wait first so the very first bump (from _write_metadata)
            # isn't immediately overwritten; this also makes tests that
            # disable the heartbeat predictable.
            if stop.wait(interval):
                return
            try:
                os.utime(path, None)
            except FileNotFoundError:
                return
            except OSError as exc:
                failures += 1
                _log.warning(
                    "DeviceLock heartbeat for %s failed to bump %s "
                    "(%d consecutive): %s",
                    self._device_host,
                    path,
                    failures,
                    exc,
                )
                if failures >= _HEARTBEAT_MAX_CONSECUTIVE_FAILURES:
                    self._heartbeat_healthy = False
                    _log.error(
                        "DeviceLock heartbeat for %s giving up after %d "
                        "consecutive failures; this holder's mtime will now "
                        "freeze and waiters will report it as wedged even "
                        "though it is alive",
                        self._device_host,
                        failures,
                    )
                    return
                continue
            except Exception:  # pragma: no cover - defensive
                self._heartbeat_healthy = False
                return
            if failures:
                _log.info(
                    "DeviceLock heartbeat for %s recovered after %d "
                    "consecutive failure(s)",
                    self._device_host,
                    failures,
                )
                failures = 0


def require_device_lock() -> bool:
    """Whether ``U64_REQUIRE_DEVICE_LOCK`` asks for hard enforcement.

    Read at call time (not import time) so tests and long-lived
    processes can flip it.  Accepts ``1`` / ``true`` / ``yes`` / ``on``,
    case-insensitive.
    """
    raw = os.environ.get(REQUIRE_DEVICE_LOCK_ENV, "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _lock_shell_covers(device_host: str) -> bool:
    """Whether a verified lock shell holds *device_host* for this process (#590).

    Fails toward the notice: a claim that does not verify
    (:class:`LockShellClaimError`) and any other error while checking it
    both answer ``False``, so only a claim that checks out silences the
    unlocked-client warning or the destructive-call check. Reads the
    default lock dir: :func:`lock_shell_holds` takes no ``lock_dir``, so a
    caller's ``lock_dir`` does not reach it.
    """
    try:
        return lock_shell_holds(device_host)
    except Exception:
        return False


def _holder_is_claimed_shell(holder: dict) -> bool:
    """Whether *holder* (a lockfile's live holder) is the PID in ``C64U_LOCK_PID``.

    Ties the holder being excused to the shell whose claim
    :func:`_lock_shell_covers` verifies, which reads the *default* lock dir:
    a different process holding the lock in a caller's own ``lock_dir`` is
    not excused by it.

    This is a pre-filter, not a verdict, and must never be used alone: it
    compares integers, so ``int()`` accepts spellings such as ``'+42'``,
    ``'042'`` and ``' 42 '`` as PID 42. It is safe only because every caller
    ANDs it with :func:`_lock_shell_covers`, whose :func:`lock_shell_holds`
    compares the exact strings and checks ancestry. A missing PID, or one
    that ``int()`` cannot parse, on either side is not the shell.
    """
    try:
        shell = int((os.environ.get("C64U_LOCK_PID") or "").strip())
        return int(holder.get("pid")) == shell
    except (TypeError, ValueError):
        return False


def advisory_lock_check(
    device_host: str,
    operation: str,
    *,
    lock_dir: Path | None = None,
    logger: logging.Logger | None = None,
) -> None:
    """Warn (or raise) before *operation* mutates an unlocked device.

    Called by the client layers at destructive-call time.  Three
    outcomes, in order of how much noise they make:

    * this process holds the device lock, or a verified lock shell holds
      it for this process (:func:`lock_shell_holds`) → silent, the
      contract is met.  Only the holder that *is* the shell is excused,
      and the claim is read from the default lock dir, so a different
      process holding the lock in *lock_dir* still counts as a collision.
      A claim that does not verify, or any error checking it, does not
      count and falls through to the outcomes below;
    * nobody else holds it → a DEBUG line, nothing more.  This is the
      single-user case and it must stay quiet;
    * another live process holds it → a WARNING naming the holder PID,
      or :class:`DeviceLockContentionError` when
      ``U64_REQUIRE_DEVICE_LOCK=1``.

    The check is filesystem-only (one ``open`` + one non-blocking
    ``flock`` + one small read) and swallows its own errors: an advisory
    check must never be the reason a device call fails.

    :param operation: short description used in the message, e.g.
        ``"PUT /v1/machine:reboot"``.
    """
    log = logger or _log
    try:
        if DeviceLock.held_by_this_process(device_host, lock_dir=lock_dir):
            return
        holder = DeviceLock.foreign_holder(device_host, lock_dir=lock_dir)
    except Exception:  # pragma: no cover - defensive
        return
    if holder is None:
        log.debug(
            "%s on %s: no device lock held (no other holder either)",
            operation,
            device_host,
        )
        return
    if _holder_is_claimed_shell(holder) and _lock_shell_covers(device_host):
        return  # the holder is this process's own verified lock shell (#590)

    holder_pid = holder.get("pid")
    message = (
        f"{operation} on {device_host} without holding the device lock — "
        f"PID {holder_pid if holder_pid is not None else '?'} holds it right "
        f"now.  Destructive calls against a device another job has locked are "
        f"how measurements get silently discarded (issue #136).  Acquire the "
        f"lock first: DeviceLock({device_host!r}).acquire_or_raise(...)."
    )
    if require_device_lock():
        raise DeviceLockContentionError(
            message + f"  ({REQUIRE_DEVICE_LOCK_ENV}=1 turns this warning into an error.)",
            device_host=device_host,
            holder_pid=holder_pid if isinstance(holder_pid, int) else None,
        )
    key = (device_host, holder_pid if isinstance(holder_pid, int) else None)
    with _PROCESS_HELD_GUARD:
        already_warned = key in _WARNED_HOLDERS
        _WARNED_HOLDERS.add(key)
    if already_warned:
        log.debug("%s (repeat, warned once already)", message)
        return
    log.warning(
        "%s  Set %s=1 to make this an error.", message, REQUIRE_DEVICE_LOCK_ENV
    )


def device_lock_path(device_host: str, lock_dir: Path | None = None) -> Path:
    """Path of the lockfile that guards *device_host*.

    Pure path arithmetic: nothing is opened, created, or read, and the
    lock directory is **not** created as a side effect of asking.  The
    file need not exist — a device nobody has ever locked has no
    lockfile.

    Exposed so an error message, a wrapper script, or a human can name
    the exact file rather than reverse-engineering the sanitizing rule.
    """
    d = lock_dir or _default_lock_dir(create=False)
    return d / f"device-{_device_lock_key(device_host)}.lock"


def device_lock_holder(
    device_host: str, lock_dir: Path | None = None
) -> dict | None:
    """Who holds *device_host*'s lock **right now**, if anyone else does.

    The cheap public "is somebody else on this device?" query: one
    ``open``, one non-blocking shared ``flock``, one small read.  No
    network traffic, no blocking, and no interference with a real
    acquirer (a waiter that collides with the probe just retries on its
    next 100 ms poll).

    Returns the holder's metadata dict (``pid``, ``ts``,
    ``device_host``) or ``None`` when nobody holds it, when the only
    holder is *this* process, or when the state can't be read.  Use
    :meth:`DeviceLock.held_by_this_process` for the "is it us?" half.

    Module-level alias for :meth:`DeviceLock.foreign_holder`, so a
    runner that does not otherwise use this package can do::

        from c64_test_harness import device_lock_holder
        if device_lock_holder("192.0.2.81"):
            sys.exit("device busy")

    Note what this is **not**: :meth:`DeviceLock.read_info` reads the
    same file without consulting the flock and so reports the *last*
    holder, which after any completed run is a dead PID.  Do not build
    on that one.

    Fail closed.  If importing this package fails, refuse to run rather
    than falling back to an unlocked run — a silent unlocked run is
    precisely what the lock exists to prevent (issue #194; the full
    wrapper pattern is in ``docs/device_locking.md``).
    """
    return DeviceLock.foreign_holder(device_host, lock_dir=lock_dir)


def unlocked_warning_enabled() -> bool:
    """Whether the unlocked-client notice is switched on.

    Read at call time (not import time) so tests and long-lived
    processes can flip it.  Default is on; ``U64_UNLOCKED_CLIENT_WARNING``
    set to ``0`` / ``false`` / ``no`` / ``off`` turns it off.
    """
    raw = os.environ.get(UNLOCKED_WARNING_ENV, "")
    return raw.strip().lower() not in {"0", "false", "no", "off"}


@contextlib.contextmanager
def suppress_unlocked_warning() -> Iterator[None]:
    """Silence :func:`warn_unlocked_client` on this thread, re-entrantly.

    For code that is *about* to take the device lock but must build the
    client first.  The harness's own ``_LockedU64Manager`` is exactly
    that case: it asks the inner pool for a device (which constructs the
    transport, and with it the client) and only then acquires the
    ``DeviceLock``, because the host isn't known until the pool has
    chosen it.  Without this, the one lane doing the right thing would
    be the only lane warned.

    Thread-scoped and depth-counted, so a concurrent ad-hoc client on
    another thread still gets its notice, and nesting doesn't
    prematurely re-enable.

    Not a licence to skip the lock: it suppresses a *message*, not a
    check.  :func:`advisory_lock_check` still runs on every destructive
    call.
    """
    depth = getattr(_UNLOCKED_SUPPRESS, "depth", 0)
    _UNLOCKED_SUPPRESS.depth = depth + 1
    try:
        yield
    finally:
        _UNLOCKED_SUPPRESS.depth = depth


def warn_unlocked_client(
    device_host: str,
    *,
    what: str = "device client",
    lock_dir: Path | None = None,
    logger: logging.Logger | None = None,
) -> bool:
    """Say once, per process and host, that this lane is unlocked.

    Called when a device client is constructed while this process holds
    no :class:`DeviceLock` for *device_host*.  Unlike
    :func:`advisory_lock_check` this does **not** require a foreign
    holder to be visible — that is the whole point.  In issue #194 the
    colliding lane never used this package, so it took no lock and the
    foreign-holder check had nothing to see; the careful lane needed to
    be told that *it* was unlocked, before the collision, not that
    somebody else was.

    Returns ``True`` if a warning was emitted.  Silent (returning
    ``False``) when this process holds the lock, when a verified lock
    shell holds it for this process (:func:`lock_shell_holds`; a claim
    that does not verify, or any error checking it, still gets the
    warning, #590; the check reads the default lock dir, not *lock_dir*),
    when the host has
    already been warned about, inside :func:`suppress_unlocked_warning`,
    or when ``U64_UNLOCKED_CLIENT_WARNING=0``.

    Never raises: an advisory notice must not be the reason a client
    fails to construct.
    """
    log = logger or _log
    try:
        if getattr(_UNLOCKED_SUPPRESS, "depth", 0) > 0:
            return False
        if not unlocked_warning_enabled():
            return False
        if DeviceLock.held_by_this_process(device_host, lock_dir=lock_dir):
            return False
        warn_key = _device_lock_key(device_host)
        with _PROCESS_HELD_GUARD:
            if warn_key in _UNLOCKED_WARNED:
                return False  # already told: skip the claim check's ``ps`` walk
        # Checked before the slot is taken: a verified shell must not spend
        # the host's one notice, or a genuine collision later stays silent.
        if _lock_shell_covers(device_host):
            return False  # a verified lock shell holds it for this process (#590)
        with _PROCESS_HELD_GUARD:
            if warn_key in _UNLOCKED_WARNED:
                return False
            _UNLOCKED_WARNED.add(warn_key)
        path = device_lock_path(device_host, lock_dir=lock_dir)
        holder = DeviceLock.foreign_holder(device_host, lock_dir=lock_dir)
    except Exception:  # pragma: no cover - defensive
        return False

    if holder is not None:
        holder_tag = (
            f"  Another live process (PID {holder.get('pid')}) holds it "
            f"right now — you are about to collide with it."
        )
    else:
        holder_tag = (
            "  Nobody else holds it *through this mechanism*, which is not "
            "the same as nobody else using the device: a lane that doesn't "
            "use this package takes no lock and is invisible here."
        )
    log.warning(
        "%s for %s " + UNLOCKED_NOTICE_PHRASE + ". "
        "Device access is advisory: an unlocked lane is invisible to a "
        "locked one, and a locked lane's run_prg is a load-and-run that "
        "REPLACES whatever program you are driving (issue #194).%s  "
        "Lockfile: %s.  Take the lock with "
        "DeviceLock(%r).acquire_or_raise(timeout=...) or go through "
        "create_manager(backend='u64').  Set %s=0 to silence this "
        "(once per process per host).",
        what,
        device_host,
        holder_tag,
        path,
        device_host,
        UNLOCKED_WARNING_ENV,
    )
    return True


def acquire_epoch(device_host: str) -> int:
    """How many times this process has taken *device_host*'s lock (#511).

    Counts outermost acquires in any lock directory -- each one is the
    device queue advancing to this process -- and ignores nested joins.
    ``0`` until the first.  A dict lookup: no filesystem, no network.

    The ``/Temp`` ledger (``ultimate64_temp_gc.TempLedger``) records the
    epoch of its last successful sweep; a ledger whose sweep predates the
    current epoch sweeps before its next attachment-creating request,
    because another lane may have used the device since.
    """
    key = _device_lock_key(device_host)
    with _PROCESS_HELD_GUARD:
        return _ACQUIRE_EPOCHS.get(key, 0)


def held_by_this_process_in_any_dir(device_host: str) -> bool:
    """Whether this process holds *device_host*'s lock in **any** lock dir.

    :meth:`DeviceLock.held_by_this_process` asks about one directory (the
    default unless told otherwise). The ``/Temp`` handover gate (#511) asks
    this instead: a process that took the device's flock anywhere is in
    that directory's queue, which is what the gate needs to know. A dict
    scan of the in-process registry: no filesystem, no network.
    """
    name = f"device-{_device_lock_key(device_host)}.lock"
    with _PROCESS_HELD_GUARD:
        if any(
            count > 0 and Path(path).name == name
            for path, count in _PROCESS_HELD.items()
        ):
            return True
        joined = any(Path(path).name == name for path in _SHELL_JOINS)
    # A joined lock shell hold (#661) is verified afresh at every question.
    return joined and _lock_shell_covers(device_host)


def owned_by_this_process_in_any_dir(device_host: str) -> bool:
    """Whether this process owns a flock on *device_host*'s lock, in any lock dir.

    Unlike :func:`held_by_this_process_in_any_dir` this does **not** count a
    joined lock shell hold (#661): the flash and persistence gates
    (``flash_firmware``, ``save_config_item_to_flash``,
    ``save_time_zone_to_flash``, ``enable_ftp_service``) need a lock this
    process took itself.
    """
    name = f"device-{_device_lock_key(device_host)}.lock"
    with _PROCESS_HELD_GUARD:
        return any(
            count > 0 and Path(path).name == name
            for path, count in _PROCESS_HELD.items()
        )


class LockShellClaimError(RuntimeError):
    """``C64U_LOCK_PID`` names a process whose hold of the device's ``DeviceLock`` is not this process's cover."""


class LockShellAncestryUnreadable(LockShellClaimError):
    """The claim could not be checked because this process's parent could not be read (``ps`` failed)."""


def _parent_pid(pid: int) -> int | None:
    """The parent of *pid*, or None when it cannot be read (``ps``, so macOS and Linux alike)."""
    try:
        out = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return int(out) if out.isdigit() else None


def _is_ancestor(pid: int, max_depth: int = 64) -> bool:
    """Whether *pid* is this process's parent, grandparent, ... (stops at PID 1 or an unreadable link)."""
    cur = os.getpid()
    for _ in range(max_depth):
        cur = _parent_pid(cur)
        if cur is None or cur <= 1:
            return False
        if cur == pid:
            return True
    return False


def lock_shell_holds(device_host: str, *, normalize: Callable[[str], str] | None = None) -> bool:
    """True when a lock shell holds *device_host*'s lock on behalf of this process.

    The convention (``docs/device_locking.md`` § "Lock shells"): an external
    lock shell holds the ``DeviceLock`` and runs a child command with
    ``C64U_LOCK_PID=<its pid>`` and ``C64U_LOCK_HOST=<host>``. ``False``
    when ``C64U_LOCK_PID`` is unset or ``C64U_LOCK_HOST`` names another
    device. A claim that does not hold raises :class:`LockShellClaimError`
    and never returns ``False``: the lockfile's current holder must be that
    PID (``device_lock_holder``, which consults the flock), and that PID
    must be an ancestor of this process, or the caller would queue behind,
    or drive past, the very holder it was told about. *normalize* compares
    the two host spellings (default :func:`normalize_device_host`).

    No network traffic: two environment reads, one lockfile probe and one
    ``ps`` per ancestor. The answer is a reading of this instant; a gate
    that depends on it asks again each time.
    """
    pid = os.environ.get("C64U_LOCK_PID")
    if not pid:
        return False
    norm = normalize or normalize_device_host
    shell_host = os.environ.get("C64U_LOCK_HOST")
    if shell_host and norm(shell_host) != norm(device_host):
        return False
    holder = device_lock_holder(device_host)
    if not (holder and str(holder.get("pid")) == pid):
        raise LockShellClaimError(
            f"C64U_LOCK_PID={pid} does not hold the DeviceLock for {device_host} (holder {holder})"
        )
    if not (pid.isdigit() and _is_ancestor(int(pid))):
        if _parent_pid(os.getpid()) is None:
            raise LockShellAncestryUnreadable(
                f"C64U_LOCK_PID={pid} holds the DeviceLock for {device_host} but this "
                f"process's ancestry could not be read (ps failed), so the claim cannot "
                f"be confirmed; refused (fail closed)"
            )
        raise LockShellClaimError(
            f"C64U_LOCK_PID={pid} holds the DeviceLock for {device_host} but is not an ancestor "
            f"of this process ({os.getpid()}): its hold is not for this run"
        )
    return True


def _foreign_holder_at(path: Path, device_host: str) -> dict | None:
    """:meth:`DeviceLock.foreign_holder` for an explicit lockfile *path*.

    Also probes the legacy, un-aliased lockfile that a lane on an older
    harness holds (#519), whose path the alias fold no longer produces.
    """
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return None  # No lockfile at all — nobody has ever locked it.
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            pass  # Held right now — fall through and describe the holder.
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return None  # Nobody holds it; stale lockfile.
        try:
            raw = os.read(fd, 4096)
        except OSError:
            raw = b""
    finally:
        os.close(fd)

    info: dict = {}
    try:
        parsed = json.loads(raw) if raw else {}
        if isinstance(parsed, dict):
            info = parsed
    except (json.JSONDecodeError, ValueError):
        info = {}
    pid = info.get("pid")
    if isinstance(pid, int) and pid == os.getpid():
        # Held by us through some other fd (e.g. a DeviceLock that
        # never registered).  Not a foreign holder.
        return None
    holder = dict(info)
    holder["pid"] = pid if isinstance(pid, int) else None
    holder["device_host"] = info.get("device_host", device_host)
    return holder

def register_release_callback(device_host: str, obj: object, method: str) -> None:
    """Call ``obj.<method>(reason=...)`` when this device's lock is released.

    Registered *weakly*: the registry never keeps *obj* alive, and a
    collected entry is dropped the next time the device is released. The
    callback runs on the releasing thread, immediately before the flock
    is dropped, so it still has exclusive use of the device — which is
    the point: it exists so a device client can leave the hardware clean
    for the next lane (the Ultimate's ``/Temp`` hygiene drain).

    Callbacks must not raise; one that does is logged and ignored, and
    the release proceeds regardless. Registering the same object and
    method twice is a no-op.
    """
    key = _device_lock_key(device_host)
    with _RELEASE_CALLBACK_GUARD:
        entries = _RELEASE_CALLBACKS.setdefault(key, [])
        for ref, name in entries:
            if name == method and ref() is obj:
                return
        entries.append((weakref.ref(obj), method))


def unregister_release_callback(device_host: str, obj: object, method: str) -> None:
    """Undo one :func:`register_release_callback`. Silent if not registered."""
    key = _device_lock_key(device_host)
    with _RELEASE_CALLBACK_GUARD:
        entries = _RELEASE_CALLBACKS.get(key)
        if not entries:
            return
        _RELEASE_CALLBACKS[key] = [
            (ref, name)
            for ref, name in entries
            if not (name == method and ref() is obj)
        ]


def _run_release_callbacks(device_host: str) -> None:
    """Invoke (and prune) the release callbacks for one device. Never raises."""
    try:
        key = _device_lock_key(device_host)
    except Exception as exc:  # noqa: BLE001 - a release must never fail
        _log.warning(
            "DeviceLock release for %r: cannot key its release callbacks "
            "(%s: %s); the lock-release /Temp drain did not run",
            device_host, type(exc).__name__, exc,
        )
        return
    with _RELEASE_CALLBACK_GUARD:
        entries = list(_RELEASE_CALLBACKS.get(key, ()))
    live: list[tuple[weakref.ref, str]] = []
    for ref, method in entries:
        obj = ref()
        if obj is None:
            continue
        live.append((ref, method))
        try:
            getattr(obj, method)(reason=f"device lock release for {device_host}")
        except Exception as exc:  # noqa: BLE001 - a release must never fail
            _log.debug(
                "DeviceLock release callback %r on %r raised (%s: %s); ignored",
                method, obj, type(exc).__name__, exc,
            )
    with _RELEASE_CALLBACK_GUARD:
        if key in _RELEASE_CALLBACKS:
            registered = _RELEASE_CALLBACKS[key]
            # Keep anything registered while we were running the callbacks.
            live_ids = {(id(ref), name) for ref, name in live}
            _RELEASE_CALLBACKS[key] = [
                (ref, name)
                for ref, name in registered
                if ref() is not None or (id(ref), name) in live_ids
            ]


def _reset_advisory_state() -> None:
    """Clear the warn-once caches and the hold registry (tests only)."""
    _UNLOCKED_SUPPRESS.depth = 0
    with _RELEASE_CALLBACK_GUARD:
        _RELEASE_CALLBACKS.clear()
    with _PROCESS_HELD_GUARD:
        _WARNED_HOLDERS.clear()
        _UNLOCKED_WARNED.clear()
        _PROCESS_HELD.clear()
        _PROCESS_HELD_THREADS.clear()
        _SHELL_JOINS.clear()
        _SHELL_CLAIM_WARNED.clear()
        for fd in _SHELL_JOIN_FDS.values():
            try:
                os.close(fd)
            except OSError:
                pass
        _SHELL_JOIN_FDS.clear()


def _pid_alive(pid: int) -> bool:
    """Check if a PID is alive using os.kill(pid, 0)."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # Process exists but we can't signal it


# -- Optional watchdog-backed notifier --


if _HAS_WATCHDOG:

    class _LockNotifier:  # type: ignore[no-redef]
        """Wake on filesystem events targeting *lock_path*.

        Watches the parent directory (the lockfile may not yet exist)
        and signals whenever an event references the exact path.  The
        notifier is single-shot per :meth:`wait` call: after firing it
        re-arms automatically.

        This is a responsiveness optimization, not a correctness
        primitive.  Polling remains the backstop in :meth:`acquire`'s
        loop so kill -9 holders (kernel-released flock, no ``release()``
        cooperative mtime bump) still get noticed.
        """

        def __init__(self, lock_path: Path) -> None:
            import threading

            self._lock_path = str(lock_path)
            self._event = threading.Event()
            self._observer = Observer()
            handler = _LockEventHandler(self._lock_path, self._event)
            try:
                self._observer.schedule(
                    handler, str(lock_path.parent), recursive=False
                )
                self._observer.start()
                self._started = True
            except Exception:
                self._started = False

        def wait(self, timeout: float) -> bool:
            """Block up to *timeout* seconds for an event; return True if signaled."""
            if not self._started:
                time.sleep(timeout)
                return False
            fired = self._event.wait(timeout)
            self._event.clear()
            return fired

        def stop(self) -> None:
            if not self._started:
                return
            try:
                self._observer.stop()
                self._observer.join(timeout=1.0)
            except Exception:
                pass

    class _LockEventHandler(FileSystemEventHandler):  # type: ignore[no-redef,misc]
        def __init__(self, lock_path: str, event) -> None:  # type: ignore[no-untyped-def]
            super().__init__()
            self._lock_path = lock_path
            self._event = event

        def on_any_event(self, event) -> None:  # type: ignore[no-untyped-def]
            # src_path may be bytes on some backends — coerce.
            try:
                src = os.fsdecode(event.src_path)
            except Exception:
                return
            if src == self._lock_path:
                self._event.set()

else:

    class _LockNotifier:  # type: ignore[no-redef]
        """Polling stub used when watchdog is unavailable."""

        def __init__(self, lock_path: Path) -> None:  # pragma: no cover
            self._lock_path = lock_path

        def wait(self, timeout: float) -> bool:  # pragma: no cover
            time.sleep(timeout)
            return False

        def stop(self) -> None:  # pragma: no cover
            return None
