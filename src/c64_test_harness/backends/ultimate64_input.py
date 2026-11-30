"""The firmware input route, ``/v1/machine:input`` (issue #605).

The Ultimate firmware can drive the C64's joystick lines and keyboard matrix
itself (upstream GideonZ/1541ultimate#698): ``GET /v1/machine:input`` returns
what is held, ``POST /v1/machine:input`` applies a batch of events and returns
the state that results.  This module holds the route's vocabulary, the local
validation the client runs before anything is sent, and the read-backs of
what the C64 sees.  The calls themselves are on
:class:`~c64_test_harness.backends.ultimate64_client.Ultimate64Client`:
``get_input_state``, ``send_input_events``, ``joystick_press`` /
``joystick_release`` / ``joystick_tap``, ``keyboard_press`` /
``keyboard_release`` / ``keyboard_tap`` and ``input_release_all``.

**Which firmware has it.**  Read at upstream's public tags: ``v3.15`` and
``v3.15a`` both carry the route, with ``keyboard``, ``joystick`` and
``release_all`` events and a state without ``mouse``; ``mouse`` came later
and is on upstream master.  Nothing here depends on ``mouse`` being there.

**Evidence grade.**  The route's shape and rules were read from upstream
master (``software/api/route_input.cc``, ``software/api/input_api.h`` and
upstream's own client in ``tests/e2e/api/input_test.py``).  Two sets of
device rows stand behind what is called *measured* below:

* by hand, before this module ran: on a U64E, 2026-11-30, n=1 run (3
  repeats per input), on a work-in-progress firmware build whose input code
  matches upstream master, ports unswapped, the C64 at BASIC;
* by this module's own calls, through ``tests/test_input_route_live.py``:
  an Ultimate 64 Elite running upstream GideonZ/1541ultimate master at
  commit 9709c50b2, unmodified (it reports 3.15a), 2026-11-30, n=2 runs
  under the ``DeviceLock``, every test passed and none skipped in both.
  Those runs covered: ``release_all`` leaves the state empty; press and
  release of up/down/left/right/fire on both ports, in the state and on the
  CIA (:func:`read_joystick_cia`); ``release_all`` dropping holds on both
  ports; taps accepted and not left in the state; ``fire2`` / ``fire3``
  pulling their POT lines on both ports (:func:`read_joystick_pots`); a
  held key shown in the state until released; tapped keys typed at the
  BASIC prompt.  The port-specific tests ran and were not skipped.

Still not measured: the C64 Ultimate; any released firmware build
(``v3.15`` / ``v3.15a`` as shipped); swapped ports; mouse events; the width
or latency of a tap as the C64 sees it; a running program reading the
ports; a build without the route (what it answers stays source-read); a
reset releasing the holds; and ``/Temp`` across a POST.

Measured:

* A press on port 1 shows on ``$DC01`` and one on port 2 on ``$DC00`` (up
  ``$FE``, down ``$FD``, left ``$FB``, right ``$F7``, fire ``$EF``; idle
  ``$FF``), the other port stays ``$FF``, and the first read after the POST
  already shows it (hand run, 50 samples per port).
* **A press persists across requests until it is released.**  A press left
  by an earlier request was still there.  Use :func:`input_session`, which
  sends ``release_all`` on the way in and on the way out.
* The state GET mirrors the held inputs per port.
* **A tap cannot be seen from the host.**  A fire tap was never read low by
  REST polling (hand run: about 62 ms per sample, for 1 s).  Only a program
  on the C64 can observe one.
* POT registers, both ports idle ``$FF``/``$FF``: ``fire2`` reads X ``$00``
  Y ``$80``, ``fire3`` X ``$80`` Y ``$00``, both together ``$00``/``$00``,
  adding ``fire`` changes nothing (hand run), and the other port's pair
  stays ``$FF``.  That
  ``fire2`` alone moves the *other* axis to ``$80`` is observed and not
  explained.  ``Paddle Override`` Enabled and Disabled read the same.
* **A POT position cannot be injected.**  The route offers ``fire2`` and
  ``fire3`` as buttons at the levels above and nothing in between, so there
  is no "set paddle position" call here.

What the source says, for a caller:

* A batch is 1..64 events in one JSON body under 4096 bytes, validated whole
  before any of it is applied, so a rejected batch changes nothing.
* ``press`` holds an input until something releases it, ``release`` lets it
  go, ``tap`` does both.  ``release_all`` drops everything the route holds.
  So do ``PUT machine:reset`` and ``machine:reboot`` (``client.reset()`` /
  ``client.reboot()``; ``route_machine.cc``), which are bodyless and cost no
  ``/Temp`` attachment: the way out when the release POST itself is refused.
  See :func:`input_release_all_or_reset`.
* A joystick tap is held for one firmware timer tick and is then gone: the
  state returned by the POST may or may not still list it.
* Keyboard taps are queued: the POST returns at once and the firmware plays
  the taps out afterwards on its 20 ms input timer, about 40 ms down and
  20 ms up, so about 60 ms per key (``REST_KEYBOARD_TAP_HOLD_QUEUE_TICKS``
  in ``route_input.cc``, ``REST_TAP_GAP_TICKS`` in ``keyboard_usb.h``).
  Wait for the result on the screen rather than for the call.
* **While the Ultimate menu is open, keyboard events (press, release and
  tap) go to the menu, not to the C64**: by source (``route_input.cc``,
  v3.15 and upstream master) the route hands them to the menu when the
  matrix is disabled, or when the menu was opened by ``machine:menu_button``
  in the last 60 s.  A typed RETURN can then pick a menu item.  Check
  ``get_menu_screen() is None`` before sending keys.  Joystick events
  always drive the lines.  Source-read; not measured.
* ``restore`` is the NMI line, not a matrix key: only ``tap`` is accepted.
  Tapping it together with matrix keys needs upstream #869, which the
  public ``v3.15`` tag has; a build of the route from before it wants
  ``restore`` alone and answers 400 (which changes nothing).  The harness
  does not refuse the combination locally.
* ``fire2`` / ``fire3`` pull the port's POT X / POT Y line; they are not on
  the CIA.  See :func:`read_joystick_pots`.
* ``Joystick Swapper`` (``U64 Specific Settings``) decides where an event
  lands: by upstream's account, on ``Swapped`` a port 2 press reads back as
  port 1.  The harness does not change it.
* ``mouse`` events exist on the route and are **refused locally** for now:
  they attach a virtual 1351 to port 1 and drive the POT lines, which needs
  its own measurement first (#605).  Adding them is one more entry in
  ``_EVENT_VALIDATORS``.

A build without the route answers a 404 that does not carry the REST API's
JSON envelope, and the client raises ``Ultimate64RouteUnavailableError``
(the same error, by the same test, as for any other missing route).
Hardware without the block that drives the lines answers 501, and the client
raises ``Ultimate64InputUnavailableError``.  The two are separate classes
because a 501 is not a missing route.

``/Temp``: by source the POST body is collected on the heap
(``input_json_writer``), not written to ``/Temp``.  The client counts it as
an attachment anyway, as deliberate caution, so on leak-prone firmware the
POST obeys the lock and hygiene rules of every other body-carrying call.
Only a row from a leak-prone device, with a positive control in the same
session (a call known to leave an attachment, seen in the listing), could
show the count is unnecessary; a post-safe device collects attachments
itself, so ``/Temp`` unchanged there says nothing either way.  The GET has
no body and costs nothing.
"""
from __future__ import annotations

