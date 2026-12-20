"""Live-hardware tests for the SocketDMA write path and C64U REU enablement.

Two features land on branch ``feat/socketdma-write-path-c64u-reu`` and are
exercised here against a real device:

1. **SocketDMA fast write path.** With the C64 Ultimate's "Ultimate DMA
   Service" (Network Settings) enabled, TCP port 64 speaks the SocketDMA
   binary protocol. ``Ultimate64Transport`` gains ``socket_dma`` (default
   ``False``) and ``socket_dma_min_bytes`` (default ``8192``): when
   ``socket_dma`` is on, ``write_memory`` routes payloads at/above the
   threshold through a SocketDMA DMAWRITE (with a tail read-back verify),
   falling back to REST on failure. The REST POST path takes >6 s for a
   16 KiB block on the C64U, so a sub-2 s write is proof the fast path
   engaged.

2. **Generation-aware REU enablement.** ``set_reu(client, True, ...)`` now
   probes the ``Cartridge`` item's presets and omits the ``Cartridge:
   "REU"`` write on devices that don't offer it (the C64U, which rejects
   that write with HTTP 400). ``restore_state`` similarly skips restoring a
   non-settable cartridge value.

Env gates (all unset -> everything skips cleanly):

* ``SOCKETDMA_LIVE=1`` — master switch for this module.
* ``U64_HOST``         — device hostname/IP (no IPs are committed).
* ``U64_PASSWORD``     — optional; used for REST and SocketDMA auth.
* ``U64_ALLOW_MUTATE=1`` — required for the three mutating tests; the
                           SocketDMA identify smoke test runs without it.

What the mutating tests touch:

* ``test_transport_fast_path_16k`` — writes a 16 KiB pattern to RAM at
  ``$4000`` and reads it back. RAM only; no config writes, no reset.
* ``test_fast_path_write_ending_under_rom`` — writes 12 KiB at ``$9000``
  (tail under BASIC ROM) and 8 KiB at ``$A000`` (wholly under it); both
  must complete on the fast path without the REST fallback (#649).  The
  readable ``$9000-$9FFF`` bytes are put back afterwards.  RAM only.
* ``test_set_reu_c64u_contract`` — writes ``RAM Expansion Unit`` / ``REU
  Size`` in ``C64 and Cartridge Settings``, then restores exactly those two
  raw item values (never the ``Cartridge`` item). No flash write.
* ``test_restore_state_cartridge_safe`` — snapshots and immediately restores
  turbo/REU/cartridge state; a no-op round-trip regression check.
* ``test_reuwrite_byte_fidelity`` — enables a 128 KB REU (original config
  restored afterwards), writes a 96 KiB pattern into REU memory via the
  SocketDMA ``REUWRITE`` snapshot-restore path, reads it back through the
  32 KB staging window at ``$0800-$87FF`` (stashed and restored around the
  extract), and compares byte-for-byte.  The machine is reset first and
  the test waits for ``READY.`` and settles, because the extract cannot
  park the CPU on hardware and a program writing inside the window
  corrupts the capture (#648; the extract also raises
  ``REUExtractUnstableError`` on a window that changes between two reads).  This is the deferred live validation for issue #134 —
  REUWRITE is accepted by C64U fw 1.1.0 but byte fidelity has not been
  hardware-verified until this passes.

Never: ``save_config_to_flash``, ``poweroff`` or ``reboot``.  The one
machine reset is the idle-state reset in ``test_reuwrite_byte_fidelity``
(RAM only; the test leaves the machine at ``READY.``).
"""
from __future__ import annotations

import os
import time

import pytest

from c64_test_harness.memory import wait_for_memory
from c64_test_harness.screen import wait_for_text
from c64_test_harness.backends.device_lock import DeviceLock, DeviceLockTimeout
from c64_test_harness.backends.u64_socket_dma import SocketDMAClient
from c64_test_harness.backends.ultimate64 import Ultimate64Transport
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Client,
    Ultimate64Error,
)
from c64_test_harness.backends.ultimate64_helpers import (
    get_reu_config,
    restore_state,
    set_reu,
    snapshot_state,
)
from live_fixture_teardown import (
    attempt_steps,
    raise_teardown_failures,
    read_restore_defaults,
    restore_default_steps,
    teardown_then_release,
)


# --------------------------------------------------------------------------- #
# Environment gates                                                           #
# --------------------------------------------------------------------------- #

