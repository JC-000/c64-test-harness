"""Behavioural capability probes against a real Ultimate device.

These are the probes that settle the capabilities
:class:`DeviceCapabilities` reports as ``None`` — the ones that landed after
the "Bump to 3.15" commit, so every build on that line reports the same
version string whether or not it carries them.

Gated by ``U64_HOST`` like the other live suites, so they skip cleanly until
a device is deliberately pointed at.

Everything here is **read-only** except two classes.  ``TestSocketLifetime``
(first run on the U64E at bce4535e, 2026-09-23) and ``TestSocketReadCeiling``
(since #644) enable the Command Interface in RAM, reset the C64 and put the
item back to its read default afterwards; both skip without
``U64_ALLOW_MUTATE`` (it is a config write).  Both run only on a post-safe
Ultimate-line device (generation ``ultimate`` and ``writemem_post_safe`` true
on the firmware grade), never stock 1.1.0.

What each probe distinguishes
-----------------------------
=========================  ====================================  ============
Capability                 Probe                                 Upstream PR
=========================  ====================================  ============
readmem_rejects_zero_len   ``readmem?length=0`` 400 vs 200       #760
uci_socket_read_multiblock ``READ_SOCKET`` accepts len > 893     #802/#806
uci_sockets_close_on_reset socket handle invalid after reset     #808
=========================  ====================================  ============

Recording a result
------------------
Feed a confirmed probe back into the capability set rather than re-probing::

    caps = DeviceCapabilities.from_info(
        client.get_info(),
        overrides={"readmem_rejects_zero_length": True},
    )
"""
from __future__ import annotations

import os
import socket
import time

import pytest

from c64_test_harness.backends.device_lock import DeviceLock
from c64_test_harness.backends.u64_capabilities import DeviceCapabilities
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Client,
)
from c64_test_harness.backends.ultimate64 import Ultimate64Transport
from c64_test_harness.backends.ultimate64_helpers import (
    restore_speed_defaults,
    set_turbo_mhz,
)
from c64_test_harness.uci_network import (
    NET_MAX_SOCKET_READ,
    _DATA_ADDR,
    _RESP_LEN_ADDR,
    _execute_uci_routine,
    _read_status_string,
    build_socket_read,
    uci_socket_close,
    uci_socket_read,
    uci_socket_write,
    uci_udp_connect,
)
from live_fixture_teardown import raise_teardown_failures, teardown_then_release

_HOST = os.environ.get("U64_HOST")
_ALLOW_MUTATE = os.environ.get("U64_ALLOW_MUTATE")

pytestmark = pytest.mark.skipif(
    not _HOST, reason="U64_HOST not set — skipping live U64 tests"
)


@pytest.fixture(scope="module")
def client() -> Ultimate64Client:
    password = os.environ.get("U64_PASSWORD")
    lock = DeviceLock(_HOST or "", allow_nested=True)
    if not lock.acquire(timeout=120.0):
        pytest.skip(f"Could not acquire device lock for {_HOST}")
    client = None
    failures: list = []
    try:
        client = Ultimate64Client(host=_HOST or "", password=password, timeout=10.0)
        yield client
    finally:
        steps = [] if client is None else [("client.close()", client.close)]
        failures = teardown_then_release(steps, lock.release)
    raise_teardown_failures('capabilities client teardown', failures)


# --------------------------------------------------------------- version read
class TestVersionDerived:
    """The half of the capability set the version string does settle."""

    def test_capabilities_match_the_reported_firmware(
        self, client: Ultimate64Client
    ) -> None:
        caps = client.capabilities
        assert caps.firmware_version, "device reported no firmware_version"
        assert caps.generation in ("ultimate", "cbm")
        # writemem_post_safe is version-derivable on both lines.
        assert isinstance(caps.writemem_post_safe, bool)
        assert caps.runner_wedge_possible is not caps.writemem_post_safe

    def test_threshold_follows_the_capability_not_the_string(
        self, client: Ultimate64Client
    ) -> None:
        caps = client.capabilities
        expected = 48 if caps.writemem_post_safe else 128
        assert client.write_mem_query_threshold == expected


