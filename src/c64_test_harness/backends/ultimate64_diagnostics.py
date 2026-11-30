"""Types for two read-only firmware routes: the menu screen and the heap (#606).

``GET /v1/machine:menu_screen`` and ``GET /v1/machine:heap`` are called
through :meth:`Ultimate64Client.get_menu_screen` and
:meth:`Ultimate64Client.get_heap_stats`; this module holds what they return
and the parsing.  The error for a build without a route,
:class:`Ultimate64RouteUnavailableError`, is defined with the client's
other errors and re-exported here.

Both routes are in public firmware v3.15: ``menu_screen`` came with
upstream GideonZ/1541ultimate #703 and ``heap`` with #766.  "A build
without the route" therefore means firmware older than that; whether the
C64 Ultimate's 1.1.0 has them is not established.

Everything below is **read from source**, upstream GideonZ/1541ultimate
(identical at v3.15 and at master 9709c50b2 for the code cited).  The live
module ``tests/test_menu_screen_heap_live.py`` has run on one device, an
Ultimate 64 Elite running upstream master 9709c50b2 unmodified (it reports
3.15a), 2026-11-30, n=2 runs under the ``DeviceLock``, every test passed
and none skipped: the heap figures were ordered, and the menu screen
followed the menu button with ``Interface Type`` ``Freeze``.  The cell
encoding, the other reasons for ``None`` and what a build without a route
answers were not compared with a device:

* ``software/api/route_machine.cc`` -- the two routes;
* ``software/userinterface/userinterface.cc``
  (``UserInterface::copy_active_screen_matrix``) and
  ``software/io/c64/screen.cc`` (``Screen_MemMappedCharMatrix``) -- what
  the 2000 bytes are;
* ``software/api/routes.cc`` (``execute_api_v1``) and the HTTP server's
  ``Dispatch`` -- what a build without a route answers.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .ultimate64_client import (
    Ultimate64Error,
    Ultimate64ProtocolError,
    Ultimate64RouteUnavailableError,
)

__all__ = [
    "HeapStats",
    "MENU_SCREEN_HEIGHT",
    "MENU_SCREEN_WIDTH",
    "MenuScreen",
    "Ultimate64RouteUnavailableError",
]

#: ``UserInterface::ACTIVE_SCREEN_MATRIX_WIDTH`` / ``_HEIGHT``.  The route
#: answers 404 for a menu screen of any other size, so these are fixed.
MENU_SCREEN_WIDTH = 40
MENU_SCREEN_HEIGHT = 25
_CELLS = MENU_SCREEN_WIDTH * MENU_SCREEN_HEIGHT

#: The error text ``machine:menu_screen`` puts in its own 404.
_MENU_SCREEN_UNAVAILABLE = "Menu screen unavailable."

#: What a character cell that is not printable ASCII decodes to.
_NOT_TEXT = "�"


@dataclass(frozen=True)
class MenuScreen:
    """The Ultimate menu's 40 by 25 screen, as the firmware holds it.

    ``chars`` and ``colors`` are 1000 bytes each, in reading order (row 0
    first, 40 cells to a row), exactly as received.

    By source a character cell is **not** a VIC screen code.  The menu
    stores the character it was asked to print: its low seven bits when
    printing normally, the character with bit 7 set when printing in
    reverse.  ``0`` is a blank cell, and the cursor is shown by toggling
    bit 7 of the cell it is on.  The firmware prints C strings, so
    ``0x20-0x7E`` is ASCII; values ``0x01-0x1F`` are the menu font's own
    glyphs (borders and the like), which have no text equivalent.

    A colour cell is the foreground colour in the low nibble and the
    background colour in the high nibble.
    """

    chars: bytes
    colors: bytes

    def __post_init__(self) -> None:
        if len(self.chars) != _CELLS or len(self.colors) != _CELLS:
            raise ValueError(
                f"a menu screen is {_CELLS} character cells and {_CELLS} colour "
                f"cells, got {len(self.chars)} and {len(self.colors)}"
            )

    @property
    def raw(self) -> bytes:
        """The 2000 bytes as the device sent them: characters, then colours."""
        return self.chars + self.colors

    @property
    def rows(self) -> tuple[str, ...]:
        """25 strings of 40 characters, bit 7 (reverse or cursor) dropped.

        A blank cell (``0``) reads as a space, ``0x20-0x7E`` as ASCII, and
        anything else as U+FFFD -- so a border glyph can never be mistaken
        for text.  Rows are not stripped: column *n* of the screen is
        index *n* of the string.
        """
        return tuple(
            "".join(
                _decode_cell(b)
                for b in self.chars[r * MENU_SCREEN_WIDTH:(r + 1) * MENU_SCREEN_WIDTH]
            )
            for r in range(MENU_SCREEN_HEIGHT)
        )

    @property
    def text(self) -> str:
        """:attr:`rows` joined with newlines."""
        return "\n".join(self.rows)


@dataclass(frozen=True)
class HeapStats:
    """The firmware's FreeRTOS heap, in bytes.

    ``free`` is the figure to compare before and after a body of work.
    ``min_ever_free`` is the low-water mark since boot; it never recovers,
    so it shows headroom but cannot tell a leak from a transient peak.
    ``total`` is the build's configured heap size, a constant.
    """

    free: int
    min_ever_free: int
    total: int

    @property
    def used(self) -> int:
        """``total - free``."""
        return self.total - self.free


def _decode_cell(value: int) -> str:
    code = value & 0x7F
    if code == 0:
        return " "
    if 0x20 <= code <= 0x7E:
        return chr(code)
    return _NOT_TEXT


def _api_errors(body: str | None) -> list[Any] | None:
    """The ``errors`` list of an API JSON envelope, or ``None`` if *body* is not one."""
    if not body:
        return None
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    errors = payload.get("errors")
    return errors if isinstance(errors, list) else None


def route_unavailable(exc: Ultimate64Error, route: str) -> Ultimate64RouteUnavailableError | None:
    """*exc* as a missing-route error, or ``None`` when it is something else."""
    if exc.status != 404 or _api_errors(exc.body) is not None:
        return None
    return Ultimate64RouteUnavailableError(
        f"GET {route} answered HTTP 404 without the REST API's JSON envelope, "
        "which by source is what a firmware build without this route answers",
        route=route,
        body=exc.body,
    )


def menu_screen_absent(exc: Ultimate64Error) -> bool:
    """Whether *exc* is ``machine:menu_screen``'s own "nothing to return" 404."""
    if exc.status != 404:
        return False
    errors = _api_errors(exc.body)
    return bool(errors) and any(
        isinstance(e, str) and _MENU_SCREEN_UNAVAILABLE in e for e in errors
    )


def parse_menu_screen(data: bytes) -> MenuScreen:
    if len(data) != 2 * _CELLS:
        raise Ultimate64ProtocolError(
            f"machine:menu_screen returned {len(data)} bytes, expected "
            f"{2 * _CELLS} ({_CELLS} character cells then {_CELLS} colour cells)"
        )
    return MenuScreen(chars=bytes(data[:_CELLS]), colors=bytes(data[_CELLS:]))


def parse_heap_stats(payload: Any) -> HeapStats:
    if not isinstance(payload, dict):
        raise Ultimate64ProtocolError(
            f"machine:heap returned {type(payload).__name__}, expected an object"
        )
    if payload.get("errors"):
        raise Ultimate64ProtocolError(
            f"machine:heap: device reported errors {payload['errors']!r}"
        )
    figures = {}
    for key in ("free", "min_ever_free", "total"):
        value = payload.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise Ultimate64ProtocolError(
                f"machine:heap: {key!r} is missing or not an integer in {payload!r}"
            )
        figures[key] = value
    return HeapStats(**figures)
