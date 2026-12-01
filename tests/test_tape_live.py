"""Live test for the tape helpers (issue #584) on an Ultimate with tape hardware.

**Run on two devices**, both 2026-11-30, n=2 each (two separate runs), 5
passed each time, no skips. An Ultimate 64 Elite (about 162 s each), on a
work-in-progress firmware build carrying the fix proposed in
GideonZ/1541ultimate#1167, loaded into RAM for the run. A C64 Ultimate
(about 145 s each, under the DeviceLock, against its SD volume), on the
head of that pull request (commit 2e9ef87fb), unmodified, loaded into RAM
with nothing flashed: a development build, not released C64 Ultimate
firmware. (``docs/tape.md`` calls that board "Ultimate 64-II" where it
records the product name a build without the ``COMMODORE`` define
reports.) Not run on any
released firmware (the C64 Ultimate's 1.1.0 included), on any firmware
without #1167 (see "One session per capture" below before running it
there), or on the C64 Ultimate's USB volume. Which
products have a tape recorder and a TAP player is in ``docs/tape.md``
§ "Supported products". On a device that offers neither a capture nor
the player's items, the ``rig`` fixture skips the whole module with the
reason ``tape_require_supported`` gives; no test here passes on a device
without a recorder. The harness has never been run against an Ultimate-II+
or a 1541 Ultimate-II, so on those a failure in the fixture itself
(``create_manager``, storage) is as likely as one in the tape code.
The helpers and their fake are built from the firmware source: read this
module's failures as findings about that reading, not as regressions.

What it does, inside the one directory the operator names in
``TAPE_LIVE_DIR`` (never ``/Temp``, never ``/Flash``, never a volume root),
in a subdirectory it creates there under a name of its own:

1. reads the Tape task menu (nothing recording, nothing playing);
2. a dry run of a capture start and of "Start Tape": the items exist under
   the names the source gives and can be highlighted;
   then a capture cancelled at its name prompt (#594): the prompt opens,
   one RUN/STOP closes it, nothing records and no file appears;
3. a capture: starts the pulse stimulus on the C64 (it waits out a lead-in
   first), starts "Capture save to TAP" to a named file on one Remote Menu
   session, waits the pulses out by time, finishes the capture on that same
   session, and checks the file's size, header and pulse lengths over FTP;
4. playback: uploads a TAP built from a known BASIC program, types
   ``LOAD``, starts the tape, waits the load out, stops the tape and checks
   that the program arrived.

Env gates (any unset -> skips cleanly):

* ``TAPE_LIVE=1``    -- master switch for this module.
* ``U64_HOST``       -- the device.
* ``TAPE_LIVE_DIR``  -- an existing directory on the device, below a volume
  (``/<volume>/<directory>``), that the operator has chosen for this run.
  There is no default. **Everything this module creates is inside one
  subdirectory it makes there** (``h584-`` plus eight random hex digits):
  that subdirectory, the capture file and one ``.tap``. Teardown deletes
  exactly those and removes the subdirectory, so the listing of
  ``TAPE_LIVE_DIR`` is the same before and after; compare it. Nothing else
  in ``TAPE_LIVE_DIR`` is read, changed or deleted, and the directory
  itself is not created: a missing one fails the module.

**No REST memory access while a capture or a playback runs** (#573: each
read or write stops the 6510 while the tape hardware's clock runs on).
Between a capture's start and its Finish this module makes only telnet
calls and sleeps; the stimulus is written and started before the capture
and its done marker is read after the Finish. Between "Start Tape" and the
tape's stop, ``tape_load_and_verify`` makes only telnet calls and sleeps.
Nothing here, and nothing in the tape helpers, sends a UCI control-target
command.

**One session per capture** (GideonZ/1541ultimate#1166): the capture is
started and finished by ``tape_capture``'s one session. If that session is
lost, or the driver refuses to drive it further and leaves it open, nothing
here finishes the capture from another session: the teardown reports the
capture as left running and its file as not deleted.

It resets the C64 and writes RAM (allowed on ``U64_HOST`` alone, #333),
and leaves the C64 reset when it is done, pass or fail, unless a capture is
still recording then (a reset is a REST call; the teardown says so). Every
test that touches C64 memory first reads the Tape menu over telnet and
fails, before any REST call, if a capture is recording. It writes **no
configuration**: "Telnet Remote Menu" and "FTP File Service" must already
be enabled, and the test fails with the error that names the setting when
one is not. This module's own RAM writes (the stimulus, under 200 bytes,
and the cleared load area) go through the transport, which chunks to
query-string PUTs on a leak-prone grade; the TAP goes up over FTP.
Whatever the manager itself spends is covered by the harness's ``/Temp``
hygiene.

The C64 must run at 1 MHz (the default): the stimulus times its pulses and
its lead-in in CPU cycles. It is a PAL machine for the timing asserted
here; on an NTSC machine the pulse lengths are the same and only the waits
differ.
"""
from __future__ import annotations