import contextlib
import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

__all__ = [
    "INPUT_ROUTE",
    "INPUT_MAX_EVENTS",
    "INPUT_MAX_BODY_BYTES",
    "INPUT_TRANSITIONS",
    "JOYSTICK_INPUTS",
    "JOYSTICK_CIA_INPUTS",
    "KEYBOARD_INPUTS",
    "KEYBOARD_MAX_INPUTS",
    "JoystickCiaRead",
    "joystick_event",
    "keyboard_event",
    "release_all_event",
    "validate_input_events",
    "encode_input_events",
    "parse_input_state",
    "joystick_inputs_held",
    "input_session",
    "input_release_all_or_reset",
    "decode_cia_joystick",
    "decode_pot_buttons",
    "read_joystick_cia",
    "read_joystick_pots",
]

INPUT_ROUTE = "/v1/machine:input"

#: ``INPUT_API_MAX_EVENTS`` in ``input_api.h``.
INPUT_MAX_EVENTS = 64

#: The request body must be *under* this many bytes (the route's API
#: document).  The collector itself (``INPUT_JSON_BODY_MAX_SIZE``) refuses
#: only above it, so a body of exactly 4096 bytes is refused here and would
#: be accepted there; the harness keeps to the documented bound.
INPUT_MAX_BODY_BYTES = 4096

