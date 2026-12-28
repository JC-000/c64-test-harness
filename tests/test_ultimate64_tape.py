"""Tape capture and playback through the Remote Menu (issue #584), offline.

Functional: the tape helpers are run against ``tests/remote_menu_fake.py``
with ``tape=True``. That part of the fake is built from the firmware source
(1541ultimate upstream cc4af99e5), not from recorded device bytes: it shows what the driver does
with the menus as read, not that a device draws them this way.
``tests/test_tape_live.py`` is the device check.

Safety, one session per capture (GideonZ/1541ultimate#1166): the session
that starts a capture stays open until that same session has finished it,
also when the ``with`` body raises; a session the device drops is reported
and no other session finishes for it; a finish without the lock sends
nothing and keeps the session. The fake records which session started and
which finished, and every capture left recording behind an ended session.

Safety: every call refuses without the ``DeviceLock`` before any
connection; a capture to ``/Temp`` or ``/Flash`` is refused before any menu
key; an existing file is never overwritten; menu items are chosen by name
whatever their position; the ENTER that creates a file or starts a tape is
sent once; and the load check reads no C64 memory until the wait is over
(#573), with the cassette buffer reserved in the ``MemoryPolicy`` meanwhile.

No test here talks to a device or spawns VICE.
"""

from __future__ import annotations

import gc
import time

import pytest

from c64_test_harness import tape as tp
from c64_test_harness.backends import ultimate64_tape as ut
from c64_test_harness.backends.device_lock import DeviceLock
from c64_test_harness.backends.ultimate64_remote_menu import (
    RemoteMenuLockError,
    RemoteMenuNavigationError,
    RemoteMenuNotFoundError,
    RemoteMenuTiming,
    RemoteMenuUnexpectedScreenError,
    RemoteMenuVerifyError,
    Ultimate64RemoteMenuError,
)
from c64_test_harness.backends.ultimate64_storage import StorageEntry
from c64_test_harness.memory_policy import MemoryPolicy, MemoryPolicyError, MemoryRegion

import remote_menu_fake as rmf
from lock_shell_fake import FORGED_IDS, FORGED_KW, fake_lock_shell, forge
from remote_menu_fake import Entry, FakeUltimate

FAST = RemoteMenuTiming(
    connect_timeout=2.0,
    first_byte_timeout=0.4,
    idle_gap=0.03,
    max_drain=5.0,
    poll_interval=0.03,
    first_probe_delay=0.05,
)

HOST = "127.0.0.1"
_NAV_KEYS = {"UP", "DOWN", "RIGHT", "LEFT", "PAGEUP", "PAGEDOWN", "ENTER", "o", "F1", "F5"}
_TEXT = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")

CAPTURE = "Capture save to TAP"
#: The screen title for the fakes that offer no tape items at all: not a
#: real product, so no test implies that a real one lacks tape.
NO_TAPE_TITLE = "*** Tapeless Test Device 1.0 *** Remote ***"
NO_TAPE_PRODUCT = "Tapeless Test Device 1.0"
FINISH = "Finish Rec. to TAP"


class _Storage:
    """``storage_list_dir`` / ``storage_get_file`` over the fake's files."""

    def __init__(self, fake: FakeUltimate) -> None:
        self.fake = fake
        self.calls: list[tuple[str, str]] = []

    def list_dir(self, host, path, **kw):
        self.calls.append(("list", path))
        key = path + "/"
        if key not in self.fake.tree:
            raise FileNotFoundError(path)
        return [StorageEntry(e.name, "dir" if e.kind == "DIR" else "file",
                             len(self.fake.files.get(key + e.name, b"")))
                for e in self.fake.tree[key]]

    def get_file(self, host, path, **kw):
        self.calls.append(("get", path))
        if path not in self.fake.files:
            raise FileNotFoundError(path)
        return self.fake.files[path]


@pytest.fixture
def held(tmp_path):
    lock = DeviceLock(HOST, lock_dir=tmp_path / "locks", heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    yield lock
    lock.release()


@pytest.fixture
def make(monkeypatch):
    fakes = []

    def _make(**kw):
        kw.setdefault("tape", True)
        fake = FakeUltimate(**kw)
        host, port = fake.start()
        fakes.append(fake)
        menu = ut.Ultimate64TapeMenu(host, port=port, timing=FAST, connector=fake.connector)
        storage = _Storage(fake)
        monkeypatch.setattr(ut, "DEFAULT_VERIFY_TIMEOUT", 1.5)
        monkeypatch.setattr(ut, "storage_list_dir", storage.list_dir)
        monkeypatch.setattr(ut, "storage_get_file", storage.get_file)
        return fake, menu, storage

    yield _make
    for cap in _OPENED:
        cap.abandon()
    _OPENED.clear()
    for cap in list(ut._HELD.values()):
        cap.abandon()
    _close_left_open()
    for f in fakes:
        for s in f.sessions:
            assert set(s.keys) <= _NAV_KEYS | _TEXT, f"disallowed key sent: {s.keys}"
            assert b"\n" not in bytes(s.raw)
        f.stop()


#: Captures the tests started, so the fixture can close what one left open.
_OPENED: list = []


def _close_left_open():
    """Close the sessions the driver left open under the recorder's popup."""
    left = ut._LEFT_OPEN
    for sess in ([x for group in left.values() for x in group] if isinstance(left, dict)
                 else list(left)):
        sess.close()
    left.clear()


def _start(menu, directory="/USB1/Backups", name="cap", **kw):
    """``tape_capture(...).start()``: the capture is running, its session open."""
    cap = ut.tape_capture(HOST, directory, name, menu=menu, **kw)
    _OPENED.append(cap)
    return cap.start()


def _enters(fake) -> int:
    return sum(s.keys.count("ENTER") for s in fake.sessions)


def _typed(fake) -> str:
    return "".join(k for s in fake.sessions for k in s.keys if len(k) == 1)


class _Transport:
    def __init__(self) -> None:
        self.mem = bytearray(0x10000)
        self.log: list[tuple] = []
        self.memory_policy = MemoryPolicy()

    def write_memory(self, addr, data, **kw):
        self.memory_policy.check_write(addr, len(data))
        self.log.append(("write", addr, len(data)))
        self.mem[addr:addr + len(data)] = bytes(data)

    def read_memory(self, addr, length):
        self.log.append(("read", addr, length))
        return bytes(self.mem[addr:addr + length])

    def inject_keys(self, codes):
        self.log.append(("keys", bytes(codes)))


def _put_tap(fake, prg=None, path="/USB1/", name="known.tap"):
    prg = prg or tp.tape_test_program()
    fake.files[path + name] = tp.build_tap_from_prg(prg)
    fake.tree[path].append(Entry(name, "TAP", "30K"))
    return prg, path + name


# ---------------------------------------------------------------------------
# The lock gate
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("call", [
    lambda m, t: ut.tape_status(HOST, menu=m),
    lambda m, t: _start(m, "/USB1/Backups", "cap"),
    lambda m, t: _start(m, "/USB1/Backups", "cap", dry_run=True),
    lambda m, t: ut.tape_play(HOST, "/USB1/known.tap", menu=m),
    lambda m, t: ut.tape_stop(HOST, menu=m),
    lambda m, t: ut.tape_load_and_verify(t, HOST, "/USB1/known.tap", tp.tape_test_program(),
                                         menu=m, sleep=lambda s: None),
    lambda m, t: m.tape_status(),
    lambda m, t: m.start_tape("/USB1/known.tap"),
    lambda m, t: m.stop_tape(),
    lambda m, t: m.finish_orphaned_capture(),
    lambda m, t: m.open_capture(["USB1", "Backups"], "cap"),
    lambda m, t: m.confirm_recording("x", 0.1),
], ids=["status", "capture_start", "capture_dry", "play", "stop", "load",
        "m.status", "m.start_tape", "m.stop_tape", "m.finish_orphaned", "m.open_capture",
        "m.confirm_recording"])
def test_every_call_refuses_without_the_lock_before_touching_anything(make, call):
    fake, menu, storage = make()
    _put_tap(fake)
    t = _Transport()
    with pytest.raises(RemoteMenuLockError, match="DeviceLock"):
        call(menu, t)
    assert fake.connect_attempts == 0 and fake.sessions == []
    assert storage.calls == []
    assert t.log == []


# ---------------------------------------------------------------------------
# Capture targets
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("directory", ["/Temp", "/temp", "/Temp/sub", "/Flash", "/FLASH/roms"])
def test_capture_to_temp_or_flash_is_refused_before_any_menu_action(make, held, directory):
    fake, menu, storage = make()
    with pytest.raises(ValueError, match="refusing to write"):
        _start(menu, directory, "cap")
    assert fake.connect_attempts == 0 and storage.calls == []
    with pytest.raises(ValueError, match="refusing to write"):
        ut.tape_capture(HOST, directory, "cap", menu=menu)      # refused before it is entered
    assert fake.connect_attempts == 0 and storage.calls == []


@pytest.mark.parametrize("directory,name", [
    ("/USB1/Backups", ""), ("/USB1/Backups", "a.b"), ("/USB1/Backups", "a b"),
    ("/USB1/Backups", "a/b"), ("/USB1/Backups", "x" * 19), ("/USB1/Backups", "café"),
    ("/USB1/Backups", "../x"), ("USB1/Backups", "cap"), ("/USB1/Backups/", "cap"),
    ("/USB1/../Temp", "cap"), ("/", "cap"), ("/USB1/Backups", None),
])
def test_bad_capture_targets_are_refused_before_any_connection(make, held, directory, name):
    fake, menu, storage = make()
    with pytest.raises(ValueError):
        _start(menu, directory, name)
    assert fake.connect_attempts == 0 and storage.calls == []


def test_an_existing_file_is_never_overwritten(make, held):
    fake, menu, storage = make()
    fake.tree["/USB1/Backups/"].append(Entry("CAP.TAP", "TAP", "1K"))
    fake.files["/USB1/Backups/CAP.TAP"] = b"keep me"
    with pytest.raises(FileExistsError, match="CAP.TAP"):
        _start(menu, "/USB1/Backups", "cap")
    assert fake.connect_attempts == 0
    assert fake.files["/USB1/Backups/CAP.TAP"] == b"keep me"


def test_a_missing_directory_is_refused_before_the_menu(make, held):
    fake, menu, storage = make()
    with pytest.raises(FileNotFoundError):
        _start(menu, "/USB1/nowhere", "cap")
    assert fake.connect_attempts == 0


def test_a_second_capture_is_refused_while_one_runs(make, held):
    fake, menu, storage = make()
    fake.recording = "/USB1/other.tap"
    with pytest.raises(Ultimate64RemoteMenuError, match="already running"):
        _start(menu, "/USB1/Backups", "cap")
    assert fake.all_commits() == [] and _enters(fake) == 0
    assert fake.recording == "/USB1/other.tap"


# ---------------------------------------------------------------------------
# Starting a capture
# ---------------------------------------------------------------------------

def test_capture_start_types_the_name_and_creates_the_file_in_that_directory(make, held):
    fake, menu, storage = make()
    cap = _start(menu, "/USB1/Backups", "cap-1_A")
    assert (cap.directory, cap.name, cap.path) == (
        "/USB1/Backups", "cap-1_A", "/USB1/Backups/cap-1_A.tap")
    assert cap.started and cap.state == "recording"
    assert fake.all_commits() == [(f"Tape/{CAPTURE}:cap-1_A.tap", "/USB1/Backups/")]
    assert fake.recording == "/USB1/Backups/cap-1_A.tap"
    assert _typed(fake) == "cap-1_A"
    # One ENTER opened the prompt, one ended the name; the status reads sent none.
    assert _enters(fake) == 2
    committing = [s for s in fake.sessions if s.commits]
    assert len(committing) == 1 and committing[0].keys[-1] == "ENTER"


@pytest.mark.parametrize("recorder_first", [False, True])
@pytest.mark.parametrize("playing", [False, True])
def test_the_capture_item_is_chosen_by_name_wherever_it_sits(make, held, recorder_first, playing):
    fake, menu, storage = make(tape_recorder_first=recorder_first)
    if playing:
        fake.playing = "/USB1/known.tap"
    items = [label for label, _ in fake.tape_actions("/USB1/Backups/")]
    _start(menu, "/USB1/Backups", "cap")
    assert fake.all_commits() == [(f"Tape/{CAPTURE}:cap.tap", "/USB1/Backups/")]
    # The positions really differed between the parametrised cases.
    assert items.index(CAPTURE) == (1 if recorder_first or not playing else 2)
    assert fake.playing == ("/USB1/known.tap" if playing else None)


def test_capture_dry_run_highlights_the_item_and_sends_no_enter(make, held, monkeypatch):
    fake, menu, storage = make()
    opened, real_open = [], menu._open
    # Kept referenced, so that only close() can end a connection.
    monkeypatch.setattr(menu, "_open", lambda op: opened.append(real_open(op)) or opened[-1])
    with ut.tape_capture(HOST, "/USB1/Backups", "cap", dry_run=True, menu=menu) as cap:
        assert cap.started is False and cap.state == "dry-run"
        assert not cap.session_open()
    assert cap.result is None
    assert _enters(fake) == 0 and _typed(fake) == ""
    assert fake.all_commits() == [] and fake.recording is None and fake.files == {}
    # No tape command was sent, so the recorder holds nothing of the closed session.
    assert fake.recorder_ui is None and fake.orphaned_captures == []
    _wait(lambda: len(opened) == len(fake.sessions) and all(s.ended for s in fake.sessions))


def test_a_directory_that_is_not_writable_offers_no_capture(make, held):
    fake, menu, storage = make(readonly_paths=("/USB1/Backups/",))
    with pytest.raises(ut.TapeUnsupportedError, match="not writable"):
        _start(menu, "/USB1/Backups", "cap")
    assert _enters(fake) == 0 and fake.files == {}


def test_a_disabled_capture_item_is_not_entered(make, held):
    fake, menu, storage = make(readonly_paths=("/USB1/Backups/",))
    fake.playing = "/USB1/known.tap"       # keeps the Tape category listed
    with pytest.raises(RemoteMenuNavigationError) as err:
        _start(menu, "/USB1/Backups", "cap")
    assert err.value.enter_sent is False
    assert _enters(fake) == 0 and fake.all_commits() == [] and fake.files == {}


def test_a_dropped_character_stops_the_call_and_creates_nothing(make, held):
    fake, menu, storage = make(box_drops="p")
    with pytest.raises(RemoteMenuNavigationError, match="prompt shows 'ca'") as err:
        _start(menu, "/USB1/Backups", "capture")
    assert err.value.enter_sent is False
    assert _typed(fake) == "cap"                     # stopped at the first mismatch
    assert _enters(fake) == 1                        # only the one that opened the prompt
    assert fake.all_commits() == [] and fake.files == {} and fake.recording is None


def test_a_file_error_popup_is_reported_and_nothing_records(make, held):
    fake, menu, storage = make(capture_error="DISK FULL")
    with pytest.raises(ut.TapeMenuRejectedError) as err:
        _start(menu, "/USB1/Backups", "cap")
    assert err.value.popup == "DISK FULL" and err.value.enter_sent is True
    assert fake.recording is None
    assert "o" not in [k for s in fake.sessions for k in s.keys]
    # Nothing records (a fresh connection said so), so the session was closed.
    _wait(lambda: all(s.ended for s in fake.sessions))
    assert fake.orphaned_captures == [] and _OPENED[-1].state == "new"


def test_a_slow_device_still_gets_its_popup_read_and_its_name_typed(make, held, monkeypatch):
    """Every answer starts later than ``idle_gap``, on purpose (``_delay``, so
    the driver's clock runs): the name is typed character by character and the
    error popup after the ENTER is still seen."""
    consume = rmf._Session._consume

    def slow_input(self, buf):
        self._delay(0.1)
        return consume(self, buf)

    fake, menu, storage = make(capture_error="DISK FULL")
    menu.timing = RemoteMenuTiming(connect_timeout=2.0, first_byte_timeout=3.0, idle_gap=0.03,
                                   max_drain=5.0, poll_interval=0.03, first_probe_delay=0.05)
    monkeypatch.setattr(rmf._Session, "_consume", slow_input)
    with pytest.raises(ut.TapeMenuRejectedError) as err:
        _start(menu, "/USB1/Backups", "cap", verify_timeout=1.0)
    assert err.value.popup == "DISK FULL"


def test_a_lost_commit_is_a_verify_error_and_is_never_resent(make, held):
    fake, menu, storage = make(commit_takes_effect=False)
    with pytest.raises(RemoteMenuVerifyError, match="Not resent") as err:
        _start(menu, "/USB1/Backups", "cap", verify_timeout=0.2)
    assert err.value.enter_sent is True
    assert "offered no Finish" in str(err.value)
    assert len(fake.all_commits()) == 1 and _enters(fake) == 2
    assert _typed(fake) == "cap"


def test_a_category_that_runs_an_action_when_opened_stops_the_call(make, held):
    fake, menu, storage = make(tape_category_runs_capture=True)
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="file-name prompt"):
        _start(menu, "/USB1/Backups", "cap")
    assert _typed(fake) == "" and _enters(fake) == 0
    assert fake.all_commits() == [] and fake.files == {}


