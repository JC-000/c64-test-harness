"""A C64-side observer for the width and spacing of an input tap (#605).

The firmware input route (``POST /v1/machine:input``) can *tap* a joystick
input or a key: the firmware presses it and lets go by itself.  By source a
joystick tap is held for one tick of a 20 ms firmware timer and a keyboard
tap for about 40 ms (two ticks of the same timer), which is far too short to catch by polling from the
host (every REST read also stops the 6510 for about a millisecond).  What a
tap looks like can therefore only be measured on the C64, with the
interrupts masked, by a program that watches the CIA line and stamps both
edges with a free-running timer.  This module builds that program, decodes
what it leaves in RAM and drives a whole measurement.

The routine
-----------

:func:`build_tap_observer` assembles a position-dependent 6502 routine
(``JSR``/``SYS`` entry, ends in ``RTS``).  With ``SEI`` it:

1. refuses to start (status ``$E2``, nothing touched) when a CIA2 timer is
   already running -- something else owns it;
2. saves the CIA2 control registers, CIA1's direction registers and (when it
   writes it) ``$DC00``, then runs **CIA2 timer A** (``$DD04``, system
   clock, latch ``$FFFF``) with **timer B** (``$DD06``) counting timer A's
   underflows.  CIA1's timers, which scan the keyboard, are not touched.
   Together ``(B low byte << 16) | A`` is a **24-bit down counter** that
   ticks once per system clock cycle;
3. waits for the watched line to be high (released), stamps the counter as
   the *arm* time and writes status ``$01`` (armed) -- the host starts
   tapping only after it sees that byte;
4. for each of N taps waits for the line to fall, stamps it, waits for it to
   rise, stamps it;
5. restores everything it changed, then writes the status byte **last**
   (``$D0`` done, or a ``$E?`` code), then ``RTS``.  The host waits for the
   status byte and reads the rest afterwards; nothing needs to be read while
   it measures.

Every wait is bounded: ``timeout_units`` steps of timer B's low byte, one
step being 65536 cycles (about 66.5 ms PAL), taken between 1 and 250 units
(the wait ends between ``timeout_units - 1`` and ``timeout_units`` steps
after it began).

**Interrupts stay masked for the whole run**, so the jiffy clock and the
keyboard scan stop for as long as it lasts.  The longest it can take is
``(1 + 2 * taps) * timeout_units * 65536`` cycles (one wait for the line to
be released, then a wait for the press and one for the release of every tap;
24 taps at 15 units: about 49 s PAL).  A normal run lasts the host's tap
schedule, a few seconds.  The jiffy clock loses that time.

Assumptions
-----------

* **CIA2's NMI mask is assumed off.**  That is the KERNAL's IOINIT state
  and what a freshly reset machine has.  The mask is write-only (``$DD0D``
  reads the pending flags, not the mask), so the routine cannot check it
  and does not write it; if a program had enabled a CIA2 timer NMI, the
  timer underflows of this routine would raise it with the interrupts
  masked, and the routine does not handle that.
* **In keyboard mode joystick port 1 ghosts ``$DC01``**: a held port-1
  direction or fire pulls the row lines low like a key.  Keep port 1 idle.
* **A tap narrower than the 19-cycle loop is missed.**  For a joystick tap
  whose width is uniform over 0-20 ms that is about 0.1 % of the taps
  (a width under 19 us out of 20 ms); it shows up as a *timeout*
  (``$E1``/``$E3``), not a wrong number, so a rare timeout in a long run
  can be this and is not by itself a fault of the firmware route.

Resolution and range
--------------------

* **Stamp:** 1 cycle, 24 bits.  A stamp is read as B, A high, A low, A high,
  B and repeated until the two reads of B and of A high agree, so a counter
  that wraps *between* the reads cannot give a torn value.  The cascade
  delivers B's decrement about a cycle after A's underflow, which leaves a
  residual of a cycle or two at a wrap.
* **Edge detection:** the watch loop is ``LDA port / AND #mask / BEQ`` plus
  the timeout test, **19 cycles** per pass, so an edge is seen between 0 and
  19 cycles after it happens and the stamp is taken about 30-45 cycles
  later still.  The delay is the same for both edges, so a *width* carries a
  quantisation error of about +-19 cycles (+-19 us); an absolute time does
  not mean much.  A tap narrower than the loop can be missed.  The +-19
  figure leaves out a stamp that had to be read again (about 33 cycles)
  and the extra cycle of a branch that crosses a page.
* **Range:** stamps wrap at 2**24 cycles (about 17 s PAL).  Widths and gaps
  are differences taken modulo 2**24, which is unambiguous because no wait
  lasts as long (``timeout_units`` is at most 250 units = 16.38M cycles).
  The **longest measurable width or gap is therefore
  ``timeout_units * 65536`` cycles**; a longer one ends the run with a
  timeout status instead of a wrong number.

What it leaves changed
----------------------

``$DD0D`` is read once at the end, which clears CIA2's pending interrupt
flags (the timers set them; their NMI mask is not touched).  The latches of
CIA2 timers A and B stay ``$FFFF`` (a latch cannot be read back).  The
control registers, ``$DC02``/``$DC03`` and ``$DC00`` go back to their entry
values and the processor flags are restored with ``PLP``.  The program uses
no zero page.  The NMI (RESTORE) is not masked.

Clock
-----

The CIA counts system clock cycles: **1022727 Hz on NTSC** (agrees with the
measured audio ratio of an Ultimate 64 Elite) and **985248 Hz on PAL**
(:data:`CLOCK_HZ_PAL`, :data:`CLOCK_HZ_NTSC`); the PAL figure is the nominal
C64 value and has **not been measured on this hardware**.
:func:`decode_tap_result` takes the clock as an argument and **does not detect
it**; read the machine's video standard (``$02A6`` is the KERNAL's PAL flag,
``1`` on PAL) or pass what you know.  Whether turbo changes the CIA clock, or
the cycle count of the loop, is **not known** (no source read, no
measurement), so :func:`observe_taps` refuses to run with ``Turbo Control``
on unless the caller passes ``clock_hz``.

Result block
------------

At ``result_addr``:  ``+0`` status, ``+1`` count of complete taps, ``+2..+4``
the arm stamp (low, middle, high byte), ``+5..+7`` reserved, ``+8..+14``
work bytes, ``+16`` the tap records, six bytes each: the falling stamp then
the rising stamp (low, middle, high).  :func:`result_size` gives the length.
"""
from __future__ import annotations

