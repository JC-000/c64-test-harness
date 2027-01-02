"""UCI (Ultimate Command Interface) network driver for Ultimate 64.

Generates 6502 machine-code routines that talk to the UCI I/O registers
at $DF1C-$DF1F for TCP/UDP socket networking, and provides high-level
helpers that inject and execute those routines on a live U64 via DMA.

UCI register map
~~~~~~~~~~~~~~~~
- $DF1B (r/w)   OUR_DEVICE: device number assignment
- $DF1C (read)  STATUS:    bit7=DATA_AV, bit6=STAT_AV,
                            bit5+4=STATE, bit3=ERROR,
                            bit2=ABORT_PENDING, bit1=DATA_ACC,
                            bit0=CMD_BUSY
- $DF1C (write) CONTROL:   bit3=CLR_ERR, bit2=ABORT, bit1=NEXT_DATA,
                            bit0=PUSH_CMD
- $DF1D (write) CMD_DATA:  command/parameter byte input
- $DF1D (read)  ID:        UCI identification byte (0xC9)
- $DF1E (read)  RESP_DATA: response data bytes
- $DF1F (read)  STATUS_DATA: status string bytes

Command protocol:
0. Abort pending state: write $04 to $DF1C (best practice)
1. Wait idle (STATE==0 and CMD_BUSY==0)
2. Write target byte, command byte, params to $DF1D
3. Push command: write $01 to $DF1C
4. Wait for the reply: poll $DF1C until STATE bit 5 or ERROR (not bit0,
   which clears before the reply is valid -- issue #486)
5. Check error: bit3 set => write $08 to $DF1C, flag error
6. Read response: while bit7 set, read $DF1E
7. Read status: while bit6 set, read $DF1F
8. Acknowledge: write $02 to $DF1C

Response formats:
- GET_IPADDR returns 12 bytes: IP(4) + Netmask(4) + Gateway(4)
- GET_NETADDR returns 6-byte MAC address
- SOCKET_READ returns [len_lo] [len_hi] [data...]
- SOCKET_WRITE returns [written_lo] [written_hi]
- Status strings: "00,OK" on success, "84,UNRESOLVED HOST" etc. on error
"""

from __future__ import annotations

from ._address import refuses_bool_address_args
from .keyboard import SHIFT_RETURN

import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .transport import C64Transport
    from .backends.ultimate64_client import Ultimate64Client


# ---------------------------------------------------------------------------
# Delay-loop fence parameters (see `_build_fence` below).
#
# At stock 1 MHz the FPGA behind $DF1C-$DF1F is slow enough that back-to-back
# 6502 bus cycles leave ample settling time. At U64 turbo speeds (8, 24,
# 48 MHz) the CPU starts outrunning the FPGA: writes get double-latched,
# reads return stale/glitched values, and the UCI protocol corrupts.
#
# The fix (ported verbatim from the c64-https `fix/uci-nop-fencing` PR) is
# a nested delay-loop macro that burns ~52 µs of wall-clock time after
# *every* read or write to a UCI register, giving the FPGA time to latch
# writes AND settle reads before the CPU acts on the value.
#
# Tuned empirically via binary search at 48 MHz on real U64E hardware:
#     OUTER=3  INNER=121 (~1830 cycles, ~38.1 µs at 48 MHz) = FAIL
#     OUTER=3  INNER=122 (~1845 cycles, ~38.4 µs at 48 MHz) = PASS (minimum)
#     OUTER=5  INNER=100 (~2525 cycles, ~52.6 µs at 48 MHz) = chosen (35% margin)
#
# At 1 MHz the same loop costs ~2.5 ms per access — negligible for
# networking. 18 bytes per fence site.
#
# The fence is opt-in via the ``turbo_safe`` keyword on every builder / helper
# — existing 1 MHz callers are unaffected.
# ---------------------------------------------------------------------------
UCI_FENCE_OUTER = 5    # outer loop iterations
UCI_FENCE_INNER = 100  # inner loop iterations

# Settle iterations burned *after* every PUSH_CMD write, *before* the first
# CMD_BUSY poll. At turbo speeds the FPGA may not have asserted CMD_BUSY by
# the time the CPU reaches the poll loop; the resulting "not busy on first
# read" causes the command to be lost. 255 * 5 ≈ 1275 cycles ≈ 27 µs at 48 MHz
# (≈ 1.3 ms at 1 MHz), which is enough slack for the FPGA to latch the
# command. Mirrors c64-https `uci_push_wait`.
UCI_PUSH_SETTLE_ITERS = 0xFF

# ---------------------------------------------------------------------------
# UCI I/O registers
# ---------------------------------------------------------------------------
UCI_DEVICE_REG         = 0xDF1B   # r/w: device number assignment
UCI_CONTROL_STATUS_REG = 0xDF1C   # read: status / write: control
UCI_CMD_DATA_REG       = 0xDF1D   # write: command bytes / read: ID
UCI_RESP_DATA_REG      = 0xDF1E   # read: response data
UCI_STATUS_DATA_REG    = 0xDF1F   # read: status string

# UCI identification byte (read from $DF1D)
UCI_IDENTIFIER = 0xC9

# ---------------------------------------------------------------------------
# Status register bit masks (read side of $DF1C)
# ---------------------------------------------------------------------------
BIT_DATA_AV  = 0x80    # bit 7 — response data available
BIT_STAT_AV  = 0x40    # bit 6 — status data available
BIT_ERROR    = 0x08    # bit 3 — error flag
BIT_ABORT_PENDING = 0x04  # bit 2 — ABORT written, not yet serviced by the firmware
BIT_CMD_BUSY = 0x01    # bit 0 — command busy

# State field (bits 5:4 of status register)
STATE_BITS      = 0x30    # mask for state bits
STATE_IDLE      = 0x00    # idle
STATE_BUSY      = 0x10    # busy processing
STATE_LAST_DATA = 0x20    # last data available
STATE_MORE_DATA = 0x30    # more data available

# Combined mask for idle check: STATE bits + CMD_BUSY
_IDLE_MASK = STATE_BITS | BIT_CMD_BUSY

#: What the post-PUSH wait waits *for* (issue #486): STATE bit 5
#: (``state(1)``: the firmware has validated a reply, ``10`` or ``11``) or the
#: error bit (a PUSH while not idle sets ``error_busy`` and changes nothing
#: else, so bit 5 alone would never come).  Bit 0 is not enough: it is the
#: new-command flag, and the firmware clears it (``HANDSHAKE_ACCEPT_COMMAND``,
#: ``command_intf.cc:169`` at bce4535e) *before* ``copy_result`` fills the
#: queues and validates (``:173``), so a drain started on bit 0 alone can
#: find both queues empty -- measured on the U64E, 2026-09-23 (#486).
_REPLY_WAIT_MASK = STATE_LAST_DATA | BIT_ERROR

#: Target-byte flag that tells the firmware to send no reply
#: (``CMD_IF_NO_REPLY``, ``command_intf.cc``): it forces the state to ``00``
#: with ``HANDSHAKE_RESET``, so the wait above would never end.
_CMD_IF_NO_REPLY = 0x80

# ---------------------------------------------------------------------------
# Control register bits (write side of $DF1C)
# ---------------------------------------------------------------------------
CMD_PUSH      = 0x01    # bit 0 — push command
CMD_NEXT_DATA = 0x02    # bit 1 — next data / acknowledge
CMD_ABORT     = 0x04    # bit 2 — abort command
CMD_CLR_ERR   = 0x08    # bit 3 — clear error

# ---------------------------------------------------------------------------
# UCI target IDs
# ---------------------------------------------------------------------------
TARGET_DOS1    = 0x01
TARGET_DOS2    = 0x02
TARGET_NETWORK = 0x03
TARGET_CONTROL = 0x04

# ---------------------------------------------------------------------------
# Network commands
# ---------------------------------------------------------------------------
NET_CMD_IDENTIFY            = 0x01
NET_CMD_GET_INTERFACE_COUNT = 0x02
NET_CMD_GET_NETADDR         = 0x04
NET_CMD_GET_IPADDR          = 0x05
NET_CMD_SET_IPADDR          = 0x06
NET_CMD_TCP_CONNECT         = 0x07
NET_CMD_UDP_CONNECT         = 0x08
NET_CMD_SOCKET_CLOSE        = 0x09
NET_CMD_SOCKET_READ         = 0x10
NET_CMD_SOCKET_WRITE        = 0x11
NET_CMD_TCP_LISTENER_START  = 0x12
NET_CMD_TCP_LISTENER_STOP   = 0x13
NET_CMD_GET_LISTENER_STATE  = 0x14
NET_CMD_GET_LISTENER_SOCKET = 0x15

# ---------------------------------------------------------------------------
# Control-target commands (issue #594)
#
# Read at 1541ultimate upstream master 9709c50b2: the control target
# registers itself as target 4 (``ControlTarget ct1(4);``,
# ``software/io/command_interface/control_target.cc:25``), and its command
# numbers are in ``control_target.h``. Only the one below is named here;
# :func:`uci_control_command` refuses any other unless asked.
# ---------------------------------------------------------------------------
#: Replies ``CONTROL TARGET V1.1`` with status ``00,OK``
#: (``control_target.h:8``, ``control_target.cc:27``, ``:123-126``).
CTRL_CMD_IDENTIFY = 0x01

#: The control-target commands :func:`uci_control_command` sends without
#: ``allow_unlisted=True``.
_CONTROL_LISTED = frozenset({CTRL_CMD_IDENTIFY})

#: Control target: load the REU from, and save it to, the file named by the
#: ``REU Preload Image`` config item (``control_target.h:13-14`` and
#: ``control_target.cc:349-382`` at upstream master 9709c50b2). Sent by
#: :func:`uci_reu_load` / :func:`uci_reu_save`; they are not added to the
#: commands :func:`uci_control_command` sends without ``allow_unlisted``.
CTRL_CMD_LOAD_REU = 0x08
CTRL_CMD_SAVE_REU = 0x09

#: The firmware runs either command only when the whole command is at least
#: five bytes (``command->length >= 5``, else ``81,INVALID PARAMS``) and reads
#: none of the bytes after the command number, so three zero bytes follow it.
_REU_FILE_PARAMS = bytes(3)

#: Floor of the seconds the REU file wrappers wait for the firmware's command
#: (:func:`~c64_test_harness.uci_reu_file.reu_file_timeout` scales it with the
#: REU size; ``uci_reu_load`` / ``uci_reu_save`` called directly know no size
#: and keep this value). Measured (issue #607): the command alone took at most
#: 53.2 s (a 16 MB save on C64 Ultimate hardware), a 128 KB one 1.3 s.
REU_FILE_TIMEOUT = 120.0

# ---------------------------------------------------------------------------
# Data queue limits
# ---------------------------------------------------------------------------
DATA_QUEUE_MAX   = 896
STATUS_QUEUE_MAX = 256

# ---------------------------------------------------------------------------
# Listener states
# ---------------------------------------------------------------------------
NOT_LISTENING = 0x00
LISTENING     = 0x01
CONNECTED     = 0x02
BIND_ERROR    = 0x03
PORT_IN_USE   = 0x04

# ---------------------------------------------------------------------------
# 6502 opcodes used in generated routines
# ---------------------------------------------------------------------------
_LDA_IMM = 0xA9
_LDA_ABS = 0xAD
_LDX_IMM = 0xA2
_LDY_IMM = 0xA0
_LDY_ABS = 0xAC
_STA_ABS = 0x8D
_STY_ABS = 0x8C
_AND_IMM = 0x29
_ORA_ABS = 0x0D
_INC_ABS = 0xEE
_DEC_ABS = 0xCE
_BNE     = 0xD0
_BEQ     = 0xF0
_INY     = 0xC8
_CPY_IMM = 0xC0
_DEX     = 0xCA
_JMP_ABS = 0x4C
_TAX     = 0xAA
_TXA     = 0x8A
_LDA_ABS_Y = 0xB9
_STA_ABS_Y = 0x99
# X-indexed forms: loops that cross a turbo fence index with X, because the
# fence restores X but exits with Y = 0 (issue #298).
_LDA_ABS_X = 0xBD
_STA_ABS_X = 0x9D
_STX_ABS = 0x8E
_INX     = 0xE8
_CPX_IMM = 0xE0
_PHA     = 0x48
_PLA     = 0x68
_RTS = 0x60  # 6502 RTS opcode — used to end UCI routines dispatched via SYS.

# ---------------------------------------------------------------------------
# Default memory layout for injected routines
# ---------------------------------------------------------------------------
_CODE_ADDR     = 0xC000   # routine code
_DATA_ADDR     = 0xC100   # hostname / write data buffer
_RESP_ADDR     = 0xC200   # response data from UCI
_STATUS_ADDR   = 0xC300   # status string from UCI
_RESP_LEN_ADDR = 0xC3F0   # 2-byte LE response length
_STAT_LEN_ADDR = 0xC3F2   # 2-byte LE status length
_SENTINEL_ADDR = 0xC3FE   # completion sentinel
_ERROR_ADDR    = 0xC3FF   # error flag

#: Room in the status buffer: ``$C300`` up to the next field (``$C3F0``).
#: The firmware may send up to ``CMD_MAX_STATUS_LEN`` = 256 status bytes
#: (``software/io/command_interface/command_intf.h:58`` at tag ``1.1.0``,
#: 1.1.0; ``:59`` at build C (U64E fork build), also defined in
#: ``command_target.h:57`` there), more than fits,
#: so both the 6502 drain and :func:`_read_status_string` clamp here
#: (issue #281).
_STATUS_BUF_LEN = _RESP_LEN_ADDR - _STATUS_ADDR

_SENTINEL_DONE = 0x42     # magic value written on completion

# Timeout for polling sentinel (seconds)
_DEFAULT_TIMEOUT = 10.0
_POLL_INTERVAL   = 0.05
#: Host sleep after the reset :func:`_execute_uci_routine` issues on a
#: timeout (issue #313).  The KERNAL reset clears ``$0200-$03FF``, so a
#: ``SYS`` typed before ``READY.`` is lost.  3 s is the settle the live UCI
#: suites use after ``reset()`` (``docs/uci_networking.md``); it is borrowed
#: from there, not measured for this path.
_TIMEOUT_RESET_SETTLE = 3.0

# Default addresses for socket operations
_SOCKET_ID_ADDR = 0xC100
_DATA_BUF_ADDR  = 0xC101
_DATA_LEN_ADDR  = 0xC1FF
_HOST_ADDR      = 0xC100

# Scratch bytes for the 16-bit socket-write inner loop.  These are
# baked into the SMC routine emitted by ``build_socket_write`` and live
# in the harness scratch page ($C000-$CFFF, see docs/memory_safety.md).
# They sit safely above the response/status block ($C200-$C3FF) and the
# default write data buffer at $C500+ used by ``uci_socket_write``.
_INNER_LOOP_CNT_LO = 0xC400   # 16-bit countdown, low byte
_INNER_LOOP_CNT_HI = 0xC401   # 16-bit countdown, high byte
_INNER_LOOP_Y_SAVE = 0xC402   # Y register save slot across turbo fence

# Layout used by the lifted-cap ``uci_socket_write`` helper.
#
# The legacy buffer ($C101-$C1FF) only holds 255 bytes; the new cap
# (892 bytes empirical, see SOCKET_WRITE_MAX_BYTES below) needs a
# buffer that does not overlap (a) the response/status/sentinel area
# at $C200-$C3FF, (b) the inner-loop scratch at $C400-$C402, (c) the
# turbo-safe routine code itself, which can exceed 400 bytes and so
# spills past the default $C100 socket-id slot.
#
# Both addresses live above the turbo-safe routine footprint and the
# 6502 scratch block:
#   $C403  socket_id  (1 byte)
#   $C500  data       (up to 892 bytes through $C87B)
# data_len_addr is placed immediately after the payload (2 bytes LE).
_WRITE_SOCKET_ID_ADDR = 0xC403
_WRITE_DATA_BUF_ADDR  = 0xC500

# Where turbo-safe connect/read/close routines read their staged input.
# Turbo routines are 366-509 bytes at $C000 and cover the legacy $C100 slot,
# so the upload overwrote the hostname / socket id (issue #322). These reuse
# the uci_socket_write slots above, which already clear every routine. Plain
# routines keep $C100, so their bytes are unchanged.
_TURBO_HOST_ADDR      = _WRITE_DATA_BUF_ADDR   # $C500 — hostname + NUL
_TURBO_SOCKET_ID_ADDR = _WRITE_SOCKET_ID_ADDR  # $C403 — 1 byte

# EMPIRICAL firmware-side ceiling for one WRITE_SOCKET command.
#
# The theoretical ceiling from Gideon's source is CMD_MAX_COMMAND_LEN
# (896) minus the 3-byte target/cmd/socket_id frame overhead = 893
# (see software/io/command_interface/command_intf.h and
# network_target.cc).  Live U64E testing showed the firmware truncates
# by exactly one byte at that boundary: pushing 893 payload bytes
# produces a 892-byte UDP datagram on the wire (verified with
# /tmp/uci_udp_ceiling_probe.py — 255..892 round-trip clean, 893
# arrives as 892).  Likely a fencepost in how the firmware counts
# command->length.  Pushing 892 round-trips clean; the 6502 routine in
# build_socket_write was simulator-verified for sizes through 893 so
# the discrepancy is firmware-side, not harness-side.
SOCKET_WRITE_MAX_BYTES = 892

# Default input slots for build_socket_write(turbo_safe=True) (issue #346).
# The turbo routine is 446 B at $C000 and covers the legacy $C100/$C101/$C1FF
# defaults. Data goes in the uci_socket_write buffer; the length sits right
# after a maximum payload -- the slot uci_socket_write itself uses for 892
# bytes -- so it clears every payload the builder accepts and every routine.
_TURBO_WRITE_DATA_ADDR = _WRITE_DATA_BUF_ADDR                          # $C500
_TURBO_WRITE_LEN_ADDR  = _WRITE_DATA_BUF_ADDR + SOCKET_WRITE_MAX_BYTES  # $C87C

#: Bytes of ``[len_lo][len_hi]`` the firmware prefixes to a socket-read reply.
_SOCKET_READ_HEADER_LEN = 2

#: Largest *max_len* the single-block drain serves. Its loop indexes with Y,
#: so header + payload must stay under 256; a longer read takes the
#: multi-block routine (issue #420).
SOCKET_READ_MAX_BYTES = 255 - _SOCKET_READ_HEADER_LEN

#: Most a ``READ_SOCKET`` can return: firmware carrying upstream #802
#: (c0fd6d70, in the public v3.15; bce4535e has it) refuses a longer request with
#: ``82,PARAMETER(S) OUT OF RANGE`` (``network_target.h``
#: ``NET_MAX_SOCKET_READ``).  Firmware without it -- 3.15 builds cut before
#: it and everything older -- refuses anything above 894 the same way
#: (``CMD_MAX_REPLY_LEN - 2``), and 894 itself is not safe there -- see
#: :data:`_PRE_315_SAFE_READ`.
NET_MAX_SOCKET_READ = 1472

#: Where the multi-block read routine stores ``[len_lo][len_hi][payload]``:
#: the ``uci_socket_write`` buffer, extended to hold a 1472-byte reply
#: (``$C500-$CAC1``).  ``$C200`` has only 240 bytes before the length fields.
_LONG_READ_BUF_ADDR = _WRITE_DATA_BUF_ADDR

#: 16-bit store countdown for the multi-block drain -- the socket-write
#: inner-loop slots, which no read routine shares a run with.
_READ_REMAIN_LO = _INNER_LOOP_CNT_LO   # $C400
_READ_REMAIN_HI = _INNER_LOOP_CNT_HI   # $C401