# ---------------------------------------------------------------------------
# Stopping a capture: the file's path, size and status
# ---------------------------------------------------------------------------

def _started(fake, menu, name="cap", **kw):
    return _start(menu, "/USB1/Backups", name, **kw)


def test_capture_stop_reports_path_size_and_status(make, held):
    fake, menu, storage = make(capture_data=bytes([0x30]) * 100)
    cap = _started(fake, menu)
    res = cap.finish()
    assert res.path == "/USB1/Backups/cap.tap"
    assert (res.size, res.declared_length, res.data_length) == (120, 100, 100)
    assert res.status == "ok" and res.ok and res.was_recording
    assert res.popup == rmf.TAPE_STOPPED
    assert res.tap.pulses() == [0x30 * 8] * 100
    assert fake.recording is None
    assert fake.all_commits()[-1] == (f"Tape/{FINISH}", "tasks")
    # The expected popup was answered with exactly one Ok.
    assert [k for s in fake.sessions for k in s.keys].count("o") == 1


def test_a_length_field_left_at_zero_is_a_length_mismatch(make, held):
    fake, menu, storage = make(finish_writes_length=False)
    res = _started(fake, menu).finish()
    assert res.status == "length-mismatch" and not res.ok
    assert (res.size, res.declared_length, res.data_length) == (84, 0, 64)


def test_a_capture_with_no_pulses_is_empty(make, held):
    fake, menu, storage = make(capture_data=b"")
    res = _started(fake, menu).finish()
    assert (res.status, res.size, res.data_length) == ("empty", 20, 0)


def _ended_elsewhere(fake, *, keep_file=False):
    """The capture is over without this session's Finish (the device's own
    menu finished it): the Tape menu offers no Finish any more."""
    path, fake.recording = fake.recording, None
    if not keep_file:
        del fake.files[path]
        directory, _, name = path.rpartition("/")
        fake.tree[directory + "/"] = [e for e in fake.tree[directory + "/"] if e.name != name]


def test_finish_without_a_running_capture_sends_nothing_and_reports_missing(make, held):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    _ended_elsewhere(fake)
    before = _enters(fake), fake.all_commits()
    res = cap.finish()
    assert (res.status, res.size, res.was_recording, res.popup) == ("missing", None, False, None)
    assert (_enters(fake), fake.all_commits()) == before


def test_finish_with_only_a_tape_playing_sends_nothing(make, held):
    """The Tape menu is listed (a tape plays) but offers no Finish."""
    fake, menu, storage = make()
    cap = _started(fake, menu)
    _ended_elsewhere(fake)
    fake.playing = "/USB1/known.tap"
    before = _enters(fake)
    res = cap.finish()
    assert (res.status, res.was_recording) == ("missing", False)
    assert _enters(fake) == before and fake.playing == "/USB1/known.tap"


def test_a_file_that_is_not_a_tap_is_bad_header(make, held):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    _ended_elsewhere(fake, keep_file=True)
    fake.files[cap.path] = b"not a tape at all, but long enough"
    res = cap.finish()
    assert (res.status, res.size, res.tap) == ("bad-header", 34, None)


def test_read_file_false_sizes_the_file_without_reading_it(make, held):
    fake, menu, storage = make()
    cap = _started(fake, menu, read_file=False)
    storage.calls.clear()
    res = cap.finish()
    assert (res.status, res.size) == ("unread", 84)
    assert [c[0] for c in storage.calls] == ["list"]


@pytest.mark.parametrize("recorder_first", [False, True])
def test_finish_is_chosen_by_name_next_to_the_player_items(make, held, recorder_first):
    fake, menu, storage = make(tape_recorder_first=recorder_first)
    cap = _started(fake, menu)
    fake.playing = "/USB1/known.tap"
    res = cap.finish()
    assert res.was_recording and fake.recording is None
    assert fake.all_commits()[-1] == (f"Tape/{FINISH}", "tasks")
    assert fake.playing == "/USB1/known.tap" and fake.tape_paused is False


def test_an_unexpected_popup_after_finish_is_returned_and_not_answered(make, held):
    fake, menu, storage = make(finish_popup="Something this driver does not know")
    res = _started(fake, menu).finish()
    assert res.popup == "Something this driver does not know"
    assert "o" not in [k for s in fake.sessions for k in s.keys]


def test_a_finish_that_does_not_take_is_a_verify_error_and_is_not_resent(make, held):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    fake.commit_takes_effect = False
    before = _enters(fake)
    cap.verify_timeout = 0.2
    with pytest.raises(RemoteMenuVerifyError, match="Not resent") as err:
        cap.finish()
    assert err.value.enter_sent is True
    assert _enters(fake) == before + 1 and fake.recording is not None
    # Still recording, so the session that started it was not closed over it.
    gc.collect()
    time.sleep(0.2)
    assert fake.orphaned_captures == [] and not fake.sessions[fake.capture_started_by].ended
    assert cap.state == "stuck" and cap.session_open()


