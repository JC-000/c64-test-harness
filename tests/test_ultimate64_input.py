"""The firmware input route, offline (#605).

``Ultimate64Client`` against a fake device that serves ``/v1/machine:input``
the way upstream master's ``route_input.cc`` reads (state GET, events POST,
press / release / tap / release_all), a CIA1 and SID POT model for the
read-backs, and the lock and ``/Temp`` rules a body-carrying POST obeys on
leak-prone firmware.

No device: HTTP and FTP are faked.  The fake's CIA and POT levels are the
rows measured on a U64E (2026-11-30, n=1 run); the rest of what it models is
source-read.  Device rows come from ``test_input_route_live.py``.
"""
from __future__ import annotations

import json
import pickle
import urllib.parse
import uuid
from unittest.mock import MagicMock, patch

import pytest

import c64_test_harness
from c64_test_harness.backends import ultimate64_input as inp
from c64_test_harness.backends import ultimate64_temp_gc as gc_mod
from c64_test_harness.backends.device_lock import DeviceLock
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Client,
    Ultimate64Error,
    Ultimate64InputMouseUnsupportedError,
    Ultimate64InputUnavailableError,
    Ultimate64ProtocolError,
    Ultimate64RouteUnavailableError,
    Ultimate64TempHygieneError,
)
from fake_temp_ftp import EmptyTempFTP

LEAK_PRONE = {"product": "C64 Ultimate", "firmware_version": "1.1.0"}
POST_SAFE = {"product": "Ultimate 64", "firmware_version": "3.15"}

ROUTE = "/v1/machine:input"


class _Resp:
    def __init__(self, body: bytes = b"", status: int = 200) -> None:
        self._body = body
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def read(self) -> bytes:
        return self._body


class FakeInputDevice:
    """An Ultimate with the input route, CIA1 and the SID POT registers.

    ``log`` is every request as ``(method, path, query, body, content_type,
    paused)``; ``events`` interleaves memory operations with the sleeps the
    code under test takes, in order.
    """

    def __init__(self, info: dict) -> None:
        self.info = info
        self.joy: dict[int, list[str]] = {1: [], 2: []}
        self.keys: list[str] = []
        #: Status every ``machine:input`` request answers with.
        self.input_status = 200
        #: When set, the status the POST answers with instead (the GET keeps
        #: ``input_status``): a build that has the route and a bad POST path.
        self.input_post_status: int | None = None
        #: Body of a refused ``machine:input`` request.  A route that exists
        #: answers through the API's JSON envelope; ``route_absent()`` makes
        #: it the bodiless 404 a build without the route gives.
        self.input_error_body = b'{"errors": ["the device says no"]}'
        #: When set, the body a successful ``machine:input`` answers with.
        self.input_reply: bytes | None = None
        #: ``readmem`` at these addresses answers HTTP 500.
        self.fail_reads: set[int] = set()
        #: ``machine:pause`` pauses the machine and then answers HTTP 500,
        #: like a PUT whose answer was lost after the device applied it.
        self.pause_answer_lost = False
        #: ``machine:reset`` answers HTTP 500.
        self.reset_fails = False
        self.ram = bytearray(0x10000)
        self.ram[0xDC00] = 0x7F   # the KERNAL's idle row select
        self.ram[0xDC02] = 0xFF   # DDRA: outputs
        self.ram[0xDC03] = 0x12   # DDRB: not the default, so a restore shows
        #: The route's virtual mouse (rows measured 2026-12-15): attached
        #: flag, buttons, and one position (x right, y *up*, so POT Y rises
        #: with it) that release_all and detaching keep.
        self.mouse_attached = False
        self.mouse_buttons: list[str] = []
        self.mouse_x = 0
        self.mouse_y = 0
        self.paused = False
        self.settled = False
        self.log: list[tuple] = []
        self.events: list[tuple] = []

    # -- what a test asks ------------------------------------------------
    def input_requests(self) -> list[tuple]:
        return [entry for entry in self.log if entry[1] == ROUTE]

    def posted_events(self) -> list[list[dict]]:
        return [
            json.loads(body)["events"]
            for method, path, _q, body, _ct, _p in self.log
            if path == ROUTE and method == "POST"
        ]

    def route_absent(self) -> None:
        """Answer like a firmware build without the route: 404, no body."""
        self.input_status = 404
        self.input_error_body = b""

    def memory_requests(self) -> list[tuple]:
        return [e for e in self.log if e[1] in ("/v1/machine:readmem", "/v1/machine:writemem")]

    def sleep(self, seconds: float) -> None:
        self.events.append(("sleep", seconds))
        self.settled = True

    # -- the machine -----------------------------------------------------
    def state(self) -> dict:
        return {
            "keyboard": {"inputs": list(self.keys)},
            "joysticks": [
                {"port": 1, "inputs": [n for n in inp.JOYSTICK_INPUTS if n in self.joy[1]]},
                {"port": 2, "inputs": [n for n in inp.JOYSTICK_INPUTS if n in self.joy[2]]},
            ],
            "mouse": {
                "attached": self.mouse_attached,
                "inputs": [n for n in inp.MOUSE_BUTTONS if n in self.mouse_buttons],
                "pending": 0,
            },
            "errors": [],
        }

    def _apply(self, event: dict) -> None:
        kind = event["kind"]
        if kind == "release_all":
            self.joy = {1: [], 2: []}
            self.keys = []
            self.mouse_attached = False
            self.mouse_buttons = []
            return
        if kind == "mouse":
            self.mouse_attached = True
            if "inputs" in event:
                for name in event["inputs"]:
                    if event["transition"] == "press" and name not in self.mouse_buttons:
                        self.mouse_buttons.append(name)
                    elif event["transition"] == "release" and name in self.mouse_buttons:
                        self.mouse_buttons.remove(name)
            elif "move" in event:
                self.mouse_x += event["move"].get("x", 0)
                self.mouse_y -= event["move"].get("y", 0)
            elif "path" in event:
                for dx, dy in event["path"]:
                    self.mouse_x += dx
                    self.mouse_y -= dy
            elif "wheel" in event:
                self.mouse_x -= 16 * event["wheel"].get("horizontal", 0)
                self.mouse_y += 20 * event["wheel"].get("vertical", 0)
            return
        held = self.joy[event["port"]] if kind == "joystick" else self.keys
        for name in event["inputs"]:
            if event["transition"] == "press" and name not in held:
                held.append(name)
            elif event["transition"] == "release" and name in held:
                held.remove(name)
            # a tap is over before the answer is read

    def _lines(self, port: int) -> int:
        value = 0xFF
        lines = list(self.joy[port])
        if port == 1:
            lines += [inp.MOUSE_CIA_LINES[b] for b in self.mouse_buttons]
        for bit, name in enumerate(inp.JOYSTICK_CIA_INPUTS):
            if name in lines:
                value &= ~(1 << bit)
        return value & 0xFF

    def _peek(self, addr: int) -> int:
        ddra, ddrb = self.ram[0xDC02], self.ram[0xDC03]
        if addr == 0xDC00:
            # Inputs show the pins (control port 2); outputs show the latch.
            return self._lines(2) if ddra == 0 else self.ram[0xDC00]
        if addr == 0xDC01:
            # Port B is control port 1 alone only while no keyboard row is
            # driven and its own lines are inputs.
            return self._lines(1) if (ddra == 0 and ddrb == 0) else 0xFF
        if addr in (0xD419, 0xD41A):
            select = self.ram[0xDC00] & 0xC0
            if ddra & 0xC0 != 0xC0 or select not in (0x40, 0x80):
                return 0xAA   # no port selected
            if not self.settled:
                return 0xEE   # sampled before the SID caught up
            port = 1 if select == 0x40 else 2
            if port == 1 and self.mouse_attached:
                return (2 * (self.mouse_x if addr == 0xD419 else self.mouse_y)) & 0x7F
            own, other = ("fire2", "fire3") if addr == 0xD419 else ("fire3", "fire2")
            if own in self.joy[port]:
                return 0x00
            # Measured: the other button alone moves this axis to $80.
            return 0x80 if other in self.joy[port] else 0xFF
        return self.ram[addr]

    # -- REST ------------------------------------------------------------
    def urlopen(self, req, timeout=None):
        method = req.get_method()
        parsed = urllib.parse.urlsplit(req.full_url)
        path = urllib.parse.unquote(parsed.path)
        query = dict(urllib.parse.parse_qsl(parsed.query))
        self.log.append(
            (method, path, query, req.data, req.get_header("Content-type"), self.paused)
        )
        if path == "/v1/info":
            return _Resp(json.dumps(self.info).encode())
        if path == "/v1/configs/User Interface Settings/Temp Auto Cleanup":
            # A post-safe device's firmware cleanup is on (#674); a fake that
            # does not answer is graded leak-prone.
            return _Resp(json.dumps({"User Interface Settings": {
                "Temp Auto Cleanup": {"current": "Enabled", "default": "Enabled"}
            }}).encode())
        if path == "/v1/drives":
            return _Resp(b'{"drives": []}')
        if path == "/v1/machine:pause":
            self.paused = True
            if self.pause_answer_lost:
                return _Resp(b'{"errors": ["lost"]}', status=500)
            return _Resp(b"{}")
        if path == "/v1/machine:reset":
            if self.reset_fails:
                return _Resp(b'{"errors": ["no reset"]}', status=500)
            # By source a reset releases everything the route holds.
            self.joy = {1: [], 2: []}
            self.keys = []
            self.mouse_attached = False
            self.mouse_buttons = []
            return _Resp(b"{}")
        if path == "/v1/machine:resume":
            self.paused = False
            return _Resp(b"{}")
        if path == "/v1/machine:readmem":
            addr, length = int(query["address"], 16), int(query["length"])
            self.events.append(("read", addr, length))
            if addr in self.fail_reads:
                return _Resp(b'{"errors": ["boom"]}', status=500)
            return _Resp(bytes(self._peek(a) for a in range(addr, addr + length)))
        if path == "/v1/machine:writemem":
            addr, data = int(query["address"], 16), bytes.fromhex(query["data"])
            self.events.append(("write", addr, data))
            self.ram[addr:addr + len(data)] = data
            if addr == 0xDC00:
                self.settled = False
            return _Resp(b"{}")
        if path == ROUTE:
            status = self.input_status
            if method == "POST" and self.input_post_status is not None:
                status = self.input_post_status
            if status != 200:
                return _Resp(self.input_error_body, status=status)
            if method == "POST":
                for event in json.loads(req.data)["events"]:
                    self._apply(event)
            if self.input_reply is not None:
                return _Resp(self.input_reply)
            return _Resp(json.dumps(self.state()).encode())
        return _Resp(b"{}")


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    for var in (gc_mod.AUTO_GC_ENV, gc_mod.BUDGET_ENV, gc_mod.REQUIRED_ENV, gc_mod.KEEP_ENV):
        monkeypatch.delenv(var, raising=False)
    EmptyTempFTP.sessions = []
    monkeypatch.setattr(gc_mod, "FTP", EmptyTempFTP)
    gc_mod._reset_temp_ledgers()
    yield
    gc_mod._reset_temp_ledgers()