import statistics
import time
from dataclasses import dataclass
from typing import Any, Callable

from ._address import refuses_bool_address_args
from .bridge_ping import Asm

__all__ = [
    "CLOCK_HZ_NTSC",
    "CLOCK_HZ_PAL",
    "MAX_TAPS",
    "STATUS_ARMED",
    "STATUS_DONE",
    "STATUS_LINE_STUCK_LOW",
    "STATUS_NAMES",
    "STATUS_TIMEOUT_FIRST",
    "STATUS_TIMEOUT_HELD",
    "STATUS_TIMER_BUSY",
    "TapMeasurement",
    "TapObserverTurboError",
    "TapObservation",
    "TapTiming",
    "build_tap_observer",
    "decode_tap_result",
    "keyboard_matrix_line",
    "observe_taps",
    "observer_prg",
    "result_size",
    "stamp_elapsed",
]

#: Nominal PAL C64 clock.  Not measured on this hardware.
CLOCK_HZ_PAL = 985248
CLOCK_HZ_NTSC = 1022727

#: One 24-bit stamp wraps at this many cycles.
STAMP_MODULUS = 1 << 24

STATUS_RUNNING = 0x00
STATUS_ARMED = 0x01
STATUS_DONE = 0xD0
STATUS_TIMEOUT_FIRST = 0xE1   # no falling edge within the timeout
STATUS_TIMER_BUSY = 0xE2      # a CIA2 timer was already running; nothing touched
STATUS_TIMEOUT_HELD = 0xE3    # a falling edge, then no rising edge in time
STATUS_LINE_STUCK_LOW = 0xE4  # the line never read high before arming
STATUS_NAMES = {
    STATUS_RUNNING: "running",
    STATUS_ARMED: "armed",
    STATUS_DONE: "done",
    STATUS_TIMEOUT_FIRST: "timeout waiting for a press",
    STATUS_TIMER_BUSY: "CIA2 timer busy at entry",
    STATUS_TIMEOUT_HELD: "timeout waiting for a release",
    STATUS_LINE_STUCK_LOW: "line stuck low before arming",
}
#: Status values at which the routine has stopped.
_TERMINAL = frozenset(
    (STATUS_DONE, STATUS_TIMEOUT_FIRST, STATUS_TIMER_BUSY,
     STATUS_TIMEOUT_HELD, STATUS_LINE_STUCK_LOW)
)

# Result block layout.
OFF_STATUS = 0
OFF_COUNT = 1
OFF_ARM = 2
OFF_DEADLINE = 8
OFF_B1 = 9
OFF_AH1 = 10
OFF_IDX = 11
OFF_TMP = 12          # 3 bytes: the stamp just taken
OFF_TAPS = 16
RECORD = 6
MAX_TAPS = 40         # keeps the block within 256 bytes

