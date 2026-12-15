"""SocketDMA client for the Ultimate 64 binary protocol on TCP port 64.

The U64 firmware exposes a binary command channel on TCP/64 distinct from the
REST API.  It covers capabilities the REST API does not — keyboard injection,
REU writes, Kernal patching, raw RESET, DMA load/jump — and is the source of
truth for the LAN identify reply on UDP/64.

Wire format (confirmed against ``software/network/socket_dma.cc``):

* request: 2-byte LE opcode + 2-byte LE length + payload
* the special ``MOUNT_IMG``/``RUN_IMG``/``RUN_CRT`` opcodes prepend an
  additional 1-byte high-order length byte (24-bit length); none of those
  are exposed by this client today
* response: opcode-specific.  ``AUTHENTICATE`` returns 1 byte (1 = ok,
  0 = fail, then the device sleeps 1s and disconnects).  ``IDENTIFY``
  returns 1 length byte + an ASCII title.  Most other opcodes have no
  reply and the only confirmation is that the connection stays open.

Authentication (opcode 0xFF1F) was added in firmware 3.12.  When a network
password is configured, *every* connection must authenticate first or the
device closes the socket.
"""
from __future__ import annotations

from .._address import refuse_bool_address

import json
import socket
import struct
import time
from typing import Optional

from .ultimate64_client import Ultimate64Error

try:  # device_lock needs fcntl — absent on Windows, optional everywhere
    from .device_lock import advisory_lock_check as _advisory_lock_check

    _HAS_DEVICE_LOCK = True
except Exception:  # pragma: no cover - exercised only without fcntl
    _HAS_DEVICE_LOCK = False

__all__ = [
    "IDLE_RECONNECT_SECONDS",
    "REU_WRITE_MAX_CHUNK",
    "SocketDMAClient",
    "SocketDMAIdentifyUDP",
]


_CMD_DMA = 0xFF01
_CMD_DMARUN = 0xFF02
_CMD_KEYB = 0xFF03
_CMD_RESET = 0xFF04
_CMD_DMAWRITE = 0xFF06
_CMD_REUWRITE = 0xFF07
_CMD_KERNALWRITE = 0xFF08
_CMD_DMAJUMP = 0xFF09
_CMD_IDENTIFY = 0xFF0E
_CMD_AUTHENTICATE = 0xFF1F

#: Maximum REU data bytes in a single REUWRITE command: the 16-bit command
#: length field covers the whole payload, and the payload leads with a
#: 3-byte offset, so at most ``0xFFFF - 3`` data bytes fit per command.
REU_WRITE_MAX_CHUNK = 0xFFFF - 3

#: The REU address space is 24-bit (16 MB).
_REU_ADDRESS_SPACE = 0x1000000

#: Opcodes that only interrogate the device.  Everything else on this
#: channel writes memory, injects keys, or resets the machine, and so
#: gets the advisory device-lock check (issue #136).
_READ_ONLY_OPCODES = frozenset({_CMD_IDENTIFY, _CMD_AUTHENTICATE})

#: Human-readable opcode names for the advisory-check message.
_OPCODE_NAMES = {
    _CMD_DMA: "SocketDMA DMA",
    _CMD_DMARUN: "SocketDMA DMARUN",
    _CMD_KEYB: "SocketDMA KEYB",
    _CMD_RESET: "SocketDMA RESET",
    _CMD_DMAWRITE: "SocketDMA DMAWRITE",
    _CMD_REUWRITE: "SocketDMA REUWRITE",
    _CMD_KERNALWRITE: "SocketDMA KERNALWRITE",
    _CMD_DMAJUMP: "SocketDMA DMAJUMP",
}

#: Worst-case REUWRITE drain rate used to scale the completion-barrier
#: timeout.  Live-measured on C64U fw 1.1.0 (2026-07-21): a 96 KiB burst
#: drains in 0.4-19 s depending on what the firmware is doing, i.e. down
#: to ~5 KiB/s; 4 KiB/s adds margin.  This is a timeout ceiling, not a
#: wait — the barrier returns as soon as the reply arrives.
_REU_DRAIN_FLOOR_BPS = 4096.0

