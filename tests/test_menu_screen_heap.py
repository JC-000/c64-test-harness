"""``get_menu_screen`` / ``get_heap_stats`` against a faked device (#606).

The fakes answer the way upstream GideonZ/1541ultimate does by source
(v3.15 and master 9709c50b2 alike): ``software/api/route_machine.cc`` for the two routes, and
the HTTP server's dispatcher for a route the build does not have (a 404
status line with no body at all, where a route that exists answers through
the API's JSON envelope).  Nothing here has been compared with a device.
"""
from __future__ import annotations

import io
import json
import urllib.error
from unittest.mock import patch

import pytest

from c64_test_harness import (
    HeapStats,
    MenuScreen,
    Ultimate64RouteUnavailableError,
)
from c64_test_harness.backends import ultimate64_client as client_module
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Client,
    Ultimate64Error,
    Ultimate64ProtocolError,
)

_MENU_CLOSED_BODY = b'{\n  "errors" : ["Menu screen unavailable."]\n}'


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def _answer(body: bytes, status: int = 200):
    """A ``urlopen`` stand-in plus the list of requests it was given."""
    seen: list = []

    def _fake(req, timeout=None):
        seen.append(req)
        if status >= 400:
            raise urllib.error.HTTPError(
                url=req.get_full_url(), code=status, msg="err",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(body),
            )
        return _FakeResponse(body, status=status)

    return _fake, seen


def _screen_bytes(rows: dict[int, bytes] | None = None, colour: int = 0x0F) -> bytes:
    """2000 bytes: 25 rows of 40 character cells, then 1000 colour cells."""
    chars = bytearray(1000)
    for row, cells in (rows or {}).items():
        chars[row * 40:row * 40 + len(cells)] = cells
    return bytes(chars) + bytes([colour]) * 1000


# ------------------------------------------------------------------ menu screen
def test_menu_screen_is_a_bodyless_get_and_splits_the_two_planes():
    chars = bytes(range(256)) * 3 + bytes(range(232))      # 1000 distinct-ish
    colours = bytes((i * 7) & 0xFF for i in range(1000))
    fake, seen = _answer(chars + colours)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        screen = c.get_menu_screen()
    assert len(seen) == 1
    assert seen[0].get_method() == "GET"
    assert seen[0].get_full_url() == "http://h/v1/machine:menu_screen"
    assert seen[0].data is None
    assert isinstance(screen, MenuScreen)
    assert screen.chars == chars
    assert screen.colors == colours
    assert screen.raw == chars + colours


def test_menu_screen_rows_decode_in_reading_order():
    """Row 0 is the first 40 bytes; low seven bits are the character."""
    body = _screen_bytes({
        0: b"*** Ultimate ***",
        # bit 7 set = reverse video (or the cursor): same characters.
        2: bytes(b | 0x80 for b in b"Reset"),
        # 0x01 is one of the firmware font's own glyphs below 0x20.
        24: b"\x01last row",
        # A full row: column 39 is the last cell of its own row.
        5: b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcd",
        # 0x7E is the last ASCII cell; 0x7F is not text, with or without bit 7.
        7: b"\x7e\x7f\xff\xfe",
    })
    fake, _ = _answer(body)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        screen = c.get_menu_screen()
    assert len(screen.rows) == 25
    assert all(len(row) == 40 for row in screen.rows)
    assert screen.rows[0] == "*** Ultimate ***" + " " * 24
    assert screen.rows[1] == " " * 40
    assert screen.rows[2] == "Reset" + " " * 35
    assert screen.rows[24] == "�last row" + " " * 31
    assert screen.rows[5] == "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcd"
    assert screen.rows[6] == " " * 40
    assert screen.rows[7] == "~" + chr(0xFFFD) * 2 + "~" + " " * 36
    assert screen.text == "\n".join(screen.rows)
    assert screen.text.splitlines()[2].rstrip() == "Reset"


@pytest.mark.parametrize(
    "chars, colors",
    [(b"", b""), (bytes(1000), bytes(999)), (bytes(1001), bytes(1000))],
)
def test_a_menu_screen_of_the_wrong_size_cannot_be_constructed(chars, colors):
    with pytest.raises(ValueError):
        MenuScreen(chars=chars, colors=colors)


def test_menu_screen_returns_none_when_the_firmware_says_no_menu_screen():
    fake, seen = _answer(_MENU_CLOSED_BODY, status=404)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        assert c.get_menu_screen() is None
    assert len(seen) == 1


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"", id="no-body"),
        pytest.param(b"<html>404</html>", id="not-json"),
        pytest.param(b'["Menu screen unavailable."]', id="json-but-no-envelope"),
    ],
)
def test_menu_screen_on_a_build_without_the_route_raises_the_named_error(body):
    fake, _ = _answer(body, status=404)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(Ultimate64RouteUnavailableError) as info:
            c.get_menu_screen()
    assert info.value.status == 404
    assert info.value.route == "/v1/machine:menu_screen"
    assert "machine:menu_screen" in str(info.value)
    # Catchable as the client's root error, like every other failure.
    assert isinstance(info.value, Ultimate64Error)
    # The one class the client module defines for any missing route.
    assert isinstance(info.value, client_module.Ultimate64RouteUnavailableError)