def test_finish_without_a_popup_still_reports_the_file(make, held):
    fake, menu, storage = make(finish_popup=None)
    res = _started(fake, menu, settle_timeout=0.3).finish()
    assert res.popup is None and res.status == "ok"


# ---------------------------------------------------------------------------
# Playback
# ---------------------------------------------------------------------------

def test_tape_play_chooses_start_tape_and_confirms_on_a_fresh_connection(make, held):
    fake, menu, storage = make()
    _, path = _put_tap(fake)
    res = ut.tape_play(HOST, path, menu=menu)
    assert fake.all_commits() == [("Start Tape", "/USB1/")]
    assert fake.playing == path
    assert res.enter_sent and res.status.playing and not res.status.paused
    assert "Start Tape" in res.menu and "Run Tape" in res.menu
    assert _enters(fake) == 2          # one opened the file's menu, one chose the action


@pytest.mark.parametrize("prefix,initial", [((), 0), (("Select",), 0), (("Select", "View"), 3),
                                            ((), 7)])
def test_start_tape_is_chosen_by_name_not_by_position(make, held, prefix, initial):
    fake, menu, storage = make(context_prefix=prefix, menu_initial=initial)
    _, path = _put_tap(fake)
    ut.tape_play(HOST, path, menu=menu)
    assert fake.all_commits() == [("Start Tape", "/USB1/")]


def test_a_refused_tape_is_reported_with_the_firmwares_popup(make, held):
    fake, menu, storage = make(tap_start="popup:TAP file: invalid signature.")
    _, path = _put_tap(fake)
    with pytest.raises(ut.TapeMenuRejectedError) as err:
        ut.tape_play(HOST, path, menu=menu)
    assert err.value.popup == "TAP file: invalid signature." and err.value.enter_sent
    assert fake.playing is None


def test_tape_play_dry_run_commits_nothing(make, held):
    fake, menu, storage = make()
    _, path = _put_tap(fake)
    res = ut.tape_play(HOST, path, dry_run=True, menu=menu)
    assert res.dry_run and not res.enter_sent and res.status is None
    assert fake.all_commits() == [] and fake.playing is None


def test_a_file_without_start_tape_is_not_played(make, held):
    fake, menu, storage = make()
    with pytest.raises(RemoteMenuNotFoundError, match="Start Tape"):
        ut.tape_play(HOST, "/USB1/wraptor.d64", menu=menu)
    assert fake.all_commits() == [] and fake.playing is None


def test_a_start_that_does_not_take_is_a_verify_error(make, held):
    fake, menu, storage = make(commit_takes_effect=False)
    _, path = _put_tap(fake)
    with pytest.raises(RemoteMenuVerifyError, match="Not resent"):
        ut.tape_play(HOST, path, verify_timeout=0.2, menu=menu)
    assert len(fake.all_commits()) == 1


@pytest.mark.parametrize("recorder_first", [False, True])
def test_tape_stop_pauses_then_stops_and_leaves_a_capture_alone(make, held, recorder_first):
    fake, menu, storage = make(tape_recorder_first=recorder_first)
    fake.playing = "/USB1/known.tap"
    fake.recording = "/USB1/Backups/cap.tap"
    status = ut.tape_stop(HOST, menu=menu)
    assert fake.all_commits() == [("Tape/Pause Tape Playback", "tasks"),
                                  ("Tape/Stop Tape Playback", "tasks")]
    assert fake.playing is None and fake.recording == "/USB1/Backups/cap.tap"
    assert not status.playing and not status.paused and status.recording


def test_tape_stop_on_a_paused_tape_only_stops(make, held):
    fake, menu, storage = make()
    fake.playing, fake.tape_paused = "/USB1/known.tap", True
    ut.tape_stop(HOST, menu=menu)
    assert fake.all_commits() == [("Tape/Stop Tape Playback", "tasks")]
    assert fake.playing is None


def test_tape_stop_with_nothing_loaded_sends_no_enter(make, held):
    fake, menu, storage = make()
    status = ut.tape_stop(HOST, menu=menu)
    assert status.items == () and _enters(fake) == 0 and fake.all_commits() == []


def test_tape_status_reads_the_three_states(make, held):
    fake, menu, storage = make()
    assert ut.tape_status(HOST, menu=menu).items == ()
    fake.recording = "/USB1/x.tap"
    st = ut.tape_status(HOST, menu=menu)
    assert (st.recording, st.playing, st.paused) == (True, False, False)
    fake.playing = "/USB1/known.tap"
    st = ut.tape_status(HOST, menu=menu)
    assert (st.recording, st.playing, st.paused) == (True, True, False)
    fake.tape_paused, fake.recording = True, None
    st = ut.tape_status(HOST, menu=menu)
    assert (st.recording, st.playing, st.paused) == (False, False, True)
    assert _enters(fake) == 0


def test_read_string_box_finds_the_prompt_only_when_it_is_drawn(make, held):
    fake, menu, storage = make()
    sess = menu._open("test")
    try:
        assert ut.read_string_box(sess.screen, ut.NAME_PROMPT) is None
        menu._enter_directory(sess, ["USB1", "Backups"])
        menu._open_tape(sess, "test")
        menu._highlight(sess, CAPTURE, "the Tape task menu")
        sess.press("ENTER")
        assert ut.read_string_box(sess.screen, ut.NAME_PROMPT) == ""
        assert ut.read_string_box(sess.screen, "Some other prompt") is None
        sess.type_char("Z")
        assert ut.read_string_box(sess.screen, ut.NAME_PROMPT) == "Z"
        with pytest.raises(Ultimate64RemoteMenuError, match="refusing to type"):
            sess.type_char(".")
        with pytest.raises(Ultimate64RemoteMenuError, match="refusing to type"):
            sess.type_char("\r")
    finally:
        sess.close()
    assert fake.files == {}          # the prompt was abandoned, not ended


# ---------------------------------------------------------------------------
# LOAD from tape, checked after the wait
# ---------------------------------------------------------------------------

def _loader(t, prg, *, status=0x00, on_sleep=None):
    """A ``sleep`` that stands for the C64 loading *prg* while the host waits."""
    def sleep(seconds):
        t.log.append(("sleep", seconds))
        if on_sleep is not None:
            on_sleep()
        if prg is not None:
            t.mem[prg.load_address:prg.load_address + len(prg.data)] = prg.data
            end = prg.load_address + len(prg.data)
            t.mem[0xAE], t.mem[0xAF] = end & 0xFF, end >> 8
            t.mem[0x90] = status
    return sleep


def test_load_and_verify_orders_everything_around_the_wait(make, held):
    fake, menu, storage = make()
    prg, path = _put_tap(fake)
    t = _Transport()
    t.mem[0x0801:0x0801 + len(prg.data)] = b"\xEE" * len(prg.data)   # stale junk
    seen = {}

    inject = t.inject_keys

    def inject_keys(codes):
        seen["playing_when_load_was_typed"] = fake.playing
        inject(codes)

    t.inject_keys = inject_keys

    def during():
        seen["playing"] = fake.playing
        with pytest.raises(MemoryPolicyError):
            t.write_memory(0x0360, b"\x00")          # the jsr() trampoline address
        with pytest.raises(MemoryPolicyError):
            t.write_memory(0x03C0, b"\x00")

    res = ut.tape_load_and_verify(t, HOST, path, prg, found_pause=3.0, margin=1.0,
                                  menu=menu, sleep=_loader(t, prg, on_sleep=during))
    assert res.loaded and res.check.complete
    kinds = [e[0] for e in t.log]
    keys_at, sleep_at = kinds.index("keys"), kinds.index("sleep")
    assert t.log[keys_at] == ("keys", b"\x8dLOAD\r")
    # Before the LOAD: the area and the end pointer were zeroed.
    writes = [e for e in t.log[:keys_at] if e[0] == "write"]
    assert sum(e[2] for e in writes if e[1] >= 0x0801) == len(prg.data)
    assert ("write", 0xAE, 2) in writes
    # #573: no read between the typed LOAD and the end of the wait.
    assert "read" not in kinds[:sleep_at]
    assert set(kinds[sleep_at + 1:]) == {"read"}
    # The tape was started after the LOAD was typed and was playing during the wait.
    assert seen["playing_when_load_was_typed"] is None
    assert seen["playing"] == path
    assert fake.all_commits() == [("Start Tape", "/USB1/"),
                                  ("Tape/Pause Tape Playback", "tasks"),
                                  ("Tape/Stop Tape Playback", "tasks")]
    assert fake.playing is None and res.after is not None and not res.after.playing
    tap = tp.parse_tap(fake.files[path])
    assert res.waited_seconds == pytest.approx(2.5 + tap.duration_seconds() + 3.0 + 1.0)
    assert t.log[sleep_at] == ("sleep", res.waited_seconds)
    # The guard is gone afterwards.
    t.write_memory(0x0360, b"\x00")


def test_a_load_that_never_ran_is_not_loaded(make, held):
    fake, menu, storage = make()
    prg, path = _put_tap(fake)
    t = _Transport()
    t.mem[0x0801:0x0801 + len(prg.data)] = prg.data      # an earlier copy, still in RAM
    end = 0x0801 + len(prg.data)
    t.mem[0xAE], t.mem[0xAF] = end & 0xFF, end >> 8
    res = ut.tape_load_and_verify(t, HOST, path, prg, found_pause=0, margin=0,
                                  menu=menu, sleep=_loader(t, None))
    assert not res.loaded
    assert res.check.end_pointer == 0 and res.check.content_diffs > 0


@pytest.mark.parametrize("status,loaded", [(0x00, True), (0x40, True), (0x10, False),
                                           (0x20, False), (0x04, False), (0x08, False)])
def test_a_tape_error_in_st_is_not_loaded_even_when_the_bytes_match(make, held, status, loaded):
    fake, menu, storage = make()
    prg, path = _put_tap(fake)
    t = _Transport()
    res = ut.tape_load_and_verify(t, HOST, path, prg, found_pause=0, margin=0,
                                  menu=menu, sleep=_loader(t, prg, status=status))
    assert res.check.complete and res.loaded is loaded


def test_a_policy_that_refuses_the_clearing_write_stops_before_load_is_typed(make, held):
    fake, menu, storage = make()
    prg, path = _put_tap(fake)
    t = _Transport()
    t.memory_policy = MemoryPolicy(reserved_regions=(MemoryRegion(0x0801, 0x0900, "program"),))
    original = t.memory_policy
    with pytest.raises(MemoryPolicyError):
        ut.tape_load_and_verify(t, HOST, path, prg, menu=menu, sleep=lambda s: None)
    assert t.log == []
    assert fake.all_commits() == [] and fake.playing is None
    assert t.memory_policy is original