#: Firmware from the 2026-05-10 commit fdb521a5 on (the v3.15 line, the
#: U64E's fork builds included) closes a SocketDMA connection that has been idle
#: for more than one second: ``socket_dma.cc`` sets ``SO_RCVTIMEO = 1 s``
#: on every accepted socket and the command loop ``break``s (and closes)
#: as soon as a ``recv`` returns ``<= 0`` (measured on the U64E
#: 2026-09-05: IDENTIFY after a 0.90 s gap answered 3/3, after 1.00 s the
#: peer had closed 3/3).  v3.14d and the C64U's 1.1.0 predate that commit
#: and set no socket timeout, so they never close an idle connection.  A
#: client that reuses one connection across commands therefore has to
#: reopen it before the next command whenever it has been idle for about
#: that long; this is the default :class:`SocketDMAClient`
#: ``idle_reconnect`` threshold, kept under the firmware's timer with
#: margin for transit.  It is not gated on the firmware version: on the
#: older firmware the reconnect is a no-harm default -- one TCP handshake
#: (plus ``authenticate`` when a password is set) per command that
#: follows an idle gap, and nothing else changes.
IDLE_RECONNECT_SECONDS = 0.8

#: The firmware's own idle timer, for messages.
_FIRMWARE_IDLE_CLOSE_SECONDS = 1.0



class _SendFailed(Ultimate64Error):
    """A command's bytes may have been partly sent (the socket is closed)."""


def _refuse_span_past_ffff(address: int, nbytes: int) -> None:
    """Refuse a write whose bytes would not all land in ``$0000-$FFFF``.

    Called before a connection is opened or a byte is sent, so a refused
    span costs nothing on the wire (same message as the transport's
    ``write_memory`` check).
    """
    if address + nbytes > 0x10000:
        raise ValueError(
            f"span of {nbytes} bytes at ${address:04X} is outside "
            f"$0000-$FFFF; refused before any byte was sent"
        )