_CIA2_TA = 0xDD04
_CIA2_TAH = 0xDD05
_CIA2_TB = 0xDD06
_CIA2_TBH = 0xDD07
_CIA2_ICR = 0xDD0D
_CIA2_CRA = 0xDD0E
_CIA2_CRB = 0xDD0F
_KERNAL_PAL_FLAG = 0x02A6   # KERNAL: 1 on a PAL machine, 0 on NTSC
_CIA1_PRA = 0xDC00
_CIA1_PRB = 0xDC01
_CIA1_DDRA = 0xDC02
_CIA1_DDRB = 0xDC03

#: Largest ``timeout_units``: 250 * 65536 cycles stays below one stamp wrap.
MAX_TIMEOUT_UNITS = 250


def _timeout_seconds(timeout_units: int) -> float:
    """The observer's wait in seconds at the NTSC clock (the shorter one)."""
    return timeout_units * 65536 / CLOCK_HZ_NTSC


def result_size(taps: int) -> int:
    """Bytes of the result block for *taps* taps."""
    return OFF_TAPS + RECORD * taps


# --------------------------------------------------------------------------- #
# The builder                                                                 #
# --------------------------------------------------------------------------- #

def _w(a: int) -> tuple[int, int]:
    return a & 0xFF, (a >> 8) & 0xFF


class _Emit:
    """Absolute-addressed 6502 opcodes the routine uses, on an :class:`Asm`."""

    def __init__(self, asm: Asm) -> None:
        self.a = asm

    def _abs(self, op: int, addr: int) -> None:
        self.a.emit(op, *_w(addr))

    def lda(self, addr: int) -> None: self._abs(0xAD, addr)
    def sta(self, addr: int) -> None: self._abs(0x8D, addr)
    def ldx(self, addr: int) -> None: self._abs(0xAE, addr)
    def stx(self, addr: int) -> None: self._abs(0x8E, addr)
    def ldy(self, addr: int) -> None: self._abs(0xAC, addr)
    def sty(self, addr: int) -> None: self._abs(0x8C, addr)
    def cmp(self, addr: int) -> None: self._abs(0xCD, addr)
    def cpy(self, addr: int) -> None: self._abs(0xCC, addr)
    def ora(self, addr: int) -> None: self._abs(0x0D, addr)
    def inc(self, addr: int) -> None: self._abs(0xEE, addr)
    def sta_x(self, addr: int) -> None: self._abs(0x9D, addr)

    def lda_i(self, v: int) -> None: self.a.emit(0xA9, v & 0xFF)
    def ldx_i(self, v: int) -> None: self.a.emit(0xA2, v & 0xFF)
    def and_i(self, v: int) -> None: self.a.emit(0x29, v & 0xFF)
    def adc_i(self, v: int) -> None: self.a.emit(0x69, v & 0xFF)
    def sbc_i(self, v: int) -> None: self.a.emit(0xE9, v & 0xFF)
    def cmp_i(self, v: int) -> None: self.a.emit(0xC9, v & 0xFF)