def test_the_tape_is_stopped_even_when_the_wait_is_interrupted(make, held):
    fake, menu, storage = make()
    prg, path = _put_tap(fake)
    t = _Transport()
    original = t.memory_policy

    def sleep(seconds):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        ut.tape_load_and_verify(t, HOST, path, prg, menu=menu, sleep=sleep)
    assert fake.playing is None
    assert "read" not in [e[0] for e in t.log]
    assert t.memory_policy is original


def test_stop_after_false_leaves_the_tape_loaded(make, held):
    fake, menu, storage = make()
    prg, path = _put_tap(fake)
    t = _Transport()
    res = ut.tape_load_and_verify(t, HOST, path, prg, found_pause=0, margin=0, stop_after=False,
                                  menu=menu, sleep=_loader(t, prg))
    assert res.loaded and res.after is None and fake.playing == path


def test_a_file_that_is_not_a_tap_is_refused_before_anything_is_written(make, held):
    fake, menu, storage = make()
    fake.files["/USB1/wraptor.d64"] = b"\x00" * 64
    t = _Transport()
    with pytest.raises(ValueError, match="not a TAP"):
        ut.tape_load_and_verify(t, HOST, "/USB1/wraptor.d64", tp.tape_test_program(),
                                menu=menu, sleep=lambda s: None)
    assert t.log == [] and fake.connect_attempts == 0


# ---------------------------------------------------------------------------
# Round 2 (PR #589 review)
# ---------------------------------------------------------------------------

# -- a lock shell stands for the lock (#582) ---------------------------------

def test_a_verified_lock_shell_passes_the_tape_gate(make, monkeypatch):
    fake, menu, storage = make()
    fake.recording = "/USB1/x.tap"
    fake_lock_shell(monkeypatch, HOST)
    assert ut.tape_status(HOST, menu=menu).recording


@pytest.mark.parametrize("kw", FORGED_KW, ids=FORGED_IDS)
def test_a_forged_lock_shell_is_refused_before_any_connection(make, monkeypatch, kw):
    fake, menu, storage = make()
    forge(monkeypatch, HOST, kw)
    with pytest.raises(RemoteMenuLockError):
        _start(menu, "/USB1/Backups", "cap")
    assert fake.connect_attempts == 0 and storage.calls == []


# -- a device whose menus offer no tape items ----------------------------------

def test_a_device_without_a_recorder_is_unsupported_not_idle(make, held):
    fake, menu, storage = make(tape=False, title=NO_TAPE_TITLE)
    with pytest.raises(ut.TapeUnsupportedError, match=NO_TAPE_PRODUCT) as err:
        ut.tape_require_supported(HOST, "/USB1/Backups", menu=menu)
    assert err.value.product == NO_TAPE_PRODUCT
    assert _enters(fake) == 0 and _typed(fake) == ""
    with pytest.raises(ut.TapeUnsupportedError):
        _start(menu, "/USB1/Backups", "cap")
    assert _enters(fake) == 0 and fake.files == {}


def test_a_device_with_a_recorder_is_supported(make, held):
    fake, menu, storage = make()
    assert "Ultimate 64 Elite" in ut.tape_require_supported(HOST, "/USB1/Backups", menu=menu)
    assert _enters(fake) == 0


def test_require_supported_refuses_temp_and_needs_the_lock(make, held):
    fake, menu, storage = make()
    with pytest.raises(ValueError):
        ut.tape_require_supported(HOST, "/Temp", menu=menu)
    assert fake.connect_attempts == 0
    held.release()
    with pytest.raises(RemoteMenuLockError):
        ut.tape_require_supported(HOST, "/USB1/Backups", menu=menu)
    assert fake.connect_attempts == 0
    assert held.acquire(timeout=5)


def test_a_tap_file_without_tape_actions_is_unsupported(make, held):
    fake, menu, storage = make(tape=False, title=NO_TAPE_TITLE)
    _, path = _put_tap(fake)
    with pytest.raises(ut.TapeUnsupportedError, match=NO_TAPE_PRODUCT):
        ut.tape_play(HOST, path, menu=menu)
    assert fake.all_commits() == []


def test_load_and_verify_on_an_unsupported_device_types_nothing(make, held):
    fake, menu, storage = make(tape=False, title=NO_TAPE_TITLE)
    prg, path = _put_tap(fake)
    t = _Transport()
    with pytest.raises(ut.TapeUnsupportedError):
        ut.tape_load_and_verify(t, HOST, path, prg, menu=menu, sleep=lambda s: None)
    assert t.log == [] and fake.all_commits() == []


# -- labels the driver does not know ------------------------------------------

def test_a_renamed_finish_item_raises_instead_of_reading_as_idle(make, held):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    fake.tape_renames = {FINISH: "Finish Recording"}
    before = _enters(fake)
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="Finish Recording"):
        ut.tape_status(HOST, menu=menu)
    with pytest.raises(Ultimate64RemoteMenuError, match="Finish Recording") as err:
        cap.finish()
    assert isinstance(err.value.__cause__, RemoteMenuUnexpectedScreenError)
    assert fake.recording == cap.path and _enters(fake) == before
    _still_held(fake, cap, err)


def test_an_unknown_extra_tape_item_stops_every_tape_call(make, held):
    fake, menu, storage = make(tape_extra_action="Rewind Tape")
    fake.playing = "/USB1/known.tap"
    for call in (lambda: ut.tape_status(HOST, menu=menu),
                 lambda: ut.tape_stop(HOST, menu=menu),
                 lambda: _start(menu, "/USB1/Backups", "cap")):
        with pytest.raises(RemoteMenuUnexpectedScreenError, match="Rewind Tape"):
            call()
    assert _enters(fake) == 0 and fake.playing == "/USB1/known.tap"


def test_stop_raises_when_finish_is_not_offered_but_the_file_is_still_open(make, held):
    """No Finish item, yet the file's length field is still zero with data
    after it or nothing at all: the recorder writes the length when it closes."""
    fake, menu, storage = make()
    cap = _started(fake, menu)
    _ended_elsewhere(fake, keep_file=True)
    before = _enters(fake)
    fake.files[cap.path] = rmf.TAP_HEADER + bytes([0x30]) * 512
    with pytest.raises(ut.TapeCaptureNotStoppedError, match="cap.tap"):
        cap.finish()
    fake.files[cap.path] = rmf.TAP_HEADER
    with pytest.raises(ut.TapeCaptureNotStoppedError):
        cap.finish()                     # the file check alone, repeated
    assert _enters(fake) == before and cap.result is None


# -- the name prompt ------------------------------------------------------------

@pytest.mark.parametrize("mode,exc", [
    ("none", RemoteMenuUnexpectedScreenError),
    ("prefilled:old", RemoteMenuUnexpectedScreenError),
    ("popup:Some message", ut.TapeMenuRejectedError),
], ids=["no-prompt", "prefilled", "popup-instead"])
def test_nothing_is_typed_unless_an_empty_prompt_opened(make, held, mode, exc):
    fake, menu, storage = make(capture_prompt=mode)
    with pytest.raises(exc) as err:
        _start(menu, "/USB1/Backups", "cap")
    assert err.value.enter_sent is False
    assert _typed(fake) == ""
    assert _enters(fake) == 1                # the one that chose the item; none after it
    assert fake.files == {} and fake.recording is None
    assert "o" not in [k for s in fake.sessions for k in s.keys]


def test_a_popup_instead_of_the_prompt_is_recorded_among_the_seen_messages(make, held):
    fake, menu, storage = make(capture_prompt="popup:Disk is write protected")
    with pytest.raises(ut.TapeMenuRejectedError):
        _start(menu, "/USB1/Backups", "cap")
    assert menu._seen_messages[-1] == "Disk is write protected"


def test_require_supported_reads_a_running_capture_as_supported(make, held):
    fake, menu, storage = make()
    fake.recording = "/USB1/x.tap"
    assert ut.tape_require_supported(HOST, "/USB1/Backups", menu=menu)


def test_a_popup_over_the_prompt_stops_the_typing(make, held):
    fake, menu, storage = make(popup_after_chars=(1, "Some device message"))
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="Some device message") as err:
        _start(menu, "/USB1/Backups", "foo")
    assert err.value.enter_sent is False
    assert _typed(fake) == "f"               # the next letter would have answered the popup
    assert _enters(fake) == 1 and fake.files == {}


def test_a_popup_before_the_committing_enter_stops_it(make, held):
    fake, menu, storage = make(popup_after_chars=(3, "Some device message"))
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="Some device message") as err:
        _start(menu, "/USB1/Backups", "cap")
    assert err.value.enter_sent is False
    assert _enters(fake) == 1 and fake.files == {} and fake.recording is None


@pytest.mark.parametrize("name", ["Ok", "No", "Nomad", "Yes", "All", "Cancel", "Okay"])
def test_a_name_that_starts_like_a_button_is_typed_in_full(make, held, name):
    fake, menu, storage = make()
    _start(menu, "/USB1/Backups", name)
    assert _typed(fake) == name
    assert fake.recording == f"/USB1/Backups/{name}.tap"


# -- tape_load_and_verify ---------------------------------------------------------

def test_a_start_that_cannot_be_confirmed_still_stops_the_tape(make, held, monkeypatch):
    """The ENTER was sent and the tape plays, but the confirming read fails."""
    fake, menu, storage = make()
    prg, path = _put_tap(fake)
    t = _Transport()
    real = ut.Ultimate64TapeMenu._poll_status

    def poll(self, want, what, timeout):
        if what.startswith("Start Tape"):
            raise RemoteMenuVerifyError("slow menu", enter_sent=True)
        return real(self, want, what, timeout)

    monkeypatch.setattr(ut.Ultimate64TapeMenu, "_poll_status", poll)
    with pytest.raises(RemoteMenuVerifyError):
        ut.tape_load_and_verify(t, HOST, path, prg, menu=menu, sleep=lambda s: None)
    assert ("Start Tape", "/USB1/") in fake.all_commits()
    assert fake.playing is None                  # stopped on the way out
    assert "read" not in [e[0] for e in t.log]


@pytest.mark.parametrize("kw", [
    {"found_pause": -1.0}, {"margin": -0.1}, {"found_pause": float("nan")},
    {"margin": float("inf")}, {"clock_hz": 0}, {"clock_hz": -985248},
    {"clock_hz": float("nan")}, {"clock_hz": float("inf")}, {"found_pause": "3"},
])
def test_a_wait_that_could_end_early_is_refused_before_any_contact(make, held, kw):
    fake, menu, storage = make()
    prg, path = _put_tap(fake)
    t = _Transport()
    with pytest.raises(ValueError):
        ut.tape_load_and_verify(t, HOST, path, prg, menu=menu, sleep=lambda s: None, **kw)
    assert t.log == [] and storage.calls == [] and fake.connect_attempts == 0


# ---------------------------------------------------------------------------
# Round 3 (PR #589 review): "no tape items offered" against "directory not writable"
# ---------------------------------------------------------------------------

