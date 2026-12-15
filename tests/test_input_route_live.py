"""Live rows for the firmware input route, ``/v1/machine:input`` (#605).

**Run on a device:** an Ultimate 64 Elite running upstream
GideonZ/1541ultimate master at commit 9709c50b2, unmodified (it reports
3.15a), 2026-11-30, n=2 runs under the ``DeviceLock``, together with
``tests/test_menu_screen_heap_live.py``: 32 passed, 0 skipped, both runs,
about 18 s each.  The port-specific tests ran and were not skipped, and no
POT line read as a held button at rest.  Not run on: a C64 Ultimate, any released
firmware build (``v3.15`` / ``v3.15a`` as shipped), swapped ports, or a
build without the route (the skip path below has not been taken).

The expectations come from upstream source (GideonZ/1541ultimate#698 and
its successors on upstream master) and from rows taken by hand before the
module ran, on a U64E, 2026-11-30, n=1 run (3 repeats per input), on a
work-in-progress firmware build whose input code matches upstream master,
ports unswapped, the C64 at BASIC.

What it does:

* **Joystick, per port and input** (up/down/left/right/fire): press, compare
  the route's own state (``GET``) with what the C64 sees on CIA1
  (``read_joystick_cia``), release, compare again; ``release_all`` across
  both ports.
* **Taps** are checked only by the POST succeeding and by the state: a tap
  could not be seen from the host at all in the hand rows (REST polling
  never read the line low), so no read-back is asserted for one.
* **fire2 / fire3**: asserts the held line reads ``$00`` and decodes as that
  button, that the other port's POT pair does not move, and that release
  puts the pair back to its idle reading; **records** every pair.  Not
  asserted: the idle level itself and the ``$80`` seen on the *other* axis
  of the same port -- one run, unexplained, and both depend on what is
  plugged into the port.  A port whose idle pair already decodes as a held
  button (a mouse or paddle is attached) is skipped.
* **Keyboard**: holds ``left_shift`` and checks the state only; then blanks
  the screen, resets the machine to BASIC, taps a short word and reads it
  off the screen.  By source, keys sent while the Ultimate menu is open go
  to the menu; this module does not check that the menu is closed before
  it sends keys (#611).

Not here: mouse events (the harness does not send them yet), swapped ports,
a running program reading the ports.  Also not here: a ``/Temp`` listing
across a POST (#605 item 4).  A post-safe device collects attachments
itself, so ``/Temp`` unchanged there says nothing; only a leak-prone device
with a positive control in the same session could answer it, and that is a
measurement to plan with the device's owner, not a side effect of this
module.

What it touches: no config write (so ``U64_ALLOW_MUTATE`` is not needed), no
reboot, no program load.  The keyboard test **resets the machine** once and
leaves the typed word on the BASIC input line.  Every read-back pauses and
resumes the machine and writes CIA1's direction registers (put back each
time).  The read-backs and the screen read are REST memory reads: do not run
this while the machine does IEC or tape I/O (#573).

``Joystick Swapper`` decides which port an event lands on.  The module reads
it and skips the port-specific tests when it reads anything but ``Normal``
rather than changing it; a failed read does not skip.

Presses persist on the device until released (measured), so ``release_all``
is sent when the module's client is set up, before and after every test, and
in the client's teardown.  If the teardown release fails or is refused, the
teardown **resets the machine** instead, which by source releases every hold
(``input_release_all_or_reset``; it resets only because this fixture holds
the device's lock).  ``/Temp``: each POST is counted as one
attachment by the harness (by source it leaves none), so on leak-prone
firmware the hygiene sweeps as it goes, and a failed sweep refuses the next
POST, the release included -- hence the reset fallback.

Env gates (all unset -> skips cleanly):

* ``INPUT_ROUTE_LIVE=1`` -- master switch for this module.
* ``U64_HOST``           -- device hostname/IP.
* ``U64_PASSWORD``       -- optional; sent as ``X-Password`` when set.

A device whose firmware lacks the route (``Ultimate64RouteUnavailableError``:
a 404 without the API's JSON envelope) or whose hardware lacks the block
(``Ultimate64InputUnavailableError``: HTTP 501) skips the whole module,
naming which.  Any other failure of the first GET, an enveloped 404
included, is an error, not a skip.
"""
from __future__ import annotations