#: Extra timeout per requested byte for a ``turbo_safe`` read: each stored
#: byte crosses two fences, ~2.5 ms each at 1 MHz (see ``_build_fence``),
#: so 5 ms, plus margin (#479).
_TURBO_READ_SECONDS_PER_BYTE = 0.006

#: Largest READ_SOCKET that drains safely on firmware without upstream #802:
#: its single reply block is header + payload in an 896-byte buffer, and a block
#: that fills the buffer exactly is never reported drained (#479).
_PRE_315_SAFE_READ = 893

#: RAM the multi-block read routine writes, besides the sentinel/error flags
#: and its own self-modified store operand: status buffer and length fields
#: (``$C300-$C3FF``), the store countdown (``$C400-$C401``) and the reply
#: buffer (``$C500-$CAC1``).  Inclusive ``(first, last)`` pairs, the form
#: :func:`_execute_uci_routine`'s *output_spans* takes (#484).
_MULTIBLOCK_READ_OUTPUT_SPANS = (
    (_STATUS_ADDR, _ERROR_ADDR),
    (_READ_REMAIN_LO, _READ_REMAIN_HI),
    (_LONG_READ_BUF_ADDR, _LONG_READ_BUF_ADDR + NET_MAX_SOCKET_READ
     + _SOCKET_READ_HEADER_LEN - 1),
)

#: The header ``read_socket`` sends when the receive failed (``ret = -1``),
#: alongside ``02,NO DATA``.
_NO_DATA_HEADER = 0xFFFF


def _input_addr(addr: int | None, turbo_safe: bool, plain: int,
                turbo: int) -> int:
    """Resolve a staged-input address a builder reads (issue #322).

    ``None`` picks the default for the routine's size class: plain routines
    (118-176 B at ``$C000``) end below ``$C100`` and keep that legacy slot,
    so their bytes are unchanged; turbo routines (366-509 B) cover ``$C100``,
    so their input is staged past every routine's footprint, in the
    ``uci_socket_write`` slots (``$C403`` socket id, ``$C500`` buffer).
    """
    if addr is not None:
        return addr
    return turbo if turbo_safe else plain


def _refuse_input_in_routine(name: str, addr: int, code_addr: int,
                             code: list[int] | bytes) -> None:
    """Refuse an input address inside the routine that reads it (#322).

    ``_execute_uci_routine`` writes the routine after the helper staged its
    input, so an input byte in ``[code_addr, code_addr + len(code))`` is
    overwritten by the routine's own code before it runs.
    """
    end = code_addr + len(code)
    if code_addr <= addr < end:
        raise ValueError(
            f"{name}=${addr:04X} lies inside the {len(code)}-byte routine at "
            f"${code_addr:04X}-${end - 1:04X}; the upload would overwrite the "
            f"staged input (issue #322)"
        )


def _lo(addr: int) -> int:
    return addr & 0xFF


def _hi(addr: int) -> int:
    return (addr >> 8) & 0xFF


# ---------------------------------------------------------------------------
# Turbo-safety delay fence (6502 emitter)
# ---------------------------------------------------------------------------

def _build_fence() -> list[int]:
    """6502 fragment: nested delay loop ~52 us at 48 MHz, ~2.5 ms at 1 MHz.

    Preserves A and X across the delay so callers that staged a status byte
    in A (e.g. immediately after ``LDA $DF1C``) can still run ``AND #mask``
    with the correct value afterwards.  18 bytes total.

    Layout (byte offsets within the emitted fence)::

        +0:  PHA                ; save A                     (1 byte)
        +1:  TXA                                             (1 byte)
        +2:  PHA                ; save X                     (1 byte)
        +3:  LDX #UCI_FENCE_OUTER                            (2 bytes)
        +5:  LDY #UCI_FENCE_INNER  ; outer                   (2 bytes)
        +7:  DEY                   ; inner                   (1 byte)
        +8:  BNE inner  ; -3                                 (2 bytes)
        +10: DEX                                             (1 byte)
        +11: BNE outer  ; -8                                 (2 bytes)
        +13: PLA                                             (1 byte)
        +14: TAX                ; restore X                  (1 byte)
        +15: PLA                ; restore A                  (1 byte)
        +16: (next instruction)

    Matches c64-https `uci_fence` macro semantics (preserves A/X, ~52 us
    at 48 MHz), implemented with LDY/DEY/BNE to avoid importing SBC into
    the builder opcode set.

    **Y is not preserved: the fence always exits with Y = 0.**  A loop that
    crosses a fence must index with X (the turbo reply drains and the
    hostname loop do), or save Y around it (``build_socket_write`` does).
    Indexing with Y lost the index on every pass (issue #298).
    """
    _DEY = 0x88
    return [
        _PHA,                           # +0   save A
        _TXA,                           # +1
        _PHA,                           # +2   save X
        _LDX_IMM, UCI_FENCE_OUTER,      # +3..+4
        # outer (+5):
        _LDY_IMM, UCI_FENCE_INNER,      # +5..+6
        # inner (+7):
        _DEY,                           # +7
        _BNE, 0xFD,                     # +8..+9   rel=-3 back to DEY
        _DEX,                           # +10
        _BNE, 0xF8,                     # +11..+12 rel=-8 back to outer LDY
        _PLA,                           # +13
        _TAX,                           # +14      restore X
        _PLA,                           # +15      restore A
    ]


# Size of the fence emitted by _build_fence() — exposed so builders can
# compute branch offsets that jump over fence expansions when turbo-safe.
_FENCE_BYTES = 16


# ---------------------------------------------------------------------------
# Generic UCI command routine builder fragments
# ---------------------------------------------------------------------------

def _build_abort_preamble() -> list[int]:
    """6502 fragment: send ABORT to clear any pending UCI state, and wait for it.

    Best practice: issue ABORT ($04) before starting a new command
    sequence to ensure a clean slate.  The FPGA only latches it as
    :data:`BIT_ABORT_PENDING`; the firmware services it later, from its
    command task, with ``HANDSHAKE_RESET`` -- which also resets the command
    pointer and forces the state to idle (``command_intf.cc`` ``run_task``,
    ``command_protocol.vhd``).  A command byte written before that lands is
    lost, so the fragment polls until the bit clears (issue #419; a fixed
    ``LDX #$FF`` delay stood here and lost the race at 48 MHz).

    Layout: ``LDA #$04 / STA $DF1C / wait: LDA $DF1C / AND #$04 / BNE wait``.
    """
    return [
        _LDA_IMM, CMD_ABORT,
        _STA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
        _LDA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
        _AND_IMM, BIT_ABORT_PENDING,
        _BNE, 0xF9,       # BNE -7 (back to LDA $DF1C)
    ]


def _build_wait_idle() -> list[int]:
    """6502 fragment: wait until UCI is idle (STATE==0 and CMD_BUSY==0).

    Polls $DF1C, masks with 0x31, loops until zero.
    """
    # loop: LDA $DF1C(3); AND #$31(2); BNE loop(2) = 7 bytes
    # BNE at byte 5, next=7, target=0: offset = 0-7 = -7 = 0xF9
    return [
        _LDA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
        _AND_IMM, _IDLE_MASK,
        _BNE, 0xF9,
    ]


def _build_push_and_wait() -> list[int]:
    """6502 fragment: push command, then wait until the reply is valid.

    Waits for :data:`_REPLY_WAIT_MASK` -- STATE bit 5 or the error bit --
    not for bit 0 (CMD_BUSY) to clear, which comes before the reply is in
    the queues (issue #486).  Same 12 bytes as the old bit-0 wait.  Like the
    other waits it is unbounded on the 6510; the host's sentinel timeout and
    CPU reset (:func:`_execute_uci_routine`) bound it.  Two cases never end
    it and so run to that timeout: a target with the no-reply bit
    (:func:`build_uci_command` refuses one), and an ABORT serviced while it
    waits (the firmware resets the state to ``00``).
    """
    # LDA #$01(2); STA $DF1C(3); LDA $DF1C(3); AND #mask(2); BEQ wait(2)
    # wait loop at byte 5; BEQ at byte 10; next=12; target=5; offset=-7=0xF9
    return [
        _LDA_IMM, CMD_PUSH,
        _STA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
        _LDA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
        _AND_IMM, _REPLY_WAIT_MASK,
        _BEQ, 0xF9,
    ]


def _build_check_error(error_addr: int) -> list[int]:
    """6502 fragment: check error bit, set error_addr=$FF if set, clear error.

    Byte layout (17 bytes):
    0: LDA $DF1C(3)=3; AND #$08(2)=5; BEQ +10(2)=7;
    7: LDA #$FF(2)=9; STA error_addr(3)=12; LDA #$08(2)=14; STA $DF1C(3)=17
    BEQ at 5, next=7, skip 10 bytes to 17 (end).
    """
    return [
        _LDA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
        _AND_IMM, BIT_ERROR,
        _BEQ, 10,
        _LDA_IMM, 0xFF,
        _STA_ABS, _lo(error_addr), _hi(error_addr),
        _LDA_IMM, CMD_CLR_ERR,
        _STA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
    ]


def _build_read_response(resp_addr: int, resp_len_addr: int,
                         count_overflow: bool = False) -> list[int]:
    """6502 fragment: read response data into resp_addr, count into resp_len_addr.

    Each byte read is acknowledged with CMD_NEXT_DATA ($02) written to
    $DF1C so the UCI advances to the next data byte (or returns to idle
    when all data has been consumed).

    Reads consecutively with **no** control write between reads: the read
    strobe advances the queue pointer in hardware (``command_protocol.vhd``).
    Writing CMD_NEXT_DATA here would be a DATA_ACC accept, which resets both
    queues and truncates the reply to its first byte (issue #155). The single
    accept belongs in :func:`_build_acknowledge`, after the status drain.

    Byte layout (27 bytes):
    0: LDY #$00(2)=2; STA resp_len(3)=5; STA resp_len+1(3)=8
    8: LDA $DF1C(3)=11; AND #$80(2)=13; BEQ +9(2)=15
    15: LDA $DF1E(3)=18; STA resp,Y(3)=21; INY(1)=22; BNE -16(2)=24
    24: STY resp_len(3)=27
    BEQ at 13, next=15, target=24(STY): offset = 24-15 = 9
    BNE at 22, next=24, target=8(loop): offset = 8-24 = -16 = 0xF0
    INY sets Z only on wrap, so the BNE also bounds the drain at 256 bytes.
    The count is Y, so after 256 stored bytes it reads 0, the same as for no
    reply at all.

    With *count_overflow* (issue #594) the length word is zeroed with Y
    rather than A, and an ``INC resp_len+1`` (3 bytes, 30 in all) sits on
    the wrap path, between the ``BNE`` and ``done``: a drain that stored 256
    bytes then leaves ``$0100`` in the word, which a caller can tell from an
    empty reply. The default layout is unchanged.
    """
    if not count_overflow:
        return [
            _LDY_IMM, 0x00,
            _STA_ABS, _lo(resp_len_addr), _hi(resp_len_addr),
            _STA_ABS, _lo(resp_len_addr + 1), _hi(resp_len_addr + 1),
            # loop:
            _LDA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
            _AND_IMM, BIT_DATA_AV,
            _BEQ, 9,
            _LDA_ABS, _lo(UCI_RESP_DATA_REG), _hi(UCI_RESP_DATA_REG),
            _STA_ABS_Y, _lo(resp_addr), _hi(resp_addr),
            _INY,
            _BNE, 0xF0,
            # done:
            _STY_ABS, _lo(resp_len_addr), _hi(resp_len_addr),
        ]
    return [
        _LDY_IMM, 0x00,
        _STY_ABS, _lo(resp_len_addr), _hi(resp_len_addr),
        _STY_ABS, _lo(resp_len_addr + 1), _hi(resp_len_addr + 1),
        # loop:
        _LDA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
        _AND_IMM, BIT_DATA_AV,
        _BEQ, 12,                       # -> done
        _LDA_ABS, _lo(UCI_RESP_DATA_REG), _hi(UCI_RESP_DATA_REG),
        _STA_ABS_Y, _lo(resp_addr), _hi(resp_addr),
        _INY,
        _BNE, 0xF0,
        _INC_ABS, _lo(resp_len_addr + 1), _hi(resp_len_addr + 1),   # 256 stored
        # done:
        _STY_ABS, _lo(resp_len_addr), _hi(resp_len_addr),
    ]


def _check_status_max_len(max_len: int) -> None:
    if not 1 <= max_len <= 0xFF:
        raise ValueError(
            f"status max_len must be 1..255 (Y-indexed store), got {max_len}"
        )


def _build_read_status(
    status_addr: int,
    stat_len_addr: int,
    max_len: int = _STATUS_BUF_LEN,
) -> list[int]:
    """6502 fragment: read status string into status_addr, count into stat_len_addr.

    Same structure as _build_read_response but reads from $DF1F and
    checks BIT_STAT_AV (bit 6). No control write between reads — see
    :func:`_build_read_response`. The status queue must be fully drained
    *before* the accept, which destroys it.

    At most *max_len* bytes are stored (default :data:`_STATUS_BUF_LEN`,
    240); the rest are still read, so the queue is drained, but not
    stored.  The firmware may send 256 (``CMD_MAX_STATUS_LEN``), and the
    old ``INY / BNE`` loop stored all of them, through the length fields,
    sentinel and error flag at ``$C3F0-$C3FF`` (issue #281).  The length
    is written as two bytes, high byte an explicit zero.

    ::

            LDY #0 ; STY len ; STY len+1
        loop:
            LDA $DF1C ; AND #STAT_AV ; BEQ done
            LDA $DF1F
            CPY #max_len ; BEQ loop      ; full: drain without storing
            STA status,Y ; INY ; BNE loop  ; Y <= max_len < 256, always taken
        done:
            STY len
    """
    _check_status_max_len(max_len)
    return [
        _LDY_IMM, 0x00,
        _STY_ABS, _lo(stat_len_addr), _hi(stat_len_addr),
        _STY_ABS, _lo(stat_len_addr + 1), _hi(stat_len_addr + 1),
        # loop (+0):
        _LDA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
        _AND_IMM, BIT_STAT_AV,
        _BEQ, 13,                       # +5  -> done (+20)
        _LDA_ABS, _lo(UCI_STATUS_DATA_REG), _hi(UCI_STATUS_DATA_REG),
        _CPY_IMM, max_len,              # +10
        _BEQ, 0xF2,                     # +12 -> loop (-14)
        _STA_ABS_Y, _lo(status_addr), _hi(status_addr),
        _INY,
        _BNE, 0xEC,                     # +18 -> loop (-20)
        # done (+20):
        _STY_ABS, _lo(stat_len_addr), _hi(stat_len_addr),
    ]


def _build_acknowledge() -> list[int]:
    """6502 fragment: accept the reply once, then wait for idle.

    CMD_NEXT_DATA ($02) is the DATA_ACC accept. It is written exactly once,
    after both queues have been drained, and it is **required** — it is what
    releases the interface out of Data More. The drains themselves must not
    write it (issue #155).

    The old comment here claimed writing it to an idle UCI could push the
    interface out of idle, and skipped it. The VHDL does not support that:
    the block is gated on ``state(1)='1'``, so a write while idle is a strict
    no-op. The symptom that motivated the comment is better explained by the
    interface sitting in Data More ("11"), where the accept legitimately
    moves it to "01".

    Never write $06 as a "complete" pulse: bit 2 latches ABORT, which forces
    response_valid/status_valid low for every future reply until the Ultimate
    clears it — unrecoverable client-side.
    """
    return [
        _LDA_IMM, CMD_NEXT_DATA,
        _STA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
    ] + _build_wait_idle()


# ---------------------------------------------------------------------------
# Turbo-safe fragment emitters.
#
# Each of these takes the absolute program counter `pc` at which the fragment
# will be placed, because fence expansion blows the 8-bit branch range
# (-128..+127) on backward loops — those are rewritten as absolute JMPs.
# Forward branches stay as short BEQ/BNE offsets, which we compute from the
# final emitted length.
#
# `fence = True` interleaves the delay-loop fence after every read/write of
# a UCI register ($DF1C-$DF1F). With `fence = False` the turbo-safe variants
# still emit JMP trampolines and long-safe branches, making them strictly
# equivalent to the 1 MHz fragments just with slightly more code — this is
# useful when a caller wants a uniform code path regardless of speed.
# ---------------------------------------------------------------------------

def _build_wait_idle_tsx(pc: int, fence: bool = True) -> list[int]:
    """Turbo-safe variant of ``_build_wait_idle``.

    Emits::

        loop (pc):
            LDA  $DF1C
            <fence>
            AND  #_IDLE_MASK
            BEQ  done
            JMP  loop
        done:
    """
    out: list[int] = []
    loop_addr = pc
    # LDA $DF1C
    out.extend([_LDA_ABS, _lo(UCI_CONTROL_STATUS_REG),
                _hi(UCI_CONTROL_STATUS_REG)])
    if fence:
        out.extend(_build_fence())
    out.extend([_AND_IMM, _IDLE_MASK])
    # BEQ done — skip the JMP trampoline (3 bytes).
    out.extend([_BEQ, 0x03])
    # JMP loop
    out.extend([_JMP_ABS, _lo(loop_addr), _hi(loop_addr)])
    return out


def _build_push_and_wait_tsx(pc: int, fence: bool = True) -> list[int]:
    """Turbo-safe variant of ``_build_push_and_wait``.

    Emits PUSH_CMD + a fixed settle delay + a wait-for-reply loop that uses
    JMP trampolines (since the fence is too wide for short BNE back).  It
    waits for :data:`_REPLY_WAIT_MASK`, not for bit 0 to clear (issue #486);
    same size as the old bit-0 loop::

        LDA #PUSH_CMD
        STA $DF1C
        <fence>
        LDX #UCI_PUSH_SETTLE_ITERS
    settle:
        DEX
        BNE settle
    busy_loop:
        LDA $DF1C
        <fence>
        AND #_REPLY_WAIT_MASK      ; STATE bit 5 or ERROR
        BNE done
        JMP busy_loop
    done:
    """
    out: list[int] = []
    # LDA #CMD_PUSH; STA $DF1C
    out.extend([_LDA_IMM, CMD_PUSH])
    out.extend([_STA_ABS, _lo(UCI_CONTROL_STATUS_REG),
                _hi(UCI_CONTROL_STATUS_REG)])
    if fence:
        out.extend(_build_fence())
    # LDX #n; settle: DEX; BNE settle
    out.extend([_LDX_IMM, UCI_PUSH_SETTLE_ITERS & 0xFF])
    out.append(_DEX)
    out.extend([_BNE, 0xFD])  # -3 back to DEX

    # busy_loop absolute address:
    busy_loop_abs = pc + len(out)
    # LDA $DF1C
    out.extend([_LDA_ABS, _lo(UCI_CONTROL_STATUS_REG),
                _hi(UCI_CONTROL_STATUS_REG)])
    if fence:
        out.extend(_build_fence())
    out.extend([_AND_IMM, _REPLY_WAIT_MASK])
    # BNE done (skip 3-byte JMP)
    out.extend([_BNE, 0x03])
    out.extend([_JMP_ABS, _lo(busy_loop_abs), _hi(busy_loop_abs)])
    return out


def _build_check_error_tsx(
    pc: int, error_addr: int, fence: bool = True,
) -> list[int]:
    """Turbo-safe ``_build_check_error`` with fence between LDA and AND."""
    out: list[int] = []
    out.extend([_LDA_ABS, _lo(UCI_CONTROL_STATUS_REG),
                _hi(UCI_CONTROL_STATUS_REG)])
    if fence:
        out.extend(_build_fence())
    out.extend([_AND_IMM, BIT_ERROR])
    # Error path size is 10 bytes (LDA #$FF + STA + LDA #$08 + STA) + fence
    err_block_len = (
        2                   # LDA #$FF
        + 3                 # STA error_addr
        + 2                 # LDA #CMD_CLR_ERR
        + 3                 # STA $DF1C
        + (_FENCE_BYTES if fence else 0)
    )
    out.extend([_BEQ, err_block_len])
    # error block:
    out.extend([_LDA_IMM, 0xFF])
    out.extend([_STA_ABS, _lo(error_addr), _hi(error_addr)])
    out.extend([_LDA_IMM, CMD_CLR_ERR])
    out.extend([_STA_ABS, _lo(UCI_CONTROL_STATUS_REG),
                _hi(UCI_CONTROL_STATUS_REG)])
    if fence:
        out.extend(_build_fence())
    return out