def test_a_player_without_a_capture_item_means_the_directory_is_not_writable(make, held):
    fake, menu, storage = make(readonly_paths=("/USB1/Backups/",))
    _, path = _put_tap(fake)
    with pytest.raises(ut.TapeCaptureNotOfferedError, match="/USB1/Backups") as err:
        ut.tape_require_supported(HOST, "/USB1/Backups", tap_path=path, menu=menu)
    assert not isinstance(err.value, ut.TapeUnsupportedError)
    assert "Ultimate 64 Elite" in err.value.product
    assert fake.all_commits() == [] and fake.playing is None and _typed(fake) == ""


def test_no_capture_item_and_no_player_is_unsupported(make, held):
    fake, menu, storage = make(tape=False, title=NO_TAPE_TITLE)
    _, path = _put_tap(fake)
    with pytest.raises(ut.TapeUnsupportedError):
        ut.tape_require_supported(HOST, "/USB1/Backups", tap_path=path, menu=menu)
    assert fake.all_commits() == []


def test_without_a_tap_to_ask_the_two_cases_stay_one_error(make, held):
    fake, menu, storage = make(readonly_paths=("/USB1/Backups/",))
    with pytest.raises(ut.TapeUnsupportedError, match="not writable"):
        ut.tape_require_supported(HOST, "/USB1/Backups", menu=menu)


def test_a_supported_writable_directory_does_not_open_the_tap(make, held):
    fake, menu, storage = make()
    _, path = _put_tap(fake)
    assert ut.tape_require_supported(HOST, "/USB1/Backups", tap_path=path, menu=menu)
    assert _enters(fake) == 0


def test_a_malformed_tap_path_is_refused_before_any_connection(make, held):
    fake, menu, storage = make()
    with pytest.raises(RemoteMenuNotFoundError):
        ut.tape_require_supported(HOST, "/USB1/Backups", tap_path="USB1/known.tap", menu=menu)
    assert fake.connect_attempts == 0


# ---------------------------------------------------------------------------
# One session per capture (GideonZ/1541ultimate#1166)
# ---------------------------------------------------------------------------