@pytest.fixture
def host() -> str:
    return f"dev-{uuid.uuid4().hex[:10]}"


@pytest.fixture
def device(monkeypatch: pytest.MonkeyPatch):
    """A post-safe device; tests that need the leak-prone grade set ``info``
    before building a client."""
    dev = FakeInputDevice(dict(POST_SAFE))
    monkeypatch.setattr(inp.time, "sleep", dev.sleep)
    with patch("urllib.request.urlopen", MagicMock(side_effect=dev.urlopen)):
        yield dev


def _client(host: str) -> Ultimate64Client:
    return Ultimate64Client(host, warn_unlocked=False)


# ------------------------------------------------------------------ events
def test_joystick_event_is_the_firmwares_shape():
    assert inp.joystick_event(2, ("up", "fire2"), "press") == {
        "kind": "joystick", "port": 2, "inputs": ["up", "fire2"], "transition": "press",
    }


@pytest.mark.parametrize(
    "port, inputs, transition, match",
    [
        (0, ["up"], "press", "port must be 1 or 2"),
        (3, ["up"], "press", "port must be 1 or 2"),
        (True, ["up"], "press", "port must be 1 or 2"),
        ("1", ["up"], "press", "port must be 1 or 2"),
        (1, [], "press", r"1\.\.7 entries"),
        (1, ["jump"], "press", "'jump' is not a valid joystick input"),
        (1, ["up", "up"], "press", "more than once"),
        (1, "up", "press", "must be a list of names"),
        (1, ["up"], "hold", "transition must be one of"),
        (1, ["a"], "tap", "'a' is not a valid joystick input"),
    ],
)
def test_a_bad_joystick_event_is_refused(port, inputs, transition, match):
    with pytest.raises(ValueError, match=match):
        inp.joystick_event(port, inputs, transition)


def test_keyboard_event_and_the_restore_rule():
    assert inp.keyboard_event(["left_shift", "a"], "press") == {
        "kind": "keyboard", "inputs": ["left_shift", "a"], "transition": "press",
    }
    # RESTORE is the NMI line: tap only, alone or with matrix keys.
    assert inp.keyboard_event(["run_stop", "restore"], "tap")["inputs"] == ["run_stop", "restore"]
    for transition in ("press", "release"):
        with pytest.raises(ValueError, match="'restore' is only valid with transition 'tap'"):
            inp.keyboard_event(["restore"], transition)


@pytest.mark.parametrize(
    "inputs, match",
    [
        ([], r"1\.\.8 entries"),
        (list("abcdefghi"), r"1\.\.8 entries"),
        (["A"], "'A' is not a valid keyboard input"),
        (["fire"], "'fire' is not a valid keyboard input"),
        (["a", "a"], "more than once"),
        ("a", "must be a list of names"),
    ],
)
def test_a_bad_keyboard_event_is_refused(inputs, match):
    with pytest.raises(ValueError, match=match):
        inp.keyboard_event(inputs, "tap")


def test_eight_keys_in_one_event_are_accepted():
    assert len(inp.keyboard_event(list("abcdefgh"), "tap")["inputs"]) == 8


def test_a_batch_holds_one_to_sixty_four_events():
    one = inp.release_all_event()
    assert len(inp.validate_input_events([one] * 64)) == 64
    with pytest.raises(ValueError, match=r"1\.\.64 entries, got 65"):
        inp.validate_input_events([one] * 65)
    with pytest.raises(ValueError, match=r"1\.\.64 entries, got 0"):
        inp.validate_input_events([])
    with pytest.raises(ValueError, match="must be a list"):
        inp.validate_input_events({"kind": "release_all"})