def _build_read_response_tsx(
    pc: int,
    resp_addr: int,
    resp_len_addr: int,
    fence: bool = True,
    count_overflow: bool = False,
) -> list[int]:
    """Turbo-safe ``_build_read_response`` — fence every UCI read/write,
    use JMP back for the main loop.

    This form does not stop at 256 bytes: X wraps and the drain goes on
    storing from *resp_addr* again, so the count is the reply length modulo
    256. With *count_overflow* (issue #594) each wrap also increments
    ``resp_len+1`` (``BNE +3; INC resp_len+1`` after the ``INX``, 5 bytes),
    so the word holds the number of bytes drained and a caller can tell a
    reply that did not fit. The default layout is unchanged.

    Layout::

        LDX #$00
        STX  resp_len_lo
        STX  resp_len_hi
    loop (pc_loop):
        LDA  $DF1C
        <fence>
        AND  #BIT_DATA_AV
        BEQ  done_trampoline
        JMP  read
    done_trampoline:
        JMP  done
    read:
        LDA  $DF1E
        <fence>
        STA  resp_addr,X
        INX
        JMP  loop
    done:
        STX  resp_len

    The index is X, not Y as in :func:`_build_read_response`: the fence
    exits with Y = 0, so a Y index stored every byte at *resp_addr* and
    recorded length 0 (issue #298). Same size as the Y form.

    No control write inside the loop: that would be a DATA_ACC accept, which
    resets both queues (issue #155). The single accept lives in
    :func:`_build_acknowledge_tsx`.
    """
    out: list[int] = []
    # Preamble: LDX #0; STX resp_len; STX resp_len+1
    out.extend([_LDX_IMM, 0x00])
    out.extend([_STX_ABS, _lo(resp_len_addr), _hi(resp_len_addr)])
    out.extend([_STX_ABS, _lo(resp_len_addr + 1),
                _hi(resp_len_addr + 1)])

    loop_abs = pc + len(out)
    # LDA $DF1C
    out.extend([_LDA_ABS, _lo(UCI_CONTROL_STATUS_REG),
                _hi(UCI_CONTROL_STATUS_REG)])
    if fence:
        out.extend(_build_fence())
    out.extend([_AND_IMM, BIT_DATA_AV])
    # BEQ done_trampoline (3 bytes ahead — skip the "JMP read" trampoline)
    out.extend([_BEQ, 0x03])
    # JMP read  (will patch target after we know where read is)
    jmp_read_pos = len(out)
    out.extend([_JMP_ABS, 0x00, 0x00])  # placeholder
    # done_trampoline: JMP done (placeholder, patched at end)
    jmp_done_pos = len(out)
    out.extend([_JMP_ABS, 0x00, 0x00])  # placeholder

    # read:
    read_abs = pc + len(out)
    out[jmp_read_pos + 1] = _lo(read_abs)
    out[jmp_read_pos + 2] = _hi(read_abs)
    # LDA $DF1E
    out.extend([_LDA_ABS, _lo(UCI_RESP_DATA_REG),
                _hi(UCI_RESP_DATA_REG)])
    if fence:
        out.extend(_build_fence())
    # STA resp_addr,X
    out.extend([_STA_ABS_X, _lo(resp_addr), _hi(resp_addr)])
    out.append(_INX)
    if count_overflow:
        out.extend([_BNE, 0x03])
        out.extend([_INC_ABS, _lo(resp_len_addr + 1), _hi(resp_len_addr + 1)])
    # JMP loop  (no control write — see the docstring)
    out.extend([_JMP_ABS, _lo(loop_abs), _hi(loop_abs)])

    # done:
    done_abs = pc + len(out)
    out[jmp_done_pos + 1] = _lo(done_abs)
    out[jmp_done_pos + 2] = _hi(done_abs)
    # STX resp_len
    out.extend([_STX_ABS, _lo(resp_len_addr), _hi(resp_len_addr)])

    return out


def _build_read_response_multiblock(
    pc: int,
    resp_addr: int,
    resp_len_addr: int,
    limit: int,
    fence: bool,
) -> list[int]:
    """Drain a reply that may span Data More blocks (issue #420).

    Firmware carrying upstream #802 answers a long ``READ_SOCKET`` in
    blocks: the interface reads STATE ``11`` after a block that is not the
    last, a DATA_ACC write moves it to ``01`` while the firmware fills the
    next block, and the last block leaves it at ``10`` (``command_protocol.vhd``;
    ``command_intf.cc``; ``network_target.cc`` ``get_more_data``).  So::

            remain := limit ; len := 0
        loop:
            LDA $DF1C ; AND #DATA_AV ; BNE byte ; JMP block_end
        byte:
            LDA remain_lo ; ORA remain_hi ; BEQ discard
            LDA remain_lo ; BNE +3 ; DEC remain_hi ; DEC remain_lo
            LDA $DF1E
        store:
            STA resp_addr          ; operand advanced in place
            INC store+1 ; BNE +3 ; INC store+2
            INC len_lo ; BNE +3 ; INC len_hi
            JMP loop
        discard:
            LDA $DF1E ; JMP loop
        block_end:
            LDA $DF1C ; AND #$10 ; BNE more ; JMP done   ; STATE 10: last
        more:
            LDA #NEXT_DATA ; STA $DF1C                   ; ask for the next
        wait:
            LDA $DF1C ; AND #$20 ; BNE loop_t ; JMP wait ; STATE 01: filling
        loop_t:
            JMP loop
        done:

    Every ``$DF1C``-``$DF1F`` access is fenced when *fence*.  No index
    register is used, so the fence's ``Y = 0`` exit (#298) does not matter.
    The store operand advances in place and is not reset: the routine is
    uploaded fresh for every call, so run it once per upload.  At most *limit* bytes are stored (the rest are drained and dropped), so
    the buffer's declared span holds whatever the firmware sends; *len* is
    the 16-bit count stored.  The final accept is not here: it belongs to
    :func:`_build_acknowledge`, after the status drain, as for a single
    block -- the status goes out on the last block only.
    """
    f = _build_fence() if fence else []
    ctl = [_lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG)]
    out: list[int] = []

    def here() -> int:
        return pc + len(out)

    def jmp(target: int) -> None:
        out.extend([_JMP_ABS, _lo(target), _hi(target)])

    out.extend([_LDA_IMM, limit & 0xFF,
                _STA_ABS, _lo(_READ_REMAIN_LO), _hi(_READ_REMAIN_LO),
                _LDA_IMM, (limit >> 8) & 0xFF,
                _STA_ABS, _lo(_READ_REMAIN_HI), _hi(_READ_REMAIN_HI),
                _LDA_IMM, 0x00,
                _STA_ABS, _lo(resp_len_addr), _hi(resp_len_addr),
                _STA_ABS, _lo(resp_len_addr + 1), _hi(resp_len_addr + 1)])

    loop = here()
    out.extend([_LDA_ABS, *ctl, *f, _AND_IMM, BIT_DATA_AV, _BNE, 0x03])
    jmp_block_end = len(out)
    jmp(0)
    # byte:
    out.extend([_LDA_ABS, _lo(_READ_REMAIN_LO), _hi(_READ_REMAIN_LO),
                _ORA_ABS, _lo(_READ_REMAIN_HI), _hi(_READ_REMAIN_HI),
                _BEQ, 0x00])
    discard_branch = len(out) - 1
    out.extend([_LDA_ABS, _lo(_READ_REMAIN_LO), _hi(_READ_REMAIN_LO),
                _BNE, 0x03,
                _DEC_ABS, _lo(_READ_REMAIN_HI), _hi(_READ_REMAIN_HI),
                _DEC_ABS, _lo(_READ_REMAIN_LO), _hi(_READ_REMAIN_LO)])
    out.extend([_LDA_ABS, _lo(UCI_RESP_DATA_REG), _hi(UCI_RESP_DATA_REG), *f])
    store = here()
    out.extend([_STA_ABS, _lo(resp_addr), _hi(resp_addr),
                _INC_ABS, _lo(store + 1), _hi(store + 1), _BNE, 0x03,
                _INC_ABS, _lo(store + 2), _hi(store + 2),
                _INC_ABS, _lo(resp_len_addr), _hi(resp_len_addr), _BNE, 0x03,
                _INC_ABS, _lo(resp_len_addr + 1), _hi(resp_len_addr + 1)])
    jmp(loop)
    # discard:
    offset = len(out) - (discard_branch + 1)
    if offset > 0x7F:
        raise AssertionError("multi-block discard branch out of range")
    out[discard_branch] = offset
    out.extend([_LDA_ABS, _lo(UCI_RESP_DATA_REG), _hi(UCI_RESP_DATA_REG), *f])
    jmp(loop)
    # block_end:
    block_end = here()
    out[jmp_block_end + 1:jmp_block_end + 3] = [_lo(block_end), _hi(block_end)]
    # STATE bit 4 is the "more" bit of 10/11 (``state(0)`` in the VHDL).
    out.extend([_LDA_ABS, *ctl, *f, _AND_IMM, 0x10, _BNE, 0x03])
    jmp_done = len(out)
    jmp(0)
    # more:
    out.extend([_LDA_IMM, CMD_NEXT_DATA, _STA_ABS, *ctl, *f])
    wait = here()
    # STATE bit 5 (``state(1)``) is clear while the firmware fills (01).
    out.extend([_LDA_ABS, *ctl, *f, _AND_IMM, 0x20, _BNE, 0x03])
    jmp(wait)
    jmp(loop)
    done = here()
    out[jmp_done + 1:jmp_done + 3] = [_lo(done), _hi(done)]
    return out


def _build_read_status_tsx(
    pc: int,
    status_addr: int,
    stat_len_addr: int,
    fence: bool = True,
    max_len: int = _STATUS_BUF_LEN,
) -> list[int]:
    """Turbo-safe ``_build_read_status`` — same shape as the response
    reader but reads $DF1F and tests BIT_STAT_AV.

    Stores at most *max_len* bytes and drains the rest, as
    :func:`_build_read_status` does (issue #281)::

        LDA $DF1F ; <fence>
        CPX #max_len ; BNE store ; JMP loop   ; full: drain without storing
    store:
        STA status,X ; INX ; JMP loop

    The index is X because the fence exits with Y = 0 (issue #298); see
    :func:`_build_read_response_tsx`.
    """
    _check_status_max_len(max_len)
    out: list[int] = []
    out.extend([_LDX_IMM, 0x00])
    out.extend([_STX_ABS, _lo(stat_len_addr), _hi(stat_len_addr)])
    out.extend([_STX_ABS, _lo(stat_len_addr + 1),
                _hi(stat_len_addr + 1)])

    loop_abs = pc + len(out)
    out.extend([_LDA_ABS, _lo(UCI_CONTROL_STATUS_REG),
                _hi(UCI_CONTROL_STATUS_REG)])
    if fence:
        out.extend(_build_fence())
    out.extend([_AND_IMM, BIT_STAT_AV])
    out.extend([_BEQ, 0x03])
    jmp_read_pos = len(out)
    out.extend([_JMP_ABS, 0x00, 0x00])
    jmp_done_pos = len(out)
    out.extend([_JMP_ABS, 0x00, 0x00])

    read_abs = pc + len(out)
    out[jmp_read_pos + 1] = _lo(read_abs)
    out[jmp_read_pos + 2] = _hi(read_abs)
    out.extend([_LDA_ABS, _lo(UCI_STATUS_DATA_REG),
                _hi(UCI_STATUS_DATA_REG)])
    if fence:
        out.extend(_build_fence())
    out.extend([_CPX_IMM, max_len])
    out.extend([_BNE, 0x03])            # -> store
    out.extend([_JMP_ABS, _lo(loop_abs), _hi(loop_abs)])  # full: drain only
    out.extend([_STA_ABS_X, _lo(status_addr), _hi(status_addr)])
    out.append(_INX)
    out.extend([_JMP_ABS, _lo(loop_abs), _hi(loop_abs)])

    done_abs = pc + len(out)
    out[jmp_done_pos + 1] = _lo(done_abs)
    out[jmp_done_pos + 2] = _hi(done_abs)
    out.extend([_STX_ABS, _lo(stat_len_addr), _hi(stat_len_addr)])

    return out


def _build_acknowledge_tsx(pc: int, fence: bool = True) -> list[int]:
    """Turbo-safe variant of :func:`_build_acknowledge`.

    Writes the single DATA_ACC accept, fences it, then waits for idle.
    """
    out: list[int] = [
        _LDA_IMM, CMD_NEXT_DATA,
        _STA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG),
    ]
    if fence:
        out.extend(_build_fence())
    out.extend(_build_wait_idle_tsx(pc + len(out), fence))
    return out


def _emit_write_cmd_data_tsx(val: int, fence: bool = True) -> list[int]:
    """Fenced LDA #val; STA $DF1D — used to push command/target/param bytes."""
    out = [_LDA_IMM, val & 0xFF,
           _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG)]
    if fence:
        out.extend(_build_fence())
    return out


def _emit_write_cmd_from_mem_tsx(src_addr: int, fence: bool = True) -> list[int]:
    """Fenced LDA src_addr; STA $DF1D — used to push a byte sourced from
    regular C64 memory (e.g. socket ID pre-staged by the host).
    """
    out = [_LDA_ABS, _lo(src_addr), _hi(src_addr),
           _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG)]
    if fence:
        out.extend(_build_fence())
    return out


def _build_abort_preamble_tsx(fence: bool = True) -> list[int]:
    """Turbo-safe :func:`_build_abort_preamble`: fence the ABORT write and
    every poll of the acknowledgement.

    The poll loop is 23 bytes with the fence, so it branches back with a
    plain ``BNE`` rather than a JMP trampoline.
    """
    out = [
        _LDA_IMM, CMD_ABORT,
        _STA_ABS, _lo(UCI_CONTROL_STATUS_REG),
        _hi(UCI_CONTROL_STATUS_REG),
    ]
    if fence:
        out.extend(_build_fence())
    loop = [_LDA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG)]
    if fence:
        loop.extend(_build_fence())
    loop.extend([_AND_IMM, BIT_ABORT_PENDING])
    out.extend(loop)
    out.extend([_BNE, (-(len(loop) + 2)) & 0xFF])
    return out


def _build_sentinel(sentinel_addr: int, value: int = _SENTINEL_DONE) -> list[int]:
    """6502 fragment: write sentinel value."""
    return [
        _LDA_IMM, value,
        _STA_ABS, _lo(sentinel_addr), _hi(sentinel_addr),
    ]


def _build_park(code_so_far_len: int, base: int = _CODE_ADDR) -> list[int]:
    """6502 fragment: JMP to self (park CPU)."""
    park = base + code_so_far_len + 3  # +3 for the JMP instruction itself
    # BUT we add sentinel before park, so caller must include sentinel length
    # Actually, caller adds this after sentinel, so code_so_far_len includes sentinel
    return [_JMP_ABS, _lo(park), _hi(park)]


# ---------------------------------------------------------------------------
# Public assembly builders
# ---------------------------------------------------------------------------

@refuses_bool_address_args
def build_uci_probe(
    result_addr: int = _RESP_ADDR,
    sentinel_addr: int = _SENTINEL_ADDR,
    code_addr: int = _CODE_ADDR,
    turbo_safe: bool = False,
) -> bytes:
    """Build 6502 routine: read UCI ID byte, store at *result_addr*, set sentinel.

    The ID register is at $DF1D (read). A value of 0xC9 confirms UCI
    is present on the hardware.

    :param turbo_safe: If ``True``, insert the delay-loop fence after the
        ``LDA $DF1D`` so the FPGA has time to settle the ID byte before the
        CPU stores it. See :func:`build_uci_command` for background.
    """
    code: list[int] = []
    # Read UCI ID
    code.extend([_LDA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG)])
    if turbo_safe:
        code.extend(_build_fence())
    code.extend([_STA_ABS, _lo(result_addr), _hi(result_addr)])
    # Set sentinel + RTS (routine is dispatched via SYS, returns to BASIC)
    code.extend(_build_sentinel(sentinel_addr))
    code.append(_RTS)
    return bytes(code)