def test_menu_screen_404_with_another_api_error_is_neither_closed_nor_missing():
    """An enveloped 404 that is not the route's own text is passed through."""
    fake, _ = _answer(b'{"errors": ["Something else."]}', status=404)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(Ultimate64Error) as info:
            c.get_menu_screen()
    assert not isinstance(info.value, Ultimate64RouteUnavailableError)
    assert info.value.status == 404


def test_menu_screen_other_http_errors_are_not_reclassified():
    fake, _ = _answer(b"", status=500)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(Ultimate64Error) as info:
            c.get_menu_screen()
    assert not isinstance(info.value, Ultimate64RouteUnavailableError)
    assert info.value.status == 500


def test_menu_screen_text_under_another_status_is_not_read_as_no_menu():
    """Only the 404 means "no menu screen"; the same text on a 500 is a failure."""
    fake, _ = _answer(_MENU_CLOSED_BODY, status=500)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(Ultimate64Error) as info:
            c.get_menu_screen()
    assert info.value.status == 500


@pytest.mark.parametrize("size", [0, 1000, 1999, 2001])
def test_menu_screen_of_the_wrong_size_is_a_protocol_error(size):
    fake, _ = _answer(b"\x20" * size)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(Ultimate64ProtocolError, match=str(size)):
            c.get_menu_screen()


# ------------------------------------------------------------------------- heap
def test_heap_stats_is_a_bodyless_get_and_reads_the_three_figures():
    body = json.dumps(
        {"free": 1583280, "min_ever_free": 1502864, "total": 2097152, "errors": []}
    ).encode()
    fake, seen = _answer(body)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        heap = c.get_heap_stats()
    assert len(seen) == 1
    assert seen[0].get_method() == "GET"
    assert seen[0].get_full_url() == "http://h/v1/machine:heap"
    assert seen[0].data is None
    assert heap == HeapStats(free=1583280, min_ever_free=1502864, total=2097152)
    assert heap.used == 2097152 - 1583280


@pytest.mark.parametrize(
    "body",
    [pytest.param(b"", id="no-body"), pytest.param(b"Not Found", id="not-json")],
)
def test_heap_stats_on_a_build_without_the_route_raises_the_named_error(body):
    fake, _ = _answer(body, status=404)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(Ultimate64RouteUnavailableError) as info:
            c.get_heap_stats()
    assert info.value.status == 404
    assert info.value.route == "/v1/machine:heap"


def test_heap_stats_enveloped_404_is_not_called_a_missing_route():
    fake, _ = _answer(b'{"errors": ["Something else."]}', status=404)
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(Ultimate64Error) as info:
            c.get_heap_stats()
    assert not isinstance(info.value, Ultimate64RouteUnavailableError)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"free": 1, "min_ever_free": 1, "errors": []}, id="no-total"),
        pytest.param({"free": 1, "total": 2, "errors": []}, id="no-min-ever-free"),
        pytest.param({"min_ever_free": 1, "total": 2, "errors": []}, id="no-free"),
        pytest.param(
            {"free": "1", "min_ever_free": 1, "total": 2, "errors": []}, id="string"
        ),
        pytest.param(
            {"free": True, "min_ever_free": 1, "total": 2, "errors": []}, id="bool"
        ),
        pytest.param([1, 1, 2], id="not-an-object"),
        pytest.param(
            {"free": 1, "min_ever_free": 1, "total": 2, "errors": ["Busy."]},
            id="errors-reported",
        ),
    ],
)
def test_heap_stats_of_the_wrong_shape_is_a_protocol_error(payload):
    fake, _ = _answer(json.dumps(payload).encode())
    c = Ultimate64Client("h")
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(Ultimate64ProtocolError):
            c.get_heap_stats()


# ------------------------------------------------------- /Temp attachment count
def _leak_prone_client() -> Ultimate64Client:
    return Ultimate64Client(
        "h",
        write_mem_query_threshold=128,   # the leak-prone grade
        warn_unlocked=False,
        # Disarmed: an armed client refuses the control POST below without
        # a DeviceLock.  The counter counts either way.
        temp_hygiene=False,
    )


def test_neither_call_is_counted_as_a_temp_attachment():
    heap_body = json.dumps(
        {"free": 3, "min_ever_free": 2, "total": 4, "errors": []}
    ).encode()

    def _uncounted(method, path, *, body=None, content_type=None, query=None):
        if path == "/v1/machine:heap":
            return 200, heap_body
        return 200, _screen_bytes()

    client = _leak_prone_client()
    with patch.object(client, "_request_uncounted", side_effect=_uncounted):
        client.get_menu_screen()
        client.get_heap_stats()
        assert client.pending_temp_attachments == 0
        # Positive control: the counter is live on this client, so the zero
        # above is a reading and not a dead gauge.
        client._request("POST", "/v1/configs", body=b"{}",
                        content_type="application/json")
    assert client.pending_temp_attachments == 1
