"""An Ultimate's tape recorder and TAP player, driven through the Remote Menu (issue #584).

**Which products have them.** The recorder and the player are two separate
FPGA options (``CAPAB_C2N_RECORDER``, ``CAPAB_C2N_STREAMER``). For the
cartridges the firmware repository holds the gateware, and its top levels
set them (generics ``g_c2n_recorder`` / ``g_c2n_streamer``):

* **Playback** (the player) and **capture** (the recorder): the
  Ultimate-II+ and II+L (``u2p_riscv_lattice.vhd``, ``u2p_riscv.vhd``,
  ``u2p_nios2_solo.vhd`` set both).
* The 1541 Ultimate-II (``ultimate_mb_700a.vhd``,
  ``ultimate_riscv_700a.vhd``): the player always, the recorder **only on
  dual-drive builds** (``g_c2n_recorder => g_dual_drive``). Single-drive
  and dual-drive builds ship as separate update images; a cartridge
  flashed with a single-drive one can play a tape and cannot capture one.

**The Ultimate 64 family.** Its gateware is not in the firmware
repository, so the source cannot say which options it has. Measured
2026-11-28, n=1 per device: :func:`tape_require_supported` on a writable
directory returned the product title on an Ultimate 64 Elite and on an
Ultimate 64-II (products as ``/v1/info`` reports them; both firmware 3.15a,
core 1.50). So the Tape task menu there listed a capture item ("Capture
save to TAP" or "Finish Rec. to TAP"; which, and the full label list, were
not recorded): the recorder is offered on those two products at that
firmware. Nothing was chosen. On the Ultimate 64-II the Remote Menu opened
on a "SID changed. Please review settings" popup, which the driver answered
with Ok before browsing, as it does for that message. On the Ultimate 64
Elite a capture and a playback have since run ("Evidence" below). The
device reported as Ultimate 64-II is a C64 Ultimate board on a build
without the ``COMMODORE`` define, which reports that product name (the
``COMMODORE`` build, official firmware, reports "C64 Ultimate"; an Elite
II without that define reports "Ultimate 64-II" too); on that board a
capture and a playback have since run too ("Evidence" below). Other
Ultimate 64 family products
and firmware are unknown.

Do not assume a product either way: :func:`tape_require_supported` is the
check to run first, and a device that offers neither part raises
:class:`TapeUnsupportedError`. The harness has never been run against an
Ultimate-II+ or a 1541 Ultimate-II, so its REST transport,
``create_manager(backend="u64")``, the FTP storage helpers and the lock's
address handling are unproven there.

The firmware has no REST route for tape. The recorder and the player are
reached from its menus, so this module drives them over the Telnet Remote
Menu (:mod:`.ultimate64_remote_menu`) and checks files with ``storage_*``.

**What it does**

* :func:`tape_capture`: record the cassette **write** line to a named
  ``.tap`` file and report the file's path, size and status. A context
  manager: the capture starts on entry and is finished on exit, on one
  Remote Menu session that stays open in between (see "One session per
  capture" below).
* :func:`tape_capture_cancel`: choose "Capture save to TAP", see the name
  prompt, and cancel it, so that nothing is recorded and no file is created
  (#594).
* :func:`tape_play` / :func:`tape_stop`: start a ``.tap`` playing and stop it.
* :func:`tape_status`: what the Tape task menu shows right now.
* :func:`tape_load_and_verify`: type ``LOAD``, start the tape, wait the load
  out, stop the tape, and check that the program arrived.

For a capture to hold data the C64 has to write pulses:
:func:`c64_test_harness.tape.build_tape_pulse_stimulus`, or a ``SAVE`` to
device 1 from your own program.

**One session per capture** (GideonZ/1541ultimate#1166, closed; fix in #1167,
merged to upstream master on 2026-12-01 as 54140fc3d). As the issue reports
for upstream master 9709c50b2: the recorder stores the user interface of
the last tape command that had one and never clears it
(``tape_recorder.cc:60-62``); a Remote Menu session deletes its user
interface when the session ends
(``socket_gui.cc:205``); the recorder then uses the stored pointer for a
Finish that has no user interface of its own (the UCI
``CTRL_CMD_FINISH_CAPTURE``, which is the firmware's name for control-target
command ``$03``, not a harness constant) and, from its own task, for the "Error during
tape capture." popup (``tape_recorder.cc:324-327``). The sequence was not
run on hardware without the fix, so what the call on freed memory does on
a device is not known. So :class:`TapeCaptureSession` keeps the session
that starts a capture open until that same session has finished it and a
fresh connection has shown that recording ended, never finishes from
another session by itself, and nothing in this module sends a UCI command.
A session that is still connected but shows something the driver does not
act on is left open (:class:`TapeCaptureSessionStuckError`), not closed.

What stays on firmware without #1167, whatever a client does:

* **A session that drops in the middle of a capture** (the process dies,
  the network goes away for longer than the firmware's keepalive allows)
  leaves the recorder recording with a deleted user interface, the state
  the issue describes. The handle reports it
  (:class:`TapeCaptureSessionLostError`) and does not paper over it. The
  process ending is the same thing: a capture that is still recording, or
  stuck, when the process exits loses its session then.
* **After any capture or cancelled capture the stored pointer stays**,
  because every session ends eventually. Nothing uses it while nothing
  records and no UCI Finish arrives.
* **A capture error while the session is open** is shown on that session
  from the recorder's own task, while the session's own task runs the
  browser on the same screen and keyboard. Whether two tasks driving one
  session at once is safe is not established: the issue does not say, and
  #1167 lists popups from the recorder's task on a telnet session among
  the things it does not cover. The driver answers that popup with one
  ``o`` before it does anything else and raises
  :class:`TapeCaptureFailedError`.

**Menu items, all chosen by name** (read from firmware source; the ones a
capture, a cancel and a playback use were found and chosen under these
names in the live runs, see "Evidence" below):

===========================  ==========================================  ==============================
Where                        Item                                        Source
===========================  ==========================================  ==============================
task menu, category          ``Tape``                                    ``tape_recorder.cc:108``,
                                                                         ``tape_controller.cc:76``
Tape, not recording          ``Sample tape to TAP`` (not driven here),   ``tape_recorder.cc:109-110``
                             ``Capture save to TAP``
Tape, recording              ``Finish Rec. to TAP``                      ``tape_recorder.cc:111``
Tape, a tape playing         ``Pause Tape Playback``                     ``tape_controller.cc:77``
Tape, a tape paused          ``Resume Tape Playback``,                   ``tape_controller.cc:78-79``
                             ``Stop Tape Playback``
a ``.tap`` file's menu       ``Enter (index)``, ``Run Tape``,            ``filetype_tap.cc:153-159``
                             ``Write to Tape``, ``Start Tape``
name prompt                  ``Give name for tap file..``                ``tape_recorder.cc:335``
name prompt, cancelled       RUN/STOP (``$11``): no file, no capture     ``ui_elements.cc:438-440``,
                                                                         ``tape_recorder.cc:382-383``
                                                                         (upstream master 9709c50b2)
after Finish                 popup ``Tape capture stopped.`` (Ok)        ``tape_recorder.cc:75``
capture error                popup ``Error during tape capture.`` (Ok)   ``tape_recorder.cc:327``
                                                                         (upstream master 9709c50b2)
===========================  ==========================================  ==============================

How the firmware behaves, as read:

* **The capture goes to the directory the browser is in** when the task
  menu is opened (``request_file`` opens the file under ``cmd->path``), so
  the driver browses into the target directory first. The two capture
  items are disabled where the path is not writable
  (``TapeRecorder::update_task_items``), and the root is not, so from the
  root the Tape category is listed only while something is recording or
  playing (``TaskMenu::init`` lists a category with at least one shown and
  enabled action).
* **"Capture save to TAP" times rising edges of the cassette write line**
  in phi2 ticks (the C64's 1 MHz clock; ``c2n_record.vhd`` counts
  ``phi2_tick``), which equal CPU cycles only while the CPU runs at 1 MHz,
  and pulls the sense line itself while it records
  (``TapeRecorder::start`` selects ``REC_SELECT_WRITE``; ``c2n_record.vhd``:
  ``pull_sense <= sel and enabled``). The motor line is not consulted (its
  term is commented out there). So a routine that toggles bit 3 of ``$01``
  is enough, and a KERNAL ``SAVE`` to device 1 sees the keys as pressed.
  Stopping the recorder adds one last interval of its own.
* **Stop is two steps.** The Tape menu offers ``Stop Tape Playback`` only
  while the tape is paused (``TapeController::update_task_items``), so
  :func:`tape_stop` chooses Pause and then Stop.
* **"Start Tape" presses play.** It resumes the C64 if the local menu had
  frozen it and starts the stream with the sense line asserted
  (``FileTypeTap::execute_st``, ``TapeController::start(1)``), after a
  lead-in of about 2.5 s. It types nothing: the C64 needs a ``LOAD``. ("Run
  Tape" resets the machine and types it; this module does not use it.)
* **Opening the Tape category runs nothing.** The task menu runs a
  category's action at once only when the category holds exactly one
  action, hidden ones included (``TaskMenu::select_item``); Tape holds
  three per subsystem.

**Rules, enforced before anything is sent**

* **The caller holds the device's** ``DeviceLock``. Every function checks it
  first, reads included, before any FTP or telnet connection.
* **A capture never targets** ``/Temp`` **or** ``/Flash``. The target path
  goes through the same check as ``storage_put_file`` before any menu
  action. A capture grows for as long as it runs: stop it, keep it short,
  and use a volume with ample free space. An existing file is never
  overwritten: the name must be free.
* **A name is 1..18 letters, digits,** ``_`` **or** ``-``; the firmware adds
  ``.tap``. Each character typed into the prompt is read back before the
  next, and the ENTER that creates the file is sent once.
* **A capture is finished by the session that started it**, which stays
  open in between and is closed only once nothing records behind it; a
  lost session is reported, never replaced.
* **The cancel key goes only into the name prompt.** RUN/STOP is sent once,
  after an empty prompt has been read on the screen, and the screen is read
  again afterwards; in the browser the same key is another command.
* **No memory or screen reads while the C64 does cassette I/O** (#573):
  :func:`tape_load_and_verify` sleeps for the tape's playing time and reads
  afterwards, and a :class:`TapeCaptureSession` makes no REST request
  between its start and its Finish.
* **The cassette buffer** ``$033C-$03FB`` **belongs to the KERNAL during a
  load.** :func:`tape_load_and_verify` reserves it in the transport's
  ``MemoryPolicy`` for the duration
  (:func:`c64_test_harness.tape.cassette_buffer_reserved`), uses no harness
  scratch there, and never passes ``override=``. Its own writes (clearing
  the load area and ``$AE/$AF``) go through the policy: if the policy
  refuses them the call stops before the ``LOAD`` is typed.

**Evidence.** Every menu name, prompt and popup above is read from the
1541ultimate source at upstream commit cc4af99e5 (the tape files were not
compared with a release tag), except where upstream master 9709c50b2 is
named. Device
contact so far: the read-only support check described above, and one run
of :func:`tape_capture_cancel` (2026-11-29, n=1, an Ultimate 64 Elite,
firmware 3.15a, core 1.50, running a work-in-progress firmware build
loaded into RAM; driven by a bench runner, not the pytest module): in a
writable directory it returned with the Tape items "Sample tape to TAP"
and "Capture save to TAP" read, nothing recording and no file created.
The live module ``tests/test_tape_live.py`` ran on an Ultimate 64 Elite
on 2026-11-30, n=2 (two separate runs): 5 passed each time, on a
work-in-progress firmware build carrying the fix from
GideonZ/1541ultimate#1167, loaded into RAM. In both a capture was started
and finished on one Remote Menu session (so on that build the session
that sent the name's ENTER kept drawing), no handle went stuck, no
session was lost, and a played ``.tap`` loaded. The same module,
unchanged, ran on a C64 Ultimate on 2026-11-30, n=2 (two separate runs,
under the DeviceLock, against the device's SD volume): 5 passed each
time, no skips, on the head of GideonZ/1541ultimate#1167 (commit
2e9ef87fb), unmodified, loaded into RAM with nothing flashed, so a
development build and not released C64 Ultimate firmware. No handle went
stuck there either, and the Remote Menu driver needed no change.
The runs are attributed to the C64 Ultimate board by the operator's
account. By source that build defines no ``COMMODORE`` and so reports
the product "Ultimate 64-II", the name the support check above
recorded; the product name it reported in the 2026-11-30 runs was not
recorded.
Not run: any released firmware (the C64 Ultimate's 1.1.0 included), any
firmware without #1167, the C64 Ultimate's USB volume; and the stuck,
lost-session and error-popup paths have not been exercised on a device
(fakes and source only). ``docs/tape.md`` § "Evidence grade" has it in
full.
A Tape menu
with a label outside the ones above stops the call
(``RemoteMenuUnexpectedScreenError``) rather than being read as a state.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..tape import PAL_CLOCK_HZ, TapFile, cassette_buffer_reserved, check_wait, parse_tap
from ..verify import LoadCheck, PrgFile
from . import ultimate64_remote_menu as _rm
from .device_lock import normalize_device_host
from .ultimate64_remote_menu import (
    MenuBox,
    Popup,
    RemoteMenuConnectError,
    RemoteMenuLockError,
    RemoteMenuNavigationError,
    RemoteMenuNotFoundError,
    RemoteMenuUnexpectedScreenError,
    RemoteMenuVerifyError,
    TelnetScreen,
    Ultimate64RemoteMenu,
    Ultimate64RemoteMenuError,
)
from .ultimate64_storage import (
    _ascii_fold,
    _check_path,
    storage_get_file,
    storage_list_dir,
)
from .ultimate64_temp_gc import lock_held_for, lock_shell_refusal

__all__ = [
    "TAPE_NAME_MAX",
    "TapeCancelResult",
    "TapeCancelVerifyError",
    "TapeCaptureFailedError",
    "TapeCaptureNotStoppedError",
    "TapeCaptureResult",
    "TapeCaptureSession",
    "TapeCaptureSessionLostError",
    "TapeCaptureSessionStuckError",
    "TapeCaptureNotOfferedError",
    "TapeLoadResult",
    "TapeMenuRejectedError",
    "TapePlayResult",
    "TapeStatus",
    "TapeUnsupportedError",
    "Ultimate64TapeMenu",
    "tape_abandon_left_open",
    "tape_capture",
    "tape_capture_cancel",
    "tape_capture_in_progress",
    "tape_load_and_verify",
    "tape_play",
    "tape_require_supported",
    "tape_status",
    "tape_stop",
]

_log = logging.getLogger(__name__)

TAPE_CATEGORY = "Tape"
ACTION_CAPTURE = "Capture save to TAP"
ACTION_FINISH = "Finish Rec. to TAP"
ACTION_PAUSE = "Pause Tape Playback"
ACTION_RESUME = "Resume Tape Playback"
ACTION_STOP = "Stop Tape Playback"
ACTION_START_TAPE = "Start Tape"
ACTION_SAMPLE = "Sample tape to TAP"
#: Every label the Tape category can hold, by the source. A submenu with any
#: other label is not read as a state: the call stops.
KNOWN_TAPE_ACTIONS = frozenset({
    ACTION_SAMPLE, ACTION_CAPTURE, ACTION_FINISH, ACTION_PAUSE, ACTION_RESUME, ACTION_STOP})
#: What the player adds to a ``.tap`` file's context menu.
TAP_FILE_ACTIONS = frozenset({"Enter (index)", "Run Tape", "Write to Tape", ACTION_START_TAPE})
NAME_PROMPT = "Give name for tap file.."
#: The two popups the recorder shows on its stored user interface, as
#: upstream master 9709c50b2 words them: after Finish
#: (``tape_recorder.cc:75``) and, from its own task, after a capture error
#: (``tape_recorder.cc:327``). The driver tells success from error by these.
CAPTURE_STOPPED = "Tape capture stopped."
CAPTURE_ERROR = "Error during tape capture."

#: Longest capture name: the prompt takes 22 characters and the firmware
#: appends ``.tap`` (``TapeRecorder::request_file``).
TAPE_NAME_MAX = 18
_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,%d}\Z" % TAPE_NAME_MAX)

#: How long a fresh connection may take to show an action's effect, when a
#: call passes no ``verify_timeout``.
DEFAULT_VERIFY_TIMEOUT = 15.0

#: A capture larger than this is sized but not read back.
MAX_CAPTURE_READ = 8 * 1024 * 1024

#: ``TapeController::start`` queues this pause before the tape's own data.
_LEAD_IN_SECONDS = 2.5
#: KERNAL ST bits that mean a tape read went wrong: short block, long
#: block, unrecoverable read error, checksum error.
_TAPE_ST_ERRORS = 0x3C


class TapeMenuRejectedError(Ultimate64RemoteMenuError):
    """The firmware answered a tape action with a popup instead of doing it.

    ``popup`` is its text (a file-system error for a capture; "Can't open
    TAP file.", "Error reading TAP file header." or "TAP file: invalid
    signature." for a tape). The popup was left open; closing the session
    ends it.
    """

    def __init__(self, message: str, *, popup: str, screen: tuple[str, ...] | None = None) -> None:
        super().__init__(message, enter_sent=True, screen=screen)
        self.popup = popup


class TapeUnsupportedError(Ultimate64RemoteMenuError):
    """The device's menus offer no tape capture, or no TAP player items.

    The recorder and the player are FPGA options, so whether a device has
    them depends on its product and build; the module docstring lists what
    is known. ``product`` is the title the device's screen shows.
    """

    def __init__(self, message: str, *, product: str,
                 screen: tuple[str, ...] | None = None) -> None:
        super().__init__(message, screen=screen)
        self.product = product


class TapeCaptureNotOfferedError(Ultimate64RemoteMenuError):
    """The device has a TAP player, but the Tape menu offers no capture in
    the directory asked about. The menus cannot tell these two causes apart:

    * the firmware does not treat that directory as writable (a
      write-protected card, a volume mounted read-only), whatever FTP
      allows there; or
    * this build has the player and no recorder, as a single-drive 1541
      Ultimate-II does, so no directory will ever offer a capture.

    Playback works either way. Raised by :func:`tape_require_supported`
    when it was given a ``.tap`` to ask the player with. ``product`` is the
    title the device's screen shows."""

    def __init__(self, message: str, *, product: str,
                 screen: tuple[str, ...] | None = None) -> None:
        super().__init__(message, screen=screen)
        self.product = product


class TapeCaptureNotStoppedError(Ultimate64RemoteMenuError):
    """Finishing a capture found no "Finish Rec. to TAP" to choose, but the
    capture's file still has a zero length field: the recorder writes that
    field when it closes the file, so the file may still be open. Do not
    delete it; read :func:`tape_status` and the device's own menu first."""


class TapeCaptureSessionLostError(Ultimate64RemoteMenuError):
    """The session that started a capture is gone, and the capture was not
    finished by it.

    The device closed the Remote Menu session, or a key could not be sent
    on it, before a fresh connection had shown that recording ended.
    **The capture may still be recording** (:func:`tape_status` says;
    ``path`` is its file). ``enter_sent`` says whether the Finish ENTER had
    gone out by then.

    No Finish is sent from another session for you. On firmware without
    GideonZ/1541ultimate#1167 the recorder still holds the user interface
    of the session that is gone (issue #1166), and by the source it uses it
    for the "Error during tape capture." popup: a capture error in this
    state calls into freed memory. What that does on a device is not known.
    The ways out, none of them taken automatically:

    * stop producing pulses, then finish the capture at the device's own
      menu, or with :meth:`Ultimate64TapeMenu.finish_orphaned_capture` (a
      Finish chosen in a new Remote Menu session; read its docstring);
    * power-cycle the device, which is the only thing that clears what the
      recorder holds (a ``reboot()`` restarts the C64, not the firmware);
    * run firmware that carries #1167.
    """

    def __init__(self, message: str, *, path: str, enter_sent: bool = False,
                 screen: tuple[str, ...] | None = None) -> None:
        super().__init__(message, enter_sent=enter_sent, screen=screen)
        self.path = path


class TapeCaptureSessionStuckError(Ultimate64RemoteMenuError):
    """The session that started a capture is still connected, but the driver
    will not drive it any further, and the capture was not shown finished.

    It showed a screen the driver does not act on (a popup it does not
    know, no browser, no task menu after the task key, a Tape menu with an
    unknown label), or something failed after the Finish ENTER
    (``enter_sent``). Nothing was resent. **The session has been left
    open**, so the recorder still holds a live user interface
    (GideonZ/1541ultimate#1166); it stays open for as long as this process
    runs or until :meth:`TapeCaptureSession.abandon`. ``path`` is the
    capture's file; :func:`tape_status` says whether it still records.

    :meth:`TapeCaptureSession.finish` refuses to drive a stuck session
    again. To end the capture: stop producing pulses and finish it at the
    device's own menu while the session is still open; or
    :meth:`~TapeCaptureSession.abandon` it and then choose among the ways
    out that :class:`TapeCaptureSessionLostError` lists.

    **An open session can be in the recorder's way** (read from source at
    upstream master 9709c50b2, not measured): recorder commands run under
    the recorder's own lock, a command that does not get it is not executed
    (``subsys.cc:19-25``), and the popups the recorder shows from inside a
    command are shown with it held. So a session left open on such a popup
    can make a Finish from the device's own menu, a Finish from another
    session and a new capture be silently not executed, until the session
    is closed. For that reason a session is left open only while a capture
    still shows or cannot be asked about; where the Finish ENTER had been
    sent (``enter_sent``), a later ``finish()`` asks a fresh connection
    again and closes the session once nothing records.
    """

    def __init__(self, message: str, *, path: str, enter_sent: bool = False,
                 screen: tuple[str, ...] | None = None,
                 capture_error: str | None = None) -> None:
        super().__init__(message, enter_sent=enter_sent, screen=screen)
        self.path = path
        #: The recorder's error popup text, if the session showed one.
        self.capture_error = capture_error


class TapeCaptureFailedError(Ultimate64RemoteMenuError):
    """The recorder reported a capture error on the session that started it.

    ``popup`` is the firmware's text ("Error during tape capture."). It was
    answered with Ok on that session before this was raised, unless
    ``session_open`` is true: then the one ``o`` did not make the popup go
    away, it was not pressed again, and the session has been left open
    under it (state ``"stuck"``; see :meth:`TapeCaptureSession.abandon`).
    By the source the recorder has then already stopped and closed the file
    (a FIFO overflow, a failed write, a medium that went away). ``result``
    is the file as found afterwards, or ``None`` when it could not be read.
    """

    def __init__(self, message: str, *, popup: str,
                 result: "TapeCaptureResult | None", session_open: bool = False) -> None:
        super().__init__(message, enter_sent=True)
        self.popup = popup
        self.result = result
        self.session_open = session_open


class TapeCancelVerifyError(Ultimate64RemoteMenuError):
    """The name prompt was cancelled, yet the device does not look untouched.

    :ivar status: the Tape menu a fresh session showed afterwards.
    :ivar new_files: names in the directory that were not there before.

    Nothing is deleted or stopped for you: if ``status.recording``, stop the
    capture with the Tape menu before touching a file.
    """

    def __init__(self, message: str, *, status: "TapeStatus",
                 new_files: tuple[str, ...]) -> None:
        super().__init__(message)
        self.status = status
        self.new_files = new_files


@dataclass(frozen=True)
class TapeStatus:
    """What the Tape task menu shows from the browser root.

    ``items`` are its labels (empty when the task menu lists no Tape
    category: nothing recording, nothing playing). ``playing`` means a tape
    is loaded and not paused; the firmware keeps it loaded until its last
    pulse has been played or it is stopped, so it can stay ``True`` after
    the C64 has finished loading.

    **An empty** ``items`` **does not show that the device has tape
    hardware**: an idle device and a product without it look the same from
    the root. :func:`tape_require_supported` tells them apart.
    """

    items: tuple[str, ...]

    @property
    def recording(self) -> bool:
        return ACTION_FINISH in self.items

    @property
    def playing(self) -> bool:
        return ACTION_PAUSE in self.items

    @property
    def paused(self) -> bool:
        return ACTION_STOP in self.items or ACTION_RESUME in self.items


@dataclass(frozen=True)
class TapeCaptureResult:
    """The capture file after :meth:`TapeCaptureSession.finish`.

    ``status`` is one of:

    * ``"ok"``: a TAP header, a length field equal to the data present, and
      at least one data byte;
    * ``"empty"``: a valid file with no data (nothing toggled the write line);
    * ``"length-mismatch"``: the header's length field disagrees with the
      file (``declared_length`` against ``data_length``);
    * ``"bad-header"``: not a TAP file, or shorter than its header;
    * ``"missing"``: no such file in the directory (``size`` is ``None``);
    * ``"unread"``: listed, but not read back (``read_file=False`` or over
      :data:`MAX_CAPTURE_READ`); only ``size`` is known. The header was not
      read, so the still-open check (:class:`TapeCaptureNotStoppedError`)
      did not run either: ``"unread"`` does not show that the file is closed.

    ``was_recording`` says whether the menu offered "Finish Rec. to TAP";
    ``popup`` is the popup the firmware showed after it (answered with Ok
    when it is the expected "Tape capture stopped."). ``tap`` is the parsed
    file when it has a header. ``capture_error`` is the recorder's error
    popup text when one was shown and answered; such a result is only ever
    seen on :class:`TapeCaptureFailedError`.
    """

    path: str
    size: int | None
    status: str
    declared_length: int | None
    data_length: int | None
    was_recording: bool
    popup: str | None
    tap: TapFile | None = None
    capture_error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok" and self.capture_error is None


@dataclass(frozen=True)
class TapeCancelResult:
    """What :func:`tape_capture_cancel` found once the session was closed.

    *menu* is the Tape submenu as read before the capture item was chosen,
    *status* the Tape menu on a fresh session afterwards (not recording, or
    the call would have raised).
    """

    directory: str
    menu: tuple[str, ...]
    status: TapeStatus


@dataclass(frozen=True)
class TapePlayResult:
    """Outcome of :func:`tape_play`: the file's menu as read, whether the
    one ENTER was sent, and the Tape menu a fresh connection then showed."""

    path: str
    dry_run: bool
    menu: tuple[str, ...]
    enter_sent: bool
    status: TapeStatus | None


@dataclass(frozen=True)
class TapeLoadResult:
    """Outcome of :func:`tape_load_and_verify`.

    ``check`` is what ``PrgFile.verify_load`` read once the wait was over.
    For a tape the KERNAL sets its end pointer from the tape's header before
    it reads the data, so a matching pointer shows that the header was read
    and the load ran; ``loaded`` also needs every byte to match (the area is
    zeroed first) and no tape error in ST.
    """

    check: LoadCheck
    waited_seconds: float
    play: TapePlayResult
    after: TapeStatus | None

    @property
    def loaded(self) -> bool:
        return self.check.complete and not (self.check.status & _TAPE_ST_ERRORS)


def _facts(sess: Any) -> Any:
    """Give *sess* the three things a capture's session records as they
    happen, if it does not have them yet, and return it.

    ``finish_sent``: the Finish ENTER went out on it. ``capture_error``:
    the recorder's error popup text, once read. ``finish_popup``: the
    "Tape capture stopped." text, once read. ``error_answered``: the one
    ``o`` the error popup gets has been sent on this session.
    """
    for name, default in (("finish_sent", False), ("capture_error", None),
                          ("finish_popup", None), ("error_answered", False)):
        if not hasattr(sess, name):
            setattr(sess, name, default)
    return sess


def read_string_box(scr: TelnetScreen, prompt: str) -> str | None:
    """The text in the string box titled *prompt*, or ``None`` if none is drawn.

    ``UIStringBox::init`` draws a bordered window of three rows: the prompt,
    a blank row, the edit field.
    """
    rows = scr.rows()
    for b in _rm._boxes(scr):
        inner = [rows[r][b.left + 1:b.right] for r in range(b.top + 1, b.bottom)]
        if len(inner) == 3 and inner[0].strip() == prompt:
            return inner[2].strip()
    return None


def _require_lock(host: str, operation: str) -> None:
    """The same gate as the Remote Menu driver and the storage helpers: this
    process holds the lock, or is the child of a verified lock shell (#582)."""
    why = None if lock_held_for(host) else lock_shell_refusal(host)
    if why is not None:
        raise RemoteMenuLockError(
            f"refusing {operation} on {host}: this process does not hold the device's "
            f"DeviceLock ({why}). Take it first, e.g. "
            f"DeviceLock({host!r}).acquire_or_raise(timeout=...).")


def _product(rows: tuple[str, ...]) -> str:
    """The product title on the screen's first row, without its ``***`` marks."""
    parts = [p.strip() for p in rows[0].split("***") if p.strip()] if rows else []
    return parts[0] if parts else (rows[0].strip() if rows else "unknown product")


_UNSUPPORTED_HINT = (
    "The tape recorder and TAP player are FPGA options: whether a device has them "
    "depends on its product and build (docs/tape.md lists what is known).")


def _capture_target(directory: str, name: str) -> tuple[list[str], str]:
    """Validate a capture target; return the directory's parts and the file's path.

    Raises ``ValueError`` for ``/Temp`` and ``/Flash`` and every path the
    storage helpers refuse to write, before anything is connected.
    """
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError(
            f"capture name {name!r} must be 1..{TAPE_NAME_MAX} letters, digits, '_' or "
            "'-', without an extension (the firmware adds .tap)")
    if not isinstance(directory, str) or not directory.startswith("/"):
        raise ValueError(f"capture directory {directory!r} must be absolute, like /USB1/captures")
    path = f"{directory}/{name}.tap"
    parts = _check_path(path, write=True)
    # The browser's own limits (name-field widths, printable characters).
    _rm._split_path(path)
    return parts[:-1], path


class Ultimate64TapeMenu(Ultimate64RemoteMenu):
    """The Remote Menu driver with the tape actions.

    The module-level functions (:func:`tape_capture` and the rest)
    are the public way in: they add the path and storage checks. These
    methods only drive the menu. All of them keep the base driver's rules:
    the lock is checked before every connection, the highlight is read back
    after every key, and each state-changing ENTER is sent once and its
    effect read from a fresh connection.

    One exception to "no session outlives a call": :meth:`open_capture`
    returns its session open, and :meth:`finish_capture` takes it back,
    because a capture must be finished by the session that started it
    (GideonZ/1541ultimate#1166). :class:`TapeCaptureSession` owns that
    session in between.
    """

    # -- navigation ---------------------------------------------------------
    def _enter_directory(self, sess: Any, parts: list[str]) -> str:
        """Browse into ``/parts[0]/parts[1]/...`` and return the path shown."""
        vol, dirs = parts[0], parts[1:]
        view = self._view(sess)
        root_names = [e.name for e in view.entries]
        hits = [n for n in root_names if n.casefold() == vol.casefold()]
        if len(hits) != 1:
            raise RemoteMenuNotFoundError(
                f"volume {vol!r} is not on {self.host}'s root (it shows {root_names})",
                screen=view.rows)
        dev_vol = hits[0]
        self._select(sess, lambda e: e.name == dev_vol, f"volume {dev_vol}")
        current = f"/{dev_vol}/"
        view = self._enter(sess, current)
        for d in dirs:
            self._check_fits(d, view)
            self._select(sess, lambda e, d=d: e.name == d and e.kind == "DIR" and not e.truncated,
                         f"directory {d!r}")
            current = f"{current}{d}/"
            view = self._enter(sess, current)
        return current

    def _open_tape(self, sess: Any, what: str) -> MenuBox | None:
        """Open the task menu and its Tape category; ``None`` if it lists none."""
        top = self._open_tasks(sess, what)
        if TAPE_CATEGORY not in _rm._labels(top):
            return None
        self._highlight(sess, TAPE_CATEGORY, "the task menu")
        sess.press("RIGHT")
        view = self._view(sess)
        if view.popup is not None:
            raise RemoteMenuUnexpectedScreenError(
                f"a popup {view.popup.message!r} opened instead of the Tape submenu",
                screen=view.rows)
        if read_string_box(sess.screen, NAME_PROMPT) is not None:
            raise RemoteMenuUnexpectedScreenError(
                "opening the Tape category opened the file-name prompt: this build runs "
                "a tape action as soon as the category is opened. Nothing was typed; "
                "closing the session cancels the prompt.", screen=view.rows)
        sub = view.menu
        if sub is None or sub.labels == top.labels:
            raise RemoteMenuNavigationError(
                "RIGHT on 'Tape' opened no submenu; not resending", screen=view.rows)
        unknown = [label for label in _rm._labels(sub) if label not in KNOWN_TAPE_ACTIONS]
        if unknown:
            raise RemoteMenuUnexpectedScreenError(
                f"the Tape menu on {self.host} holds {unknown}, which this driver does not "
                f"know (it knows {sorted(KNOWN_TAPE_ACTIONS)}). Its state cannot be read "
                "from labels it does not know, so nothing was chosen.", screen=view.rows)
        return sub

    def _overlay_popup(self, sess: Any) -> Popup | None:
        """A popup on the screen that is not the name prompt itself.

        ``read_view`` takes a three-row box whose last row holds only button
        words for a popup, and the name prompt is one while the text typed
        so far is ``No`` or ``Ok``.
        """
        popup = self._view(sess).popup
        if popup is not None and popup.message == NAME_PROMPT:
            return None
        return popup

    def _refuse_overlay(self, sess: Any, what: str, doing: str) -> None:
        popup = self._overlay_popup(sess)
        if popup is not None:
            self._seen_messages.append(popup.message)
            raise RemoteMenuUnexpectedScreenError(
                f"{what}: a popup {popup.message!r} {list(popup.buttons)} is on the screen "
                f"{doing}; a key now would answer it. Stopping; closing the session "
                "cancels the prompt.", screen=self._view(sess).rows)

    def _await_popup(self, sess: Any, timeout: float, *, expected: bool) -> Popup | None:
        """Read the committing session for a popup.

        With *expected* the wait lasts until one appears or *timeout*.
        Without, it ends as soon as the session has redrawn and gone quiet
        (or stayed silent for one ``first_byte_timeout``): an error popup
        comes with the redraw that follows the ENTER.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(deadline - time.monotonic(), self.timing.idle_gap)
            try:
                sess.drain(expect=True, max_drain=remaining)
            except RemoteMenuUnexpectedScreenError:
                return None
            view = self._view(sess)
            if view.popup is not None:
                self._seen_messages.append(view.popup.message)
                return view.popup
            if not expected or sess.eof or time.monotonic() >= deadline:
                return None

    def _poll_status(self, want: Callable[[TapeStatus], bool], what: str,
                     timeout: float | None) -> TapeStatus:
        if timeout is None:
            timeout = DEFAULT_VERIFY_TIMEOUT
        deadline = time.monotonic() + timeout
        while True:
            time.sleep(self.timing.poll_interval)
            try:
                status = self.tape_status()
            except RemoteMenuLockError:
                raise
            except Ultimate64RemoteMenuError as exc:
                raise RemoteMenuVerifyError(
                    f"{what}: ENTER sent once; a fresh connection then failed: {exc}",
                    enter_sent=True, screen=exc.screen) from exc
            if want(status):
                return status
            if time.monotonic() >= deadline:
                raise RemoteMenuVerifyError(
                    f"{what}: ENTER sent once; after {timeout:.0f} s the Tape menu still "
                    f"shows {list(status.items)}. Not resent.", enter_sent=True)

    # -- reading --------------------------------------------------------------
    def tape_status(self) -> TapeStatus:
        """The Tape task menu as a fresh session at the root shows it."""
        sess = self._open("tape_status")
        try:
            sub = self._open_tape(sess, "tape_status")
            return TapeStatus(_rm._labels(sub) if sub is not None else ())
        finally:
            sess.close()

    def has_player(self, path: str) -> bool:
        """Whether the ``.tap`` at *path* gets the player's context items.

        They do not depend on where the file is or whether the directory is
        writable (``FileTypeTap::fetch_context_items``). Opens the file's
        menu and chooses nothing.
        """
        _rm._split_path(path)
        sess = self._open(f"TAP player check on {path}")
        try:
            self._navigate(sess, path)
            return bool(TAP_FILE_ACTIONS & set(self._open_menu(sess, path).labels))
        finally:
            sess.close()

    def require_recorder(self, parts: list[str], tap_path: str | None = None) -> str:
        """Check that the Tape menu inside directory *parts* offers a capture.

        With a recorder, a writable directory always lists the Tape
        category with "Capture save to TAP" (or "Finish Rec. to TAP" while
        one runs). Returns the product title; chooses nothing.

        No capture item has two possible causes that look the same in this
        menu: no recorder, or a directory the firmware does not treat as
        writable. With *tap_path* (a ``.tap`` on the device) the player is
        asked as well, and it does not depend on writability.

        :raises TapeCaptureNotOfferedError: no capture item, but the
            ``.tap`` at *tap_path* has the player's items: a directory that
            is not writable, or a build with a player and no recorder.
        :raises TapeUnsupportedError: no capture item, and no *tap_path* or
            no player either.
        """
        what = f"tape support check in /{'/'.join(parts)}"
        sess = self._open(what)
        try:
            shown = self._enter_directory(sess, parts)
            sub = self._open_tape(sess, what)
            view = self._view(sess)
            product = _product(view.rows)
            labels = _rm._labels(sub) if sub is not None else ()
        finally:
            sess.close()
        if ACTION_CAPTURE in labels or ACTION_FINISH in labels:
            return product
        seen = f"Tape menu: {list(labels) or 'not listed'}"
        if tap_path is not None and self.has_player(tap_path):
            raise TapeCaptureNotOfferedError(
                f"{product} at {self.host} has a TAP player ({tap_path} gets its menu "
                f"items) but offers no tape capture in {shown} ({seen}). Either the "
                "directory is not writable to the firmware (check the medium's write "
                "protection, or try another directory), or this build has a player and no "
                "recorder, as a single-drive 1541 Ultimate-II does. Playback is available "
                "either way.",
                product=product, screen=view.rows)
        asked = ("no TAP player either" if tap_path is not None
                 else "on a product that has a recorder this means the directory is not "
                      "writable; pass tap_path= to tell the two apart")
        raise TapeUnsupportedError(
            f"{product} at {self.host} offers no tape capture in {shown} ({seen}); {asked}. "
            f"{_UNSUPPORTED_HINT}", product=product, screen=view.rows)

    # -- capture --------------------------------------------------------------
    def _highlight_capture(self, sess: Any, parts: list[str], what: str) -> tuple[str, ...]:
        """Browse into *parts*, open Tape and highlight the capture item."""
        self._enter_directory(sess, parts)
        sub = self._open_tape(sess, what)
        if sub is None:
            view = self._view(sess)
            product = _product(view.rows)
            raise TapeUnsupportedError(
                f"{what}: {product} lists no 'Tape' category in this directory. "
                f"{_UNSUPPORTED_HINT} On a product that has a recorder this means the "
                "directory is not writable.", product=product, screen=view.rows)
        return _rm._labels(self._highlight(sess, ACTION_CAPTURE, "the Tape task menu"))

    def _enter_capture_prompt(self, sess: Any, what: str) -> None:
        """ENTER on the highlighted capture item; an empty name prompt must open."""
        sess.press("ENTER")
        view = self._view(sess)
        if view.popup is not None:
            self._seen_messages.append(view.popup.message)
            raise TapeMenuRejectedError(
                f"{what}: the firmware showed {view.popup.message!r} instead of the "
                "name prompt", popup=view.popup.message, screen=view.rows)
        if read_string_box(sess.screen, NAME_PROMPT) != "":
            raise RemoteMenuUnexpectedScreenError(
                f"{what}: no empty {NAME_PROMPT!r} prompt after choosing "
                f"{ACTION_CAPTURE!r}; nothing typed, not resending", screen=view.rows)

    def cancel_capture_prompt(self, parts: list[str]) -> tuple[str, ...]:
        """Tape > "Capture save to TAP" in directory *parts*, cancelled at the prompt.

        Chooses the item by name, reads the empty name prompt on the screen,
        sends one RUN/STOP, reads the screen again (the prompt must be gone)
        and closes the session. Nothing is typed and no ENTER follows, so the
        firmware opens no file and starts nothing
        (``TapeRecorder::request_file`` needs a positive result and a name;
        source-read, see the module docstring). Returns the Tape submenu's
        labels as read. The recorder has stored this session's user
        interface by then (GideonZ/1541ultimate#1166; see
        :func:`tape_capture_cancel`).

        The session is closed on every path (closing one abandons a prompt
        that is still showing), except under the recorder's "Error during
        tape capture." popup: then it is left open until the process ends
        (:meth:`_close_unless_recorder_popup`). This method does not look at the device
        afterwards: :func:`tape_capture_cancel` does, on the failure paths
        too.
        """
        what = f"cancelled tape capture prompt in /{'/'.join(parts)}"
        sess = self._open(what)
        try:
            labels = self._highlight_capture(sess, parts, what)
            self._enter_capture_prompt(sess, what)
            sess.cancel_box()
            if read_string_box(sess.screen, NAME_PROMPT) is not None:
                raise RemoteMenuNavigationError(
                    f"{what}: the name prompt is still showing after one RUN/STOP; not "
                    "sending it again. Closing the session abandons the prompt.",
                    screen=self._view(sess).rows)
        finally:
            self._close_unless_recorder_popup(sess, what)
        return labels

    def open_capture(self, parts: list[str], name: str, *,
                     dry_run: bool = False) -> tuple[tuple[str, ...], Any]:
        """Tape > "Capture save to TAP" in directory *parts*, named *name*.

        Returns ``(labels, session)``: the Tape submenu's labels as read, and
        **the session that sent the command, still open**. The caller keeps
        it until the capture is finished and passes it to
        :meth:`finish_capture`: by GideonZ/1541ultimate#1166 the recorder
        keeps this session's user interface, and a session's user interface
        is deleted when the session ends. The ENTER on the menu item only
        opens the name prompt; the file is created by the ENTER that ends
        the name, which is the one sent once.

        A dry run stops with the menu item highlighted, closes its session
        (no tape command was sent, so the recorder holds nothing of it) and
        returns ``(labels, None)``. An error before the name's ENTER closes
        the session (no file exists yet).

        **Once that ENTER has been sent this method never closes the
        session**, whatever happens next (a popup, a failed read, a
        ``KeyboardInterrupt``): a capture may be recording, and closing
        would leave it behind a deleted user interface. The exception then
        carries the open session as its ``capture_session`` attribute, and
        whoever catches it owns the session. :meth:`TapeCaptureSession.start`
        does that.
        """
        what = f"tape capture to /{'/'.join(parts)}/{name}.tap"
        once = _rm._Once()
        sess = self._open(what)
        keep = False
        try:
            labels = self._highlight_capture(sess, parts, what)
            if dry_run:
                return labels, None
            self._enter_capture_prompt(sess, what)
            for i, ch in enumerate(name):
                sess.type_char(ch)
                # Checked after every character, so also before the next one
                # and before the ENTER below.
                self._refuse_overlay(sess, what, f"after typing {name[:i + 1]!r}")
                shown = read_string_box(sess.screen, NAME_PROMPT)
                if shown != name[:i + 1]:
                    raise RemoteMenuNavigationError(
                        f"{what}: after typing {name[:i + 1]!r} the prompt shows {shown!r}; "
                        "stopping. Closing the session cancels the prompt, so no file is "
                        "created.", screen=self._view(sess).rows)
            once.enter(sess, what, self.host)
            popup = self._await_popup(sess, self.timing.first_byte_timeout, expected=False)
            if popup is not None:
                raise TapeMenuRejectedError(
                    f"{what}: the firmware answered {popup.message!r} instead of starting "
                    "the capture. The popup was left open.", popup=popup.message,
                    screen=self._view(sess).rows)
            keep = True
            return labels, sess
        except BaseException as exc:
            if isinstance(exc, Ultimate64RemoteMenuError):
                exc.enter_sent = once.sent
            if once.sent:
                keep = True
                exc.capture_session = sess      # type: ignore[attr-defined]
            raise
        finally:
            if not keep:
                self._close_unless_recorder_popup(sess, what)

    def confirm_recording(self, what: str, verify_timeout: float | None = None) -> TapeStatus:
        """Fresh connections must show "Finish Rec. to TAP" within the timeout.

        They open the Tape menu and choose nothing, so they send the
        recorder no command and do not replace the session it holds.
        """
        return self._poll_status(lambda s: s.recording, what, verify_timeout)

    def _answer_recorder_popup(self, sess: Any, popup: Popup, what: str) -> Popup | None:
        """One ``o`` on a recorder popup; return the popup the screen shows next."""
        if popup.message == CAPTURE_ERROR:
            _facts(sess).error_answered = True      # its one key, whoever sends it
        sess.press("OK")
        nxt = self._view(sess).popup
        if nxt is not None and nxt.message == popup.message:
            raise RemoteMenuUnexpectedScreenError(
                f"{what}: the popup {popup.message!r} is still showing after one 'o'; "
                "not pressing again", screen=self._view(sess).rows)
        if nxt is not None:
            self._seen_messages.append(nxt.message)
        return nxt

    def _close_unless_recorder_popup(self, sess: Any, what: str) -> None:
        """Close a session no handle owns, unless the recorder's error
        popup is on it (:meth:`error_popup_showing` says why). That popup
        can meet any session that has sent the recorder a command: an error
        an earlier capture left unshown is shown on whichever user interface
        the recorder holds next.

        The popup is answered with one ``o``, as :meth:`_finish_on` answers
        it, unless this session has already sent it that key; the screen is
        read again, and the session is closed only if the popup is gone. If
        it is still there the session is left open and recorded for its
        device (:func:`tape_abandon_left_open`), and no capture, cancel or
        orphan finish is started on that device meanwhile. Never a second
        ``o``.
        """
        if not self.error_popup_showing(sess):
            sess.close()
            return
        if not _facts(sess).error_answered:
            sess.error_answered = True
            _log.error("Remote Menu on %s: %s: the recorder's %r popup is on the session; "
                       "answering with Ok", self.host, what, CAPTURE_ERROR)
            try:
                sess.press("OK")
            except Ultimate64RemoteMenuError:
                pass                            # the session is gone, or it drew nothing
            if sess.eof or not self.error_popup_showing(sess):
                sess.close()
                return
        with _HELD_LOCK:
            _LEFT_OPEN.setdefault(_held_key(self.host), []).append(sess)
        _log.error("Remote Menu on %s: %s: the recorder's %r popup is still on the session "
                   "after one 'o'; the session is LEFT OPEN, and no capture is started on "
                   "this device until c64_test_harness.backends.ultimate64_tape."
                   "tape_abandon_left_open() or the end of this process",
                   self.host, what, CAPTURE_ERROR)

    def error_popup_showing(self, sess: Any) -> bool:
        """Whether the recorder's "Error during tape capture." popup is on
        *sess*'s screen now. Reads what the device has sent; sends nothing.

        That popup is not the session's own command's: by the source
        (upstream master 9709c50b2) the recorder's task shows it on the user
        interface the recorder holds (``tape_recorder.cc:322-329``). A
        session is therefore never closed by the harness while it shows;
        see :meth:`TapeCaptureSession.abandon`.
        """
        try:
            sess.drain(expect=False)
        except Ultimate64RemoteMenuError:
            pass
        popup = self._view(sess).popup
        showing = popup is not None and popup.message == CAPTURE_ERROR
        if showing:
            _facts(sess).capture_error = CAPTURE_ERROR
        return showing

    def _finish_on(self, sess: Any, what: str, once: Any,
                   settle_timeout: float) -> tuple[bool, str | None, str | None]:
        """Choose Finish on *sess*, whose browser shows.

        Returns ``(was_recording, popup, error)``. The two popups the
        recorder is known to show (:data:`CAPTURE_STOPPED`,
        :data:`CAPTURE_ERROR`, each with Ok alone) are answered with one
        ``o`` each; *error* is the error popup's text when it was shown,
        before or after the Finish. Any other popup before the Finish stops
        the call without a key; one after it is returned and left open.
        """
        error: str | None = None
        _facts(sess)
        view = self._view(sess)
        before = view.popup
        if before is not None:
            self._seen_messages.append(before.message)
            if before.message != CAPTURE_ERROR or before.buttons != ("Ok",):
                raise RemoteMenuUnexpectedScreenError(
                    f"{what}: a popup {before.message!r} {list(before.buttons)} is on the "
                    "session that started the capture; stopping without a key",
                    screen=view.rows)
            error = sess.capture_error = before.message
            _log.error("Remote Menu on %s: %s: the recorder reported %r; answering with Ok",
                       self.host, what, before.message)
            if self._answer_recorder_popup(sess, before, what) is not None:
                raise RemoteMenuUnexpectedScreenError(
                    f"{what}: another popup followed {before.message!r}; stopping "
                    "without a key", screen=self._view(sess).rows)
            view = self._view(sess)
        if view.path is None or view.menu is not None:
            raise RemoteMenuUnexpectedScreenError(
                f"{what}: the session that started the capture does not show the browser; "
                "stopping without a key", screen=view.rows)
        sub = self._open_tape(sess, what)
        if sub is None or ACTION_FINISH not in _rm._labels(sub):
            return False, None, error
        self._highlight(sess, ACTION_FINISH, "the Tape task menu")
        try:
            once.enter(sess, what, self.host)
        finally:
            # Recorded here, on the session, the moment the ENTER goes out:
            # whatever interrupts the rest, the Finish is never sent again.
            sess.finish_sent = sess.finish_sent or once.sent
        popup = self._await_popup(sess, settle_timeout, expected=True)
        shown: str | None = None
        for _ in range(2):
            if (popup is None or popup.buttons != ("Ok",)
                    or popup.message not in (CAPTURE_STOPPED, CAPTURE_ERROR)):
                break
            if popup.message == CAPTURE_ERROR:
                # Recorded before the key: a capture the recorder reported as
                # failed stays failed, whatever becomes of the popup.
                error = sess.capture_error = popup.message
                _log.error("Remote Menu on %s: %s: the recorder reported %r; answering "
                           "with Ok", self.host, what, popup.message)
            else:
                shown = sess.finish_popup = popup.message
            popup = self._answer_recorder_popup(sess, popup, what)
        if popup is not None:
            shown = popup.message
            if popup.message == CAPTURE_ERROR:
                error = sess.capture_error = popup.message
            _log.warning("Remote Menu on %s: %s: unexpected popup %r %s left open",
                         self.host, what, popup.message, list(popup.buttons))
        return True, shown, error

    def finish_capture(self, sess: Any, path: str, *, settle_timeout: float = 30.0,
                       verify_timeout: float | None = None
                       ) -> tuple[bool, str | None, str | None]:
        """Tape > "Finish Rec. to TAP" **on the session that started the capture**.

        *sess* is what :meth:`open_capture` returned. Returns
        ``(was_recording, popup, error)`` as :meth:`_finish_on` describes.
        Nothing is sent when the menu does not offer the item.

        **The session is closed only when nothing is recording behind it**:
        after its own Tape menu offered no Finish, or after a fresh
        connection showed that recording ended. It is also closed when it is
        already gone. On every other path it is left open, because closing
        a connected session over a running capture is what
        GideonZ/1541ultimate#1166 describes:

        * no lock at the call: ``RemoteMenuLockError`` before any key; call
          again once it is held.
        * the device closed the session, or a key could not be sent:
          :class:`TapeCaptureSessionLostError` (the session is closed; it
          was gone). No other session is tried.
        * a screen the driver does not act on before the Finish ENTER:
          :class:`TapeCaptureSessionStuckError`. Session open; not to be
          driven again.
        * a failure after the Finish ENTER (a popup that stays; **the lock
          lost before the fresh-connection check**): if a fresh connection
          shows nothing recording, the session is closed and the failure is
          raised with ``capture_over = True``; otherwise
          :class:`TapeCaptureSessionStuckError` with ``enter_sent`` set,
          session open. The Finish ENTER is never sent twice.
        * **the recorder's "Error during tape capture." popup is on the
          session**: never closed here, whatever a fresh connection shows.
          :class:`TapeCaptureSessionStuckError`, session open.

        What the session saw is kept on it for the caller: ``finish_sent``,
        ``capture_error`` and ``finish_popup``, each set the moment it
        happened, so a failure or an interrupt afterwards cannot lose them.
        * the Finish ENTER was sent and fresh connections still show a
          capture: ``RemoteMenuVerifyError``. Session open.
        * anything else that interrupts it (``KeyboardInterrupt``): session
          open.

        ``sess.closed`` tells the caller which it was.
        """
        what = f"finish tape capture to {path}"
        self._require_lock(what)
        once = _rm._Once()

        def lost(why: str, screen: tuple[str, ...] | None = None) -> TapeCaptureSessionLostError:
            return TapeCaptureSessionLostError(
                f"{what} on {self.host}: {why}. The capture was not shown finished and may "
                "still be recording; no Finish was sent from another session. On firmware "
                "without GideonZ/1541ultimate#1167 the recorder still holds that session's "
                "deleted user interface (#1166): stop the C64 writing pulses, read "
                "tape_status(), and see TapeCaptureSessionLostError for the ways to end "
                "the capture.", path=path, enter_sent=once.sent, screen=screen)

        def stuck(why: str, screen: tuple[str, ...] | None = None) -> TapeCaptureSessionStuckError:
            return TapeCaptureSessionStuckError(
                f"{what} on {self.host}: {why}. Nothing was resent. The session that "
                "started the capture is still connected and has been LEFT OPEN, so the "
                "recorder still holds a live user interface; it will not be driven again. "
                "The capture was not shown finished: read tape_status(), stop the C64 "
                "writing pulses, and see TapeCaptureSessionStuckError.",
                path=path, enter_sent=once.sent, screen=screen,
                capture_error=_facts(sess).capture_error)

        _facts(sess)

        try:
            sess.drain(expect=False)
            if sess.eof:
                raise lost("the device closed the Remote Menu session that started "
                           "the capture")
            was_recording, popup, error = self._finish_on(sess, what, once, settle_timeout)
            if was_recording:
                # Before the session is closed: only a fresh connection that
                # shows no capture makes closing it safe.
                self._poll_status(lambda s: not s.recording, what, verify_timeout)
        except TapeCaptureSessionLostError:
            sess.close()
            raise
        except RemoteMenuLockError as exc:
            if not once.sent:
                raise                   # refused before any key: nothing was sent
            # The lock went after the Finish ENTER. That ENTER is not "nothing
            # sent", and without the lock nothing can be asked: leave the
            # session open and never drive it again.
            raise stuck("the DeviceLock was lost after the Finish ENTER, before a fresh "
                        f"connection could show whether recording ended ({exc})") from exc
        except RemoteMenuVerifyError as exc:
            if sess.eof:
                sess.close()
                raise lost(f"the session ended after the Finish ENTER and the capture "
                           f"could not be shown finished ({exc})", exc.screen) from exc
            raise RemoteMenuVerifyError(
                f"{exc} The session that started the capture has been left open.",
                enter_sent=True, screen=exc.screen) from exc
        except Ultimate64RemoteMenuError as exc:
            exc.enter_sent = once.sent
            if sess.eof or isinstance(exc, RemoteMenuConnectError):
                sess.close()
                raise lost("the Remote Menu session that started the capture is gone "
                           f"({exc})", exc.screen) from exc
            if not once.sent:
                raise stuck(f"the session could not be driven to Finish: {exc}",
                            exc.screen) from exc
            # Something failed after the Finish ENTER (a popup that stayed,
            # say). If a fresh connection shows that nothing records, the
            # session is closed like any other: left open on a recorder
            # popup it would only keep other recorder commands out.
            # That holds for the popups of the session's own command. The
            # recorder's error popup is its task's, not the session's: while
            # it shows, the session is never closed here.
            if self.error_popup_showing(sess):
                raise stuck("after the Finish ENTER the recorder's "
                            f"{CAPTURE_ERROR!r} popup is still on the session, which is "
                            f"therefore not closed ({exc})", exc.screen) from exc
            try:
                over = self.capture_over()
            except RemoteMenuLockError as lock_exc:
                raise stuck("the DeviceLock was lost after the Finish ENTER, before a "
                            "fresh connection could show whether recording ended "
                            f"({exc}; {lock_exc})", exc.screen) from exc
            if over:
                sess.close()
                exc.capture_over = True     # type: ignore[attr-defined]
                if hasattr(exc, "add_note"):
                    exc.add_note("The Finish ENTER had been sent, and a fresh connection "
                                 "shows nothing recording: the capture is over and its "
                                 "session was closed.")
                raise
            raise stuck(f"after the Finish ENTER: {exc}", exc.screen) from exc
        # This read waits one idle gap for what the device has sent. An error
        # popup the recorder's task draws later than that is not seen and the
        # session is closed: the window is narrowed here, not closed.
        if self.error_popup_showing(sess):
            raise stuck(f"the recorder's {CAPTURE_ERROR!r} popup is on the session, which "
                        "is therefore not closed")
        sess.close()
        return was_recording, popup, error

    def capture_over(self) -> bool:
        """Whether a fresh connection shows that nothing is recording.

        ``False`` when a capture shows or the Tape menu could not be read;
        ``RemoteMenuLockError`` without the lock. Chooses nothing.
        """
        try:
            return not self.tape_status().recording
        except RemoteMenuLockError:
            raise
        except Ultimate64RemoteMenuError:
            return False

    def finish_orphaned_capture(self, *, settle_timeout: float = 30.0,
                                verify_timeout: float | None = None
                                ) -> tuple[bool, str | None, str | None]:
        """Finish a capture from a **new** session. Recovery only; never automatic.

        For a capture whose starting session is gone
        (:class:`TapeCaptureSessionLostError`) and that still records. Not
        the way to finish a capture: :class:`TapeCaptureSession` finishes on
        the session that started it.

        What the source says about this call (upstream master 9709c50b2;
        not run on a device): a Finish chosen in a Remote Menu session
        carries that session's user interface, and the recorder stores it
        before the Finish branch uses it (``tape_recorder.cc:60-63``), so
        this Finish shows its popup on a live session. What it does not
        change (GideonZ/1541ultimate#1166): until that moment the recorder
        holds the deleted one, and its own task uses it for the capture
        error popup; and once this session closes, the recorder holds a
        deleted user interface again, as it does after every capture.

        Returns ``(was_recording, popup, error)``; nothing is sent when the
        menu offers no Finish. Check the file with ``storage_*`` afterwards.

        Refused, before any connection, while this process still holds the
        open session of a capture on this host (recording or stuck): that
        capture is not orphaned. Finish it with its handle, or
        :meth:`TapeCaptureSession.abandon` it first.
        """
        what = "finish orphaned tape capture"
        _refuse_under_recorder_popup(self.host, what)
        live = tape_capture_in_progress(self.host)
        if live is not None:
            raise Ultimate64RemoteMenuError(
                f"{what} on {self.host}: this process still holds the open session of "
                f"the capture to {live.path} (state {live.state!r}), so it is not "
                "orphaned. Finish it with its own handle "
                "(tape_capture_in_progress(host).finish()), or abandon() it first.")
        _log.warning("Remote Menu on %s: finishing a capture from a new session "
                     "(recovery; see GideonZ/1541ultimate#1166)", self.host)
        once = _rm._Once()
        sess = self._open(what)
        try:
            was_recording, popup, error = self._finish_on(sess, what, once, settle_timeout)
        except Ultimate64RemoteMenuError as exc:
            exc.enter_sent = once.sent
            raise
        finally:
            # Once its Finish was sent, this session is the one the recorder
            # holds. It is not closed under the recorder's own error popup.
            self._close_unless_recorder_popup(sess, what)
        if was_recording:
            self._poll_status(lambda s: not s.recording, what, verify_timeout)
        return was_recording, popup, error

    # -- playback -------------------------------------------------------------
    def start_tape(self, path: str, *, dry_run: bool = False,
                   verify_timeout: float | None = None) -> TapePlayResult:
        """Choose "Start Tape" on the ``.tap`` at *path*."""
        _rm._split_path(path)
        what = f"Start Tape on {path}"
        once = _rm._Once()
        sess = self._open(what)
        try:
            entry = self._navigate(sess, path)
            offered = self._open_menu(sess, path)
            if entry.kind.upper() == "TAP" and not TAP_FILE_ACTIONS & set(offered.labels):
                view = self._view(sess)
                product = _product(view.rows)
                raise TapeUnsupportedError(
                    f"{what}: {product} offers no tape action for a .tap file (its menu: "
                    f"{list(offered.labels)}). {_UNSUPPORTED_HINT}",
                    product=product, screen=view.rows)
            menu = self._highlight(sess, ACTION_START_TAPE, path)
            if dry_run:
                return TapePlayResult(path, True, menu.labels, False, None)
            once.enter(sess, what, self.host)
            popup = self._await_popup(sess, self.timing.first_byte_timeout, expected=False)
            if popup is not None:
                raise TapeMenuRejectedError(
                    f"{what}: the firmware answered {popup.message!r}; no tape is "
                    "playing. The popup was left open.", popup=popup.message,
                    screen=self._view(sess).rows)
        except Ultimate64RemoteMenuError as exc:
            exc.enter_sent = once.sent
            raise
        finally:
            sess.close()
        status = self._poll_status(lambda s: s.playing, what, verify_timeout)
        return TapePlayResult(path, False, menu.labels, True, status)

    def _tape_action(self, label: str, want: Callable[[TapeStatus], bool],
                     verify_timeout: float | None) -> TapeStatus:
        what = f"Tape > {label}"
        once = _rm._Once()
        sess = self._open(what)
        try:
            sub = self._open_tape(sess, what)
            if sub is None:
                raise RemoteMenuNotFoundError(
                    f"{what}: the task menu lists no 'Tape' category",
                    screen=self._view(sess).rows)
            self._highlight(sess, label, "the Tape task menu")
            once.enter(sess, what, self.host)
            self._await_popup(sess, self.timing.first_byte_timeout, expected=False)
        except Ultimate64RemoteMenuError as exc:
            exc.enter_sent = once.sent
            raise
        finally:
            sess.close()
        return self._poll_status(want, what, verify_timeout)

    def stop_tape(self, *, verify_timeout: float | None = None) -> TapeStatus:
        """Stop playback: Pause if a tape is playing, then Stop.

        Sends nothing when no tape is loaded. Returns the Tape menu as last
        read.
        """
        status = self.tape_status()
        if status.playing:
            status = self._tape_action(ACTION_PAUSE, lambda s: s.paused, verify_timeout)
        if status.paused:
            status = self._tape_action(
                ACTION_STOP, lambda s: not s.playing and not s.paused, verify_timeout)
        return status


# ---------------------------------------------------------------------------
# Public functions
# ---------------------------------------------------------------------------

def _menu(host: str, menu: Ultimate64TapeMenu | None) -> Ultimate64TapeMenu:
    return menu if menu is not None else Ultimate64TapeMenu(host)


def tape_status(host: str, *, menu: Ultimate64TapeMenu | None = None) -> TapeStatus:
    """What the Tape task menu shows: recording, playing, paused.

    A device with no tape hardware reads the same as an idle one (no Tape
    category at the root); see :func:`tape_require_supported`. A Tape menu
    with a label this driver does not know raises
    ``RemoteMenuUnexpectedScreenError`` rather than being read as a state.
    """
    _require_lock(host, "tape_status")
    return _menu(host, menu).tape_status()


def tape_require_supported(host: str, directory: str, *, tap_path: str | None = None,
                           menu: Ultimate64TapeMenu | None = None) -> str:
    """Check that the device has a tape recorder; return its product title.

    Browses into *directory* (a writable one: not ``/Temp``, not ``/Flash``)
    and reads the Tape task menu there, where a product with a recorder
    always lists a capture item. Chooses nothing and creates nothing.

    **A directory the firmware does not treat as writable looks the same
    as a product without a recorder**: the capture items are disabled, so
    the menu lists no Tape category. That FTP can write there proves
    nothing about it. Pass *tap_path*, a ``.tap`` already on the device
    (``storage_put_file``), and the TAP player is asked too: its menu items
    do not depend on writability.

    :raises TapeCaptureNotOfferedError: no capture is offered in
        *directory*, but the file at *tap_path* gets the player's items.
        Either the directory is not writable to the firmware, or the build
        has a player and no recorder (a single-drive 1541 Ultimate-II); the
        menus cannot tell which. Playback works in both cases.
    :raises TapeUnsupportedError: no capture is offered and, with
        *tap_path*, no player either. Without *tap_path* this is also what
        a not-writable directory raises; the message says so.
    """
    _require_lock(host, "tape_require_supported")
    parts, _ = _capture_target(directory, "probe")
    if tap_path is not None:
        # has_player checks it too, but only after the Tape-menu session has
        # run: here a malformed path is refused before any connection.
        _rm._split_path(tap_path)
    return _menu(host, menu).require_recorder(parts, tap_path)


def _capture_file_result(host: str, directory: str, name: str, path: str, *,
                         was_recording: bool, popup: str | None, read_file: bool,
                         capture_error: str | None = None) -> TapeCaptureResult:
    """List *directory* for the capture file and, with *read_file*, check its header.

    FTP only. :class:`TapeCaptureNotStoppedError` when nothing was stopped
    and the file read back still has a zero length field, unless the
    recorder itself reported an error (*capture_error*): then it has closed
    the file, with whatever length field that left.
    """
    def result(path: str, size: int | None, status: str, declared: int | None = None,
               data: int | None = None, tap: TapFile | None = None) -> TapeCaptureResult:
        return TapeCaptureResult(path, size, status, declared, data, was_recording, popup,
                                 tap, capture_error)

    wanted = _ascii_fold(f"{name}.tap")
    found = [e for e in storage_list_dir(host, directory)
             if e.kind == "file" and _ascii_fold(e.name) == wanted]
    if not found:
        return result(path, None, "missing")
    path = f"{directory}/{found[0].name}"
    size = found[0].size
    if not read_file or size > MAX_CAPTURE_READ:
        return result(path, size, "unread")
    raw = storage_get_file(host, path)
    try:
        tap = parse_tap(raw)
    except ValueError:
        return result(path, len(raw), "bad-header")
    if not was_recording and capture_error is None and tap.declared_length == 0:
        raise TapeCaptureNotStoppedError(
            f"{path} on {host}: the Tape menu offered no {ACTION_FINISH!r}, so nothing was "
            f"stopped, yet the file's length field is 0 ({len(tap.data)} data bytes follow). "
            "The recorder writes that field when it closes the file, so the capture may "
            "still be open. Not reporting a status; do not delete the file until the "
            "device shows that it is not recording.")
    if not tap.length_matches:
        status = "length-mismatch"
    elif not tap.data:
        status = "empty"
    else:
        status = "ok"
    return result(path, len(raw), status, tap.declared_length, len(tap.data), tap)


class TapeCaptureSession:
    """One capture, on one Remote Menu session from start to finish.

    Made by :func:`tape_capture`; use it as a context manager::

        with tape_capture(host, "/USB1/captures", "run1") as cap:
            ...                      # the C64 writes its pulses
        res = cap.result             # TapeCaptureResult

    Entering starts the capture; leaving finishes it **on the session that
    started it**, also when the body raised. :meth:`start` and
    :meth:`finish` are the same two steps for code that cannot use ``with``.

    **Why one session** (GideonZ/1541ultimate#1166, fix in #1167): the
    recorder keeps the user interface of the last tape command that had
    one, and a Remote Menu session's user interface is deleted when the
    session ends. A capture started in a session that then closes leaves
    the recorder holding a deleted object while it records, which it uses
    for its capture-error popup, and for a Finish that brings no user
    interface of its own (the UCI one). So the session stays open for as
    long as the capture runs.

    ``state`` is ``"new"``, ``"dry-run"``, ``"recording"``, ``"finished"``,
    ``"stuck"`` (the session is connected and left open, but the driver will
    not drive it again: :class:`TapeCaptureSessionStuckError`) or ``"lost"``
    (the session is gone and the capture was not shown finished:
    :class:`TapeCaptureSessionLostError`).

    **When the session is closed.** By this class, only once nothing
    records behind it: after its own Tape menu offered no Finish, or after
    a fresh connection showed that recording ended; and, at a start the
    firmware answered with a popup, after a fresh connection showed no
    capture. A session that is already gone is closed too. **While the
    recorder's "Error during tape capture." popup is on the session it is
    not closed at all**, whatever a fresh connection shows: that popup is
    the recorder task's, not the session's command's. The one call that
    closes a connected session over a capture that may be recording, or
    under that popup, is :meth:`abandon`. While it is ``"recording"`` or
    ``"stuck"`` this process
    holds the object (:func:`tape_capture_in_progress`), so dropping the
    handle does not close the connection; ending the process does. A handle
    stuck under the recorder's error popup therefore keeps every new
    capture on that device refused for the life of the process, unless
    :meth:`abandon` is called.

    **While it records**

    * **Hold the** ``DeviceLock`` **throughout.** :meth:`start` and
      :meth:`finish` check it before anything is sent. A finish without it
      raises ``RemoteMenuLockError`` and keeps the session open: take the
      lock again and call :meth:`finish`.
    * **No memory or screen read, and no memory write, on an Ultimate**
      (#573): each stops the 6510 while the recorder's clock runs on. Start
      the C64's program before the capture
      (:func:`c64_test_harness.tape.start_tape_stimulus`), wait by time,
      and read afterwards. This object makes no REST request at all:
      telnet while it records, FTP for the file after the Finish.
    * Other Remote Menu calls are safe by the source: ``tape_status`` and
      the like open their own session and choose nothing, so they send the
      recorder no command and do not replace the session it holds. The
      firmware allows four telnet sessions at 9709c50b2; this holds one.
    * **Keep the process and the network up.** The firmware does not time
      an idle session out, but it sends TCP keepalives after 20 s of
      silence and drops a peer that misses three, 5 s apart
      (``socket_keepalive.h``, upstream master 9709c50b2; other firmware
      not read). The host's TCP stack answers them; nothing is sent by the
      driver while it waits, because every key means something to the menu.
      :meth:`session_open` reads the socket without sending.

    Run on two devices: the module docstring's "Evidence" says where, and
    which of this class's paths that covered.
    """

    def __init__(self, host: str, directory: str, name: str, *, dry_run: bool = False,
                 read_file: bool = True, settle_timeout: float = 30.0,
                 verify_timeout: float | None = None,
                 menu: Ultimate64TapeMenu | None = None) -> None:
        self._parts, self.path = _capture_target(directory, name)
        self.host = host
        self.directory = directory
        self.name = name
        self.dry_run = dry_run
        self.read_file = read_file
        self.settle_timeout = settle_timeout
        self.verify_timeout = verify_timeout
        self._driver = _menu(host, menu)
        self._sess: Any = None
        self._outcome: tuple[bool, str | None, str | None] | None = None
        self._finish_sent = False
        self.state = "new"
        #: The Tape submenu's labels as read when the capture item was chosen.
        self.menu: tuple[str, ...] = ()
        #: The file's report, once :meth:`finish` has returned.
        self.result: TapeCaptureResult | None = None

    @property
    def started(self) -> bool:
        """Whether a capture was started (``False`` for a dry run)."""
        return self.state in ("recording", "stuck", "finished", "lost")

    # -- the open session -------------------------------------------------------
    def _hold(self, sess: Any) -> None:
        """Take ownership of the capture's open session. The registry keeps
        this object, and so the connection, alive even if the caller drops
        it: only an explicit close ends the session while the process runs."""
        self._sess = sess
        self.state = "recording"
        with _HELD_LOCK:
            for key in {_held_key(self.host), _held_key(self._driver.host)}:
                _HELD[key] = self

    def _settle(self, exc: BaseException) -> None:
        """After a finish attempt that raised: the state the session is in."""
        facts = _facts(self._sess) if self._sess is not None else None
        # From the session, where it was recorded as the ENTER went out: an
        # interrupt carries no ``enter_sent``.
        self._finish_sent = (self._finish_sent or bool(getattr(exc, "enter_sent", False))
                             or bool(facts and facts.finish_sent))
        if getattr(exc, "capture_over", False):
            # Finish was sent and a fresh connection showed nothing recording.
            # What the session read before the failure is kept: a capture
            # the recorder reported as failed must not come back as ok.
            self._outcome = (True, facts.finish_popup, facts.capture_error)
            self._release("finished")
        elif self._sess is None or self._sess.closed:
            self._release("lost")
        else:
            self.state = "stuck"

    def _release(self, state: str) -> None:
        self._sess = None
        self.state = state
        with _HELD_LOCK:
            for key in [k for k, v in _HELD.items() if v is self]:
                del _HELD[key]

    # -- start ----------------------------------------------------------------
    def start(self) -> "TapeCaptureSession":
        """Start recording the cassette write line to ``<directory>/<name>.tap``.

        Checks, in this order and before any menu key: the lock; that
        *directory* exists and holds no file of that name
        (``FileNotFoundError``, ``FileExistsError``; names compare without
        case); that no capture is already running. Then it browses into
        *directory*, chooses Tape > "Capture save to TAP" by name, types
        *name* into the prompt, keeps that session open, and confirms from
        fresh connections that "Finish Rec. to TAP" shows.

        **From the name's ENTER on, nothing here closes the session over a
        capture that may be recording.** If anything goes wrong after it (the
        confirmation fails, the lock is lost, a ``KeyboardInterrupt``), the
        starting session is asked once to finish whatever it started (Finish
        is chosen only if its Tape menu offers it), and is closed only once
        nothing records behind it; the exception that propagates says what
        happened (in its message, or in a note). If that cannot be done the
        session stays open, held by this process, and
        :func:`tape_capture_in_progress` returns this object, also when
        ``with`` never bound it.

        :raises TapeMenuRejectedError: the firmware showed a popup instead
            of starting. A fresh connection is then asked whether a capture
            runs; only if none does is the session closed.
        :raises RemoteMenuVerifyError: the ENTER was sent but no capture shows.
        """
        if self.state != "new":
            raise Ultimate64RemoteMenuError(
                f"this capture to {self.path} was already started (state {self.state!r}); "
                "make a new one with tape_capture()")
        _require_lock(self.host, "tape capture start")
        for spelling in (self.host, self._driver.host):
            _refuse_under_recorder_popup(spelling, "tape capture start")
        held = tape_capture_in_progress(self.host) or tape_capture_in_progress(self._driver.host)
        if held is not None:
            raise Ultimate64RemoteMenuError(
                f"this process already holds the open session of a capture on {self.host} "
                f"({held.path}, state {held.state!r}); a second one is not started. Finish "
                "that one, or abandon() it, first.")
        wanted = _ascii_fold(f"{self.name}.tap")
        for entry in storage_list_dir(self.host, self.directory):
            if _ascii_fold(entry.name) == wanted:
                raise FileExistsError(
                    f"{self.directory}/{entry.name} already exists on {self.host}; a capture "
                    "never overwrites. Delete it or choose another name.")
        driver = self._driver
        if driver.tape_status().recording:
            raise Ultimate64RemoteMenuError(
                f"a tape capture is already running on {self.host}; it must be finished "
                "first, by the session that started it")
        try:
            self.menu, sess = driver.open_capture(self._parts, self.name, dry_run=self.dry_run)
        except BaseException as exc:
            sess = getattr(exc, "capture_session", None)
            if sess is None:
                raise                       # before the name's ENTER: nothing can record
            self._hold(sess)
            if isinstance(exc, TapeMenuRejectedError):
                self._after_rejection(exc)
            else:
                self._note(exc, self._finish_unconfirmed())
            raise
        if sess is None:
            self.state = "dry-run"
            return self
        self._hold(sess)
        try:
            driver.confirm_recording(f"tape capture to {self.path}", self.verify_timeout)
        except RemoteMenuVerifyError as exc:
            raise RemoteMenuVerifyError(
                f"{exc} {self._finish_unconfirmed()}",
                enter_sent=True, screen=exc.screen) from exc
        except BaseException as exc:
            self._note(exc, self._finish_unconfirmed())
            raise
        return self

    def _note(self, exc: BaseException, text: str) -> None:
        _log.error("%s: tape capture to %s: %r. %s", self.host, self.path, exc, text)
        if hasattr(exc, "add_note"):
            exc.add_note(text)

    def _after_rejection(self, exc: TapeMenuRejectedError) -> None:
        """A popup came instead of a started capture. A file error means no
        capture; a message that only happened to be queued does not. Ask a
        fresh connection, and close the session only on "not recording"."""
        try:
            recording: bool | None = self._driver.tape_status().recording
        except Exception as status_exc:  # noqa: BLE001 -- the popup is the error to raise
            recording = None
            self._note(exc, f"Whether a capture runs could not be read ({status_exc}).")
        if exc.popup == CAPTURE_ERROR:
            # The recorder's own popup, not the starting command's: the
            # session is not closed under it, whatever is or is not recording.
            _facts(self._sess).capture_error = exc.popup
            self.state = "stuck"
            self._note(exc, "The session has been left open under the recorder's error "
                       "popup. See TapeCaptureSession.abandon.")
            return
        if recording is False:
            self._sess.close()
            self._release("new")
            return
        self.state = "stuck"
        self._note(exc, "The session has been left open: "
                   + ("a capture IS recording." if recording else "a capture may be recording.")
                   + " See TapeCaptureSessionStuckError.")

    def _finish_unconfirmed(self) -> str:
        """After a start that did not complete: have the starting session
        finish what it may have started, and say what happened. The session
        is closed only by :meth:`Ultimate64TapeMenu.finish_capture`'s own
        rule (nothing recording behind it)."""
        try:
            outcome = self._driver.finish_capture(
                self._sess, self.path, settle_timeout=self.settle_timeout,
                verify_timeout=self.verify_timeout)
        except RemoteMenuLockError:
            return ("The starting session has been LEFT OPEN without a Finish, because the "
                    "DeviceLock is no longer held; a capture may be recording. Take the "
                    f"lock and call tape_capture_in_progress({self.host!r}).finish().")
        except BaseException as exc:
            self._settle(exc)
            if not isinstance(exc, Exception):
                raise
            if self.state == "finished":
                return (f"The starting session's Finish was sent and then failed ({exc}), "
                        "but a fresh connection shows nothing recording: no capture is "
                        f"left running. {self.path} may exist.")
            left = ("its session is gone" if self.state == "lost"
                    else "its session has been left open")
            return (f"The starting session could not finish it either ({exc}); a capture "
                    f"may be recording; {left}.")
        self._outcome = outcome
        self._release("finished")
        if outcome[0]:
            return ("The starting session's Tape menu did offer Finish: it was chosen, so "
                    f"no capture is left running. {self.path} may exist.")
        return "The starting session's Tape menu offered no Finish: nothing is recording."

    # -- while recording ------------------------------------------------------
    def session_open(self) -> bool:
        """Whether the session that started the capture is still connected.

        Reads what the device has sent; sends nothing. ``False`` once the
        device has closed the connection (and always outside
        ``"recording"`` and ``"stuck"``). A peer that vanished without
        closing shows only when a key is sent, at :meth:`finish`.
        """
        if self.state not in ("recording", "stuck") or self._sess is None:
            return False
        try:
            self._sess.drain(expect=False)
        except Ultimate64RemoteMenuError:
            pass
        return not self._sess.eof

    def abandon(self) -> None:
        """Close the session without finishing. The capture keeps recording.

        The only call that closes a connected session over a capture that
        may be recording. This is the state GideonZ/1541ultimate#1166
        describes: afterwards the recorder holds a deleted user interface
        while it records. Only for a caller that has decided to end the
        capture another way; see :class:`TapeCaptureSessionLostError`.

        It is also the only call that closes a session while the recorder's
        "Error during tape capture." popup is on it. By the source
        (upstream master 9709c50b2) that popup is shown by the recorder's
        own task on this session's user interface
        (``tape_recorder.cc:322-329``), and closing the session deletes that
        user interface (``socket_gui.cc:205``). GideonZ/1541ultimate#1167
        lists popups from the recorder's task on a telnet session, which can
        outlive that session, among what it does not cover. What closing
        under that popup does on a device is not known.
        """
        if self.state in ("recording", "stuck") and self._sess is not None:
            _log.warning("Remote Menu on %s: closing the session that started the capture "
                         "to %s without finishing it (GideonZ/1541ultimate#1166)",
                         self.host, self.path)
            self._sess.close()
            self._release("lost")

    # -- finish ---------------------------------------------------------------
    def finish(self) -> TapeCaptureResult:
        """Finish the capture on the session that started it; report the file.

        Chooses Tape > "Finish Rec. to TAP" by name on that session (nothing
        is sent if its menu does not offer it), reads the popup the firmware
        shows there and answers it with Ok, confirms on a fresh connection
        that recording ended, closes the session, then lists the directory
        for the file's size and, with *read_file*, reads it back and checks
        its TAP header (FTP). See :class:`TapeCaptureResult`.

        Called again after it returned, it returns the same result. Called
        again after the file check failed (an FTP error) or after
        :class:`TapeCaptureFailedError`, it repeats only the file check (and
        raises the capture error again).

        :raises RemoteMenuLockError: the lock is not held at the call.
            Nothing was sent and the session is still open: take the lock,
            call again. (A lock lost **after** the Finish ENTER is not this:
            it is :class:`TapeCaptureSessionStuckError` with ``enter_sent``.)
        :raises TapeCaptureSessionLostError: the session is gone (the device
            closed it, or a key could not be sent). The capture was not
            shown finished; no other session was tried. State ``"lost"``.
        :raises TapeCaptureSessionStuckError: the session is connected but
            showed something the driver does not act on, or failed after
            the Finish ENTER while a capture still showed (or could not be
            asked about). Nothing was resent, **the session is left open**,
            and this method will not drive it again. State ``"stuck"``;
            :meth:`abandon` is the only close, with one exception: where the
            Finish ENTER had been sent, a later call asks a fresh connection
            and, once it shows nothing recording, closes the session and
            reports the file (``was_recording`` true, ``popup`` unknown).
            The Finish ENTER is never sent a second time.
        :raises RemoteMenuVerifyError: Finish was sent, but fresh
            connections still show a capture. Session left open, state
            ``"stuck"``.
        :raises TapeCaptureFailedError: the recorder showed "Error during
            tape capture." on the session, during the capture or after the
            Finish. The popup was answered first; ``.popup`` is its text.
        :raises TapeCaptureNotStoppedError: Finish was not offered, yet the
            file read back has a zero length field. This needs the read:
            with ``read_file=False`` (or a file over
            :data:`MAX_CAPTURE_READ`) the check is skipped and the status
            is ``"unread"``, so read :func:`tape_status` before deleting
            such a file.
        """
        if (self.state == "finished" and self.result is not None
                and self.result.capture_error is None):
            return self.result
        if self.state == "stuck":
            # Never driven again. But where the Finish ENTER had been sent, a
            # fresh connection can still settle it: once it shows nothing
            # recording, the session is closed and the file is checked.
            sess, facts = self._sess, _facts(self._sess)
            over = False
            if self._finish_sent:
                _require_lock(self.host, "tape capture finish")
                over = self._driver.capture_over()
            if not over:
                raise TapeCaptureSessionStuckError(
                    f"the capture to {self.path} on {self.host} is not driven again: its "
                    "session already showed something the driver does not act on"
                    + (", and a fresh connection does not show that recording ended"
                       if self._finish_sent else "")
                    + ". Nothing is sent. The session is still open; abandon() is the only "
                    "close. See TapeCaptureSessionStuckError.",
                    path=self.path, enter_sent=self._finish_sent,
                    capture_error=facts.capture_error)
            if self._driver.error_popup_showing(sess):
                # The capture is over and it failed; the recorder's popup is
                # still on the session, so the session stays open and stuck.
                error = facts.capture_error or CAPTURE_ERROR
                try:
                    found: TapeCaptureResult | None = _capture_file_result(
                        self.host, self.directory, self.name, self.path,
                        was_recording=True, popup=facts.finish_popup,
                        read_file=self.read_file, capture_error=error)
                except Exception as exc:  # noqa: BLE001 -- the capture error is the one to raise
                    _log.error("%s: the capture file could not be checked after the "
                               "recorder's error: %s", self.host, exc)
                    found = None
                self.result = found
                raise TapeCaptureFailedError(
                    f"the recorder on {self.host} reported {error!r} for the capture to "
                    f"{self.path}. The capture is over (a fresh connection shows nothing "
                    "recording), but that popup is still on the session that started it: "
                    "the one 'o' did not make it go away and it is not pressed again. The "
                    "session is LEFT OPEN under it; see TapeCaptureSession.abandon. What "
                    "the file holds is in .result.",
                    popup=error, result=found, session_open=True)
            sess.close()
            self._outcome = (True, facts.finish_popup, facts.capture_error)
            self._release("finished")
        if self.state not in ("recording", "finished"):
            raise Ultimate64RemoteMenuError(
                f"the capture to {self.path} cannot be finished from here: its state is "
                f"{self.state!r}")
        _require_lock(self.host, "tape capture finish")
        if self.state == "recording":
            try:
                outcome = self._driver.finish_capture(
                    self._sess, self.path, settle_timeout=self.settle_timeout,
                    verify_timeout=self.verify_timeout)
            except RemoteMenuLockError:
                raise                      # nothing sent; the session stays open
            except BaseException as exc:
                self._settle(exc)
                raise
            self._outcome = outcome
            self._release("finished")
        assert self._outcome is not None
        was_recording, popup, error = self._outcome
        if error is not None:
            try:
                found: TapeCaptureResult | None = _capture_file_result(
                    self.host, self.directory, self.name, self.path,
                    was_recording=was_recording, popup=popup, read_file=self.read_file,
                    capture_error=error)
            except Exception as exc:  # noqa: BLE001 -- the capture error is the one to raise
                _log.error("%s: the capture file could not be checked after the recorder's "
                           "error: %s", self.host, exc)
                found = None
            self.result = found
            raise TapeCaptureFailedError(
                f"the recorder on {self.host} reported {error!r} for the capture to "
                f"{self.path} (answered with Ok on the session that started it). The "
                "capture is over; what the file holds is in .result.",
                popup=error, result=found)
        self.result = _capture_file_result(
            self.host, self.directory, self.name, self.path,
            was_recording=was_recording, popup=popup, read_file=self.read_file)
        return self.result

    # -- context manager ------------------------------------------------------
    def __enter__(self) -> "TapeCaptureSession":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self.state != "recording":
            return False
        if exc_type is None:
            self.finish()
            return False
        try:
            self.finish()
        except Exception as fin:  # noqa: BLE001 -- the body's exception is the one to raise
            if self.state == "recording":
                left = ("THE CAPTURE IS STILL RECORDING and its session is kept open: call "
                        "finish() on this handle once the DeviceLock is held, or abandon()")
            elif self.state == "stuck":
                left = ("the capture was not shown finished and its session is kept open; "
                        "it will not be driven again (see TapeCaptureSessionStuckError)")
            else:
                left = f"the handle's state is {self.state!r}"
            _log.error("%s: finishing the capture to %s failed while the block was "
                       "raising %r: %r; %s", self.host, self.path, exc, fin, left)
            if hasattr(exc, "add_note"):
                exc.add_note(f"finishing the tape capture to {self.path} also failed: "
                             f"{fin!r}; {left}")
        return False


#: Captures whose session this process holds open (recording or stuck),
#: keyed the way the ``DeviceLock`` keys a device, so every spelling and
#: listed alias of one device finds the same handle. Strong references on
#: purpose: a handle the caller dropped must not close its connection by
#: being collected.
_HELD: dict[str, TapeCaptureSession] = {}
_HELD_LOCK = threading.Lock()
#: Sessions no capture handle owns (an orphan finish, a start or a cancel
#: that stopped before the name's ENTER) that were left open because the
#: recorder's error popup stayed on them after its one ``o``; by device,
#: keyed as :data:`_HELD` is. Held so that they are not closed by being
#: collected.
_LEFT_OPEN: dict[str, list[Any]] = {}
#: What a forked child inherited: kept referenced so that nothing of the
#: parent's is collected (and its socket closed) in the child, never used.
_INHERITED: list[TapeCaptureSession] = []


def _held_key(host: str) -> str:
    return normalize_device_host(host)


def _forget_held_in_child() -> None:
    """A forked child holds no capture: the sessions are the parent's. The
    registry is emptied; the inherited sockets are left alone."""
    global _HELD_LOCK
    _HELD_LOCK = threading.Lock()
    _INHERITED.extend(_HELD.values())
    _HELD.clear()
    _INHERITED.extend(s for group in _LEFT_OPEN.values() for s in group)
    _LEFT_OPEN.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_held_in_child)


def _refuse_under_recorder_popup(host: str, what: str) -> None:
    """Refuse *what* while this process has left a session open under the
    recorder's error popup on *host*'s device (any spelling or alias)."""
    key = _held_key(host)
    with _HELD_LOCK:
        count = len(_LEFT_OPEN.get(key, ()))
    if count:
        raise Ultimate64RemoteMenuError(
            f"refusing {what} on {host}: this process has left {count} Remote Menu "
            f"session(s) open on that device under the recorder's {CAPTURE_ERROR!r} popup, "
            "which did not go away after one 'o'. By the firmware source that popup "
            "keeps the recorder's own task waiting, and that task is what writes a "
            "capture out, so a capture started now would not be written correctly. "
            "Answer the popup at the device, or call c64_test_harness.backends."
            "ultimate64_tape.tape_abandon_left_open(host) "
            "(read its docstring), or end this process.")


def tape_abandon_left_open(host: str) -> int:
    """Close the sessions this process left open under the recorder's error
    popup on *host*'s device; return how many.

    The caller's decision, like :meth:`TapeCaptureSession.abandon`, and with
    the same caveat: by the source (upstream master 9709c50b2) that popup
    is shown by the recorder's own task on the session's user interface,
    and closing the session deletes that user interface;
    GideonZ/1541ultimate#1167 lists popups from the recorder's task on a
    telnet session, which can outlive that session, among what it does not
    cover. What closing under it does on a device is not known. Afterwards
    captures on that device are no longer refused by this process.
    """
    key = _held_key(host)
    with _HELD_LOCK:
        sessions = _LEFT_OPEN.pop(key, [])
    for sess in sessions:
        _log.warning("Remote Menu on %s: closing a session that was left open under the "
                     "recorder's %r popup", host, CAPTURE_ERROR)
        sess.close()
    return len(sessions)


def tape_capture_in_progress(host: str) -> TapeCaptureSession | None:
    """The capture on *host* whose Remote Menu session this process holds
    open, or ``None``. Its ``state`` is ``"recording"`` or ``"stuck"``.

    *host* is matched the way the ``DeviceLock`` matches it: any spelling,
    and any address listed with it in the alias map, finds the same
    capture. The way back to a capture that ``with tape_capture(...)``
    started but never bound, because entering raised after the capture had
    begun. Contacts nothing. A forked child holds none.
    """
    key = _held_key(host)
    with _HELD_LOCK:
        return _HELD.get(key)


def tape_capture(host: str, directory: str, name: str, *, dry_run: bool = False,
                 read_file: bool = True, settle_timeout: float = 30.0,
                 verify_timeout: float | None = None,
                 menu: Ultimate64TapeMenu | None = None) -> TapeCaptureSession:
    """A capture of the cassette write line to ``<directory>/<name>.tap``.

    Returns a :class:`TapeCaptureSession`; nothing is connected or sent
    until it is entered (or :meth:`~TapeCaptureSession.start` is called)::

        with tape_capture(host, "/USB1/captures", "run1") as cap:
            run.wait()               # a stimulus started before the block
        assert cap.result.status == "ok"

    The capture starts on entry and is finished on exit, on the same Remote
    Menu session, also when the block raises (the block's exception then
    propagates; a failure to finish is logged and noted on it). Without a
    block exception, a failure to finish raises from the ``with``.

    The target is checked here, before any connection: ``ValueError`` for
    ``/Temp``, ``/Flash`` and any path the storage helpers refuse to write,
    or a bad name. A capture grows with every pulse for as long as it runs;
    keep it short and use a volume with ample free space.

    With *dry_run* the entry browses to the capture item, highlights it,
    sends no ENTER and closes its session; ``cap.started`` is ``False`` and
    the exit does nothing.

    *read_file*, *settle_timeout* (how long Finish may take to show its
    popup) and *verify_timeout* are those of
    :meth:`TapeCaptureSession.finish`.
    """
    return TapeCaptureSession(host, directory, name, dry_run=dry_run, read_file=read_file,
                              settle_timeout=settle_timeout, verify_timeout=verify_timeout,
                              menu=menu)

def tape_capture_cancel(host: str, directory: str, *,
                        menu: Ultimate64TapeMenu | None = None) -> TapeCancelResult:
    """Open "Capture save to TAP" in *directory* and cancel at the name prompt (#594).

    Checks, before any menu key: the lock; *directory* (``ValueError`` for
    ``/Temp``, ``/Flash`` and any path the storage helpers refuse to
    write); that it exists (``FileNotFoundError``); that no capture is
    already running. Then it browses into *directory*, chooses Tape >
    "Capture save to TAP" by name, reads the empty name prompt on the
    screen, cancels it with one RUN/STOP, sees the prompt gone and closes
    the session.

    **Afterwards the device is checked from a fresh connection**: the Tape
    menu must not show a capture running, and *directory* must hold no name
    it did not hold before. That check also runs when the menu step itself
    failed after the session was opened (no prompt, a popup instead, a
    prompt that stayed): the capture item may have been entered by then, so
    "nothing was recorded" is read from the device on those paths as well.
    If the check fails there, :class:`TapeCancelVerifyError` is raised from
    the step's error; if it passes, the step's error is raised unchanged.

    Nothing is typed into the prompt and nothing is stopped or deleted.
    The cancel key and what the firmware does with it are read from source
    (see the module docstring); the device runs are described there.

    **The recorder keeps this call's session** (GideonZ/1541ultimate#1166):
    choosing the capture item is a tape command, so the recorder stores the
    session's user interface before the prompt opens, and the session is
    closed when this returns. Nothing records, so nothing uses it by
    itself; but on firmware without #1167 do not follow this call with a
    UCI finish command (the firmware's control-target command ``$03``,
    sent with :func:`uci_control_command`; the harness has no constant for
    it), which brings no user interface of its own and uses the stored one. That
    sequence is the issue's own reproduction.

    :raises TapeUnsupportedError: the directory lists no Tape category.
    :raises TapeMenuRejectedError: a popup opened instead of the prompt.
    :raises RemoteMenuNavigationError: the prompt stayed after the cancel
        key (not resent; closing the session abandons it).
    :raises TapeCancelVerifyError: a capture is running or a file appeared
        (``.status``, ``.new_files``).
    """
    _require_lock(host, "tape_capture_cancel")
    parts, _ = _capture_target(directory, "probe")
    driver = _menu(host, menu)
    for spelling in (host, driver.host):
        _refuse_under_recorder_popup(spelling, "tape_capture_cancel")
    held = tape_capture_in_progress(host) or tape_capture_in_progress(driver.host)
    if held is not None:
        # Choosing the capture item would hand the recorder this call's
        # session in place of the held capture's, and this call then closes it.
        raise Ultimate64RemoteMenuError(
            f"refusing tape_capture_cancel on {host}: this process already holds the open "
            f"session of a capture on that device ({held.path}, state {held.state!r}). "
            "Finish that one, or abandon() it, first.")
    before = {_ascii_fold(e.name) for e in storage_list_dir(host, directory)}
    if driver.tape_status().recording:
        raise Ultimate64RemoteMenuError(
            f"a tape capture is already running on {host}; the Tape menu offers no "
            f"{ACTION_CAPTURE!r} until the session that started it has finished it")

    def untouched() -> TapeStatus:
        status = driver.tape_status()
        new = tuple(e.name for e in storage_list_dir(host, directory)
                    if _ascii_fold(e.name) not in before)
        if status.recording or new:
            raise TapeCancelVerifyError(
                f"the name prompt in {directory} on {host} was to be cancelled, yet "
                f"afterwards the Tape menu shows {list(status.items)} and the "
                f"directory holds new names {list(new)}. Nothing was stopped or "
                "deleted.", status=status, new_files=new)
        return status

    try:
        labels = driver.cancel_capture_prompt(parts)
    except Ultimate64RemoteMenuError as step_exc:
        try:
            untouched()
        except TapeCancelVerifyError as verify_exc:
            raise verify_exc from step_exc
        except Exception as exc:  # noqa: BLE001 -- the step's error is the one to report
            _log.error("Remote Menu on %s: the check after the failed cancel step could "
                       "not be made: %s", host, exc)
        raise
    return TapeCancelResult(directory, labels, untouched())


def tape_play(host: str, path: str, *, dry_run: bool = False, verify_timeout: float | None = None,
              menu: Ultimate64TapeMenu | None = None) -> TapePlayResult:
    """Start the ``.tap`` at *path* playing ("Start Tape", chosen by name).

    The file must already be on the device (``storage_put_file``). The
    firmware presses play; the C64 still needs its own ``LOAD``. A fresh
    connection must then show "Pause Tape Playback".

    :raises TapeMenuRejectedError: the firmware refused the file.
    """
    _require_lock(host, "tape_play")
    return _menu(host, menu).start_tape(path, dry_run=dry_run, verify_timeout=verify_timeout)


def tape_stop(host: str, *, verify_timeout: float | None = None,
              menu: Ultimate64TapeMenu | None = None) -> TapeStatus:
    """Stop tape playback (Pause, then Stop). Sends nothing if none is loaded."""
    _require_lock(host, "tape_stop")
    return _menu(host, menu).stop_tape(verify_timeout=verify_timeout)


def tape_load_and_verify(transport: Any, host: str, tap_path: str, prg: PrgFile, *,
                         start: int | None = None, clock_hz: int = PAL_CLOCK_HZ,
                         found_pause: float = 15.0, margin: float = 5.0,
                         stop_after: bool = True, sleep: Callable[[float], None] = time.sleep,
                         menu: Ultimate64TapeMenu | None = None) -> TapeLoadResult:
    """Load *prg* from the tape at *tap_path* and check that it arrived.

    The machine must be at a BASIC prompt. In order: the lock check; the
    TAP is read from the device for its playing time; the load area and the
    KERNAL's end pointer ``$AE/$AF`` are zeroed; ``LOAD`` is typed (the
    KERNAL then waits for play); the tape is started; the call sleeps for
    the lead-in, the tape's playing time, *found_pause* (the KERNAL's pause
    after ``FOUND``) and *margin*; the tape is stopped (*stop_after*); and
    only then ``prg.verify_load`` reads the result.

    #573: between the typed ``LOAD`` and the end of the wait nothing reads
    C64 memory or the screen. The Remote Menu calls in that window are
    telnet only.

    The cassette buffer is reserved in the transport's ``MemoryPolicy`` from
    before the first write until the tape has been stopped; a policy that
    refuses the two clearing writes stops the call before anything is typed.

    Before anything is written or typed, a dry run of "Start Tape" checks
    that the file is there and the device has a player
    (:class:`TapeUnsupportedError` otherwise), and a negative or non-finite
    *found_pause* / *margin* or a non-positive *clock_hz* is a ``ValueError``
    before any device contact: either would end the wait early.

    If starting the tape then fails, the exception propagates after the
    tape has been stopped (*stop_after*). The ``LOAD`` was typed, so the C64
    is either still at ``PRESS PLAY ON TAPE`` (a refusal popup) or was
    loading when the tape stopped (the ENTER was sent but could not be
    confirmed): reset it either way.

    *found_pause* is not measured: 15 s is a generous allowance for the
    KERNAL's wait after ``FOUND`` (it continues by itself). *start* is where
    the program lands (default: its own load address; a relocatable program
    loads at the start of BASIC).
    """
    from ..keyboard import send_text
    from ..memory import write_bytes

    check_wait(clock_hz=clock_hz, found_pause=found_pause, margin=margin)
    _require_lock(host, "tape_load_and_verify")
    _rm._split_path(tap_path)
    tap = parse_tap(storage_get_file(host, tap_path))
    where = prg.load_address if start is None else start
    driver = _menu(host, menu)
    # Before anything is written or typed: the file is there and the device
    # offers "Start Tape" for it (TapeUnsupportedError if it has no player).
    driver.start_tape(tap_path, dry_run=True)
    waited = _LEAD_IN_SECONDS + tap.duration_seconds(clock_hz) + found_pause + margin
    after: TapeStatus | None = None
    with cassette_buffer_reserved(transport):
        write_bytes(transport, where, bytes(len(prg.data)))
        write_bytes(transport, 0x00AE, b"\x00\x00")
        send_text(transport, "LOAD\r")
        try:
            play = driver.start_tape(tap_path)
            # #573: wait the cassette I/O out; no memory or screen read until it is over.
            sleep(waited)
        finally:
            if stop_after:
                after = driver.stop_tape()
    check = prg.verify_load(transport, start=start)
    return TapeLoadResult(check, waited, play, after)