@refuses_bool_address_args
def build_tap_observer(
    code_addr: int,
    result_addr: int,
    *,
    taps: int,
    mask: int,
    port: int = _CIA1_PRA,
    ddra: int | None = 0x00,
    ddrb: int | None = 0x00,
    select: int | None = None,
    timeout_units: int = 15,
) -> bytes:
    """Assemble the observer for *taps* taps of the CIA1 line(s) in *mask*.

    :param code_addr: Where the routine will sit (its entry point).
    :param result_addr: Start of the result block (:func:`result_size` bytes).
    :param taps: Taps to record, 1..:data:`MAX_TAPS`.
    :param mask: Bit(s) of the watched port that make up the line; the line
        counts as pressed when ``port & mask == 0``.  Several bits mean any
        of them low is "pressed".
    :param port: ``$DC00`` (control port 2, or the keyboard column latch) or
        ``$DC01`` (control port 1, or the keyboard rows).
    :param ddra: Value written to ``$DC02`` while it runs (restored after);
        ``None`` leaves it alone.  ``$00`` makes port A read the pins, which
        is what a joystick needs.
    :param ddrb: Same for ``$DC03``.
    :param select: When not ``None``, written to ``$DC00`` (restored after)
        -- the keyboard column select, with ``ddra=$FF`` and ``port=$DC01``;
        see :func:`keyboard_matrix_line`.
    :param timeout_units: Longest wait for any edge, in 65536-cycle units
        (1..:data:`MAX_TIMEOUT_UNITS`); see the module docstring.
    :returns: The routine's bytes, to be loaded at *code_addr*.
    :raises ValueError: when the code and the result block overlap (the
        routine would clear its own code), either runs past ``$FFFF``, or an
        argument is out of range.  The routine's length does not depend on
        the addresses.  Whether either block sits clear of the harness
        scratch is not checked here (:func:`observe_taps` does).
    """
    if isinstance(taps, bool) or not isinstance(taps, int) or not 1 <= taps <= MAX_TAPS:
        raise ValueError(f"taps must be 1..{MAX_TAPS}, got {taps!r}")
    if isinstance(mask, bool) or not isinstance(mask, int) or not 1 <= mask <= 0xFF:
        raise ValueError(f"mask must be 1..255, got {mask!r}")
    if port not in (_CIA1_PRA, _CIA1_PRB):
        raise ValueError(f"port must be $DC00 or $DC01, got {port!r}")
    if (isinstance(timeout_units, bool) or not isinstance(timeout_units, int)
            or not 1 <= timeout_units <= MAX_TIMEOUT_UNITS):
        raise ValueError(
            f"timeout_units must be 1..{MAX_TIMEOUT_UNITS}, got {timeout_units!r}"
        )
    for name, v in (("ddra", ddra), ("ddrb", ddrb), ("select", select)):
        if v is not None and (isinstance(v, bool) or not isinstance(v, int)
                              or not 0 <= v <= 0xFF):
            raise ValueError(f"{name} must be 0..255 or None, got {v!r}")
    for name, v in (("code_addr", code_addr), ("result_addr", result_addr)):
        if not 0 <= v <= 0xFFFF:
            raise ValueError(f"{name} must be 0..$FFFF, got {v!r}")
    end = result_addr + result_size(taps)
    if end > 0x10000:
        raise ValueError("result block runs past $FFFF")

    asm = Asm(org=code_addr)
    e = _Emit(asm)
    R = result_addr
    status = R + OFF_STATUS
    count = R + OFF_COUNT
    dl = R + OFF_DEADLINE
    idx = R + OFF_IDX
    tmp = R + OFF_TMP

    def set_deadline() -> None:
        e.lda(_CIA2_TB)
        asm.emit(0x38)                       # SEC
        e.sbc_i(timeout_units)
        e.sta(dl)

    def stamp(tag: str, dest: int) -> None:
        """Consistent 24-bit read of (B low << 16) | A into *dest*..dest+2."""
        asm.label(f"st_{tag}")
        e.lda(_CIA2_TB)
        e.sta(R + OFF_B1)
        e.lda(_CIA2_TAH)
        e.sta(R + OFF_AH1)
        e.ldx(_CIA2_TA)
        e.lda(_CIA2_TAH)
        e.cmp(R + OFF_AH1)
        asm.branch(0xD0, f"st_{tag}")        # BNE: A high moved, read again
        e.ldy(_CIA2_TB)
        e.cpy(R + OFF_B1)
        asm.branch(0xD0, f"st_{tag}")        # BNE: B moved, read again
        e.stx(dest)
        e.sta(dest + 1)
        e.sty(dest + 2)

    def store_tap(offset: int) -> None:
        e.ldx(idx)
        for i in range(3):
            e.lda(tmp + i)
            e.sta_x(R + OFF_TAPS + offset + i)

    def wait(tag: str, want_low: bool, timeout_status: int) -> None:
        """Poll the line; fall through to ``<tag>_hit`` when it has the level."""
        asm.label(f"w_{tag}")
        e.lda(port)
        e.and_i(mask)
        asm.branch(0xF0 if want_low else 0xD0, f"hit_{tag}")   # BEQ / BNE
        e.lda(_CIA2_TB)
        e.cmp(dl)
        asm.branch(0xD0, f"w_{tag}")                          # BNE: not yet
        e.ldx_i(timeout_status)
        asm.jmp("exit")
        asm.label(f"hit_{tag}")

    # ---- entry: refuse when a CIA2 timer is running ----------------------
    asm.emit(0x08)                           # PHP
    asm.emit(0x78)                           # SEI
    e.lda(_CIA2_CRA)
    e.ora(_CIA2_CRB)
    e.and_i(0x01)
    asm.branch(0xF0, "free")                 # BEQ: both stopped
    e.ldx_i(STATUS_TIMER_BUSY)
    e.stx(status)
    asm.emit(0x28, 0x60)                     # PLP / RTS
    asm.label("free")

    e.lda_i(0)
    e.sta(status)
    e.sta(count)
    e.sta(idx)

    # ---- save what is changed, then set the CIAs up ----------------------
    for reg in (_CIA2_CRA, _CIA2_CRB, _CIA1_DDRA, _CIA1_DDRB, _CIA1_PRA):
        e.lda(reg)
        asm.emit(0x48)                       # PHA
    if ddra is not None:
        e.lda_i(ddra)
        e.sta(_CIA1_DDRA)
    if ddrb is not None:
        e.lda_i(ddrb)
        e.sta(_CIA1_DDRB)
    if select is not None:
        e.lda_i(select)
        e.sta(_CIA1_PRA)
    e.lda_i(0xFF)
    for reg in (_CIA2_TA, _CIA2_TAH, _CIA2_TB, _CIA2_TBH):
        e.sta(reg)                           # latches (timers are stopped)
    e.lda_i(0x50)                            # B: force load, count A underflows
    e.sta(_CIA2_CRB)
    e.lda_i(0x10)                            # A: force load, system clock
    e.sta(_CIA2_CRA)
    e.lda_i(0x41)                            # B: start
    e.sta(_CIA2_CRB)
    e.lda_i(0x01)                            # A: start
    e.sta(_CIA2_CRA)

    # ---- wait for the line to be released, then arm ----------------------
    set_deadline()
    wait("rel0", want_low=False, timeout_status=STATUS_LINE_STUCK_LOW)
    stamp("arm", R + OFF_ARM)
    e.lda_i(STATUS_ARMED)
    e.sta(status)
    set_deadline()

    # ---- one tap per pass ------------------------------------------------
    wait("fall", want_low=True, timeout_status=STATUS_TIMEOUT_FIRST)
    stamp("fall", tmp)
    store_tap(0)
    set_deadline()
    wait("rise", want_low=False, timeout_status=STATUS_TIMEOUT_HELD)
    stamp("rise", tmp)
    store_tap(3)
    e.inc(count)
    e.lda(idx)
    asm.emit(0x18)                           # CLC
    e.adc_i(RECORD)
    e.sta(idx)
    e.lda(count)
    e.cmp_i(taps)
    asm.branch(0xF0, "finished")             # BEQ
    set_deadline()
    asm.jmp("w_fall")
    asm.label("finished")
    e.ldx_i(STATUS_DONE)

    # ---- exit: restore, then the status byte last ------------------------
    asm.label("exit")
    for reg in (_CIA1_PRA, _CIA1_DDRB, _CIA1_DDRA, _CIA2_CRB, _CIA2_CRA):
        asm.emit(0x68)                       # PLA
        if reg == _CIA1_PRA and select is None:
            continue                         # never written: do not touch it
        e.sta(reg)
    e.lda(_CIA2_ICR)                         # clear the flags the timers set
    e.stx(status)
    asm.emit(0x28, 0x60)                     # PLP / RTS
    code = asm.build()
    code_end = code_addr + len(code)
    if code_end > 0x10000:
        raise ValueError("observer code runs past $FFFF")
    if code_addr < end and result_addr < code_end:
        raise ValueError(
            f"code ${code_addr:04X}-${code_end - 1:04X} overlaps the result "
            f"block ${result_addr:04X}-${end - 1:04X}: the routine would "
            f"overwrite itself"
        )
    return code