INPUT_TRANSITIONS: tuple[str, ...] = ("press", "release", "tap")

#: ``INPUT_API_JOYSTICK_MAP``, in bit order (bit 0 = ``up``).
JOYSTICK_INPUTS: tuple[str, ...] = (
    "up", "down", "left", "right", "fire", "fire2", "fire3",
)

#: The five inputs that are CIA lines (bits 0-4, active-low).  ``fire2`` and
#: ``fire3`` are on the POT lines instead.
JOYSTICK_CIA_INPUTS: tuple[str, ...] = JOYSTICK_INPUTS[:5]

#: ``INPUT_API_MAX_KEYBOARD_INPUTS``: keys in one keyboard event.
KEYBOARD_MAX_INPUTS = 8

#: ``INPUT_API_KEYBOARD_MAP``, in the firmware's order (matrix row by row,
#: then ``restore``, which is the NMI line and not a matrix key).
KEYBOARD_INPUTS: tuple[str, ...] = (
    "inst_del", "return", "cursor_left_right", "f7", "f1", "f3", "f5", "cursor_up_down",
    "3", "w", "a", "4", "z", "s", "e", "left_shift",
    "5", "r", "d", "6", "c", "f", "t", "x",
    "7", "y", "g", "8", "b", "h", "u", "v",
    "9", "i", "j", "0", "m", "k", "o", "n",
    "plus", "p", "l", "minus", "period", "colon", "at", "comma",
    "pound", "star", "semicolon", "clr_home", "right_shift", "equals", "arrow_up", "slash",
    "1", "arrow_left", "ctrl", "2", "space", "commodore", "q", "run_stop",
    "restore",
)

_CIA1_PRA = 0xDC00   # control port 2 (and the keyboard row select)
_CIA1_DDRA = 0xDC02
_SID_POTX = 0xD419
#: ``$DC00`` bits 6-7 choose which control port's paddles the SID samples.
_POT_SELECT = {1: 0x40, 2: 0x80}


# --------------------------------------------------------------------------- #
# Events                                                                      #
# --------------------------------------------------------------------------- #

def _names(inputs: Any, what: str, allowed: Sequence[str], maximum: int) -> list[str]:
    if isinstance(inputs, (str, bytes, Mapping)) or not isinstance(inputs, Iterable):
        raise ValueError(f"{what} inputs must be a list of names, got {inputs!r}")
    inputs = list(inputs)
    if not 1 <= len(inputs) <= maximum:
        raise ValueError(f"{what} inputs must contain 1..{maximum} entries, got {len(inputs)}")
    seen: list[str] = []
    for name in inputs:
        if not isinstance(name, str) or name not in allowed:
            raise ValueError(
                f"{name!r} is not a valid {what} input; valid: {', '.join(allowed)}"
            )
        if name in seen:
            raise ValueError(f"{name!r} appears more than once in the {what} inputs")
        seen.append(name)
    return seen