import os
import time

import pytest

from c64_test_harness.backends.device_lock import DeviceLock, DeviceLockTimeout
from c64_test_harness.backends.ultimate64 import Ultimate64Transport
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Client,
    Ultimate64Error,
    Ultimate64InputUnavailableError,
    Ultimate64RouteUnavailableError,
)
from c64_test_harness.backends.ultimate64_input import (
    JOYSTICK_CIA_INPUTS,
    decode_pot_buttons,
    input_release_all_or_reset,
    input_session,
    joystick_event,
    joystick_inputs_held,
    keyboard_event,
    read_joystick_cia,
    read_joystick_pots,
)
from c64_test_harness.memory import write_bytes
from c64_test_harness.screen import wait_for_text
from live_fixture_teardown import raise_teardown_failures, teardown_then_release

_LIVE = os.environ.get("INPUT_ROUTE_LIVE")
_HOST = os.environ.get("U64_HOST")
_PW = os.environ.get("U64_PASSWORD")

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason="INPUT_ROUTE_LIVE not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
]

_SWAP_CATEGORY = "U64 Specific Settings"
_SWAP_ITEM = "Joystick Swapper"
_SWAP_NORMAL = "Normal"

#: Upstream's own wait before checking that a joystick tap has left the state.
_TAP_GONE_SECONDS = 0.2

#: Typed with one tap per key.  By source a queued tap is about 40 ms down
#: and 20 ms up, so the seven keys play out in about half a second.
_TYPED_WORD = "harness"
_TYPING_SECONDS = 2.0

#: After "READY." is on the screen, before the first tap.
_BASIC_SETTLE_SECONDS = 1.0

_SCREEN_BASE = 0x0400
_SCREEN_CELLS = 1000

_PORTS = (1, 2)


@pytest.fixture(scope="module")
def client() -> Ultimate64Client:
    """Locked client on a device that serves the route.

    ``release_all`` at entry (a press left by an earlier run persists) and
    always in teardown.
    """
    assert _HOST is not None
    lock = DeviceLock(_HOST, allow_nested=True)
    try:
        lock.acquire_or_raise(timeout=120.0, progress_window=60.0)
    except DeviceLockTimeout as exc:
        pytest.skip(str(exc))
    client = None
    route_served = False
    unavailable = None
    failures: list = []
    try:
        client = Ultimate64Client(host=_HOST, password=_PW, timeout=10.0)
        try:
            client.get_input_state()
        except Ultimate64RouteUnavailableError as exc:
            unavailable = f"firmware build without the input route: {exc}"
        except Ultimate64InputUnavailableError as exc:
            unavailable = f"hardware without the input block: {exc}"
        if unavailable is None:
            route_served = True
            client.input_release_all()
            yield client
    finally:
        steps = []
        if client is not None:
            if route_served:
                steps.append((
                    "input_release_all_or_reset(client)",
                    lambda: input_release_all_or_reset(client),
                ))
            steps.append(("client.close()", client.close))
        failures = teardown_then_release(steps, lock.release)
    # Teardown failures first, so a skip does not hide a lock or close failure.
    raise_teardown_failures("input route client teardown", failures)
    if unavailable is not None:
        pytest.skip(unavailable)


@pytest.fixture
def released(client: Ultimate64Client):
    """Nothing held when the test starts, and nothing left held by it."""
    with input_session(client):
        yield client


@pytest.fixture(scope="module")
def unswapped(client: Ultimate64Client) -> None:
    """Skip port-specific tests unless the joystick swapper is ``Normal``."""
    try:
        value = client.get_config_value(_SWAP_CATEGORY, _SWAP_ITEM)
    except Ultimate64Error:
        return  # the device does not serve the item: nothing to swap
    if value != _SWAP_NORMAL:
        pytest.skip(
            f"{_SWAP_ITEM} is {value!r}, not {_SWAP_NORMAL!r}: an event would land "
            f"on the other port; set it back before running this module"
        )