@pytest.mark.parametrize(
    "event, match",
    [
        ("release_all", "each event must be a dict"),
        ({"kind": "paddle"}, "kind must be one of"),
        ({}, "kind must be one of"),
        ({"kind": "mouse"}, "needs exactly one of"),
        ({"kind": "mouse", "move": {"x": 1}, "inputs": ["left"], "transition": "tap"}, "needs exactly one of"),
        ({"kind": "mouse", "inputs": ["left"]}, "needs 'transition'"),
        ({"kind": "mouse", "move": {"x": 1}, "transition": "tap"}, "'transition' is only valid with 'inputs'"),
        ({"kind": "mouse", "move": {"x": 1}, "interval_ms": 20}, "'interval_ms' is only valid with 'path'"),
        ({"kind": "mouse", "move": {"x": 128}}, "move x must be an integer -127..127"),
        ({"kind": "mouse", "move": {}}, "needs x or y"),
        ({"kind": "mouse", "move": {"z": 1}}, "unknown field 'z'"),
        ({"kind": "mouse", "wheel": {"vertical": 0}}, "at least one wheel"),
        ({"kind": "mouse", "path": [[1, 2]], "port": 1}, "unknown field 'port'"),
        ({"kind": "release_all", "port": 1}, "unknown field 'port'"),
        ({"kind": "keyboard", "port": 1, "inputs": ["a"], "transition": "tap"}, "unknown field 'port'"),
        ({"kind": "joystick", "port": 1, "inputs": ["up"], "transition": "tap", "ms": 5}, "unknown field 'ms'"),
        ({"kind": "joystick", "inputs": ["up"], "transition": "tap"}, "needs 'port'"),
        ({"kind": "joystick", "port": 1, "transition": "tap"}, "needs 'inputs'"),
        ({"kind": "keyboard", "inputs": ["a"]}, "needs 'transition'"),
        ({"kind": "joystick", "port": 1, "inputs": ["jump"], "transition": "tap"}, "'jump' is not a valid"),
    ],
)
def test_a_bad_event_in_a_batch_is_refused_and_named_by_index(event, match):
    good = inp.joystick_event(1, ["up"], "press")
    with pytest.raises(ValueError, match=match) as excinfo:
        inp.validate_input_events([good, event])
    assert str(excinfo.value).startswith("events[1]: ")


def test_the_body_must_be_under_the_limit(monkeypatch):
    events = [inp.joystick_event(1, ["up"], "press")]
    size = len(inp.encode_input_events(events))
    monkeypatch.setattr(inp, "INPUT_MAX_BODY_BYTES", size + 1)
    assert len(inp.encode_input_events(events)) == size
    monkeypatch.setattr(inp, "INPUT_MAX_BODY_BYTES", size)
    with pytest.raises(ValueError, match=f"encodes to {size} bytes"):
        inp.encode_input_events(events)


def test_a_legal_count_of_events_can_still_be_too_large_a_body():
    """64 events of eight long key names pass every per-event rule and do not
    fit the real limit."""
    keys = ["cursor_left_right", "cursor_up_down", "right_shift", "left_shift",
            "semicolon", "commodore", "arrow_left", "clr_home"]
    events = [inp.keyboard_event(keys, "tap")] * 64
    assert len(inp.validate_input_events(events)) == 64
    with pytest.raises(ValueError, match="under 4096 bytes"):
        inp.encode_input_events(events)


# ------------------------------------------------------------- the client
def test_get_input_state_is_a_bodyless_get(device, host):
    device.joy[2] = ["fire"]
    state = _client(host).get_input_state()
    assert state == device.state()
    method, path, query, body, _ct, _p = device.input_requests()[0]
    assert (method, path, query, body) == ("GET", ROUTE, {}, None)
    assert inp.joystick_inputs_held(state, 2) == ("fire",)
    assert inp.joystick_inputs_held(state, 1) == ()


def test_send_input_events_posts_the_batch_as_json_and_returns_the_state(device, host):
    events = [
        inp.joystick_event(1, ["up", "fire"], "press"),
        inp.keyboard_event(["left_shift", "a"], "press"),
        inp.joystick_event(1, ["up"], "release"),
    ]
    state = _client(host).send_input_events(events)
    method, path, query, body, content_type, _p = device.input_requests()[0]
    assert (method, path, query) == ("POST", ROUTE, {})
    assert content_type == "application/json"
    assert json.loads(body) == {"events": events}
    assert inp.joystick_inputs_held(state, 1) == ("fire",)
    assert state["keyboard"]["inputs"] == ["left_shift", "a"]


@pytest.mark.parametrize(
    "call, expected",
    [
        (lambda c: c.joystick_press(1, "up", "fire2"),
         {"kind": "joystick", "port": 1, "inputs": ["up", "fire2"], "transition": "press"}),
        (lambda c: c.joystick_release(2, "left"),
         {"kind": "joystick", "port": 2, "inputs": ["left"], "transition": "release"}),
        (lambda c: c.joystick_tap(2, "fire"),
         {"kind": "joystick", "port": 2, "inputs": ["fire"], "transition": "tap"}),
        (lambda c: c.keyboard_press("left_shift", "a"),
         {"kind": "keyboard", "inputs": ["left_shift", "a"], "transition": "press"}),
        (lambda c: c.keyboard_release("a"),
         {"kind": "keyboard", "inputs": ["a"], "transition": "release"}),
        (lambda c: c.keyboard_tap("run_stop", "restore"),
         {"kind": "keyboard", "inputs": ["run_stop", "restore"], "transition": "tap"}),
        (lambda c: c.input_release_all(), {"kind": "release_all"}),
    ],
)
def test_each_convenience_call_sends_its_one_event(device, host, call, expected):
    state = call(_client(host))
    assert device.posted_events() == [[expected]]
    assert state == device.state()


def test_press_holds_until_release_and_release_all_empties(device, host):
    c = _client(host)
    c.joystick_press(1, "up")
    assert inp.joystick_inputs_held(c.joystick_press(2, "fire"), 1) == ("up",)
    assert inp.joystick_inputs_held(c.get_input_state(), 2) == ("fire",)
    state = c.input_release_all()
    assert inp.joystick_inputs_held(state, 1) == inp.joystick_inputs_held(state, 2) == ()


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.joystick_press(3, "up"),
        lambda c: c.joystick_tap(1, "jump"),
        lambda c: c.joystick_press(1),
        lambda c: c.keyboard_press("restore"),
        lambda c: c.send_input_events([]),
        lambda c: c.send_input_events([{"kind": "mouse", "inputs": ["fire"], "transition": "tap"}]),
        lambda c: c.mouse_move(),
        lambda c: c.mouse_move(200, 0),
        lambda c: c.mouse_move(True, 0),
        lambda c: c.mouse_wheel(65),
        lambda c: c.mouse_path([[1, 2, 3]]),
        lambda c: c.mouse_path([[1, 2]], interval_ms=19),
    ],
)
def test_an_invalid_call_sends_nothing(device, host, call):
    c = _client(host)
    with pytest.raises(ValueError):
        call(c)
    assert device.input_requests() == []


_CALLS = [
    lambda c: c.get_input_state(),
    lambda c: c.joystick_press(1, "up"),
]


@pytest.mark.parametrize("call", _CALLS)
def test_a_build_without_the_route_raises_route_unavailable(device, host, call):
    """404 with no API envelope: the build has no such route."""
    device.route_absent()
    with pytest.raises(Ultimate64RouteUnavailableError, match="machine:input") as excinfo:
        call(_client(host))
    assert excinfo.value.route == ROUTE
    assert excinfo.value.status == 404
    assert not isinstance(excinfo.value, Ultimate64InputUnavailableError)
    # The device's own answer stays attached as the cause.
    assert type(excinfo.value.__cause__) is Ultimate64Error
    assert excinfo.value.__cause__.status == 404


@pytest.mark.parametrize("body", [b"{}", b'{"error": "nope"}', b'{"errors": "nope"}', b"[]"])
def test_a_404_whose_json_is_not_the_api_envelope_is_a_missing_route(device, host, body):
    """The envelope is a JSON object carrying an ``errors`` *list*.  Other
    JSON did not come through the API's response wrapper, so it is read the
    same as no body: the build has no such route."""
    device.input_status = 404
    device.input_error_body = body
    with pytest.raises(Ultimate64RouteUnavailableError) as excinfo:
        _client(host).get_input_state()
    assert excinfo.value.route == ROUTE