def _transition(value: Any) -> str:
    if value not in INPUT_TRANSITIONS:
        raise ValueError(
            f"transition must be one of {', '.join(INPUT_TRANSITIONS)}, got {value!r}"
        )
    return value


def _port(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in (1, 2):
        raise ValueError(f"joystick port must be 1 or 2, got {value!r}")
    return value


def _only_keys(event: Mapping[str, Any], allowed: Sequence[str]) -> None:
    for key in event:
        if key not in allowed:
            raise ValueError(
                f"unknown field {key!r} in a {event.get('kind')!r} event; "
                f"allowed: {', '.join(allowed)}"
            )


def joystick_event(port: int, inputs: Iterable[str], transition: str) -> dict:
    """One ``joystick`` event: *inputs* of control port *port* 1 or 2.

    *inputs* are names from :data:`JOYSTICK_INPUTS`; *transition* is
    ``press``, ``release`` or ``tap``.  Raises ``ValueError`` on anything
    the firmware would answer 400 for.
    """
    return {
        "kind": "joystick",
        "port": _port(port),
        "inputs": _names(inputs, "joystick", JOYSTICK_INPUTS, len(JOYSTICK_INPUTS)),
        "transition": _transition(transition),
    }


def keyboard_event(inputs: Iterable[str], transition: str) -> dict:
    """One ``keyboard`` event: up to eight keys from :data:`KEYBOARD_INPUTS`.

    The keys of one event go down (and, for ``tap``, come up) together, so
    ``["left_shift", "a"]`` is a shifted A.  ``restore`` is the NMI line and
    is accepted only with ``tap``; it may be tapped together with matrix
    keys (``["run_stop", "restore"]``) on firmware with upstream #869 (the
    public ``v3.15`` tag has it).  An older build of the route answers 400
    to the combination; that is not refused here.

    While the Ultimate menu is open the firmware gives keyboard events to
    the menu, not to the C64 (source-read; see the module docstring).
    """
    names = _names(inputs, "keyboard", KEYBOARD_INPUTS, KEYBOARD_MAX_INPUTS)
    transition = _transition(transition)
    if "restore" in names and transition != "tap":
        raise ValueError("'restore' is only valid with transition 'tap'")
    return {"kind": "keyboard", "inputs": names, "transition": transition}


def release_all_event() -> dict:
    """The ``release_all`` event: drop everything the route is holding."""
    return {"kind": "release_all"}


def _validate_joystick(event: Mapping[str, Any]) -> dict:
    _only_keys(event, ("kind", "port", "inputs", "transition"))
    for field in ("port", "inputs", "transition"):
        if field not in event:
            raise ValueError(f"a joystick event needs {field!r}")
    return joystick_event(event["port"], event["inputs"], event["transition"])


def _validate_keyboard(event: Mapping[str, Any]) -> dict:
    _only_keys(event, ("kind", "inputs", "transition"))
    for field in ("inputs", "transition"):
        if field not in event:
            raise ValueError(f"a keyboard event needs {field!r}")
    return keyboard_event(event["inputs"], event["transition"])


def _validate_release_all(event: Mapping[str, Any]) -> dict:
    _only_keys(event, ("kind",))
    return release_all_event()


def _refuse_mouse(event: Mapping[str, Any]) -> dict:
    raise ValueError(
        "mouse events are not sent by the harness yet: the route's virtual "
        "mouse drives control port 1's POT lines and has not been measured (#605)"
    )


#: Event kind -> validator returning the event as it is sent.  A new kind is
#: one entry here.
_EVENT_VALIDATORS: dict[str, Callable[[Mapping[str, Any]], dict]] = {
    "joystick": _validate_joystick,
    "keyboard": _validate_keyboard,
    "release_all": _validate_release_all,
    "mouse": _refuse_mouse,
}


def validate_input_events(events: Any) -> list[dict]:
    """Check a batch the way the firmware does and return it as it is sent.

    The firmware validates the whole batch before applying any of it; so
    does this, so a ``ValueError`` here means nothing was sent.  The message
    names the failing event by index.
    """
    if not isinstance(events, (list, tuple)):
        raise ValueError(f"events must be a list of event dicts, got {type(events).__name__}")
    if not 1 <= len(events) <= INPUT_MAX_EVENTS:
        raise ValueError(
            f"events must contain 1..{INPUT_MAX_EVENTS} entries, got {len(events)}"
        )
    checked: list[dict] = []
    for index, event in enumerate(events):
        try:
            if not isinstance(event, Mapping):
                raise ValueError(f"each event must be a dict, got {type(event).__name__}")
            kind = event.get("kind")
            validator = _EVENT_VALIDATORS.get(kind) if isinstance(kind, str) else None
            if validator is None:
                raise ValueError(
                    f"kind must be one of joystick, keyboard, release_all; got {kind!r}"
                )
            checked.append(validator(event))
        except ValueError as exc:
            raise ValueError(f"events[{index}]: {exc}") from None
    return checked


def encode_input_events(events: Any) -> bytes:
    """Validate *events* and return the JSON body of the POST.

    Raises ``ValueError`` when the batch is invalid or its body would not be
    under :data:`INPUT_MAX_BODY_BYTES`; split such a batch into several
    calls.
    """
    body = json.dumps(
        {"events": validate_input_events(events)}, separators=(",", ":")
    ).encode("utf-8")
    if len(body) >= INPUT_MAX_BODY_BYTES:
        raise ValueError(
            f"the batch encodes to {len(body)} bytes; the route takes a body "
            f"under {INPUT_MAX_BODY_BYTES} bytes, so send it in several calls"
        )
    return body


# --------------------------------------------------------------------------- #
# State                                                                       #
# --------------------------------------------------------------------------- #

def parse_input_state(state: Any) -> dict:
    """Check the shape of a state answer and return it unchanged.

    Required: ``keyboard.inputs`` (a list) and ``joysticks`` with an entry
    for port 1 and one for port 2, each with an ``inputs`` list.  ``mouse``
    is passed through when present and not required.  Raises ``ValueError``
    naming what is missing.
    """
    if not isinstance(state, dict):
        raise ValueError(f"input state is not an object: {type(state).__name__}")
    keyboard = state.get("keyboard")
    if not isinstance(keyboard, dict) or not isinstance(keyboard.get("inputs"), list):
        raise ValueError("input state has no keyboard.inputs list")
    joysticks = state.get("joysticks")
    if not isinstance(joysticks, list):
        raise ValueError("input state has no joysticks list")
    ports = {
        entry.get("port")
        for entry in joysticks
        if isinstance(entry, dict) and isinstance(entry.get("inputs"), list)
    }
    if not {1, 2} <= ports:
        raise ValueError("input state does not list inputs for joystick ports 1 and 2")
    return state


def joystick_inputs_held(state: Mapping[str, Any], port: int) -> tuple[str, ...]:
    """The inputs a state answer lists as held on control port *port*."""
    port = _port(port)
    for entry in parse_input_state(state)["joysticks"]:
        if isinstance(entry, dict) and entry.get("port") == port:
            return tuple(entry["inputs"])
    raise AssertionError("unreachable: parse_input_state checked both ports")


@contextlib.contextmanager
def input_session(client: Any) -> Iterator[Any]:
    """Hold inputs inside a ``with`` and have them all released on exit.

    A press persists on the device until it is released (measured), also
    across requests and after the process that sent it has gone.  This
    sends ``release_all`` on entry, so the block starts from nothing held,
    and again on exit, whatever the block raised; it yields *client*::

        with input_session(client):
            client.joystick_press(2, "fire")
            ...

    ``release_all`` drops everything the route holds -- keys and the
    route's mouse too, including anything another caller pressed.  If the
    exit release itself fails while the block is raising, the release
    failure is raised with the block's exception as its context; if the
    block did not raise, the release failure is raised alone.  Each
    ``release_all`` is a counted POST (see the module docstring), and a
    device that cannot serve the route raises on entry
    (``Ultimate64RouteUnavailableError`` for firmware without it,
    ``Ultimate64InputUnavailableError`` for hardware without the block).

    **The exit release can be refused.**  On leak-prone firmware a counted
    POST is refused when the ``/Temp`` hygiene could not run
    (``Ultimate64TempHygieneError``), and then the inputs stay held.  That
    error is raised, not swallowed.  The remedy that does not need the
    POST is a machine reset, which releases every hold by source and is a
    bodyless PUT: :func:`input_release_all_or_reset` does release-else-reset
    in one call, for a process that holds the device's ``DeviceLock``.
    This context manager does not reset on its own, because a
    reset ends the program under test.
    """
    client.input_release_all()
    try:
        yield client
    finally:
        client.input_release_all()


def input_release_all_or_reset(client: Any) -> str:
    """Release every hold; if the release fails, reset the machine instead.

    For teardown, where leaving an input held for the next user of the
    device is worse than a reset.  Sends ``release_all``; when that raises
    (the device refused it, the request failed, or the ``/Temp`` hygiene
    refused the POST before it was sent), sends ``client.reset()``, which by
    source (``route_machine.cc``, upstream master) releases everything the
    route holds and, being a bodyless PUT, is not subject to the hygiene
    gate.  **The reset is a 6510 reset: the running program is gone.**

    **It resets only a device this process holds.**  The reset is sent only
    while this process holds the device's ``DeviceLock`` (the check the
    ``/Temp`` hygiene uses, any lock directory).  Without the lock the
    release failure is re-raised and nothing more is sent: on leak-prone
    firmware the refusal of an unlocked POST means it is not this process's
    turn, and the program a reset would end may be another lane's.  A child
    process of a shell that holds the lock is treated as not holding it, as
    the hygiene treats it: it gets the release error back and no reset,
    which is the safe direction.

    The release failure is also re-raised, with no reset, when:

    * the device cannot serve the route: the firmware build has none
      (``Ultimate64RouteUnavailableError``) or the hardware lacks the block
      (``Ultimate64InputUnavailableError``).  Nothing can be held through a
      route the device does not have.  A 404 that is *not* a missing route
      -- one from the route itself, or from a degraded POST path on a build
      that has the route (#107) -- is an ordinary failure, and a lock
      holder's reset goes;
    * the release was answered but the answer had an unexpected shape
      (``Ultimate64ProtocolError``): the device applied it.

    Returns ``"released"`` or ``"reset"``.  If the reset fails too, its
    error is raised with the release failure as its context.

    That a reset releases the holds is source-read, not measured.
    """
    try:
        client.input_release_all()
    except Exception as exc:
        # Late import: the client module imports this one.
        from .ultimate64_client import (
            Ultimate64InputUnavailableError,
            Ultimate64ProtocolError,
            Ultimate64RouteUnavailableError,
        )

        if isinstance(exc, (
            Ultimate64RouteUnavailableError,
            Ultimate64InputUnavailableError,
            Ultimate64ProtocolError,
        )):
            raise
        if not client._temp_lock_held():
            raise
        client.reset()
        return "reset"
    return "released"


# --------------------------------------------------------------------------- #
# What the C64 sees                                                           #
# --------------------------------------------------------------------------- #

def decode_cia_joystick(value: int) -> tuple[str, ...]:
    """Names of the joystick lines held in a CIA port byte (active-low).

    Bits 0-4 are up/down/left/right/fire; a clear bit is a held line.  Bits
    5-7 are not joystick lines and are ignored.
    """
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFF:
        raise ValueError(f"CIA port value must be 0..255, got {value!r}")
    return tuple(
        name for bit, name in enumerate(JOYSTICK_CIA_INPUTS) if not value & (1 << bit)
    )


def decode_pot_buttons(pots: Sequence[int]) -> tuple[str, ...]:
    """``fire2`` / ``fire3`` as read from one port's ``(potx, poty)`` pair.

    A line with bit 7 clear is a held button: ``fire2`` on POT X, ``fire3``
    on POT Y.  That fits the measured levels -- held ``$00``, not held
    ``$80`` or ``$FF`` -- and is the test upstream's own client uses.  It is
    a reading of *buttons driven by the input route*: a paddle or a mouse on
    the port puts positions on these lines, and those decode to nonsense
    here.
    """
    if (
        isinstance(pots, (str, bytes))
        or not isinstance(pots, Sequence)
        or len(pots) != 2
        or any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 0xFF for v in pots)
    ):
        raise ValueError(f"pots must be a (potx, poty) pair of bytes, got {pots!r}")
    return tuple(
        name for name, value in zip(("fire2", "fire3"), pots) if not value & 0x80
    )