def observer_prg(code_addr: int, code: bytes) -> bytes:
    """*code* as a PRG (load address first) for ``run_prg_via_sys``."""
    return bytes((code_addr & 0xFF, code_addr >> 8)) + code


def keyboard_matrix_line(key: str) -> dict[str, int]:
    """Builder arguments that watch the matrix line of the key named *key*.

    The matrix is read by writing a column select (one ``$DC00`` bit low)
    and reading the rows at ``$DC01``; a key sits at index ``column*8 +
    row`` of the route's key list.  Returns ``port``, ``mask``, ``select``,
    ``ddra`` and ``ddrb``.  Keys that need ``left_shift``/``restore`` style
    handling are not special-cased: ``restore`` is the NMI line, not a
    matrix key, and is refused.
    """
    from .backends.ultimate64_input import KEYBOARD_INPUTS

    if key == "restore" or key not in KEYBOARD_INPUTS:
        raise ValueError(f"{key!r} is not a matrix key of the input route")
    i = KEYBOARD_INPUTS.index(key)
    column, row = divmod(i, 8)
    return {
        "port": _CIA1_PRB,
        "mask": 1 << row,
        "select": (~(1 << column)) & 0xFF,
        "ddra": 0xFF,
        "ddrb": 0x00,
    }


# --------------------------------------------------------------------------- #
# The decoder                                                                 #
# --------------------------------------------------------------------------- #

def stamp_elapsed(earlier: int, later: int) -> int:
    """Cycles from stamp *earlier* to stamp *later* (a down counter, mod 2**24)."""
    return (earlier - later) % STAMP_MODULUS


@dataclass(frozen=True)
class TapTiming:
    """One recorded tap: how long the line was low, and the gap before it."""

    width_cycles: int
    width_ms: float
    #: Cycles from the previous tap's rising edge to this falling edge;
    #: ``None`` for the first tap (see ``TapObservation.arm_to_first_edge_*``).
    gap_cycles: int | None
    gap_ms: float | None


