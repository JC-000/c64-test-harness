"""A tape capture cancelled at its name prompt (issue #594), offline.

Functional: ``tape_capture_cancel`` is run against
``tests/remote_menu_fake.py`` with ``tape=True``. What the fake does with
RUN/STOP in the name prompt is built from the firmware source (1541ultimate
upstream master 9709c50b2), not from recorded device bytes.

Safety: the call refuses without the ``DeviceLock`` before any connection;
``/Temp`` and ``/Flash`` are refused before any menu key; nothing is typed
into the prompt and no second ENTER is sent; the cancel key is sent once and
only after the prompt was read; and a capture that runs or a file that
appears afterwards is an error, not a result, also when the menu step itself
failed.

No test here talks to a device or spawns VICE.
"""

from __future__ import annotations

import logging
import time

import pytest

from c64_test_harness.backends import ultimate64_tape as ut
from c64_test_harness.backends.device_lock import DeviceLock
from c64_test_harness.backends.ultimate64_remote_menu import (
    RemoteMenuConnectError,
    RemoteMenuLockError,
    RemoteMenuNavigationError,
    RemoteMenuTiming,
    RemoteMenuUnexpectedScreenError,
    Ultimate64RemoteMenuError,
)
from c64_test_harness.backends.ultimate64_storage import StorageEntry

import remote_menu_fake as rmf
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
DIRECTORY = "/USB1/Backups"
CAPTURE = "Capture save to TAP"
STOPPED = "Tape capture stopped."
_NAV_KEYS = {"UP", "DOWN", "RIGHT", "LEFT", "PAGEUP", "PAGEDOWN", "ENTER", "o", "F1", "F5"}


class _Storage:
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


@pytest.fixture
def held(tmp_path):
    lock = DeviceLock(HOST, lock_dir=tmp_path / "locks", heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    yield lock
    if lock.held:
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
        monkeypatch.setattr(ut, "storage_list_dir", storage.list_dir)
        return fake, menu, storage

    yield _make
    for f in fakes:
        for s in f.sessions:
            # Nothing but navigation, at most one RUN/STOP, and never text.
            assert set(s.keys) <= _NAV_KEYS | {"RUNSTOP"}, f"disallowed key sent: {s.keys}"
            assert s.keys.count("RUNSTOP") <= 1
            assert b"\n" not in bytes(s.raw)
        f.stop()


def _runstops(fake) -> int:
    return sum(s.keys.count("RUNSTOP") for s in fake.sessions)


def _enters(fake) -> int:
    return sum(s.keys.count("ENTER") for s in fake.sessions)


def _closed(log) -> bool:
    """Whether the driver closed that session (the fake notices within a poll)."""
    deadline = time.monotonic() + 2.0
    while not log.closed_by_client and time.monotonic() < deadline:
        time.sleep(0.01)
    return log.closed_by_client


def _names(fake, path=DIRECTORY + "/"):
    return [e.name for e in fake.tree[path]]


# ---------------------------------------------------------------------------
# A slow device
# ---------------------------------------------------------------------------

def test_a_slow_device_still_shows_the_prompt_closed_after_the_cancel_key(make, held,
                                                                          monkeypatch):
    """Every answer starts later than ``idle_gap``, on purpose (``_delay``, so
    the driver's clock runs): the redraw after RUN/STOP is waited for."""
    consume = rmf._Session._consume

    def slow_input(self, buf):
        self._delay(0.1)
        return consume(self, buf)

    fake, menu, storage = make()
    menu.timing = RemoteMenuTiming(connect_timeout=2.0, first_byte_timeout=3.0, idle_gap=0.03,
                                   max_drain=5.0, poll_interval=0.03, first_probe_delay=0.05)
    monkeypatch.setattr(rmf._Session, "_consume", slow_input)
    assert not ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu).status.recording


# ---------------------------------------------------------------------------
# The step and the check after it
# ---------------------------------------------------------------------------