@pytest.mark.parametrize("call", _CALLS)
def test_hardware_without_the_block_raises_input_unavailable(device, host, call):
    """501: the route is there and the hardware cannot do it.  Not a missing route."""
    device.input_status = 501
    with pytest.raises(Ultimate64InputUnavailableError, match="hardware lacks") as excinfo:
        call(_client(host))
    assert excinfo.value.status == 501
    assert "the device says no" in excinfo.value.body
    assert not isinstance(excinfo.value, Ultimate64RouteUnavailableError)
    assert isinstance(excinfo.value, Ultimate64Error)


@pytest.mark.parametrize("call", _CALLS)
def test_a_404_from_a_route_that_exists_is_not_a_missing_route(device, host, call):
    """A 404 carrying the API's ``errors`` envelope came from a route handler."""
    device.input_status = 404
    c = _client(host)
    with pytest.raises(Ultimate64Error) as excinfo:
        call(c)
    assert type(excinfo.value) is Ultimate64Error
    assert excinfo.value.status == 404
    # No second request to find out: the envelope already said so.
    assert len(device.input_requests()) == 1


def test_a_bodiless_404_on_the_post_is_checked_with_one_get(device, host):
    """A POST 404 without an envelope has two readings (#107); the bodyless
    GET settles it.  Here the GET is a bodiless 404 too: no route."""
    device.route_absent()
    with pytest.raises(Ultimate64RouteUnavailableError):
        _client(host).joystick_press(1, "up")
    assert [e[0] for e in device.input_requests()] == ["POST", "GET"]


def test_a_degraded_post_path_is_not_called_a_missing_route(device, host):
    """The POST answers a bodiless 404 and the GET answers the state: the
    route exists, so the POST's own error is raised."""
    device.input_post_status = 404
    device.input_error_body = b""
    with pytest.raises(Ultimate64Error) as excinfo:
        _client(host).joystick_press(1, "up")
    assert type(excinfo.value) is Ultimate64Error
    assert excinfo.value.status == 404
    assert "POST" in str(excinfo.value)
    assert [e[0] for e in device.input_requests()] == ["POST", "GET"]


def test_a_failed_check_leaves_the_posts_own_error(device, host):
    """The GET check itself fails with something else: nothing is learned,
    and a missing route is not claimed."""
    device.input_post_status = 404
    device.input_status = 500
    device.input_error_body = b""
    with pytest.raises(Ultimate64Error) as excinfo:
        _client(host).joystick_press(1, "up")
    assert type(excinfo.value) is Ultimate64Error
    assert (excinfo.value.status, "POST" in str(excinfo.value)) == (404, True)


def test_both_errors_survive_pickling(device, host):
    device.input_status = 501
    with pytest.raises(Ultimate64InputUnavailableError) as hardware:
        _client(host).get_input_state()
    device.route_absent()
    with pytest.raises(Ultimate64RouteUnavailableError) as firmware:
        _client(host).get_input_state()
    for original in (hardware.value, firmware.value):
        copy = pickle.loads(pickle.dumps(original))
        assert type(copy) is type(original)
        assert (str(copy), copy.status, copy.body) == (str(original), original.status, original.body)
    assert pickle.loads(pickle.dumps(firmware.value)).route == ROUTE


@pytest.mark.parametrize("status", [400, 429, 500])
def test_other_refusals_stay_plain_errors_with_the_devices_message(device, host, status):
    device.input_status = status
    with pytest.raises(Ultimate64Error) as excinfo:
        _client(host).joystick_press(1, "up")
    assert not isinstance(excinfo.value, Ultimate64InputUnavailableError)
    assert excinfo.value.status == status
    assert "the device says no" in excinfo.value.body


#: What a build of the upstream v3.15a tag source answered a mouse event with
#: (measured 2026-12-16 (UTC) on an Ultimate 64 Elite): HTTP 400 and this message.
_NO_MOUSE_400 = json.dumps(
    {"errors": ["events[%d]: `kind` must be one of `keyboard`, `joystick`, or `release_all`."]}
)


def _no_mouse(device, index: int = 0) -> None:
    device.input_status = 400
    device.input_error_body = (_NO_MOUSE_400 % index).encode()


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.mouse_press("left"),
        lambda c: c.mouse_move(3, 4),
        lambda c: c.mouse_wheel(1),
        lambda c: c.send_input_events([inp.mouse_buttons_event(["left"], "tap")]),
    ],
)
def test_a_mouse_batch_refused_for_its_kind_raises_the_named_error(device, host, call):
    _no_mouse(device)
    with pytest.raises(Ultimate64InputMouseUnsupportedError) as excinfo:
        call(_client(host))
    assert isinstance(excinfo.value, Ultimate64Error)
    assert excinfo.value.status == 400
    assert "must be one of" in excinfo.value.body
    assert len(device.input_requests()) == 1  # no extra request


def test_a_mixed_batch_with_a_mouse_event_raises_the_named_error(device, host):
    _no_mouse(device, index=1)
    batch = [inp.joystick_event(1, ("up",), "press"), inp.mouse_move_event(1, 1)]
    with pytest.raises(Ultimate64InputMouseUnsupportedError):
        _client(host).send_input_events(batch)


def test_a_mouse_batch_400_with_another_message_stays_plain(device, host):
    device.input_status = 400
    device.input_error_body = b'{"errors": ["events[0]: `move.x` must be an integer."]}'
    with pytest.raises(Ultimate64Error) as excinfo:
        _client(host).mouse_move(1, 1)
    assert type(excinfo.value) is Ultimate64Error
    assert excinfo.value.status == 400


def test_a_refusal_that_lists_mouse_among_the_kinds_stays_plain(device, host):
    """A firmware that has mouse and still refuses the kind (say, a bad
    spelling) is not a firmware without mouse events."""
    device.input_status = 400
    device.input_error_body = (
        b'{"errors": ["events[0]: `kind` must be one of `keyboard`, `joystick`, '
        b'`mouse`, or `release_all`."]}'
    )
    with pytest.raises(Ultimate64Error) as excinfo:
        _client(host).mouse_move(1, 1)
    assert type(excinfo.value) is Ultimate64Error


def test_a_kind_refusal_pointing_at_a_non_mouse_event_stays_plain(device, host):
    _no_mouse(device, index=0)
    batch = [inp.joystick_event(1, ("up",), "press"), inp.mouse_move_event(1, 1)]
    with pytest.raises(Ultimate64Error) as excinfo:
        _client(host).send_input_events(batch)
    assert type(excinfo.value) is Ultimate64Error


def test_a_transition_refusal_on_a_mouse_batch_stays_plain(device, host):
    """Master's wording for a bad transition names no ``mouse`` either; only
    the ``kind`` token tells it from a refused kind."""
    device.input_status = 400
    device.input_error_body = (
        b'{"errors": ["events[0]: `transition` must be one of `press`, `release`, or `tap`."]}'
    )
    with pytest.raises(Ultimate64Error) as excinfo:
        _client(host).mouse_tap("left")
    assert type(excinfo.value) is Ultimate64Error


@pytest.mark.parametrize("status", [429, 500])
def test_a_non_400_with_the_refusal_body_stays_plain(device, host, status):
    _no_mouse(device)
    device.input_status = status
    with pytest.raises(Ultimate64Error) as excinfo:
        _client(host).mouse_move(1, 1)
    assert type(excinfo.value) is Ultimate64Error


