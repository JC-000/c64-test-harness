"""Live rows: how wide a firmware input tap is, measured on the C64 (#605).

A tap is too short to see by polling from the host, so this runs the C64-side
observer from ``c64_test_harness.input_tap_observer``: with interrupts masked
it stamps the falling and rising edge of one CIA1 line with a free-running
CIA2 timer pair, and the host reads the stamps afterwards.  Nothing is read
while the taps play.  See that module for the resolution (about +-19 cycles)
and what the figures do and do not mean.

By source (``route_input.cc`` and ``joystick_output.cc``, upstream
GideonZ/1541ultimate master): a joystick tap arms an overlay that lasts one
tick of a 20 ms timer, so its width is between 0 and 20 ms depending on where
in the timer period the request lands.  A keyboard tap is queued and held for
``REST_KEYBOARD_TAP_HOLD_QUEUE_TICKS`` = 2 ticks of the 20 ms REST input timer,
so about 40 ms (the synchronous 60 ms ``vTaskDelay`` path in the same file is
not what the POST used on the device measured).

**A rare timeout is not necessarily a fault:** the observer's watch loop is
19 cycles long, so a tap narrower than that is missed and the run ends with a
timeout status instead of a width.  For a joystick tap whose width is uniform
over 0-20 ms that is about 0.1 % of the taps (roughly one 24-tap run in 40
loses a tap), and the asserts here name the status.  Re-run before reading a single
timeout as the route's behaviour.  Interrupts are masked for the whole run: the jiffy clock stops meanwhile.

**Runs:** see the measured table in ``docs/development.md`` (the input-route
row); the module prints every width and records min / median / max.

What it touches: it **resets the machine** (the observer is started with a
typed ``SYS``), loads a small program at ``$C000``-``$CFFF`` clear of the
harness scratch, and runs CIA2's timers while it measures.  No config write.
Every hold is released in teardown.

Env gates (all unset -> skips cleanly):

* ``INPUT_ROUTE_LIVE=1`` -- master switch (shared with the module for the route).
* ``U64_HOST``           -- device hostname/IP.
* ``U64_PASSWORD``       -- optional.

A device without the route or without the input block skips the module,
naming which.  ``Joystick Swapper`` other than ``Normal`` skips the joystick
row (the tap would land on the other port).
"""
from __future__ import annotations

import os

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
    input_release_all_or_reset,
    input_session,
)
from c64_test_harness.input_tap_observer import keyboard_matrix_line, observe_taps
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

#: Taps per row (the brief asks for at least 20).
_TAPS = 24

#: Joystick: the line's owner is one tick of a 20 ms timer.  The bound is the
#: source's 20 ms plus a margin for the timer task being scheduled late; the
#: margin is set from the measurement recorded in docs/development.md.
_JOY_SOURCE_MS = 20.0
_JOY_MARGIN_MS = 3.0

#: Keyboard: two ticks of the 20 ms timer, measured 39.8-40.1 ms.  The margin
#: is a scheduling allowance.
_KEY_SOURCE_MS = 40.0
_KEY_MARGIN_MS = 5.0


@pytest.fixture(scope="module")
def client() -> Ultimate64Client:
    assert _HOST is not None
    lock = DeviceLock(_HOST, allow_nested=True)
    try:
        lock.acquire_or_raise(timeout=120.0, progress_window=60.0)
    except DeviceLockTimeout as exc:
        pytest.skip(str(exc))
    client = None
    route_served = False
    unavailable = None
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
    raise_teardown_failures("tap observer client teardown", failures)
    if unavailable is not None:
        pytest.skip(unavailable)


@pytest.fixture
def released(client: Ultimate64Client):
    with input_session(client):
        yield client


def _swapper_normal(client: Ultimate64Client) -> bool:
    try:
        return client.get_config_value(_SWAP_CATEGORY, _SWAP_ITEM) == "Normal"
    except Ultimate64Error:
        return True


def _report(record_property, label: str, m) -> None:
    o = m.observation
    summary = o.width_summary()
    widths = [round(t.width_ms, 3) for t in o.taps]
    gaps = [round(t.gap_ms, 1) for t in o.taps if t.gap_ms is not None]
    print(f"{label}: status={o.status_name} taps={len(o.taps)} clock={o.clock_hz} Hz")
    print(f"{label}: width ms min/median/max = "
          f"{summary.get('min')}/{summary.get('median')}/{summary.get('max')}")
    print(f"{label}: widths ms {widths}")
    print(f"{label}: gaps ms {gaps}")
    print(f"{label}: arm->first edge {o.arm_to_first_edge_ms} ms (C64 clock); "
          f"request wall times s {[round(x, 3) for x in m.request_seconds]}; "
          f"armed seen -> first request {m.armed_seen_to_first_request_seconds * 1000:.1f} ms; "
          f"request->edge upper bound {m.first_request_to_edge_upper_bound_ms} ms")
    record_property(f"{label}_width_ms_min_median_max",
                    [summary.get("min"), summary.get("median"), summary.get("max")])
    record_property(f"{label}_widths_ms", widths)
    record_property(f"{label}_gaps_ms", gaps)
    record_property(f"{label}_arm_to_first_edge_ms", o.arm_to_first_edge_ms)
    record_property(f"{label}_request_to_edge_upper_bound_ms",
                    m.first_request_to_edge_upper_bound_ms)


def test_joystick_port2_fire_tap_width(released: Ultimate64Client, record_property) -> None:
    if not _swapper_normal(released):
        pytest.skip("Joystick Swapper is not Normal: the tap would land on the other port")
    transport = Ultimate64Transport(host=_HOST, client=released)
    m = observe_taps(
        transport, lambda i: released.joystick_tap(2, "fire"),
        taps=_TAPS, mask=0x10, port=0xDC00, ddra=0x00, ddrb=0x00,
        spacing=0.3, quiet=1.0,
    )
    _report(record_property, "joystick_port2_fire", m)
    o = m.observation
    assert o.complete, o.status_name
    assert len(o.taps) == _TAPS
    for t in o.taps:
        assert 0.0 < t.width_ms <= _JOY_SOURCE_MS + _JOY_MARGIN_MS, o.taps


def test_keyboard_a_tap_width(released: Ultimate64Client, record_property) -> None:
    transport = Ultimate64Transport(host=_HOST, client=released)
    line = keyboard_matrix_line("a")
    m = observe_taps(
        transport, lambda i: released.keyboard_tap("a"),
        taps=_TAPS, spacing=0.1, quiet=1.0, **line,
    )
    _report(record_property, "keyboard_a", m)
    o = m.observation
    assert o.complete, o.status_name
    assert len(o.taps) == _TAPS
    for t in o.taps:
        assert abs(t.width_ms - _KEY_SOURCE_MS) <= _KEY_MARGIN_MS, o.taps
