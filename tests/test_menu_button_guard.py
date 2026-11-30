"""``MenuButtonGuard`` against a device whose button presses land late (#606).

The safety under test: the live module must never report the Ultimate menu
closed on a guess, and must never send a press that could undo an earlier
one.  The fake latches each press and applies it ``delay`` seconds later,
as the firmware's user-interface task does; time is a fake clock, so the
runs are exact.
"""
from __future__ import annotations

import pytest

from c64_test_harness.backends.ultimate64_client import Ultimate64TimeoutError
from menu_button_guard import MenuButtonGuard, MenuStateUnknown, MenuStillOpen


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _LatchedMenu:
    """A menu whose toggle takes effect ``delay`` seconds after the press."""

    def __init__(self, clock: _Clock, *, is_open: bool, delay: float,
                 readable: bool = True) -> None:
        self._clock = clock
        self._open = is_open
        self._delay = delay
        self._readable = readable
        self._due: list[float] = []
        self.presses = 0

    def _apply(self) -> None:
        for due in [d for d in self._due if d <= self._clock.now]:
            self._open = not self._open
            self._due.remove(due)

    def menu_button(self) -> None:
        self.presses += 1
        self._due.append(self._clock.now + self._delay)

    def get_menu_screen(self):
        self._apply()
        return object() if (self._open and self._readable) else None

    def open_after_everything_lands(self) -> bool:
        self._clock.now += 1000.0
        self._apply()
        return self._open


def _guard(menu: _LatchedMenu, clock: _Clock) -> MenuButtonGuard:
    return MenuButtonGuard(
        menu, transition_wait=2.0, confirm_settle=1.0, poll=0.1,
        sleep=clock.sleep, clock=clock,
    )


def test_open_then_close_costs_one_press_each_and_ends_closed():
    clock = _Clock()
    menu = _LatchedMenu(clock, is_open=False, delay=0.5)
    guard = _guard(menu, clock)
    assert guard.open() is not None
    guard.close()
    assert menu.presses == 2
    assert not guard.state_unknown
    assert menu.open_after_everything_lands() is False


def test_close_without_a_menu_on_show_presses_nothing():
    clock = _Clock()
    menu = _LatchedMenu(clock, is_open=False, delay=0.0)
    _guard(menu, clock).close()
    assert menu.presses == 0


def test_a_close_slower_than_the_wait_is_not_followed_by_a_second_press():
    """The second press is what reopened the menu in review round 1."""
    clock = _Clock()
    menu = _LatchedMenu(clock, is_open=True, delay=3.0)   # wait is 2.0
    guard = _guard(menu, clock)
    with pytest.raises(MenuStateUnknown):
        guard.close()
    assert menu.presses == 1
    assert guard.state_unknown
    assert menu.open_after_everything_lands() is False


def test_an_unseen_open_is_reported_as_unknown_and_close_does_not_call_it_closed():
    clock = _Clock()
    menu = _LatchedMenu(clock, is_open=False, delay=0.0, readable=False)
    guard = _guard(menu, clock)
    with pytest.raises(MenuStateUnknown):
        guard.open()
    # Teardown reads None, which is no evidence of a closed menu here.
    with pytest.raises(MenuStateUnknown):
        guard.close()
    assert menu.presses == 1
    assert menu.open_after_everything_lands() is True     # and it was said so


def test_an_open_seen_late_is_settled_and_then_closed():
    clock = _Clock()
    menu = _LatchedMenu(clock, is_open=False, delay=3.0)   # wait is 2.0
    guard = _guard(menu, clock)
    with pytest.raises(MenuStateUnknown):
        guard.open()
    clock.sleep(2.0)                    # the press lands; a reading shows it
    menu._delay = 0.5                   # the close itself is prompt
    guard.close()
    assert menu.presses == 2
    assert not guard.state_unknown
    assert menu.open_after_everything_lands() is False


def test_open_does_not_press_while_an_earlier_press_is_unseen():
    clock = _Clock()
    menu = _LatchedMenu(clock, is_open=False, delay=3.0)
    guard = _guard(menu, clock)
    with pytest.raises(MenuStateUnknown):
        guard.open()
    with pytest.raises(MenuStateUnknown):
        guard.open()
    assert menu.presses == 1


class _Reopening(_LatchedMenu):
    """Closes on the press, then comes back by itself."""

    def menu_button(self) -> None:
        super().menu_button()
        self._due.append(self._clock.now + self._delay + 0.5)


def test_a_menu_that_comes_back_after_closing_is_reported_open():
    clock = _Clock()
    menu = _Reopening(clock, is_open=True, delay=0.2)
    guard = _guard(menu, clock)
    with pytest.raises(MenuStillOpen):
        guard.close()
    assert menu.presses == 1
    # Something else reopened it: the guard does not press against that,
    # in the test's finally or in teardown, whatever a reading shows.
    with pytest.raises(MenuStillOpen):
        guard.close()
    with pytest.raises(MenuStillOpen):
        guard.open()
    assert menu.presses == 1
    assert menu.open_after_everything_lands() is True


def test_open_presses_nothing_when_a_menu_is_already_on_show():
    clock = _Clock()
    menu = _LatchedMenu(clock, is_open=True, delay=0.0)
    guard = _guard(menu, clock)
    assert guard.open() is not None
    assert menu.presses == 0
    assert guard.presses == 0


class _PressLandsThenRaises(_LatchedMenu):
    """The PUT reaches the device; the reply does not reach the client."""

    def menu_button(self) -> None:
        super().menu_button()
        raise Ultimate64TimeoutError("timeout after the request was sent")


def test_a_press_that_raises_is_still_counted_and_still_awaited():
    clock = _Clock()
    menu = _PressLandsThenRaises(clock, is_open=False, delay=3.0)
    guard = _guard(menu, clock)
    with pytest.raises(Ultimate64TimeoutError):
        guard.open()
    # Counted: the fixture closes the menu only "if this module pressed".
    assert guard.presses == 1
    # Awaited: None is not read as closed while that press can still land.
    assert guard.state_unknown
    with pytest.raises(MenuStateUnknown):
        guard.close()
    assert menu.presses == 1
    clock.sleep(5.0)                    # the press lands; a reading shows it
    menu._delay = 0.5
    with pytest.raises(Ultimate64TimeoutError):
        guard.close()                   # settled, so one close press goes out
    assert menu.presses == 2
    assert menu.open_after_everything_lands() is False