class SocketDMAClient:
    """Client for the U64 SocketDMA binary protocol on TCP 64.

    Use as a context manager to open the socket once and reuse it across
    several commands.  When used outside ``with``, each public method opens
    and closes its own connection; this is convenient for one-shot calls
    but slow for chained operations because every connect re-authenticates.

    A reused connection is not held open by the device: firmware from
    fdb521a5 on (v3.15, the U64E fork) closes it after one second without
    a command (:data:`IDLE_RECONNECT_SECONDS`; v3.14d / 1.1.0 never do,
    where the reconnect is merely a spare handshake), and a command sent into the closed
    socket is never read -- the send may even succeed, and only the next
    reply-bearing command (``IDENTIFY``) fails with "connection closed by
    peer" (issue #223).  So before every command the client checks how
    long the connection has been idle and, at ``idle_reconnect`` seconds
    or more, closes and reopens it first (re-authenticating when a
    password is configured).  ``idle_reconnect=None`` disables that and
    leaves the failure to the caller.
    """

    def __init__(
        self,
        host: str,
        port: int = 64,
        password: Optional[str] = None,
        timeout: float = 5.0,
        *,
        idle_reconnect: Optional[float] = IDLE_RECONNECT_SECONDS,
    ) -> None:
        self._host = host
        self._port = port
        self._password = password
        self._timeout = timeout
        if idle_reconnect is not None and idle_reconnect <= 0:
            raise ValueError(f"idle_reconnect must be > 0 or None, got {idle_reconnect!r}")
        self._idle_reconnect = idle_reconnect
        self._sock: Optional[socket.socket] = None
        self._authenticated = False
        self._last_io = 0.0
        #: Connections reopened because the previous one had been idle
        #: for ``idle_reconnect`` seconds or more (diagnostics/tests).
        self.idle_reconnects = 0

    @property
    def idle_reconnect(self) -> Optional[float]:
        """Idle threshold (seconds) at which a reused connection is reopened."""
        return self._idle_reconnect

    @property
    def idle_seconds(self) -> Optional[float]:
        """Seconds since the last byte sent or received on the open
        connection, or ``None`` when no connection is open."""
        if self._sock is None:
            return None
        return time.monotonic() - self._last_io

    def _touch(self) -> None:
        self._last_io = time.monotonic()

    def __enter__(self) -> "SocketDMAClient":
        self._connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
                self._authenticated = False

    def _connect(self) -> None:
        if self._sock is not None:
            return
        try:
            sock = socket.create_connection(
                (self._host, self._port), timeout=self._timeout
            )
        except OSError as exc:
            raise Ultimate64Error(
                f"SocketDMA connect to {self._host}:{self._port} failed: {exc}"
            ) from exc
        sock.settimeout(self._timeout)
        self._sock = sock
        self._authenticated = False
        self._touch()
        if self._password is not None:
            self.authenticate()

    def _ensure_connected(self) -> socket.socket:
        if (
            self._sock is not None
            and self._idle_reconnect is not None
            and time.monotonic() - self._last_io >= self._idle_reconnect
        ):
            # The firmware has (or is about to have) closed this socket
            # from its side; a command written into it would be lost.
            self.close()
            self.idle_reconnects += 1
        if self._sock is None:
            self._connect()
        assert self._sock is not None
        return self._sock

    def _send(self, opcode: int, payload: bytes = b"") -> None:
        if _HAS_DEVICE_LOCK and opcode not in _READ_ONLY_OPCODES:
            _advisory_lock_check(
                self._host,
                _OPCODE_NAMES.get(opcode, f"SocketDMA opcode {opcode:#06x}"),
            )
        if len(payload) > 0xFFFF:
            raise Ultimate64Error(
                f"SocketDMA payload too large: {len(payload)} bytes (max 65535)"
            )
        sock = self._ensure_connected()
        header = struct.pack("<HH", opcode, len(payload))
        # A large command's ``sendall`` cannot finish until the device has
        # taken most of it (the host buffers about its send buffer, and
        # 1.1.0's lwIP window is 7300 B), and the socket timeout bounds the
        # whole call.  So the timeout scales with the payload at the
        # barrier's drain floor.  On the C64U (fw 1.1.0, 2026-10-09) the
        # first 1 MB REUWRITE timed out at the flat 5 s; whether the REU
        # drain or the WiFi/VPN path was slow was not measured, and the
        # budget covers either down to ~3 KiB/s.  A blocking client
        # (``timeout=None``) needs no budget; a timeout a caller already
        # stretched (the barrier's IDENTIFY) is never shortened, and the
        # prior value is put back afterwards.
        prior = sock.gettimeout()
        budget = (
            None if self._timeout is None
            else self._timeout + len(payload) / _REU_DRAIN_FLOOR_BPS
        )
        stretch = budget is not None and prior is not None and budget > prior
        try:
            if stretch:
                sock.settimeout(budget)
            sock.sendall(header + payload)
            if stretch:
                sock.settimeout(prior)
        except OSError as exc:
            self.close()
            raise _SendFailed(f"SocketDMA send failed: {exc}") from exc
        except BaseException:
            # A command cut off part-way leaves the stream desynchronised.
            self.close()
            raise
        self._touch()

    def _recv_exact(self, n: int) -> bytes:
        # A reply is always read right after the command that asked for
        # it, so no idle check here: reopening the socket between a send
        # and its reply would lose the reply.
        if self._sock is None:
            self._connect()
        sock = self._sock
        assert sock is not None
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = sock.recv(n - len(buf))
            except OSError as exc:
                raise Ultimate64Error(f"SocketDMA recv failed: {exc}") from exc
            if not chunk:
                idle = time.monotonic() - self._last_io
                self.close()
                raise Ultimate64Error(
                    "SocketDMA connection closed by peer (the firmware drops "
                    f"a connection idle for >{_FIRMWARE_IDLE_CLOSE_SECONDS:g} s"
                    f" -- this one was idle {idle:.2f} s before the last "
                    "command; otherwise an authentication failure or a "
                    "password is required)"
                )
            buf.extend(chunk)
            self._touch()
        return bytes(buf)

    # ---- protocol ops ------------------------------------------------

    def authenticate(self) -> None:
        """Send 0xFF1F with the configured password.

        The device replies with a single byte: 1 = success, 0 = failure.  On
        failure the firmware sleeps ~1s before closing the socket; callers
        should treat repeated failures as expensive.
        """
        if self._password is None:
            raise Ultimate64Error(
                "SocketDMA authenticate() called without a password configured"
            )
        payload = self._password.encode("ascii")
        # Open socket without recursive auth attempt.
        if self._sock is None:
            try:
                sock = socket.create_connection(
                    (self._host, self._port), timeout=self._timeout
                )
            except OSError as exc:
                raise Ultimate64Error(
                    f"SocketDMA connect to {self._host}:{self._port} failed: {exc}"
                ) from exc
            sock.settimeout(self._timeout)
            self._sock = sock
            self._touch()
        self._send(_CMD_AUTHENTICATE, payload)
        reply = self._recv_exact(1)
        if reply[0] != 1:
            self.close()
            raise Ultimate64Error("SocketDMA authentication rejected by device")
        self._authenticated = True

    def identify(self) -> dict:
        """Send 0xFF0E IDENTIFY; return device-info dict.

        The TCP IDENTIFY response is a single length-prefixed ASCII title
        string (NOT the JSON form — JSON identify is UDP-only).  We return
        ``{"title": <str>}`` for parity with the UDP variant.
        """
        opened = self._sock is None
        try:
            self._send(_CMD_IDENTIFY)
            length = self._recv_exact(1)[0]
            title = self._recv_exact(length).decode("ascii", errors="replace") if length else ""
            return {"title": title}
        finally:
            if opened:
                self.close()

    def reset(self) -> None:
        """Send 0xFF04 RESET (recoverable; equivalent to the menu reset)."""
        opened = self._sock is None
        try:
            self._send(_CMD_RESET)
        finally:
            if opened:
                self.close()

    def inject_keys(self, text: str) -> None:
        """Send 0xFF03 KEYB with the text payload.

        The caller is responsible for PETSCII encoding — this method writes
        the bytes verbatim.  The firmware DMAs them into ``$0277`` and sets
        the count at ``$00C6``; the C64 keyboard buffer is 10 bytes, so do
        not send more than 10 codes per call without pacing.  The keys are
        written starting at ``$0277`` and must fit within ``$0000-$FFFF``:
        a longer payload raises ``ValueError`` before a connection is
        opened or any byte is sent.
        """
        payload = text.encode("ascii") if isinstance(text, str) else bytes(text)
        if not payload:
            return
        _refuse_span_past_ffff(0x0277, len(payload))
        opened = self._sock is None
        try:
            self._send(_CMD_KEYB, payload)
        finally:
            if opened:
                self.close()

    def reu_write(self, offset: int, data: bytes, *, sync: bool = True) -> None:
        """Send 0xFF07 REUWRITE: 3-byte LE offset (24-bit) + data.

        The firmware reads only 3 bytes of offset (REU is 16 MB max).

        A single command carries at most :data:`REU_WRITE_MAX_CHUNK` data
        bytes (the 16-bit length field covers the 3-byte offset prefix +
        data).  Larger payloads are transparently split into sequential
        commands with advancing offsets, all on one connection.

        ``REUWRITE`` itself has no per-command ack, so with ``sync=True``
        (the default) the method finishes with an in-band ``IDENTIFY``
        completion barrier: the firmware services commands on a
        connection strictly in order, so once the identify reply arrives
        every preceding write has been applied.  Without the barrier a
        read-back started right after this method returns races the
        firmware's socket drain and can observe stale REU contents
        (live-observed on C64U fw 1.1.0, 2026-07-21: a 96 KiB write
        takes 0.4-19 s to drain depending on firmware load; the barrier
        itself is that wait, with a recv timeout scaled by payload size
        at the worst-observed drain rate).  Pass ``sync=False`` only
        when a later same-connection command or barrier follows anyway.
        """
        # First, before the range check and the empty-data return (#357):
        # True would pass 0 <= offset and target REU offset 1.
        refuse_bool_address(offset, "REU offset")
        if not (0 <= offset <= 0xFFFFFF):
            raise Ultimate64Error(f"REU offset {offset:#x} out of range (24-bit)")
        if not data:
            return
        data = bytes(data)
        end = offset + len(data)
        if end > _REU_ADDRESS_SPACE:
            raise Ultimate64Error(
                f"REU write of {len(data)} bytes at {offset:#x} runs past the "
                f"16 MB REU address space (end {end:#x} > {_REU_ADDRESS_SPACE:#x})"
            )
        opened = self._sock is None
        try:
            for i in range(0, len(data), REU_WRITE_MAX_CHUNK):
                chunk = data[i : i + REU_WRITE_MAX_CHUNK]
                payload = struct.pack("<I", offset + i)[:3] + chunk
                try:
                    self._send(_CMD_REUWRITE, payload)
                except _SendFailed as exc:
                    # 1.1.0 writes the header's length into the REU even
                    # after a short read (socket_dma.cc readSocket /
                    # REUWRITE), so the tail of this range may hold stale
                    # load-buffer bytes.  Source-read, not measured.
                    raise _SendFailed(
                        f"{exc}; REU {offset + i:#08x}-"
                        f"{offset + i + len(chunk) - 1:#08x} may hold stale "
                        "bytes from a partly received command"
                    ) from exc
            if sync:
                # Drain time is erratic on C64U fw 1.1.0 — 0.4 s to 19 s
                # live-observed for the same 96 KiB burst — so the flat
                # client timeout is not enough for the barrier's recv.
                # Budget the worst observed rate (~5 KiB/s) with margin.
                if self._sock is not None and self._timeout is not None:
                    self._sock.settimeout(
                        self._timeout + len(data) / _REU_DRAIN_FLOOR_BPS
                    )
                try:
                    self.identify()
                except Ultimate64Error as exc:
                    raise Ultimate64Error(
                        "REUWRITE completion barrier (IDENTIFY) failed — the "
                        f"writes may not have been applied: {exc}"
                    ) from exc
                finally:
                    if self._sock is not None:
                        self._sock.settimeout(self._timeout)
        finally:
            if opened:
                self.close()

    def dma_load(self, address: int, data: bytes, run: bool = False) -> None:
        """Send 0xFF01 DMA (or 0xFF02 DMARUN if run=True).

        Payload is a 2-byte LE load address followed by program bytes.  When
        ``run=True`` the device starts execution immediately after load.

        The program bytes must lie wholly within ``$0000-$FFFF``: a span
        that ends past ``$FFFF`` raises ``ValueError`` before a connection
        is opened or any byte is sent.
        """
        # bool first (#357): True would load at $0001, the processor port.
        refuse_bool_address(address, "DMA load address")
        if not (0 <= address <= 0xFFFF):
            raise Ultimate64Error(f"DMA load address {address:#x} out of range")
        data = bytes(data)
        _refuse_span_past_ffff(address, len(data))
        payload = struct.pack("<H", address) + bytes(data)
        opcode = _CMD_DMARUN if run else _CMD_DMA
        opened = self._sock is None
        try:
            self._send(opcode, payload)
        finally:
            if opened:
                self.close()

    def dma_jump(self, address: int) -> None:
        """Send 0xFF09 DMAJUMP: 2-byte LE address."""
        # bool first (#357): True would jump the CPU to $0001.
        refuse_bool_address(address, "DMA jump address")
        if not (0 <= address <= 0xFFFF):
            raise Ultimate64Error(f"DMA jump address {address:#x} out of range")
        opened = self._sock is None
        try:
            self._send(_CMD_DMAJUMP, struct.pack("<H", address))
        finally:
            if opened:
                self.close()

    def dma_write(self, address: int, data: bytes) -> None:
        """Send 0xFF06 DMAWRITE: 2-byte LE address + data (no autostart).

        ``address + len(data)`` must not exceed ``$10000``; a longer span
        raises ``ValueError`` before a connection is opened or any byte is
        sent.
        """
        # bool first, before the empty-data return (#357): True would write
        # $0001, the processor port.
        refuse_bool_address(address, "DMA write address")
        if not (0 <= address <= 0xFFFF):
            raise Ultimate64Error(f"DMA write address {address:#x} out of range")
        data = bytes(data)
        if not data:
            return
        _refuse_span_past_ffff(address, len(data))
        opened = self._sock is None
        try:
            self._send(_CMD_DMAWRITE, struct.pack("<H", address) + bytes(data))
        finally:
            if opened:
                self.close()


