"""Liveness probe for Ultimate 64 hardware devices.

Quick reachability checks — ICMP ping, TCP connect, REST API version —
useful for pre-flight validation before creating a transport.  All
functions use only the standard library (``subprocess``, ``socket``,
``urllib.request``) plus ``ultimate64_client._wire_hex16``, which is
imported rather than reimplemented so this module cannot drift back to
the ``0x``-prefixed wire format (issue #272).

Each check returns a ``(ok, detail)`` tuple so callers can inspect
individual results.  The top-level :func:`probe_u64` runs all checks
in sequence (fail-fast) and returns a :class:`ProbeResult` dataclass.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
import dataclasses
from dataclasses import dataclass

# The one place a REST hex argument is formatted (issue #272).  The probe
# builds its own query strings rather than going through
# ``Ultimate64Client``, so without this import it would be a second
# formatter and a second chance to send the ``0x`` prefix that firmware
# carrying GideonZ/1541ultimate#884 rejects.
from .ultimate64_client import Ultimate64Client, _wire_hex16

# The free functions here mutate a device nobody may be holding: the liveness
# probe writes $0334-$03B3, and its /Temp reservation wants the same
# lock-release drain a client gets (#450 review, #460).
try:
    from .device_lock import device_key as _device_key
    from .device_lock import register_release_callback as _register_release_callback
    from .device_lock import warn_unlocked_client as _warn_unlocked_client

    _HAS_DEVICE_LOCK = True
except ImportError:  # pragma: no cover - device_lock ships with the package
    _HAS_DEVICE_LOCK = False

    def _device_key(host: str, port: int = 80) -> str:
        return host if port == 80 else f"{host}:{port}"

__all__ = [
    "ProbeResult",
    "LivenessResult",
    "ping_host",
    "check_port",
    "check_api",
    "probe_u64",
    "is_u64_reachable",
    "liveness_probe",
]

_log = logging.getLogger(__name__)

#: ``probe_u64(check_write=True)``'s round-trip span (#241): the first 8 bytes
#: of the liveness probe's ``$0334-$03B3``, declared transient in
#: ``memory_policy``.  8 bytes keeps the PUT's ``data=`` far under the
#: firmware's 128-byte cap.
_WRITE_CHECK_ADDR = 0x0334
_WRITE_CHECK_LEN = 8


@dataclass(frozen=True)
class ProbeResult:
    """Aggregated result of a liveness probe against one U64 device."""

    host: str
    port: int
    reachable: bool
    ping_ok: bool | None
    port_ok: bool | None
    api_ok: bool | None
    latency_ms: float | None
    error: str | None
    #: Verdict of the opt-in write-path check (``probe_u64(check_write=True)``,
    #: #241): ``True`` when a query-string ``PUT writemem`` round-tripped,
    #: ``False`` when it did not, ``None`` when not asked.  ``reachable``
    #: stays a reads-only verdict and is not demoted by this field.
    write_ok: bool | None = None
    #: Whether the write check put ``$0334-$033B`` back (#429 review):
    #: ``True`` restored and verified, ``False`` written but not confirmed
    #: restored (also logged at WARNING), ``None`` when nothing was written.
    #: Mirrors ``LivenessResult.scratch_restored`` (#274/#328); ``write_ok``
    #: is not demoted by it.
    scratch_restored: bool | None = None

    @property
    def summary(self) -> str:
        """One-line status for logging."""
        dirty = (
            f"; scratch ${_WRITE_CHECK_ADDR:04X}-"
            f"${_WRITE_CHECK_ADDR + _WRITE_CHECK_LEN - 1:04X} not restored"
            if self.scratch_restored is False else ""
        )
        if self.reachable:
            lat = f" ({self.latency_ms:.1f}ms)" if self.latency_ms is not None else ""
            dead = f" but WRITE PATH FAILED: {self.error}" if self.write_ok is False else ""
            return f"U64 at {self.host}:{self.port} reachable{lat}{dead}{dirty}"
        return f"U64 at {self.host}:{self.port} UNREACHABLE: {self.error}"


#: Where ``ping`` lives when ``PATH`` does not say: ``/sbin`` on macOS,
#: which ``env -i``, cron and launchd leave off their ``PATH``.
_PING_FALLBACK_PATHS: tuple[str, ...] = (
    "/sbin/ping", "/bin/ping", "/usr/sbin/ping", "/usr/bin/ping",
)


def _ping_executable() -> str | None:
    """The ``ping`` binary: on ``PATH``, else a standard location, else ``None``."""
    found = shutil.which("ping")
    if found:
        return found
    for candidate in _PING_FALLBACK_PATHS:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def _ping_wait_args(timeout: float) -> list[str]:
    """The ping options that bound one ``ping -c 1`` to *timeout* seconds
    (whole seconds, at least one).

    Linux iputils: ``-W <seconds>``, the wait for the reply.  macOS has no
    equivalent: its ``-W`` is in milliseconds and starts only after the 1 s
    send interval, so ``-W 2`` waited about 1 s and ``-W 2000`` about 3 s,
    past the subprocess timeout.  macOS ``-t <seconds>`` bounds the whole
    run instead (measured 2026-10-13: 2.03 s and 1.02 s to TEST-NET for
    ``-t 2`` / ``-t 1``; a 49 ms host still answers).
    """
    wait_sec = max(1, int(timeout))
    if sys.platform == "darwin":
        return ["-t", str(wait_sec)]
    return ["-W", str(wait_sec)]


def ping_host(host: str, timeout: float = 2.0) -> tuple[bool, float | None]:
    """ICMP ping via subprocess.  Returns ``(ok, latency_ms)``.

    Uses ``ping -c 1`` bounded to *timeout* by the platform's own option
    (:func:`_ping_wait_args`).  The binary is found on ``PATH``
    or, failing that, in the standard system directories
    (:func:`_ping_executable`).  Catches all exceptions (permission
    denied, no ping binary, etc).  Returns ``(False, None)`` on any
    failure.
    """
    t0 = time.monotonic()
    try:
        result = subprocess.run(
            [_ping_executable() or "ping", "-c", "1", *_ping_wait_args(timeout), host],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout + 1.0,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        if result.returncode == 0:
            _log.debug("ping %s ok (%.1fms)", host, elapsed_ms)
            return True, elapsed_ms
        _log.debug("ping %s failed (rc=%d)", host, result.returncode)
        return False, None
    except Exception as exc:
        _log.debug("ping %s exception: %s", host, exc)
        return False, None


def check_port(
    host: str, port: int = 80, timeout: float = 2.0
) -> tuple[bool, float | None]:
    """TCP connect to *host*:*port*.  Returns ``(ok, latency_ms)``.

    Uses :func:`socket.create_connection`.  Closes the socket
    immediately after a successful connect.
    """
    t0 = time.monotonic()
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        sock.close()
        _log.debug("TCP %s:%d ok (%.1fms)", host, port, elapsed_ms)
        return True, elapsed_ms
    except Exception as exc:
        _log.debug("TCP %s:%d failed: %s", host, port, exc)
        return False, None


def check_api(
    host: str,
    port: int = 80,
    timeout: float = 3.0,
    password: str | None = None,
) -> tuple[bool, dict | None]:
    """GET ``/v1/version``.  Returns ``(ok, version_dict_or_None)``.

    Uses :mod:`urllib.request` with a short timeout.  Adds an
    ``X-Password`` header when *password* is set.
    """
    base = f"http://{host}:{port}" if port != 80 else f"http://{host}"
    url = f"{base}/v1/version"
    req = urllib.request.Request(url, method="GET")
    if password:
        req.add_header("X-Password", password)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            version = json.loads(data.decode("utf-8"))
            _log.debug("API %s ok: %s", url, version)
            return True, version
    except Exception as exc:
        _log.debug("API %s failed: %s", url, exc)
        return False, None


def probe_u64(
    host: str,
    port: int = 80,
    password: str | None = None,
    ping_timeout: float = 2.0,
    tcp_timeout: float = 2.0,
    api_timeout: float = 3.0,
    skip_ping: bool = False,
    skip_api: bool = False,
    check_write: bool = False,
    request: "Callable[..., tuple[int, bytes]] | None" = None,
) -> ProbeResult:
    """Full liveness probe: ping -> TCP connect -> API version check.

    Fail-fast: if ping fails, remaining checks are skipped.  If TCP
    fails, the API check is skipped.  A host with no ``ping`` binary at
    all skips the ping stage as ``skip_ping`` would (``ping_ok`` is
    ``None``) and lets the TCP connect decide.

    ``reachable`` is a **reads-only** verdict: every default stage is
    read-only, so a device whose memory-write path is dead still reports
    ``reachable=True`` (#241).  Pass ``check_write=True`` to add a
    write-path check after the read stages: 8 bytes at ``$0334`` are read,
    overwritten with their inverse by a query-string ``PUT writemem``, read
    back and restored (:func:`_check_write_path`).  No request carries a
    body, so it costs no ``/Temp`` attachment on any firmware.  The verdict
    is ``ProbeResult.write_ok`` (``None`` when not asked); a failure also
    sets ``error`` but leaves ``reachable`` as the read stages found it.
    It checks the PUT path, not POST: a device whose POST ``writemem``
    alone is degraded can pass it, and :func:`liveness_probe` remains the
    POST check.

    **The write check mutates RAM; hold the device's DeviceLock** while
    calling it.  It writes through the raw REST client, so the transport
    ``MemoryPolicy`` never sees it, and a neighbouring lane's program at
    ``$0334`` would be clobbered.  The default probe stays read-only and
    needs no lock.  ``ProbeResult.scratch_restored`` reports whether the
    span was put back (``False`` is also logged at WARNING).

    :param request: the HTTP sender for the write check, with
        :func:`_liveness_request`'s signature (the default).
    """
    ping_result: bool | None = None
    port_result: bool | None = None
    api_result: bool | None = None
    best_latency: float | None = None
    error: str | None = None

    # --- ping ---
    # No ping binary at all is not an unreachable device: skip the stage
    # and let the TCP connect decide.
    if not skip_ping and _ping_executable() is None:
        _log.info("no ping binary found; probing %s by TCP only", host)
        skip_ping = True
    if not skip_ping:
        ok, lat = ping_host(host, timeout=ping_timeout)
        ping_result = ok
        if lat is not None and (best_latency is None or lat < best_latency):
            best_latency = lat
        if not ok:
            error = (
                f"U64 at {host} unreachable "
                f"(ping failed, timeout {ping_timeout}s)"
            )
            return ProbeResult(
                host=host,
                port=port,
                reachable=False,
                ping_ok=ping_result,
                port_ok=None,
                api_ok=None,
                latency_ms=best_latency,
                error=error,
            )

    # --- TCP connect ---
    ok, lat = check_port(host, port=port, timeout=tcp_timeout)
    port_result = ok
    if lat is not None and (best_latency is None or lat < best_latency):
        best_latency = lat
    if not ok:
        error = (
            f"U64 at {host} port {port} not responding "
            f"(TCP connect failed, timeout {tcp_timeout}s)"
        )
        return ProbeResult(
            host=host,
            port=port,
            reachable=False,
            ping_ok=ping_result,
            port_ok=port_result,
            api_ok=None,
            latency_ms=best_latency,
            error=error,
        )

    # --- API check ---
    if not skip_api:
        ok, version = check_api(host, port=port, timeout=api_timeout, password=password)
        api_result = ok
        if not ok:
            error = (
                f"U64 at {host} API not responding "
                f"(GET /v1/version failed)"
            )
            return ProbeResult(
                host=host,
                port=port,
                reachable=False,
                ping_ok=ping_result,
                port_ok=port_result,
                api_ok=api_result,
                latency_ms=best_latency,
                error=error,
            )

    write_ok: bool | None = None
    scratch_restored: bool | None = None
    if check_write:
        write_ok, error, scratch_restored = _check_write_path(
            host, port, password, api_timeout,
            request if request is not None else _liveness_request,
        )

    return ProbeResult(
        host=host,
        port=port,
        reachable=True,
        ping_ok=ping_result,
        port_ok=port_result,
        api_ok=api_result,
        latency_ms=best_latency,
        error=error,
        write_ok=write_ok,
        scratch_restored=scratch_restored,
    )


def _check_write_path(
    host: str,
    port: int,
    password: str | None,
    timeout: float,
    send: "Callable[..., tuple[int, bytes]]",
) -> tuple[bool, str | None, bool | None]:
    """Round-trip 8 bytes at ``$0334`` through ``PUT writemem?data=`` (#241).

    Reads the original bytes, writes their bitwise inverse (so a write that
    silently does nothing cannot pass), reads them back, then restores the
    original and checks the restore.  Every request is a ``GET`` or a
    query-string ``PUT`` with no body, so it leaves no managed ``/Temp``
    attachment on any firmware (a 128-byte ``data=`` PUT measured zero on the
    C64U, 2026-09-10).  ``$0334-$03B3`` is the liveness probe's span, declared
    transient in :mod:`c64_test_harness.memory_policy`.

    It exercises the PUT path only: a device whose POST ``writemem`` alone is
    degraded can pass it; :func:`liveness_probe` is the POST check.

    Returns ``(write_ok, error, scratch_restored)``.  ``scratch_restored``
    is ``None`` when nothing was written, else whether the restore was
    confirmed.  Never raises: ``OSError`` (``URLError``, timeouts, resets),
    ``ValueError`` and ``http.client.HTTPException`` (``IncompleteRead``)
    become a failure verdict.
    """
    where = "$%04X-$%04X" % (_WRITE_CHECK_ADDR, _WRITE_CHECK_ADDR + _WRITE_CHECK_LEN - 1)
    read_q = f"address={_wire_hex16(_WRITE_CHECK_ADDR)}&length={_WRITE_CHECK_LEN}"
    original: bytes | None = None
    sent = False
    verdict: tuple[bool, str | None] = (False, f"U64 at {host} write check did not complete")
    restored: bool | None = None
    try:
        status, data = send(
            "GET", host, port, "/v1/machine:readmem", password, timeout, query=read_q,
        )
        if status != 200 or len(data) != _WRITE_CHECK_LEN:
            return False, (
                f"U64 at {host} write check: readmem of {where} answered "
                f"HTTP {status} with {len(data)} bytes"
            ), None
        original = bytes(data)
        pattern = bytes(b ^ 0xFF for b in original)
        sent = True  # set before the PUT: a timed-out PUT may still have landed
        status, _ = send(
            "PUT", host, port, "/v1/machine:writemem", password, timeout,
            query=f"address={_wire_hex16(_WRITE_CHECK_ADDR)}&data={pattern.hex().upper()}",
        )
        if status != 200:
            verdict = (False, f"U64 at {host} write path dead: PUT writemem answered HTTP {status}")
        else:
            status, back = send(
                "GET", host, port, "/v1/machine:readmem", password, timeout, query=read_q,
            )
            if status != 200:
                verdict = (
                    False,
                    f"U64 at {host} write check: read-back of {where} answered HTTP {status}",
                )
            elif len(back) != _WRITE_CHECK_LEN:
                verdict = (
                    False,
                    f"U64 at {host} write check: read-back of {where} returned "
                    f"{len(back)} bytes, expected {_WRITE_CHECK_LEN}",
                )
            elif bytes(back) == pattern:
                verdict = (True, None)
            else:
                verdict = (
                    False,
                    f"U64 at {host} write path dead: PUT writemem answered 200 but "
                    f"{where} did not change",
                )
    except (OSError, ValueError, http.client.HTTPException) as exc:
        verdict = (False, f"U64 at {host} write check failed: {type(exc).__name__}: {exc}")
    finally:
        if sent and original is not None:
            restored = _restore_write_check(
                host, port, password, timeout, send, original, read_q, where,
            )
    return verdict[0], verdict[1], restored


def _restore_write_check(
    host: str,
    port: int,
    password: str | None,
    timeout: float,
    send: "Callable[..., tuple[int, bytes]]",
    original: bytes,
    read_q: str,
    where: str,
) -> bool:
    """Put *original* back at ``$0334`` and confirm it; WARNING if it cannot."""
    try:
        status, _ = send(
            "PUT", host, port, "/v1/machine:writemem", password, timeout,
            query=f"address={_wire_hex16(_WRITE_CHECK_ADDR)}&data={original.hex().upper()}",
        )
        if status == 200:
            status, back = send(
                "GET", host, port, "/v1/machine:readmem", password, timeout, query=read_q,
            )
            if status == 200 and bytes(back) == original:
                return True
    except (OSError, ValueError, http.client.HTTPException):
        pass
    _log.warning(
        "probe_u64 write check on %s:%d could not confirm %s was restored; the "
        "span may still hold the inverted bytes although memory_policy declares "
        "it transient.",
        host, port, where,
    )
    return False


def is_u64_reachable(
    host: str, port: int = 80, password: str | None = None
) -> bool:
    """Quick boolean reachability check."""
    return probe_u64(host, port=port, password=password).reachable


# --------------------------------------------------------------------------- #
# Writemem-degradation liveness probe (issue #107)                            #
# --------------------------------------------------------------------------- #
#
# ``probe_u64().reachable`` only exercises ICMP + TCP connect + the version
# GET; it does not exercise the ``POST /v1/machine:writemem`` path.  On
# Ultimate 64 firmware 3.14d, the device can slip into a "writemem-degraded"
# transient state in which:
#
#   * ``probe_u64.reachable`` still returns ``True``;
#   * ``POST /v1/machine:writemem`` returns HTTP 404 ("Could not read data
#     from attachment") on any body shape;
#   * ``PUT ?data=<hex>`` (the small-payload form) still works;
#   * only a physical power-cycle clears the state — ``reset()``/``reboot()``
#     over REST may not, and *repeated* malformed POSTs against the degraded
#     endpoint can wedge the TCP stack itself, at which point only a
#     power-cycle helps.
#
# :func:`liveness_probe` mirrors :func:`probe_u64`'s shape but additionally
# exercises the POST writemem path exactly once.  It is firmware-aware: on
# fw 3.14* it uses a >=128-byte payload to stay out of the 48..127 POST
# wedge range covered by issue #84.  It is also bounded by a short socket
# timeout so a wedged TCP stack returns quickly with
# ``failure="tcp_stack_wedged"``.
#
# Scratch byte choice
# -------------------
# The issue suggests $02A9 (KERNAL unused workspace) or $02A0..$02BF, but
# the probe writes >=128 bytes, and 128 bytes starting at $02A9 would
# clobber the KERNAL interrupt vectors at $0314..$0333 and crash the
# device.  Instead, the probe writes into the cassette buffer at $0334,
# which is the harness-owned scratch range $0334-$03FB documented in
# ``docs/memory_safety.md`` (198 bytes available, easily fits 128).  The
# original bytes are read with GET /v1/machine:readmem before the POST
# and restored after — so a healthy device sees no net side effect.  The
# probe is intended for pre-flight checks before any test starts, when no
# trampoline / jsr() is in flight against the same scratch area.

#: Address used by :func:`liveness_probe` for the writemem POST round-trip.
#: Within the harness-owned cassette-buffer scratch range $0334-$03FB
#: (see ``docs/memory_safety.md``).  128 bytes starting here lands at
#: $0334..$03B3, comfortably inside the scratch range.
_LIVENESS_PROBE_ADDR: int = 0x0334

#: Payload size for the writemem POST.  Must be >= 128 on fw 3.14* to
#: stay out of the 48..127 POST wedge range (issue #84).  We use 128
#: unconditionally — it is below the device's 256-byte safety budget
#: and above the wedge range on every known firmware.
_LIVENESS_PROBE_LEN: int = 128

#: Bounded per-request timeout for liveness_probe HTTP calls.  Short
#: enough that a wedged TCP stack returns ``failure="tcp_stack_wedged"``
#: in 1-2s rather than the default 10s ``Ultimate64Client`` timeout.
_LIVENESS_PROBE_HTTP_TIMEOUT: float = 2.0


@dataclass(frozen=True)
class LivenessResult:
    """Aggregated result of a writemem-degradation liveness probe.

    Mirrors :class:`ProbeResult`'s shape with extra fields covering the
    POST-writemem exercise:

    :ivar host: device hostname/IP that was probed.
    :ivar port: HTTP port that was probed.
    :ivar healthy: ``True`` iff reachable AND the writemem POST round-trip
        succeeded.  This is the recommended top-level gate.  It is decided
        by the probe write and its read-back alone: a **restore** that is
        refused (any non-2xx) or raises does **not** demote it (owner
        decision on issue #328, 2026-09-15).  That outcome is reported as
        ``healthy=True, failure=None, scratch_restored=False`` plus a
        WARNING naming the span, so :meth:`Ultimate64Client.assert_healthy`
        passes on it.  A caller that needs ``$0334-$03B3`` back, or that
        treats a refused restore as a degraded endpoint, must check
        ``scratch_restored`` itself.
    :ivar reachable: ``True`` iff the device's REST API answered the
        version GET (equivalent to ``probe_u64(...).reachable``).
    :ivar writemem_ok: ``True`` if the POST writemem round-trip succeeded;
        ``False`` if it failed; ``None`` if the probe was skipped (e.g.
        because the device was unreachable in the first place).
    :ivar firmware_version: ``firmware_version`` reported by
        ``GET /v1/info``, or ``None`` if it could not be read.
    :ivar failure: short tag identifying the failure mode, one of
        ``"unreachable"``, ``"writemem_404"``, ``"writemem_timeout"``,
        ``"tcp_stack_wedged"``, ``"connection_reset"``, ``"wire_format"``,
        ``"unknown"``,
        or ``None`` when healthy.  ``"connection_reset"`` is a one-shot
        TCP RST mid-request — empirically transient on fw 3.14d; callers
        may retry once before treating it as a wedged stack.
    :ivar recommendation: optional human-readable hint about what to do
        next (e.g. ``"physical power-cycle required"``), or ``None``.
    :ivar scratch_restored: whether the probe's scratch span
        (``$0334-$03B3``, declared *transient* in
        :data:`c64_test_harness.memory_policy.HARNESS_SCRATCH`) holds its
        original bytes again.  ``True``: the probe wrote its pattern and
        the restore POST answered 2xx.  ``False``: the probe sent its
        write and the original bytes were **not** confirmed written back
        -- the restore was refused or raised, or the probe stopped after
        the write without restoring (deliberately: no further POST
        against an endpoint that just failed, issue #107).  Treat the span
        as holding the ``0x5A`` pattern.  ``None``: the probe never sent
        its write, so the span was not touched.  Defaults to ``None`` so
        results built with the original eight fields still construct
        (issue #274).
    """

    host: str
    port: int
    healthy: bool
    reachable: bool
    writemem_ok: bool | None
    firmware_version: str | None
    failure: str | None
    recommendation: str | None
    scratch_restored: bool | None = None

    @property
    def summary(self) -> str:
        """One-line status for logging."""
        dirty = (
            f"; scratch ${_LIVENESS_PROBE_ADDR:04X}-"
            f"${_LIVENESS_PROBE_ADDR + _LIVENESS_PROBE_LEN - 1:04X} NOT restored"
            if self.scratch_restored is False else ""
        )
        if self.healthy:
            fw = f" fw {self.firmware_version}" if self.firmware_version else ""
            return f"U64 at {self.host}:{self.port} healthy{fw}{dirty}"
        tag = self.failure or "unknown"
        return f"U64 at {self.host}:{self.port} UNHEALTHY ({tag}){dirty}"


def _liveness_request(
    method: str,
    host: str,
    port: int,
    path: str,
    password: str | None,
    timeout: float,
    *,
    body: bytes | None = None,
    content_type: str | None = None,
    query: str | None = None,
) -> tuple[int, bytes]:
    """One-shot HTTP request for the liveness probe.

    Returns ``(status_code, body_bytes)`` on success, including non-2xx
    responses (HTTPError is converted, not re-raised).  Raises
    ``socket.timeout``, ``urllib.error.URLError``, ``ConnectionResetError``,
    or ``BrokenPipeError`` for connection-level failures — callers map those
    onto the ``LivenessResult.failure`` tag.
    """
    base = f"http://{host}:{port}" if port != 80 else f"http://{host}"
    url = f"{base}{path}"
    if query:
        url = f"{url}?{query}"
    req = urllib.request.Request(url, data=body, method=method)
    if password:
        req.add_header("X-Password", password)
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        try:
            data = e.read() if e.fp else b""
        except Exception:
            data = b""
        return e.code, data


#: What a route that parses hex strictly answers when the argument is not
#: bare hexadecimal (GideonZ/1541ultimate#884).  A harness older than
#: issue #272 sends ``address=0x0334`` and gets this from every memory
#: call — including this probe's own.
_WIRE_FORMAT_STATUS: int = 400

_WIRE_FORMAT_RECOMMENDATION: str = (
    "{method} {path} returned HTTP 400. On firmware carrying "
    "GideonZ/1541ultimate#884 that route accepts only bare hexadecimal "
    "arguments (no 0x prefix) — see issue #272. The device refused a "
    "malformed request; it is NOT degraded and NOT wedged, so do not "
    "reboot it and do not send anyone to the power switch. Check the "
    "harness version first. The other candidate for a 400 here is an "
    "out-of-range address/length."
)


def _wire_format_result(
    host: str,
    port: int,
    firmware_version: str | None,
    method: str,
    path: str,
    *,
    writemem_ok: bool | None,
) -> "LivenessResult":
    """Build the ``failure="wire_format"`` result for an HTTP 400.

    Separate from the degraded/wedged tags on purpose: those recommend a
    physical power-cycle, which on the C64 Ultimate costs the owner a trip
    to the bench and which would be the wrong response to a request the
    firmware was right to reject.
    """
    return LivenessResult(
        host=host,
        port=port,
        healthy=False,
        reachable=True,
        writemem_ok=writemem_ok,
        firmware_version=firmware_version,
        failure="wire_format",
        recommendation=_WIRE_FORMAT_RECOMMENDATION.format(method=method, path=path),
    )


# --------------------------------------------------------------------------- #
# /Temp accounting for the free function (#450)                               #
# --------------------------------------------------------------------------- #
#
# The client method is accounted (#250, #295); the free spelling was not, so
# two POSTs per call went out uncounted, swept nothing and could not be
# refused -- on the one device whose /Temp nothing collects, reached by the
# obvious spelling at the moment someone already suspects a wedge.  These
# helpers give the free function the same reserve/gate/refund the client does,
# against the same per-device ledger (#295), so the count is the device's
# whichever spelling spent it.


def _probe_hygiene_armed(
    firmware_version: str | None, key: str | None = None
) -> bool:
    """Whether this device's ``/Temp`` needs collecting, from *firmware_version*.

    The free function holds no client and so no cached capability grade --
    but by the time this is asked it has already fetched ``GET /v1/info``
    (step 2, bodyless and free), so it grades from that at no extra cost and
    with no extra request.

    Mirrors :attr:`Ultimate64Client.temp_hygiene_armed`: ``U64_AUTO_TEMP_GC``
    wins when set; otherwise ``runner_wedge_possible is not False`` arms, so a
    version string that cannot settle the question resolves conservatively.

    **An unknown version arms here, unlike on the client** (#450 review). The
    client may disarm on ``firmware_version is None`` because that means its
    construct-time probe found nothing answering at all; this function has
    already established ``reachable=True`` in step 1 before it asks. ``None``
    here means the device answered and then failed to give a usable version --
    a timeout, a reset, unparseable JSON, a non-string field -- which is the
    half-wedged device someone reaches for this probe to diagnose. Disarming
    there would skip the ``ledger.blocked`` refusal as well as the sweep, and
    land two POSTs on a device whose hygiene pass is known to be impossible.
    ``DeviceCapabilities.from_info(None).runner_wedge_possible`` is ``True``,
    so arming is also what the capability grade itself says.
    """
    from .ultimate64_temp_gc import (
        auto_gc_override,
        pin_env_enabled,
        temp_ledger_for,
    )

    if pin_env_enabled():
        return True
    override = auto_gc_override()
    if override is not None:
        return override
    from .u64_capabilities import DeviceCapabilities

    caps = DeviceCapabilities.from_info({"firmware_version": firmware_version})
    if caps.runner_wedge_possible is not False:
        return True
    return key is not None and temp_ledger_for(key).auto_cleanup_off


def _probe_read_auto_cleanup(
    send: "Callable[..., tuple[int, bytes]]",
    host: str,
    port: int,
    password: str | None,
    timeout: float,
    key: str,
    firmware_version: str | None,
) -> None:
    """Read ``Temp Auto Cleanup`` once per device for a post-safe grade (#674).

    The free probe has no client, so it makes the one bodyless GET itself and
    records the answer on the device's shared ledger, exactly as the client
    does; anything but ``Enabled`` (missing, unreadable) counts as off.
    Skipped when the ledger already holds an answer, the grade is
    leak-prone, or the environment pins the device.
    """
    from .u64_capabilities import DeviceCapabilities
    from .ultimate64_temp_gc import pin_env_enabled, temp_ledger_for

    ledger = temp_ledger_for(key)
    if ledger.auto_cleanup is not None or pin_env_enabled() or firmware_version is None:
        return
    caps = DeviceCapabilities.from_info({"firmware_version": firmware_version})
    if caps.runner_wedge_possible is not False:
        return
    path = urllib.parse.quote("/v1/configs/User Interface Settings/Temp Auto Cleanup")
    state = "unreadable"
    try:
        status, data = send("GET", host, port, path, password, timeout)
        if 200 <= status < 300 and data:
            doc = json.loads(data.decode("utf-8"))
            item = doc.get("User Interface Settings", {}).get("Temp Auto Cleanup")
            if isinstance(item, dict):
                text = str(item.get("current")).strip().lower()
                state = text if text in ("enabled", "disabled") else "unreadable"
            else:
                state = "missing"
        else:
            state = "missing"
    except Exception:  # noqa: BLE001 - never fail the probe on hygiene
        state = "unreadable"
    ledger.auto_cleanup = state
    if state != "enabled":
        _log.warning(
            "U64 %s: 'User Interface Settings' -> 'Temp Auto Cleanup' reads %s; "
            "the firmware's /Temp cleanup is not known to run, so this device "
            "is treated as leak-prone for /Temp hygiene (#674).",
            host, state,
        )


def _probe_hygiene_armed_by_grade(
    firmware_version: str | None, key: str | None = None
) -> bool:
    """Whether the grade alone (no ``U64_AUTO_TEMP_GC`` override) is leak-prone.

    Gates the handover sweep and the lock requirement, so that a forced arm
    on a post-safe device changes neither (#513 review, finding 2).
    """
    from .u64_capabilities import DeviceCapabilities
    from .ultimate64_temp_gc import pin_env_enabled, temp_ledger_for

    if pin_env_enabled():
        return True
    caps = DeviceCapabilities.from_info({"firmware_version": firmware_version})
    if caps.runner_wedge_possible is not False:
        return True
    # A client's read of Temp Auto Cleanup on this device (#674); the free
    # probe reads nothing itself.
    return key is not None and temp_ledger_for(key).auto_cleanup_off


#: Identity-check WARNINGs already given by the free probe (#519).
_PROBE_IDENTITY_WARNED: set[str] = set()


def _probe_identity_check(
    key: str, host: str, unique_id: str | None, *, operation: str, refuse: bool
) -> None:
    """The client's #519 identity check, for the free ``liveness_probe``.

    Runs before the probe reserves its two POSTs, from the ``/v1/info`` the
    probe has just read, and only while this process holds the device's
    lock (as the client's does).  See
    ``ultimate64_client._enforce_device_identity``.
    """
    if not _HAS_DEVICE_LOCK:
        return
    from .ultimate64_client import _enforce_device_identity
    from .ultimate64_temp_gc import lock_held_for

    if not lock_held_for(key):
        return
    _enforce_device_identity(
        key, host, unique_id, operation, refuse=refuse, warned=_PROBE_IDENTITY_WARNED
    )


def _reserve_probe_attachments(
    host: str,
    count: int,
    *,
    armed: bool,
    operation: str,
    key: str | None = None,
    leak_prone: bool = True,
):
    """Gate, then count, *count* attachments on *host*'s device ledger.

    *key* is the device key (``device_lock.device_key(host, port)``) the
    ledger and the release callback are found under; it defaults to *host*.
    The sweep and ``ledger.host`` stay on the bare *host*, which is what FTP
    connects to (#434).

    The same order :meth:`Ultimate64Client._reserve_temp_attachments` uses,
    under the same ledger lock, so a probe and a client's upload against one
    device cannot both pass the budget check and then both count:

    * a device this process has not swept since it last took the device's
      ``DeviceLock`` (or ever) is swept first, and a failed sweep refuses
      (#511);
    * a device whose hygiene pass has been proven impossible refuses here,
      before the probe reads or writes anything -- so the restore POST is
      never the request that gets refused, and a blocked client cannot
      health-check by reaching for the free spelling instead;
    * a reservation that would overrun the budget sweeps first;
    * the count goes on whether or not this caller is armed, because the
      attachment lands either way; arming decides only the gate.

    Three deliberate differences from the client's version. There is no
    re-probe (the grade came from this call's own ``/v1/info``); a failed
    sweep writes **no config**, because the FTP-enable write is reserved for a
    client that leaked attachments of its own (#263) and this function holds
    no client to own that write; and the sweep runs as ``gc_temp_folder(host)``
    bare, so the FTP port, credentials and keep-count a client of the same
    device may have been constructed with are not applied -- there is no
    client to read them from, and the module defaults are what a bench device
    uses. The refusal it raises is the client's
    :class:`Ultimate64TempHygieneError`, so one ``except`` catches both
    spellings.

    :raises Ultimate64TempHygieneError: when armed, hygiene has been proven
        impossible for this device, and ``U64_TEMP_GC_REQUIRED`` has not
        opted out.
    """
    from .ultimate64_client import Ultimate64TempHygieneError
    from .ultimate64_temp_gc import (
        TempGCResult,
        TempReservation,
        gc_temp_folder,
        hygiene_cause,
        hygiene_required,
        leak_budget,
        lock_held_for,
        sweep_keep,
        temp_ledger_for,
        pin_env_enabled,
    )

    ledger = temp_ledger_for(key or host)
    cause = hygiene_cause(ledger, pinned=pin_env_enabled())
    with ledger.lock:
        if armed and leak_prone and not lock_held_for(key or host):
            # Only lock holders are in the device queue (#513 review): no
            # sweep, no count, no request from an unlocked process.
            if pin_env_enabled():
                lift = (
                    "Unset U64_TEMP_HYGIENE_PIN (it beats U64_AUTO_TEMP_GC=0)."
                )
            else:
                lift = (
                    "This function has no temp_hygiene argument, so the "
                    "deliberate disarm is U64_AUTO_TEMP_GC=0 in the "
                    "environment (or, if 'Temp Auto Cleanup' is the cause, "
                    "turning it on at the device)."
                )
            message = (
                f"refusing {operation}: {cause}, and this process does not "
                "hold its DeviceLock, so the harness will not sweep /Temp for "
                "it. Hold the DeviceLock for the whole run, or diagnose with "
                "the bodyless calls (get_info, get_version, read_mem). "
                "U64_TEMP_GC_REQUIRED=0 does not lift this refusal (#513 "
                f"re-verify). {lift} See docs/device_locking.md."
            )
            raise Ultimate64TempHygieneError(message)
        if armed:
            budget = leak_budget()
            if ledger.blocked is None and (
                # #511: sweep at handover too, as the client does.
                (leak_prone and ledger.handover_sweep_due())
                or (ledger.pending > 0 and ledger.pending + count > budget)
            ):
                try:
                    result = gc_temp_folder(host, keep=sweep_keep(ledger))
                except Exception as exc:  # noqa: BLE001 - gc reports, never raises
                    result = TempGCResult(
                        host=host, error=f"{type(exc).__name__}: {exc}"
                    )
                if result.ok:
                    ledger.collected()
                else:
                    ledger.blocked = str(result.error or "unknown FTP failure")
            if ledger.blocked is not None:
                message = (
                    f"refusing {operation}: {cause}, and the harness's "
                    "hygiene pass cannot run: "
                    f"{ledger.blocked}. Continuing would walk the device towards "
                    "the /Temp-accumulation wedge, which only a physical "
                    "power-cycle clears. Diagnose with the bodyless calls "
                    "instead (get_info, get_version, read_mem); they cost "
                    "nothing. Remedy: enable Network Settings > FTP File Service "
                    "(c64_test_harness.enable_ftp_service(client) under the "
                    "DeviceLock), then release and re-take the DeviceLock: the "
                    "release drain sweeps /Temp, and only a successful sweep "
                    "lifts this refusal. Or power-cycle it to empty /Temp. To proceed "
                    "anyway set U64_TEMP_GC_REQUIRED=0. See docs/u64_recovery.md."
                )
                if hygiene_required():
                    raise Ultimate64TempHygieneError(message)
                _log.warning(
                    "U64_TEMP_GC_REQUIRED=0: proceeding anyway. %s", message
                )
        pending_before = ledger.pending
        ledger.pending += count
        if armed:
            ledger.armed_pending = True
            # Flagging them armed is not enough to get them drained. A ledger
            # learns its host from ``TempLedger.attach(client)`` and its
            # release callback from ``Ultimate64Client.__init__`` -- neither of
            # which has happened when a diagnostic script calls the free
            # function and builds no client at all, so
            # ``drain_on_lock_release`` would bail on ``self.host`` being None
            # and would never be invoked anyway (#450 review). Do both here,
            # so this probe's attachments are swept for the next lane rather
            # than merely counted. Registration is weak and idempotent.
            ledger.host = ledger.host or host
            if _HAS_DEVICE_LOCK:
                _register_release_callback(
                    key or host, ledger, "drain_on_lock_release"
                )
        ledger.begin_reservation(count, armed=armed)
        return TempReservation(ledger.generation, pending_before, armed, count)


def _end_probe_reservation(
    host: str, reservation, *, sent: int, key: str | None = None
) -> None:
    """End *reservation*: refund what the probe never sent (and count a surplus).

    A probe that stopped before its write -- unreachable device, a readmem
    that failed, a refused restore -- must not leave the device reading as
    though it spent attachments it did not, or the next caller sweeps or is
    blocked on a phantom count.
    """
    from .ultimate64_temp_gc import temp_ledger_for

    ledger = temp_ledger_for(key or host)
    with ledger.lock:
        if sent > reservation.count:
            # Defensive: the probe sends at most two, but a count that is
            # short is the failure that matters here, so a surplus is added
            # rather than dropped.
            ledger.pending += sent - reservation.count
            if reservation.armed:
                ledger.armed_pending = True
        ledger.end_reservation(reservation, sent=min(sent, reservation.count))


def _counting_sender(
    send: "Callable[..., tuple[int, bytes]]", sent: list[int]
) -> "Callable[..., tuple[int, bytes]]":
    """Wrap *send*, counting body-carrying POSTs into ``sent[0]``.

    Counted in a ``finally``: the firmware writes the attachment as the body
    streams in, so a request that then fails has still left one. What counts
    as an attachment is :meth:`Ultimate64Client._creates_temp_attachment` --
    the firmware route table's rule, in one place rather than two.
    """

    def _counted(method, host, port, path, password, timeout, **kwargs):
        leaks = Ultimate64Client._creates_temp_attachment(
            method, kwargs.get("body")
        )
        try:
            return send(method, host, port, path, password, timeout, **kwargs)
        finally:
            if leaks:
                sent[0] += 1

    return _counted


def liveness_probe(
    host: str,
    port: int = 80,
    password: str | None = None,
    *,
    http_timeout: float = _LIVENESS_PROBE_HTTP_TIMEOUT,
    skip_ping: bool = True,
    request: "Callable[..., tuple[int, bytes]] | None" = None,
    accounted: bool = False,
) -> LivenessResult:
    """Full writemem-degradation liveness probe.

    Runs in this order:

    1.  Reachability — TCP connect + GET /v1/version (equivalent to
        ``probe_u64(skip_ping=True)``).  On failure the probe returns
        ``failure="unreachable"`` and skips everything else.
    2.  Firmware-version discovery — GET /v1/info.  Failure here is
        non-fatal; the probe proceeds with ``firmware_version=None``.
    3.  One probe POST writemem of 128 bytes at $0334 (harness-owned
        cassette-buffer scratch).  The original bytes are read first and
        restored after by a second POST, so a healthy device sees no net
        side effect.  Round-trip is verified via GET /v1/machine:readmem.

    A healthy run issues **two body-carrying POSTs** — the probe write
    and the restore — and never retries the probe write: retrying with
    varying payload shapes against an already-degraded endpoint is the
    documented TCP-wedge trigger (see issue #107).  On firmware without
    GideonZ/1541ultimate#686 (the C64U on 1.1.0) each POST leaves a
    ``/Temp`` attachment, so one call costs two (measured, issue #250).

    **Both are accounted** (issue #450).  Unless the caller says it does its
    own accounting (*accounted*), this function reserves the whole
    two-attachment cost against the device's shared ledger
    (:func:`~c64_test_harness.backends.ultimate64_temp_gc.temp_ledger_for`,
    #295) once ``/v1/info`` has settled whether the firmware is leak-prone,
    and before it reads or writes any RAM: the hygiene pass runs first if the
    budget cannot hold both, a device whose pass has been proven impossible
    raises :class:`Ultimate64TempHygieneError` instead of probing, and
    whatever the probe did not send is refunded.  So this spelling and
    :meth:`Ultimate64Client.liveness_probe` spend one budget and are refused
    on the same terms.

    :param host: device hostname or IP.
    :param port: HTTP port (default 80).
    :param password: ``X-Password`` header value (optional).
    :param http_timeout: per-request socket timeout (default 2 s).  Kept
        short so a wedged TCP stack returns
        ``failure="tcp_stack_wedged"`` quickly.
    :param skip_ping: skip the ICMP ping step (default ``True``); the
        TCP connect and version GET are enough to declare reachability,
        and ``ping`` can be unavailable in CI/container environments.
    :param request: the HTTP sender for every request the probe makes,
        called with :func:`_liveness_request`'s signature and contract
        (non-2xx returned, connection failures raised raw).  Defaults to
        :func:`_liveness_request`.  :class:`Ultimate64Client` passes a
        wrapper that counts body-carrying POSTs against its ``/Temp``
        budget.  A sender given here is still accounted by this function
        unless *accounted* says otherwise.
    :param accounted: the caller already counts and gates this probe's two
        POSTs against the device's ``/Temp`` budget, so this function must
        not count them a second time.  :meth:`Ultimate64Client.liveness_probe`
        passes ``True``; nothing else should.
    :returns: :class:`LivenessResult` summarising the probe.  Its
        ``scratch_restored`` says whether ``$0334-$03B3`` holds its
        original bytes again; ``False`` is also logged at WARNING.  A
        refused or raised restore leaves ``healthy`` ``True`` (issue #328):
        ``scratch_restored`` and the WARNING are the only report of it.
    :raises Ultimate64TempHygieneError: when the device's hygiene pass has
        been proven impossible and ``U64_TEMP_GC_REQUIRED`` has not opted
        out; nothing is written to the device in that case.

    Like :func:`~c64_test_harness.backends.ultimate64_baseline.apply_factory_baseline`
    -- the other free function that mutates a device -- this says once per
    process and host when nothing in this process holds the device's
    ``DeviceLock`` (#194, #460).  On a post-safe device that is a notice
    and the probe runs: it writes ``$0334-$03B3`` and writes it back, so a
    neighbouring lane's cassette-buffer scratch changes under it either
    way.  On a leak-prone grade with hygiene armed the unlocked probe is
    refused with :class:`Ultimate64TempHygieneError` before it reads or
    writes any RAM (#513); ``U64_TEMP_GC_REQUIRED=0`` does not lift that,
    only ``U64_AUTO_TEMP_GC=0`` disarms it.
    """
    # The lock, the ledger and the release callback key on host *and* port,
    # as the client's do (#434); FTP and HTTP still go to the bare host.
    key = _device_key(host, port)
    if _HAS_DEVICE_LOCK and not accounted:
        # Not on the client's path: Ultimate64Client warns at construction and
        # its accounted sender checks the lock per request, so warning again
        # here would double up on the one caller that already reports it.
        _warn_unlocked_client(key, what="liveness_probe", logger=_log)
    state: dict[str, object] = {"wrote": False, "restored": None}
    send = request if request is not None else _liveness_request
    cost = Ultimate64Client.LIVENESS_PROBE_TEMP_ATTACHMENTS
    sent = [0]
    reservation = None
    on_firmware = None
    if not accounted:
        send = _counting_sender(send, sent)

        def on_firmware(firmware_version: str | None) -> None:  # noqa: F811
            nonlocal reservation
            _probe_read_auto_cleanup(
                send, host, port, password, http_timeout, key, firmware_version
            )
            armed = _probe_hygiene_armed(firmware_version, key)
            leak_prone = _probe_hygiene_armed_by_grade(firmware_version, key)
            _probe_identity_check(
                key, host, state.get("unique_id"),  # type: ignore[arg-type]
                operation=f"liveness_probe on {host}",
                refuse=armed and leak_prone,
            )
            reservation = _reserve_probe_attachments(
                host,
                cost,
                key=key,
                armed=armed,
                leak_prone=leak_prone,
                operation=(
                    f"liveness_probe on {host} "
                    f"({cost} x POST /v1/machine:writemem)"
                ),
            )

    try:
        result = _liveness_probe_steps(
            host, port, password,
            http_timeout=http_timeout, skip_ping=skip_ping,
            send=send,
            state=state,
            on_firmware=on_firmware,
        )
    finally:
        if reservation is not None:
            _end_probe_reservation(host, reservation, sent=sent[0], key=key)
    if not state["wrote"]:
        return result
    restored = state["restored"] is True
    if state["restored"] is None:
        # The probe stopped after its write without restoring; the restore
        # helper did not run, so nothing has said so yet.
        _log.warning(
            "liveness_probe on %s:%d stopped after writing its 0x5A pattern "
            "to $%04X-$%04X (failure=%s) and did not restore the original "
            "bytes; the span may still hold the pattern although "
            "memory_policy declares it transient.",
            host, port, _LIVENESS_PROBE_ADDR,
            _LIVENESS_PROBE_ADDR + _LIVENESS_PROBE_LEN - 1, result.failure,
        )
    return dataclasses.replace(result, scratch_restored=restored)


def _liveness_probe_steps(
    host: str,
    port: int,
    password: str | None,
    *,
    http_timeout: float,
    skip_ping: bool,
    send: "Callable[..., tuple[int, bytes]]",
    state: "dict[str, object]",
    on_firmware: "Callable[[str | None], None] | None" = None,
) -> LivenessResult:
    """The probe itself; records in *state* whether it wrote and restored.

    ``state["wrote"]`` is set just before the probe POST is sent (a timed-out
    POST may still have landed); ``state["restored"]`` holds the restore
    helper's return value when a restore was attempted.

    *on_firmware* is called once with the discovered firmware version (or
    ``None``), after the bodyless steps and before anything that carries a
    body or touches RAM.  It may raise, which aborts the probe having sent
    only GETs; :func:`liveness_probe` uses it to reserve the two attachments
    the write and its restore will cost (#450).
    """
    # ----------------------------------------------------------------- #
    # Step 1: reachability                                              #
    # ----------------------------------------------------------------- #
    base_probe = probe_u64(
        host,
        port=port,
        password=password,
        tcp_timeout=http_timeout,
        api_timeout=http_timeout,
        skip_ping=skip_ping,
    )
    if not base_probe.reachable:
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=False,
            writemem_ok=None,
            firmware_version=None,
            failure="unreachable",
            recommendation=base_probe.error,
        )

    # ----------------------------------------------------------------- #
    # Step 2: firmware version discovery                                #
    # ----------------------------------------------------------------- #
    firmware_version: str | None = None
    try:
        status, data = send(
            "GET", host, port, "/v1/info", password, http_timeout
        )
        if 200 <= status < 300 and data:
            info = json.loads(data.decode("utf-8"))
            if isinstance(info, dict):
                fw = info.get("firmware_version")
                if isinstance(fw, str):
                    firmware_version = fw
                uid = info.get("unique_id")
                if isinstance(uid, str) and uid.strip():
                    # For the #519 identity check before the reservation.
                    state["unique_id"] = uid.strip()
    except (
        socket.timeout,
        urllib.error.URLError,
        ConnectionResetError,
        BrokenPipeError,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ):
        # Non-fatal: proceed with firmware_version=None.  Probe payload
        # is sized for the worst-known case (fw 3.14*) regardless.
        firmware_version = None

    if on_firmware is not None:
        # The grade is settled and nothing with a body has gone out yet, so
        # this is the last point at which a refusal costs the device nothing
        # and the write and its restore can still be reserved together (#450).
        on_firmware(firmware_version)

    # ----------------------------------------------------------------- #
    # Step 3: writemem POST round-trip                                  #
    # ----------------------------------------------------------------- #
    probe_addr = _LIVENESS_PROBE_ADDR
    probe_len = _LIVENESS_PROBE_LEN
    addr_query = f"address={_wire_hex16(probe_addr)}&length={probe_len}"

    # Read the original bytes so we can restore them after the POST.
    # Failure here is treated as "unknown" — the device answered version
    # but readmem failed, which is unusual.
    try:
        rd_status, original_bytes = send(
            "GET",
            host,
            port,
            "/v1/machine:readmem",
            password,
            http_timeout,
            query=addr_query,
        )
    except (ConnectionResetError, BrokenPipeError) as exc:
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=None,
            firmware_version=firmware_version,
            failure="connection_reset",
            recommendation=(
                f"readmem TCP reset mid-request ({exc!s}); empirically "
                "transient on fw 3.14d — retry once; if persistent the "
                "device may need a physical power-cycle"
            ),
        )
    except (socket.timeout, urllib.error.URLError) as exc:
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=None,
            firmware_version=firmware_version,
            failure="tcp_stack_wedged",
            recommendation=(
                f"readmem timed out after {http_timeout}s ({exc!s}); "
                "device may need a physical power-cycle"
            ),
        )
    if rd_status == _WIRE_FORMAT_STATUS:
        return _wire_format_result(
            host, port, firmware_version,
            "GET", "/v1/machine:readmem", writemem_ok=None,
        )
    if rd_status != 200 or len(original_bytes) != probe_len:
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=None,
            firmware_version=firmware_version,
            failure="unknown",
            recommendation=(
                f"readmem at ${probe_addr:04X} returned status={rd_status}, "
                f"len={len(original_bytes)} (expected 200/{probe_len})"
            ),
        )

    # Build a deterministic probe pattern that is NOT the original bytes
    # (so a stuck-but-not-erroring write would still produce a mismatch).
    probe_pattern = bytes((i ^ 0x5A) & 0xFF for i in range(probe_len))
    post_query = f"address={_wire_hex16(probe_addr)}"

    # From here on the pattern may be in RAM: a POST that times out or is
    # reset mid-request can still have landed.
    state["wrote"] = True
    try:
        post_status, post_body = send(
            "POST",
            host,
            port,
            "/v1/machine:writemem",
            password,
            http_timeout,
            body=probe_pattern,
            content_type="application/octet-stream",
            query=post_query,
        )
    except socket.timeout:
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=False,
            firmware_version=firmware_version,
            failure="writemem_timeout",
            recommendation=(
                f"POST /v1/machine:writemem timed out after {http_timeout}s; "
                "device may need a physical power-cycle"
            ),
        )
    except (ConnectionResetError, BrokenPipeError) as exc:
        # Per issue #107, do NOT retry the POST internally — repeated
        # POSTs against a degraded endpoint are the documented TCP-wedge
        # trigger.  Surface the RST and let the caller decide.
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=False,
            firmware_version=firmware_version,
            failure="connection_reset",
            recommendation=(
                f"POST /v1/machine:writemem TCP reset mid-request ({exc!s}); "
                "empirically transient on fw 3.14d — caller may retry once; "
                "if persistent the device may need a physical power-cycle"
            ),
        )
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, socket.timeout):
            return LivenessResult(
                host=host,
                port=port,
                healthy=False,
                reachable=True,
                writemem_ok=False,
                firmware_version=firmware_version,
                failure="writemem_timeout",
                recommendation=(
                    f"POST /v1/machine:writemem timed out after "
                    f"{http_timeout}s; device may need a physical power-cycle"
                ),
            )
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=False,
            firmware_version=firmware_version,
            failure="tcp_stack_wedged",
            recommendation=(
                f"POST /v1/machine:writemem connection failed ({reason!s}); "
                "device may need a physical power-cycle"
            ),
        )

    if post_status == _WIRE_FORMAT_STATUS:
        return _wire_format_result(
            host, port, firmware_version,
            "POST", "/v1/machine:writemem", writemem_ok=False,
        )

    if post_status == 404:
        # Writemem-degraded transient state.  Per issue #107, do NOT retry
        # with varying shapes — repeated 404 POSTs are the TCP-wedge trigger.
        # PUT ?data=<hex> may still work, but exposing that fallback here
        # would mask the degradation from the caller; report it instead.
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=False,
            firmware_version=firmware_version,
            failure="writemem_404",
            recommendation=(
                "POST /v1/machine:writemem returned HTTP 404; device is in "
                "writemem-degraded state.  PUT ?data=<hex> small-payload "
                "form may still work, but a physical power-cycle is the "
                "only documented recovery on fw 3.14d."
            ),
        )

    if post_status < 200 or post_status >= 300:
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=False,
            firmware_version=firmware_version,
            failure="unknown",
            recommendation=(
                f"POST /v1/machine:writemem returned HTTP {post_status} "
                f"(body={post_body[:128]!r})"
            ),
        )

    # ----------------------------------------------------------------- #
    # Step 4: readback to confirm round-trip                            #
    # ----------------------------------------------------------------- #
    try:
        rb_status, readback = send(
            "GET",
            host,
            port,
            "/v1/machine:readmem",
            password,
            http_timeout,
            query=addr_query,
        )
    except (ConnectionResetError, BrokenPipeError) as exc:
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=False,
            firmware_version=firmware_version,
            failure="connection_reset",
            recommendation=(
                f"readback TCP reset mid-request ({exc!s}); writemem POST "
                "appeared to succeed but round-trip cannot be confirmed — "
                "retry the probe before treating as wedged"
            ),
        )
    except (socket.timeout, urllib.error.URLError):
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=False,
            firmware_version=firmware_version,
            failure="tcp_stack_wedged",
            recommendation=(
                "readback after writemem POST failed; device TCP stack "
                "may be wedged"
            ),
        )
    # No wire-format mapping at this checkpoint, deliberately: the
    # readback reuses the very ``addr_query`` the readmem above already
    # got a 200 for, so a 400 here cannot be the #272 prefix and would
    # be some other fault.  Telling that reader to check their harness
    # version would be a new misdiagnosis in place of the old one.  The
    # generic branch below restores and reports it as ``unknown``.
    if rb_status != 200 or readback != probe_pattern:
        # Restore best-effort even on mismatch, then report.
        state["restored"] = _restore_quiet(
            host, port, password, http_timeout,
            probe_addr, original_bytes, request=send,
        )
        return LivenessResult(
            host=host,
            port=port,
            healthy=False,
            reachable=True,
            writemem_ok=False,
            firmware_version=firmware_version,
            failure="unknown",
            recommendation=(
                f"writemem readback mismatch at ${probe_addr:04X}: "
                f"status={rb_status}, got {len(readback)} bytes, "
                "expected probe pattern to round-trip"
            ),
        )

    # ----------------------------------------------------------------- #
    # Step 5: restore original bytes (best-effort)                      #
    # ----------------------------------------------------------------- #
    state["restored"] = _restore_quiet(
        host, port, password, http_timeout,
        probe_addr, original_bytes, request=send,
    )

    return LivenessResult(
        host=host,
        port=port,
        healthy=True,
        reachable=True,
        writemem_ok=True,
        firmware_version=firmware_version,
        failure=None,
        recommendation=None,
    )


def _restore_quiet(
    host: str,
    port: int,
    password: str | None,
    timeout: float,
    addr: int,
    original: bytes,
    *,
    request: "Callable[..., tuple[int, bytes]] | None" = None,
) -> bool:
    """Restore *original* bytes at *addr* via POST writemem; ``True`` on 2xx.

    Never raises, but no longer silent (issue #274): the sender returns a
    non-2xx status as an ordinary ``(code, body)`` rather than raising, so
    the status is checked, and a refused or raised restore is logged at
    WARNING naming the span that still holds the probe pattern.  The name
    is kept for compatibility; "quiet" now means "does not raise".
    Used by :func:`liveness_probe` to undo its scratch write, so the probe
    is side-effect-free on a healthy device.
    """
    send = request if request is not None else _liveness_request
    span = f"${addr:04X}-${addr + len(original) - 1:04X}"
    try:
        status, body = send(
            "POST",
            host,
            port,
            "/v1/machine:writemem",
            password,
            timeout,
            body=original,
            content_type="application/octet-stream",
            query=f"address={_wire_hex16(addr)}",
        )
    except Exception as exc:
        _log.warning(
            "liveness_probe restore of %s failed (%s: %s); the span still "
            "holds the probe's 0x5A pattern although memory_policy declares "
            "it transient.",
            span, type(exc).__name__, exc,
        )
        return False
    if not 200 <= status < 300:
        _log.warning(
            "liveness_probe restore of %s was refused with HTTP %d "
            "(body=%r); the span still holds the probe's 0x5A pattern "
            "although memory_policy declares it transient.",
            span, status, body[:128],
        )
        return False
    return True