def _require_menu_closed(client: Ultimate64Client) -> None:
    """Fail, naming the reason, when the Ultimate menu is open (#611).

    By source (``route_input.cc``) keyboard events go to the menu while it
    is open, so a tapped RETURN could pick a menu item.  ``None`` from
    ``get_menu_screen`` is the route's own 404, the closed state.
    """
    screen = client.get_menu_screen()
    if screen is not None:
        pytest.fail(
            "the Ultimate menu is open: keyboard events would go to the menu, "
            "not to the C64 (a tapped RETURN could select a menu item); close "
            "the menu before running the keyboard tests"
        )


@pytest.fixture
def menu_closed(released: Ultimate64Client) -> Ultimate64Client:
    """``released`` plus the menu-closed precondition for keyboard tests."""
    _require_menu_closed(released)
    return released


def _other(port: int) -> int:
    return 2 if port == 1 else 1


def _cia(client: Ultimate64Client):
    cia = read_joystick_cia(client)
    return cia, f"$DC00/$DC01 = ${cia.port_a:02X}/${cia.port_b:02X}"


def _row(pots: dict) -> dict:
    return {port: "${:02X}/${:02X}".format(*pots[port]) for port in _PORTS}


# ------------------------------------------------------------------ joystick
def test_release_all_leaves_the_state_empty(released: Ultimate64Client) -> None:
    state = released.get_input_state()
    assert joystick_inputs_held(state, 1) == ()
    assert joystick_inputs_held(state, 2) == ()
    assert state["keyboard"]["inputs"] == []
    cia, seen = _cia(released)
    assert (cia.held(1), cia.held(2)) == ((), ()), seen


@pytest.mark.parametrize("port", _PORTS)
@pytest.mark.parametrize("name", JOYSTICK_CIA_INPUTS)
def test_press_and_release_show_in_the_state_and_on_the_cia(
    released: Ultimate64Client, unswapped: None, port: int, name: str
) -> None:
    pressed = released.joystick_press(port, name)
    assert joystick_inputs_held(pressed, port) == (name,)
    state = released.get_input_state()
    assert joystick_inputs_held(state, port) == (name,)
    assert joystick_inputs_held(state, _other(port)) == ()
    cia, seen = _cia(released)
    assert cia.held(port) == (name,), seen
    assert cia.held(_other(port)) == (), seen

    let_go = released.joystick_release(port, name)
    assert joystick_inputs_held(let_go, port) == ()
    cia, seen = _cia(released)
    assert cia.held(port) == (), seen


def test_release_all_drops_holds_on_both_ports(
    released: Ultimate64Client, unswapped: None
) -> None:
    state = released.send_input_events([
        joystick_event(1, ["up", "fire"], "press"),
        joystick_event(2, ["left", "right"], "press"),
    ])
    assert joystick_inputs_held(state, 1) == ("up", "fire")
    assert joystick_inputs_held(state, 2) == ("left", "right")
    cia, seen = _cia(released)
    assert (cia.held(1), cia.held(2)) == (("up", "fire"), ("left", "right")), seen
    state = released.input_release_all()
    assert (joystick_inputs_held(state, 1), joystick_inputs_held(state, 2)) == ((), ())
    cia, seen = _cia(released)
    assert (cia.held(1), cia.held(2)) == ((), ()), seen


@pytest.mark.parametrize("port", _PORTS)
@pytest.mark.parametrize("name", JOYSTICK_CIA_INPUTS)
def test_a_tap_is_accepted_and_does_not_stay_in_the_state(
    released: Ultimate64Client, port: int, name: str
) -> None:
    """No read-back: a tap cannot be seen from the host (see the module
    docstring).  What can be said is that the firmware took it and that it
    is not left held."""
    answer = released.joystick_tap(port, name)
    assert joystick_inputs_held(answer, port) in ((), (name,))
    time.sleep(_TAP_GONE_SECONDS)
    assert joystick_inputs_held(released.get_input_state(), port) == ()


