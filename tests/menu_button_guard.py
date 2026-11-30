"""Press the Ultimate menu button only on evidence, and say when the state is lost (#606).

``PUT /v1/machine:menu_button`` is a toggle, the firmware has no "close"
verb, and a press is latched until the user-interface task reads it, so it
takes effect some time after the request returns.  A second press sent
before the first one's effect has been seen can therefore undo it.  The
only reading available is ``get_menu_screen()``, and ``None`` from it does
not prove the menu is closed (the route also answers 404 for a menu it
cannot copy).

:class:`MenuButtonGuard` keeps one rule: **a press is sent only when the
last reading shows the state the press should change, and never while an
earlier press's effect is still unobserved.**  When a press's effect is not
seen in time, the guard remembers that the state is unknown and every later
call raises :class:`MenuStateUnknown` -- unless a later reading does show
the awaited state, which settles it.  A close is confirmed by a second
``None`` after a pause; a menu that is back by then was reopened by
something else, so the guard raises :class:`MenuStillOpen` and from then
on refuses every call without pressing.  Nothing here can guarantee the menu is closed; it
guarantees that it is never reported closed on a guess.
"""
from __future__ import annotations

import time
from typing import Any, Callable


class MenuStateUnknown(RuntimeError):
    """A press was sent and its effect never seen: the menu may be OPEN."""


class MenuStillOpen(RuntimeError):
    """A menu screen is on show after a close that had been seen to work."""


class MenuButtonGuard:
    """See the module docstring.

    The default ``transition_wait`` (15 s) and ``confirm_settle`` (1 s)
    are **unmeasured choices**: no device has had the time between a
    ``menu_button`` press and the menu appearing or disappearing measured.
    """

    def __init__(
        self,
        client: Any,
        *,
        transition_wait: float = 15.0,
        confirm_settle: float = 1.0,
        poll: float = 0.1,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._transition_wait = transition_wait
        self._confirm_settle = confirm_settle
        self._poll = poll
        self._sleep = sleep
        self._clock = clock
        #: ``True``/``False``: a press was sent to open/close the menu and
        #: that state has not been read back yet.  ``None``: nothing pending.
        self._awaiting: bool | None = None
        #: Set when a closed menu came back: something else is driving it.
        self._reopened = False
        self.presses = 0

    @property
    def state_unknown(self) -> bool:
        return self._awaiting is not None

    def _wait_for(self, want_open: bool) -> Any:
        deadline = self._clock() + self._transition_wait
        while True:
            screen = self._client.get_menu_screen()
            if (screen is not None) == want_open or self._clock() >= deadline:
                return screen
            self._sleep(self._poll)

    def _press(self, want_open: bool) -> Any:
        self._awaiting = want_open
        self.presses += 1
        self._client.menu_button()
        screen = self._wait_for(want_open)
        if (screen is not None) != want_open:
            raise MenuStateUnknown(
                f"menu_button was pressed to {'open' if want_open else 'close'} "
                f"the Ultimate menu and that was not seen within "
                f"{self._transition_wait} s. State unknown: the menu may be OPEN "
                "at the device. No further press will be sent; check the device."
            )
        self._awaiting = None
        return screen

    def _refuse_if_reopened(self) -> None:
        if self._reopened:
            raise MenuStillOpen(
                "the Ultimate menu came back after it was seen to close, so "
                "something else is driving it. It was OPEN at the device when "
                "last read; this guard sends no further press."
            )

    def _settle_pending(self, screen: Any) -> None:
        if self._awaiting is None:
            return
        if (screen is not None) == self._awaiting:
            self._awaiting = None     # the earlier press has now been seen
            return
        raise MenuStateUnknown(
            "an earlier menu_button press has still not been seen to take "
            "effect. State unknown: the Ultimate menu may be OPEN at the "
            "device. No further press will be sent; check the device."
        )

    def open(self) -> Any:
        """Open the menu from a closed reading; return its screen."""
        self._refuse_if_reopened()
        screen = self._client.get_menu_screen()
        self._settle_pending(screen)
        if screen is not None:
            return screen
        return self._press(True)

    def close(self) -> None:
        """Close the menu if a reading shows it, and confirm it stays closed."""
        self._refuse_if_reopened()
        screen = self._client.get_menu_screen()
        self._settle_pending(screen)
        if screen is None:
            return
        self._press(False)
        self._sleep(self._confirm_settle)
        if self._client.get_menu_screen() is not None:
            self._reopened = True
            raise MenuStillOpen(
                "the Ultimate menu was seen to close and is on show again "
                f"{self._confirm_settle} s later. It is OPEN at the device; "
                "no further press will be sent."
            )