def _wait(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "the fake did not get there in time"
        time.sleep(0.01)


def _keys(fake, index):
    return list(fake.sessions[index].keys)


def _still_held(fake, cap, err):
    """A refusal on a connected session: the capture still records, and the
    session that started it was not closed over it."""
    gc.collect()
    time.sleep(0.2)                         # an ended session would have shown by now
    owner = fake.capture_started_by
    assert fake.recording == cap.path
    assert fake.orphaned_captures == [] and not fake.sessions[owner].ended
    assert type(err.value).__name__ == "TapeCaptureSessionStuckError"
    assert err.value.path == cap.path
    assert cap.state == "stuck" and cap.session_open()
    assert ut.tape_capture_in_progress(HOST) is cap
    # It is not driven again: no key, no new connection.
    keys, sessions = _keys(fake, owner), len(fake.sessions)
    with pytest.raises(ut.TapeCaptureSessionStuckError):
        cap.finish()
    assert _keys(fake, owner) == keys and len(fake.sessions) == sessions


def test_the_capture_is_finished_by_the_session_that_started_it(make, held):
    fake, menu, storage = make(capture_data=bytes([0x30]) * 100)
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    assert owner is not None and cap.session_open()
    # Status reads in between use sessions of their own and choose nothing.
    assert ut.tape_status(HOST, menu=menu).recording
    assert ut.tape_status(HOST, menu=menu).recording
    assert fake.recorder_ui == owner and not fake.sessions[owner].ended
    sess = cap._sess                        # held, so that only close() ends the connection
    res = cap.finish()
    assert res.status == "ok" and cap.state == "finished"
    assert sess.closed and ut.tape_capture_in_progress(HOST) is None
    assert fake.capture_finished_by == owner
    assert [i for i, s in enumerate(fake.sessions) if s.commits] == [owner]
    _wait(lambda: fake.sessions[owner].ended)
    assert fake.sessions[owner].closed_by_client
    # No capture was ever recording behind an ended session, and the
    # recorder never reached for one.
    assert fake.orphaned_captures == [] and fake.dead_ui_uses == []
    assert not cap.session_open()
    assert cap.finish() is res                      # nothing more is sent
    assert fake.all_commits().count((f"Tape/{FINISH}", "tasks")) == 1


def test_the_with_block_starts_on_entry_and_finishes_on_exit(make, held):
    fake, menu, storage = make(capture_data=bytes([0x30]) * 8)
    with ut.tape_capture(HOST, "/USB1/Backups", "cap", menu=menu) as cap:
        assert cap.state == "recording" and fake.recording == cap.path
        owner = fake.capture_started_by
    assert cap.result is not None and cap.result.status == "ok"
    assert fake.recording is None and fake.capture_finished_by == owner
    assert fake.orphaned_captures == []


def test_a_body_that_raises_still_finishes_on_the_same_session(make, held):
    fake, menu, storage = make()
    with pytest.raises(KeyError, match="boom"):
        with ut.tape_capture(HOST, "/USB1/Backups", "cap", menu=menu) as cap:
            owner = fake.capture_started_by
            raise KeyError("boom")
    assert fake.recording is None and fake.capture_finished_by == owner
    assert cap.state == "finished" and cap.result.was_recording
    assert fake.orphaned_captures == []


def test_a_dropped_session_is_reported_and_no_other_session_finishes(make, held):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    sess = cap._sess
    fake.drop_session(owner)
    _wait(lambda: fake.sessions[owner].ended)
    assert not cap.session_open()
    sessions_before = len(fake.sessions)
    storage.calls.clear()
    with pytest.raises(ut.TapeCaptureSessionLostError, match="1541ultimate#1167") as err:
        cap.finish()
    assert err.value.path == cap.path and err.value.enter_sent is False
    assert sess.closed and ut.tape_capture_in_progress(HOST) is None
    # The capture is still running and nobody chose Finish, from any session.
    assert fake.recording == cap.path
    assert (f"Tape/{FINISH}", "tasks") not in fake.all_commits()
    assert len(fake.sessions) == sessions_before and storage.calls == []
    assert cap.state == "lost" and cap.result is None
    with pytest.raises(Ultimate64RemoteMenuError, match="'lost'"):
        cap.finish()
    assert len(fake.sessions) == sessions_before
    # What the drop itself left behind on 9709c50b2: recording, behind an ended session.
    assert fake.orphaned_captures == [cap.path]


def test_a_body_exception_wins_over_a_lost_session_and_nothing_else_finishes(make, held):
    fake, menu, storage = make()
    with pytest.raises(KeyError, match="boom") as err:
        with ut.tape_capture(HOST, "/USB1/Backups", "cap", menu=menu) as cap:
            fake.drop_session(fake.capture_started_by)
            _wait(lambda: fake.sessions[fake.capture_started_by].ended)
            raise KeyError("boom")
    assert cap.state == "lost" and fake.recording == cap.path
    assert (f"Tape/{FINISH}", "tasks") not in fake.all_commits()
    assert any("also failed" in n for n in err.value.__notes__)


def test_a_finish_without_the_lock_sends_nothing_and_keeps_the_session(make, held, monkeypatch):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    keys = _keys(fake, owner)
    sessions = len(fake.sessions)
    held.release()
    try:
        with pytest.raises(RemoteMenuLockError):
            cap.finish()
        with pytest.raises(RemoteMenuLockError):
            menu.finish_capture(cap._sess, cap.path)        # the driver's own gate
        with monkeypatch.context() as m:
            # The lock goes between the handle's gate and the driver's.
            m.setattr(ut, "_require_lock", lambda *a, **kw: None)
            with pytest.raises(RemoteMenuLockError):
                cap.finish()
        time.sleep(0.2)
        assert _keys(fake, owner) == keys and len(fake.sessions) == sessions
        assert not fake.sessions[owner].ended and cap.state == "recording"
        assert fake.recording == cap.path and fake.orphaned_captures == []
        assert ut.tape_capture_in_progress(HOST) is cap
    finally:
        assert held.acquire(timeout=5)
    assert cap.session_open()
    res = cap.finish()                                      # the same session, later
    assert res.was_recording and fake.capture_finished_by == owner
    assert fake.orphaned_captures == []


def test_a_capture_error_during_the_capture_is_answered_and_raised(make, held):
    fake, menu, storage = make(capture_data=bytes([0x30]) * 4)
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    fake.fail_capture()                 # the recorder's task: stop, close, popup
    time.sleep(0.2)                     # ... which it has drawn before the finish begins
    enters = _enters(fake)
    with pytest.raises(ut.TapeCaptureFailedError) as err:
        cap.finish()
    assert err.value.popup == rmf.TAPE_ERROR
    # Answered once, on the session that started the capture, before anything else.
    after_start = _keys(fake, owner)[_keys(fake, owner).index("ENTER", 0):]
    assert after_start.count("o") == 1
    assert [k for i, s in enumerate(fake.sessions) if i != owner for k in s.keys].count("o") == 0
    assert _enters(fake) == enters                     # no Finish: nothing was recording
    assert fake.dead_ui_uses == []                     # the popup had a live session
    res = err.value.result
    assert res is cap.result and res.capture_error == rmf.TAPE_ERROR
    assert (res.status, res.was_recording, res.ok) == ("ok", False, False)
    assert cap.state == "finished"
    with pytest.raises(ut.TapeCaptureFailedError):
        cap.finish()                                   # still an error, nothing resent
    assert _keys(fake, owner).count("o") == 1


def test_a_capture_error_shown_after_finish_is_answered_and_raised(make, held):
    fake, menu, storage = make(finish_popup=rmf.TAPE_ERROR)
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    with pytest.raises(ut.TapeCaptureFailedError) as err:
        cap.finish()
    assert err.value.popup == rmf.TAPE_ERROR and err.value.result.was_recording
    assert _keys(fake, owner).count("o") == 1 and fake.capture_finished_by == owner


def test_an_error_popup_that_stays_after_one_ok_is_not_answered_again(make, held, monkeypatch):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    fake.fail_capture()
    time.sleep(0.2)
    keys = _keys(fake, owner)
    # The key does not reach the popup (on the firmware another task may read it).
    monkeypatch.setattr(rmf._Session, "key", lambda self, name: self.log.keys.append(name))
    with pytest.raises(Ultimate64RemoteMenuError, match="not pressing again") as err:
        cap.finish()
    assert _keys(fake, owner) == keys + ["o"]
    monkeypatch.undo()
    assert fake.orphaned_captures == [] and not fake.sessions[owner].ended
    assert type(err.value).__name__ == "TapeCaptureSessionStuckError" and cap.state == "stuck"


@pytest.mark.parametrize("text,buttons", [("Something else", ("Ok",)),
                                          (rmf.TAPE_ERROR, ("Yes", "No"))])
def test_any_other_popup_on_the_session_stops_the_finish_without_a_key(make, held, text, buttons):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    fake.popup_on_session(owner, text, buttons)
    time.sleep(0.2)
    keys = _keys(fake, owner)
    with pytest.raises(Ultimate64RemoteMenuError) as err:
        cap.finish()
    assert isinstance(err.value.__cause__, RemoteMenuUnexpectedScreenError)
    assert _keys(fake, owner) == keys                  # not one key after the popup
    assert (f"Tape/{FINISH}", "tasks") not in fake.all_commits()
    _still_held(fake, cap, err)
    held_open = cap._sess
    cap.abandon()                                      # the one explicit close
    assert held_open.closed and cap.state == "lost"
    _wait(lambda: fake.sessions[owner].ended)
    assert fake.orphaned_captures == [cap.path]
    assert ut.tape_capture_in_progress(HOST) is None


def test_a_session_that_no_longer_answers_is_lost_and_the_key_is_not_resent(make, held):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    fake.task_key_ignored = True
    sent = _keys(fake, owner).count("F5")
    with pytest.raises(Ultimate64RemoteMenuError, match="opened no task menu") as err:
        cap.finish()
    assert _keys(fake, owner).count("F5") == sent + 1
    _still_held(fake, cap, err)
    assert _keys(fake, owner).count("F5") == sent + 1


def test_nothing_is_read_over_ftp_until_the_finish_has_been_chosen(make, held, monkeypatch):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    seen = []
    monkeypatch.setattr(ut, "storage_list_dir", lambda host, path, **kw: (
        seen.append(("list", fake.recording)), storage.list_dir(host, path))[1])
    monkeypatch.setattr(ut, "storage_get_file", lambda host, path, **kw: (
        seen.append(("get", fake.recording)), storage.get_file(host, path))[1])
    assert cap.session_open() and seen == []
    cap.finish()
    assert seen == [("list", None), ("get", None)]


def test_an_unconfirmed_start_is_finished_by_its_own_session(make, held, monkeypatch):
    """Fresh connections cannot confirm the capture, but it is running: the
    starting session finishes it instead of closing over it."""
    fake, menu, storage = make()
    real = menu.tape_status
    calls = []

    def status():
        calls.append(fake.recording)
        if fake.recording is not None and len(calls) > 1:
            raise ut._rm.RemoteMenuConnectError("Too many connections")
        return real()

    monkeypatch.setattr(menu, "tape_status", status)
    cap = ut.tape_capture(HOST, "/USB1/Backups", "cap", verify_timeout=0.2, menu=menu)
    with pytest.raises(RemoteMenuVerifyError, match="it was chosen") as err:
        cap.start()
    assert err.value.enter_sent is True
    assert fake.recording is None
    assert fake.capture_finished_by == fake.capture_started_by is not None
    assert fake.orphaned_captures == [] and cap._sess is None


def test_abandon_closes_the_session_and_says_so(make, held, caplog):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    held_open = cap._sess               # so that only close() can end the connection
    with caplog.at_level("WARNING"):
        cap.abandon()
    assert held_open is not None
    assert cap.state == "lost" and "1541ultimate#1166" in caplog.text
    _wait(lambda: fake.sessions[owner].ended)
    assert fake.recording == cap.path and fake.orphaned_captures == [cap.path]


def test_an_orphaned_capture_can_be_finished_from_a_new_session_on_request(make, held,
                                                                           monkeypatch):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    fake.drop_session(owner)
    _wait(lambda: fake.sessions[owner].ended)
    with pytest.raises(ut.TapeCaptureSessionLostError):
        cap.finish()
    assert fake.recording == cap.path
    opened, real_open = [], menu._open
    # Kept referenced, so that only close() can end a connection.
    monkeypatch.setattr(menu, "_open", lambda op: opened.append(real_open(op)) or opened[-1])
    was_recording, popup, error = menu.finish_orphaned_capture()
    assert (was_recording, popup, error) == (True, rmf.TAPE_STOPPED, None)
    assert opened and all(s.closed for s in opened)
    _wait(lambda: all(s.ended for s in fake.sessions))
    assert fake.recording is None and fake.capture_finished_by != owner
    # A Finish that brings its own session replaces the stored one before using it.
    assert fake.dead_ui_uses == []


def test_a_handle_is_started_once(make, held):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    sessions = len(fake.sessions)
    with pytest.raises(Ultimate64RemoteMenuError, match="already started"):
        cap.start()
    assert len(fake.sessions) == sessions
    cap.finish()


def test_the_file_check_alone_also_needs_the_lock(make, held):
    """A finish that only repeats the file check opens no session, so the
    driver's gate is not in its way: the handle's own is."""
    fake, menu, storage = make()
    cap = _started(fake, menu)
    _ended_elsewhere(fake, keep_file=True)
    with pytest.raises(ut.TapeCaptureNotStoppedError):
        cap.finish()
    storage.calls.clear()
    held.release()
    try:
        with pytest.raises(RemoteMenuLockError):
            cap.finish()
        assert storage.calls == []
    finally:
        assert held.acquire(timeout=5)


def test_a_session_that_does_not_show_the_browser_gets_no_task_key(make, held):
    """The task key means something else outside the browser, so it is sent
    only when the browser shows."""
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    cap._sess.press("ENTER")            # a context menu is now open on the session
    keys = _keys(fake, owner)
    with pytest.raises(Ultimate64RemoteMenuError, match="does not show the browser") as err:
        cap.finish()
    assert _keys(fake, owner) == keys
    _still_held(fake, cap, err)


# ---------------------------------------------------------------------------
# The start never leaves a capture recording behind a closed session
# ---------------------------------------------------------------------------

def _no_orphan(fake):
    gc.collect()
    time.sleep(0.2)                         # an ended session would have shown by now
    assert fake.orphaned_captures == []


def test_an_interrupt_while_the_start_is_confirmed_finishes_on_the_starting_session(
        make, held, monkeypatch):
    fake, menu, storage = make()

    def interrupted(what, verify_timeout=None):
        assert fake.recording is not None           # the capture is running by now
        raise KeyboardInterrupt

    monkeypatch.setattr(menu, "confirm_recording", interrupted)
    with pytest.raises(KeyboardInterrupt):
        with ut.tape_capture(HOST, "/USB1/Backups", "cap", menu=menu):
            raise AssertionError("the block must not run")
    _no_orphan(fake)
    assert fake.recording is None
    assert fake.capture_finished_by == fake.capture_started_by is not None


def test_an_interrupt_right_after_the_names_enter_does_not_close_over_the_capture(
        make, held, monkeypatch):
    fake, menu, storage = make()
    real, calls = menu._await_popup, []

    def await_popup(sess, timeout, *, expected):
        calls.append(expected)
        if len(calls) == 1:                         # the read that follows the name's ENTER
            _wait(lambda: fake.recording is not None)
            raise KeyboardInterrupt
        return real(sess, timeout, expected=expected)

    monkeypatch.setattr(menu, "_await_popup", await_popup)
    with pytest.raises(KeyboardInterrupt):
        with ut.tape_capture(HOST, "/USB1/Backups", "cap", menu=menu):
            raise AssertionError("the block must not run")
    _no_orphan(fake)
    assert fake.recording is None
    assert fake.capture_finished_by == fake.capture_started_by is not None


def test_a_lock_lost_while_the_start_is_confirmed_keeps_the_session_open(
        make, held, monkeypatch):
    fake, menu, storage = make()

    def lock_gone(what, verify_timeout=None):
        held.release()
        raise RemoteMenuLockError("the lock went away")

    monkeypatch.setattr(menu, "confirm_recording", lock_gone)
    try:
        with pytest.raises(RemoteMenuLockError):
            with ut.tape_capture(HOST, "/USB1/Backups", "cap", menu=menu):
                raise AssertionError("the block must not run")
        owner = fake.capture_started_by
        _no_orphan(fake)                            # nobody holds the handle; it is not collected
        assert fake.recording == "/USB1/Backups/cap.tap" and not fake.sessions[owner].ended
        assert (f"Tape/{FINISH}", "tasks") not in fake.all_commits()
    finally:
        assert held.acquire(timeout=5)
    cap = ut.tape_capture_in_progress(HOST)
    assert cap is not None and cap.state == "recording" and cap.session_open()
    res = cap.finish()                              # the same session, once the lock is back
    assert res.was_recording and fake.capture_finished_by == owner
    assert fake.orphaned_captures == [] and ut.tape_capture_in_progress(HOST) is None


def test_a_popup_over_a_capture_that_did_start_leaves_the_session_open(make, held):
    """A popup after the name's ENTER is not proof that nothing records."""
    fake, menu, storage = make(capture_message="Disk B changed")
    cap = ut.tape_capture(HOST, "/USB1/Backups", "cap", menu=menu)
    with pytest.raises(ut.TapeMenuRejectedError) as err:
        cap.start()
    assert err.value.popup == "Disk B changed"
    _no_orphan(fake)
    owner = fake.capture_started_by
    assert fake.recording == cap.path and not fake.sessions[owner].ended
    assert cap.state == "stuck" and ut.tape_capture_in_progress(HOST) is cap
    assert "o" not in _keys(fake, owner)            # the popup was not answered


def test_an_interrupt_during_the_finish_leaves_the_session_open(make, held, monkeypatch):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by

    def interrupted(*a, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(menu, "_finish_on", interrupted)
    with pytest.raises(KeyboardInterrupt):
        cap.finish()
    _no_orphan(fake)
    assert fake.recording == cap.path and not fake.sessions[owner].ended
    assert cap.state == "stuck"


def test_the_stopped_popup_followed_by_the_error_popup_are_both_answered(make, held):
    fake, menu, storage = make(finish_error_follows=True)
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    with pytest.raises(ut.TapeCaptureFailedError) as err:
        cap.finish()
    assert err.value.popup == rmf.TAPE_ERROR
    assert err.value.result.popup == rmf.TAPE_STOPPED and err.value.result.was_recording
    assert _keys(fake, owner).count("o") == 2       # one each, on the capture's session
    assert fake.recording is None and fake.orphaned_captures == []


def test_a_capture_whose_session_this_process_holds_is_not_finished_as_an_orphan(make, held):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    sessions = len(fake.sessions)
    with pytest.raises(Ultimate64RemoteMenuError, match=r"not\s+orphaned"):
        menu.finish_orphaned_capture()
    assert len(fake.sessions) == sessions and fake.recording == cap.path
    res = cap.finish()
    assert res.was_recording and fake.capture_finished_by == owner


def test_a_body_exception_with_the_lock_gone_leaves_the_capture_held_and_says_so(make, held):
    fake, menu, storage = make()
    try:
        with pytest.raises(KeyError, match="boom") as err:
            with ut.tape_capture(HOST, "/USB1/Backups", "cap", menu=menu) as cap:
                held.release()
                raise KeyError("boom")
        owner = fake.capture_started_by
        _no_orphan(fake)
        assert cap.state == "recording" and not fake.sessions[owner].ended
        assert fake.recording == cap.path
        # The note tells the caller which of the two it is: still recording, session kept.
        assert any("STILL RECORDING" in n for n in err.value.__notes__)
    finally:
        assert held.acquire(timeout=5)
    assert cap.finish().was_recording and fake.capture_finished_by == owner


def test_a_session_that_ends_while_it_is_driven_to_finish_is_lost_not_stuck(make, held,
                                                                           monkeypatch):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    sess, real = cap._sess, menu._open_tape

    def open_tape(s, what):
        fake.drop_session(owner)                    # after the first read found it alive
        _wait(lambda: fake.sessions[owner].ended)
        return real(s, what)

    monkeypatch.setattr(menu, "_open_tape", open_tape)
    with pytest.raises(ut.TapeCaptureSessionLostError) as err:
        cap.finish()
    assert sess.closed and cap.state == "lost" and err.value.enter_sent is False
    assert ut.tape_capture_in_progress(HOST) is None


# ---------------------------------------------------------------------------
# After the Finish ENTER: sent once, whatever fails next
# ---------------------------------------------------------------------------

def _finish_enters(fake):
    return fake.all_commits().count((f"Tape/{FINISH}", "tasks"))


def _lose_the_lock_after_the_finish_enter(menu, held, monkeypatch):
    real = menu._finish_on

    def finish_on(*a, **kw):
        out = real(*a, **kw)
        held.release()                              # before the fresh-connection check
        return out

    monkeypatch.setattr(menu, "_finish_on", finish_on)


def test_a_lock_lost_after_the_finish_enter_is_not_reported_as_nothing_sent(make, held,
                                                                           monkeypatch):
    fake, menu, storage = make(capture_data=bytes([0x30]) * 8)
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    try:
        with monkeypatch.context() as m:
            _lose_the_lock_after_the_finish_enter(menu, held, m)
            with pytest.raises(Ultimate64RemoteMenuError) as err:
                cap.finish()
        assert not isinstance(err.value, RemoteMenuLockError)
        assert err.value.enter_sent is True and cap.state == "stuck"
        assert not fake.sessions[owner].ended and _finish_enters(fake) == 1
    finally:
        assert held.acquire(timeout=5)
    # The Finish did take: a fresh connection says so, and only then is the
    # session closed. No second Finish.
    res = cap.finish()
    assert res.was_recording and res.status == "ok" and cap.state == "finished"
    assert _finish_enters(fake) == 1 and fake.orphaned_captures == []
    _wait(lambda: fake.sessions[owner].ended)


def test_a_finish_that_did_not_take_is_never_sent_again_after_a_lost_lock(make, held,
                                                                         monkeypatch):
    fake, menu, storage = make()
    cap = _started(fake, menu, verify_timeout=0.2)
    owner = fake.capture_started_by
    fake.commit_takes_effect = False
    try:
        with monkeypatch.context() as m:
            _lose_the_lock_after_the_finish_enter(menu, held, m)
            with pytest.raises(Ultimate64RemoteMenuError) as err:
                cap.finish()
        assert err.value.enter_sent is True
    finally:
        assert held.acquire(timeout=5)
    with pytest.raises(ut.TapeCaptureSessionStuckError):
        cap.finish()                                # still recording: not driven again
    assert _finish_enters(fake) == 1                # exactly one Finish ENTER, ever
    assert fake.recording == cap.path and not fake.sessions[owner].ended
    assert fake.orphaned_captures == [] and cap.state == "stuck"


@pytest.mark.parametrize("took", [True, False, None], ids=["took", "did-not-take", "unreadable"])
def test_a_failure_after_the_finish_enter_closes_only_once_nothing_records(make, held,
                                                                         monkeypatch, took):
    """*took* ``None``: the Finish took, but no fresh connection can say so."""
    fake, menu, storage = make(capture_data=bytes([0x30]) * 8)
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    sess = cap._sess
    fake.commit_takes_effect = took is not False

    def refuse(s, popup, what):
        if took is None:
            def unreadable():
                raise ut._rm.RemoteMenuConnectError("Too many connections")
            monkeypatch.setattr(menu, "tape_status", unreadable)
        raise RemoteMenuUnexpectedScreenError("the popup is still showing")

    monkeypatch.setattr(menu, "_answer_recorder_popup", refuse)
    with pytest.raises(Ultimate64RemoteMenuError, match="still showing") as err:
        cap.finish()
    assert err.value.enter_sent is True and _finish_enters(fake) == 1
    gc.collect()
    if took:
        # Nothing records (a fresh connection said so): a session left open
        # on the recorder's popup would only be in the recorder's way.
        assert sess.closed and cap.state == "finished"
        _wait(lambda: fake.sessions[owner].ended)
        assert cap.finish().was_recording           # the file check alone
    else:
        assert not sess.closed and cap.state == "stuck"
        assert isinstance(err.value, ut.TapeCaptureSessionStuckError)
        assert not fake.sessions[owner].ended
    assert fake.orphaned_captures == [] and _finish_enters(fake) == 1


# ---------------------------------------------------------------------------
# The captures this process holds
# ---------------------------------------------------------------------------

def test_a_popup_at_the_start_with_an_unreadable_status_leaves_the_session_open(
        make, held, monkeypatch):
    fake, menu, storage = make(capture_error="DISK FULL")     # nothing records, but who knows
    real, calls = menu.tape_status, []

    def status():
        calls.append(1)
        if len(calls) > 1:                          # the read after the popup
            raise ut._rm.RemoteMenuConnectError("Too many connections")
        return real()

    monkeypatch.setattr(menu, "tape_status", status)
    cap = ut.tape_capture(HOST, "/USB1/Backups", "cap", menu=menu)
    with pytest.raises(ut.TapeMenuRejectedError):
        cap.start()
    _no_orphan(fake)
    assert cap.state == "stuck" and cap.session_open()
    assert not any(s.ended for s in fake.sessions if s.commits)
    assert ut.tape_capture_in_progress(HOST) is cap


def test_a_second_capture_is_refused_before_any_connection_while_one_is_held(make, held):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    sessions = len(fake.sessions)
    storage.calls.clear()
    other = ut.tape_capture(HOST, "/USB1/Backups", "cap2", menu=menu)
    with pytest.raises(Ultimate64RemoteMenuError, match="already holds"):
        other.start()
    assert len(fake.sessions) == sessions and storage.calls == [] and other.state == "new"
    assert ut.tape_capture_in_progress(HOST) is cap
    assert cap.finish().was_recording


def test_a_held_capture_is_found_under_every_spelling_of_its_device(make, tmp_path,
                                                                    monkeypatch):
    from c64_test_harness.backends import device_aliases

    monkeypatch.setenv("C64_DEVICE_ALIASES", "abc123=127.0.0.1,localhost")
    device_aliases._reset_alias_cache()
    lock = DeviceLock(HOST, lock_dir=tmp_path / "locks", heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    try:
        fake, menu, storage = make()
        cap = _started(fake, menu)
        owner = fake.capture_started_by
        sessions = len(fake.sessions)
        for spelling in ("localhost", "LOCALHOST", "http://127.0.0.1/", HOST):
            assert ut.tape_capture_in_progress(spelling) is cap
        alias = ut.Ultimate64TapeMenu("localhost", port=menu.port, timing=FAST,
                                      connector=fake.connector)
        with pytest.raises(Ultimate64RemoteMenuError, match=r"not\s+orphaned"):
            alias.finish_orphaned_capture()
        other = ut.tape_capture("localhost", "/USB1/Backups", "cap2", menu=alias)
        with pytest.raises(Ultimate64RemoteMenuError, match="already holds"):
            other.start()
        assert len(fake.sessions) == sessions and fake.recording == cap.path
        assert cap.finish().was_recording and fake.capture_finished_by == owner
        assert ut.tape_capture_in_progress("localhost") is None
    finally:
        for held_cap in list(ut._HELD.values()):
            held_cap.abandon()
        lock.release()
        device_aliases._reset_alias_cache()


def test_a_forked_child_does_not_inherit_the_held_capture(make, held):
    import os
    import warnings

    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    # Stands for a session the parent left open under the recorder's popup.
    ut._LEFT_OPEN[ut._held_key(HOST)] = [object()]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")         # fork in a process with threads
            pid = os.fork()
        if pid == 0:
            # The child: it must not find, and so cannot drive, the parent's
            # sessions. Whatever happens, it leaves here and runs no more tests.
            code = 4
            try:
                code = (3 if ut.tape_capture_in_progress(HOST) is not None
                        else 5 if ut._LEFT_OPEN else 0)
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert len(ut._LEFT_OPEN) == 1              # the parent's own is untouched
    finally:
        ut._LEFT_OPEN.clear()
    # The parent still holds it, and the connection is still up.
    assert ut.tape_capture_in_progress(HOST) is cap and cap.session_open()
    assert not fake.sessions[owner].ended
    assert cap.finish().was_recording


# ---------------------------------------------------------------------------
# The recorder's own popup: never closed over, and a failed capture stays failed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kw,oks", [({"finish_error_follows": True}, 2),
                                    ({"finish_popup": rmf.TAPE_ERROR}, 1)],
                         ids=["stopped-then-error", "error-alone"])
def test_an_error_popup_that_stays_after_finish_is_not_closed_over_and_is_not_ok(
        make, held, kw, oks):
    """The Finish took, the recorder then reported an error, and the one
    ``o`` for that popup did not reach it."""
    fake, menu, storage = make(error_popup_ignores_ok=True,
                               capture_data=bytes([0x30]) * 8, **kw)
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    with pytest.raises(Ultimate64RemoteMenuError, match="not pressing again") as err:
        cap.finish()
    _no_orphan(fake)
    # Nothing records any more, but the recorder's popup is on the session:
    # the harness does not close the session under it.
    assert fake.recording is None and not fake.sessions[owner].ended
    assert cap.state == "stuck" and cap.session_open()
    assert err.value.enter_sent is True and err.value.capture_error == rmf.TAPE_ERROR
    for _ in range(2):                              # however often it is asked
        with pytest.raises(ut.TapeCaptureFailedError) as failed:
            cap.finish()
        assert failed.value.popup == rmf.TAPE_ERROR and failed.value.session_open is True
        res = failed.value.result
        assert res.capture_error == rmf.TAPE_ERROR and not res.ok and res.was_recording
    gc.collect()
    time.sleep(0.2)
    assert not fake.sessions[owner].ended and cap.state == "stuck"
    assert _keys(fake, owner).count("o") == oks and _finish_enters(fake) == 1
    held_open = cap._sess
    cap.abandon()                                   # the caller's call, and only the caller's
    assert held_open.closed


def test_an_error_answered_before_a_later_failure_still_fails_the_capture(make, held,
                                                                         monkeypatch):
    """The error popup was read and answered, then something else failed
    after the Finish ENTER. The session may be closed (nothing records, no
    recorder popup is up); the capture is still a failed one."""
    fake, menu, storage = make(finish_popup=rmf.TAPE_ERROR)
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    real = menu._answer_recorder_popup

    def answer_then_fail(sess, popup, what):
        real(sess, popup, what)
        raise RemoteMenuUnexpectedScreenError("something else went wrong")

    monkeypatch.setattr(menu, "_answer_recorder_popup", answer_then_fail)
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="something else"):
        cap.finish()
    _wait(lambda: fake.sessions[owner].ended)       # closed: nothing records, no popup
    assert cap.state == "finished"
    with pytest.raises(ut.TapeCaptureFailedError) as failed:
        cap.finish()
    assert failed.value.popup == rmf.TAPE_ERROR and not failed.value.result.ok