# ---------------------------------------------------------- fire2 / fire3
@pytest.mark.parametrize("port", _PORTS)
@pytest.mark.parametrize("names", (("fire2",), ("fire3",), ("fire2", "fire3")))
def test_fire2_and_fire3_pull_their_pot_lines(
    released: Ultimate64Client, unswapped: None, record_property, port: int, names: tuple
) -> None:
    idle = read_joystick_pots(released)
    record_property(f"pots_port{port}_{'+'.join(names)}_idle", _row(idle))
    print(f"POT row: port {port} {'+'.join(names)} idle: {_row(idle)}")
    if decode_pot_buttons(idle[port]) != ():
        pytest.skip(
            f"port {port} POT lines read {_row(idle)[port]} with nothing held: "
            f"something attached drives them, so the button levels cannot be read"
        )

    pressed = released.joystick_press(port, *names)
    assert joystick_inputs_held(pressed, port) == names
    held = read_joystick_pots(released)
    record_property(f"pots_port{port}_{'+'.join(names)}_held", _row(held))
    print(f"POT row: port {port} {'+'.join(names)} held: {_row(held)}")
    cia, seen = _cia(released)
    assert cia.held(port) == (), seen                     # not CIA lines
    assert decode_pot_buttons(held[port]) == names, _row(held)
    for name in names:
        axis = 0 if name == "fire2" else 1
        assert held[port][axis] == 0x00, _row(held)
    assert held[_other(port)] == idle[_other(port)], _row(held)

    released.joystick_release(port, *names)
    after = read_joystick_pots(released)
    record_property(f"pots_port{port}_{'+'.join(names)}_released", _row(after))
    print(f"POT row: port {port} {'+'.join(names)} released: {_row(after)}")
    assert after[port] == idle[port], _row(after)


# ------------------------------------------------------------------ keyboard
def test_a_held_key_shows_in_the_state_until_released(menu_closed: Ultimate64Client) -> None:
    """State only: nothing here reads the matrix."""
    released = menu_closed
    assert released.keyboard_press("left_shift")["keyboard"]["inputs"] == ["left_shift"]
    assert released.get_input_state()["keyboard"]["inputs"] == ["left_shift"]
    assert released.keyboard_release("left_shift")["keyboard"]["inputs"] == []
    assert released.get_input_state()["keyboard"]["inputs"] == []


def test_tapped_keys_are_typed_at_the_basic_prompt(menu_closed: Ultimate64Client) -> None:
    """Resets to BASIC, taps a word one key at a time and reads the screen.

    The screen is blanked before the reset (spaces over screen RAM with
    ``write_bytes``, which on an Ultimate transport sends query-string PUTs
    on every grade, so no attachment): the
    earlier tests leave "READY." on it, and without the blanking the wait
    below could match that old prompt while the KERNAL is still starting,
    and the taps would be over before the keyboard is scanned.

    The screen is read only after the taps have had time to play out: a
    REST memory read stops the 6510 (#573), and the taps are being scanned
    by it.
    """
    released = menu_closed
    transport = Ultimate64Transport(host=_HOST, client=released)
    write_bytes(transport, _SCREEN_BASE, b"\x20" * _SCREEN_CELLS)
    released.reset()
    assert wait_for_text(
        transport, "READY.", timeout=25.0, poll_interval=0.5, verbose=False
    ), "BASIC did not come up after the reset"
    time.sleep(_BASIC_SETTLE_SECONDS)
    _require_menu_closed(released)
    released.send_input_events([keyboard_event([key], "tap") for key in _TYPED_WORD])
    time.sleep(_TYPING_SECONDS)
    grid = wait_for_text(
        transport, _TYPED_WORD, timeout=10.0, poll_interval=1.0, verbose=False
    )
    assert grid is not None, f"{_TYPED_WORD!r} did not appear on the screen"
    assert released.get_input_state()["keyboard"]["inputs"] == []
