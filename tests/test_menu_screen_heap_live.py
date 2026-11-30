"""Live rows for ``get_menu_screen`` and ``get_heap_stats`` (#606).

**Run on a device:** an Ultimate 64 Elite running upstream
GideonZ/1541ultimate master at commit 9709c50b2, unmodified (it reports
3.15a), 2026-11-30, n=2 runs under the ``DeviceLock``, together with
``tests/test_input_route_live.py``: 32 passed, 0 skipped, both runs.  The
heap figures were ordered, and with ``Interface Type`` ``Freeze`` the menu
screen followed the menu button: ``None``, a screen with text, ``None``
again.  Not run on: a C64 Ultimate, any released firmware build (``v3.15``
/ ``v3.15a`` as shipped), the ``Overlay`` interface type, or a build
without the routes (the skip paths have not been taken).

What is asserted is what upstream GideonZ/1541ultimate does by source
(``software/api/route_machine.cc``; ``menu_screen`` since upstream #703,
``heap`` since upstream #766, both in v3.15).  Both routes are in v3.15, so
on such a device the menu test does not skip: **it presses the menu
button.**  On a device it has not run on before, make the first run with
someone able to reach it.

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
keyboard and, on the C64's own screen, stops the machine.

**The menu can be left open, and when it may have been the module says
so.**  The button is a toggle, the firmware has no "close" verb, and a
press takes effect some time after the request returns.  ``None`` from
``get_menu_screen()`` does not prove the menu is closed.  So:

* the menu test presses nothing unless ``User Interface Settings`` /
  ``Interface Type`` reads ``Freeze`` (one bodyless config GET), where the
  menu is drawn on the C64's own 40 by 25 screen; with any other value, or
  no such item, it skips;
* it presses nothing when the route is missing, or when a menu screen is
  already on show at entry (not this module's menu);
* every press goes through ``menu_button_guard.MenuButtonGuard``: one
  press per transition, only on a reading that shows the state to change,
  never while an earlier press's effect is unseen, and a close is
  confirmed by a second ``None`` after a pause;
* when a press's effect is never seen, the test and the fixture teardown
  both fail with "State unknown: the menu may be OPEN at the device" and
  send nothing more.  The same holds when a closed menu comes back by
  itself (something else is driving it).  A person then has to look at
  the device.  The guard's waits (15 s for a press to show, 1 s before the
  confirming read) are unmeasured choices: they sufficed in the two runs
  above, and how long a press really takes was not measured.

The close runs in the test's own ``finally`` and again as a fixture
teardown step, before the lock is released.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from c64_test_harness import Ultimate64RouteUnavailableError
from c64_test_harness.backends.device_lock import DeviceLock, DeviceLockTimeout
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Client,
    Ultimate64Error,
)
from live_fixture_teardown import raise_teardown_failures, teardown_then_release
from menu_button_guard import MenuButtonGuard

_LIVE = os.environ.get("MENU_HEAP_LIVE")
_HOST = os.environ.get("U64_HOST")
_PW = os.environ.get("U64_PASSWORD")

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason="MENU_HEAP_LIVE not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
]

_CAT_UI = "User Interface Settings"
_ITEM_INTERFACE_TYPE = "Interface Type"
#: The value under which the menu takes over the C64's own screen.
_INTERFACE_FREEZE = "Freeze"


@pytest.fixture(scope="module")
def rig() -> SimpleNamespace:
    """Locked client plus its menu guard; teardown closes the menu first."""
    assert _HOST is not None
    lock = DeviceLock(_HOST, allow_nested=True)
    try:
        lock.acquire_or_raise(timeout=120.0, progress_window=60.0)
    except DeviceLockTimeout as exc:
        pytest.skip(str(exc))
    client = None
    menu = None
    failures: list = []
    try:
        client = Ultimate64Client(host=_HOST, password=_PW, timeout=10.0)
        menu = MenuButtonGuard(client)
        yield SimpleNamespace(client=client, menu=menu)
    finally:
        steps = [
            # Only if this module pressed: otherwise there is nothing of
            # ours to close, and the route may not exist to read.
            ("close the Ultimate menu",
             menu.close if menu is not None and menu.presses else None),
            ("client.close()", client.close if client is not None else None),
        ]
        failures = teardown_then_release(steps, lock.release)
    raise_teardown_failures("menu/heap client teardown", failures)


def test_heap_figures_are_ordered(rig: SimpleNamespace) -> None:
    try:
        heap = rig.client.get_heap_stats()
    except Ultimate64RouteUnavailableError as exc:
        pytest.skip(f"this build has no machine:heap route: {exc}")
    assert 0 < heap.free <= heap.total, heap
    assert 0 < heap.min_ever_free <= heap.free, heap


def test_menu_screen_follows_the_menu_button(rig: SimpleNamespace) -> None:
    client, menu = rig.client, rig.menu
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
        interface = client.get_config_item(_CAT_UI, _ITEM_INTERFACE_TYPE).get("current")
    except Ultimate64Error as exc:
        pytest.skip(
            f"cannot read {_CAT_UI} / {_ITEM_INTERFACE_TYPE} ({exc}); not "
            "pressing the menu button without knowing where the menu is drawn"
        )
    if interface != _INTERFACE_FREEZE:
        pytest.skip(
            f"{_CAT_UI} / {_ITEM_INTERFACE_TYPE} reads {interface!r}, not "
            f"{_INTERFACE_FREEZE!r}; the menu test runs only where the menu "
            "is drawn on the C64's own 40 by 25 screen"
        )
    try:
        opened = menu.open()
        assert len(opened.chars) == 1000 and len(opened.colors) == 1000
        assert any(row.strip() for row in opened.rows), (
            "the open menu's screen decodes to 25 blank rows"
        )
    finally:
        menu.close()
    assert client.get_menu_screen() is None, (
        "the route still returns a menu screen after the menu was closed"
    )