@pytest.mark.parametrize(
    "body",
    [
        b'{"errors": "`kind` must be one of `keyboard`, `joystick`, or `release_all`."}',
        b'{"error": "`kind` must be one of `keyboard`, `joystick`, or `release_all`."}',
        b"not json",
    ],
)
def test_a_400_without_an_errors_list_stays_plain(device, host, body):
    device.input_status = 400
    device.input_error_body = body
    with pytest.raises(Ultimate64Error) as excinfo:
        _client(host).mouse_move(1, 1)
    assert type(excinfo.value) is Ultimate64Error


def test_a_keyboard_batch_400_is_unaffected(device, host):
    # No ``events[N]`` index, so only the batch's own kinds can tell it apart.
    device.input_status = 400
    device.input_error_body = (
        b'{"errors": ["`kind` must be one of `keyboard`, `joystick`, or `release_all`."]}'
    )
    with pytest.raises(Ultimate64Error) as excinfo:
        _client(host).keyboard_press("a")
    assert type(excinfo.value) is Ultimate64Error
    assert excinfo.value.status == 400


@pytest.mark.parametrize(
    "reply",
    [
        b"[]",
        b"",
        b'{"joysticks": [{"port": 1, "inputs": []}, {"port": 2, "inputs": []}]}',
        b'{"keyboard": {"inputs": []}}',
        b'{"keyboard": {"inputs": []}, "joysticks": [{"port": 1, "inputs": []}]}',
        b'{"keyboard": {"inputs": []}, "joysticks": [{"port": 1, "inputs": []}, {"port": 2}]}',
    ],
)
def test_an_answer_of_another_shape_is_a_protocol_error(device, host, reply):
    device.input_reply = reply
    with pytest.raises(Ultimate64ProtocolError, match="machine:input"):
        _client(host).get_input_state()


def test_a_state_without_mouse_is_accepted(device, host):
    """The route's first form had no mouse; its state must still parse."""
    device.input_reply = (
        b'{"keyboard": {"inputs": []}, "joysticks": '
        b'[{"port": 1, "inputs": ["up"]}, {"port": 2, "inputs": []}], "errors": []}'
    )
    assert inp.joystick_inputs_held(_client(host).get_input_state(), 1) == ("up",)


# ------------------------------------------------- lock and /Temp accounting
def test_an_unlocked_post_is_refused_on_leak_prone_firmware(device, host):
    device.info = dict(LEAK_PRONE)
    c = _client(host)
    with pytest.raises(Ultimate64TempHygieneError, match="DeviceLock"):
        c.joystick_press(1, "up")
    assert device.input_requests() == []
    assert EmptyTempFTP.sessions == []


def test_the_state_get_needs_no_lock_and_costs_nothing(device, host):
    device.info = dict(LEAK_PRONE)
    c = _client(host)
    c.get_input_state()
    assert [e[0] for e in device.input_requests()] == ["GET"]
    assert c.pending_temp_attachments == 0
    assert EmptyTempFTP.sessions == []


def test_a_locked_post_is_swept_for_and_counted_on_leak_prone_firmware(device, host, tmp_path):
    device.info = dict(LEAK_PRONE)
    lock = DeviceLock(host, lock_dir=tmp_path, heartbeat_interval=None)
    assert lock.acquire(timeout=1.0)
    try:
        c = _client(host)
        c.joystick_press(1, "up")
        # The handover sweep ran before the POST, and the POST is pending.
        assert len(EmptyTempFTP.sessions) == 1
        assert c.pending_temp_attachments == 1
        c.input_release_all()
        # Budget 1: the second POST swept first.
        assert len(EmptyTempFTP.sessions) == 2
        assert [e[0] for e in device.input_requests()] == ["POST", "POST"]
    finally:
        lock.release()


def test_a_post_safe_device_takes_the_post_unlocked_with_no_sweep(device, host):
    c = _client(host)
    c.joystick_press(1, "up")
    assert len(device.input_requests()) == 1
    assert EmptyTempFTP.sessions == []


# ---------------------------------------------------- what the C64 sees: CIA
@pytest.mark.parametrize(
    "value, held",
    [
        (0xFF, ()),
        (0xFE, ("up",)),
        (0xEF, ("fire",)),
        (0xE0, ("up", "down", "left", "right", "fire")),
        (0x1F, ()),          # bits 5-7 are not joystick lines
        (0x15, ("down", "right")),
    ],
)
def test_decode_cia_joystick_is_active_low_on_bits_0_to_4(value, held):
    assert inp.decode_cia_joystick(value) == held


@pytest.mark.parametrize("value", [-1, 256, True, "255", None])
def test_decode_cia_joystick_refuses_a_non_byte(value):
    with pytest.raises(ValueError, match="0..255"):
        inp.decode_cia_joystick(value)


def test_read_joystick_cia_shows_what_the_route_holds(device, host):
    c = _client(host)
    c.joystick_press(1, "up", "fire")
    c.joystick_press(2, "left", "fire2")
    read = inp.read_joystick_cia(c)
    assert read.held(1) == ("up", "fire")
    assert read.held(2) == ("left",)          # fire2 is a POT line, not CIA
    assert (read.port_a, read.port_b) == (0xFB, 0xEE)
    with pytest.raises(ValueError, match="port must be 1 or 2"):
        read.held(3)


def test_read_joystick_cia_pauses_turns_the_ports_to_inputs_and_puts_them_back(device, host):
    c = _client(host)
    c.joystick_press(1, "down")
    inp.read_joystick_cia(c)
    assert device.events == [
        ("read", 0xDC02, 2),
        ("write", 0xDC02, b"\x00\x00"),
        ("read", 0xDC00, 2),
        ("write", 0xDC02, b"\xFF\x12"),
    ]
    assert bytes(device.ram[0xDC02:0xDC04]) == b"\xFF\x12"
    paths = [e[1] for e in device.log]
    first, last = paths.index("/v1/machine:pause"), paths.index("/v1/machine:resume")
    memory = device.memory_requests()
    assert all(entry[5] for entry in memory), "a memory request ran while the machine was running"
    assert first < paths.index("/v1/machine:readmem") and last == len(paths) - 1
    assert not device.paused
    # One- and two-byte writes: query-string PUTs, never a body.
    assert all(e[0] == "PUT" and e[3] is None for e in memory if e[1].endswith("writemem"))


def test_read_joystick_cia_restores_and_resumes_when_the_read_fails(device, host):
    c = _client(host)
    device.fail_reads = {0xDC00}
    with pytest.raises(Ultimate64Error):
        inp.read_joystick_cia(c)
    assert bytes(device.ram[0xDC02:0xDC04]) == b"\xFF\x12"
    assert not device.paused
    assert [e[1] for e in device.log][-1] == "/v1/machine:resume"


def test_read_joystick_cia_resumes_when_the_first_read_fails(device, host):
    c = _client(host)
    device.fail_reads = {0xDC02}
    with pytest.raises(Ultimate64Error):
        inp.read_joystick_cia(c)
    assert not device.paused
    assert not [e for e in device.events if e[0] == "write"]


@pytest.mark.parametrize("read", [
    lambda c: inp.read_joystick_cia(c),
    lambda c: inp.read_joystick_pots(c, settle=0),
])
def test_a_pause_that_fails_after_taking_effect_is_still_resumed(device, host, read):
    c = _client(host)
    device.pause_answer_lost = True
    with pytest.raises(Ultimate64Error):
        read(c)
    assert not device.paused
    assert device.memory_requests() == []


def test_pause_false_leaves_the_callers_pause_alone(device, host):
    c = _client(host)
    c.joystick_press(2, "right")
    c.pause()
    assert inp.read_joystick_cia(c, pause=False).held(2) == ("right",)
    assert inp.read_joystick_pots(c, settle=0, pause=False)[2] == (0xFF, 0xFF)
    paths = [e[1] for e in device.log]
    assert paths.count("/v1/machine:pause") == 1
    assert "/v1/machine:resume" not in paths
    assert device.paused


