"""The safeties of ``tests/test_tape_live.py``, checked without a device.

That module runs only on hardware (``TAPE_LIVE=1``). Its guards are what
keep a live run inside the one directory the operator named, so they are
exercised here against fakes: the directory gate (never ``/Temp``, never
``/Flash``, never a volume root), and the cleanup, which deletes exactly
the files the module created, never under a running capture, and never
finishes a capture from a session other than the one that started it.

Nothing here contacts a device.
"""
from __future__ import annotations

import importlib.util

import pytest

import test_tape_live as live
from c64_test_harness.backends.ultimate64_tape import TapeStatus


@pytest.mark.parametrize("parent", [
    "/Temp", "/Temp/work", "/temp/work", "/Flash/work", "/FLASH/a/b",   # never these two
    "/USB1", "/USB1/", "/SD",                                           # a volume root
    "USB1/work", "/USB1/../Temp/x",
])
def test_a_directory_the_module_may_not_write_in_fails_before_any_contact(monkeypatch, parent):
    monkeypatch.setattr(live, "_PARENT", parent)
    with pytest.raises(pytest.fail.Exception, match="TAPE_LIVE_DIR"):
        live._work_parent()


@pytest.mark.parametrize("parent,want", [("/USB1/work", "/USB1/work"),
                                         ("/SD/a/b/", "/SD/a/b")])
def test_a_directory_below_a_volume_is_accepted(monkeypatch, parent, want):
    monkeypatch.setattr(live, "_PARENT", parent)
    assert live._work_parent() == want