# ------------------------------------------------- readmem bounds (#760)
class TestReadmemBounds:
    """``length=0`` became 400 when readmem stopped using ``new[]``.

    The old handler answered 200 with an empty body. ``malloc_allocate``
    returns NULL for a zero-size request, so keeping length=0 valid would
    turn a well-formed request into a spurious 500 — hence the 400.
    """

    def test_the_client_guard_refuses_before_the_wire(
        self, client: Ultimate64Client
    ) -> None:
        """``read_mem`` never sends length 0, so it cannot measure the firmware."""
        with pytest.raises(ValueError):
            client.read_mem(0x0400, 0)

    def test_the_device_answers_a_zero_length_request(
        self, client: Ultimate64Client
    ) -> None:
        """The probe sends the request itself and records what came back."""
        derived = client.capabilities.readmem_rejects_zero_length
        observed = client.probe_readmem_zero_length()
        assert observed is not None, "device answer was inconclusive"
        # The version-derived grade (True from 3.15a, None on a bare 3.15)
        # must agree with the device wherever it claimed an answer (#644).
        if derived is not None:
            assert observed is derived
        assert client.capabilities.readmem_rejects_zero_length is observed


# --------------------------------------- UCI socket read length ceiling (#802)
_UCI_CATEGORY = "C64 and Cartridge Settings"
_UCI_ITEM = "Command Interface"


@pytest.mark.skipif(
    not _ALLOW_MUTATE,
    reason="U64_ALLOW_MUTATE not set — the fixture enables Command Interface",
)
class TestSocketReadCeiling:
    """3.15 raised the accepted read length to 1472 and split the reply.

    Before #802 a ``READ_SOCKET`` for more than one reply block's worth was
    refused; after it, the payload comes back over Data More blocks with the
    *total* length in the first block's header.  ``uci_socket_read`` drains
    those blocks above 253 bytes (#420); these two tests are its device
    check.  Post-safe Ultimate-line devices only: see the module docstring.
    """

    @pytest.fixture(scope="class")
    def uci(self, client: Ultimate64Client):
        """The transport with the Command Interface enabled in RAM (#644).

        Same precondition handling as ``TestSocketLifetime``: read the
        item's default, enable, reset, settle; teardown resets and writes
        the default back.  The first UCI routine after the enable may time
        out (#658); nothing here retries it.
        """
        import time

        from c64_test_harness import uci_network as un
        from live_fixture_teardown import (
            attempt_steps,
            read_restore_defaults,
            restore_default_steps,
        )

        caps = client.capabilities
        if caps.generation != "ultimate" or not caps.writemem_post_safe:
            pytest.skip(
                f"post-safe Ultimate line only: {caps.generation} fw {caps.firmware_version} is "
                "not a post-safe Ultimate-line device"
            )
        plan = read_restore_defaults(client, {_UCI_CATEGORY: [_UCI_ITEM]})
        failures: list = []
        try:
            un.enable_uci(client)
            client.reset()
            time.sleep(3.0)
            yield Ultimate64Transport(host=_HOST or "", client=client)
        finally:
            failures = attempt_steps([
                ("client.reset()", client.reset),
                *restore_default_steps(client, plan),
            ])
        raise_teardown_failures("TestSocketReadCeiling uci teardown", failures)

    @pytest.mark.parametrize("size", [100, 253, 895, NET_MAX_SOCKET_READ])
    def test_read_socket_accepts_a_length_above_one_block(
        self, uci: Ultimate64Transport, size: int
    ) -> None:
        """A datagram of *size* comes back whole through ``uci_socket_read``.

        100 and 253 take the single-block routine (the regression control);
        895 is two bytes into a continuation block (894 is refused locally
        on a 3.15 grade, which cannot show #802) and 1472 two blocks
        (893 + 579).  Assumes a 1500-byte MTU on every hop between host and
        device (1472 is the largest unfragmented IPv4 UDP payload), and a C64
        at 1 MHz with Turbo Control Off -- the bench baseline -- since the
        routine is the plain one, not ``turbo_safe``.
        """
        datagram = _pattern(size)
        assert _round_trip(uci, datagram, size, turbo_safe=False) == datagram

    @pytest.mark.skipif(
        not _ALLOW_MUTATE,
        reason="U64_ALLOW_MUTATE not set -- this test changes CPU speed",
    )
    def test_a_1472_byte_read_at_48_mhz_with_turbo_safe(
        self, uci: Ultimate64Transport, client: Ultimate64Client
    ) -> None:
        """The fenced multi-block routine at 48 MHz (#479 finding 3 is the
        1 MHz timeout; this is the speed the fence exists for).  Writes
        ``Turbo Control`` / ``CPU Speed`` and puts both back to the device's
        defaults afterwards.  Same MTU assumption as above."""
        datagram = _pattern(NET_MAX_SOCKET_READ)
        set_turbo_mhz(client, 48)
        try:
            time.sleep(0.3)
            got = _round_trip(uci, datagram, NET_MAX_SOCKET_READ, turbo_safe=True)
        finally:
            restore_speed_defaults(client)
        assert got == datagram

    def test_894_reads_whole_where_the_grade_is_multiblock_true(
        self, uci: Ultimate64Transport, client: Ultimate64Client
    ) -> None:
        """The boundary check (#644): a grade of ``True`` -- from the
        ``3.15a`` string, or recorded by an earlier whole read above 893 in
        this class on a bare ``3.15`` -- must really take 894, the length a
        build without #802 never drains.  Skips while the grade is not
        ``True`` (the library refuses 894 then)."""
        if client.capabilities.uci_socket_read_multiblock is not True:
            pytest.skip("grade is not True on this device")
        datagram = _pattern(894)
        assert _round_trip(uci, datagram, 894, turbo_safe=False) == datagram

    def test_the_firmware_refuses_a_read_above_its_ceiling(
        self, uci: Ultimate64Transport
    ) -> None:
        """1473 draws ``82,PARAMETER(S) OUT OF RANGE`` and an empty reply.

        ``uci_socket_read`` refuses 1473 before touching the device, so this
        drives the routine directly.
        """
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((_HOST, 80))
            host_ip = probe.getsockname()[0]
        sid = uci_udp_connect(uci, host_ip, 9)
        try:
            uci.write_memory(_DATA_ADDR, bytes([sid]))
            code = build_socket_read(
                _DATA_ADDR, max_len=NET_MAX_SOCKET_READ + 1, multi_block=True,
            )
            _execute_uci_routine(uci, code)
            drained = uci.read_memory(_RESP_LEN_ADDR, 2)
            status = _read_status_string(uci)
        finally:
            uci_socket_close(uci, sid)
        assert status.startswith("82"), status
        assert drained[0] | (drained[1] << 8) == 0