_LIVE = os.environ.get("SOCKETDMA_LIVE")
_HOST = os.environ.get("U64_HOST")
_PW = os.environ.get("U64_PASSWORD")
_ALLOW_MUTATE = os.environ.get("U64_ALLOW_MUTATE")

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason="SOCKETDMA_LIVE not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
]

requires_mutate = pytest.mark.skipif(
    not _ALLOW_MUTATE,
    reason="U64_ALLOW_MUTATE not set — skipping mutating SocketDMA/REU test",
)

# Reset, wait for the new READY., then settle about 5 s: the U64 has been
# observed to zero $0801/$0802 2-5 s after the banner (#216), inside this
# window.  On an Ultimate 64 Elite (3.15a development build, n=10 resets) the
# zeroing came 2.33 s after the reset call, once, and 13 later writes never
# changed; that is one device and one firmware, so the figure stays at 5 s.
_IDLE_SETTLE_SECONDS = 5.0
_CAT_CART = "C64 and Cartridge Settings"


# --------------------------------------------------------------------------- #
# Fixtures                                                                     #
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def client() -> Ultimate64Client:
    """Locked, stateless HTTP client for the live device.

    Queue-aware lock: a live, progressing holder extends the wait
    indefinitely; a genuinely stuck/dead holder trips the timeout and
    becomes a clean skip (never a reboot/recover).
    """
    assert _HOST is not None
    # allow_nested: the autouse device_lock_guard fixture already holds
    # this device's lock for the test (issue #136).
    lock = DeviceLock(_HOST, allow_nested=True)
    try:
        lock.acquire_or_raise(timeout=120.0, progress_window=60.0)
    except DeviceLockTimeout as exc:
        pytest.skip(str(exc))
    client = None
    failures: list = []
    try:
        client = Ultimate64Client(host=_HOST, password=_PW, timeout=10.0)
        yield client
    finally:
        steps = [] if client is None else [("client.close()", client.close)]
        failures = teardown_then_release(steps, lock.release)
    raise_teardown_failures("client teardown", failures)


# --------------------------------------------------------------------------- #
# SocketDMA identify smoke test (runs without U64_ALLOW_MUTATE)              #
# --------------------------------------------------------------------------- #

def test_socketdma_identify_smoke(client: Ultimate64Client) -> None:  # noqa: ARG001
    """IDENTIFY over TCP 64 returns a titled dict — or the service is off.

    A refused TCP connect is a valid device configuration (Ultimate DMA
    Service disabled), not a failure, so it becomes a clean skip. The
    ``client`` fixture is taken only to hold the device lock for the
    duration of the connect.
    """
    dma = SocketDMAClient(host=_HOST or "", password=_PW, timeout=5.0)
    try:
        with dma:
            info = dma.identify()
    except Ultimate64Error as exc:
        if "connect" in str(exc).lower():
            pytest.skip(
                f"Ultimate DMA Service disabled on device (TCP 64): {exc}"
            )
        raise
    assert isinstance(info, dict)
    title = info.get("title")
    assert isinstance(title, str) and title, f"expected a non-empty title, got {info!r}"


# --------------------------------------------------------------------------- #
# SocketDMA fast write path (mutate)                                          #
# --------------------------------------------------------------------------- #

@requires_mutate
def test_fast_path_write_ending_under_rom(
    client: Ultimate64Client, caplog: pytest.LogCaptureFixture  # noqa: ARG001
) -> None:
    """A fast-path write whose tail lies under BASIC ROM, and one wholly
    under it, finish on the fast path (#649).

    A host read under ROM returns the ROM, so the transport verifies only
    the last bytes that read back as RAM and accepts a fully shadowed span
    on the barrier alone; it used to poll the ROM for 2 s and fall back to
    REST.  Spans stay inside ``$0000-$FFFF`` and clear of ``$D000-$DFFF``.
    """
    import logging

    transport = Ultimate64Transport(host=_HOST or "", password=_PW, timeout=30.0)
    transport.socket_dma = True
    transport.socket_dma_min_bytes = 1
    rest_writes = [0]
    real = transport.client.write_mem

    def counting(a: int, d: bytes) -> None:
        rest_writes[0] += 1
        real(a, d)

    transport.client.write_mem = counting  # type: ignore[method-assign]
    saved = None
    try:
        transport.client.pause()
        saved = transport.client.read_mem(0x9000, 0x1000)
        for addr, size in ((0x9000, 0x3000), (0xA000, 0x2000)):
            pattern = bytes(((i * 7) + 3) & 0xFF for i in range(size))
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="c64_test_harness"):
                start = time.monotonic()
                transport.write_memory(addr, pattern)
                elapsed = time.monotonic() - start
            assert rest_writes[0] == 0, f"{addr:#06x}: fell back to REST"
            assert not [r.message for r in caplog.records if "SocketDMA" in r.message], \
                [r.message for r in caplog.records]
            assert elapsed < 1.5, f"{addr:#06x}: took {elapsed:.2f}s"
            if addr == 0x9000:
                readable = transport.read_memory(0x9000, 0x1000)
                assert readable == pattern[:0x1000]
    finally:
        # Every step attempted, resume always; a failed restore or resume is
        # raised after the finally, so it never masks a test-body failure.
        failures = attempt_steps([
            ("restore $9000", (lambda: real(0x9000, saved)) if saved is not None else None),
            ("resume", transport.client.resume),
            ("close", transport.close),
        ])
    raise_teardown_failures("ROM-span live test teardown", failures)