def _gates(monkeypatch, **env):
    """The module's skip conditions, as they come out under *env*."""
    for name in ("TAPE_LIVE", "U64_HOST", "TAPE_LIVE_DIR"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("tape_live_under_env", live.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [bool(m.args[0]) for m in module.pytestmark if m.name == "skipif"]


@pytest.mark.parametrize("directory,skipped", [(None, True), ("", True), ("   ", True),
                                               ("/USB1/work", False)])
def test_the_module_is_skipped_unless_a_directory_is_named(monkeypatch, directory, skipped):
    env = {"TAPE_LIVE": "1", "U64_HOST": "192.0.2.1"}
    if directory is not None:
        env["TAPE_LIVE_DIR"] = directory
    assert _gates(monkeypatch, **env) == [False, False, skipped]


class _Device:
    def __init__(self, monkeypatch, items=()) -> None:
        self.items = tuple(items)
        self.calls: list[tuple] = []
        monkeypatch.setattr(live, "_HOST", "device")
        monkeypatch.setattr(live, "tape_status", lambda host: TapeStatus(self.items))
        monkeypatch.setattr(live, "storage_delete_file", self.delete)
        monkeypatch.setattr(live, "storage_rmdir", self.rmdir)
        self.fail_on: set[str] = set()

    def delete(self, host, path, **kw):
        self.calls.append(("delete", path, kw))
        if path in self.fail_on:
            raise OSError("550")
        return True

    def rmdir(self, host, path, **kw):
        self.calls.append(("rmdir", path, kw))
        return True


def _made():
    made = live._Made()
    made.directory = "/USB1/work/h584-0a1b2c3d"
    made.files = [f"{made.directory}/h584load.tap", f"{made.directory}/h584cap.tap"]
    return made


def test_cleanup_deletes_exactly_what_the_module_created(monkeypatch):
    dev, made = _Device(monkeypatch), _made()
    made.delete_files()
    made.remove_directory()
    assert [(c[0], c[1]) for c in dev.calls] == [
        ("delete", "/USB1/work/h584-0a1b2c3d/h584load.tap"),
        ("delete", "/USB1/work/h584-0a1b2c3d/h584cap.tap"),
        ("rmdir", "/USB1/work/h584-0a1b2c3d"),
    ]
    assert made.files == [] and made.directory is None


def test_nothing_is_deleted_while_the_device_still_records(monkeypatch):
    dev, made = _Device(monkeypatch, items=("Finish Rec. to TAP",)), _made()
    with pytest.raises(RuntimeError, match="still shows a capture running"):
        made.delete_files()
    with pytest.raises(RuntimeError, match="not removed"):
        made.remove_directory()
    assert dev.calls == [] and len(made.files) == 2


def test_a_file_that_could_not_be_deleted_is_named_and_the_rest_still_go(monkeypatch):
    dev, made = _Device(monkeypatch), _made()
    dev.fail_on = {made.files[0]}
    with pytest.raises(RuntimeError, match="h584load.tap"):
        made.delete_files()
    assert [c[1] for c in dev.calls if c[0] == "delete"] == [
        "/USB1/work/h584-0a1b2c3d/h584load.tap", "/USB1/work/h584-0a1b2c3d/h584cap.tap"]
    assert made.files == ["/USB1/work/h584-0a1b2c3d/h584load.tap"]
    with pytest.raises(RuntimeError, match="not removed"):
        made.remove_directory()
    assert not [c for c in dev.calls if c[0] == "rmdir"]


def test_a_module_that_created_nothing_deletes_nothing(monkeypatch):
    dev, made = _Device(monkeypatch), live._Made()
    made.delete_files()
    made.remove_directory()
    made.finish_open_capture()
    assert dev.calls == []


class _Capture:
    def __init__(self, state) -> None:
        self.state = state
        self.path = "/USB1/work/h584-0a1b2c3d/h584cap.tap"
        self.read_file = True
        self.finished = 0

    def finish(self):
        self.finished += 1


@pytest.mark.parametrize("state,finishes", [("recording", 1), ("finished", 0), ("lost", 0),
                                            ("new", 0)])
def test_teardown_finishes_only_a_capture_that_still_holds_its_session(monkeypatch, state,
                                                                       finishes):
    _Device(monkeypatch)
    made, cap = live._Made(), _Capture(state)
    made.capture = cap
    made.finish_open_capture()
    assert cap.finished == finishes and made.capture is None


def test_teardown_reports_a_stuck_capture_and_does_not_drive_it(monkeypatch):
    _Device(monkeypatch)
    made, cap = live._Made(), _Capture("stuck")
    made.capture = cap
    with pytest.raises(RuntimeError, match="left open"):
        made.finish_open_capture()
    assert cap.finished == 0


class _Target:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def reset(self):
        self.calls.append("reset")

    def read_memory(self, addr, length):
        self.calls.append("read")
        return bytes(length)


def test_no_rest_call_is_made_while_a_capture_is_recording(monkeypatch):
    """The gate every memory-touching live test starts with, and the
    teardown's reset: telnet first, and nothing over REST while recording."""
    _Device(monkeypatch, items=("Finish Rec. to TAP",))
    t = _Target()
    with pytest.raises(pytest.fail.Exception, match="recording"):
        live._ready(t)
    with pytest.raises(RuntimeError, match="NOT reset"):
        live._reset_when_not_recording(t)
    assert t.calls == []


def test_an_idle_device_is_reset(monkeypatch):
    _Device(monkeypatch)
    t = _Target()
    live._reset_when_not_recording(t)
    assert t.calls == ["reset"]


class _Mkdir:
    def __init__(self, monkeypatch, fail=None, parent_exists=True) -> None:
        self.calls: list[tuple] = []
        self.fail = fail
        self.parent_exists = parent_exists
        monkeypatch.setattr(live, "storage_list_dir", self.list_dir)
        monkeypatch.setattr(live, "storage_mkdir", self.mkdir)

    def list_dir(self, host, path, **kw):
        self.calls.append(("list", path))
        if not self.parent_exists:
            raise FileNotFoundError(path)
        return []

    def mkdir(self, host, path, **kw):
        self.calls.append(("mkdir", path, kw))
        if self.fail is not None:
            raise self.fail


def test_the_module_makes_one_directory_of_its_own_below_the_named_one(monkeypatch):
    _Device(monkeypatch)
    dev, made = _Mkdir(monkeypatch), live._Made()
    first = made.make_directory("/USB1/work")
    assert made.directory == first and first.startswith("/USB1/work/h584-")
    assert len(first) == len("/USB1/work/h584-") + 8
    assert dev.calls == [("list", "/USB1/work"), ("mkdir", first, {"exist_ok": False})]
    assert live._Made().make_directory("/USB1/work") != first       # a new name each run


def test_a_directory_made_by_a_call_that_then_failed_is_still_removed(monkeypatch):
    dev = _Device(monkeypatch)
    _Mkdir(monkeypatch, fail=OSError("the reply was lost"))
    made = live._Made()
    with pytest.raises(OSError):
        made.make_directory("/USB1/work")
    assert made.directory is not None and made.directory.startswith("/USB1/work/h584-")
    ours = made.directory
    made.remove_directory()
    assert [(c[0], c[1]) for c in dev.calls] == [("rmdir", ours)]


def test_a_name_that_was_already_taken_is_not_ours_to_remove(monkeypatch):
    dev = _Device(monkeypatch)
    _Mkdir(monkeypatch, fail=FileExistsError("taken"))
    made = live._Made()
    with pytest.raises(FileExistsError):
        made.make_directory("/USB1/work")
    assert made.directory is None
    made.remove_directory()
    assert dev.calls == []


def test_the_named_directory_itself_is_never_created(monkeypatch):
    _Device(monkeypatch)
    dev, made = _Mkdir(monkeypatch, parent_exists=False), live._Made()
    with pytest.raises(FileNotFoundError):
        made.make_directory("/USB1/work")
    assert dev.calls == [("list", "/USB1/work")] and made.directory is None
