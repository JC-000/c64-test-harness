"""Live rows for ``get_menu_screen`` and ``get_heap_stats`` (#606).

**Not yet run on any device.**  Everything asserted here is what upstream
GideonZ/1541ultimate master (9709c50b2) does by source
(``software/api/route_machine.cc``); a first run is what turns it into a
measurement, and what it finds belongs in this docstring.

Env gates (all unset -> everything skips cleanly):

* ``MENU_HEAP_LIVE=1`` -- master switch for this module.
* ``U64_HOST``         -- device hostname/IP (none is committed).
* ``U64_PASSWORD``     -- optional; sent as ``X-Password`` when set.

A build without a route skips that route's tests with a named reason
(``Ultimate64RouteUnavailableError``).

What it touches: ``PUT /v1/machine:menu_button`` (bodyless) to open the
Ultimate menu and to close it again.  No config write, no reset, no memory
write, no upload: every request is a GET or a bodyless PUT, so it costs no
``/Temp`` attachment on any firmware.  While the menu is open it holds the
keyboard and, on the C64's own screen, the machine.

**The menu is never left open.**  The button is a toggle and the firmware
has no "close" verb, so every press here is conditional on a reading:
``get_menu_screen()`` is read first, and the button is pressed only when
that reading shows the state that the press should change.  Closing
(:func:`_close_menu`) presses only while a screen is being returned, waits
for the screen to go away, and reports a failure rather than pressing
blind.  It runs in the test's own ``finally`` and again as a fixture
teardown step, before the lock is released.  The menu test does not press
at all when the route is missing (it could not see what it had done) or
when a menu screen is already there at entry (not this module's menu).
One thing a reading cannot see: a menu open only in a Telnet Remote Menu
session, which by source this route does not report.
"""
from __future__ import annotations

import os
import time

import pytest

from c64_test_harness import MenuScreen, Ultimate64RouteUnavailableError
from c64_test_harness.backends.device_lock import DeviceLock, DeviceLockTimeout
from c64_test_harness.backends.ultimate64_client import Ultimate64Client
from live_fixture_teardown import raise_teardown_failures, teardown_then_release

_LIVE = os.environ.get("MENU_HEAP_LIVE")
_HOST = os.environ.get("U64_HOST")
_PW = os.environ.get("U64_PASSWORD")

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason="MENU_HEAP_LIVE not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
]

#: How long the menu gets to appear or disappear after a button press.
_MENU_SETTLE_S = 5.0
_MENU_POLL_S = 0.1
#: Presses :func:`_close_menu` will spend; each one follows a reading that
#: showed a menu screen.  More than one covers a popup over the menu.
_CLOSE_PRESSES = 3


def _wait_for_menu(client: Ultimate64Client, *, want_open: bool) -> MenuScreen | None:
    """Poll until the menu screen is there (or gone); return the last reading."""
    deadline = time.monotonic() + _MENU_SETTLE_S
    while True:
        screen = client.get_menu_screen()
        if (screen is not None) == want_open or time.monotonic() >= deadline:
            return screen
        time.sleep(_MENU_POLL_S)


def _close_menu(client: Ultimate64Client) -> None:
    """Close the menu if a reading shows it; raise if it will not close."""
    try:
        screen = client.get_menu_screen()
    except Ultimate64RouteUnavailableError:
        # Without the route nothing here opened the menu: the menu test
        # reads before it presses.
        return
    for _ in range(_CLOSE_PRESSES):
        if screen is None:
            return
        client.menu_button()
        screen = _wait_for_menu(client, want_open=False)
    if screen is not None:
        raise RuntimeError(
            f"the Ultimate menu is still on screen after {_CLOSE_PRESSES} "
            "menu_button presses; it has been LEFT OPEN -- close it at the device"
        )


@pytest.fixture(scope="module")
def client() -> Ultimate64Client:
    """Locked client; teardown closes the menu, then the client, then the lock."""
    assert _HOST is not None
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
        steps = [] if client is None else [
            ("close the Ultimate menu", lambda: _close_menu(client)),
            ("client.close()", client.close),
        ]
        failures = teardown_then_release(steps, lock.release)
    raise_teardown_failures("menu/heap client teardown", failures)


def test_heap_figures_are_ordered(client: Ultimate64Client) -> None:
    try:
        heap = client.get_heap_stats()
    except Ultimate64RouteUnavailableError as exc:
        pytest.skip(f"this build has no machine:heap route: {exc}")
    assert 0 < heap.free <= heap.total, heap
    assert 0 < heap.min_ever_free <= heap.free, heap


def test_menu_screen_follows_the_menu_button(client: Ultimate64Client) -> None:
    try:
        at_entry = client.get_menu_screen()
    except Ultimate64RouteUnavailableError as exc:
        pytest.skip(f"this build has no machine:menu_screen route: {exc}")
    if at_entry is not None:
        pytest.skip(
            "a menu screen is already on show at entry; this module did not "
            "open it and will not press the button on it"
        )
    try:
        client.menu_button()
        opened = _wait_for_menu(client, want_open=True)
        assert opened is not None, (
            f"no menu screen within {_MENU_SETTLE_S} s of menu_button()"
        )
        assert len(opened.chars) == 1000 and len(opened.colors) == 1000
        assert any(row.strip() for row in opened.rows), (
            "the open menu's screen decodes to 25 blank rows"
        )
    finally:
        _close_menu(client)
    assert client.get_menu_screen() is None, (
        "the route still returns a menu screen after the menu was closed"
    )