@dataclass(frozen=True)
class TapObservation:
    """A decoded result block."""

    status: int
    status_name: str
    clock_hz: int
    #: Complete taps (both edges), in order.
    taps: tuple[TapTiming, ...]
    #: Cycles from the arm stamp to the first falling edge (``None`` with no
    #: tap).  Includes everything between the observer arming and the line
    #: moving: see :func:`observe_taps` for what it can be used to say.
    arm_to_first_edge_cycles: int | None
    arm_to_first_edge_ms: float | None
    #: ``True`` when the run ended on a press whose release never came
    #: (status ``$E3``): that press is not in :attr:`taps`.
    held_at_timeout: bool = False

    @property
    def complete(self) -> bool:
        return self.status == STATUS_DONE

    def width_summary(self) -> dict[str, float]:
        """``min`` / ``median`` / ``max`` of the widths in ms (empty: ``{}``)."""
        w = [t.width_ms for t in self.taps]
        if not w:
            return {}
        return {"min": min(w), "median": statistics.median(w), "max": max(w)}


def _stamp_at(block: bytes, offset: int) -> int:
    return block[offset] | (block[offset + 1] << 8) | (block[offset + 2] << 16)


def decode_tap_result(block: bytes, *, clock_hz: int) -> TapObservation:
    """Decode a result block read back from the C64.

    :param block: ``result_size(taps)`` bytes (more is fine; fewer than the
        count in the block claims is a ``ValueError``, not a guess).
    :param clock_hz: System clock of the measured machine,
        :data:`CLOCK_HZ_PAL` or :data:`CLOCK_HZ_NTSC`.  It is not detected.
    """
    if isinstance(clock_hz, bool) or not isinstance(clock_hz, int) or clock_hz <= 0:
        raise ValueError(f"clock_hz must be a positive int, got {clock_hz!r}")
    if len(block) < OFF_TAPS:
        raise ValueError(f"result block too short: {len(block)} bytes")
    status = block[OFF_STATUS]
    count = block[OFF_COUNT]
    if status not in STATUS_NAMES:
        raise ValueError(f"unknown status byte ${status:02X}")
    held = status == STATUS_TIMEOUT_HELD
    need = OFF_TAPS + RECORD * count
    if len(block) < need:
        raise ValueError(
            f"result block holds {len(block)} bytes but the count of {count} taps "
            f"needs {need}"
        )
    ms = 1000.0 / clock_hz
    timings: list[TapTiming] = []
    prev_rise: int | None = None
    first_fall: int | None = None
    for i in range(count):
        base = OFF_TAPS + RECORD * i
        fall = _stamp_at(block, base)
        rise = _stamp_at(block, base + 3)
        if first_fall is None:
            first_fall = fall
        width = stamp_elapsed(fall, rise)
        gap = None if prev_rise is None else stamp_elapsed(prev_rise, fall)
        timings.append(TapTiming(
            width_cycles=width, width_ms=width * ms,
            gap_cycles=gap, gap_ms=None if gap is None else gap * ms,
        ))
        prev_rise = rise
    arm_cycles = None
    if first_fall is not None and status != STATUS_TIMER_BUSY:
        arm_cycles = stamp_elapsed(_stamp_at(block, OFF_ARM), first_fall)
    return TapObservation(
        status=status,
        status_name=STATUS_NAMES[status],
        clock_hz=clock_hz,
        taps=tuple(timings),
        arm_to_first_edge_cycles=arm_cycles,
        arm_to_first_edge_ms=None if arm_cycles is None else arm_cycles * ms,
        held_at_timeout=held,
    )


# --------------------------------------------------------------------------- #
# The host-side measurement                                                   #
# --------------------------------------------------------------------------- #

class TapObserverTurboError(RuntimeError):
    """``Turbo Control`` is on and no explicit ``clock_hz`` was given."""


_TURBO_CATEGORY = "U64 Specific Settings"


def _refuse_with_turbo(transport: Any) -> None:
    """Raise :class:`TapObserverTurboError` when the device has turbo on.

    Two bodyless config GETs; a transport without a client (VICE) is not
    checked.
    """
    client = getattr(transport, "client", None)
    if client is None or not hasattr(client, "get_config_value"):
        return
    turbo = client.get_config_value(_TURBO_CATEGORY, "Turbo Control")
    speed = client.get_config_value(_TURBO_CATEGORY, "CPU Speed")
    if isinstance(turbo, str) and turbo.strip() != "Off":
        raise TapObserverTurboError(
            f"Turbo Control is {turbo!r} (CPU Speed {speed!r}): the CIA cycle "
            f"counts may be wrong by an unknown factor; set Turbo Control "
            f"to Off, or pass clock_hz to override this check"
        )


