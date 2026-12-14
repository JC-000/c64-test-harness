"""VICE binary monitor transport -- persistent-connection backend.

Uses VICE's binary monitor protocol (-binarymonitor).  Provides:

- A single persistent TCP connection
- No write-size limitations
- Async breakpoint/stop events pushed by VICE
- ~0.08ms latency per command

Wire format is little-endian throughout.  See VICE documentation for the
full binary monitor protocol specification.

**One request does not always mean one response.** Most commands answer
with a single frame, and :meth:`BinaryViceTransport._send_and_recv`
models that: it matches on request id, validates the response type
against :data:`CMD_TO_RESPONSE_TYPE`, and returns the first match.
``CHECKPOINT_LIST`` does not fit — VICE replies with one
``CHECKPOINT_INFO`` (0x11) frame *per checkpoint*, every one carrying the
request's id, and only then the 0x14 frame holding the count.  A
single-response helper takes the first 0x11, sees a type it was not
expecting, and raises.

So a list-shaped command has to drain its own reply (see
:meth:`BinaryViceTransport.checkpoint_list`), and anyone adding one
should expect the same shape rather than assume ``_send_and_recv``
covers it.
"""

from __future__ import annotations

from .._address import refuse_bool_address

import itertools
import logging
import re
import socket
import struct
import threading
import time
from collections import deque
from typing import NamedTuple

from ..transport import ConnectionError, TimeoutError, TransportError

_log = logging.getLogger(__name__)

#: VICE 3.10 under-allocates every ``DISPLAY_GET`` response by exactly four
#: bytes.  ``monitor_binary.c:1273`` sizes the buffer as
#: ``4 + info_length + buffer_length``, accounting for the ``info_length``
#: field at ``:1278`` but not for the *second* four-byte field -- the
#: display-buffer length written at ``:1297``.  The reply therefore carries
#: four fewer pixel bytes than its own ``buffer_length`` claims (and VICE
#: writes four bytes past the end of its heap allocation on the way out).
#: See ``docs/vice_upstream_bugs.md`` bug 1.
DISPLAY_GET_SHORTFALL = 4

# ---------------------------------------------------------------------------
# Command IDs
# ---------------------------------------------------------------------------

CMD_MEM_GET = 0x01
CMD_MEM_SET = 0x02
CMD_CHECKPOINT_SET = 0x12
CMD_CHECKPOINT_DEL = 0x13
CMD_CHECKPOINT_LIST = 0x14
CMD_CONDITION_SET = 0x22
CMD_REGISTERS_GET = 0x31
CMD_REGISTERS_SET = 0x32
CMD_DUMP = 0x41
CMD_UNDUMP = 0x42
CMD_RESOURCE_GET = 0x51
CMD_RESOURCE_SET = 0x52
CMD_ADVANCE_INSTRUCTIONS = 0x71
CMD_KEYBOARD_FEED = 0x72
CMD_EXECUTE_UNTIL_RETURN = 0x73
CMD_BANKS_AVAILABLE = 0x82
CMD_REGS_AVAILABLE = 0x83
CMD_DISPLAY_GET = 0x84
CMD_CPUHISTORY_GET = 0x86
CMD_PALETTE_GET = 0x91
CMD_JOYPORT_SET = 0xA2
CMD_USERPORT_SET = 0xB2
CMD_EXIT = 0xAA
CMD_RESET = 0xCC

# Event / response types
EVENT_STOPPED = 0x62
EVENT_RESUMED = 0x63
RESPONSE_CHECKPOINT_INFO = 0x11

#: VICE emits this when the 6510 hits an illegal opcode and jams
#: (``e_MON_RESPONSE_JAM``, S ``monitor_binary.c:382-391``).  The protocol
#: manual (vice.texi, "JAM Response (0x61)") documents a 2-byte PC body,
#: and ``monitor_binary_ui_jam_dialog`` does fill one -- but 3.10 passes
#: ``length=0`` to ``monitor_binary_response`` (S ``monitor_binary.c:389``,
#: where STOPPED/RESUMED pass 2), which transmits ``length`` body bytes.
#: So on the wire the 3.10 frame is bodiless and the jammed address has to
#: be read back separately; a body, when a build sends one, is preferred.
#:
#: Found by the binary-monitor mapping, which noted that this client never
#: mentioned 0x61 at all: a jam was buffered as an unrecognised event and
#: never looked at, so a jammed program timed out on whatever assertion
#: came next instead of reporting that the CPU had stopped.  The event
#: queue makes that concrete — it is only ever drained by
#: :meth:`wait_for_stopped`, so on any path that does not call it a jam
#: notification sits there unread for the life of the transport.
RESPONSE_JAM = 0x61

# For the binary monitor protocol, each request command's response_type field
# echoes the command opcode for most commands.  Two exceptions: the
# Checkpoint commands (Set/Delete) reply with CHECKPOINT_INFO (0x11), and
# Registers Set replies with a Registers response (0x31).  This map lets
# _wait_for_response detect request_id collisions where an unrelated
# response carries the right id but the wrong payload shape, which would
# otherwise be silently parsed as the expected reply (issue #88-style
# corruption mode).
CMD_TO_RESPONSE_TYPE: dict[int, int] = {
    CMD_MEM_GET: 0x01,
    CMD_MEM_SET: 0x02,
    CMD_CHECKPOINT_SET: 0x11,
    CMD_CHECKPOINT_DEL: 0x13,
    CMD_CHECKPOINT_LIST: 0x14,
    CMD_CONDITION_SET: 0x22,
    CMD_REGISTERS_GET: 0x31,
    CMD_REGISTERS_SET: 0x31,
    CMD_DUMP: 0x41,
    CMD_UNDUMP: 0x42,
    CMD_RESOURCE_GET: 0x51,
    CMD_RESOURCE_SET: 0x52,
    CMD_ADVANCE_INSTRUCTIONS: 0x71,
    CMD_KEYBOARD_FEED: 0x72,
    CMD_EXECUTE_UNTIL_RETURN: 0x73,
    CMD_BANKS_AVAILABLE: 0x82,
    CMD_REGS_AVAILABLE: 0x83,
    CMD_DISPLAY_GET: 0x84,
    CMD_CPUHISTORY_GET: 0x86,
    CMD_PALETTE_GET: 0x91,
    CMD_JOYPORT_SET: 0xA2,
    CMD_USERPORT_SET: 0xB2,
    CMD_EXIT: 0xAA,
    CMD_RESET: 0xCC,
}

# Wire constants
STX = 0x02
API_VERSION = 0x02
REQUEST_HEADER_SIZE = 11
RESPONSE_HEADER_SIZE = 12
EVENT_REQUEST_ID = 0xFFFFFFFF


#: ``JOYPORT_ID_IO_SIMULATION`` (S ``joyport.h:36-83``: the 38th entry of an
#: enum whose order VICE promises not to change).  The value of
#: ``JoyPort1Device`` / ``JoyPort2Device`` when the device is attached.
JOYPORT_ID_IO_SIMULATION = 37


class ViceJoyportNotAttachedError(TransportError):
    """``inject_joystick`` on a VICE launched without the joyport device.

    Launch with ``ViceConfig(joyport_io_simulation=(2,))`` (or the port
    needed; ``True`` for both).
    """


class _Response(NamedTuple):
    """Parsed binary monitor response."""
    response_type: int
    error_code: int
    request_id: int
    body: bytes