@requires_mutate
def test_transport_fast_path_16k(client: Ultimate64Client) -> None:  # noqa: ARG001
    """A 16 KiB write via the SocketDMA fast path is byte-exact and fast.

    The 16 KiB payload is at/above the default ``socket_dma_min_bytes``
    (8192), so enabling ``socket_dma`` alone routes the write through
    DMAWRITE. The read-back proves correctness; the <2 s wall-time bound
    proves the fast path engaged (the REST fallback needs >6 s for this
    size on the C64U). The ``client`` fixture is taken only for the lock;
    the transport owns its own client so ``close()`` here is safe.
    """
    size = 16 * 1024
    addr = 0x4000
    pattern = bytes((i & 0xFF) for i in range(size))

    transport = Ultimate64Transport(host=_HOST or "", password=_PW, timeout=30.0)
    transport.socket_dma = True
    try:
        # Pause the 6510 for the write+read-back window: this test measures
        # DMA byte-exactness and speed, not C64-concurrency semantics, and
        # a live CPU can legitimately rewrite $4000+ (e.g. the post-reset
        # boot RAM walk clobbered this test when a reset-scope test ran
        # a few seconds earlier — observed live on U64E fw 3.14).
        transport.client.pause()
        start = time.monotonic()
        transport.write_memory(addr, pattern)
        elapsed = time.monotonic() - start

        readback = transport.read_memory(addr, size)
        assert readback == pattern, (
            f"read-back mismatch: {len(readback)} bytes, "
            f"first diff at index "
            f"{next((i for i in range(min(len(readback), size)) if readback[i:i+1] != pattern[i:i+1]), 'n/a')}"
        )
        assert elapsed < 2.0, (
            f"16 KiB write took {elapsed:.2f}s (>=2.0s) — SocketDMA fast path "
            f"likely did not engage and it fell back to REST"
        )
    finally:
        try:
            transport.client.resume()
        except Exception:
            pass
        transport.close()


# --------------------------------------------------------------------------- #
# C64U REU enablement contract (mutate)                                       #
# --------------------------------------------------------------------------- #

@requires_mutate
def test_set_reu_c64u_contract(
    client: Ultimate64Client,
    record_property,
) -> None:
    """``set_reu(True)`` succeeds on both generations; restore only what we changed.

    On the C64 Ultimate this previously raised HTTP 400 because ``set_reu``
    tried to write ``Cartridge: "REU"`` (an unsettable mirror value). With
    the preset probe it must now succeed with the ``RAM Expansion Unit``
    write alone. On the U64 Elite the same call also succeeds — via the
    ``"REU"`` preset on firmware 3.14, or via the REU items alone on 3.15,
    where ``Cartridge`` is a ``.crt`` chooser with ``presets: [""]``.
    Restore touches only the two raw items we wrote — never the
    ``Cartridge`` item.
    """
    info = client.get_info()
    record_property("product", str(info.get("product", "")))

    # #447: restore to the ``default`` the device reports, not the value
    # read at entry -- the #334 baseline is ``current == default`` per
    # item, and an entry value can be a SIGKILLed predecessor's residue.
    # Read before any write; refuses to start if an item reports no
    # default, and one bodyless PUT per item on the way out (never
    # ``set_config_items``, which stops at the first rejection and leaves
    # the rest holding this test's values).
    plan = read_restore_defaults(
        client, {_CAT_CART: ["RAM Expansion Unit", "REU Size"]}
    )
    for _cat, item, default in plan:
        record_property(f"default {item}", str(default))

    failures: list = []
    try:
        set_reu(client, True, size="512 KB")
        enabled, size = get_reu_config(client)
        assert enabled is True, (
            f"set_reu(True) did not report REU enabled: get_reu_config="
            f"{(enabled, size)!r}"
        )
    finally:
        failures = attempt_steps(restore_default_steps(client, plan))
    raise_teardown_failures("REU contract teardown", failures)