@dataclass(frozen=True)
class TapMeasurement:
    """:class:`TapObservation` plus the host's own clock readings."""

    observation: TapObservation
    #: Wall time of each request (start to return), seconds.
    request_seconds: tuple[float, ...]
    #: Wall time from the host seeing the armed byte to sending request 1.
    armed_seen_to_first_request_seconds: float
    #: Upper bound, ms, on the time from the host sending the first request
    #: to the first falling edge, or ``None`` when the observer saw no edge
    #: **or the computed bound is negative** (the host's own arm-to-request
    #: lead exceeded the C64's arm-to-edge time, so the bound says nothing;
    #: the raw components are ``observation.arm_to_first_edge_ms`` and
    #: ``armed_seen_to_first_request_seconds``).
    #: See :func:`observe_taps` for what it means.
    first_request_to_edge_upper_bound_ms: float | None


def observe_taps(
    transport: Any,
    send_tap: Callable[[int], Any],
    *,
    taps: int,
    mask: int,
    clock_hz: int | None = None,
    port: int = _CIA1_PRA,
    ddra: int | None = 0x00,
    ddrb: int | None = 0x00,
    select: int | None = None,
    timeout_units: int = 15,
    spacing: float = 0.3,
    quiet: float = 0.5,
    arm_timeout: float = 20.0,
    done_timeout: float = 30.0,
    code_addr: int | None = None,
    result_addr: int | None = None,
    start: Callable[[bytes, int], Any] | None = None,
) -> TapMeasurement:
    """Run the observer on *transport* while *send_tap* taps, and decode it.

    ``send_tap(i)`` must send tap number ``i`` through whatever route is
    under test (``client.joystick_tap(2, "fire")``).  The sequence is:
    write and start the observer, wait for its armed byte, call
    ``send_tap`` *taps* times *spacing* seconds apart, then **read nothing
    for the measuring period** -- sleep *quiet* seconds after the last
    request returns -- and only then poll for the finishing status and read
    the block.  A host read stops the 6510 and would corrupt a tap that
    straddles it.

    ``spacing`` has to fit inside the observer's own timeout
    (``timeout_units`` x 66.5 ms PAL): with the defaults a wait of 15 units
    is about 1 s.  With more than one tap a *spacing* above half of the
    timeout (taken at the NTSC clock, the shorter) is refused with
    ``ValueError`` before anything runs, because the request time comes on
    top of it.  *quiet* is not bounded by the observer (it has finished by
    then).  Interrupts stay masked while it runs: see the module docstring
    for the longest run and the assumptions (CIA2 NMI mask assumed off, no
    joystick on port 1 in keyboard mode, a tap narrower than the loop is
    missed and shows as a timeout).  With ``Turbo Control`` on and no
    *clock_hz* it raises :class:`TapObserverTurboError` before it touches the
    machine.

    :param clock_hz: System clock for the milliseconds.  ``None`` (default)
        reads the KERNAL's PAL flag (``$02A6``) once, after the run; that is
        the machine's video standard, taken as its clock (985248 Hz PAL,
        1022727 Hz NTSC), not a measurement of it.
    :param start: ``start(prg, sys_addr)`` launches the PRG.  Default:
        :func:`~c64_test_harness.execute.run_prg_via_sys` with a reset, which
        resets the machine to BASIC first and types ``SYS``.
    :param code_addr: / *result_addr*: placement; by default one
        :class:`~c64_test_harness.memory_arbiter.MemoryArbiter` allocation
        inside ``$C000-$CFFF`` clear of ``HARNESS_SCRATCH`` for each, of
        exactly the routine's length.  An explicit address is reserved with
        the arbiter before the other block is placed, and a ``ValueError``
        is raised when it overlaps the other block or the non-transient
        ``HARNESS_SCRATCH`` (or lies below ``$0200``).

    What the figures mean:

    * ``observation.taps[i].width_*`` is the C64's own measurement of how
      long the line read low, +-19 cycles (module docstring).  It says how
      long the CIA saw the line low, not what the firmware intended.
    * ``gap_*`` is the C64's time from one release to the next press.  With
      a host that spaces its requests, the gap is the host's spacing plus
      request time, not a property of the firmware.
    * ``first_request_to_edge_upper_bound_ms`` is **not** the firmware's
      latency.  The C64 can only time from its own arm stamp to the first
      falling edge (``arm_to_first_edge_ms``).  The arm happened *before*
      the host saw the armed byte, so ``arm -> request sent`` lasted at least
      the host's own marker-to-request time; the bound is
      ``arm_to_first_edge - armed_seen_to_first_request``.  It is therefore
      an upper bound on "request sent by this host" -> "the line falls",
      which includes the network, the HTTP handling and the route, and it
      assumes the CIA clock runs at real time (not true under VICE warp).
      A request that returns before the edge cannot be told apart from one
      that returns after it.
    """
    from .execute import run_prg_via_sys
    from .memory import read_bytes, wait_for_memory, write_bytes
    from .memory_arbiter import MemoryArbiter
    from .memory_policy import MemoryRegion

    if isinstance(taps, bool) or not isinstance(taps, int) or not 1 <= taps <= MAX_TAPS:
        raise ValueError(f"taps must be 1..{MAX_TAPS}, got {taps!r}")
    # The routine's length does not depend on its addresses: assemble once
    # at throwaway ones to learn it, allocate exactly that.
    probe = build_tap_observer(
        0x0200, 0x8000, taps=taps, mask=mask, port=port, ddra=ddra,
        ddrb=ddrb, select=select, timeout_units=timeout_units,
    )
    if taps > 1:
        timeout_s = _timeout_seconds(timeout_units)
        if spacing > timeout_s / 2:
            raise ValueError(
                f"spacing {spacing} s does not fit the observer's wait of "
                f"timeout_units={timeout_units} (about {timeout_s:.2f} s); "
                f"it must be at most half of it"
            )
    size = result_size(taps)
    # `full` answers "is this explicit span clear of the scratch and of what
    # is already placed"; `window` allocates inside $C000-$CFFF.
    full = MemoryArbiter(window=(0x0200, 0xFFFF))
    window = MemoryArbiter(window=(0xC000, 0xCFFF))

    def take_explicit(addr: int, length: int, name: str) -> None:
        if not full.is_free(addr, length):
            raise ValueError(
                f"{name} ${addr:04X}-${addr + length - 1:04X} overlaps the "
                f"harness scratch, the other block, or lies outside $0200-$FFFF"
            )
        region = MemoryRegion(addr, addr + length, name)
        full.reserve(region)
        window.reserve(region)

    if result_addr is not None:
        take_explicit(result_addr, size, "tap observer result")
    if code_addr is not None:
        take_explicit(code_addr, len(probe), "tap observer code")
    for name, length in (("result", size), ("code", len(probe))):
        if name == "result" and result_addr is None:
            result_addr = window.alloc(length, name="tap observer result")
            full.reserve(MemoryRegion(result_addr, result_addr + length, name))
        elif name == "code" and code_addr is None:
            code_addr = window.alloc(length, name="tap observer code")
            full.reserve(MemoryRegion(code_addr, code_addr + length, name))
    if clock_hz is None:
        _refuse_with_turbo(transport)
    code = build_tap_observer(
        code_addr, result_addr, taps=taps, mask=mask, port=port, ddra=ddra,
        ddrb=ddrb, select=select, timeout_units=timeout_units,
    )
    prg = observer_prg(code_addr, code)
    # Cleared before the start, so no byte of an earlier run can be read as
    # this one's armed marker; the routine clears its own status again.
    write_bytes(transport, result_addr, bytes(size))
    if start is None:
        run_prg_via_sys(transport, prg, sys_addr=code_addr, reset=True)
    else:
        start(prg, code_addr)

    if wait_for_memory(
        transport, result_addr + OFF_STATUS, lambda b: b[0] != STATUS_RUNNING,
        timeout=arm_timeout, poll_interval=0.05,
    ) is None:
        raise TimeoutError("tap observer never armed")
    armed_seen = time.monotonic()
    state = read_bytes(transport, result_addr + OFF_STATUS, 1)[0]
    if state != STATUS_ARMED:
        block = read_bytes(transport, result_addr, size)
        obs = decode_tap_result(block, clock_hz=clock_hz or CLOCK_HZ_PAL)
        raise RuntimeError(f"tap observer did not arm: {obs.status_name}")

    durations: list[float] = []
    first_request_at = None
    for i in range(taps):
        t0 = time.monotonic()
        if first_request_at is None:
            first_request_at = t0
        send_tap(i)
        durations.append(time.monotonic() - t0)
        if i + 1 < taps:
            time.sleep(spacing)
    time.sleep(quiet)

    if wait_for_memory(
        transport, result_addr + OFF_STATUS, lambda b: b[0] in _TERMINAL,
        timeout=done_timeout, poll_interval=0.1,
    ) is None:
        raise TimeoutError("tap observer never finished")
    block = read_bytes(transport, result_addr, size)
    if clock_hz is None:
        clock_hz = (
            CLOCK_HZ_PAL if read_bytes(transport, _KERNAL_PAL_FLAG, 1)[0] else CLOCK_HZ_NTSC
        )
    obs = decode_tap_result(block, clock_hz=clock_hz)
    assert first_request_at is not None
    lead = first_request_at - armed_seen
    bound = None
    if obs.arm_to_first_edge_ms is not None:
        raw = obs.arm_to_first_edge_ms - lead * 1000.0
        bound = raw if raw >= 0.0 else None
    return TapMeasurement(
        observation=obs,
        request_seconds=tuple(durations),
        armed_seen_to_first_request_seconds=lead,
        first_request_to_edge_upper_bound_ms=bound,
    )