@dataclass(frozen=True)
class JoystickCiaRead:
    """CIA1's two data ports as one REST read returned them.

    ``port_a`` is ``$DC00`` (control port 2), ``port_b`` is ``$DC01``
    (control port 1).
    """

    port_a: int
    port_b: int

    def held(self, port: int) -> tuple[str, ...]:
        """The joystick lines held on control port *port* (1 or 2)."""
        return decode_cia_joystick(self.port_b if _port(port) == 1 else self.port_a)


def read_joystick_cia(client: Any, *, pause: bool = True) -> JoystickCiaRead:
    """Read the joystick lines the C64 sees at ``$DC00`` / ``$DC01``.

    The read-back for joystick events sent through the input route: it
    shows up/down/left/right/fire, not ``fire2`` / ``fire3`` (those are POT
    lines, :func:`read_joystick_pots`).

    How, following upstream's own check: pause the machine, read and keep
    CIA1's two data-direction registers (``$DC02`` / ``$DC03``), write both
    to ``$00`` so both ports are inputs -- no keyboard row is driven, so
    port B shows control port 1 alone, and port A shows the pins rather
    than the row-select latch -- read ``$DC00`` and ``$DC01``, write the
    direction registers back, resume.  Keeping and writing back the
    direction registers is this harness's addition; upstream's client
    leaves them changed.  The registers are restored and the machine
    resumed even when the read raises, and a resume is sent even when the
    pause itself raised (its answer can be lost after the device applied
    it; a resume on a running machine does nothing).  The writes are one
    and two bytes, so they go as query-string PUTs and cost no ``/Temp``
    attachment.

    With ``pause=False`` nothing is paused or resumed: for a caller that has
    paused the machine itself and wants it left paused.  Do not use it on a
    running machine -- the KERNAL keyboard scan would run with the ports
    turned to inputs.

    Caveats:

    * **These are REST memory reads, so the #573 rule applies:** never
      during IEC or tape I/O.  The pause itself stops the 6510 too.
    * **Run on one device** (module docstring: an Ultimate 64 Elite on
      upstream master 9709c50b2, 2026-11-30, n=2 runs): this procedure
      returned the pressed line and nothing else for every input on both
      ports, and idle after release.  The pause-and-direction-register
      steps are upstream's test client's.  Not run on a C64 Ultimate or
      under a program that reads the ports itself.
    * **A tap cannot be caught here** (measured: never seen by REST
      polling).  Use this for ``press`` / ``release`` / ``release_all``.
    * This goes straight to the client, not through a transport's
      ``MemoryPolicy``: the addresses are I/O registers, not program RAM.
    * Hold the ``DeviceLock``, as for every client call.
    """
    try:
        if pause:
            client.pause()
        saved = bytes(client.read_mem(_CIA1_DDRA, 2))
        try:
            client.write_mem(_CIA1_DDRA, b"\x00\x00")
            ports = bytes(client.read_mem(_CIA1_PRA, 2))
        finally:
            client.write_mem(_CIA1_DDRA, saved)
    finally:
        if pause:
            client.resume()
    return JoystickCiaRead(port_a=ports[0], port_b=ports[1])