def test_cancel_opens_the_prompt_cancels_it_and_leaves_the_device_untouched(make, held):
    fake, menu, storage = make()
    before = _names(fake)
    result = ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert CAPTURE in result.menu
    assert result.directory == DIRECTORY
    assert not result.status.recording
    # The capture item was entered in that directory and the prompt was
    # cancelled by the one key: the session that pressed RUN/STOP had ENTER
    # as the key before it, and sent nothing after it.
    cancelling = [s for s in fake.sessions if "RUNSTOP" in s.keys]
    assert len(cancelling) == 1
    assert cancelling[0].keys[-2:] == ["ENTER", "RUNSTOP"]
    assert cancelling[0].keys.count("ENTER") == 1
    assert _closed(cancelling[0])
    # Nothing was committed, created or started.
    assert fake.all_commits() == []
    assert fake.files == {} and fake.recording is None
    assert _names(fake) == before
    # The status read came from a later session than the cancelling one.
    assert fake.sessions.index(cancelling[0]) < len(fake.sessions) - 1
    assert storage.calls == [("list", DIRECTORY), ("list", DIRECTORY)]


def test_the_prompt_was_read_on_the_screen_before_the_cancel_key(make, held):
    """Without a prompt the cancel key is another command: none is sent."""
    fake, menu, storage = make(capture_prompt="none")
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="no empty"):
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert _runstops(fake) == 0


def test_a_prompt_with_text_in_it_is_not_cancelled_as_an_empty_one(make, held):
    fake, menu, storage = make(capture_prompt="prefilled:old")
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="no empty"):
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert _runstops(fake) == 0


def test_a_popup_instead_of_the_prompt_is_reported_and_no_key_follows(make, held):
    fake, menu, storage = make(capture_prompt="popup:No recorder today")
    with pytest.raises(ut.TapeMenuRejectedError) as ei:
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert ei.value.popup == "No recorder today"
    assert _runstops(fake) == 0


def test_a_cancel_key_that_does_nothing_stops_the_call_and_is_not_resent(make, held):
    fake, menu, storage = make(prompt_cancel="ignored")
    with pytest.raises(RemoteMenuNavigationError, match="still showing") as ei:
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert _runstops(fake) == 1
    # Closed by the driver, not by garbage collection: the traceback in *ei*
    # still holds the frame that owns the session.
    assert all(_closed(s) for s in fake.sessions)
    assert ei.value.__traceback__ is not None
    assert fake.files == {} and fake.recording is None


def test_a_capture_running_after_the_cancel_is_an_error_not_a_result(make, held):
    fake, menu, storage = make(prompt_cancel="records:stray")
    with pytest.raises(ut.TapeCancelVerifyError) as ei:
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert ei.value.status.recording
    assert ei.value.new_files == ("stray.tap",)
    # Nothing was stopped or deleted on the caller's behalf.
    assert fake.recording == DIRECTORY + "/stray.tap"
    assert "stray.tap" in _names(fake)


def test_a_capture_running_is_an_error_even_when_no_new_name_appears(make, held):
    fake, menu, storage = make(prompt_cancel="records:known")
    fake.tree[DIRECTORY + "/"].append(Entry("known.tap", "TAP", "1K"))
    with pytest.raises(ut.TapeCancelVerifyError) as ei:
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert ei.value.status.recording
    assert ei.value.new_files == ()


def test_a_file_that_appears_without_a_capture_running_is_an_error_too(make, held):
    fake, menu, storage = make(prompt_cancel="records:stray")
    read_status = menu.tape_status
    reads = []

    def status():
        reads.append(1)
        if len(reads) == 2:          # the read after the session closed
            fake.recording = None    # the capture has ended by then; its file stays
        return read_status()

    menu.tape_status = status
    with pytest.raises(ut.TapeCancelVerifyError) as ei:
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert not ei.value.status.recording
    assert ei.value.new_files == ("stray.tap",)


def test_a_capture_already_running_is_refused_before_the_capture_menu(make, held):
    fake, menu, storage = make()
    fake.recording = "/USB1/other.tap"
    with pytest.raises(Ultimate64RemoteMenuError, match="already running"):
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert _runstops(fake) == 0 and _enters(fake) == 0
    assert fake.recording == "/USB1/other.tap"


@pytest.mark.parametrize("directory", ["/Temp", "/temp/sub", "/Flash", "/FLASH/roms"])
def test_temp_and_flash_are_refused_before_any_connection(make, held, directory):
    fake, menu, storage = make()
    with pytest.raises(ValueError):
        ut.tape_capture_cancel(HOST, directory, menu=menu)
    assert fake.connect_attempts == 0 and storage.calls == []


def test_a_missing_directory_is_refused_before_the_menu(make, held):
    fake, menu, storage = make()
    with pytest.raises(FileNotFoundError):
        ut.tape_capture_cancel(HOST, "/USB1/nowhere", menu=menu)
    assert fake.connect_attempts == 0


