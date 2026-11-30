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


def test_the_module_skips_without_a_named_directory():
    reasons = [m.kwargs.get("reason", "") for m in live.pytestmark]
    assert any("TAPE_LIVE_DIR not set" in r for r in reasons)
    conditions = {m.kwargs["reason"].split()[0]: m.args[0] for m in live.pytestmark}
    assert conditions["TAPE_LIVE_DIR"] is (not live._PARENT)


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