def read_joystick_pots(
    client: Any, *, settle: float = 0.1, pause: bool = True
) -> dict[int, tuple[int, int]]:
    """Read the SID POT registers for both control ports: ``{port: (potx, poty)}``.

    Raw register values.  Measured for buttons driven by the input route
    (module docstring): idle ``$FF``/``$FF``; ``fire2`` X ``$00`` Y ``$80``;
    ``fire3`` X ``$80`` Y ``$00``; both ``$00``/``$00``; the other port's
    pair unchanged.  :func:`decode_pot_buttons` turns one pair into button
    names.  This is a *read*: the route cannot put a paddle position on the
    lines, and what a real paddle or a mouse on the port reads has not been
    measured.  As with :func:`read_joystick_cia`, this procedure has run on
    one device (an Ultimate 64 Elite on upstream master 9709c50b2,
    2026-11-30, n=2 runs): the held button's line read ``$00``, the other
    port's pair did not move, and release put the pair back.  The 0.1 s
    settle sufficed there; whether less would is not measured.

    The SID has one pair of POT inputs; ``$DC00`` bits 6-7 choose which
    control port feeds it.  So, following upstream's ``read_joystick_pots_both``:
    pause the machine, keep ``$DC02`` and ``$DC00``, make bits 6-7 of port A
    outputs (``$DC02`` = ``$C0``), and for each port write its select value
    to ``$DC00`` (``$40`` port 1, ``$80`` port 2), wait *settle* seconds for
    the SID to sample, and read ``$D419`` / ``$D41A``.  Then ``$DC00`` and
    ``$DC02`` are written back (this harness's addition; upstream's client
    leaves them) and the machine resumed, also when a step raises,
    including the pause.  Paused because, left running, the KERNAL keyboard
    scan rewrites ``$DC00`` within a frame and races the select.

    Caveats, beyond those of :func:`read_joystick_cia` (#573: never during
    IEC or tape I/O; straight to the client; lock held):

    * ``$DC00`` is put back to the value *read* from it, which with the
      port's lines as outputs is by source the pin state -- the latch,
      unless something pulls a line low.  The KERNAL scan rewrites it every
      jiffy; a program that drives ``$DC00`` itself and never rewrites it
      should not have this called under it.
    * ``pause=False`` is for a caller that has already paused the machine.
    """
    if isinstance(settle, bool) or not isinstance(settle, (int, float)) or settle < 0:
        raise ValueError(f"settle must be a non-negative number of seconds, got {settle!r}")
    pots: dict[int, tuple[int, int]] = {}
    try:
        if pause:
            client.pause()
        saved_ddra = bytes(client.read_mem(_CIA1_DDRA, 1))
        saved_pra = bytes(client.read_mem(_CIA1_PRA, 1))
        try:
            client.write_mem(_CIA1_DDRA, b"\xC0")
            for port, select in _POT_SELECT.items():
                client.write_mem(_CIA1_PRA, bytes([select]))
                time.sleep(settle)
                regs = bytes(client.read_mem(_SID_POTX, 2))
                pots[port] = (regs[0], regs[1])
        finally:
            try:
                client.write_mem(_CIA1_PRA, saved_pra)
            finally:
                client.write_mem(_CIA1_DDRA, saved_ddra)
    finally:
        if pause:
            client.resume()
    return pots