import os
import time
import uuid

import pytest

from c64_test_harness import create_manager
from c64_test_harness.backends.ultimate64_storage import (
    _check_path,
    storage_delete_file,
    storage_list_dir,
    storage_mkdir,
    storage_put_file,
    storage_rmdir,
)
from c64_test_harness.backends.ultimate64_tape import (
    TapeCaptureNotOfferedError,
    TapeUnsupportedError,
    tape_capture,
    tape_capture_cancel,
    tape_load_and_verify,
    tape_play,
    tape_require_supported,
    tape_status,
    tape_stop,
)
from c64_test_harness.screen import wait_for_text
from c64_test_harness.tape import (
    build_tap_from_prg,
    build_tape_pulse_stimulus,
    start_tape_stimulus,
    tape_test_program,
)
from live_fixture_teardown import attempt_steps, raise_teardown_failures

_LIVE = os.environ.get("TAPE_LIVE")
_HOST = os.environ.get("U64_HOST")
_PARENT = (os.environ.get("TAPE_LIVE_DIR") or "").strip()

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason="TAPE_LIVE not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
    pytest.mark.skipif(not _PARENT, reason=(
        "TAPE_LIVE_DIR not set: name the existing device directory this module may "
        "create its own subdirectory in (there is no default)")),
]

_CAPTURE_NAME = "h584cap"
_TAP_NAME = "h584load.tap"
_PULSES = 3000
_TAP_VALUE = 0x30
#: The stimulus waits this long before its first pulse, so the capture can
#: be started after the last RAM write: 120 units, about 40 s at 1 MHz. That
#: was long enough in both runs on an Ultimate 64 Elite and in both on a
#: C64 Ultimate (2026-11-30, n=2 each);
#: how long a capture start takes is not timed. The test fails, rather than
#: passing on a late capture, when the lead-in was too short.
_LEAD_IN_UNITS = 120


def _work_parent() -> str:
    """``TAPE_LIVE_DIR``, refused unless it is a directory below a volume
    that the storage helpers may write to (so never ``/Temp`` or ``/Flash``)."""
    parent = _PARENT.rstrip("/")
    try:
        parts = _check_path(f"{parent}/probe.tap", write=True)
    except ValueError as exc:
        pytest.fail(f"TAPE_LIVE_DIR={_PARENT!r} is not a directory this module may "
                    f"write in: {exc}")
    if len(parts) < 3:
        pytest.fail(f"TAPE_LIVE_DIR={_PARENT!r} is a volume root; name a directory below "
                    "one, so that nothing is created at the top of a volume")
    return parent


def _require_not_recording() -> None:
    """Fail, over telnet and before any REST call, if a capture is recording.

    A reset, a RAM write or a screen read stops the 6510 while the recorder's
    clock runs on (#573). A capture an earlier test left running must not
    get any of them: every test that touches C64 memory starts here.
    """
    status = tape_status(_HOST)
    if status.recording:
        pytest.fail(f"{_HOST} shows a capture recording ({status.items}); nothing is "
                    "reset, written or read while it does. An earlier test left it "
                    "running: see that test's failure and the teardown report.")


def _reset_when_not_recording(transport) -> None:
    """The teardown's reset: a REST call, so not while a capture records."""
    status = tape_status(_HOST)
    if status.recording:
        raise RuntimeError(
            f"{_HOST} still shows a capture recording ({status.items}); the C64 was "
            "NOT reset, because a reset is a REST call (#573). Reset it once the "
            "capture has been finished.")
    transport.reset()


def _ready(transport, timeout: float = 25.0) -> None:
    _require_not_recording()
    transport.reset()
    if wait_for_text(transport, "READY.", timeout=timeout, poll_interval=0.3,
                     verbose=False) is None:
        pytest.fail(f"machine did not reach READY. within {timeout}s")
    time.sleep(5.0)   # the U64 rewrites $0801 a few seconds after the banner