def test_a_directory_without_a_tape_category_is_unsupported(make, held):
    fake, menu, storage = make(readonly_paths=[DIRECTORY + "/"])
    with pytest.raises(ut.TapeUnsupportedError):
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert _runstops(fake) == 0 and _enters(fake) == 0


@pytest.mark.parametrize("call", [
    lambda m: ut.tape_capture_cancel(HOST, DIRECTORY, menu=m),
    lambda m: m.cancel_capture_prompt(["USB1", "Backups"]),
], ids=["plain", "m.cancel_capture_prompt"])
def test_every_form_refuses_without_the_lock_before_touching_anything(make, call):
    fake, menu, storage = make()
    with pytest.raises(RemoteMenuLockError, match="DeviceLock"):
        call(menu)
    assert fake.connect_attempts == 0 and fake.sessions == []
    assert storage.calls == []


# ---------------------------------------------------------------------------
# A menu step that fails is followed by the same check
# ---------------------------------------------------------------------------

def _after_the_step(menu, action):
    """Run *action* just before the status read that follows the menu step
    (the first read is the "already recording?" one before it)."""
    read_status = menu.tape_status
    reads = []

    def status():
        reads.append(1)
        if len(reads) == 2:
            action()
        return read_status()

    menu.tape_status = status
    return reads


@pytest.mark.parametrize("kw, exc", [
    (dict(prompt_cancel="ignored"), RemoteMenuNavigationError),
    (dict(capture_prompt="none"), RemoteMenuUnexpectedScreenError),
    (dict(capture_prompt="popup:Not now"), ut.TapeMenuRejectedError),
], ids=["prompt-stayed", "no-prompt", "popup"])
def test_a_failed_step_is_followed_by_the_fresh_connection_check(make, held, kw, exc):
    fake, menu, storage = make(**kw)
    reads = _after_the_step(menu, lambda: None)
    with pytest.raises(exc):
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    # The step's own error came through, and the device was still read
    # afterwards: a status read and a second listing, from a later session.
    assert len(reads) == 2
    assert storage.calls == [("list", DIRECTORY), ("list", DIRECTORY)]
    assert all(_closed(s) for s in fake.sessions)


def test_a_failed_step_that_left_a_capture_running_is_reported_as_that(make, held):
    fake, menu, storage = make(capture_prompt="none")

    def a_capture_appears():
        fake.tree[DIRECTORY + "/"].append(Entry("stray.tap", "TAP", "0K"))
        fake.recording = DIRECTORY + "/stray.tap"

    _after_the_step(menu, a_capture_appears)
    with pytest.raises(ut.TapeCancelVerifyError) as ei:
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert ei.value.status.recording
    assert ei.value.new_files == ("stray.tap",)
    assert isinstance(ei.value.__cause__, RemoteMenuUnexpectedScreenError)
    assert fake.recording == DIRECTORY + "/stray.tap"      # nothing stopped


def test_a_check_that_cannot_be_made_leaves_the_steps_error(make, held, caplog):
    fake, menu, storage = make(capture_prompt="none")

    def the_device_is_gone():
        raise RemoteMenuConnectError("no route (test)")

    _after_the_step(menu, the_device_is_gone)
    with caplog.at_level(logging.ERROR, logger=ut.__name__):
        with pytest.raises(RemoteMenuUnexpectedScreenError, match="no empty"):
            ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert any("no route (test)" in r.getMessage() for r in caplog.records)


def test_an_error_that_is_not_the_menus_passes_through_without_a_check(make, held):
    """Only a menu error means the capture item may have been entered."""
    fake, menu, storage = make()
    reads = _after_the_step(menu, lambda: None)

    def step(parts):
        raise ValueError("not a menu error (test)")

    menu.cancel_capture_prompt = step
    with pytest.raises(ValueError, match="not a menu error"):
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert len(reads) == 1 and storage.calls == [("list", DIRECTORY)]


def test_a_refusal_before_the_step_is_not_followed_by_a_check(make, held):
    fake, menu, storage = make()
    fake.recording = "/USB1/other.tap"
    reads = _after_the_step(menu, lambda: None)
    with pytest.raises(Ultimate64RemoteMenuError, match="already running"):
        ut.tape_capture_cancel(HOST, DIRECTORY, menu=menu)
    assert len(reads) == 1 and storage.calls == [("list", DIRECTORY)]