def _pattern(n: int) -> bytes:
    return bytes((i * 7 + 3) & 0xFF for i in range(n))


def _round_trip(uci: Ultimate64Transport, datagram: bytes, max_len: int, *,
                turbo_safe: bool) -> bytes:
    """Send *datagram* from the host to a UCI UDP socket and read it back.

    The C64 writes one small datagram first, so the host learns which port
    to answer; the reply is then read with one ``uci_socket_read``.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((_HOST, 80))
        host_ip = probe.getsockname()[0]
    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    listener.bind(("", 0))
    listener.settimeout(5.0)
    sid = None
    try:
        sid = uci_udp_connect(uci, host_ip, listener.getsockname()[1],
                              turbo_safe=turbo_safe)
        uci_socket_write(uci, sid, b"hello", turbo_safe=turbo_safe)
        _, c64_addr = listener.recvfrom(64)
        listener.sendto(datagram, c64_addr)
        time.sleep(0.5)
        return uci_socket_read(uci, sid, max_len, turbo_safe=turbo_safe)
    finally:
        if sid is not None:
            uci_socket_close(uci, sid, turbo_safe=turbo_safe)
        listener.close()


# ----------------------------------------- UCI socket lifetime (#808)
#: A handle the network target never handed out.  lwip numbers its sockets
#: from 0 up to MEMP_NUM_NETCONN (16 in the firmware's lwipopts.h), so no
#: OPEN can return this; a READ_SOCKET on it takes the ``owns_socket``
#: refusal -- the control the reset case is compared against.
_NEVER_OPENED = 0xC8


@pytest.mark.skipif(
    not _ALLOW_MUTATE,
    reason="U64_ALLOW_MUTATE not set — socket-lifetime probes reset the C64",
)
class TestSocketLifetime:
    """#808 made the UCI network target own its sockets.

    At bce4535e (``software/io/network/network_target.cc``, PR #814) the
    target keeps a table of the sockets it opened, sized to every socket lwip
    can create (``NET_MAX_SOCKETS`` 16 = ``MEMP_NUM_NETCONN``); a C64 reset
    closes them all (``c64_reset`` -> ``close_all_sockets``), and a READ,
    WRITE or CLOSE on a handle not in the table answers ``EBADF`` without
    touching lwip.  There is no eviction: an OPEN past lwip's limit fails
    with ``85,ERROR OPENING SOCKET``.  Exhausting lwip is not probed here --
    the device's own HTTP server needs a socket per REST request.

    So a handle does not outlive a C64 reset, and the reset that
    ``_execute_uci_routine`` issues after a routine timeout (#313) ends every
    socket the caller held.  Keys on ``writemem_post_safe``, a proxy for the
    firmware line (``uci_sockets_close_on_reset`` grades ``True`` from the
    ``3.15a`` string but is ``None`` on a bare ``3.15``, so it cannot be
    the key on every build).  Runs on any post-safe Ultimate-line device, the
    C64 Ultimate hardware on a 3.15a build included; stock 1.1.0 is not probed.
    """

    @pytest.fixture(scope="class")
    def uci(self, client: Ultimate64Client):
        """``(transport, host_ip)`` with the Command Interface on and no sockets."""
        import socket as pysocket
        import time

        from c64_test_harness import uci_network as un
        from c64_test_harness.backends.ultimate64 import Ultimate64Transport
        from live_fixture_teardown import (
            attempt_steps,
            read_restore_defaults,
            restore_default_steps,
        )

        caps = client.capabilities
        if caps.generation != "ultimate" or not caps.writemem_post_safe:
            # writemem_post_safe is a proxy for the firmware line: the field
            # that is the real cause, uci_sockets_close_on_reset, is None on a
            # bare "3.15" (the string cannot tell), so the test keys on the
            # grade and measures the behaviour itself.
            pytest.skip(
                f"needs a post-safe Ultimate-line device (proxy for the "
                f"firmware line; uci_sockets_close_on_reset is not graded on every build): "
                f"{caps.generation} fw {caps.firmware_version}"
            )
        plan = read_restore_defaults(client, {_UCI_CATEGORY: [_UCI_ITEM]})
        transport = Ultimate64Transport(host=_HOST or "", client=client)
        probe = pysocket.socket(pysocket.AF_INET, pysocket.SOCK_DGRAM)
        try:
            probe.connect((_HOST, 80))
            host_ip = probe.getsockname()[0]
        finally:
            probe.close()
        failures: list = []
        try:
            un.enable_uci(client)
            client.reset()          # also closes any socket a previous lane left
            time.sleep(3.0)
            yield transport, host_ip
        finally:
            failures = attempt_steps([
                ("client.reset()", client.reset),
                *restore_default_steps(client, plan),
            ])
        raise_teardown_failures("TestSocketLifetime uci teardown", failures)

    @staticmethod
    def _listener():
        import socket as pysocket

        s = pysocket.socket(pysocket.AF_INET, pysocket.SOCK_DGRAM)
        s.bind(("0.0.0.0", 0))
        s.settimeout(1.5)
        return s

    @staticmethod
    def _received(listener) -> bytes | None:
        import socket as pysocket

        try:
            return listener.recv(64)
        except pysocket.timeout:
            return None

    def test_sockets_do_not_survive_a_c64_reset(self, client, uci) -> None:
        import time

        from c64_test_harness import uci_network as un

        transport, host_ip = uci
        listener = self._listener()
        try:
            port = listener.getsockname()[1]
            sock = un.uci_udp_connect(transport, host_ip, port)
            un.uci_socket_write(transport, sock, b"before")
            assert self._received(listener) == b"before", (
                "the freshly opened socket did not deliver: the probe has no "
                "positive control"
            )
            # The instrument must tell the two apart before it is trusted.
            assert un.uci_socket_read(transport, sock, 16) == b""
            with pytest.raises(un.UCISocketNotOwnedError):
                un.uci_socket_read(transport, _NEVER_OPENED, 16)

            client.reset()
            time.sleep(3.0)

            # Write first: no failing read may leave a reply behind for it.
            with pytest.raises(un.UCISocketNotOwnedError):
                un.uci_socket_write(transport, sock, b"after")
            assert self._received(listener) is None, (
                f"handle {sock} still delivered a datagram after a C64 reset"
            )
            with pytest.raises(un.UCISocketNotOwnedError):
                un.uci_socket_read(transport, sock, 16)
        finally:
            listener.close()

    def test_closing_one_socket_leaves_the_others_open(self, client, uci) -> None:
        from c64_test_harness import uci_network as un

        transport, host_ip = uci
        listener = self._listener()
        socks: list[int] = []
        try:
            port = listener.getsockname()[1]
            socks = [un.uci_udp_connect(transport, host_ip, port) for _ in range(3)]
            assert len(set(socks)) == 3, f"three OPENs returned {socks}"

            un.uci_socket_close(transport, socks[1])

            with pytest.raises(un.UCISocketNotOwnedError):
                un.uci_socket_read(transport, socks[1], 16)
            for n, sock in ((0, socks[0]), (2, socks[2])):
                payload = f"open{n}".encode()
                un.uci_socket_write(transport, sock, payload)
                assert self._received(listener) == payload, (
                    f"socket {n} (handle {sock}) stopped delivering when "
                    f"handle {socks[1]} was closed"
                )
        finally:
            for sock in (socks[0], socks[2]) if len(socks) == 3 else ():
                try:
                    un.uci_socket_close(transport, sock)
                except Exception:  # noqa: BLE001 -- the fixture's reset closes it anyway
                    pass
            listener.close()