class BinaryViceTransport:
    """C64Transport backed by VICE's binary monitor protocol.

    Maintains a single persistent TCP connection and uses the binary wire
    format for all communication.  Provides ~0.08ms latency per command,
    no write size limits, async breakpoint events, and non-destructive
    resume().

    **Every command halts the 6510** -- a memory read included -- at the
    next vsync, and it stays halted until :meth:`resume`.  A caller that
    polls memory while a program runs must resume between reads; use
    :func:`~c64_test_harness.memory.wait_for_memory` (issue #514).
    """

    #: Capability read by :func:`~c64_test_harness.memory.wait_for_memory`:
    #: a memory access leaves the CPU halted until :meth:`resume`.
    halts_cpu_on_access: bool = True

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 6502,
        timeout: float = 5.0,
        screen_base: int = 0x0400,
        # keybuf_addr / keybuf_count_addr are **not used by this
        # transport**: inject_keys() goes through CMD_KEYBOARD_FEED and
        # never writes $0277/$C6 itself.  They are kept rather than
        # removed because they are part of the documented HarnessConfig
        # surface and dropping a public constructor parameter would break
        # any consumer passing it.  Recorded here because their presence
        # reads as evidence that the keyboard path writes memory
        # directly, which it does not -- a reader who assumes otherwise
        # will mis-diagnose a lost keystroke as a failed write.
        keybuf_addr: int = 0x0277,
        keybuf_count_addr: int = 0x00C6,
        keybuf_max: int = 10,
        cols: int = 40,
        rows: int = 25,
        text_monitor_port: int = 0,
        memory_policy: "MemoryPolicy | None" = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.screen_base = screen_base
        self.keybuf_addr = keybuf_addr
        self.keybuf_count_addr = keybuf_count_addr
        self.keybuf_max = keybuf_max
        self._cols = cols
        self._rows = rows
        self._text_monitor_port = text_monitor_port

        from ..memory_policy import MemoryPolicy as _MemoryPolicy
        self._memory_policy: _MemoryPolicy = memory_policy or _MemoryPolicy.permissive()

        self._req_id = 0
        self._recv_buf = bytearray()  # partial-read carry-over (see _recv_exact)
        self._pending_header: bytes | None = None  # frame resume (see _recv_response)
        self._resume_generation = 0  # bumped by resume() et al.; tags queued events
        self._reg_map: dict[str, tuple[int, int]] = {}  # name -> (reg_id, size_bits)
        self._event_queue: deque[tuple[int, _Response]] = deque()  # (generation, resp)
        self._lock = threading.Lock()
        self._text_lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._text_sock: socket.socket | None = None

        self._connect()

    # ----- properties (C64Transport protocol) -----

    @property
    def screen_cols(self) -> int:
        return self._cols

    @property
    def screen_rows(self) -> int:
        return self._rows

    @property
    def memory_policy(self) -> "MemoryPolicy":
        """Active :class:`MemoryPolicy` for this transport.

        Set this to enforce allow-list/deny-list checks on every
        :meth:`write_memory` call.  The default is permissive (every
        write passes).
        """
        return self._memory_policy

    @memory_policy.setter
    def memory_policy(self, policy: "MemoryPolicy") -> None:
        from ..memory_policy import MemoryPolicy as _MemoryPolicy
        if not isinstance(policy, _MemoryPolicy):
            raise TypeError(
                f"memory_policy must be a MemoryPolicy, got {type(policy).__name__}"
            )
        self._memory_policy = policy

    # ----- connection management -----

    def _connect(self) -> None:
        """Open TCP connection to VICE binary monitor and initialise."""
        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._sock.settimeout(self.timeout)
            self._sock.connect((self.host, self.port))
        except OSError as e:
            raise ConnectionError(
                f"Cannot connect to VICE binary monitor at "
                f"{self.host}:{self.port}: {e}"
            ) from e

        # The first command triggers an auto-stop.  We drain those initial
        # events as part of the register-map initialisation.  If any
        # post-connect init step fails, close the socket(s) we opened so
        # a raising constructor doesn't leak a connected fd.
        try:
            self._init_register_map()

            if self._text_monitor_port > 0:
                self._connect_text_monitor()
        except BaseException:
            if self._text_sock is not None:
                try:
                    self._text_sock.close()
                except OSError:
                    pass
                self._text_sock = None
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None
            raise

    def _connect_text_monitor(self) -> None:
        """Open TCP connection to VICE text monitor for warp control.

        Retries for up to ``self.timeout`` seconds because the text monitor
        may become ready slightly after the binary monitor.  VICE's text
        monitor does not send a banner on connect — the first prompt only
        appears after a command is sent.
        """
        deadline = time.monotonic() + self.timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(self.timeout)
                sock.connect((self.host, self._text_monitor_port))
                self._text_sock = sock
                return
            except OSError as e:
                last_err = e
                try:
                    sock.close()
                except OSError:
                    pass
                time.sleep(0.5)
        raise ConnectionError(
            f"Cannot connect to VICE text monitor at "
            f"{self.host}:{self._text_monitor_port}: {last_err}"
        )

    #: A text-monitor prompt, ``(C:$e5cf) `` -- ``make_prompt`` in
    #: ``monitor/monitor.c``: memspace C/8/9/10/11 (``mon_memspace_string``)
    #: and the address.  The assembler's ``.xxxx  `` prompt is not matched;
    #: nothing here enters assembler mode.
    _TEXT_PROMPT_RE = re.compile(r"\((?:C|8|9|10|11):\$[0-9a-fA-F]{4}\) ?")
    #: Marker ids for :meth:`_text_command`; ``print`` of a 16-bit value.
    _TEXT_MARKERS = itertools.count(1)
    #: How long :meth:`_text_command` waits for a marker's answer before
    #: sending the marker again.
    _TEXT_NUDGE_INTERVAL = 0.05

    def _text_marker_exchange(self, marker_id: int, deadline: float) -> str:
        """Send ``p $marker``; return everything received before its answer.

        VICE (3.10) processes only the first line of a read that carries
        several; the rest wait until more data arrives, and that arrival
        then drains them (``monitor_network_get_command_line``).  So a
        marker that shared a read with an earlier line -- the command just
        before it, or an exchange that timed out -- goes unanswered until
        something else is sent.  The marker is therefore re-sent every
        :attr:`_TEXT_NUDGE_INTERVAL` until its answer arrives; surplus
        answers are discarded by the next exchange.  Always whole lines:
        a partial line leaves VICE blocked in ``recv`` on this socket,
        serving neither monitor, until a newline comes.  Never an empty
        line either: ``monitor_process`` repeats the last command for one.
        """
        assert self._text_sock is not None
        answer = f"\t{marker_id}\n"
        line = f"p ${marker_id:04x}\n".encode("ascii")
        buf = b""
        self._text_sock.sendall(line)
        nudge_at = time.monotonic() + self._TEXT_NUDGE_INTERVAL
        while True:
            text = buf.decode("ascii", errors="replace")
            at = text.find(answer)
            if at >= 0:
                return text[:at]
            now = time.monotonic()
            if now > deadline:
                raise TimeoutError(
                    f"VICE text monitor never answered marker {marker_id}; "
                    f"got {text[-120:]!r}"
                )
            if now >= nudge_at:
                self._text_sock.sendall(line)
                nudge_at = now + self._TEXT_NUDGE_INTERVAL
            self._text_sock.settimeout(
                max(0.001, min(nudge_at, deadline) - now)
            )
            try:
                chunk = self._text_sock.recv(4096)
            except socket.timeout:
                continue
            finally:
                self._text_sock.settimeout(self.timeout)
            if not chunk:
                raise ConnectionError("VICE text monitor closed connection")
            buf += chunk

    def _text_command(self, cmd: str) -> str:
        """Send a command to the text monitor and return its reply.

        The reply is the command's output with prompts removed.  Holds the
        binary lock as well (always taken first; nothing takes
        ``_text_lock`` before ``_lock``, so the order cannot invert).  A
        text command enters VICE's monitor, and the binary socket reports
        that entry as a bare Stopped event; issued from another thread
        during :meth:`_resume_confirmed`'s window it was read as a stale
        trap and resumed over (#516 round 3, 5/5).  The cost is that a text
        command waits for any binary exchange in flight, including a
        :meth:`wait_for_stopped` that holds the lock for its whole timeout;
        ``self.timeout`` starts once both locks are held, so that wait does
        not count against it.

        Like every monitor command it leaves the 6510 halted: VICE stays
        in its monitor loop after a text command until something resumes.
        """
        assert self._text_sock is not None
        # VICE transmits a prompt every time its monitor loop asks for
        # input (``uimon_in``, ``monitor/mon_util.c``) -- on entry, after
        # every text command, and after every *binary* command too, since
        # the same loop serves both sockets.  So stray ``(C:$xxxx) `` pile
        # up here, and "read up to the first prompt" took one for the
        # reply (get_warp() False ~18 in 65k calls under binary traffic,
        # #516).  So the command is framed by two markers, each
        # ``print $NNNN`` answering ``\tNNNN-in-decimal\n``, sent and
        # awaited one at a time (:meth:`_text_marker_exchange`):
        #
        # 1. marker A: everything before its answer -- strays, the entry
        #    prompt, leftovers of an exchange that timed out -- is
        #    discarded;
        # 2. the command;
        # 3. marker B: the reply is everything between A's answer and B's,
        #    with prompts and surplus answers to A removed.  VICE answers
        #    lines in order, so nothing else lands in between.
        with self._lock, self._text_lock:
            deadline = time.monotonic() + self.timeout
            first = next(self._TEXT_MARKERS) & 0xFFFF
            second = next(self._TEXT_MARKERS) & 0xFFFF
            self._text_marker_exchange(first, deadline)
            self._text_sock.sendall((cmd + "\n").encode("ascii"))
            reply = self._text_marker_exchange(second, deadline)
        reply = reply.replace(f"\t{first}\n", "")
        return self._TEXT_PROMPT_RE.sub("", reply)

    def _next_req_id(self) -> int:
        """Return an incrementing request ID (wraps at 32 bits)."""
        rid = self._req_id
        self._req_id = (self._req_id + 1) & 0xFFFFFFFF
        return rid

    # ----- low-level wire I/O -----

    def _recv_exact(self, n: int) -> bytes:
        """Read exactly *n* bytes from the socket, handling partial reads.

        On ``socket.timeout`` the bytes read so far are preserved in
        ``self._recv_buf`` so a retried call resumes the *same* read
        instead of dropping the partial data and leaving the wire
        desynced (the next parse would otherwise start mid-frame).
        ``wait_for_stopped``'s deadline loop relies on this: it catches
        the TimeoutError and retries ``_recv_response``.
        """
        assert self._sock is not None
        buf = self._recv_buf
        while len(buf) < n:
            try:
                chunk = self._sock.recv(n - len(buf))
            except socket.timeout as e:
                # Partial bytes stay in self._recv_buf for the retry.
                raise TimeoutError(
                    f"Timed out reading from VICE binary monitor "
                    f"(got {len(buf)}/{n} bytes)"
                ) from e
            except OSError as e:
                self._recv_buf = bytearray()
                raise ConnectionError(
                    f"Lost connection to VICE binary monitor: {e}"
                ) from e
            if not chunk:
                self._recv_buf = bytearray()
                raise ConnectionError(
                    f"VICE binary monitor closed connection "
                    f"(got {len(buf)}/{n} bytes)"
                )
            buf.extend(chunk)
        self._recv_buf = bytearray()
        return bytes(buf)

    def _recv_response(self) -> _Response:
        """Read one complete response/event from the wire.

        Resumable after a mid-frame timeout: a fully-read header is
        parked in ``self._pending_header`` so a retried call skips
        straight to the (partially buffered) body read rather than
        misinterpreting body bytes as a fresh header.
        """
        if self._pending_header is None:
            header = self._recv_exact(RESPONSE_HEADER_SIZE)
            # Bytes 0-1: STX, API version (validate)
            if header[0] != STX or header[1] != API_VERSION:
                raise TransportError(
                    f"Invalid response header: expected STX={STX:#x} API={API_VERSION:#x}, "
                    f"got {header[0]:#x} {header[1]:#x}"
                )
            self._pending_header = header
        else:
            header = self._pending_header
        body_length = struct.unpack_from("<I", header, 2)[0]
        response_type = header[6]
        error_code = header[7]
        request_id = struct.unpack_from("<I", header, 8)[0]

        body = self._recv_exact(body_length) if body_length > 0 else b""
        self._pending_header = None
        return _Response(response_type, error_code, request_id, body)

    def _send_command(self, cmd_type: int, body: bytes = b"") -> int:
        """Send a binary monitor command, return the request ID used."""
        assert self._sock is not None
        req_id = self._next_req_id()
        header = struct.pack(
            "<BBII",
            STX,
            API_VERSION,
            len(body),
            req_id,
        ) + bytes([cmd_type])
        # header is: STX(1) + API(1) + body_len(4) + req_id(4) + cmd(1) = 11
        try:
            self._sock.sendall(header + body)
        except OSError as e:
            raise ConnectionError(
                f"Failed to send command to VICE binary monitor: {e}"
            ) from e
        return req_id

    def _send_and_recv(self, cmd_type: int, body: bytes = b"") -> _Response:
        """Send a command and wait for its response, buffering any events.

        Every command type must have an entry in ``CMD_TO_RESPONSE_TYPE``
        so its response can be validated; an unmapped command raises
        :class:`TransportError` *before* anything hits the wire, so a
        newly-added command can't silently opt out of response validation.
        """
        expected_type = CMD_TO_RESPONSE_TYPE.get(cmd_type)
        if expected_type is None:
            raise TransportError(
                f"Command type {cmd_type:#x} has no entry in "
                f"CMD_TO_RESPONSE_TYPE; add one so its response can be "
                f"validated (see issue #88)"
            )
        with self._lock:
            req_id = self._send_command(cmd_type, body)
            return self._wait_for_response(req_id, expected_response_type=expected_type)

    def _wait_for_response(
        self,
        req_id: int,
        expected_response_type: int | None = None,
    ) -> _Response:
        """Read responses until we get the one matching *req_id*.

        Any unsolicited events (request_id == 0xFFFFFFFF) or responses
        for other request IDs are buffered in the event queue.

        If *expected_response_type* is given, raise :class:`TransportError`
        when a matched-id response carries a different ``response_type``.
        Without this, a colliding request_id would silently misroute a
        response (e.g. CHECKPOINT_INFO bytes parsed as MEM_GET data) — the
        failure shape behind issue #88.
        """
        while True:
            resp = self._recv_response()
            if resp.request_id == req_id:
                if resp.error_code != 0x00:
                    raise TransportError(
                        f"VICE binary monitor error {resp.error_code:#x} "
                        f"for command type {resp.response_type:#x} "
                        f"(req_id={req_id}), body={resp.body.hex()}"
                    )
                if (
                    expected_response_type is not None
                    and resp.response_type != expected_response_type
                ):
                    raise TransportError(
                        f"VICE binary monitor response_type mismatch for "
                        f"req_id={req_id}: expected {expected_response_type:#x}, "
                        f"got {resp.response_type:#x} (body={resp.body.hex()})"
                    )
                return resp
            # Unsolicited event or stale response — buffer it, tagged with
            # the current resume generation so wait_for_stopped can decide
            # whether to honour or discard it.
            self._event_queue.append((self._resume_generation, resp))

    # ----- register map initialisation -----

    def _init_register_map(self) -> None:
        """Query VICE for available registers and cache name -> (id, size_bits).

        Wire format per entry:
          item_size(1)  -- byte count of the rest of this entry
          reg_id(1)     -- register ID (1 byte, NOT 2)
          size_bits(1)  -- register width in bits (8 or 16)
          name_len(1)   -- length of the name string
          name(N)       -- ASCII register name
        """
        # memspace 0x00 = computer main memory
        body = bytes([0x00])
        resp = self._send_and_recv(CMD_REGS_AVAILABLE, body)

        data = resp.body
        if len(data) < 2:
            raise TransportError("Registers Available response too short")

        count = struct.unpack_from("<H", data, 0)[0]
        off = 2
        self._reg_map = {}
        for _ in range(count):
            if off >= len(data):
                break
            item_size = data[off]
            off += 1
            if off + item_size > len(data):
                break
            reg_id = data[off]
            size_bits = data[off + 1]
            name_len = data[off + 2]
            name = data[off + 3:off + 3 + name_len].decode("ascii", errors="replace")
            off += item_size
            self._reg_map[name.upper()] = (reg_id, size_bits)

    # ----- C64Transport interface -----

    def read_memory(self, addr: int, length: int) -> bytes:
        """Read *length* bytes starting at *addr*.

        The address space is 16-bit (``$0000``-``$FFFF``); a read that
        would run past ``$FFFF`` raises :class:`ValueError` rather than
        silently wrapping back to ``$0000``.  A ``bool`` address raises
        :class:`ValueError` before anything else (#352).

        Leaves the 6510 halted until :meth:`resume` -- deliberately, so a
        sequence of reads sees one consistent machine.  To wait on a value
        a running program will write, use
        :func:`~c64_test_harness.memory.wait_for_memory` (issue #514).
        """
        # bool subclasses int: True would read $0001, the 6510 processor
        # port.  Refused first, like the Ultimate 64 entry points (#340,
        # shared helper since #357).
        refuse_bool_address(addr, "read_memory address")
        if length <= 0:
            return b""
        if addr + length > 0x10000:
            raise ValueError(
                f"read of {length} bytes at ${addr:04x} runs past $FFFF "
                f"(ends at ${addr + length - 1:x}); the 6502 address "
                f"space is 16-bit and reads do not wrap"
            )

        result = bytearray()
        remaining = length
        current_addr = addr

        while remaining > 0:
            # end_addr is inclusive, and both fields are 16-bit.
            #
            # A single request may ask for at most 0xFFFF bytes, never
            # 0x10000.  VICE computes
            #     length = (endaddress + 1) - startaddress
            # into a uint32_t but returns it through write_uint16
            # (S monitor_binary.c:1637,1672), so a whole-address-space
            # request truncates the declared payload length to 0 -- the
            # data is all there (body_len 65538) but the response claims
            # zero bytes, and there is no way to tell that apart from a
            # genuinely empty read.  Splitting 64 KiB into 0xFFFF + 1
            # keeps every request inside what the field can express.
            chunk_size = min(remaining, 0x10000 - (current_addr & 0xFFFF), 0xFFFF)
            if chunk_size <= 0:
                chunk_size = min(remaining, 0xFFFF)

            end_addr = (current_addr + chunk_size - 1) & 0xFFFF
            start_lo = current_addr & 0xFFFF

            # side_effects(1) start(2) end(2) memspace(1) bank(2)
            body = struct.pack("<BHHBH", 0x00, start_lo, end_addr, 0x00, 0x00)
            resp = self._send_and_recv(CMD_MEM_GET, body)

            # Response body: length(2) + data(N)
            if len(resp.body) < 2:
                raise TransportError("Memory Get response too short")
            data_len = struct.unpack_from("<H", resp.body, 0)[0]
            data = resp.body[2:2 + data_len]
            if len(data) != chunk_size:
                raise TransportError(
                    f"Memory Get short read at ${current_addr:04x}: "
                    f"requested {chunk_size} bytes, got {len(data)} "
                    f"(data_len field={data_len}, body_len={len(resp.body)})"
                )
            result.extend(data)

            remaining -= len(data)
            current_addr += len(data)

        return bytes(result[:length])

    def write_memory(
        self,
        addr: int,
        data: bytes | list[int],
        *,
        override: str | None = None,
    ) -> None:
        """Write *data* bytes starting at *addr*.

        Routes through ``self.memory_policy.check_write`` before any byte
        crosses the wire — a violating write raises
        :class:`MemoryPolicyError`.  Pass ``override="<reason>"`` to
        bypass for a single call (logged at WARNING).  The default
        policy is permissive, so existing callers see no behaviour
        change.

        A write that would run past ``$FFFF`` raises :class:`ValueError`
        rather than silently wrapping back to ``$0000`` — wrapping could
        clobber page zero *after* the memory policy approved the
        un-wrapped range.  A ``bool`` address raises :class:`ValueError`
        before anything else, the memory policy included (#352).
        """
        # bool subclasses int: True would write $0001, the 6510 processor
        # port.  Refused first, like the Ultimate 64 entry points (#340,
        # shared helper since #357).
        refuse_bool_address(addr, "write_memory address")
        if isinstance(data, list):
            data = bytes(data)
        if not data:
            return
        if addr + len(data) > 0x10000:
            raise ValueError(
                f"write of {len(data)} bytes at ${addr:04x} runs past "
                f"$FFFF (ends at ${addr + len(data) - 1:x}); the 6502 "
                f"address space is 16-bit and writes do not wrap"
            )

        if not self._memory_policy.is_permissive():
            self._memory_policy.check_write(addr, len(data), override=override)

        remaining = data
        current_addr = addr

        while remaining:
            chunk_size = min(len(remaining), 0x10000 - (current_addr & 0xFFFF))
            if chunk_size <= 0:
                chunk_size = min(len(remaining), 0x10000)

            chunk = remaining[:chunk_size]
            end_addr = (current_addr + chunk_size - 1) & 0xFFFF
            start_lo = current_addr & 0xFFFF

            # side_effects(1) start(2) end(2) memspace(1) bank(2) data(N)
            body = struct.pack("<BHHBH", 0x00, start_lo, end_addr, 0x00, 0x00)
            body += chunk
            self._send_and_recv(CMD_MEM_SET, body)

            remaining = remaining[chunk_size:]
            current_addr += chunk_size

    def read_screen_codes(self) -> list[int]:
        """Read raw screen codes from screen memory."""
        total = self._cols * self._rows
        data = self.read_memory(self.screen_base, total)
        return list(data)

    def inject_keys(self, petscii_codes: list[int]) -> None:
        """Inject PETSCII key codes via the Keyboard Feed command."""
        if not petscii_codes:
            return
        # Keyboard Feed: length(1) + text(N)
        # The binary protocol length field is 1 byte, max 255
        for i in range(0, len(petscii_codes), 255):
            batch = petscii_codes[i:i + 255]
            body = bytes([len(batch)]) + bytes(batch)
            self._send_and_recv(CMD_KEYBOARD_FEED, body)

    def read_registers(self) -> dict[str, int]:
        """Read CPU registers, returning a dict with keys PC, A, X, Y, SP."""
        # memspace 0x00
        resp = self._send_and_recv(CMD_REGISTERS_GET, bytes([0x00]))
        return self._parse_register_response(resp.body)

    def inject_joystick(self, port: int, value: int) -> None:
        """Inject joystick state on VICE (the :class:`C64Transport` contract).

        ``port`` is 1 or 2 (the C64's control ports; port 2 is read at
        ``$DC00``, port 1 at ``$DC01``).  ``value`` is **active-high**:
        bits 0-4 = up/down/left/right/fire, bit set = pressed, as
        :meth:`C64Transport.inject_joystick` documents.  Bits 5-7 mean
        nothing to VICE and are dropped.

        VICE 3.10 differs from that contract in four ways; this method
        absorbs them (#558):

        * ``JOYPORT_SET`` takes a **0-based** port (``JOYPORT_1 = 0``,
          S ``joyport.h:102``), so the harness port is translated.
        * It writes the *I/O simulation* joyport device
          (``joyport_io_sim_set_out_lines``, S ``monitor.c:1445``), which is
          not attached by default -- a value sent without it reaches
          nothing.  The device is attached at launch by
          ``ViceConfig(joyport_io_simulation=(2,))`` (the listed ports); this
          method refuses with :class:`ViceJoyportNotAttachedError` when the
          port does not
          have it, and never attaches it behind the caller's back.
        * The simulated lines are raw CIA levels, **active-low**
          (``joyport_io_sim_read`` returns the stored byte), so the value is
          inverted before sending.
        * VICE refuses values above ``0xFF`` (S ``monitor.c:1411``); the
          value is checked here first.

        The state is held until the next call.
        """
        if isinstance(port, bool) or port not in (1, 2):
            raise ValueError(f"port must be 1 or 2, got {port!r}")
        if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 0xFF):
            raise ValueError(f"value must be a byte (0..0xFF), got {value!r}")
        attached = self.resource_get(f"JoyPort{port}Device")
        if attached != JOYPORT_ID_IO_SIMULATION:
            raise ViceJoyportNotAttachedError(
                f"inject_joystick: control port {port} has no I/O-simulation "
                f"joyport device (JoyPort{port}Device={attached!r}, needs "
                f"{JOYPORT_ID_IO_SIMULATION}); VICE would accept the write "
                f"and deliver it nowhere.  Launch with "
                f"ViceConfig(joyport_io_simulation=({port},)) (or True for "
                f"both ports).  If the option is already set, "
                f"extra_args or a user config (load_user_config) probably "
                f"replaced -controlport{port}device."
            )
        body = struct.pack("<HH", port - 1, (value ^ 0x1F) & 0xFF)
        self._send_and_recv(CMD_JOYPORT_SET, body)

    def read_framebuffer(self, use_vic: bool = True, format: int = 0) -> dict:
        """Return raw framebuffer bytes plus geometry.

        Backend-specific layout — see backend docs.  Beyond the shared
        keys this adds two VICE-specific ones, ``declared_length`` and
        ``short_by``, because VICE 3.10 delivers fewer pixel bytes than
        it declares (:data:`DISPLAY_GET_SHORTFALL`).  ``bytes`` is what
        actually arrived; size buffers from the geometry and check
        ``short_by`` rather than trusting ``len(bytes)``.

        Raises :class:`TransportError` if the shortfall is anything other
        than the documented one, which indicates a truncated or
        desynchronised response rather than the known bug.
        """
        body = struct.pack("<BB", 0x01 if use_vic else 0x00, format & 0xFF)
        resp = self._send_and_recv(CMD_DISPLAY_GET, body)
        data = resp.body
        if len(data) < 4 + 8 + 4 + 1 + 4:
            raise TransportError("Display Get response too short")
        info_len = struct.unpack_from("<I", data, 0)[0]
        debug_w = struct.unpack_from("<H", data, 4)[0]
        debug_h = struct.unpack_from("<H", data, 6)[0]
        inner_x = struct.unpack_from("<H", data, 8)[0]
        inner_y = struct.unpack_from("<H", data, 10)[0]
        inner_w = struct.unpack_from("<H", data, 12)[0]
        inner_h = struct.unpack_from("<H", data, 14)[0]
        bpp = data[16]
        buf_off = 4 + info_len
        if buf_off + 4 > len(data):
            raise TransportError("Display Get response truncated before buffer length")
        buf_len = struct.unpack_from("<I", data, buf_off)[0]
        pixels = data[buf_off + 4:buf_off + 4 + buf_len]

        # VICE always delivers four bytes fewer than it declares (see
        # DISPLAY_GET_SHORTFALL).  Slicing alone hides that: the slice
        # just stops early and the caller gets a buffer that does not
        # match its own geometry, with no error and no log line.
        #
        # Raising unconditionally is not the answer either -- the bug
        # fires on *every* call, and ``read_framebuffer`` is on the
        # cross-backend C64Transport protocol, so that would make the
        # VICE backend fail where the U64 one succeeds.  Instead: report
        # the known shortfall explicitly and loudly, and refuse anything
        # that is *not* the known shortfall, which would be real
        # corruption rather than this documented bug.
        short_by = buf_len - len(pixels)
        if short_by not in (0, DISPLAY_GET_SHORTFALL):
            raise TransportError(
                f"Display Get buffer is {short_by} bytes short of its "
                f"declared length ({len(pixels)} of {buf_len}). VICE 3.10's "
                f"known under-allocation is exactly "
                f"{DISPLAY_GET_SHORTFALL} bytes, so this is a different "
                f"fault -- a truncated or desynchronised response, not the "
                f"documented bug."
            )
        # Warn once per transport, not once per frame: the bug fires on
        # every call, so a capture loop would bury the message in copies
        # of itself.  The ``short_by`` key below carries it per call.
        if short_by and not getattr(self, "_display_shortfall_warned", False):
            self._display_shortfall_warned = True
            _log.warning(
                "DISPLAY_GET returned %d of %d declared pixel bytes; VICE "
                "3.10 under-allocates the response by %d bytes "
                "(docs/vice_upstream_bugs.md bug 1). The frame is short by "
                "%d pixels at %d bpp. Reported once per transport; see the "
                "'short_by' key on every call.",
                len(pixels), buf_len, DISPLAY_GET_SHORTFALL,
                short_by * 8 // bpp if bpp else short_by, bpp,
            )
        return {
            "debug_rect": (0, 0, debug_w, debug_h),
            "inner_rect": (inner_x, inner_y, inner_w, inner_h),
            "bpp": bpp,
            "palette": 0,
            "bytes": pixels,
            # VICE-specific diagnostics.  ``declared_length`` is what the
            # response claimed; ``short_by`` is how far ``bytes`` falls
            # short of it.  A caller that sizes buffers from the geometry
            # can check these instead of trusting len(bytes).
            "declared_length": buf_len,
            "short_by": short_by,
        }

    def read_palette(self, use_vic: bool = True) -> list[tuple[int, int, int]]:
        """Return the active VIC palette as RGB triples."""
        body = bytes([0x01 if use_vic else 0x00])
        resp = self._send_and_recv(CMD_PALETTE_GET, body)
        data = resp.body
        if len(data) < 2:
            raise TransportError("Palette Get response too short")
        count = struct.unpack_from("<H", data, 0)[0]
        off = 2
        result: list[tuple[int, int, int]] = []
        for _ in range(count):
            if off >= len(data):
                break
            item_size = data[off]
            off += 1
            if off + item_size > len(data):
                break
            if item_size >= 3:
                result.append((data[off], data[off + 1], data[off + 2]))
            off += item_size
        return result

    def resume(self) -> None:
        """Resume CPU execution by sending the Exit command.

        Unlike the text monitor, the binary monitor connection stays open
        after Exit.  The CPU resumes and VICE pushes a Resumed event.

        Increments ``_resume_generation`` before the send so that any
        unsolicited events (e.g. STOPPED from an immediately-hit breakpoint)
        that arrive during the CMD_EXIT ack window are tagged at the current
        generation and will be honoured by a subsequent ``wait_for_stopped``
        call rather than discarded as stale.

        **That bump is also the only garbage collector ``_event_queue``
        has** — nothing else drains it, not even ``reset``.  So a resume
        costs more than a round trip: it discards every event queued
        before it, including a ``RESPONSE_JAM``, which is half the
        discriminator between a jammed 6510 and upstream VICE bug 6 (the
        other half being a PC on a KIL opcode; see
        ``docs/vice_upstream_bugs.md``).  Callers that poll should not
        resume more often than they have to — the screen waiters in
        ``screen.py`` skip their exit resume when nothing halted the
        machine since the last one, for exactly this reason (issue #190).
        Re-tagging a queued JAM forward instead of dropping it was
        considered and rejected here: with no other GC, a jam would then
        outlive the ``reset`` that cleared it and every later
        ``wait_for_stopped`` would report a machine that has been fine
        for minutes.
        """
        self._resume_generation += 1
        self._send_and_recv(CMD_EXIT)

    #: How long :meth:`_resume_confirmed` listens after an EXIT for a
    #: stale-trap re-entry.  The re-entry's events are written by the same
    #: VICE thread straight after the Resumed event, before any 6510
    #: instruction runs: measured 0.08-0.24 ms after the EXIT reply (n=20,
    #: #516 round 3).  The clean path waits out the whole window, and every
    #: waiter exit on VICE pays it, so it is kept small; a re-entry delayed
    #: past it (a descheduled VICE thread) is missed and the waiter returns
    #: with the machine halted, as before #516.
    STALE_TRAP_WINDOW = 0.005
    #: EXITs :meth:`_resume_confirmed` sends before giving up: one per spare
    #: trap, and a trap queues at every vsync the CPU is stalled across.
    #: The longest REU stall is a 64 KB swap: ``reu_dma_swap`` costs 2
    #: cycles per byte (``c64/cart/reu.c``), 131072 cycles, ~6.7 PAL frames
    #: of 19656 cycles -- up to 6 spare traps behind one command (a 32 KB
    #: transfer, 1 cycle per byte, is ~1.67 frames).  8 covers that.
    STALE_TRAP_ATTEMPTS = 8

    def _resume_confirmed(
        self,
        window: float | None = None,
        attempts: int | None = None,
    ) -> bool:
        """Resume, and resume again while a stale monitor trap swallows it.

        VICE queues a monitor trap at every vsync that finds a command
        waiting (``monitor_vsync_hook`` -> ``monitor_startup_trap``), and
        ``interrupt_do_trap`` runs all queued traps back to back.  A
        command sent while the CPU is stalled across a vsync -- by an REU
        DMA, the guest's or the snapshot extract's -- therefore leaves a
        spare trap, which re-enters the monitor the instant the next EXIT
        leaves it: that resume runs nothing, and the machine is halted
        although the caller resumed it (#516 re-verify).

        The re-entry is visible on the wire: after the EXIT reply and the
        Resumed event, a clean exit sends nothing more, while a stale trap
        immediately sends a Registers event and a Stopped event.  A
        stopping checkpoint sends Checkpoint-info (``stop_when_hit`` set)
        first and a jam sends ``RESPONSE_JAM``; those are real stops, so
        they are queued for :meth:`wait_for_stopped` and not resumed over.
        A tracepoint's Checkpoint-info (``stop_when_hit`` clear) is queued
        and listening goes on.  A stop made through the text monitor also
        arrives as a bare Stopped; :meth:`_text_command` holds the binary
        lock so none can land inside the window.  Returns ``True``
        once an EXIT was not followed by a stale re-entry within
        :attr:`STALE_TRAP_WINDOW`, ``False`` after a real stop or after
        :attr:`STALE_TRAP_ATTEMPTS` swallowed EXITs.

        Costs one listening window per call, so the harness uses it only
        where "running on return" is promised: the waiters' exit resume
        and the REU extract's drain -- not between polls, where a
        swallowed resume only delays the next one.
        """
        window = self.STALE_TRAP_WINDOW if window is None else window
        attempts = self.STALE_TRAP_ATTEMPTS if attempts is None else attempts
        expected = CMD_TO_RESPONSE_TYPE[CMD_EXIT]
        for _ in range(attempts):
            # EXIT and the listening window under one hold of the binary
            # lock (which ``_text_command`` also takes), so no text-monitor
            # command -- whose monitor entry arrives as a bare Stopped --
            # can land between them.  Same generation bump as resume().
            with self._lock:
                self._resume_generation += 1
                req_id = self._send_command(CMD_EXIT)
                self._wait_for_response(req_id, expected_response_type=expected)
                verdict = self._after_exit(window)
            if verdict != "stale":
                return verdict == "running"
        return False

    @staticmethod
    def _checkpoint_stops(body: bytes) -> bool:
        """Whether a Checkpoint-info frame reports a stopping checkpoint.

        Byte 9 is ``stop_when_hit`` (after number u32, currently-hit u8,
        start u16, end u16); a tracepoint has it clear.  A frame too short
        to say is treated as a stop -- the safe side, it is not resumed
        over.
        """
        return len(body) < 10 or bool(body[9])

    def _after_exit(self, window: float) -> str:
        """Classify the events that follow an EXIT: running/stale/stopped.

        Called with ``self._lock`` held (by :meth:`_resume_confirmed`).
        """
        assert self._sock is not None
        held: list[_Response] = []
        verdict = "running"
        deadline = time.monotonic() + window
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._sock.settimeout(remaining)
                try:
                    resp = self._recv_response()
                except TimeoutError:
                    break
                if resp.response_type == EVENT_RESUMED:
                    continue
                if (resp.response_type == RESPONSE_CHECKPOINT_INFO
                        and not self._checkpoint_stops(resp.body)):
                    # A tracepoint: reported, and the CPU runs on.
                    held.append(resp)
                    continue
                if resp.response_type in (
                    RESPONSE_CHECKPOINT_INFO, RESPONSE_JAM,
                ):
                    held.append(resp)
                    verdict = "stopped"
                    break
                if resp.response_type == EVENT_STOPPED:
                    # No checkpoint or jam before it: our own spare trap.
                    # Its Registers/Stopped events describe a halt the
                    # next EXIT undoes; drop them.
                    verdict = "stale"
                    held = []
                    break
                held.append(resp)
        finally:
            self._sock.settimeout(self.timeout)
        for resp in held:
            self._event_queue.append((self._resume_generation, resp))
        return verdict

    def close(self) -> None:
        """Close TCP connections to VICE."""
        if self._text_sock is not None:
            try:
                self._text_sock.close()
            except OSError:
                pass
            self._text_sock = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._recv_buf = bytearray()
        self._pending_header = None

    # ----- extended methods (beyond C64Transport protocol) -----

    def set_checkpoint(
        self,
        addr: int,
        *,
        temporary: bool = False,
        stop_when_hit: bool = True,
        enabled: bool = True,
    ) -> int:
        """Set an execution breakpoint at *addr*.

        Returns the checkpoint number assigned by VICE.  A ``bool`` *addr*
        raises :class:`ValueError` before any monitor command (#357).
        """
        refuse_bool_address(addr, "set_checkpoint address")
        # start_addr(2) end_addr(2) stop_when_hit(1) enabled(1)
        # cpu_operation(1) temporary(1)
        body = struct.pack(
            "<HHBBBB",
            addr,               # start address
            addr,               # end address (same = single address)
            0x01 if stop_when_hit else 0x00,
            0x01 if enabled else 0x00,
            0x04,               # cpu_operation: exec
            0x01 if temporary else 0x00,
        )
        resp = self._send_and_recv(CMD_CHECKPOINT_SET, body)

        # Response: checkpoint_number(4) + ...
        if len(resp.body) < 4:
            raise TransportError("Checkpoint Set response too short")
        checkpoint_num = struct.unpack_from("<I", resp.body, 0)[0]
        return checkpoint_num

    def checkpoint_list(self) -> list[dict]:
        """Every checkpoint VICE currently holds.

        The harness could set and delete checkpoints but never enumerate
        them, so a checkpoint leaked by an interrupted :func:`jsr` — whose
        ``finally`` never ran — was undetectable from the client side.  A
        leaked execution checkpoint pins the CPU at its address: every
        resume re-triggers it and stops before executing, which looks
        exactly like a hung emulator and is why this was worth adding
        even though the first thing it did was *rule out* that diagnosis
        for the TestKeyboard wedge (it reported zero).

        Cannot use :meth:`_send_and_recv`: VICE answers this one with a
        ``CHECKPOINT_INFO`` (0x11) frame *per checkpoint*, all carrying
        this request's id, and only then the 0x14 frame holding the
        count.  A single-response helper would take the first 0x11, see a
        response type it was not expecting, and raise.

        Returns a list of dicts with ``number``, ``start``, ``end``,
        ``enabled``, ``stop_when_hit``, ``temporary``, ``hit_count`` and
        ``cpu_operation``.
        """
        found: list[dict] = []
        with self._lock:
            req_id = self._send_command(CMD_CHECKPOINT_LIST, b"")
            while True:
                resp = self._recv_response()
                if resp.request_id != req_id:
                    self._event_queue.append((self._resume_generation, resp))
                    continue
                if resp.error_code != 0x00:
                    raise TransportError(
                        f"VICE binary monitor error {resp.error_code:#x} "
                        f"listing checkpoints (body={resp.body.hex()})"
                    )
                if resp.response_type == CMD_CHECKPOINT_LIST:
                    # The trailing frame: a count we can cross-check.
                    declared = (
                        struct.unpack_from("<I", resp.body, 0)[0]
                        if len(resp.body) >= 4
                        else len(found)
                    )
                    if declared != len(found):
                        raise TransportError(
                            f"VICE declared {declared} checkpoints but sent "
                            f"{len(found)} CHECKPOINT_INFO frames"
                        )
                    return found
                if resp.response_type != RESPONSE_CHECKPOINT_INFO:
                    raise TransportError(
                        f"unexpected response type {resp.response_type:#x} "
                        f"while listing checkpoints"
                    )
                found.append(self._parse_checkpoint_info(resp.body))

    @staticmethod
    def _parse_checkpoint_info(body: bytes) -> dict:
        """Decode a CHECKPOINT_INFO body (leading fixed-size fields)."""
        if len(body) < 18:
            raise TransportError(
                f"Checkpoint Info response too short ({len(body)} bytes)"
            )
        (number, hit, start, end, stop_when_hit, enabled, cpu_op,
         temporary, hit_count) = struct.unpack_from("<IBHHBBBBI", body, 0)
        return {
            "number": number,
            "currently_hit": bool(hit),
            "start": start,
            "end": end,
            "stop_when_hit": bool(stop_when_hit),
            "enabled": bool(enabled),
            "cpu_operation": cpu_op,
            "temporary": bool(temporary),
            "hit_count": hit_count,
        }

    def delete_checkpoint(self, checkpoint_num: int) -> None:
        """Delete a checkpoint by its number."""
        body = struct.pack("<I", checkpoint_num)
        self._send_and_recv(CMD_CHECKPOINT_DEL, body)

    def set_registers(self, regs: dict[str, int]) -> None:
        """Set CPU registers from a dict (e.g. {"PC": 0xC000, "A": 0x42}).

        Register names are matched case-insensitively against the cached
        register map from VICE.

        Wire format per entry:
          item_size(1)  -- 1 (reg_id) + val_bytes
          reg_id(1)     -- register ID
          value(val_bytes) -- register value, little-endian
        """
        # A flag is not a register value (#373): True packs exactly like 1,
        # so {"PC": True} jumps to $0001.  Refused for every register, before
        # the name check and any monitor command.
        for name, value in regs.items():
            refuse_bool_address(value, f"register {name} value")
        items = []
        for name, value in regs.items():
            key = name.upper()
            if key not in self._reg_map:
                raise ValueError(
                    f"Unknown register {name!r}; known: {sorted(self._reg_map)}"
                )
            reg_id, size_bits = self._reg_map[key]
            val_bytes = max(1, (size_bits + 7) // 8)
            items.append((reg_id, val_bytes, value))

        # memspace(1) count(2) [item_size(1) reg_id(1) value(2)]...
        # VICE binary monitor always uses 2-byte values for register set,
        # regardless of the register's actual bit width.
        body = struct.pack("<BH", 0x00, len(items))
        for reg_id, val_bytes, value in items:
            item_size = 1 + 2  # reg_id(1) + value(2)
            body += struct.pack("<BB", item_size, reg_id)
            body += struct.pack("<H", value & 0xFFFF)

        self._send_and_recv(CMD_REGISTERS_SET, body)

    def _jam_message(self, frame: _Response) -> str:
        """Describe the CPU jam reported by *frame*, naming the address.

        The protocol documents a 2-byte little-endian PC body for the
        JAM response (vice.texi, "JAM Response (0x61)"), and that is
        used when present: no wire round-trip against a machine that
        has just jammed.  VICE 3.10 does not actually send it -- see
        :data:`RESPONSE_JAM` -- so a bodiless frame falls back to a
        register read.  That read can itself fail on a sufficiently
        unwell machine, so it is best-effort: a jam reported without an
        address is still far better than the timeout this replaces.

        Must be called with ``_lock`` *released*: the fallback goes
        through ``_send_and_recv``, which takes it.
        """
        where = ""
        if len(frame.body) >= 2:
            where = f" at ${struct.unpack_from('<H', frame.body, 0)[0]:04x}"
        else:
            try:
                pc = self.read_registers().get("PC")
                if pc is not None:
                    where = f" at ${pc:04x}"
            except Exception:
                where = " (PC unreadable)"
        return (
            f"The 6510 jammed{where}: VICE reported a JAM event "
            f"({RESPONSE_JAM:#04x}), which means an illegal opcode halted "
            f"the CPU. Execution will not continue, so waiting for a "
            f"stopped event would only time out."
        )

    def wait_for_stopped(self, timeout: float | None = None) -> int:
        """Wait for an EVENT_STOPPED event from VICE.

        Returns the PC value from the stopped event.  Any other events
        received while waiting (Resumed, Checkpoint info) are discarded.

        Raises :class:`TimeoutError` if no stopped event arrives within
        *timeout* seconds.
        """
        if timeout is None:
            timeout = self.timeout

        # Drain events that pre-date the most recent resume() call (generation
        # < current).  Events tagged at the current generation were buffered
        # during resume()'s CMD_EXIT ack window and must be honoured — this is
        # the fix for the resume-race described in issue #103.
        gen = self._resume_generation
        while self._event_queue and self._event_queue[0][0] < gen:
            self._event_queue.popleft()

        # A jam already in the queue means the machine stopped before we
        # got here; the stop we are waiting for is never coming.  Checked
        # before the STOPPED scan so a jam is reported as a jam rather
        # than as whatever timeout follows it.
        for evt_gen, evt_resp in self._event_queue:
            if evt_gen >= gen and evt_resp.response_type == RESPONSE_JAM:
                raise TransportError(self._jam_message(evt_resp))

        # Check whether an EVENT_STOPPED at the current generation is already
        # sitting in the queue (arrived during the resume() ack window).
        for i, (evt_gen, evt_resp) in enumerate(self._event_queue):
            if evt_gen >= gen and evt_resp.response_type == EVENT_STOPPED:
                # Remove it from the queue and return it immediately.
                del self._event_queue[i]
                return self._parse_stopped_event(evt_resp)

        deadline = time.monotonic() + timeout
        assert self._sock is not None
        with self._lock:
            while True:
                remaining_time = deadline - time.monotonic()
                if remaining_time <= 0:
                    raise TimeoutError(
                        f"No stopped event within {timeout}s"
                    )
                self._sock.settimeout(remaining_time)
                try:
                    resp = self._recv_response()
                except TimeoutError:
                    raise TimeoutError(
                        f"No stopped event within {timeout}s"
                    )
                finally:
                    self._sock.settimeout(self.timeout)

                if resp.response_type == EVENT_STOPPED:
                    return self._parse_stopped_event(resp)
                if resp.response_type == RESPONSE_JAM:
                    # Leave the ``with`` before describing the jam: for
                    # a bodiless frame (VICE 3.10) ``_jam_message`` reads
                    # the PC through ``_send_and_recv``, which takes this
                    # same non-reentrant lock.  Raising from inside the
                    # block deadlocked the transport for good.
                    break
                if resp.request_id == EVENT_REQUEST_ID:
                    # Other unsolicited event (Resumed, Checkpoint info, …):
                    # buffer for later inspection rather than dropping.
                    self._event_queue.append((gen, resp))
                    continue
                # Non-event response with a non-stopped type while waiting
                # for STOPPED is a wire desync — raise rather than silently
                # discarding bytes that belong to some other request.
                raise TransportError(
                    f"Unexpected non-event response while waiting for "
                    f"STOPPED: response_type={resp.response_type:#x}, "
                    f"req_id={resp.request_id:#x}, "
                    f"body={resp.body.hex()}"
                )
        # Only the JAM ``break`` reaches here; the lock is released and
        # ``resp`` is the JAM frame.
        raise TransportError(self._jam_message(resp))

    def resource_get(self, name: str) -> int | str:
        """Get a VICE resource value by name.

        Returns an int for integer resources, str for string resources.
        """
        name_bytes = name.encode("ascii")
        body = bytes([len(name_bytes)]) + name_bytes
        resp = self._send_and_recv(CMD_RESOURCE_GET, body)

        if len(resp.body) < 2:
            raise TransportError("Resource Get response too short")
        resource_type = resp.body[0]
        value_length = resp.body[1]
        value_bytes = resp.body[2:2 + value_length]

        if resource_type == 0x01:
            return int.from_bytes(value_bytes, "little")
        return value_bytes.decode("ascii")

    def resource_set(self, name: str, value: int | str) -> None:
        """Set a VICE resource value by name."""
        name_bytes = name.encode("ascii")
        if isinstance(value, int):
            resource_type = 0x01
            value_bytes = struct.pack("<i", value)
        else:
            resource_type = 0x00
            value_bytes = value.encode("ascii")

        body = bytes([resource_type, len(name_bytes)]) + name_bytes
        body += bytes([len(value_bytes)]) + value_bytes
        self._send_and_recv(CMD_RESOURCE_SET, body)

    # ----- protocol: speed control ------------------------------------------

    def set_speed(self, multiplier: int | None) -> None:
        """Backend-agnostic CPU-speed control on VICE.

        ``multiplier=1`` maps to ``set_warp(False)`` (native 1 MHz).
        ``multiplier=None`` maps to ``set_warp(True)`` (run as fast as
        possible).  VICE has no discrete CPU-speed multipliers
        comparable to the U64 turbo enum, so any other integer raises
        ``NotImplementedError`` to keep the backend asymmetry explicit.
        """
        if multiplier is None:
            self.set_warp(True)
            return
        if multiplier == 1:
            self.set_warp(False)
            return
        raise NotImplementedError(
            "VICE has no discrete CPU-speed multipliers; only "
            "multiplier=1 (warp off) and multiplier=None (warp on) "
            f"are supported on this backend, got {multiplier!r}"
        )

    def get_speed(self) -> int | None:
        """Return ``1`` when VICE is at native speed, ``None`` when warp is on."""
        return None if self.get_warp() else 1

    # Pseudo-warp percentage for the binary-monitor fallback: VICE 3.10
    # exposes no warp control over the binary monitor (there is no
    # ``WarpMode`` resource, and the ``Speed`` resource rejects the
    # documented unlimited value ``0``, reverting to 100). An absurdly
    # large percentage sticks and lifts the frame cap — verified against
    # x64sc 3.10.
    _WARP_SPEED_PERCENT = 1_000_000
    _NATIVE_SPEED_PERCENT = 100

    def set_warp(self, enabled: bool) -> None:
        """Enable or disable VICE warp mode at runtime.

        With a text monitor connected this drives VICE's real warp toggle
        (``warp on``/``warp off``). Without one — every default
        construction path — it falls back to the binary monitor's
        ``Speed`` resource with an effectively-unlimited percentage, so
        protocol-level ``set_speed`` works on default targets too.
        """
        if self._text_sock is not None:
            self._text_command("warp on" if enabled else "warp off")
            return
        self.resource_set(
            "Speed",
            self._WARP_SPEED_PERCENT if enabled else self._NATIVE_SPEED_PERCENT,
        )

    def get_warp(self) -> bool:
        """Return whether VICE warp mode is currently enabled.

        The text-monitor path reads the real warp state (including warp
        enabled via the ``-warp`` CLI flag). The binary-monitor fallback
        reflects the pseudo-warp state this transport set via the
        ``Speed`` resource; CLI-started warp is not observable there.
        """
        if self._text_sock is not None:
            response = self._text_command("warp")
            return "is on" in response.lower()
        return self.resource_get("Speed") >= self._WARP_SPEED_PERCENT

    # ----- code-flow / inspection -----

    def single_step(
        self, count: int = 1, step_over_subroutines: bool = False
    ) -> None:
        """Advance the CPU by *count* instructions; waits for the STOPPED event."""
        if count < 0 or count > 0xFFFF:
            raise ValueError(f"count must fit in u16, got {count}")
        body = struct.pack(
            "<BH", 0x01 if step_over_subroutines else 0x00, count
        )
        self._resume_generation += 1
        self._send_and_recv(CMD_ADVANCE_INSTRUCTIONS, body)
        self.wait_for_stopped()

    def step_out(self) -> None:
        """Resume execution until the next RTS; waits for STOPPED."""
        self._resume_generation += 1
        self._send_and_recv(CMD_EXECUTE_UNTIL_RETURN, b"")
        self.wait_for_stopped()

    def set_condition(self, checkpoint_num: int, expression: str) -> None:
        """Attach a condition expression to an existing checkpoint."""
        if not (0 <= checkpoint_num <= 0xFFFFFFFF):
            raise ValueError(
                f"checkpoint_num must fit in u32, got {checkpoint_num}"
            )
        expr_bytes = expression.encode("ascii")
        if len(expr_bytes) > 0xFF:
            raise ValueError(
                f"expression too long ({len(expr_bytes)} bytes, max 255)"
            )
        body = struct.pack("<IB", checkpoint_num, len(expr_bytes)) + expr_bytes
        self._send_and_recv(CMD_CONDITION_SET, body)

    def cpu_history(
        self, count: int = 16, memspace: int = 0
    ) -> list[dict]:
        """Return up to *count* recent CPU history records (VICE 3.10+)."""
        if count < 0 or count > 0xFFFFFFFF:
            raise ValueError(f"count must fit in u32, got {count}")
        body = struct.pack("<BI", memspace & 0xFF, count)
        resp = self._send_and_recv(CMD_CPUHISTORY_GET, body)
        data = resp.body
        if len(data) < 4:
            return []
        record_count = struct.unpack_from("<I", data, 0)[0]
        off = 4
        records: list[dict] = []
        for _ in range(record_count):
            if off >= len(data):
                break
            item_size = data[off]
            off += 1
            if off + item_size > len(data):
                break
            entry = data[off:off + item_size]
            off += item_size
            rec = self._parse_cpu_history_entry(entry)
            if rec is not None:
                records.append(rec)
        return records

    def banks_available(self) -> list[tuple[int, str]]:
        """Return the list of (bank_id, name) pairs available in main memspace."""
        resp = self._send_and_recv(CMD_BANKS_AVAILABLE, b"")
        data = resp.body
        if len(data) < 2:
            return []
        count = struct.unpack_from("<H", data, 0)[0]
        off = 2
        result: list[tuple[int, str]] = []
        for _ in range(count):
            if off >= len(data):
                break
            item_size = data[off]
            off += 1
            if off + item_size > len(data):
                break
            if item_size < 3:
                off += item_size
                continue
            bank_id = struct.unpack_from("<H", data, off)[0]
            name_len = data[off + 2]
            name = data[off + 3:off + 3 + name_len].decode(
                "ascii", errors="replace"
            )
            off += item_size
            result.append((bank_id, name))
        return result

    def registers_available(self, memspace: int = 0) -> list[dict]:
        """Return register descriptors: [{id, size_bits, name}, ...]."""
        body = bytes([memspace & 0xFF])
        resp = self._send_and_recv(CMD_REGS_AVAILABLE, body)
        data = resp.body
        if len(data) < 2:
            return []
        count = struct.unpack_from("<H", data, 0)[0]
        off = 2
        result: list[dict] = []
        for _ in range(count):
            if off >= len(data):
                break
            item_size = data[off]
            off += 1
            if off + item_size > len(data):
                break
            if item_size < 3:
                off += item_size
                continue
            reg_id = data[off]
            size_bits = data[off + 1]
            name_len = data[off + 2]
            name = data[off + 3:off + 3 + name_len].decode(
                "ascii", errors="replace"
            )
            off += item_size
            result.append({"id": reg_id, "size_bits": size_bits, "name": name})
        return result

    # ----- I/O injection -----

    def inject_userport(self, value: int) -> None:
        """Drive the userport with *value* (u16)."""
        if not (0 <= value <= 0xFFFF):
            raise ValueError(f"value must fit in u16, got {value}")
        body = struct.pack("<H", value)
        self._send_and_recv(CMD_USERPORT_SET, body)

    # ----- snapshots / state -----

    def dump_snapshot(
        self,
        filename: str,
        save_roms: bool = False,
        save_disks: bool = True,
    ) -> None:
        """Write a VICE snapshot to *filename* on the host filesystem."""
        name_bytes = filename.encode("utf-8")
        if len(name_bytes) > 0xFF:
            raise ValueError(
                f"filename too long ({len(name_bytes)} bytes, max 255)"
            )
        body = struct.pack(
            "<BBB",
            0x01 if save_roms else 0x00,
            0x01 if save_disks else 0x00,
            len(name_bytes),
        ) + name_bytes
        self._send_and_recv(CMD_DUMP, body)

    def undump_snapshot(self, filename: str) -> int:
        """Restore a VICE snapshot from *filename* and return the new PC."""
        name_bytes = filename.encode("utf-8")
        if len(name_bytes) > 0xFF:
            raise ValueError(
                f"filename too long ({len(name_bytes)} bytes, max 255)"
            )
        body = struct.pack("<B", len(name_bytes)) + name_bytes
        resp = self._send_and_recv(CMD_UNDUMP, body)
        if len(resp.body) < 2:
            raise TransportError("Undump response too short")
        return struct.unpack_from("<H", resp.body, 0)[0]

    # ----- reset -----

    def reset(
        self,
        scope: "str | int" = "cpu",
        *,
        drive: "str | int | None" = None,
        reset_type: int | None = None,
    ) -> None:
        """Reset the machine.

        Backend-agnostic form (preferred):

        * ``reset("cpu")`` — soft 6510 reset (CMD_RESET type 0).
        * ``reset("machine")`` — hard reset (CMD_RESET type 1).
        * ``reset("drive", drive=N)`` — reset drive ``N`` (0..3),
          mapped to CMD_RESET type 8..11.

        Legacy backend-specific form (kept for backwards compat with
        callers written against the original VICE-only signature):

        * ``reset(0)`` / ``reset(1)`` / ``reset(8..11)`` — raw type
          byte passed straight to CMD_RESET.
        * ``reset(reset_type=N)`` — same, by kwarg.

        Any other ``scope`` value or invalid ``drive`` raises ``ValueError``.
        """
        # Legacy keyword-int path takes priority.
        if reset_type is not None:
            rt = reset_type
        elif isinstance(scope, bool):
            # bool is an int subclass — refuse to silently coerce.
            raise ValueError(f"scope must be str or int, got bool {scope!r}")
        elif isinstance(scope, int):
            rt = scope
        elif scope == "cpu":
            rt = 0
        elif scope == "machine":
            rt = 1
        elif scope == "drive":
            if drive is None:
                raise ValueError(
                    "reset(scope='drive') requires drive=<index> (0..3)"
                )
            try:
                idx = int(drive)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"drive must be coercible to int 0..3; got {drive!r}"
                ) from exc
            if idx not in (0, 1, 2, 3):
                raise ValueError(
                    f"drive index must be 0..3 (VICE drives 8..11); got {idx}"
                )
            rt = 8 + idx
        else:
            raise ValueError(
                f"scope must be 'cpu', 'machine', or 'drive'; got {scope!r}"
            )
        if rt not in (0, 1, 8, 9, 10, 11):
            raise ValueError(
                f"reset_type must be 0,1,8,9,10,11; got {rt}"
            )
        self._send_and_recv(CMD_RESET, bytes([rt]))

    # ----- text-monitor extras -----

    def detach_drive(self, device: int) -> None:
        """Detach the image attached to *device* (1=tape, 8..11=drives)."""
        if device not in (1, 8, 9, 10, 11):
            raise ValueError(
                f"device must be 1, 8, 9, 10 or 11; got {device}"
            )
        if self._text_sock is None:
            raise TransportError(
                "detach_drive requires text monitor connection "
                "(set text_monitor_port when constructing transport)"
            )
        self._text_command(f"detach {device}")

    def attach_drive(
        self, device: int, image_path: str, read_only: bool = False
    ) -> None:
        """Attach *image_path* to *device* without auto-running it."""
        if device not in (1, 8, 9, 10, 11):
            raise ValueError(
                f"device must be 1, 8, 9, 10 or 11; got {device}"
            )
        if self._text_sock is None:
            raise TransportError(
                "attach_drive requires text monitor connection "
                "(set text_monitor_port when constructing transport)"
            )
        self._text_command(f'attach "{image_path}" {device}')

    def screenshot_to_file(self, filename: str, format: str = "png") -> None:
        """Have VICE write a screenshot to *filename* in the given format."""
        if self._text_sock is None:
            raise TransportError(
                "screenshot_to_file requires text monitor connection "
                "(set text_monitor_port when constructing transport)"
            )
        self._text_command(f'screenshot "{filename}" {format}')

    def profile_start(self, mode: str = "on") -> None:
        """Start the VICE profiler. mode is one of {on, ...}."""
        if mode not in ("on", "off", "flat", "graph", "func", "disass", "context", "clear"):
            raise ValueError(
                f"mode must be one of on/off/flat/graph/func/disass/"
                f"context/clear; got {mode!r}"
            )
        if self._text_sock is None:
            raise TransportError(
                "profile_start requires text monitor connection "
                "(set text_monitor_port when constructing transport)"
            )
        self._text_command(f"profile {mode}")

    def profile_stop(self) -> None:
        """Stop the VICE profiler."""
        if self._text_sock is None:
            raise TransportError(
                "profile_stop requires text monitor connection "
                "(set text_monitor_port when constructing transport)"
            )
        self._text_command("profile off")

    def profile_dump(self, mode: str = "flat") -> str:
        """Return the captured profiler output for *mode*."""
        if mode not in ("flat", "graph", "func", "disass", "context", "clear"):
            raise ValueError(
                f"mode must be one of flat/graph/func/disass/context/"
                f"clear; got {mode!r}"
            )
        if self._text_sock is None:
            raise TransportError(
                "profile_dump requires text monitor connection "
                "(set text_monitor_port when constructing transport)"
            )
        return self._text_command(f"profile {mode}")

    # ----- internal helpers -----

    def _parse_stopped_event(self, event: _Response) -> int:
        """Extract the PC value from a Stopped event body."""
        if len(event.body) >= 2:
            return struct.unpack_from("<H", event.body, 0)[0]
        return 0

    def _parse_register_response(self, data: bytes) -> dict[str, int]:
        """Parse a Registers Get response body into a name -> value dict.

        Wire format per entry:
          item_size(1)  -- byte count of the rest of this entry
          reg_id(1)     -- register ID
          value(item_size-1 bytes) -- register value, little-endian
        """
        if len(data) < 2:
            return {}

        # Build reverse map: reg_id -> name
        id_to_name: dict[int, str] = {}
        for name, (reg_id, _) in self._reg_map.items():
            id_to_name[reg_id] = name

        count = struct.unpack_from("<H", data, 0)[0]
        off = 2
        regs: dict[str, int] = {}
        for _ in range(count):
            if off >= len(data):
                break
            item_size = data[off]
            off += 1
            if off + item_size > len(data):
                break
            reg_id = data[off]
            val_bytes = item_size - 1  # remaining bytes are the value
            value = int.from_bytes(data[off + 1:off + 1 + val_bytes], "little")
            off += item_size

            name = id_to_name.get(reg_id)
            if name is not None:
                regs[name] = value

        return regs

    def _parse_cpu_history_entry(self, entry: bytes) -> dict | None:
        """Decode one CPU history entry (defensive about layout drift).

        VICE's per-entry layout is:
          register_count(2 LE) +
          register_count * (item_size(1) + reg_id(1) + value(...)) +
          cycle(8 LE) + instr_len(1) + opcode + up to 3 operand bytes
        Older builds and non-mainline forks have shipped slightly different
        records, so anything that cannot be parsed cleanly returns None.
        """
        if len(entry) < 2:
            return None
        regs: dict[str, int] = {}
        reg_count = struct.unpack_from("<H", entry, 0)[0]
        off = 2
        id_to_name: dict[int, str] = {
            rid: name for name, (rid, _) in self._reg_map.items()
        }
        for _ in range(reg_count):
            if off >= len(entry):
                return None
            item_size = entry[off]
            off += 1
            if off + item_size > len(entry):
                return None
            if item_size >= 1:
                rid = entry[off]
                val = int.from_bytes(
                    entry[off + 1:off + item_size], "little"
                )
                name = id_to_name.get(rid)
                if name is not None:
                    regs[name] = val
            off += item_size
        cycle = 0
        if off + 8 <= len(entry):
            cycle = struct.unpack_from("<Q", entry, off)[0]
            off += 8
        instr_len = 0
        if off < len(entry):
            instr_len = entry[off]
            off += 1
        instr_bytes = entry[off:off + min(instr_len, 4)]
        return {
            "cycle": cycle,
            "pc": regs.get("PC", 0),
            "a": regs.get("A", 0),
            "x": regs.get("X", 0),
            "y": regs.get("Y", 0),
            "sp": regs.get("SP", 0),
            "sr": regs.get("FL", regs.get("FLAGS", regs.get("SR", 0))),
            "instruction": bytes(instr_bytes),
            "registers": regs,
        }