# --------------------------------------------------- what the C64 sees: POTs
def test_read_joystick_pots_selects_each_port_and_reads_the_sid(device, host):
    c = _client(host)
    c.joystick_press(1, "fire2")
    c.joystick_press(2, "fire3")
    pots = inp.read_joystick_pots(c, settle=0.25)
    assert pots == {1: (0x00, 0x80), 2: (0x80, 0x00)}
    assert inp.decode_pot_buttons(pots[1]) == ("fire2",)
    assert inp.decode_pot_buttons(pots[2]) == ("fire3",)
    assert device.events == [
        ("read", 0xDC02, 1),
        ("read", 0xDC00, 1),
        ("write", 0xDC02, b"\xC0"),
        ("write", 0xDC00, b"\x40"),
        ("sleep", 0.25),
        ("read", 0xD419, 2),
        ("write", 0xDC00, b"\x80"),
        ("sleep", 0.25),
        ("read", 0xD419, 2),
        ("write", 0xDC00, b"\x7F"),
        ("write", 0xDC02, b"\xFF"),
    ]
    assert (device.ram[0xDC00], device.ram[0xDC02]) == (0x7F, 0xFF)
    assert all(entry[5] for entry in device.memory_requests())
    assert not device.paused
    assert [e[1] for e in device.log][-1] == "/v1/machine:resume"


def test_read_joystick_pots_restores_and_resumes_when_a_read_fails(device, host):
    c = _client(host)
    device.fail_reads = {0xD419}
    with pytest.raises(Ultimate64Error):
        inp.read_joystick_pots(c, settle=0)
    assert (device.ram[0xDC00], device.ram[0xDC02]) == (0x7F, 0xFF)
    assert not device.paused


@pytest.mark.parametrize("settle", [-0.1, True, "0.1", None])
def test_read_joystick_pots_refuses_a_bad_settle_before_touching_the_device(device, host, settle):
    c = _client(host)
    before = len(device.log)
    with pytest.raises(ValueError, match="settle"):
        inp.read_joystick_pots(c, settle=settle)
    assert len(device.log) == before


@pytest.mark.parametrize(
    "pots, held",
    [
        ((0xFF, 0xFF), ()),
        ((0x00, 0x80), ("fire2",)),
        ((0x80, 0x00), ("fire3",)),
        ((0x00, 0x00), ("fire2", "fire3")),
        ((0x7F, 0x80), ("fire2",)),
    ],
)
def test_decode_pot_buttons_reads_bit_7_clear_as_held(pots, held):
    assert inp.decode_pot_buttons(pots) == held


@pytest.mark.parametrize("pots", [(0x00,), (0, 0, 0), (256, 0), (True, 0), "ab", b"ab", 5, None])
def test_decode_pot_buttons_refuses_anything_but_a_pair_of_bytes(pots):
    with pytest.raises(ValueError, match="potx, poty"):
        inp.decode_pot_buttons(pots)


# ------------------------------------------------------------ input_session
def test_input_session_releases_on_entry_and_on_exit(device, host):
    c = _client(host)
    c.joystick_press(1, "left")            # left behind by an earlier caller
    with inp.input_session(c) as inside:
        assert inside is c
        assert inp.joystick_inputs_held(c.get_input_state(), 1) == ()
        c.joystick_press(2, "fire")
        c.keyboard_press("left_shift")
    assert device.posted_events()[1] == [{"kind": "release_all"}]
    assert device.posted_events()[-1] == [{"kind": "release_all"}]
    assert device.state()["joysticks"][1]["inputs"] == []
    assert device.state()["keyboard"]["inputs"] == []


def test_input_session_releases_when_the_block_raises(device, host):
    c = _client(host)
    with pytest.raises(RuntimeError, match="the test body failed"):
        with inp.input_session(c):
            c.joystick_press(2, "fire")
            raise RuntimeError("the test body failed")
    assert device.posted_events()[-1] == [{"kind": "release_all"}]
    assert device.state()["joysticks"][1]["inputs"] == []


def test_input_session_raises_a_failed_exit_release(device, host):
    """A swallowed release would leave the press held for the next lane."""
    c = _client(host)
    with pytest.raises(Ultimate64Error, match="HTTP 500"):
        with inp.input_session(c):
            c.joystick_press(2, "fire")
            device.input_status = 500
    assert device.joy[2] == ["fire"]      # the fake did not release: the error is true


def test_input_session_raises_the_release_failure_over_the_blocks_exception(device, host):
    c = _client(host)
    with pytest.raises(Ultimate64Error, match="HTTP 500") as excinfo:
        with inp.input_session(c):
            c.joystick_press(2, "fire")
            device.input_status = 500
            raise RuntimeError("the test body failed")
    assert isinstance(excinfo.value.__context__, RuntimeError)
    assert "the test body failed" in str(excinfo.value.__context__)


# ---------------------------------------------- input_release_all_or_reset
class _RefusingFTP(EmptyTempFTP):
    """FTP that will not come up, so every ``/Temp`` sweep fails."""

    def connect(self, host, port=21, timeout=None):
        EmptyTempFTP.sessions.append(host)
        raise ConnectionRefusedError(61, "Connection refused")


@pytest.fixture
def locked(host, tmp_path):
    """This process holds the device's ``DeviceLock``."""
    lock = DeviceLock(host, lock_dir=tmp_path, heartbeat_interval=None)
    assert lock.acquire(timeout=1.0)
    try:
        yield lock
    finally:
        lock.release()


def _resets(device) -> list[tuple]:
    return [e for e in device.log if e[1] == "/v1/machine:reset"]


def test_release_or_reset_releases_when_it_can(device, host, locked):
    c = _client(host)
    c.joystick_press(1, "up")
    assert inp.input_release_all_or_reset(c) == "released"
    assert device.joy[1] == []
    assert _resets(device) == []


def test_release_or_reset_resets_when_the_device_refuses_the_release(device, host, locked):
    c = _client(host)
    c.joystick_press(1, "up")
    device.input_status = 500
    assert inp.input_release_all_or_reset(c) == "reset"
    assert device.joy[1] == []
    method, path, _q, body, _ct, _p = device.log[-1]
    assert (method, path, body) == ("PUT", "/v1/machine:reset", None)


def test_release_or_reset_resets_when_the_lock_holders_sweep_fails(
    device, host, locked, monkeypatch
):
    """Leak-prone, lock held, FTP down: the hygiene refuses the release POST
    before it is sent.  It is this process's turn, so the bodyless reset goes."""
    device.info = dict(LEAK_PRONE)
    device.joy[2] = ["fire"]              # left by an earlier process
    monkeypatch.setattr(gc_mod, "FTP", _RefusingFTP)
    c = _client(host)
    with pytest.raises(Ultimate64TempHygieneError):
        c.input_release_all()             # the control: the release is refused
    assert inp.input_release_all_or_reset(c) == "reset"
    assert device.input_requests() == []
    assert len(_resets(device)) == 1
    assert device.joy[2] == []


def test_release_or_reset_never_resets_a_device_this_process_does_not_hold(device, host):
    """Leak-prone and unlocked: the refusal means it is not this process's
    turn, and a reset would end another lane's program.  Nothing is sent."""
    device.info = dict(LEAK_PRONE)
    device.joy[2] = ["fire"]
    c = _client(host)
    with pytest.raises(Ultimate64TempHygieneError, match="DeviceLock"):
        inp.input_release_all_or_reset(c)
    assert device.input_requests() == []
    assert _resets(device) == []
    assert device.joy[2] == ["fire"]