@refuses_bool_address_args
def build_uci_command(
    target: int = TARGET_NETWORK,
    cmd: int = NET_CMD_GET_INTERFACE_COUNT,
    params: bytes | list[int] = b"",
    resp_addr: int = _RESP_ADDR,
    status_addr: int = _STATUS_ADDR,
    resp_len_addr: int = _RESP_LEN_ADDR,
    stat_len_addr: int = _STAT_LEN_ADDR,
    error_addr: int = _ERROR_ADDR,
    sentinel_addr: int = _SENTINEL_ADDR,
    code_addr: int = _CODE_ADDR,
    turbo_safe: bool = False,
    *,
    count_reply_overflow: bool = False,
) -> bytes:
    """Build generic UCI command routine.

    Sends *target* + *cmd* + *params*, reads response and status, sets sentinel.
    Error flag is stored at *error_addr* ($00 = ok, $FF = error).

    :param turbo_safe: If ``True``, emit the delay-loop fence after every UCI
        register access and convert loop-back short branches to JMP trampolines.
        This is required when the U64 CPU runs at turbo speed (8/24/48 MHz) —
        the FPGA behind ``$DF1C``-``$DF1F`` needs ~38 µs to latch writes and
        settle reads. At stock 1 MHz the plain (unfenced) path is faster and
        just as correct. Defaults to ``False`` for backward compatibility.
        At the default ``$C000`` a turbo-safe routine takes at most 4 *params*
        bytes (494 B); a fifth reaches the reply area at ``$C200`` and
        :func:`_execute_uci_routine` refuses it.

    :param count_reply_overflow: keyword-only (issue #594). The reply drain
        indexes one page, so its count wraps at 256. With this set, the word
        at *resp_len_addr* counts past the wrap (``$0100`` or more), so a
        reply that did not fit in 255 bytes can be told from a short or
        empty one; the routine is 3 bytes longer (5 with *turbo_safe*). The
        default leaves every routine byte for byte as it was.

    A *target* with bit 7 set (``CMD_IF_NO_REPLY``) raises ``ValueError``:
    the firmware answers that with ``HANDSHAKE_RESET`` rather than a reply,
    so the post-push wait for a valid reply would never end (#486).
    """
    if target & _CMD_IF_NO_REPLY:
        raise ValueError(
            f"target ${target:02X} has the no-reply bit ($80) set: the firmware "
            "sends no reply for it, and every routine waits for one after the "
            "push (issue #486) -- clear bit 7"
        )
    if isinstance(params, list):
        params = bytes(params)

    code: list[int] = []

    def pc() -> int:
        return code_addr + len(code)

    # Clear error flag
    code.extend([
        _LDA_IMM, 0x00,
        _STA_ABS, _lo(error_addr), _hi(error_addr),
    ])

    # Abort any pending state
    if turbo_safe:
        code.extend(_build_abort_preamble_tsx())
    else:
        code.extend(_build_abort_preamble())

    # Wait for idle
    if turbo_safe:
        code.extend(_build_wait_idle_tsx(pc()))
    else:
        code.extend(_build_wait_idle())

    # Write target byte
    if turbo_safe:
        code.extend(_emit_write_cmd_data_tsx(target))
    else:
        code.extend([
            _LDA_IMM, target,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Write command byte
    if turbo_safe:
        code.extend(_emit_write_cmd_data_tsx(cmd))
    else:
        code.extend([
            _LDA_IMM, cmd,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Write parameter bytes
    for b in params:
        if turbo_safe:
            code.extend(_emit_write_cmd_data_tsx(b))
        else:
            code.extend([
                _LDA_IMM, b,
                _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
            ])

    # Push command and wait
    if turbo_safe:
        code.extend(_build_push_and_wait_tsx(pc()))
    else:
        code.extend(_build_push_and_wait())

    # Check error
    if turbo_safe:
        code.extend(_build_check_error_tsx(pc(), error_addr))
    else:
        code.extend(_build_check_error(error_addr))

    # Read response data
    if turbo_safe:
        code.extend(_build_read_response_tsx(
            pc(), resp_addr, resp_len_addr, count_overflow=count_reply_overflow))
    else:
        code.extend(_build_read_response(
            resp_addr, resp_len_addr, count_overflow=count_reply_overflow))

    # Read status string
    if turbo_safe:
        code.extend(_build_read_status_tsx(pc(), status_addr, stat_len_addr))
    else:
        code.extend(_build_read_status(status_addr, stat_len_addr))

    # Acknowledge
    if turbo_safe:
        code.extend(_build_acknowledge_tsx(pc()))
    else:
        code.extend(_build_acknowledge())

    # Sentinel + RTS (routine is dispatched via SYS, returns to BASIC)
    code.extend(_build_sentinel(sentinel_addr))
    code.append(_RTS)

    return bytes(code)


@refuses_bool_address_args
def build_get_ip(
    result_addr: int = _RESP_ADDR,
    status_addr: int = _STATUS_ADDR,
    resp_len_addr: int = _RESP_LEN_ADDR,
    stat_len_addr: int = _STAT_LEN_ADDR,
    error_addr: int = _ERROR_ADDR,
    sentinel_addr: int = _SENTINEL_ADDR,
    code_addr: int = _CODE_ADDR,
    turbo_safe: bool = False,
) -> bytes:
    """Build routine: GET_IP_ADDRESS, stores IP string at *result_addr*.

    :param turbo_safe: see :func:`build_uci_command`.
    """
    return build_uci_command(
        target=TARGET_NETWORK,
        cmd=NET_CMD_GET_IPADDR,
        params=bytes([0x00]),  # interface index 0
        resp_addr=result_addr,
        status_addr=status_addr,
        resp_len_addr=resp_len_addr,
        stat_len_addr=stat_len_addr,
        error_addr=error_addr,
        sentinel_addr=sentinel_addr,
        code_addr=code_addr,
        turbo_safe=turbo_safe,
    )


@refuses_bool_address_args
def build_tcp_connect(
    host_addr: int | None = None,
    port: int = 80,
    result_addr: int = _RESP_ADDR,
    status_addr: int = _STATUS_ADDR,
    resp_len_addr: int = _RESP_LEN_ADDR,
    stat_len_addr: int = _STAT_LEN_ADDR,
    error_addr: int = _ERROR_ADDR,
    sentinel_addr: int = _SENTINEL_ADDR,
    code_addr: int = _CODE_ADDR,
    turbo_safe: bool = False,
) -> bytes:
    """Build routine: TCP_SOCKET_CONNECT.

    The hostname must be pre-loaded at *host_addr* as a null-terminated
    ASCII string.  *port* is encoded little-endian in the command params.
    The socket ID is stored in the first byte of *result_addr*.

    *host_addr* defaults to ``$C100`` for a plain routine and ``$C500``
    (:data:`_TURBO_HOST_ADDR`) for a turbo-safe one, whose 509 bytes cover
    ``$C100``; an explicit address inside the routine raises ``ValueError``
    (issue #322).

    :param turbo_safe: see :func:`build_uci_command`.
    """
    return _build_connect_routine(
        NET_CMD_TCP_CONNECT, host_addr, port,
        result_addr, status_addr, resp_len_addr,
        stat_len_addr, error_addr, sentinel_addr, code_addr,
        turbo_safe=turbo_safe,
    )


@refuses_bool_address_args
def build_udp_connect(
    host_addr: int | None = None,
    port: int = 53,
    result_addr: int = _RESP_ADDR,
    status_addr: int = _STATUS_ADDR,
    resp_len_addr: int = _RESP_LEN_ADDR,
    stat_len_addr: int = _STAT_LEN_ADDR,
    error_addr: int = _ERROR_ADDR,
    sentinel_addr: int = _SENTINEL_ADDR,
    code_addr: int = _CODE_ADDR,
    turbo_safe: bool = False,
) -> bytes:
    """Build routine: UDP_SOCKET_CONNECT (same structure as TCP).

    *host_addr* resolves and is checked as in :func:`build_tcp_connect`.

    :param turbo_safe: see :func:`build_uci_command`.
    """
    return _build_connect_routine(
        NET_CMD_UDP_CONNECT, host_addr, port,
        result_addr, status_addr, resp_len_addr,
        stat_len_addr, error_addr, sentinel_addr, code_addr,
        turbo_safe=turbo_safe,
    )


def _build_connect_routine(
    cmd: int,
    host_addr: int | None,
    port: int,
    result_addr: int,
    status_addr: int,
    resp_len_addr: int,
    stat_len_addr: int,
    error_addr: int,
    sentinel_addr: int,
    code_addr: int,
    turbo_safe: bool = False,
) -> bytes:
    """Build TCP or UDP connect routine with hostname from C64 memory."""
    host_addr = _input_addr(host_addr, turbo_safe, _HOST_ADDR,
                            _TURBO_HOST_ADDR)
    code = _emit_connect_routine(
        cmd, host_addr, port, result_addr, status_addr, resp_len_addr,
        stat_len_addr, error_addr, sentinel_addr, code_addr, turbo_safe,
    )
    _refuse_input_in_routine("host_addr", host_addr, code_addr, code)
    return code


def _emit_connect_routine(
    cmd: int,
    host_addr: int,
    port: int,
    result_addr: int,
    status_addr: int,
    resp_len_addr: int,
    stat_len_addr: int,
    error_addr: int,
    sentinel_addr: int,
    code_addr: int,
    turbo_safe: bool,
) -> bytes:
    port_lo = port & 0xFF
    port_hi = (port >> 8) & 0xFF

    code: list[int] = []

    def pc() -> int:
        return code_addr + len(code)

    # Clear error flag
    code.extend([
        _LDA_IMM, 0x00,
        _STA_ABS, _lo(error_addr), _hi(error_addr),
    ])

    # Abort any pending state
    if turbo_safe:
        code.extend(_build_abort_preamble_tsx())
    else:
        code.extend(_build_abort_preamble())

    # Wait for idle
    if turbo_safe:
        code.extend(_build_wait_idle_tsx(pc()))
    else:
        code.extend(_build_wait_idle())

    # Write target
    if turbo_safe:
        code.extend(_emit_write_cmd_data_tsx(TARGET_NETWORK))
    else:
        code.extend([
            _LDA_IMM, TARGET_NETWORK,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Write command
    if turbo_safe:
        code.extend(_emit_write_cmd_data_tsx(cmd))
    else:
        code.extend([
            _LDA_IMM, cmd,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Write port (LE)
    if turbo_safe:
        code.extend(_emit_write_cmd_data_tsx(port_lo))
        code.extend(_emit_write_cmd_data_tsx(port_hi))
    else:
        code.extend([
            _LDA_IMM, port_lo,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
            _LDA_IMM, port_hi,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Write hostname bytes from host_addr until null terminator
    if turbo_safe:
        # Turbo-safe hostname loop — fence after each STA $DF1D, JMP back
        # for loop (short branch can't reach past a fence expansion).
        #
        #   LDX #0
        #   loop:
        #     LDA host,X       (3)
        #     BEQ +3           (2)  -> skip JMP write_host  (i.e. reached null)
        #     JMP write_host   (3)
        #     ; null: write terminator and fall through
        #     STA $DF1D        (3)
        #     <fence>
        #     JMP after_host
        #   write_host:
        #     STA $DF1D        (3)
        #     <fence>
        #     INX              (1)
        #     BEQ +3           (2)  -> X wrapped 255->0, bail
        #     JMP loop         (3)
        #     ; fall through on X wrap
        #   after_host:
        #
        # X, not Y: the fence exits with Y = 0, so a Y index re-sent
        # host[1] forever and never reached the terminator (issue #298).
        host_loop_abs = pc()
        code.extend([_LDX_IMM, 0x00])
        loop_abs = pc()
        code.extend([_LDA_ABS_X, _lo(host_addr), _hi(host_addr)])
        # BEQ +3 -> skip "JMP write_host" (3 bytes)
        code.extend([_BEQ, 0x03])
        jmp_write_pos = len(code)
        code.extend([_JMP_ABS, 0x00, 0x00])  # patched below
        # Null path: write null terminator, fence, JMP after_host
        code.extend([_STA_ABS, _lo(UCI_CMD_DATA_REG),
                     _hi(UCI_CMD_DATA_REG)])
        code.extend(_build_fence())
        jmp_after_pos = len(code)
        code.extend([_JMP_ABS, 0x00, 0x00])  # patched at end
        # write_host:
        write_host_abs = pc()
        code[jmp_write_pos + 1] = _lo(write_host_abs)
        code[jmp_write_pos + 2] = _hi(write_host_abs)
        code.extend([_STA_ABS, _lo(UCI_CMD_DATA_REG),
                     _hi(UCI_CMD_DATA_REG)])
        code.extend(_build_fence())
        code.append(_INX)
        code.extend([_BEQ, 0x03])  # X wrapped — bail
        code.extend([_JMP_ABS, _lo(loop_abs), _hi(loop_abs)])
        # after_host:
        after_abs = pc()
        code[jmp_after_pos + 1] = _lo(after_abs)
        code[jmp_after_pos + 2] = _hi(after_abs)
        # Keep `host_loop_abs` referenced for future debug; silence linter:
        _ = host_loop_abs
    else:
        # 1 MHz path — short branches are fine.
        # LDY #$00(2); LDA host,Y(3); BEQ +6(2); STA $DF1D(3); INY(1); BNE -11(2)
        # STA $DF1D(3) — write null terminator
        code.extend([
            _LDY_IMM, 0x00,
            # loop:
            _LDA_ABS_Y, _lo(host_addr), _hi(host_addr),
            _BEQ, 6,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
            _INY,
            _BNE, 0xF5,   # -11
            # done_host: write the null terminator
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Push command and wait
    if turbo_safe:
        code.extend(_build_push_and_wait_tsx(pc()))
    else:
        code.extend(_build_push_and_wait())

    # Check error
    if turbo_safe:
        code.extend(_build_check_error_tsx(pc(), error_addr))
    else:
        code.extend(_build_check_error(error_addr))

    # Read response (socket ID in first byte)
    if turbo_safe:
        code.extend(_build_read_response_tsx(pc(), result_addr, resp_len_addr))
    else:
        code.extend(_build_read_response(result_addr, resp_len_addr))

    # Read status
    if turbo_safe:
        code.extend(_build_read_status_tsx(pc(), status_addr, stat_len_addr))
    else:
        code.extend(_build_read_status(status_addr, stat_len_addr))

    # Acknowledge
    if turbo_safe:
        code.extend(_build_acknowledge_tsx(pc()))
    else:
        code.extend(_build_acknowledge())

    # Sentinel + RTS (routine is dispatched via SYS, returns to BASIC)
    code.extend(_build_sentinel(sentinel_addr))
    code.append(_RTS)

    return bytes(code)


@refuses_bool_address_args
def build_socket_write(
    socket_id_addr: int | None = None,
    data_addr: int | None = None,
    data_len_addr: int | None = None,
    status_addr: int = _STATUS_ADDR,
    stat_len_addr: int = _STAT_LEN_ADDR,
    error_addr: int = _ERROR_ADDR,
    sentinel_addr: int = _SENTINEL_ADDR,
    code_addr: int = _CODE_ADDR,
    turbo_safe: bool = False,
) -> bytes:
    """Build routine: SOCKET_WRITE.

    Socket ID is read from *socket_id_addr* (1 byte).  Data is at
    *data_addr*; length is a 16-bit little-endian count at
    ``data_len_addr`` (low byte) and ``data_len_addr + 1`` (high byte).
    Maximum payload is :data:`SOCKET_WRITE_MAX_BYTES` (892) bytes — the
    empirically-verified firmware ceiling.  The theoretical ceiling
    from ``CMD_MAX_COMMAND_LEN - 3`` is 893 but the U64E firmware
    truncates by one byte at that boundary; see the comment on
    :data:`SOCKET_WRITE_MAX_BYTES` for the evidence.

    The inner loop uses self-modifying code on the operand of an
    ``LDA abs,Y`` to advance through pages when ``Y`` wraps, so the
    payload may cross 6502 page boundaries freely (one WRITE_SOCKET
    command on the wire — never fragmented into multiple datagrams).

    Three scratch bytes are emitted into the routine for the 16-bit
    countdown and a Y-register save slot used to bridge the turbo
    delay-loop fence (which clobbers Y):
    :data:`_INNER_LOOP_CNT_LO`, :data:`_INNER_LOOP_CNT_HI`,
    :data:`_INNER_LOOP_Y_SAVE`.

    Callers using the legacy default ``data_len_addr = $C1FF`` should
    note that the high byte now lives at ``$C200`` (the response area).
    Use :func:`uci_socket_write` for the safe layout, or pass an
    explicit ``data_len_addr`` clear of the response/status block.

    The three input addresses default to ``None``, which resolves per
    *turbo_safe* (issue #346): a plain routine keeps ``$C100`` (socket id),
    ``$C101`` (data) and ``$C1FF`` (length), so its bytes are unchanged; a
    turbo-safe routine, whose 428 bytes cover those, uses ``$C403``
    (:data:`_TURBO_SOCKET_ID_ADDR`), ``$C500``
    (:data:`_TURBO_WRITE_DATA_ADDR`) and ``$C87C``
    (:data:`_TURBO_WRITE_LEN_ADDR`, just past a maximum payload).  An
    explicit address inside the emitted routine -- the socket id, the data
    start, or either length byte -- raises ``ValueError``.  The guard checks
    the data *start* only, not the data span: the builder cannot know the
    payload length, so an explicit ``data_addr`` below ``code_addr`` (e.g.
    ``$BF80``) with a runtime payload longer than the gap still runs into
    the routine.

    :param turbo_safe: see :func:`build_uci_command`.
    """
    socket_id_addr = _input_addr(socket_id_addr, turbo_safe, _SOCKET_ID_ADDR,
                                 _TURBO_SOCKET_ID_ADDR)
    data_addr = _input_addr(data_addr, turbo_safe, _DATA_BUF_ADDR,
                            _TURBO_WRITE_DATA_ADDR)
    data_len_addr = _input_addr(data_len_addr, turbo_safe, _DATA_LEN_ADDR,
                                _TURBO_WRITE_LEN_ADDR)
    code: list[int] = []

    def pc() -> int:
        return code_addr + len(code)

    # Clear error
    code.extend([
        _LDA_IMM, 0x00,
        _STA_ABS, _lo(error_addr), _hi(error_addr),
    ])

    # Abort any pending state
    if turbo_safe:
        code.extend(_build_abort_preamble_tsx())
    else:
        code.extend(_build_abort_preamble())

    # Wait idle
    if turbo_safe:
        code.extend(_build_wait_idle_tsx(pc()))
    else:
        code.extend(_build_wait_idle())

    # Target
    if turbo_safe:
        code.extend(_emit_write_cmd_data_tsx(TARGET_NETWORK))
    else:
        code.extend([
            _LDA_IMM, TARGET_NETWORK,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Command
    if turbo_safe:
        code.extend(_emit_write_cmd_data_tsx(NET_CMD_SOCKET_WRITE))
    else:
        code.extend([
            _LDA_IMM, NET_CMD_SOCKET_WRITE,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Socket ID param
    if turbo_safe:
        code.extend(_emit_write_cmd_from_mem_tsx(socket_id_addr))
    else:
        code.extend([
            _LDA_ABS, _lo(socket_id_addr), _hi(socket_id_addr),
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # ------------------------------------------------------------------
    # 16-bit payload loop (max 892 bytes per call — empirical firmware
    # ceiling; see SOCKET_WRITE_MAX_BYTES).
    #
    # SCHEME (both 1 MHz and turbo-safe paths): self-modify the operand
    # of an ``LDA abs,Y`` so Y can wrap freely.  Use a 16-bit countdown
    # in two scratch bytes (cnt_lo / cnt_hi) for the termination check.
    # When Y wraps (Z=1 after INY), bump the high byte of the LDA
    # operand by one page.
    #
    # SETUP (24 bytes, identical on both paths):
    #     LDA data_len_addr     ; copy 16-bit len into cnt_lo/cnt_hi
    #     STA cnt_lo
    #     LDA data_len_addr+1
    #     STA cnt_hi
    #     LDA #<data_addr       ; SMC: patch LDA-abs,Y operand
    #     STA fetch_op+1
    #     LDA #>data_addr
    #     STA fetch_op+2
    #     LDY #$00
    # LOOP (1 MHz path, 34 bytes from loop entry to JMP loop):
    #   loop:
    #     LDA cnt_lo            ; 16-bit zero check
    #     ORA cnt_hi
    #     BEQ done              ; +N forward
    #   fetch_op:
    #     LDA $XXXX,Y           ; operand patched by SMC
    #     STA $DF1D             ; UCI_CMD_DATA_REG
    #     INY                   ; Y++; Z=1 iff Y wrapped 255->0
    #     BNE no_page_wrap      ; +3
    #     INC fetch_op+2        ; advance page on wrap
    #   no_page_wrap:
    #     LDA cnt_lo            ; 16-bit decrement of cnt
    #     BNE no_borrow         ; +3
    #     DEC cnt_hi            ; cnt_lo was 0, borrow from high
    #   no_borrow:
    #     DEC cnt_lo
    #     JMP loop
    #   done:
    #
    # TURBO-SAFE path:
    #   - Insert <fence> (16 bytes) between STA $DF1D and INY.  The
    #     fence preserves A and X but TRASHES Y, so we wrap it with
    #     STY y_save / LDY y_save (3 bytes each) to preserve Y across
    #     the delay.  Loop body grows by 16 + 3 + 3 = 22 bytes.
    #
    # CORRECTNESS NOTES:
    #   - Y starts at 0; SMC base = data_addr.  Iteration N reads
    #     data_addr+N (16-bit) — page increments happen at the exact
    #     moment Y wraps so the addressing is always correct.
    #   - cnt is decremented AFTER each write; the BEQ-done check sees
    #     the post-write count, so len=0 results in zero writes and
    #     len=N results in exactly N writes.
    #   - Branch offsets:
    #       BEQ done   1 MHz: 26    turbo: 26 + 16 + 3 + 3 = 48
    #       BNE no_page_wrap : 3 (3-byte INC over)
    #       BNE no_borrow    : 3 (3-byte DEC over)
    #     All fit in signed 8-bit branch range.
    # ------------------------------------------------------------------
    cnt_lo  = _INNER_LOOP_CNT_LO
    cnt_hi  = _INNER_LOOP_CNT_HI
    y_save  = _INNER_LOOP_Y_SAVE

    # --- Setup: copy 16-bit len into cnt; patch SMC operand. ---
    code.extend([
        _LDA_ABS, _lo(data_len_addr), _hi(data_len_addr),
        _STA_ABS, _lo(cnt_lo), _hi(cnt_lo),
        _LDA_ABS, _lo(data_len_addr + 1), _hi(data_len_addr + 1),
        _STA_ABS, _lo(cnt_hi), _hi(cnt_hi),
        _LDA_IMM, _lo(data_addr),
    ])
    fetch_op_lo_patch_pos = len(code)  # remember to fill in STA target
    # ``STA fetch_op+1`` — we'll patch this STA's operand to point at
    # the LDA-abs,Y operand byte once we know fetch_op's address.
    code.extend([_STA_ABS, 0x00, 0x00])  # patched below
    code.extend([_LDA_IMM, _hi(data_addr)])
    fetch_op_hi_patch_pos = len(code)
    code.extend([_STA_ABS, 0x00, 0x00])  # patched below
    code.extend([_LDY_IMM, 0x00])

    # --- Loop entry ---
    loop_abs = pc()
    code.extend([
        _LDA_ABS, _lo(cnt_lo), _hi(cnt_lo),
        _ORA_ABS, _lo(cnt_hi), _hi(cnt_hi),
    ])
    beq_done_pos = len(code)
    code.extend([_BEQ, 0x00])  # offset patched after we know `done` pos

    # --- fetch_op: LDA $XXXX,Y (SMC operand) ---
    fetch_op_abs = pc()
    code.extend([_LDA_ABS_Y, _lo(data_addr), _hi(data_addr)])
    # Now we know fetch_op's address, so the two earlier STA targets
    # are ``fetch_op + 1`` (low operand byte) and ``fetch_op + 2``
    # (high operand byte).
    fetch_op_operand_lo = fetch_op_abs + 1
    fetch_op_operand_hi = fetch_op_abs + 2
    code[fetch_op_lo_patch_pos + 1] = _lo(fetch_op_operand_lo)
    code[fetch_op_lo_patch_pos + 2] = _hi(fetch_op_operand_lo)
    code[fetch_op_hi_patch_pos + 1] = _lo(fetch_op_operand_hi)
    code[fetch_op_hi_patch_pos + 2] = _hi(fetch_op_operand_hi)

    # --- STA $DF1D ---
    code.extend([_STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG)])

    # --- Optional fence (turbo-safe) with Y save/restore ---
    if turbo_safe:
        code.extend([_STY_ABS, _lo(y_save), _hi(y_save)])
        code.extend(_build_fence())
        code.extend([_LDY_ABS, _lo(y_save), _hi(y_save)])

    # --- INY ; BNE no_page_wrap ; INC fetch_op+2 ; no_page_wrap: ---
    code.append(_INY)
    code.extend([_BNE, 0x03])  # +3 over INC abs
    code.extend([_INC_ABS,
                 _lo(fetch_op_operand_hi), _hi(fetch_op_operand_hi)])

    # --- LDA cnt_lo ; BNE no_borrow ; DEC cnt_hi ; no_borrow: ---
    code.extend([_LDA_ABS, _lo(cnt_lo), _hi(cnt_lo)])
    code.extend([_BNE, 0x03])  # +3 over DEC abs
    code.extend([_DEC_ABS, _lo(cnt_hi), _hi(cnt_hi)])

    # --- DEC cnt_lo ; JMP loop ---
    code.extend([_DEC_ABS, _lo(cnt_lo), _hi(cnt_lo)])
    code.extend([_JMP_ABS, _lo(loop_abs), _hi(loop_abs)])

    # --- done: patch BEQ offset ---
    done_abs = pc()
    beq_target_pc = (code_addr + beq_done_pos + 2)  # PC after BEQ
    branch_offset = done_abs - beq_target_pc
    if not (-128 <= branch_offset <= 127):
        # Sanity guard: the layout above is fixed-size, so this should
        # never fire — but keep the check so a future change that
        # widens the loop body trips loudly instead of silently
        # emitting a wrong branch.
        raise AssertionError(
            f"BEQ done offset {branch_offset} out of 8-bit range; "
            "inner loop body grew beyond branch reach."
        )
    code[beq_done_pos + 1] = branch_offset & 0xFF

    # Push and wait
    if turbo_safe:
        code.extend(_build_push_and_wait_tsx(pc()))
    else:
        code.extend(_build_push_and_wait())

    # Check error
    if turbo_safe:
        code.extend(_build_check_error_tsx(pc(), error_addr))
    else:
        code.extend(_build_check_error(error_addr))

    # Read status
    if turbo_safe:
        code.extend(_build_read_status_tsx(pc(), status_addr, stat_len_addr))
    else:
        code.extend(_build_read_status(status_addr, stat_len_addr))

    # Acknowledge
    if turbo_safe:
        code.extend(_build_acknowledge_tsx(pc()))
    else:
        code.extend(_build_acknowledge())

    # Sentinel + RTS (routine is dispatched via SYS, returns to BASIC)
    code.extend(_build_sentinel(sentinel_addr))
    code.append(_RTS)

    _refuse_input_in_routine("socket_id_addr", socket_id_addr, code_addr, code)
    _refuse_input_in_routine("data_addr", data_addr, code_addr, code)
    _refuse_input_in_routine("data_len_addr", data_len_addr, code_addr, code)
    _refuse_input_in_routine("data_len_addr (high byte)", data_len_addr + 1,
                             code_addr, code)
    return bytes(code)


@refuses_bool_address_args
def build_socket_read(
    socket_id_addr: int | None = None,
    result_addr: int | None = None,
    max_len: int = 255,
    actual_len_addr: int = _RESP_LEN_ADDR,
    status_addr: int = _STATUS_ADDR,
    stat_len_addr: int = _STAT_LEN_ADDR,
    error_addr: int = _ERROR_ADDR,
    sentinel_addr: int = _SENTINEL_ADDR,
    code_addr: int = _CODE_ADDR,
    turbo_safe: bool = False,
    multi_block: bool | None = None,
) -> bytes:
    """Build routine: SOCKET_READ.

    Params: socket_id, length (2 bytes LE).
    Response data goes to *result_addr*, actual length to *actual_len_addr*.

    *multi_block* picks the drain.  ``False`` is the single-block, 8-bit
    drain (at most 256 bytes stored, *result_addr* default ``$C200``); its
    bytes are unchanged for every *max_len* by issue #420.  ``True`` is the
    multi-block drain of :func:`_build_read_response_multiblock`: it follows
    the Data More blocks of firmware carrying upstream #802, stores at most ``max_len + 2`` bytes
    (header included) at *result_addr* (default ``$C500``,
    :data:`_LONG_READ_BUF_ADDR`) and writes a 16-bit count at
    *actual_len_addr*.  ``None`` (the default) means ``True`` exactly when
    *max_len* is above 255, which the single-block drain cannot hold.
    The multi-block routine is 234 bytes plain and 610 turbo-safe
    (``$C000-$C0E9`` / ``$C000-$C261``, clear of the ``$C300`` status buffer),
    so a transport upload at the 128-byte PUT threshold is 2 / 5 PUTs and
    no ``/Temp`` attachment.

    *socket_id_addr* defaults to ``$C100`` for a plain routine and ``$C403``
    (:data:`_TURBO_SOCKET_ID_ADDR`) for a turbo-safe one, which covers
    ``$C100``; an explicit address inside the routine raises ``ValueError``
    (issue #322).

    :param turbo_safe: see :func:`build_uci_command`.
    """
    socket_id_addr = _input_addr(socket_id_addr, turbo_safe, _SOCKET_ID_ADDR,
                                 _TURBO_SOCKET_ID_ADDR)
    if multi_block is None:
        multi_block = max_len > 0xFF
    if result_addr is None:
        result_addr = _LONG_READ_BUF_ADDR if multi_block else _RESP_ADDR
    len_lo = max_len & 0xFF
    len_hi = (max_len >> 8) & 0xFF

    code: list[int] = []

    def pc() -> int:
        return code_addr + len(code)

    # Clear error
    code.extend([
        _LDA_IMM, 0x00,
        _STA_ABS, _lo(error_addr), _hi(error_addr),
    ])

    # Abort any pending state
    if turbo_safe:
        code.extend(_build_abort_preamble_tsx())
    else:
        code.extend(_build_abort_preamble())

    # Wait idle
    if turbo_safe:
        code.extend(_build_wait_idle_tsx(pc()))
    else:
        code.extend(_build_wait_idle())

    # Target + command
    if turbo_safe:
        code.extend(_emit_write_cmd_data_tsx(TARGET_NETWORK))
        code.extend(_emit_write_cmd_data_tsx(NET_CMD_SOCKET_READ))
    else:
        code.extend([
            _LDA_IMM, TARGET_NETWORK,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
            _LDA_IMM, NET_CMD_SOCKET_READ,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Socket ID
    if turbo_safe:
        code.extend(_emit_write_cmd_from_mem_tsx(socket_id_addr))
    else:
        code.extend([
            _LDA_ABS, _lo(socket_id_addr), _hi(socket_id_addr),
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Length (2 bytes LE)
    if turbo_safe:
        code.extend(_emit_write_cmd_data_tsx(len_lo))
        code.extend(_emit_write_cmd_data_tsx(len_hi))
    else:
        code.extend([
            _LDA_IMM, len_lo,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
            _LDA_IMM, len_hi,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Push and wait
    if turbo_safe:
        code.extend(_build_push_and_wait_tsx(pc()))
    else:
        code.extend(_build_push_and_wait())

    # Check error
    if turbo_safe:
        code.extend(_build_check_error_tsx(pc(), error_addr))
    else:
        code.extend(_build_check_error(error_addr))

    # Read response
    if multi_block:
        code.extend(_build_read_response_multiblock(
            pc(), result_addr, actual_len_addr,
            max_len + _SOCKET_READ_HEADER_LEN, fence=turbo_safe,
        ))
    elif turbo_safe:
        code.extend(_build_read_response_tsx(pc(), result_addr, actual_len_addr))
    else:
        code.extend(_build_read_response(result_addr, actual_len_addr))

    # Read status
    if turbo_safe:
        code.extend(_build_read_status_tsx(pc(), status_addr, stat_len_addr))
    else:
        code.extend(_build_read_status(status_addr, stat_len_addr))

    # Acknowledge
    if turbo_safe:
        code.extend(_build_acknowledge_tsx(pc()))
    else:
        code.extend(_build_acknowledge())

    # Sentinel + RTS (routine is dispatched via SYS, returns to BASIC)
    code.extend(_build_sentinel(sentinel_addr))
    code.append(_RTS)

    _refuse_input_in_routine("socket_id_addr", socket_id_addr, code_addr, code)
    return bytes(code)


@refuses_bool_address_args
def build_socket_close(
    socket_id_addr: int | None = None,
    status_addr: int = _STATUS_ADDR,
    stat_len_addr: int = _STAT_LEN_ADDR,
    error_addr: int = _ERROR_ADDR,
    sentinel_addr: int = _SENTINEL_ADDR,
    code_addr: int = _CODE_ADDR,
    turbo_safe: bool = False,
) -> bytes:
    """Build routine: SOCKET_CLOSE.

    Socket ID is read from *socket_id_addr* (1 byte), which resolves and is
    checked as in :func:`build_socket_read`.

    :param turbo_safe: see :func:`build_uci_command`.
    """
    socket_id_addr = _input_addr(socket_id_addr, turbo_safe, _SOCKET_ID_ADDR,
                                 _TURBO_SOCKET_ID_ADDR)
    code: list[int] = []

    def pc() -> int:
        return code_addr + len(code)

    # Clear error
    code.extend([
        _LDA_IMM, 0x00,
        _STA_ABS, _lo(error_addr), _hi(error_addr),
    ])

    # Abort any pending state
    if turbo_safe:
        code.extend(_build_abort_preamble_tsx())
    else:
        code.extend(_build_abort_preamble())

    # Wait idle
    if turbo_safe:
        code.extend(_build_wait_idle_tsx(pc()))
    else:
        code.extend(_build_wait_idle())

    # Target + command
    if turbo_safe:
        code.extend(_emit_write_cmd_data_tsx(TARGET_NETWORK))
        code.extend(_emit_write_cmd_data_tsx(NET_CMD_SOCKET_CLOSE))
    else:
        code.extend([
            _LDA_IMM, TARGET_NETWORK,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
            _LDA_IMM, NET_CMD_SOCKET_CLOSE,
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Socket ID
    if turbo_safe:
        code.extend(_emit_write_cmd_from_mem_tsx(socket_id_addr))
    else:
        code.extend([
            _LDA_ABS, _lo(socket_id_addr), _hi(socket_id_addr),
            _STA_ABS, _lo(UCI_CMD_DATA_REG), _hi(UCI_CMD_DATA_REG),
        ])

    # Push and wait
    if turbo_safe:
        code.extend(_build_push_and_wait_tsx(pc()))
    else:
        code.extend(_build_push_and_wait())

    # Check error
    if turbo_safe:
        code.extend(_build_check_error_tsx(pc(), error_addr))
    else:
        code.extend(_build_check_error(error_addr))

    # Read status
    if turbo_safe:
        code.extend(_build_read_status_tsx(pc(), status_addr, stat_len_addr))
    else:
        code.extend(_build_read_status(status_addr, stat_len_addr))

    # Acknowledge
    if turbo_safe:
        code.extend(_build_acknowledge_tsx(pc()))
    else:
        code.extend(_build_acknowledge())

    # Sentinel + RTS (routine is dispatched via SYS, returns to BASIC)
    code.extend(_build_sentinel(sentinel_addr))
    code.append(_RTS)

    _refuse_input_in_routine("socket_id_addr", socket_id_addr, code_addr, code)
    return bytes(code)


# ---------------------------------------------------------------------------
# Internal: execute routine on U64 via DMA trampoline
# ---------------------------------------------------------------------------

class UCIError(Exception):
    """UCI command returned an error."""


class UCISocketReadTruncatedError(UCIError):
    """A multi-block ``READ_SOCKET`` delivered fewer bytes than its header
    announced (issue #420; owner decision 2026-09-23: raise, not warn).

    :attr:`data` holds the bytes that did arrive and :attr:`announced` the
    length the first block's header reported.
    """

    def __init__(self, announced: int, data: bytes) -> None:
        self.announced = announced
        self.data = data
        super().__init__(
            f"READ_SOCKET header announced {announced} bytes but only "
            f"{len(data)} arrived across the reply blocks"
        )


class UCISocketNotOwnedError(UCIError):
    """A socket call named a handle the network target does not own (#428).

    Since #808 the firmware keeps a table of the sockets it opened for the
    C64 and drops a handle from it when the handle is closed, when a read
    returns 0 -- a TCP peer closed the connection, or a zero-length UDP
    datagram arrived (``network_target.cc`` ``read_socket``) -- and, for every
    handle, on a C64 reset, including the reset ``_execute_uci_routine``
    issues after a routine timeout (#313).  A read, write or close on a
    handle outside the table answers ``EBADF`` (errno 9): open a new one.
    """


#: ``errno`` the network target reports for a handle it does not own
#: (``network_target.cc`` ``owns_socket``; newlib ``EBADF``).
_EBADF = 9

#: The status codes that carry an errno: ``02,NO DATA: <errno>`` (read) and
#: ``12,SEND ERROR`` / ``12,ERROR ON CLOSE: <errno>`` (write, close).
_ERRNO_STATUS = re.compile(r"^(02|12),.*: (\d+)$")


def _raise_if_not_owned(transport: C64Transport, command: str, socket_id: int) -> None:
    """Raise :class:`UCISocketNotOwnedError` on an ``02``/``12`` status with errno 9."""
    status = _read_status_string(transport)
    m = _ERRNO_STATUS.match(status.strip())
    if m and int(m.group(2)) == _EBADF:
        raise UCISocketNotOwnedError(
            f"UCI {command} on socket {socket_id}: {status} -- the network "
            f"target does not own this handle (never opened, closed, closed by "
            f"a C64 reset, or dropped when a read returned 0 because the peer "
            f"closed it; #808)"
        )


class UCIInterfaceAbsentError(UCIError):
    """The UCI identifier is not on the bus, so no UCI routine can run (#359).

    Raised by :func:`_execute_uci_routine` on an Ultimate transport when a
    host read of ``$DF1D`` does not return :data:`UCI_IDENTIFIER` (``$C9``)
    -- before anything is written or typed, instead of the sentinel timeout
    the routine would otherwise end in.

    Measured on the U64E (fw 3.15, paired ABBAAB, n=3 per arm, #359): with
    ``Cartridge Preference`` = External the identifier was absent after
    ``enable_uci`` + ``reset()`` + settle in 3/3 trials and every routine
    timed out, while ``Command Interface`` still read Enabled; with Auto it
    read ``$C9`` and every routine completed.  A config read-back therefore
    cannot detect this state; the identifier register can.

    :ivar identifier: the byte read from ``$DF1D``.
    :ivar cartridge_preference: ``Cartridge Preference``'s current value
        when a single bodyless GET could read it, else ``None``.
    """

    def __init__(self, identifier: int, cartridge_preference: str | None = None) -> None:
        self.identifier = identifier
        self.cartridge_preference = cartridge_preference
        if cartridge_preference is None:
            pref = "could not be read"
        else:
            pref = f"currently reads {cartridge_preference!r}"
        super().__init__(
            f"UCI identifier missing: ${UCI_CMD_DATA_REG:04X} read "
            f"${identifier:02X}, expected ${UCI_IDENTIFIER:02X}. The Command "
            f"Interface slot is not on the C64 bus, so no UCI routine can run "
            f"(it would only time out at the sentinel). Likely cause: "
            f"Cartridge Preference = External ({pref}): measured on the "
            f"U64E (#359, paired ABBAAB, n=3 per arm), External left the "
            f"slot off the bus after a reset 3/3 while 'Command Interface' "
            f"still read Enabled, against Auto reading $C9 and completing "
            f"3/3. Under Auto the slot leaves the bus only if the firmware "
            f"detects a cartridge on the expansion port (source-read, "
            f"c64.cc ConfigureU64SystemBus); the RR-Net was on the port "
            f"throughout both of those arms and was not detected, so a "
            f"cartridge merely being present is not itself the cause. "
            f"Remedy: client.set_config_item('C64 and Cartridge "
            f"Settings', 'Cartridge Preference', 'Auto'), then reset() and "
            f"settle; also confirm the Command Interface is enabled "
            f"(enable_uci). The harness does not change the preference for "
            f"you (issue #359)."
        )


def _read_status_string(
    transport: C64Transport,
    *,
    status_addr: int = _STATUS_ADDR,
    stat_len_addr: int = _STAT_LEN_ADDR,
    max_len: int = _STATUS_BUF_LEN,
) -> str:
    """Read the status string the routine collected, or ``""``.

    Every routine ``build_uci_command`` emits ends with
    ``_build_read_status``, so the firmware's ASCII status sits at
    *status_addr* with its length at *stat_len_addr* whenever the
    command completed -- including for the well-formed replies that
    leave the ``$C3FF`` error flag clear.  ``$C3FF`` is a *protocol*
    fault flag (PUSH while non-idle, ``command_protocol.vhd:157``), not
    the error channel for command outcomes, so this string is the only
    thing that tells e.g. the firmware's three zero-length
    ``GET_IPADDR`` branches apart (``network_target.cc:80-100``).

    The length is the full 2-byte little-endian field, clamped to
    *max_len* (default :data:`_STATUS_BUF_LEN`, the 240 bytes before
    ``$C3F0``).  The drain never records more than that, but a
    one-byte read of a stale or foreign ``$0100`` would report no status
    at all, and an unclamped length would read past the buffer into the
    length fields (issue #281).
    """
    lo, hi = transport.read_memory(stat_len_addr, 2)[:2]
    stat_len = min(lo | (hi << 8), max_len)
    if stat_len == 0:
        return ""
    raw = transport.read_memory(status_addr, stat_len)
    return raw.decode("ascii", errors="replace").rstrip("\x00")


def _empty_reply_message(command: str, transport: C64Transport) -> str:
    """Message for a command that completed with a zero-length reply.

    The firmware answers several failures this way -- a status string
    and no data -- so the status is the whole diagnosis.  Reporting only
    "no data" is what made this indistinguishable from "this device has
    no IP address" for a whole session (issue #273).
    """
    status = _read_status_string(transport)
    if status:
        return f"UCI {command} returned no data: {status}"
    return (
        f"UCI {command} returned no data and no status string "
        f"(${_STAT_LEN_ADDR:04X} was zero)"
    )


def _check_uci_identifier(transport: C64Transport) -> None:
    """Raise :class:`UCIInterfaceAbsentError` unless ``$DF1D`` reads ``$C9`` (#359).

    Only on an :class:`~.backends.ultimate64.Ultimate64Transport`.  The
    failure this detects -- the Command Interface slot left off the bus by
    the firmware's cartridge/bus configuration -- exists only in Ultimate
    firmware, and every other transport keeps its behaviour exactly (no
    extra read).

    Cost: one ``read_memory`` of one byte, which on the U64 is
    ``GET /v1/machine:readmem`` -- bodyless, so zero ``/Temp`` attachments
    on any firmware (only a body-carrying ``POST`` creates one).  On the
    failure path only, one more bodyless ``GET`` of the ``Cartridge
    Preference`` item for the message; it never changes the preference and
    its own failure is swallowed.
    """
    from .backends.ultimate64 import Ultimate64Transport

    if not isinstance(transport, Ultimate64Transport):
        return
    identifier = transport.read_memory(UCI_CMD_DATA_REG, 1)[0]
    if identifier == UCI_IDENTIFIER:
        return
    preference: str | None = None
    try:
        from .backends.ultimate64_helpers import (
            CARTRIDGE_PREFERENCE_ITEM,
            CARTRIDGE_SETTINGS_CATEGORY,
        )

        item = transport.client.get_config_item(
            CARTRIDGE_SETTINGS_CATEGORY, CARTRIDGE_PREFERENCE_ITEM,
        )
        current = item.get("current") if isinstance(item, dict) else None
        preference = current if isinstance(current, str) else None
    except Exception as exc:  # noqa: BLE001 -- diagnostic only
        _log.debug("could not read Cartridge Preference for #359 message: %r", exc)
    raise UCIInterfaceAbsentError(identifier, preference)


#: What a routine at ``$C000`` writes by default: the reply at
#: :data:`_RESP_ADDR`, the status at :data:`_STATUS_ADDR`, the length words,
#: the sentinel and the error flag -- ``$C200-$C3FF``, inclusive.
_DEFAULT_OUTPUT_SPANS: tuple[tuple[int, int], ...] = ((_RESP_ADDR, _ERROR_ADDR),)


def _check_routine_clear_of(
    code_addr: int,
    length: int,
    spans: Sequence[tuple[int, int]],
    flags: Sequence[tuple[str, int]] = (),
) -> None:
    """Raise ``ValueError`` if ``[code_addr, code_addr + length)`` overlaps any
    inclusive ``(first, last)`` span in *spans*, or any ``(name, address)``
    single byte in *flags*."""
    end = code_addr + length
    labelled: list[tuple[int, int, str]] = []
    for first, last in spans:
        if first > last:
            raise ValueError(f"output span ${first:04X}-${last:04X} is reversed")
        if (first, last) == _DEFAULT_OUTPUT_SPANS[0]:
            label = f"the reply area ${first:04X}-${last:04X}"
        else:
            label = f"the output span ${first:04X}-${last:04X}"
        labelled.append((first, last, label))
    labelled.extend((addr, addr, f"{name} at ${addr:04X}") for name, addr in flags)
    for first, last, label in labelled:
        if code_addr <= last and first < end:
            raise ValueError(
                f"{length}-byte routine at ${code_addr:04X} overlaps {label}"
            )


def _screen_tail_note(transport: C64Transport, rows: int = 4) -> str:
    """The last non-blank screen rows, for a timeout message ("" if unreadable).

    A typed ``SYS`` that BASIC rejected (``?SYNTAX  ERROR`` after text left
    on the cursor line, #658) looks exactly like a routine that hung; the
    echoed line says which it was.  Read before the reset clears the screen.
    """
    try:
        from .screen import ScreenGrid

        # The routine that timed out may still be pushing (#705).
        if getattr(type(transport), "_read_screen_codes_stopped", None) is None:
            grid = ScreenGrid.from_transport(transport)
        else:
            grid = ScreenGrid.from_codes(
                transport._read_screen_codes_stopped(),
                transport.screen_cols, transport.screen_rows,
            )
        lines = [ln.rstrip() for ln in grid.text_lines()]
    except Exception:
        return ""
    tail = [ln for ln in lines if ln.strip()][-rows:]
    if not tail:
        return ""
    return "; screen rows at the timeout: " + " | ".join(ln.strip() for ln in tail)


def _reader_while_routine_runs(
    transport: C64Transport,
) -> Callable[[int, int], bytes]:
    """The memory read to use while a UCI routine may still be running.

    ``read_memory_stopped`` where the transport's class offers it (#705: a
    default read can duplicate a byte the routine pushes to ``$DF1D`` on
    firmware with upstream GideonZ/1541ultimate#1252), else ``read_memory``.
    """
    if getattr(type(transport), "read_memory_stopped", None) is None:
        return transport.read_memory
    return transport.read_memory_stopped


def _execute_uci_routine(
    transport: C64Transport,
    code: bytes,
    code_addr: int = _CODE_ADDR,
    sentinel_addr: int = _SENTINEL_ADDR,
    error_addr: int = _ERROR_ADDR,
    timeout: float = _DEFAULT_TIMEOUT,
    *,
    check_identifier: bool = True,
    output_spans: Sequence[tuple[int, int]] = _DEFAULT_OUTPUT_SPANS,
) -> None:
    """Inject and execute a UCI routine on the U64.

    Dispatches via ``SHIFT+RETURN SYS<code_addr>\\r`` injected into the keyboard
    buffer ($0277, length in $00C6). BASIC's command-line processor
    reads the buffer as if the user typed the SYS command, which calls
    the routine as a subroutine via JSR; the routine writes the sentinel
    byte and executes RTS to return to BASIC.

    The prior IMAIN ($0302) vector patch did not work on cold devices
    because BASIC's idle READY loop does not traverse $0302 — only the
    command-line processor (which runs after the user hits RETURN) does.
    On warm machines the patch happened to succeed because prior BASIC
    activity had already exercised that code path; on cold boots the
    routine never fired.

    Sequence:
    1. Clear sentinel and error bytes.
    2. Write CTL_ABORT (0x04) to $DF1C, sleep briefly to drain UCI state.
    3. Write the routine code to *code_addr*.
    4. Inject ``<SHIFT+RETURN>SYS<code_addr>\\r`` at $0277, set keyboard fill count
       at $00C6 to the command length.
    5. Poll sentinel until set or *timeout* expires. From the ``SYS`` until
       the sentinel reads done, every host read uses the transport's stopped
       read where it has one (#705, :func:`_reader_while_routine_runs`).
    6. Check error flag and raise UCIError with status if set.

    Routines dispatched this way MUST end with RTS, not JMP or BRK.

    **On timeout the machine is reset.** The wait fragments
    (:func:`_build_wait_idle`, :func:`_build_push_and_wait` and the turbo
    ``JMP busy_loop`` forms) are unbounded, so a routine whose sentinel never
    arrived may still be executing; the caller's next upload would land on
    live code, in several chunked writes (issue #313). So before raising,
    this calls ``transport.reset(scope="cpu")`` -- on a U64 the bodyless
    ``PUT machine:reset`` (no ``/Temp`` cost), which pulses the 6510 reset
    only and leaves the ``Command Interface`` config and FPGA enable alone
    (firmware ``MENU_C64_RESET`` -> ``C64::reset``, not measured; read at
    tag ``1.1.0``, ``c64.cc:593-601``, and at build C (the U64E's
    earlier fork build), ``c64.cc:612-620``, ``c64_subsys.cc:217-224``,
    ``route_machine.cc:73-85``; unchanged at ``871ad034``) -- then
    sleeps :data:`_TIMEOUT_RESET_SETTLE` so the KERNAL is back at
    ``READY.`` before the next ``SYS`` is typed. It never uses
    ``scope="machine"``: on a U64 that is ``machine:reboot``, which returns
    with the Command-Interface slot disabled. Whatever program was running
    on the C64 is gone after a timeout. It does **not** clear a UCI
    STATE-bit wedge (issue #112): that needs a physical power-cycle.

    **The UCI identifier is checked first** (#359). On an Ultimate
    transport, before anything is written, ``$DF1D`` must read ``$C9``;
    otherwise :class:`UCIInterfaceAbsentError` is raised at once instead of
    the sentinel timeout below. One bodyless GET per routine, zero ``/Temp``
    cost; see :func:`_check_uci_identifier`. It runs per routine, not once
    per ``enable_uci``, because the bus state can change between routines
    (a reset, a runner load, a preference PUT) and the harness has no single
    enable-and-reset site to hang it on. ``check_identifier=False`` skips it
    -- :func:`uci_probe` does, because reporting the identifier is its job.

    **The routine must not overlap what it writes.**  *output_spans* are
    inclusive ``(first, last)`` address pairs; the default is the whole
    ``$C200-$C3FF`` reply area (reply, status, length words, sentinel, error
    flag).  A routine that writes elsewhere -- #420's multi-block read, which
    runs to ``$C26B`` and uses the status page and its own buffer -- passes
    its real spans.  *sentinel_addr* and *error_addr* are checked whatever
    the spans, because the host clears and polls them.

    Raises:
        ValueError: The routine overlaps an output span, the sentinel or the
            error flag, before any write.
        UCIInterfaceAbsentError: On an Ultimate transport whose ``$DF1D``
            does not read ``$C9``, before any write (see above).
        UCIError: If the error flag is set after execution (no reset: the
            routine returned).
        TimeoutError: If sentinel is not set within *timeout* seconds, after
            the reset above. If the reset itself raises, the timeout is still
            what is raised, chained ``from`` the reset's exception, and no
            settle is taken.
    """
    from .transport import TimeoutError

    # Code that overlaps what the routine writes -- or the sentinel and error
    # flag the host clears and polls -- is overwritten mid-run.  The default
    # span is the whole $C200-$C3FF reply area; the largest turbo routine's
    # last byte is $C1FC since #419, a margin of three bytes.
    _check_routine_clear_of(
        code_addr, len(code), output_spans,
        flags=(("the sentinel", sentinel_addr), ("the error flag", error_addr)),
    )

    # The slot must be on the bus before anything is written or typed (#359).
    if check_identifier:
        _check_uci_identifier(transport)

    # Clear sentinel and error
    transport.write_memory(sentinel_addr, bytes([0x00]))
    transport.write_memory(error_addr, bytes([0x00]))

    # Clear any stale UCI state via DMA abort
    transport.write_memory(0xDF1C, bytes([0x04]))  # CTL_ABORT
    time.sleep(0.1)  # Let UCI process the abort

    # Write routine
    transport.write_memory(code_addr, code)

    # Inject "SYS <code_addr>\r" into the keyboard buffer so BASIC's
    # command-line processor JSRs our routine.
    # It starts with SHIFT+RETURN: typed keys are appended to the cursor
    # line, and a character left there by an earlier step made BASIC read
    # "XSYS49152" and answer ?SYNTAX ERROR without calling the routine
    # (#658).  SHIFT+RETURN leaves that line unexecuted, and ends quote mode.
    sys_cmd = bytes([SHIFT_RETURN]) + f"SYS{code_addr}\r".encode("ascii")
    if len(sys_cmd) > 10:
        raise ValueError(
            f"SYS command too long for keyboard buffer: "
            f"{len(sys_cmd)} bytes (max 10). code_addr=${code_addr:04X}"
        )
    transport.write_memory(0x0277, sys_cmd)
    transport.write_memory(0x00C6, bytes([len(sys_cmd)]))

    # Poll sentinel. The routine may be pushing to $DF1D right now (#705).
    read_running = _reader_while_routine_runs(transport)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = read_running(sentinel_addr, 1)
        if val[0] == _SENTINEL_DONE:
            break
        time.sleep(_POLL_INTERVAL)
    else:
        message = (
            f"UCI routine did not complete within {timeout}s "
            f"(sentinel at ${sentinel_addr:04X} never set)"
            f"{_screen_tail_note(transport)}"
        )
        # The routine's wait fragments are unbounded busy-waits, so it may
        # still be executing at code_addr. Stop it before the caller's next
        # upload lands on top of it (issue #313).
        try:
            transport.reset(scope="cpu")
        except Exception as exc:
            _log.warning(
                "UCI routine timed out and the reset that should stop it "
                "failed: %r", exc,
            )
            raise TimeoutError(
                f"{message}; the reset to stop it failed ({exc!r}), so the "
                f"routine may still be running at ${code_addr:04X}"
            ) from exc
        time.sleep(_TIMEOUT_RESET_SETTLE)
        raise TimeoutError(
            f"{message}; the 6510 was reset (scope='cpu') so the routine "
            f"is not left running"
        )

    # Check error flag
    err = transport.read_memory(error_addr, 1)
    if err[0] != 0x00:
        status_msg = _read_status_string(transport)
        raise UCIError(f"UCI command failed: {status_msg}" if status_msg
                       else "UCI command returned error")


# ---------------------------------------------------------------------------
# High-level helpers
# ---------------------------------------------------------------------------

def uci_probe(
    transport: C64Transport,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> int:
    """Read the UCI identification byte.

    Returns the ID value (0xC9 if UCI is present, 0x00 otherwise).

    :param turbo_safe: If ``True``, emit the delay-loop fence required for
        turbo CPU speeds (8/24/48 MHz) on real U64E. See
        :func:`build_uci_command` for background.
    """
    code = build_uci_probe(turbo_safe=turbo_safe)
    # Reporting the identifier is this helper's job: no pre-check (#359).
    _execute_uci_routine(transport, code, timeout=timeout, check_identifier=False)
    return transport.read_memory(_RESP_ADDR, 1)[0]


def uci_get_ip(
    transport: C64Transport,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> str:
    """Query the U64's IP address via UCI GET_IP_ADDRESS.

    Returns the IP address as a dotted-quad string (e.g. ``"192.0.2.64"``).

    :param turbo_safe: see :func:`build_uci_command`.

    .. note::
        The UCI firmware returns 12 raw bytes: IP(4) + Netmask(4) +
        Gateway(4).  This helper extracts the first 4 bytes and formats
        them.  If the response looks like ASCII text (firmware variation),
        it is returned as-is.

    :raises UCIError: on a zero-length reply, carrying the firmware's
        status string.  The firmware has three such branches
        (``network_target.cc:80-100``) and they are only distinguishable
        by that string; this used to return ``""``, which reads as "the
        device has no IP address" (issue #273).
    """
    code = build_get_ip(turbo_safe=turbo_safe)
    _execute_uci_routine(transport, code, timeout=timeout)
    resp_len = transport.read_memory(_RESP_LEN_ADDR, 1)[0]
    if resp_len == 0:
        raise UCIError(_empty_reply_message("GET_IP_ADDRESS", transport))
    raw = transport.read_memory(_RESP_ADDR, resp_len)
    # Firmware returns 12 raw bytes: IP(4)+Netmask(4)+Gateway(4).
    # If the response is exactly 12 bytes and looks binary, parse it.
    # Otherwise treat as ASCII (for compatibility / firmware variations).
    if resp_len == 12 and not all(0x20 <= b < 0x7F for b in raw):
        return f"{raw[0]}.{raw[1]}.{raw[2]}.{raw[3]}"
    return raw.decode("ascii", errors="replace").rstrip("\x00")


def uci_get_interface_count(
    transport: C64Transport,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> int:
    """Query the number of network interfaces via UCI.

    :param turbo_safe: see :func:`build_uci_command`.
    :raises UCIError: on a zero-length reply, carrying the firmware's
        status string.  ``0`` is a plausible interface count, so
        returning it for a failed query was indistinguishable from an
        answer (issue #273).
    """
    code = build_uci_command(
        target=TARGET_NETWORK,
        cmd=NET_CMD_GET_INTERFACE_COUNT,
        turbo_safe=turbo_safe,
    )
    _execute_uci_routine(transport, code, timeout=timeout)
    resp_len = transport.read_memory(_RESP_LEN_ADDR, 1)[0]
    if resp_len == 0:
        raise UCIError(_empty_reply_message("GET_INTERFACE_COUNT", transport))
    return transport.read_memory(_RESP_ADDR, 1)[0]


def uci_tcp_connect(
    transport: C64Transport,
    host: str,
    port: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> int:
    """Open a TCP connection to *host*:*port*.

    Returns the UCI socket ID (used for read/write/close).

    :param turbo_safe: see :func:`build_uci_command`.
    """
    host_bytes = host.encode("ascii") + b"\x00"
    host_addr = _input_addr(None, turbo_safe, _DATA_ADDR, _TURBO_HOST_ADDR)
    transport.write_memory(host_addr, host_bytes)
    code = build_tcp_connect(host_addr, port, turbo_safe=turbo_safe)
    _execute_uci_routine(transport, code, timeout=timeout)
    return transport.read_memory(_RESP_ADDR, 1)[0]


def uci_udp_connect(
    transport: C64Transport,
    host: str,
    port: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> int:
    """Open a UDP socket to *host*:*port*.

    Returns the UCI socket ID.

    :param turbo_safe: see :func:`build_uci_command`.
    """
    host_bytes = host.encode("ascii") + b"\x00"
    host_addr = _input_addr(None, turbo_safe, _DATA_ADDR, _TURBO_HOST_ADDR)
    transport.write_memory(host_addr, host_bytes)
    code = build_udp_connect(host_addr, port, turbo_safe=turbo_safe)
    _execute_uci_routine(transport, code, timeout=timeout)
    return transport.read_memory(_RESP_ADDR, 1)[0]


def uci_socket_write(
    transport: C64Transport,
    socket_id: int,
    data: bytes,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> None:
    """Write *data* to a UCI socket.

    *data* must be at most :data:`SOCKET_WRITE_MAX_BYTES` (892) bytes —
    the EMPIRICALLY-verified firmware ceiling.  Theory from Gideon's
    source (``CMD_MAX_COMMAND_LEN`` 896 minus the 3-byte target / cmd /
    socket_id frame overhead in ``software/io/command_interface/``
    ``command_intf.h`` and ``network_target.cc``) gives 893, but the
    live U64E truncates by one byte at 893: pushing 893 payload bytes
    produces a 892-byte UDP datagram on the wire.  See the comment on
    :data:`SOCKET_WRITE_MAX_BYTES` for the empirical evidence.  One call
    maps 1:1 onto one ``lwip_send`` on the firmware side — for UDP that
    is one datagram on the wire (empirically confirmed by Stream A).

    For payloads larger than 892 bytes, call this function in a loop;
    each call emits its own ``WRITE_SOCKET`` command (and, for UDP, its
    own datagram).

    The data buffer is staged at ``$C500`` (in the harness scratch page,
    clear of the response/status block at ``$C200-$C3FF``); the 16-bit
    little-endian length sits immediately after the payload.  See
    :func:`build_socket_write` for the inner-loop scratch addresses.

    :param turbo_safe: see :func:`build_uci_command`.
    :raises UCISocketNotOwnedError: the network target does not own
        *socket_id* (``"12,SEND ERROR: 9"``) -- e.g. a C64 reset closed it,
        or an earlier read returned 0 (peer closed, or a zero-length UDP
        datagram) and the firmware dropped the handle.
    """
    if len(data) > SOCKET_WRITE_MAX_BYTES:
        raise ValueError(
            f"data must be <= {SOCKET_WRITE_MAX_BYTES} bytes, got {len(data)}"
        )

    # Both addresses live ABOVE the turbo-safe routine footprint
    # (which can extend past $C100 — the legacy socket_id slot — and
    # corrupt it during ``write_memory(code_addr, code)``).
    socket_id_addr = _WRITE_SOCKET_ID_ADDR    # $C403 — 1 byte
    data_area     = _WRITE_DATA_BUF_ADDR      # $C500 — up to 892 bytes
    data_len_addr = data_area + len(data)     # 2 bytes LE (lo, hi)

    transport.write_memory(socket_id_addr, bytes([socket_id]))
    if data:
        transport.write_memory(data_area, data)
    transport.write_memory(
        data_len_addr,
        bytes([len(data) & 0xFF, (len(data) >> 8) & 0xFF]),
    )

    code = build_socket_write(
        socket_id_addr, data_area, data_len_addr,
        turbo_safe=turbo_safe,
    )
    _execute_uci_routine(transport, code, timeout=timeout)
    # The routine drains only the status; $C200 holds an earlier reply.
    _raise_if_not_owned(transport, "WRITE_SOCKET", socket_id)


def uci_socket_read(
    transport: C64Transport,
    socket_id: int,
    max_len: int = 255,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> bytes:
    """Read up to *max_len* bytes from a UCI socket.

    Returns the received data (may be shorter than *max_len*), or ``b""``
    when nothing is queued.

    :param turbo_safe: see :func:`build_uci_command`.
    :raises UCISocketNotOwnedError: the network target does not own
        *socket_id* (``"02,NO DATA: 9"``) -- e.g. a C64 reset closed it, or
        an earlier read returned 0 (peer closed, or a zero-length UDP
        datagram) and the firmware dropped the handle.

    .. note::
        The UCI firmware response is ``[actual_len_lo] [actual_len_hi]
        [data...]`` (``NetworkTarget::read_socket``, which fills
        ``data_message.message[0..1]`` with the byte count and memcpys the
        payload to ``&message[2]``).  The 6502 routine stores that whole
        block at the result address; this helper skips the two header bytes
        and returns only the payload.

    *max_len* up to :data:`SOCKET_READ_MAX_BYTES` (253) uses the
    single-block routine, unchanged.  Above it, up to
    :data:`NET_MAX_SOCKET_READ` (1472), the multi-block routine drains
    every Data More block the firmware sends, into ``$C500``
    (issue #420); the payload length is the first block's header, and
    never more than *max_len* is returned.  When the header announces more
    than arrived, :class:`UCISocketReadTruncatedError` is raised carrying
    the bytes that did arrive (owner decision, 2026-09-23).

    **Above 893 the firmware must carry upstream #802** (c0fd6d70;
    #479).  Without it the firmware answers in one block into an
    896-byte reply buffer: it accepts 894, and an 894-byte reply fills that
    buffer exactly, which the interface never reports as drained
    (``network_target.cc`` ``> CMD_MAX_REPLY_LEN-2``; ``command_protocol.vhd``,
    the response pointer stops at ``buffer_end``; source-read), so the
    routine would spin until the timeout reset.  So, before anything is
    written, ``ValueError`` is raised for:

    * *max_len* above 893 when the client's cached grade rules #802 out or
      is missing -- the C64U on 1.1.0, pre-3.15, an unprobed client;
    * *max_len* == 894 when the grade cannot tell -- a build reporting the bare
      ``"3.15"`` grades ``uci_socket_read_multiblock = None``, because #802 is
      in the public v3.15 but not in the release-candidate commit that began
      the line, and both report ``"3.15"``.  A build reporting ``"3.15a"`` or
      later grades ``True`` (the string was bumped after #802, dddd29b2) and
      allows 894.  On ``None`` an override of ``True`` allows 894, and so does
      a read above 894 that came back whole (the grade is recorded ``True``).

    895 and up stay allowed on a ``None`` grade: a 3.15 build without #802
    refuses them with ``82,PARAMETER(S) OUT OF RANGE``, which returns
    ``b""``, logs a WARNING naming the status and records ``False``.

    An empty socket (``02,NO DATA``, header ``$FFFF``) returns ``b""``.
    With *turbo_safe* the timeout grows by
    :data:`_TURBO_READ_SECONDS_PER_BYTE` per requested byte, for the fences.
    """
    if max_len > NET_MAX_SOCKET_READ:
        raise ValueError(
            f"max_len must be <= {NET_MAX_SOCKET_READ} (the firmware's "
            f"READ_SOCKET ceiling), got {max_len}"
        )
    multiblock = _multiblock_read_grade(transport)
    if max_len > _PRE_315_SAFE_READ and (
        multiblock is False
        or (multiblock is None and max_len == _PRE_315_SAFE_READ + 1)
    ):
        raise ValueError(
            f"max_len {max_len} needs firmware carrying upstream #802 "
            f"(c0fd6d70), which this device's grade does not "
            f"establish: without it a READ_SOCKET of "
            f"{_PRE_315_SAFE_READ + 1} bytes never drains -- ask for at most "
            f"{_PRE_315_SAFE_READ}"
            + (", or at least 895" if multiblock is None else "")
        )
    if turbo_safe:
        timeout += max_len * _TURBO_READ_SECONDS_PER_BYTE

    socket_id_addr = _input_addr(None, turbo_safe, _DATA_ADDR,
                                 _TURBO_SOCKET_ID_ADDR)
    transport.write_memory(socket_id_addr, bytes([socket_id]))

    if max_len > SOCKET_READ_MAX_BYTES:
        return _uci_socket_read_multiblock(
            transport, socket_id, socket_id_addr, max_len, timeout, turbo_safe,
        )

    code = build_socket_read(
        socket_id_addr, max_len=max_len, turbo_safe=turbo_safe,
    )
    _execute_uci_routine(transport, code, timeout=timeout)

    drained = transport.read_memory(_RESP_LEN_ADDR, 1)[0]
    if drained < _SOCKET_READ_HEADER_LEN:
        # No reply block at all, or one too short to carry the count.
        return b""
    header = transport.read_memory(_RESP_ADDR, _SOCKET_READ_HEADER_LEN)
    payload_len = header[0] | (header[1] << 8)
    if payload_len == _NO_DATA_HEADER:
        # lwip_recvmsg returned -1: nothing queued ("02,NO DATA: 11", the
        # 40 ms receive timeout) or a handle the target does not own (#428).
        _raise_if_not_owned(transport, "READ_SOCKET", socket_id)
        return b""
    available = drained - _SOCKET_READ_HEADER_LEN
    if payload_len > available:
        # The firmware reports the *total* reply length in the header, so a
        # count larger than this block delivered means the reply spanned
        # blocks (the #802 firmware's Data More path). This drain reads one
        # block, so return what actually arrived rather than over-reading
        # stale memory.
        _log.warning(
            "uci_socket_read: header reports %d bytes but only %d arrived in "
            "this block — reply spans blocks; returning the first block only",
            payload_len, available,
        )
        payload_len = available
    if payload_len == 0:
        return b""
    return transport.read_memory(
        _RESP_ADDR + _SOCKET_READ_HEADER_LEN, payload_len
    )


def _uci_socket_read_multiblock(
    transport: C64Transport,
    socket_id: int,
    socket_id_addr: int,
    max_len: int,
    timeout: float,
    turbo_safe: bool,
) -> bytes:
    """:func:`uci_socket_read` above the single-block cap (issue #420)."""
    code = build_socket_read(
        socket_id_addr, max_len=max_len, turbo_safe=turbo_safe,
        multi_block=True,
    )
    _execute_uci_routine(transport, code, timeout=timeout,
                         output_spans=_MULTIBLOCK_READ_OUTPUT_SPANS)

    grade_was = _multiblock_read_grade(transport)
    raw = transport.read_memory(_RESP_LEN_ADDR, 2)
    drained = raw[0] | (raw[1] << 8)
    if drained < _SOCKET_READ_HEADER_LEN:
        status = _read_status_string(transport)
        if status.startswith("82"):
            if grade_was is None:
                _record_multiblock_grade(transport, False)
            _log.warning(
                "uci_socket_read: READ_SOCKET of %d bytes returned no reply "
                "(status %r); this firmware refuses READ_SOCKET above 894 bytes",
                max_len, status,
            )
        return b""
    header = transport.read_memory(_LONG_READ_BUF_ADDR, _SOCKET_READ_HEADER_LEN)
    payload_len = header[0] | (header[1] << 8)
    if payload_len == _NO_DATA_HEADER:
        # As on the single-block path: nothing queued, or a handle the
        # target does not own (#428).
        _raise_if_not_owned(transport, "READ_SOCKET", socket_id)
        return b""
    if (
        grade_was is None
        and payload_len > _PRE_315_SAFE_READ
        and drained - _SOCKET_READ_HEADER_LEN == payload_len
    ):
        # A whole reply above one block arrived: the firmware spans blocks.
        _record_multiblock_grade(transport, True)
    available = drained - _SOCKET_READ_HEADER_LEN
    if payload_len > available:
        # The routine stores at most max_len + 2 bytes, so this is also the
        # only place a header above max_len could surface.
        arrived = transport.read_memory(
            _LONG_READ_BUF_ADDR + _SOCKET_READ_HEADER_LEN, available
        ) if available else b""
        raise UCISocketReadTruncatedError(payload_len, arrived)
    if payload_len == 0:
        return b""
    return transport.read_memory(
        _LONG_READ_BUF_ADDR + _SOCKET_READ_HEADER_LEN, payload_len
    )


def _multiblock_read_grade(transport: C64Transport) -> bool | None:
    """Whether *transport*'s device carries upstream #802, as far as its
    cached grade says: ``True``, ``False``, or ``None`` (cannot tell).

    Reads the client's cached grade only (no device traffic).  No client or
    an unprobed one is ``False``.  ``DeviceCapabilities.from_info`` sets
    ``uci_socket_read_multiblock`` to ``False`` below Ultimate-line 3.15,
    ``True`` from ``"3.15a"`` (the string was bumped after #802), and
    ``None`` on the bare ``"3.15"``, which the release candidate (without
    #802) and the public ``v3.15`` tag (with it) both report.  On ``None``
    the first read above one block records the answer (#644); an override
    also sets it.
    """
    caps = getattr(getattr(transport, "client", None), "cached_capabilities", None)
    return False if caps is None else caps.uci_socket_read_multiblock


def _record_multiblock_grade(transport: C64Transport, value: bool) -> None:
    """Record what a read observed in the client's cached grade (#644).

    Called only when the grade was ``None`` (the bare ``3.15`` string).  A
    transport without a recording client is left alone.
    """
    record = getattr(getattr(transport, "client", None), "record_capability", None)
    if record is not None:
        record("uci_socket_read_multiblock", value)


def uci_socket_close(
    transport: C64Transport,
    socket_id: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> None:
    """Close a UCI socket.

    :param turbo_safe: see :func:`build_uci_command`.
    :raises UCISocketNotOwnedError: the network target does not own
        *socket_id* (``"12,ERROR ON CLOSE: 9"``).
    """
    socket_id_addr = _input_addr(None, turbo_safe, _DATA_ADDR,
                                 _TURBO_SOCKET_ID_ADDR)
    transport.write_memory(socket_id_addr, bytes([socket_id]))

    code = build_socket_close(socket_id_addr, turbo_safe=turbo_safe)
    _execute_uci_routine(transport, code, timeout=timeout)
    _raise_if_not_owned(transport, "CLOSE_SOCKET", socket_id)


def _raise_if_no_such_command(transport: C64Transport, command: str) -> None:
    """Raise :class:`UCIError` on a ``21,UNKNOWN COMMAND`` status.

    Upstream firmware's network target has no listener commands
    (``software/io/network/network_target.h``) and answers this for them.
    """
    status = _read_status_string(transport)
    if status.startswith("21,"):
        raise UCIError(
            f"UCI {command}: {status} -- this firmware's network target "
            f"has no such command"
        )


def uci_tcp_listen_start(
    transport: C64Transport,
    port: int,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> None:
    """Raises :class:`UCIError`: upstream has no listener start command.

    :param turbo_safe: see :func:`build_uci_command`.
    :raises UCIError: the firmware has no such command (upstream has none).
    """
    port_lo = port & 0xFF
    port_hi = (port >> 8) & 0xFF
    code = build_uci_command(
        target=TARGET_NETWORK,
        cmd=NET_CMD_TCP_LISTENER_START,
        params=bytes([port_lo, port_hi]),
        turbo_safe=turbo_safe,
    )
    _execute_uci_routine(transport, code, timeout=timeout)
    _raise_if_no_such_command(transport, "TCP_LISTENER_START")


def uci_tcp_listen_state(
    transport: C64Transport,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> int:
    """Raises :class:`UCIError`: upstream has no listener state command.

    Returns 0=idle, 1=listening, 2=connected, 3=bind_error, 4=port_in_use.

    :param turbo_safe: see :func:`build_uci_command`.
    :raises UCIError: the firmware has no such command (upstream has none).
    """
    code = build_uci_command(
        target=TARGET_NETWORK,
        cmd=NET_CMD_GET_LISTENER_STATE,
        turbo_safe=turbo_safe,
    )
    _execute_uci_routine(transport, code, timeout=timeout)
    _raise_if_no_such_command(transport, "GET_LISTENER_STATE")
    resp_len = transport.read_memory(_RESP_LEN_ADDR, 1)[0]
    if resp_len == 0:
        return 0
    return transport.read_memory(_RESP_ADDR, 1)[0]


def uci_tcp_listen_socket(
    transport: C64Transport,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> int:
    """Raises :class:`UCIError`: upstream has no listener socket command.

    Call this after :func:`uci_tcp_listen_state` returns CONNECTED.

    :param turbo_safe: see :func:`build_uci_command`.
    :raises UCIError: the firmware has no such command (upstream has none).
    """
    code = build_uci_command(
        target=TARGET_NETWORK,
        cmd=NET_CMD_GET_LISTENER_SOCKET,
        turbo_safe=turbo_safe,
    )
    _execute_uci_routine(transport, code, timeout=timeout)
    _raise_if_no_such_command(transport, "GET_LISTENER_SOCKET")
    return transport.read_memory(_RESP_ADDR, 1)[0]


def uci_tcp_listen_stop(
    transport: C64Transport,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> None:
    """Raises :class:`UCIError`: upstream has no listener stop command.

    :param turbo_safe: see :func:`build_uci_command`.
    :raises UCIError: the firmware has no such command (upstream has none).
    """
    code = build_uci_command(
        target=TARGET_NETWORK,
        cmd=NET_CMD_TCP_LISTENER_STOP,
        turbo_safe=turbo_safe,
    )
    _execute_uci_routine(transport, code, timeout=timeout)
    _raise_if_no_such_command(transport, "TCP_LISTENER_STOP")


# ---------------------------------------------------------------------------
# Control target (issue #594)
# ---------------------------------------------------------------------------

class UCILockError(UCIError):
    """A control-target command was refused before anything was sent: this
    process does not hold the device's ``DeviceLock``, or the transport is
    not an Ultimate's, so there is no device to hold a lock for."""


@dataclass(frozen=True)
class UCIControlReply:
    """What a control-target command answered.

    :ivar command: the command byte that was sent.
    :ivar status: the firmware's status string, e.g. ``"00,OK"`` or
        ``"21,UNKNOWN COMMAND"``; ``""`` when it sent none (some commands
        answer with an empty status).
    :ivar data: the reply data, ``b""`` when the command has none.
    """

    command: int
    status: str
    data: bytes

    @property
    def status_code(self) -> int | None:
        """The two digits the status starts with, or ``None`` without them."""
        head = self.status[:2]
        return int(head) if len(head) == 2 and head.isdigit() else None

    @property
    def ok(self) -> bool:
        """The status starts with ``00``."""
        return self.status_code == 0


def _require_device_lock(transport: C64Transport, operation: str) -> None:
    """Raise :class:`UCILockError` unless *transport* is an Ultimate's and
    this process holds that device's ``DeviceLock`` (or is the child of a
    verified lock shell). Sends nothing."""
    from .backends.ultimate64 import Ultimate64Transport
    from .backends.ultimate64_temp_gc import lock_held_for, lock_shell_refusal

    if not isinstance(transport, Ultimate64Transport):
        raise UCILockError(
            f"refusing {operation}: the control target is part of an Ultimate's "
            f"firmware and this transport is a {type(transport).__name__}, not an "
            "Ultimate64Transport, so no device lock can be checked for it")
    host = transport.client.host
    why = None if lock_held_for(host) else lock_shell_refusal(host)
    if why is not None:
        raise UCILockError(
            f"refusing {operation} on {host}: this process does not hold the device's "
            f"DeviceLock ({why}). Take it first, e.g. "
            f"DeviceLock({host!r}).acquire_or_raise(timeout=...).")


def uci_control_command(
    transport: C64Transport,
    cmd: int,
    params: bytes | Sequence[int] = b"",
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
    allow_unlisted: bool = False,
) -> UCIControlReply:
    """Send one command to the UCI control target; return its status and reply.

    The command is ``TARGET_CONTROL`` (4), *cmd*, then *params*, sent by a
    6510 routine like every other UCI command here
    (:func:`build_uci_command`, :func:`_execute_uci_routine`). The status
    string and the reply data come back in a :class:`UCIControlReply`
    whatever the status says: a status other than ``00`` is an answer, not
    an exception.

    **Rules**

    * **The caller holds the device's** ``DeviceLock``, and the transport is
      an ``Ultimate64Transport``: checked first, before anything is read or
      written (:class:`UCILockError`).
    * **The Command Interface must be enabled.** Nothing here enables it.
      A slot that is off the bus is detected by the ``$DF1D`` identifier
      read every routine starts with (:class:`UCIInterfaceAbsentError`).
    * **Not while disk or tape I/O is in progress.** The routine is uploaded
      and its result polled with host memory writes and reads, and each of
      those stops the 6510 for a moment while the timers and the serial bus
      run on (#573); it is also typed into the keyboard buffer as a ``SYS``,
      so the machine must be at a BASIC prompt.
    * **Only** :data:`CTRL_CMD_IDENTIFY` **by default.** Any other *cmd* is a
      ``ValueError`` unless ``allow_unlisted`` is ``True`` itself (a truthy
      value of another type is refused). The other control-target commands
      have effects on the machine and on the firmware that this harness has
      not established; with ``allow_unlisted=True`` they are the caller's
      responsibility.
    * **On a timeout the 6510 is reset**, as for every UCI routine: see
      :func:`_execute_uci_routine`.
    * **A reply holds at most 255 bytes.** The drain indexes one page; a
      reply that did not fit raises :class:`UCIError` instead of coming back
      short or empty. The command has run by then.

    Cost on leak-prone firmware: zero ``/Temp`` attachments. The routine
    goes through ``transport.write_memory``, the reads are bodyless, and no
    scratch beyond the UCI layer's own ``$C000-$C3FF`` is used.

    *turbo_safe* is as for :func:`build_uci_command`, which also bounds
    *params* at turbo speed (the routine must end before the reply area).

    * **Not a recorder command after a closed Remote Menu session.** On
      firmware without GideonZ/1541ultimate#1167, a control-target command
      that acts on the tape recorder must not follow a capture or a
      cancelled capture made over a Remote Menu session that has since
      closed (GideonZ/1541ultimate#1166).

    The target number and the command number are read from firmware source
    (see :data:`CTRL_CMD_IDENTIFY`). Run once on a device (2026-11-29, n=1,
    an Ultimate 64 Elite, firmware 3.15a, core 1.50, running a
    work-in-progress firmware build loaded into RAM; a bench runner, not the
    pytest module): identify returned ``00,OK`` and ``CONTROL TARGET V1.1``,
    and one other command sent with ``allow_unlisted=True`` returned
    ``00,OK`` with empty data.

    :raises UCILockError: no lock, or not an Ultimate transport.
    :raises ValueError: *cmd* or a parameter is not a byte, *cmd* is not
        listed, or the routine does not fit; before anything is sent.
    :raises UCIInterfaceAbsentError: ``$DF1D`` does not read ``$C9``.
    :raises UCIError: the interface flagged a protocol error, or the reply
        was longer than 255 bytes.
    :raises TimeoutError: no completion within *timeout* (after the reset).
    """
    _require_device_lock(transport, "a UCI control-target command")
    if isinstance(cmd, bool) or not isinstance(cmd, int) or not 0 <= cmd <= 0xFF:
        raise ValueError(f"control-target command must be a byte 0..255, got {cmd!r}")
    if cmd not in _CONTROL_LISTED and allow_unlisted is not True:
        raise ValueError(
            f"control-target command ${cmd:02X} is not one this module names "
            f"({', '.join(f'${c:02X}' for c in sorted(_CONTROL_LISTED))}). What the "
            "other control-target commands do to the machine and the firmware is not "
            "established by this harness; pass allow_unlisted=True (the bool) if you "
            "take that on.")
    payload = list(params)
    if any(isinstance(b, bool) or not isinstance(b, int) or not 0 <= b <= 0xFF
           for b in payload):
        raise ValueError(f"control-target parameters must be bytes 0..255, got {params!r}")
    code = build_uci_command(
        target=TARGET_CONTROL,
        cmd=cmd,
        params=bytes(payload),
        turbo_safe=turbo_safe,
        count_reply_overflow=True,
    )
    return _run_control_routine(transport, cmd, code, timeout)


def _run_control_routine(
    transport: C64Transport, cmd: int, code: bytes, timeout: float,
) -> UCIControlReply:
    """Run a control-target routine built with ``count_reply_overflow=True``
    and collect its status and reply. The caller has checked the lock."""
    _execute_uci_routine(transport, code, timeout=timeout)
    status = _read_status_string(transport)
    lo, hi = transport.read_memory(_RESP_LEN_ADDR, 2)[:2]
    resp_len = lo | (hi << 8)
    if resp_len > 0xFF:
        raise UCIError(
            f"control-target command ${cmd:02X} replied with {resp_len} bytes or more "
            f"(status {status!r}); this sender holds at most 255, so the reply is not "
            "returned. The command has run.")
    data = bytes(transport.read_memory(_RESP_ADDR, resp_len)) if resp_len else b""
    return UCIControlReply(cmd, status, data)


# ---------------------------------------------------------------------------
# Control target: REU <-> file (issue #607)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class UCIReuReply:
    """What ``LOAD_REU`` / ``SAVE_REU`` answered when it succeeded.

    :ivar command: :data:`CTRL_CMD_LOAD_REU` or :data:`CTRL_CMD_SAVE_REU`.
    :ivar status: the firmware's status string (``"00,OK"``).
    :ivar transferred: bytes moved between the REU and the file: the first
        four reply bytes, a little-endian count.
    :ivar message: the firmware's text after the count, upper-cased by it,
        e.g. ``"REU SAVE: SAVED 2097152 BYTES FROM $     0 TO /USB1/D/X.REU"``.
    """

    command: int
    status: str
    transferred: int
    message: str


class UCIReuError(UCIError):
    """``LOAD_REU`` / ``SAVE_REU`` ran and the firmware reported a failure.

    :ivar command: the command byte.
    :ivar status: the status string, e.g. ``"84,REU NOT ENABLED"``.
    :ivar status_code: its two leading digits as an int, or ``None``. As
        read at upstream master 9709c50b2: ``81`` the command was too short,
        ``84`` the ``RAM Expansion Unit`` item is not enabled, ``85`` the
        file could not be opened, ``86`` (save only) the ``REU Preload
        Offset`` is not below the REU size.
    :ivar result: the signed result word from the reply (``-1`` to ``-3``),
        or ``None`` when the reply carried none.
    :ivar message: the firmware's text, ``""`` when it sent none.
    """

    def __init__(self, command: int, status: str, status_code: int | None,
                 result: int | None, message: str) -> None:
        self.command = command
        self.status = status
        self.status_code = status_code
        self.result = result
        self.message = message
        name = "LOAD_REU" if command == CTRL_CMD_LOAD_REU else "SAVE_REU"
        super().__init__(
            f"UCI {name} failed: status {status!r}, result {result!r}"
            + (f", {message!r}" if message else ""))


def _reu_reply(reply: UCIControlReply) -> UCIReuReply:
    """Decode a ``LOAD_REU`` / ``SAVE_REU`` reply, or raise :class:`UCIReuError`.

    The reply is a 32-bit little-endian result followed by text
    (``control_target.cc:364-368`` at 9709c50b2). With the REU disabled the
    result is ``-2`` and the firmware writes no text; firmware without the
    clear at ``control_target.cc:358`` sends whatever an earlier command left
    in the buffer there, so that text is dropped.
    """
    result = (int.from_bytes(reply.data[:4], "little", signed=True)
              if len(reply.data) >= 4 else None)
    message = reply.data[4:].decode("ascii", errors="replace").rstrip("\x00")
    if result == -2:
        message = ""
    if not reply.ok or result is None or result < 0:
        raise UCIReuError(reply.command, reply.status, reply.status_code, result, message)
    return UCIReuReply(reply.command, reply.status, result, message)


@refuses_bool_address_args
def build_reu_load(code_addr: int = _CODE_ADDR, turbo_safe: bool = False) -> bytes:
    """Build the routine that sends ``LOAD_REU`` to the control target.

    Target 4, command ``$08``, three zero bytes (:data:`_REU_FILE_PARAMS`):
    :func:`build_uci_command` with the reply counted past one page. The
    command names no file: the firmware reads the path from the ``REU Preload
    Image`` config item. *turbo_safe* is as for :func:`build_uci_command`;
    the fenced routine fits below the reply area.
    """
    return build_uci_command(
        target=TARGET_CONTROL, cmd=CTRL_CMD_LOAD_REU, params=_REU_FILE_PARAMS,
        code_addr=code_addr, turbo_safe=turbo_safe, count_reply_overflow=True)


@refuses_bool_address_args
def build_reu_save(code_addr: int = _CODE_ADDR, turbo_safe: bool = False) -> bytes:
    """Build the routine that sends ``SAVE_REU`` (``$09``) to the control
    target; otherwise as :func:`build_reu_load`."""
    return build_uci_command(
        target=TARGET_CONTROL, cmd=CTRL_CMD_SAVE_REU, params=_REU_FILE_PARAMS,
        code_addr=code_addr, turbo_safe=turbo_safe, count_reply_overflow=True)


def uci_reu_load(
    transport: C64Transport,
    *,
    timeout: float = REU_FILE_TIMEOUT,
    turbo_safe: bool = False,
) -> UCIReuReply:
    """Load the REU from the file the ``REU Preload Image`` config item names.

    Sends ``LOAD_REU`` (:func:`build_reu_load`) and returns the firmware's
    answer; :func:`~c64_test_harness.uci_reu_file.reu_load_from_file` puts a
    file on the device, points the config item at it and calls this.

    What the firmware does, read at upstream master 9709c50b2
    (``control_target.cc:349-382``, ``reu_preloader.cc:82-121``): nothing in
    the command names a file, an offset or a length. It opens the path in
    ``REU Preload Image`` and reads up to (``REU Size`` minus ``REU Preload
    Offset``) bytes into the REU from that offset. A shorter file loads what
    it holds and leaves the rest of the REU as it was; a longer one is cut
    off. So :attr:`UCIReuReply.transferred` is the only statement of how much
    was loaded: compare it. With the offset at or past the size the firmware
    loads nothing and still answers ``00,OK`` with a count of 0. A load can
    end early, again with ``00,OK``, when the C64 is reset or writes ABORT
    while it runs.

    The rules of :func:`uci_control_command` apply (``DeviceLock``, an
    ``Ultimate64Transport``, Command Interface enabled, BASIC prompt, no disk
    or tape I/O in progress). Cost on leak-prone firmware: zero ``/Temp``
    attachments.

    **On a timeout the 6510 is reset** (:func:`_execute_uci_routine`), and by
    source that ends a load at its next 64 KiB slice on firmware that has the
    sliced transfer; older firmware reads the file in one call. Do not delete
    or rewrite the file until the device has answered another UCI command.

    Run on one device (an Ultimate 64 Elite running unmodified upstream GideonZ/1541ultimate master 9709c50b2 (it reports 3.15a), 2026-11-30, n=2 runs,
    128 KB REU; see :mod:`c64_test_harness.uci_reu_file` for what was and was
    not exercised).

    :raises UCIReuError: the firmware reported a failure (``84``, ``85``,
        ``81``), or the reply had no result word.
    :raises UCILockError, UCIInterfaceAbsentError, UCIError, TimeoutError:
        as :func:`uci_control_command`.
    """
    _require_device_lock(transport, "UCI LOAD_REU")
    code = build_reu_load(turbo_safe=turbo_safe)
    return _reu_reply(_run_control_routine(transport, CTRL_CMD_LOAD_REU, code, timeout))


def uci_reu_save(
    transport: C64Transport,
    *,
    timeout: float = REU_FILE_TIMEOUT,
    turbo_safe: bool = False,
) -> UCIReuReply:
    """Save the REU to the file the ``REU Preload Image`` config item names.

    Sends ``SAVE_REU`` (:func:`build_reu_save`);
    :func:`~c64_test_harness.uci_reu_file.reu_save_to_file` points the config
    item at a file, calls this and fetches the file.

    What the firmware does, read at upstream master 9709c50b2
    (``reu_preloader.cc:123-179``): it writes (``REU Size`` minus ``REU
    Preload Offset``) bytes of the REU, from that offset, to the path in
    ``REU Preload Image``. **Before it opens the file it deletes the file of
    the same name with the extension** ``.bu`` **and renames an existing
    target to that name** (``set_extension`` cuts the path at its last
    ``.``). It creates no directory. A save is never cut short by a reset or
    an ABORT: after a timeout here the firmware may still be writing.

    Rules, cost and the timeout reset are as for :func:`uci_reu_load`.

    Run on one device (an Ultimate 64 Elite running unmodified upstream GideonZ/1541ultimate master 9709c50b2 (it reports 3.15a), 2026-11-30, n=2 runs,
    128 KB REU; see :mod:`c64_test_harness.uci_reu_file` for what was and was
    not exercised).

    :raises UCIReuError: the firmware reported a failure (``84``, ``85``,
        ``86``, ``81``), or the reply had no result word.
    """
    _require_device_lock(transport, "UCI SAVE_REU")
    code = build_reu_save(turbo_safe=turbo_safe)
    return _reu_reply(_run_control_routine(transport, CTRL_CMD_SAVE_REU, code, timeout))


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Wedge detection — non-blocking $DF1C status sampling
# ---------------------------------------------------------------------------
#
# Issue #112: 6502-side ``uci_wait_idle`` routines that spin on
# ``UCI_STATUS & 0x31 != 0`` with no timeout will hang for ~161s when the
# FPGA gets stuck (typically after 2-3 successful SOCKET_WRITE runs).
# ``client.reboot()`` does NOT recover this state — only a physical
# power-cycle does. See ``docs/u64_recovery.md``.
#
# The primitives below let consumers DETECT the wedge from the host side
# without invoking any unbounded spin: a single ``LDA $DF1C; STA result``
# routine returns whatever state the firmware happens to be in right now,
# and ``uci_wedge_probe`` classifies a short window of samples.
# ---------------------------------------------------------------------------

# Classification strings returned by :class:`UciWedgeProbeResult`.
WEDGE_CLASS_IDLE           = "idle"
WEDGE_CLASS_BUSY_TRANSIENT = "busy_transient"
WEDGE_CLASS_WEDGED         = "wedged"

_WEDGE_RECOMMEND_BUSY = (
    "UCI command processor cycling normally; "
    "retry after current command completes"
)
_WEDGE_RECOMMEND_WEDGED = (
    "UCI STATE-bit stuck. reset()/reboot() typically DO NOT clear this; "
    "physical power-cycle is required. See docs/u64_recovery.md."
)


@refuses_bool_address_args
def build_uci_status_peek(
    result_addr: int = _RESP_ADDR,
    sentinel_addr: int = _SENTINEL_ADDR,
    code_addr: int = _CODE_ADDR,
    turbo_safe: bool = False,
) -> bytes:
    """Build 6502 routine: NON-BLOCKING read of UCI status ($DF1C), store at *result_addr*.

    Unlike :func:`_build_wait_idle`, this routine does NOT spin on
    STATE/CMD_BUSY — it captures whatever state the firmware is in right
    now. That makes it safe to call against a wedged UCI (issue #112)
    without hanging the 6502.

    :param turbo_safe: If ``True``, insert the delay-loop fence after the
        ``LDA $DF1C`` so the FPGA has time to settle the status byte before
        the CPU stores it. See :func:`build_uci_command` for background.
    """
    code: list[int] = []
    # Non-blocking read of UCI status register.
    code.extend([_LDA_ABS, _lo(UCI_CONTROL_STATUS_REG), _hi(UCI_CONTROL_STATUS_REG)])
    if turbo_safe:
        code.extend(_build_fence())
    code.extend([_STA_ABS, _lo(result_addr), _hi(result_addr)])
    # Sentinel + RTS (routine is dispatched via SYS, returns to BASIC).
    code.extend(_build_sentinel(sentinel_addr))
    code.append(_RTS)
    return bytes(code)


def uci_status_peek(
    transport: "C64Transport",
    *,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> int:
    """Non-blocking read of the UCI status register ($DF1C).

    Returns the raw status byte (0-255). Bit layout:
    bit7=DATA_AV, bit6=STAT_AV, bits5:4=STATE, bit3=ERROR, bit0=CMD_BUSY.

    Use :func:`uci_wedge_probe` for classified multi-sample diagnostics.

    :param turbo_safe: If ``True``, emit the delay-loop fence required for
        turbo CPU speeds (8/24/48 MHz) on real U64E. See
        :func:`build_uci_command` for background.
    """
    code = build_uci_status_peek(turbo_safe=turbo_safe)
    _execute_uci_routine(transport, code, timeout=timeout)
    return transport.read_memory(_RESP_ADDR, 1)[0]


@dataclass(frozen=True)
class UciWedgeProbeResult:
    """Result of a :func:`uci_wedge_probe` sampling window.

    :ivar samples: Raw ``$DF1C`` bytes captured over the probe window.
    :ivar classification: One of ``"idle"``, ``"busy_transient"``, or
        ``"wedged"``.
    :ivar recommendation: Human-readable next-step text, or ``None`` when
        the UCI is idle (no action required).
    """

    samples: tuple[int, ...]
    classification: str
    recommendation: str | None

    @property
    def is_wedged(self) -> bool:
        """``True`` when every sample shows STATE or CMD_BUSY set."""
        return self.classification == WEDGE_CLASS_WEDGED

    @property
    def is_idle(self) -> bool:
        """``True`` when every sample shows STATE==0 and CMD_BUSY==0."""
        return self.classification == WEDGE_CLASS_IDLE


def uci_wedge_probe(
    transport: "C64Transport",
    *,
    samples: int = 4,
    sample_interval: float = 0.25,
    timeout: float = _DEFAULT_TIMEOUT,
    turbo_safe: bool = False,
) -> UciWedgeProbeResult:
    """Sample $DF1C *samples* times and classify the UCI state.

    Issues *samples* consecutive :func:`uci_status_peek` calls separated by
    *sample_interval* seconds of host-side ``time.sleep`` and classifies the
    result:

    - ``"idle"`` — every sample has ``byte & 0x31 == 0``
    - ``"busy_transient"`` — at least one sample is idle and at least one
      sample shows STATE or CMD_BUSY set (i.e. the command processor is
      cycling normally)
    - ``"wedged"`` — every sample has ``byte & 0x31 != 0`` (the FPGA's
      STATE bit is stuck; ``reset()``/``reboot()`` will NOT recover —
      physical power-cycle required, see issue #112).

    :param samples: Number of $DF1C reads to take. Must be ``>= 2`` so the
        wedged-vs-transient distinction is well-defined.
    :param sample_interval: Host-side sleep between samples, seconds.
    :param timeout: Per-peek SYS-dispatch timeout, seconds.
    :param turbo_safe: see :func:`build_uci_command`.
    :raises ValueError: If *samples* < 2.
    """
    if samples < 2:
        raise ValueError(
            f"uci_wedge_probe requires samples >= 2 to distinguish wedged "
            f"from transient busy, got samples={samples}"
        )

    collected: list[int] = []
    for i in range(samples):
        collected.append(uci_status_peek(
            transport, timeout=timeout, turbo_safe=turbo_safe,
        ))
        if i + 1 < samples:
            time.sleep(sample_interval)

    busy = [b for b in collected if (b & _IDLE_MASK) != 0]
    idle = [b for b in collected if (b & _IDLE_MASK) == 0]

    if not busy:
        classification = WEDGE_CLASS_IDLE
        recommendation: str | None = None
    elif idle:
        classification = WEDGE_CLASS_BUSY_TRANSIENT
        recommendation = _WEDGE_RECOMMEND_BUSY
    else:
        classification = WEDGE_CLASS_WEDGED
        recommendation = _WEDGE_RECOMMEND_WEDGED

    return UciWedgeProbeResult(
        samples=tuple(collected),
        classification=classification,
        recommendation=recommendation,
    )


# ---------------------------------------------------------------------------
# UCI config helpers (REST API — require Ultimate64Client, not transport)
# ---------------------------------------------------------------------------

_UCI_CATEGORY = "C64 and Cartridge Settings"
_UCI_ITEM = "Command Interface"


def get_uci_enabled(client: "Ultimate64Client") -> bool:
    """Return ``True`` if UCI (Command Interface) is currently enabled.

    Reads the ``C64 and Cartridge Settings`` category from the device
    and checks whether the ``Command Interface`` item is ``"Enabled"``.

    :param client: Connected :class:`Ultimate64Client` instance.
    :returns: ``True`` when UCI is enabled, ``False`` otherwise.
    """
    resp = client.get_config_category(_UCI_CATEGORY)
    inner = resp.get(_UCI_CATEGORY, {})
    return inner.get(_UCI_ITEM) == "Enabled"


def enable_uci(client: "Ultimate64Client") -> None:
    """Enable UCI (Command Interface) on the device.

    Sets ``Command Interface`` to ``"Enabled"`` in the
    ``C64 and Cartridge Settings`` category.  The change is **not**
    saved to flash: it lives in firmware RAM, survives ``reboot()`` (a
    C64-level reset) and is lost only at a firmware power-on.

    On the U64E (fw 3.15, bce4535e, 2026-09-15, ``Cartridge Preference``
    Auto) no reset was needed for ``$DF1C-$DF1F`` to answer (n=4 per arm,
    #270): ``$DF1D`` read ``$C9`` at +0, and ``uci_probe``, run at +3 s
    with no reset, completed 4/4, as it did after ``reset()`` or
    ``reboot()``.  A routine at +0 was not run, so keep a settle.  The
    C64U is not measured.  With
    ``Cartridge Preference`` External the slot stays off the bus whatever
    this item says (#359).  See docs/uci_networking.md.

    :param client: Connected :class:`Ultimate64Client` instance.
    """
    client.set_config_items(_UCI_CATEGORY, {_UCI_ITEM: "Enabled"})


def disable_uci(client: "Ultimate64Client") -> None:
    """Disable UCI (Command Interface) on the device.

    Sets ``Command Interface`` to ``"Disabled"`` in the
    ``C64 and Cartridge Settings`` category.  The change is **not**
    saved to flash.

    :param client: Connected :class:`Ultimate64Client` instance.
    """
    client.set_config_items(_UCI_CATEGORY, {_UCI_ITEM: "Disabled"})