class _Made:
    """What this module created on the device, and the capture it has open."""

    def __init__(self) -> None:
        self.directory: str | None = None      # our subdirectory, once we made it
        self.files: list[str] = []             # paths we created, capture included
        self.capture = None                    # a TapeCaptureSession still recording

    def make_directory(self, parent: str) -> str:
        """Create this module's own subdirectory of *parent* and record it.

        *parent* must exist; it is listed, never created. The new name is
        recorded as ours **before** the call that creates it, so a call that
        fails after creating the directory is still cleaned up; only a name
        that was already taken (``FileExistsError``) is not ours.
        """
        storage_list_dir(_HOST, parent)
        directory = f"{parent}/h584-{uuid.uuid4().hex[:8]}"
        self.directory = directory
        try:
            storage_mkdir(_HOST, directory, exist_ok=False)
        except FileExistsError:
            self.directory = None
            raise
        return directory

    def delete_files(self) -> None:
        """Delete the files this module created, and only those. A capture
        file is deleted only after a positive "not recording" reading:
        ``tape_status`` raises on a Tape menu it cannot read, and a file the
        recorder still holds open must not be deleted under it."""
        if not self.files:
            return
        status = tape_status(_HOST)
        if status.recording:
            raise RuntimeError(
                f"{_HOST} still shows a capture running ({status.items}); left in place: "
                f"{self.files}. It was not finished from another session "
                "(GideonZ/1541ultimate#1166): finish it at the device, then delete them.")
        left = []
        for path in list(self.files):
            try:
                storage_delete_file(_HOST, path, missing_ok=True)
                self.files.remove(path)
            except Exception as exc:  # noqa: BLE001 -- every file gets its attempt
                left.append(f"{path} ({exc!r})")
        if left:
            raise RuntimeError(f"could not delete: {left}")

    def remove_directory(self) -> None:
        if self.directory is None:
            return
        if self.files:
            raise RuntimeError(f"{self.directory} still holds {self.files}; not removed")
        # Refuses a directory that is not empty, so nothing this module did
        # not create is removed with it.
        storage_rmdir(_HOST, self.directory, missing_ok=True)
        self.directory = None

    def finish_open_capture(self) -> None:
        """Finish a capture this module still holds, on its own session.

        A session the driver refused to drive further (``"stuck"``) is left
        open and reported: it is not driven again, not closed, and nothing
        finishes the capture from another session.
        """
        cap, self.capture = self.capture, None
        if cap is None:
            return
        if cap.state == "recording":
            cap.read_file = False
            cap.finish()                       # on the session that started it
        elif cap.state == "stuck":
            raise RuntimeError(
                f"the capture to {cap.path} was not shown finished and its Remote Menu "
                "session was left open (TapeCaptureSessionStuckError); it is not driven "
                "again. Finish it at the device's own menu.")


@pytest.fixture(scope="module")
def rig():
    """A locked device with tape hardware, its target, and this module's own directory.

    ``create_manager`` holds the ``DeviceLock``; the autouse guard holds it
    too (``allow_nested``). A device that offers neither a capture nor the
    player's items skips the module with the reason
    ``tape_require_supported`` gives; a device that has a TAP player but
    offers no capture in the directory fails instead (the directory is not
    writable to the firmware, or the build has no recorder).

    Teardown runs on every path out, each step on its own: finish a capture
    this module still has open (on its own session), stop the tape, reset
    the C64 (not while the device still reads "recording"), delete the
    files this module created (the capture only once the device reads "not
    recording") and remove its subdirectory. What could not be cleaned up
    is raised, by name, after the lock is released.
    """
    assert _HOST is not None
    parent = _work_parent()
    made = _Made()
    failures: list = []
    with create_manager(backend="u64", u64_hosts=_HOST, lock_timeout=600.0) as mgr:
        with mgr.instance() as tgt:
            try:
                directory = made.make_directory(parent)
                tap_path = f"{directory}/{_TAP_NAME}"
                # The .tap lets the check ask the player too, so a directory the
                # firmware will not write to is not taken for a device that offers
                # no tape items at all.
                made.files.append(tap_path)
                storage_put_file(_HOST, tap_path, build_tap_from_prg(tape_test_program()))
                try:
                    product = tape_require_supported(_HOST, directory, tap_path=tap_path)
                except TapeUnsupportedError as exc:
                    pytest.skip(f"this device offers no tape capture and no TAP player: {exc}")
                except TapeCaptureNotOfferedError as exc:
                    pytest.fail(f"the device has a TAP player but offers no capture in "
                                f"{directory}: the directory is not writable to the firmware, "
                                f"or this build has no recorder (a single-drive 1541 "
                                f"Ultimate-II): {exc}")
                yield tgt, directory, product, made
            finally:
                failures = attempt_steps([
                    ("finish capture", made.finish_open_capture),
                    ("stop tape", lambda: tape_stop(_HOST)),
                    ("reset C64", lambda: _reset_when_not_recording(tgt.transport)),
                    ("delete created files", made.delete_files),
                    ("remove created directory", made.remove_directory),
                ])
    raise_teardown_failures("tape rig teardown", failures)