# --------------------------------------------------------------------------- #
# restore_state cartridge-safety regression (mutate)                          #
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# REUWRITE byte fidelity — snapshot REU layer (mutate; issue #134)             #
# --------------------------------------------------------------------------- #

@requires_mutate
def test_reuwrite_byte_fidelity(client: Ultimate64Client) -> None:
    """Pattern via REUWRITE → staging-window read-back → byte-exact compare.

    96 KiB deliberately crosses both seams: the 65532-byte REUWRITE
    per-command chunk boundary and three 32 KiB staging banks.  A refused
    TCP/64 connect means the Ultimate DMA Service is disabled on the
    device — a valid configuration, so it skips (the REU restore path has
    no fallback to prove anything against).  The module ``client`` fixture
    holds the device lock; the transport owns its own REST client.

    Restores the original REU config items afterwards (never the
    ``Cartridge`` item — its value is a non-settable mirror on the C64U).
    """
    from c64_test_harness.snapshot import extract_reu_contents

    size = 96 * 1024
    pattern = bytes(((i * 7) ^ (i >> 8) ^ (i >> 16)) & 0xFF for i in range(size))

    # #447: the ``default`` the device reports, not the values read at
    # entry -- see ``test_set_reu_c64u_contract`` for the reasoning.
    plan = read_restore_defaults(
        client, {_CAT_CART: ["RAM Expansion Unit", "REU Size"]}
    )

    transport = Ultimate64Transport(host=_HOST or "", password=_PW, timeout=30.0)
    failures: list = []
    try:
        set_reu(client, True, size="128 KB")
        # An idle machine: the extract cannot park the CPU on hardware, so
        # a running program writing in $0800-$87FF corrupts the capture
        # (#648).  The screen from before the reset still shows READY. for
        # about 2.2 s after the reset call, so a bare wait for READY. can
        # match the OLD prompt.  Mark the last screen cell first: the
        # reset's screen clear overwrites it with a space, and only a
        # READY. seen after that is the new prompt.  (A reset helper that
        # waits for the new prompt itself, #654, will make this
        # unnecessary.)
        transport.write_memory(0x07E7, b"\x01")
        transport.reset()
        assert wait_for_memory(
            transport, 0x07E7, 0x20, timeout=10.0, poll_interval=0.1
        ) is not None, "the reset's screen clear was not seen within 10 s"
        assert wait_for_text(
            transport, "READY.", timeout=25.0, poll_interval=0.3, verbose=False
        ) is not None, "machine did not reach READY. within 25 s of the reset"
        time.sleep(_IDLE_SETTLE_SECONDS)
        try:
            transport.socket_dma_reu_write(0, pattern)
        except Ultimate64Error as exc:
            msg = str(exc).lower()
            if "connect" in msg or "latched" in msg:
                pytest.skip(
                    f"Ultimate DMA Service disabled on device (TCP 64): {exc}"
                )
            raise

        readback = extract_reu_contents(transport, size, settle=0.1, method="staging")

        assert len(readback) == size
        if readback != pattern:
            first = next(
                i for i in range(size) if readback[i] != pattern[i]
            )
            diffs = sum(
                1 for i in range(size) if readback[i] != pattern[i]
            )
            pytest.fail(
                f"REU byte-fidelity mismatch: {diffs}/{size} bytes differ, "
                f"first at REU offset {first:#x} "
                f"(wrote {pattern[first]:#04x}, read {readback[first]:#04x})"
            )
    finally:
        # Every step attempted, each on its own: a raising ``close()``
        # used to skip the config restore entirely and leave a 128 KB REU
        # enabled on a shared device.
        failures = attempt_steps([
            ("transport.close()", transport.close),
            *restore_default_steps(client, plan),
        ])
    raise_teardown_failures("REUWRITE teardown", failures)


@requires_mutate
def test_restore_state_cartridge_safe(client: Ultimate64Client) -> None:
    """A snapshot -> immediate restore no-op must not raise on either generation.

    Regression guard for the mirrored ``Cartridge`` value: on the C64U the
    snapshot's cartridge string is a non-settable mirror, and restoring it
    verbatim used to raise HTTP 400. ``restore_state`` must now skip that
    write and complete cleanly.
    """
    snap = snapshot_state(client)
    # No changes in between — a pure round-trip.
    restore_state(client, snap)