class SocketDMAIdentifyUDP:
    """UDP/64 broadcast / unicast identify.

    The firmware listens on UDP port 64 for the same network identify probe
    used by Assembly64.  A request beginning with ``"json"`` returns a JSON
    object; any other request returns a comma-joined ASCII reply
    ``"<echoed>,<hostname>,<menu_header>"``.
    """

    @staticmethod
    def identify(
        host: str = "<broadcast>",
        timeout: float = 2.0,
        port: int = 64,
        probe: bytes = b"json",
    ) -> list[dict]:
        """Send a UDP identify probe and return device replies.

        With the default ``host="<broadcast>"`` this performs a broadcast on
        UDP/64 and waits ``timeout`` seconds, returning one dict per replier.
        For a single device pass its IP as ``host`` (still uses the generic
        broadcast socket so the response can come from any source address).
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if host == "<broadcast>":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                target = ("255.255.255.255", port)
            else:
                target = (host, port)
            sock.bind(("", 0))
            sock.settimeout(timeout)
            try:
                sock.sendto(probe, target)
            except OSError as exc:
                raise Ultimate64Error(
                    f"SocketDMA identify sendto {target} failed: {exc}"
                ) from exc

            replies: list[dict] = []
            while True:
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    break
                except OSError:
                    break
                replies.append(_parse_identify_reply(data, addr, probe))
            return replies
        finally:
            sock.close()


def _parse_identify_reply(data: bytes, addr: tuple, probe: bytes) -> dict:
    text = data.decode("ascii", errors="replace")
    if probe.startswith(b"json"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                obj.setdefault("source_addr", addr[0])
                return obj
        except (ValueError, json.JSONDecodeError):
            pass
    return {"raw": text, "source_addr": addr[0]}