def test_a_lock_lost_at_the_check_after_a_post_enter_failure_is_not_nothing_sent(
        make, held, monkeypatch):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by

    def lose_the_lock(sess, popup, what):
        held.release()
        raise RemoteMenuUnexpectedScreenError("the popup is still showing")

    try:
        with monkeypatch.context() as m:
            m.setattr(menu, "_answer_recorder_popup", lose_the_lock)
            with pytest.raises(Ultimate64RemoteMenuError) as err:
                cap.finish()
        assert isinstance(err.value, ut.TapeCaptureSessionStuckError)
        assert err.value.enter_sent is True and cap.state == "stuck"
        assert not fake.sessions[owner].ended
    finally:
        assert held.acquire(timeout=5)
    assert cap.finish().was_recording               # settled by a fresh connection
    assert _finish_enters(fake) == 1


def test_an_interrupt_after_the_finish_enter_can_still_be_settled_and_never_resends(
        make, held, monkeypatch):
    fake, menu, storage = make(capture_data=bytes([0x30]) * 8)
    cap = _started(fake, menu)
    owner = fake.capture_started_by

    def interrupted(sess, timeout, *, expected):
        _wait(lambda: fake.recording is None)       # the Finish has taken
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(menu, "_await_popup", interrupted)
        with pytest.raises(KeyboardInterrupt):
            cap.finish()
    _no_orphan(fake)
    assert cap.state == "stuck" and not fake.sessions[owner].ended
    res = cap.finish()                              # a fresh connection: nothing records
    assert res.was_recording and res.status == "ok" and cap.state == "finished"
    assert _finish_enters(fake) == 1