def test_release_or_reset_does_not_reset_unlocked_on_a_post_safe_device_either(device, host):
    c = _client(host)
    c.joystick_press(1, "up")
    device.input_status = 500
    with pytest.raises(Ultimate64Error, match="HTTP 500"):
        inp.input_release_all_or_reset(c)
    assert _resets(device) == []


def test_release_or_reset_does_not_reset_after_a_release_that_was_answered(device, host, locked):
    """An answer of the wrong shape is still an answer: the release was
    applied, so ending the running program would buy nothing."""
    c = _client(host)
    c.joystick_press(1, "up")
    device.input_reply = b"[]"
    with pytest.raises(Ultimate64ProtocolError):
        inp.input_release_all_or_reset(c)
    assert device.joy[1] == []            # the fake applied the release
    assert _resets(device) == []


def test_release_or_reset_raises_the_reset_failure_with_the_release_failure_behind_it(
    device, host, locked
):
    c = _client(host)
    device.input_status = 500
    device.reset_fails = True
    with pytest.raises(Ultimate64Error, match="machine:reset") as excinfo:
        inp.input_release_all_or_reset(c)
    assert "machine:input" in str(excinfo.value.__context__)
    assert not excinfo.value.__suppress_context__


@pytest.mark.parametrize("absent", ["firmware", "hardware"])
def test_release_or_reset_does_not_reset_a_device_without_the_route(device, host, locked, absent):
    """Nothing can be held through a route the device does not have."""
    if absent == "firmware":
        device.route_absent()
        expected = Ultimate64RouteUnavailableError
    else:
        device.input_status = 501
        expected = Ultimate64InputUnavailableError
    with pytest.raises(expected):
        inp.input_release_all_or_reset(_client(host))
    assert _resets(device) == []


def test_release_or_reset_resets_on_a_404_from_a_route_that_exists(device, host, locked):
    """An enveloped 404 is a refusal by a route that is there, so a hold can
    remain: the lock holder's reset goes."""
    c = _client(host)
    c.joystick_press(1, "up")
    device.input_status = 404
    assert inp.input_release_all_or_reset(c) == "reset"
    assert len(_resets(device)) == 1


def test_input_session_on_a_device_without_the_route_raises_on_entry(device, host):
    device.route_absent()
    ran = []
    with pytest.raises(Ultimate64RouteUnavailableError):
        with inp.input_session(_client(host)):
            ran.append(True)
    assert ran == []


# ------------------------------------------------------------------ exports
def test_the_package_root_exports_the_same_objects():
    assert c64_test_harness.Ultimate64InputUnavailableError is Ultimate64InputUnavailableError
    assert c64_test_harness.read_joystick_cia is inp.read_joystick_cia
    assert c64_test_harness.read_joystick_pots is inp.read_joystick_pots
    assert c64_test_harness.JoystickCiaRead is inp.JoystickCiaRead
    assert c64_test_harness.input_session is inp.input_session
    for name in ("Ultimate64InputUnavailableError", "read_joystick_cia",
                 "read_joystick_pots", "JoystickCiaRead", "input_session"):
        assert name in c64_test_harness.__all__


# ------------------------------------------------------------------- mouse
def test_mouse_events_are_the_firmwares_shape():
    assert inp.mouse_buttons_event(["left", "middle"], "press") == {
        "kind": "mouse", "inputs": ["left", "middle"], "transition": "press",
    }
    # Only the axes given are sent: a firmware that sees an axis acts on it.
    assert inp.mouse_move_event(x=-3) == {"kind": "mouse", "move": {"x": -3}}
    assert inp.mouse_move_event(0, 127) == {"kind": "mouse", "move": {"x": 0, "y": 127}}
    assert inp.mouse_wheel_event(vertical=-64) == {"kind": "mouse", "wheel": {"vertical": -64}}
    assert inp.mouse_path_event([(1, 2), [-127, 127]], 1000) == {
        "kind": "mouse", "path": [[1, 2], [-127, 127]], "interval_ms": 1000,
    }
    assert "interval_ms" not in inp.mouse_path_event([[1, 1]])


@pytest.mark.parametrize(
    "build, match",
    [
        (lambda: inp.mouse_buttons_event([], "tap"), r"1\.\.3 entries"),
        (lambda: inp.mouse_buttons_event(["left", "left"], "tap"), "more than once"),
        (lambda: inp.mouse_buttons_event(["fire"], "tap"), "'fire' is not a valid mouse input"),
        (lambda: inp.mouse_buttons_event(["left"], "hold"), "transition must be one of"),
        (lambda: inp.mouse_move_event(-128, 0), "move x must be an integer -127..127"),
        (lambda: inp.mouse_move_event(0, 128), "move y must be an integer -127..127"),
        (lambda: inp.mouse_move_event(1.0, 0), "move x must be an integer"),
        (lambda: inp.mouse_wheel_event(0, 0), "at least one wheel"),
        (lambda: inp.mouse_wheel_event(horizontal=-65), "wheel horizontal must be"),
        (lambda: inp.mouse_path_event([]), r"1\.\.256 steps, got 0"),
        (lambda: inp.mouse_path_event([[0, 0]] * 257), r"1\.\.256 steps, got 257"),
        (lambda: inp.mouse_path_event([[0, 128]]), r"path\[0\] y must be"),
        (lambda: inp.mouse_path_event([[0]]), r"path\[0\] must be an \[x, y\] pair"),
        (lambda: inp.mouse_path_event("ab"), "list of"),
        (lambda: inp.mouse_path_event([[0, 0]], 19), "interval_ms must be an integer 20..1000"),
        (lambda: inp.mouse_path_event([[0, 0]], 1001), "interval_ms must be an integer 20..1000"),
    ],
)
def test_a_bad_mouse_event_is_refused(build, match):
    with pytest.raises(ValueError, match=match):
        build()


def test_the_edges_of_every_mouse_range_are_accepted():
    inp.mouse_move_event(-127, 127)
    inp.mouse_wheel_event(64, -64)
    assert len(inp.mouse_path_event([[-127, -127]] * 256, 20)["path"]) == 256
    # 256 widest steps still fit the body limit, so one call can carry them.
    inp.encode_input_events([inp.mouse_path_event([[-127, -127]] * 256, 1000)])


def test_a_raw_mouse_dict_is_checked_like_the_builders():
    raw = {"kind": "mouse", "path": [[1, 2]], "interval_ms": 40}
    assert inp.validate_input_events([raw]) == [raw]
    assert inp.validate_input_events(
        [{"kind": "mouse", "wheel": {"vertical": 2, "horizontal": -1}}]
    )[0]["wheel"] == {"vertical": 2, "horizontal": -1}


def test_a_wheel_event_with_one_axis_zero_is_accepted():
    """The firmware accepts one zero axis; only both zero is refused."""
    assert inp.mouse_wheel_event(vertical=2, horizontal=0) == {
        "kind": "mouse", "wheel": {"vertical": 2, "horizontal": 0},
    }
    raw = {"kind": "mouse", "wheel": {"vertical": 2, "horizontal": 0}}
    assert inp.validate_input_events([raw]) == [raw]
    assert inp.validate_input_events(
        [{"kind": "mouse", "wheel": {"vertical": 0, "horizontal": -3}}]
    )[0]["wheel"] == {"vertical": 0, "horizontal": -3}