def test_tape_menu_is_idle_and_readable(rig):
    """Only meaningful because ``rig`` has already seen a capture item."""
    status = tape_status(_HOST)
    assert not status.recording, f"a capture is already running: {status.items}"
    assert not status.playing and not status.paused, f"a tape is loaded: {status.items}"


def test_capture_and_start_tape_items_exist_under_their_source_names(rig):
    tgt, directory, _, made = rig
    with tape_capture(_HOST, directory, _CAPTURE_NAME, dry_run=True) as cap:
        assert cap.started is False
    assert "Capture save to TAP" in cap.menu, cap.menu
    assert not tape_status(_HOST).recording
    path = f"{directory}/{_TAP_NAME}"            # uploaded by the rig
    res = tape_play(_HOST, path, dry_run=True)
    assert "Start Tape" in res.menu, res.menu
    assert not tape_status(_HOST).playing


def test_a_capture_cancelled_at_the_name_prompt_records_nothing(rig):
    """#594. ``tape_capture_cancel`` raises unless the prompt opened empty,
    went away after one RUN/STOP, and a fresh connection then showed no
    capture and no new name in the directory. Should it fail with a capture
    running, nothing here stops it from another session: the teardown then
    reports it. A file under a name this module does not know is named in
    the error and is left."""
    tgt, directory, _, made = rig
    res = tape_capture_cancel(_HOST, directory)
    assert "Capture save to TAP" in res.menu, res.menu
    assert not res.status.recording, res.status.items
    assert not tape_status(_HOST).recording


def test_capture_records_the_stimulus_pulses(rig):
    """The window between the capture's start and its Finish holds telnet
    calls and a sleep, nothing else: the stimulus was written and started
    before it, and its done marker is read after it (#573)."""
    tgt, directory, _, made = rig
    _ready(tgt.transport)
    stim = build_tape_pulse_stimulus(_PULSES, tap_value=_TAP_VALUE,
                                     lead_in_units=_LEAD_IN_UNITS)
    run = start_tape_stimulus(tgt, stim)          # the last RAM write of this test
    cap = tape_capture(_HOST, directory, _CAPTURE_NAME)
    made.capture = cap                            # the teardown finishes it if this dies
    made.files.append(cap.path)
    with cap:
        in_time = run.seconds_to_first_pulse()
        run.wait()                                # a sleep; nothing is read
    made.capture = None
    res = cap.result
    finished = run.finished()                     # the first read, after the Finish
    assert in_time > 0, (
        f"the capture was confirmed {-in_time:.1f} s after the stimulus's lead-in may "
        f"have ended ({stim.lead_in_seconds():.0f} s): raise _LEAD_IN_UNITS")
    assert finished, "the stimulus did not report done"
    assert res.was_recording and res.capture_error is None
    assert res.path.casefold() == cap.path.casefold()
    assert res.status == "ok", (res.status, res.size, res.declared_length, res.data_length)
    assert res.size == 20 + res.data_length
    exact = [p for p in res.tap.pulses() if p == stim.period_cycles]
    near = [p for p in res.tap.pulses() if abs(p - stim.period_cycles) <= 8]
    # One interval per rising edge after the first; the recorder adds an
    # interval before the first edge and one when it is stopped.
    assert len(near) >= _PULSES - 1, (len(near), len(exact), res.tap.pulses()[:8])
    assert len(res.tap.pulses()) <= _PULSES + 8


def test_a_known_program_loads_from_tape(rig):
    tgt, directory, _, made = rig
    prg = tape_test_program()
    path = f"{directory}/{_TAP_NAME}"            # uploaded by the rig
    _ready(tgt.transport)                        # telnet first: fails if a capture records
    res = tape_load_and_verify(tgt.transport, _HOST, path, prg)
    assert res.play.status is not None and res.play.status.playing
    assert res.check.end_pointer == res.check.expected_end, res.check
    assert res.check.content_diffs == 0, res.check
    assert res.loaded, res.check
    assert res.after is not None and not res.after.playing and not res.after.paused