def test_an_interrupt_before_the_finish_enter_is_never_settled_by_a_status_read(
        make, held, monkeypatch):
    fake, menu, storage = make()
    cap = _started(fake, menu)

    def interrupted(sess, label, what):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(menu, "_highlight", interrupted)
        with pytest.raises(KeyboardInterrupt):
            cap.finish()
    fake.recording = None                           # even if nothing records by now
    sessions = len(fake.sessions)
    with pytest.raises(ut.TapeCaptureSessionStuckError):
        cap.finish()
    assert len(fake.sessions) == sessions and _finish_enters(fake) == 0


def test_an_orphan_finish_does_not_close_its_session_under_the_recorders_popup(make, held):
    fake, menu, storage = make(finish_error_follows=True, error_popup_ignores_ok=True)
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    fake.drop_session(owner)
    _wait(lambda: fake.sessions[owner].ended)
    with pytest.raises(ut.TapeCaptureSessionLostError):
        cap.finish()
    with pytest.raises(Ultimate64RemoteMenuError, match="not pressing again"):
        menu.finish_orphaned_capture()
    gc.collect()
    time.sleep(0.2)
    finisher = fake.capture_finished_by
    assert finisher != owner and not fake.sessions[finisher].ended
    # One "o" for the stopped popup, one for the error popup, and no more:
    # the popup that stayed is not answered a second time on the way out.
    assert _keys(fake, finisher).count("o") == 2
    _close_left_open()


def test_the_recorders_error_popup_at_a_start_is_not_closed_over(make, held):
    """Nothing records, but that popup is not the starting command's own."""
    fake, menu, storage = make(capture_error=rmf.TAPE_ERROR)
    cap = ut.tape_capture(HOST, "/USB1/Backups", "cap", menu=menu)
    with pytest.raises(ut.TapeMenuRejectedError):
        cap.start()
    gc.collect()
    time.sleep(0.2)
    assert fake.recording is None and cap.state == "stuck" and cap.session_open()
    assert not any(s.ended for s in fake.sessions if s.commits)


def test_an_answered_error_survives_a_lock_lost_before_the_check(make, held, monkeypatch):
    """Stuck first (the lock went after the Finish ENTER), settled later by a
    fresh connection: the error the session had read is still the outcome."""
    fake, menu, storage = make(finish_popup=rmf.TAPE_ERROR)
    cap = _started(fake, menu)
    try:
        with monkeypatch.context() as m:
            _lose_the_lock_after_the_finish_enter(menu, held, m)
            with pytest.raises(ut.TapeCaptureSessionStuckError) as err:
                cap.finish()
        assert err.value.capture_error == rmf.TAPE_ERROR
    finally:
        assert held.acquire(timeout=5)
    with pytest.raises(ut.TapeCaptureFailedError) as failed:
        cap.finish()
    assert failed.value.popup == rmf.TAPE_ERROR and failed.value.session_open is False
    assert cap.state == "finished" and not failed.value.result.ok
    assert _finish_enters(fake) == 1


def test_an_error_popup_that_arrives_after_the_finish_went_well_is_not_closed_over(
        make, held, monkeypatch):
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    real = menu._finish_on

    def finish_then_popup(*a, **kw):
        out = real(*a, **kw)
        fake.popup_on_session(owner, rmf.TAPE_ERROR)    # the recorder's task, a moment later
        time.sleep(0.3)
        return out

    with monkeypatch.context() as m:
        m.setattr(menu, "_finish_on", finish_then_popup)
        with pytest.raises(ut.TapeCaptureSessionStuckError) as err:
            cap.finish()
    assert err.value.capture_error == rmf.TAPE_ERROR and err.value.enter_sent is True
    gc.collect()
    time.sleep(0.2)
    assert not fake.sessions[owner].ended and cap.state == "stuck"
    with pytest.raises(ut.TapeCaptureFailedError) as failed:
        cap.finish()
    assert failed.value.session_open is True and not fake.sessions[owner].ended


def _left_open(fake):
    gc.collect()
    time.sleep(0.2)
    open_now = [s for s in fake.sessions if "ENTER" in s.keys and not s.ended]
    _close_left_open()
    return open_now


@pytest.mark.parametrize("ignored,left", [(False, 0), (True, 1)], ids=["answered", "stays"])
def test_a_start_that_stops_at_the_recorders_error_popup_answers_it_once(make, held,
                                                                        ignored, left):
    """An error an earlier capture left unshown appears on the session that
    sends the recorder its next command, here over the name prompt. It is
    answered with one ``o``; the session is closed only if the popup went."""
    fake, menu, storage = make(popup_after_chars=(1, rmf.TAPE_ERROR),
                               error_popup_ignores_ok=ignored)
    with pytest.raises(RemoteMenuUnexpectedScreenError):
        _start(menu, "/USB1/Backups", "cap")
    assert fake.recording is None and len(_left_open(fake)) == left
    assert [k for s in fake.sessions for k in s.keys].count("o") == 1


@pytest.mark.parametrize("ignored,left", [(False, 0), (True, 1)], ids=["answered", "stays"])
def test_a_cancel_that_meets_the_recorders_error_popup_answers_it_once(make, held,
                                                                      ignored, left):
    fake, menu, storage = make(capture_prompt=f"popup:{rmf.TAPE_ERROR}",
                               error_popup_ignores_ok=ignored)
    with pytest.raises(ut.TapeMenuRejectedError):
        ut.tape_capture_cancel(HOST, "/USB1/Backups", menu=menu)
    assert fake.recording is None and len(_left_open(fake)) == left
    assert [k for s in fake.sessions for k in s.keys].count("o") == 1


def test_no_capture_is_started_while_a_session_sits_under_the_recorders_popup(make, held):
    """By the source that popup parks the recorder's own task, so a capture
    started meanwhile would not be written out."""
    fake, menu, storage = make(capture_prompt=f"popup:{rmf.TAPE_ERROR}",
                               error_popup_ignores_ok=True)
    # Another spelling of the same device; its connections go to the same fake.
    other = ut.Ultimate64TapeMenu(
        "http://127.0.0.1/", port=menu.port, timing=FAST,
        connector=lambda address, timeout=None: fake.connector((HOST, address[1]), timeout))
    with pytest.raises(ut.TapeMenuRejectedError):       # parked under one spelling ...
        ut.tape_capture_cancel("http://127.0.0.1/", "/USB1/Backups", menu=other)
    parked = [s for s in fake.sessions if "ENTER" in s.keys]
    assert len(parked) == 1 and not parked[0].ended
    held_open = [x for group in ut._LEFT_OPEN.values() for x in group]
    assert len(held_open) == 1
    fake.capture_prompt = "normal"                  # the device would take a capture now
    sessions = len(fake.sessions)
    storage.calls.clear()
    for spelling, driver in ((HOST, menu), ("http://127.0.0.1/", other)):
        with pytest.raises(Ultimate64RemoteMenuError, match="Error during tape capture"):
            ut.tape_capture(spelling, "/USB1/Backups", "cap", menu=driver).start()
        with pytest.raises(Ultimate64RemoteMenuError, match="Error during tape capture"):
            ut.tape_capture_cancel(spelling, "/USB1/Backups", menu=driver)
        with pytest.raises(Ultimate64RemoteMenuError, match="Error during tape capture"):
            driver.finish_orphaned_capture()
    # Refused before anything was contacted, and nothing started.
    assert len(fake.sessions) == sessions and storage.calls == []
    assert fake.recording is None and not parked[0].ended
    # The way out the error names: the caller's own close.
    assert ut.tape_abandon_left_open(HOST) == 1         # ... and found under another
    assert held_open[0].closed
    _wait(lambda: parked[0].ended)
    cap = _start(menu, "/USB1/Backups", "cap")
    assert cap.finish().was_recording


def test_any_other_popup_before_the_names_enter_still_closes_the_session(make, held):
    fake, menu, storage = make(popup_after_chars=(1, "Something else"))
    with pytest.raises(RemoteMenuUnexpectedScreenError):
        _start(menu, "/USB1/Backups", "cap")
    _wait(lambda: all(s.ended for s in fake.sessions))
    assert not ut._LEFT_OPEN
    assert "o" not in [k for s in fake.sessions for k in s.keys]


def test_a_cancel_is_refused_before_any_connection_while_a_capture_is_held(make, held):
    """A cancel chooses the capture item, which gives the recorder the
    cancel's session in place of the held capture's, and then closes it."""
    fake, menu, storage = make()
    cap = _started(fake, menu)
    owner = fake.capture_started_by
    fake.popup_on_session(owner, "Something else")
    time.sleep(0.2)
    with pytest.raises(ut.TapeCaptureSessionStuckError):
        cap.finish()
    sessions = len(fake.sessions)
    storage.calls.clear()
    for spelling in (HOST, "http://127.0.0.1/"):
        with pytest.raises(Ultimate64RemoteMenuError, match="already holds"):
            ut.tape_capture_cancel(spelling, "/USB1/Backups", menu=menu)
    assert len(fake.sessions) == sessions and storage.calls == []
    assert fake.recorder_ui == owner and not fake.sessions[owner].ended