@pytest.mark.parametrize(
    "event, match",
    [
        ({"kind": "mouse", "move": {"x": None, "y": 3}}, "move x must be an integer"),
        ({"kind": "mouse", "move": {"x": 3, "y": None}}, "move y must be an integer"),
        ({"kind": "mouse", "move": {"x": None}}, "move x must be an integer"),
        ({"kind": "mouse", "wheel": {"vertical": None, "horizontal": 1}}, "wheel vertical must be"),
        ({"kind": "mouse", "wheel": {"vertical": 1, "horizontal": None}}, "wheel horizontal must be"),
        ({"kind": "mouse", "path": [[1, 2]], "interval_ms": None}, "interval_ms must be an integer"),
        ({"kind": "mouse", "path": None}, "list of"),
        ({"kind": "mouse", "move": "x"}, "must be an object"),
        ({"kind": "mouse", "move": [1, 2]}, "must be an object"),
        ({"kind": "mouse", "wheel": 3}, "must be an object"),
    ],
)
def test_a_raw_mouse_dict_with_an_explicit_null_or_non_object_is_refused(event, match):
    """The firmware answers 400 to a null; the local check must not drop it."""
    with pytest.raises(ValueError, match=match):
        inp.validate_input_events([event])


def test_the_builders_still_omit_an_axis_that_is_not_given():
    assert inp.mouse_move_event(y=2) == {"kind": "mouse", "move": {"y": 2}}
    assert inp.mouse_wheel_event(horizontal=1) == {"kind": "mouse", "wheel": {"horizontal": 1}}
    assert "interval_ms" not in inp.mouse_path_event([[1, 1]], None)


@pytest.mark.parametrize(
    "call, expected",
    [
        (lambda c: c.mouse_press("left"), {"kind": "mouse", "inputs": ["left"], "transition": "press"}),
        (lambda c: c.mouse_release("right", "middle"),
         {"kind": "mouse", "inputs": ["right", "middle"], "transition": "release"}),
        (lambda c: c.mouse_tap("left"), {"kind": "mouse", "inputs": ["left"], "transition": "tap"}),
        (lambda c: c.mouse_move(5, -6), {"kind": "mouse", "move": {"x": 5, "y": -6}}),
        (lambda c: c.mouse_wheel(vertical=1), {"kind": "mouse", "wheel": {"vertical": 1}}),
        (lambda c: c.mouse_path([[1, 1], [2, 2]], 50),
         {"kind": "mouse", "path": [[1, 1], [2, 2]], "interval_ms": 50}),
    ],
)
def test_each_mouse_call_sends_its_one_event(device, host, call, expected):
    call(_client(host))
    assert device.posted_events() == [[expected]]


# Rows measured 2026-12-15 on an Ultimate 64 Elite and on C64 Ultimate
# hardware (POT X / POT Y of port 1 after each step; the first value is the
# reading before the step).
_MEASURED_POT_STEPS = [
    ((0x00, 0x00), (0x02, 0x00), (1, 0)),        # x +1
    ((0x5A, 0x00), (0x1E, 0x00), (-30, 0)),      # x -30
    ((0x00, 0x00), (0x76, 0x00), (-5, 0)),       # x -5 wraps below zero
    ((0x6C, 0x00), (0x6C, 0x7E), (0, 1)),        # y +1 lowers POT Y
    ((0x6C, 0x6A), (0x6C, 0x7E), (0, -10)),     # y -10
    ((0x7E, 0x74), (0x1C, 0x6A), (15, 5)),       # path of five [3, 1]
]


@pytest.mark.parametrize("before, after, delta", _MEASURED_POT_STEPS)
def test_mouse_position_delta_reads_the_measured_rows(before, after, delta):
    assert inp.mouse_position_delta(before, after) == delta


def test_mouse_position_delta_folds_exactly_32_counts_to_minus_32():
    """The documented fold is -32..31: +32 counts reads back as -32 (and
    -32 as -32), so dy, being negated, is +32."""
    assert inp.mouse_position_delta((0x00, 0x00), (0x40, 0x40)) == (-32, 32)
    assert inp.mouse_position_delta((0x40, 0x40), (0x00, 0x00)) == (-32, 32)
    assert inp.mouse_position_delta((0x00, 0x00), (0x3E, 0x3E)) == (31, -31)


def test_mouse_position_delta_refuses_a_port_with_no_mouse():
    with pytest.raises(ValueError, match="no mouse attached"):
        inp.mouse_position_delta((0xFF, 0xFF), (0x02, 0x00))
    with pytest.raises(ValueError, match="no mouse attached"):
        inp.mouse_position_delta((0x02, 0x00), (0xFF, 0xFF))
    with pytest.raises(ValueError, match="pots must be"):
        inp.mouse_position_delta((1,), (0, 0))


@pytest.mark.parametrize(
    "value, held",
    [
        (0xFF, ()),
        (0xEF, ("left",)),
        (0xFE, ("right",)),
        (0xFD, ("middle",)),
        (0xEC, ("left", "right", "middle")),
        (0xFB, ()),    # joystick left is not a mouse button
    ],
)
def test_decode_cia_mouse_buttons_follows_the_measured_lines(value, held):
    assert inp.decode_cia_mouse_buttons(value) == held


def test_mouse_buttons_reach_the_state_and_the_cia_not_the_joystick_list(device, host):
    c = _client(host)
    state = c.mouse_press("left", "middle")
    assert inp.mouse_inputs_held(state) == ("left", "middle")
    assert inp.joystick_inputs_held(state, 1) == ()
    cia = inp.read_joystick_cia(c)
    assert cia.port_b == 0xED and cia.port_a == 0xFF
    assert inp.decode_cia_mouse_buttons(cia.port_b) == ("left", "middle")
    c.mouse_release("left")
    assert inp.read_joystick_cia(c).port_b == 0xFD


def test_a_mouse_button_and_a_joystick_press_share_a_line(device, host):
    c = _client(host)
    c.joystick_press(1, "fire")
    c.mouse_press("left")
    c.joystick_release(1, "fire")
    assert inp.read_joystick_cia(c).port_b == 0xEF


def test_mouse_movement_reads_back_as_a_pot_change_with_wrap(device, host):
    c = _client(host)
    c.mouse_tap("left")   # attach
    base = inp.read_joystick_pots(c)[1]
    for move, expect in (((7, 3), (7, 3)), ((-20, 10), (-20, 10)), ((30, -25), (30, -25))):
        c.mouse_move(*move)
        after = inp.read_joystick_pots(c)[1]
        assert inp.mouse_position_delta(base, after) == expect
        base = after
    c.mouse_path([[3, 1]] * 5)
    after = inp.read_joystick_pots(c)[1]
    assert inp.mouse_position_delta(base, after) == (15, 5)
    # The other port never sees the mouse.
    assert inp.read_joystick_pots(c)[2] == (0xFF, 0xFF)


def test_release_all_detaches_the_mouse_and_keeps_its_position(device, host):
    c = _client(host)
    c.mouse_move(9, 0)
    held = inp.read_joystick_pots(c)[1]
    state = c.input_release_all()
    assert state["mouse"]["attached"] is False
    assert inp.read_joystick_pots(c)[1] == (0xFF, 0xFF)
    c.mouse_move(1, 0)
    after = inp.read_joystick_pots(c)[1]
    assert inp.mouse_position_delta(held, after) == (1, 0)


def test_mouse_state_helpers_tolerate_a_state_without_mouse(device, host):
    device.input_reply = (
        b'{"keyboard": {"inputs": []}, "joysticks": '
        b'[{"port": 1, "inputs": []}, {"port": 2, "inputs": []}], "errors": []}'
    )
    state = _client(host).get_input_state()
    assert inp.mouse_inputs_held(state) == ()
    assert inp.mouse_pending(state) == 0


def test_mouse_pending_reads_the_state(device, host):
    state = dict(device.state())
    state["mouse"] = {"attached": True, "inputs": [], "pending": 12}
    assert inp.mouse_pending(state) == 12
    state["mouse"] = {"attached": True, "inputs": [], "pending": -1}
    with pytest.raises(ValueError, match="mouse.pending"):
        inp.mouse_pending(state)
