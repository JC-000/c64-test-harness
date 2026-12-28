"""An offline stand-in for an Ultimate's Telnet Remote Menu (issue #543).

Serves, on 127.0.0.1, a small model of the firmware's telnet UI that the
driver in ``backends/ultimate64_remote_menu.py`` is tested against. Nothing
here touches a device.

What it models, and where each behaviour comes from:

* **Wire format** (``Screen_VT100``, ``socket_gui.cc``, read at 1.1.0 /
  build D / bench build E): ``IAC DONT LINEMODE, IAC WILL ECHO`` then ``ESC c``
  on connect; ``ESC[r;cH`` positioning; ``ESC[<sgr>m ESC[27m`` colour;
  ``ESC(0``/``ESC(B`` around line-drawing glyphs; 60x24.
* **Screens** follow the 2026-11-09 transcripts of the 1541ultimate lane
  (``tests/fixtures/remote_menu/*.json``): the root listing, a volume
  listing with a name field of ``width - 11`` columns, the status row with
  the path and ``-F3=HELP-``, the selected row in its own colour, and the
  context menu box drawn at the right edge with a hook on the selected row.
* **A fresh connection is a fresh UI** (``socket_gui_task`` builds a new
  ``UserInterface`` and ``TreeBrowser`` per connection) and starts at the
  root with the cursor on the first entry. Device state (the WiFi state,
  queued messages, whether the application is still running) is shared.
* **Diffs:** after a key only the rows that changed are re-sent.
* **Cursors clamp** at the first and last item (``TreeBrowserState::up/down``,
  ``ContextMenu::down``); nothing wraps.
* **Input is bytes, not telnet.** Every byte the client sends is a key,
  ``0xFF`` included: on the u64ii target ``char`` is unsigned, so
  ``SocketStream::get_char``'s ``buffer[0] == -1`` never matches and an
  ``IAC`` reply reaches the UI as keys (``IAC DO ECHO`` ends in ``$01``,
  ``KEY_CTRL_A``: select all). Any reply therefore shows up here as a
  disallowed key.
* **Queued messages** (``UserInterface::postMessage`` / ``getMessage``) pop up
  once, on whichever session's browser polls first, as an ``Ok`` popup
  (``UIPopup``) answered by the key ``o``.
* **Run Update** (``FileTypeUpdate::execute``): an image the firmware
  rejects shows an ``Ok`` popup with the reason; an accepted one stops the
  application, so the session goes silent without closing and new
  connections get no answer (modelled by :meth:`FakeUltimate.connector`).

* **Task menu** (``TaskMenu``/``TaskSubMenu``, bench build F): F5 opens it on
  the Ultimate line and F1 on the framed ``COMMODORE`` layout; the other key
  pages the listing. A window 30 columns wide, at least 8 rows, centred; a
  category opened with RIGHT or ENTER draws its submenu inside that window,
  except a category with exactly one enabled action, whose action runs at
  once. Disabled items are drawn in their own colour and skipped by the
  cursor. Printer's items follow :attr:`FakeUltimate.printer_on` the way
  ``IecPrinter::update_task_items`` does.
* **Flush/Eject that outlasts its wait** (``IecPrinter::executeCommand``,
  ``iec_printer.cc:334-345`` at 700c7f2fa): the progress box
  (``UIStatusBox``, 34x5, centred) is hidden and an ``Ok`` popup says
  "The page is still printing.\nIt is saved when it is done.". On the
  wire the progress box's border stays under the popup; the rows are the
  ones the 1541ultimate lane recorded on the U64E (3.15a,
  ``lanes/async-impl/printer-uaf/hw-uaf-probe.log``, 2026-11-13).

* **Tape** (#584; **source-read at 1541ultimate upstream cc4af99e5, not recorded
  from a device**):
  the ``Tape`` task category and its six actions (``TapeController`` /
  ``TapeRecorder`` ``create_task_items`` and ``update_task_items``), the
  recorder's file-name prompt (``UIStringBox``: a 27x5 window, the prompt on
  its first row and the edit field on its third; printable keys are text,
  RETURN ends it, and it is abandoned when the client disconnects), the
  capture file it creates in the browser's current directory, the
  "Tape capture stopped." popup after Finish, and the ``.tap`` context
  menu with "Start Tape". The Tape category is listed only when one of its
  actions is shown and enabled, and it never runs an action on being
  opened, because it holds six actions (``TaskMenu::select_item`` counts
  hidden ones). Enabled with ``tape=True``.
* **Tape, the name prompt cancelled** (#594; **source-read at 1541ultimate
  upstream master 9709c50b2, not recorded from a device**): RUN/STOP in the
  name prompt ends it without a name (``UIStringEdit::poll``,
  ``ui_elements.cc:438-440``: ``KEY_BREAK`` returns -1; ``KEY_BREAK`` is
  ``$11``, ``keyboard.h:27``, and the telnet keyboard passes that byte
  through unchanged, ``keyboard_vt100.cc:48-49``), so
  ``TapeRecorder::request_file`` opens no file and nothing starts
  (``tape_recorder.cc:382-383``: ``(res > 0) && (*buffer)``).

* **Tape, the recorder's stored user interface** (**source-read at
  1541ultimate upstream master 9709c50b2, as GideonZ/1541ultimate#1166
  reports it; not recorded from a device**): ``TapeRecorder::executeCommand``
  stores the user interface of every recorder command that has one, before
  it does anything else, and never clears it (``tape_recorder.cc:60-62``);
  each telnet session has its own user interface, deleted when the session
  ends (``socket_gui.cc:205``). The fake keeps the session that sent the
  last recorder command (:attr:`FakeUltimate.recorder_ui`), which session
  started and which finished a capture, every capture that was recording
  when the stored session ended (:attr:`FakeUltimate.orphaned_captures`),
  and every time the recorder would have used a stored session that had
  ended (:attr:`FakeUltimate.dead_ui_uses`). The recorder's task shows
  "Error during tape capture." on the stored user interface when a capture
  fails (``tape_recorder.cc:324-327``; :meth:`FakeUltimate.fail_capture`).
  The fake draws that popup on the stored session and gives it the
  session's keys; on the firmware the recorder's task and the session's
  own task then both run on that session, and which of them reads a key is
  not established. Only what 9709c50b2 does is modelled, not the fix in
  #1167.

Knobs on :class:`FakeUltimate` reproduce the bench facts in #543: the mirror
that does not redraw after ENTER, the modal "SID changed" dialog on a fresh
session, the password prompt, the session cap.

**The driver's redraw clock.** The driver ends a redraw on ``idle_gap`` of
silence and gives up on a key after ``first_byte_timeout``; on a loaded
machine the fake's threads stall for longer than the tests' short values.
So, for a session connected to a running fake, the clock inside the
driver's ``drain`` stands still while the fake still owes that session
something (:func:`_owes`). ``drain`` itself runs unchanged, and delays the
fake makes on purpose (``task_progress_s``, ``update_load_s``) count as
ordinary time. Importing this module installs it (:func:`_install_clock`).
"""

from __future__ import annotations

import select
import socket
import threading
import time
from dataclasses import dataclass, field

from c64_test_harness.backends import ultimate64_remote_menu as menu_mod

WIDTH = 60
HEIGHT = 24

ESC = "\x1b"
PREAMBLE = b"\xff\xfe\x22\xff\xfb\x01"   # IAC DONT LINEMODE, IAC WILL ECHO

# Colours as the transcripts show them. U64E and the C64U dev image mark the
# cursor row 0;32;1 against 0;37;2; the official C64U 1.1.0 (COMMODORE build)
# marks it 0;37;1 against 0;31;2 (1541ultimate tests/e2e/lib/telnet_backend.py).
SGR_SEL = "0;32;1"
SGR_FG = "0;37;2"
SGR_DIR = "0;31;1"
SGR_FILE = "0;33"
SGR_PATH = "0;36"
SGR_STATUS = "0;32;1"
SGR_INACTIVE = "0;30;1"

UPDATE_EXTENSIONS = ("U64", "UE2", "CFW")
#: ``IecPrinter::executeCommand``'s popup when Flush/Eject's wait runs out
#: (``iec_printer.cc:345`` at 700c7f2fa).
STILL_PRINTING = "The page is still printing.\nIt is saved when it is done."
ESP_ACTION = "Flash into ESP32"
#: Tape strings, read from tape_recorder.cc / tape_controller.cc /
#: filetype_tap.cc at 1541ultimate upstream cc4af99e5 (source-read, not recorded).
TAPE_PROMPT = "Give name for tap file.."
TAPE_STOPPED = "Tape capture stopped."
#: ``TapeRecorder::poll``, ``tape_recorder.cc:327`` at upstream master 9709c50b2.
TAPE_ERROR = "Error during tape capture."
TAPE_PLAYER_ACTIONS = ["Pause Tape Playback", "Resume Tape Playback", "Stop Tape Playback"]
TAPE_RECORDER_ACTIONS = ["Sample tape to TAP", "Capture save to TAP", "Finish Rec. to TAP"]
TAP_ACTIONS = ["Enter (index)", "Run Tape", "Write to Tape", "Start Tape"]
TAP_HEADER = b"C64-TAPE-RAW\x01" + bytes(7)
FILE_ACTIONS = ["Copy to...", "Move to...", "Rename", "Delete"]


@dataclass
class Entry:
    name: str
    kind: str          # "DIR" or a file extension such as "UE2"
    size: str = ""     # "8830K"


@dataclass
class Cell:
    ch: str = " "
    sgr: str = SGR_FG
    reverse: bool = False
    glyph: bool = False    # drawn in the VT100 line-drawing set


def _blank_screen() -> list[list[Cell]]:
    return [[Cell() for _ in range(WIDTH)] for _ in range(HEIGHT)]


def _put(scr, row, col, text, sgr=SGR_FG, *, reverse=False, glyph=False):
    for i, ch in enumerate(text):
        c = col + i
        if 0 <= c < WIDTH and 0 <= row < HEIGHT:
            scr[row][c] = Cell(ch, sgr, reverse, glyph)


def render_row(row: int, cells: list[Cell]) -> bytes:
    """One full row in the firmware's style: position, then runs of colour."""
    out = [f"{ESC}[{row + 1};1H"]
    cur = None
    alt = False
    for cell in cells:
        key = (cell.sgr, cell.reverse)
        if key != cur:
            out.append(f"{ESC}[{cell.sgr}m{ESC}[{7 if cell.reverse else 27}m")
            cur = key
        if cell.glyph and not alt:
            out.append(f"{ESC}(0")
            alt = True
        elif not cell.glyph and alt:
            out.append(f"{ESC}(B")
            alt = False
        out.append(cell.ch)
    if alt:
        out.append(f"{ESC}(B")
    return "".join(out).encode("latin-1")


@dataclass
class SessionLog:
    """What one connection received from the driver."""

    index: int
    raw: bytearray = field(default_factory=bytearray)
    keys: list[str] = field(default_factory=list)
    #: ("label", "path") of every ENTER that executed a context-menu action.
    commits: list[tuple[str, str]] = field(default_factory=list)
    commit_times: list[float] = field(default_factory=list)
    connected_at: float = 0.0
    closed_by_client: bool = False
    #: the session is over and its user interface deleted (socket_gui.cc:205)
    ended: bool = False
    # -- for lockstep() --
    peer: tuple | None = None   # the driver's end of the connection
    sent: int = 0               # bytes this session put on the wire
    handled: int = 0            # bytes of raw it has finished acting on
    ready: bool = False         # the first screen (and any queued popup) is out
    done: bool = False          # the connection's thread has finished
    # -- for the driver's redraw clock --
    paused: bool = False        # silent on purpose: a modelled delay, or waiting for the client
    flooding: bool = False      # _flood is running: the screen is never quiet
    drawing: bool = False       # another task's popup is being drawn


class FakeUltimate:
    """A scripted Ultimate telnet menu on 127.0.0.1.

    :param title: the header text between ``***`` markers.
    :param root: root entries as ``(name, description, status)``; the WiFi
        row is drawn from :attr:`wifi` and must be listed as ``("WiFi", "", "")``.
    :param tree: directory listings keyed by path (``"/USB1/"``).
    :param wifi: ``dict(state=..., ident=..., ip=..., mac=...)``; ``state`` is
        one of ``link-up``, ``link-down``, ``disabled``, ``off``, ``scanning``,
        ``busy``, ``firmware?``, ``no-module``.
    :param wifi_after_disable / wifi_after_enable: the states the WiFi row
        walks through after the action, one step per later connection.
    :param redraw_after_commit: ``False`` reproduces the mirror that sends
        nothing after the action's ENTER (bench fact, #543).
    :param commit_takes_effect: ``False`` models an ENTER that is lost.
    :param update: what Run Update does: ``"start"`` (the application stops),
        ``"ignore"`` (nothing happens), or ``"reject:<popup text>"``.
    :param update_load_s: seconds between the ENTER and the application
        stopping. How long a real load takes is not established: on the
        C64U on 2026-11-09 the first redraw came 9.6 s after the first ENTER,
        either a slow load of 8.8 MB or a lost first ENTER.
    :param esp: what "Flash into ESP32" does (``.ESP`` files only, U64E builds):
        ``"success"``, ``"error:<N>"`` ("Flashing Error N"), ``"nodownload"``
        ("Could not switch to download mode.", module never restarted), or
        ``"none"`` (no popup at all), or ``"close"`` (the device closes the
        session right after the ENTER). Like the firmware, the result popup
        comes BEFORE the module restart: the module restarts only when the
        popup is answered with ``o``, then the Wi-Fi row walks through
        :attr:`wifi_after_esp`. What the Wi-Fi row shows while the flash runs
        is NOT established (no source assigns the "Programming ESP32" state
        and no live observation exists), so the fake leaves the row as it was
        and no test may depend on it.
    :param esp_actions: ``False`` models a build without the action (C64U).
    :param wifi_after_esp: the Wi-Fi states after the restart, one per later
        connection.
    :param messages: queued ``postMessage`` texts; an entry may also be
        ``(text, buttons)`` to draw a popup with other buttons.
    :param start_path: where a fresh session opens ("Enter Home on Startup").
    :param enter_cursor_at_end: entering a directory puts the cursor on its
        last entry instead of the first.
    :param menu_initial: the context menu's first highlighted item.
    :param menu_keys_swapped: UP and DOWN are swapped inside a context menu.
    :param dead_keys: key names the browser listing drops without a redraw
        (a key lost on the way, or a cursor that did not move). Logged, never
        acted on; context menus are not affected.
    :param flood_after_commit: after the action's ENTER the session keeps
        sending and never goes quiet.
    :param framed: the official C64U 1.1.0 layout (``COMMODORE``): the browser
        inside a border, ``F7=HELP`` and its own colours. Source-read only.
    :param password: send ``Password: `` first (``socket_ensure_authenticated``).
    :param refuse_sessions: answer like a device at its session cap.
    :param printer_on: the printer emulation's state (``printer_enable``).
    :param task_categories: other categories as ``{name: [labels]}``, after
        Printer; a one-item category runs its action when opened.
    :param task_progress_s: Flush/Eject draws a progress box for this long.
    :param flush_outlasts_wait: after that, Flush/Eject's wait has run out
        with the page still rendering, so the "still printing" popup opens
        over what is left of the progress box.
    :param task_right_ignored: RIGHT and ENTER on a category open nothing.
    :param unreadable_items: task-submenu items that are drawn without the
        selection colour while the cursor is on them, so the highlight cannot
        be read (reported for the item under Power OFF on official 1.2.1,
        #639; how the firmware draws it there is not established).
    :param task_key_ignored: the task key opens nothing (a build that maps it
        to something else).
    :param refuse_after_commit: once a task action has run, every new
        connection is refused like a device at its session cap.
    :param tape: model the tape recorder and player (source-read, #584).
    :param tape_recorder_first: the recorder's actions come before the
        player's in the Tape category (the order depends on which subsystem
        creates its task items first, which the source does not fix).
    :param context_prefix: extra items at the top of every file's context
        menu, so an action's position differs from its usual one.
    :param readonly_paths: directories the firmware reports as not writable
        (the root never is).
    :param capture_error: the popup a capture's file open fails with.
    :param capture_data: the pulse bytes a capture has recorded by the time
        it is finished.
    :param finish_writes_length: ``False`` leaves the TAP header's length
        field at zero when the capture is finished.
    :param finish_popup: the popup Finish shows (``None``: none at all).
    :param finish_error_follows: once Finish's popup has been answered, the
        recorder's task shows "Error during tape capture." on the same
        session (a write that failed while the capture was being ended:
        ``end_capture`` leaves the error for the task to show,
        ``tape_recorder.cc:292-293`` and ``:322-327`` at 9709c50b2).
    :param error_popup_ignores_ok: the ``o`` sent to the recorder's error
        popup does not reach it. On the firmware that popup is run by the
        recorder's task while the session's own task also reads the
        session's keys; which of them gets a key is not established. This
        models the case where the popup does not.
    :param capture_message: a popup that opens on the committing session
        right after a capture has started (a queued device message the
        browser shows next): the capture is recording all the same.
    :param tap_start: what "Start Tape" does: ``"ok"`` or ``"popup:<text>"``.
    :param box_drops: characters the name prompt drops (a key lost on the way).
    :param tape_category_runs_capture: opening the Tape category opens the
        name prompt at once (a build whose category holds a single action).
    :param tape_renames: ``{source label: label drawn}`` for Tape actions, a
        build that words an item differently.
    :param tape_extra_action: one more shown, enabled Tape action that does
        nothing, under a label the source does not have.
    :param capture_prompt: what choosing a capture item draws: ``"normal"``
        (the empty name prompt), ``"none"`` (nothing changes),
        ``"prefilled:<text>"`` (the prompt with text already in it) or
        ``"popup:<text>"`` (an ``Ok`` popup instead).
    :param popup_after_chars: ``(n, text)``: once *n* characters are in the
        name prompt, an ``Ok`` popup opens over it.
    :param prompt_cancel: what RUN/STOP in the name prompt does: ``"cancel"``
        (the firmware as read: the prompt closes, no file, no capture),
        ``"ignored"`` (the key is lost; the prompt stays) or
        ``"records:<name>"`` (the prompt closes but a capture file of that
        name is created and recording starts: not something the source
        does, only there so the checks after a cancel can be seen to fail).
    """

    def __init__(
        self,
        *,
        title: str = "*** Ultimate 64 Elite (V1.50) 3.15a *** Remote ***",
        root: list[tuple[str, str, str]] | None = None,
        tree: dict[str, list[Entry]] | None = None,
        wifi: dict | None = None,
        wifi_after_disable: list[dict] | None = None,
        wifi_after_enable: list[dict] | None = None,
        redraw_after_commit: bool = True,
        commit_takes_effect: bool = True,
        update: str = "start",
        update_load_s: float = 0.0,
        messages: list[str] | None = None,
        esp: str = "success",
        esp_actions: bool = True,
        wifi_after_esp: list[dict] | None = None,
        framed: bool = False,
        password: str | None = None,
        refuse_sessions: bool = False,
        start_path: str = "/",
        enter_cursor_at_end: bool = False,
        menu_initial: int = 0,
        menu_keys_swapped: bool = False,
        flood_after_commit: bool = False,
        printer_on: bool = True,
        task_categories: dict[str, list[str]] | None = None,
        task_progress_s: float = 0.0,
        flush_outlasts_wait: bool = False,
        task_right_ignored: bool = False,
        task_key_ignored: bool = False,
        unreadable_items: tuple[str, ...] = (),
        refuse_after_commit: bool = False,
        dead_keys: tuple[str, ...] = (),
        tape: bool = False,
        tape_recorder_first: bool = False,
        context_prefix: tuple[str, ...] = (),
        readonly_paths: tuple[str, ...] = (),
        capture_error: str | None = None,
        capture_data: bytes = bytes([0x30]) * 64,
        finish_writes_length: bool = True,
        finish_popup: str | None = TAPE_STOPPED,
        finish_error_follows: bool = False,
        capture_message: str | None = None,
        error_popup_ignores_ok: bool = False,
        tap_start: str = "ok",
        box_drops: str = "",
        tape_category_runs_capture: bool = False,
        tape_renames: dict[str, str] | None = None,
        tape_extra_action: str | None = None,
        capture_prompt: str = "normal",
        prompt_cancel: str = "cancel",
        popup_after_chars: tuple[int, str] | None = None,
    ) -> None:
        self.title = title
        self.root = root if root is not None else [
            ("Temp", "RAM Disk", "Ready"),
            ("Flash", "Flash Disk", "Ready"),
            ("USB1", "Ultra Fit", "Ready"),
            ("Ftp", "Remote FTP Servers", "Ready"),
            ("Net0", "IP: 127.0.0.1", "Link Up"),
            ("WiFi", "", ""),
        ]
        self.tree = tree if tree is not None else {
            "/USB1/": [
                Entry("Backups", "DIR"),
                Entry("firmware", "DIR"),
                Entry("espflash", "DIR"),
                Entry("update_m3.u64", "U64", "5609K"),
                Entry("vf_ue.u64", "U64", "5503K"),
                Entry("wraptor.d64", "D64", "171K"),
            ],
            "/USB1/firmware/": [Entry("cu_vf.ue2", "UE2", "8830K")],
            "/Temp/": [Entry("raw_u64.esp", "ESP", "1200K"), Entry("old.d64", "D64", "171K")],
            "/USB1/Backups/": [],
            "/USB1/espflash/": [Entry("raw_u64.esp", "ESP", "1200K")],
        }
        self.wifi = dict(wifi or {"state": "link-up", "ip": "10.0.0.82"})
        self.wifi_after_disable = list(wifi_after_disable or [
            {"state": "disabled", "ident": "ESP32 WiFi Bridge V0.903 bench"}])
        self.wifi_after_enable = list(wifi_after_enable or [
            {"state": "link-down", "mac": "02:C6:40:00:00:01"},
            {"state": "link-up", "ip": "10.0.0.82"}])
        self._pending_wifi: list[dict] = []
        self.redraw_after_commit = redraw_after_commit
        self.commit_takes_effect = commit_takes_effect
        self.update = update
        self.update_load_s = update_load_s
        self.messages = list(messages or [])
        self.esp = esp
        self.esp_actions = esp_actions
        self.wifi_after_esp = list(wifi_after_esp or [
            {"state": "link-down", "mac": "02:C6:40:00:00:01"},
            {"state": "link-up", "ip": "10.0.0.82"}])
        self.esp_restarts = 0
        #: from the ESP flash's ENTER until its popup is answered
        self.esp_window_open = False
        #: every connection that arrived while it was open
        self.esp_window_intrusions: list[str] = []
        self.framed = framed
        self.password = password
        self.refuse_sessions = refuse_sessions
        self.start_path = start_path
        self.enter_cursor_at_end = enter_cursor_at_end
        self.menu_initial = menu_initial
        self.menu_keys_swapped = menu_keys_swapped
        self.flood_after_commit = flood_after_commit
        self.printer_on = printer_on
        self.task_categories = dict(task_categories if task_categories is not None else {
            "Software IEC": ["Turn On", "Reset"],
            "Power": ["Reboot"],
        })
        self.task_progress_s = task_progress_s
        self.flush_outlasts_wait = flush_outlasts_wait
        self.task_right_ignored = task_right_ignored
        self.task_key_ignored = task_key_ignored
        self.unreadable_items = unreadable_items
        self.refuse_after_commit = refuse_after_commit
        self.dead_keys = set(dead_keys)
        self.tape = tape
        self.tape_recorder_first = tape_recorder_first
        self.context_prefix = list(context_prefix)
        self.readonly_paths = set(readonly_paths)
        self.capture_error = capture_error
        self.capture_data = capture_data
        self.finish_writes_length = finish_writes_length
        self.finish_popup = finish_popup
        self.finish_error_follows = finish_error_follows
        self.capture_message = capture_message
        self.error_popup_ignores_ok = error_popup_ignores_ok
        self.tap_start = tap_start
        self.box_drops = box_drops
        self.tape_category_runs_capture = tape_category_runs_capture
        self.tape_renames = dict(tape_renames or {})
        self.tape_extra_action = tape_extra_action
        self.capture_prompt = capture_prompt
        self.prompt_cancel = prompt_cancel
        self.popup_after_chars = popup_after_chars
        #: file contents by path, for the storage side of a test
        self.files: dict[str, bytes] = {}
        #: path of the capture file being recorded, or None
        self.recording: str | None = None
        #: index of the session whose user interface the recorder holds: the
        #: last recorder command's (tape_recorder.cc:60-62). Never cleared.
        self.recorder_ui: int | None = None
        #: index of the session that started the last capture / chose the last Finish
        self.capture_started_by: int | None = None
        self.capture_finished_by: int | None = None
        #: capture paths that were recording when the stored session ended
        self.orphaned_captures: list[str] = []
        #: what the recorder used a stored, ended session for (9709c50b2 calls
        #: into the deleted object here)
        self.dead_ui_uses: list[str] = []
        self._popups_for: dict[int, tuple[str, list[str]]] = {}
        #: path of the tape loaded in the player, or None
        self.playing: str | None = None
        self.tape_paused = False
        self.sgr_sel = "0;37;1" if framed else SGR_SEL
        self.sgr_fg = "0;31;2" if framed else SGR_FG
        #: True once Run Update stopped the application: no new connection
        #: is answered (see :meth:`connector`).
        self.app_stopped = False
        self.sessions: list[SessionLog] = []
        self.connect_attempts = 0
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._threads: list[threading.Thread] = []
        self._conns: list[socket.socket] = []
        self._session_conns: dict[int, socket.socket] = {}
        self._stop = threading.Event()

    # -- lifecycle -------------------------------------------------------
    def start(self) -> tuple[str, int]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(8)
        s.settimeout(0.05)
        self._sock = s
        self.address = s.getsockname()
        _running.add(self)
        t = threading.Thread(target=self._accept_loop, daemon=True)
        t.start()
        self._threads.append(t)
        return "127.0.0.1", s.getsockname()[1]

    def stop(self) -> None:
        _running.discard(self)
        self._stop.set()
        for c in list(self._conns):
            try:
                c.close()
            except OSError:
                pass
        if self._sock is not None:
            self._sock.close()
        for t in self._threads:
            t.join(timeout=2)

    def connector(self, address, timeout=None):
        """``socket.create_connection`` as a device that stopped answering.

        Once the application has jumped to the updater there is no network
        stack, so a SYN gets no answer: the driver sees a timeout.
        """
        with self._lock:
            self.connect_attempts += 1
            stopped = self.app_stopped
        if stopped:
            raise TimeoutError("timed out (fake: application stopped)")
        return socket.create_connection(address, timeout=timeout)

    # -- derived views ---------------------------------------------------
    def all_commits(self) -> list[tuple[str, str]]:
        return [c for s in self.sessions for c in s.commits]

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except (socket.timeout, OSError):
                continue
            with self._lock:
                log = SessionLog(index=len(self.sessions), connected_at=time.monotonic())
                try:
                    log.peer = conn.getpeername()
                except OSError:
                    pass
                self.sessions.append(log)
                if self.esp_window_open:
                    self.esp_window_intrusions.append(f"connection {log.index}")
            self._conns.append(conn)
            self._session_conns[log.index] = conn
            t = threading.Thread(target=_Session(self, conn, log).run, daemon=True)
            t.start()
            self._threads.append(t)

    # -- the recorder, as upstream master 9709c50b2 has it -------------------
    def drop_session(self, index: int) -> None:
        """The device ends session *index* (a keepalive that ran out, say)."""
        try:
            self._session_conns[index].shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def fail_capture(self) -> None:
        """A capture error in the recorder's task (``TapeRecorder::poll``).

        The capture stops and its file is closed with the length field
        written; then the popup goes to the stored user interface. If that
        session has ended, the use is recorded in :attr:`dead_ui_uses`.
        """
        with self._lock:
            if self.recording is not None:
                data = self.capture_data
                self.files[self.recording] = (
                    TAP_HEADER[:16] + len(data).to_bytes(4, "little") + data)
                self.recording = None
            ui = self.recorder_ui
            if ui is None:
                return
            if self.sessions[ui].ended:
                self.dead_ui_uses.append("error popup")
            else:
                self._popups_for[ui] = (TAPE_ERROR, ["Ok"])

    def popup_on_session(self, index: int, text: str, buttons=("Ok",)) -> None:
        """Another task draws a popup on session *index* while it is open."""
        with self._lock:
            self._popups_for[index] = (text, list(buttons))

    def _session_ended(self, index: int) -> None:
        with self._lock:
            self.sessions[index].ended = True
            if self.recorder_ui == index and self.recording is not None:
                self.orphaned_captures.append(self.recording)

    # -- device state shared across sessions ------------------------------
    def wifi_row(self, inner_width: int) -> str:
        w = self.wifi
        st = w["state"]
        if st == "link-up":
            return f"WiFi    IP: {w.get('ip', ''):<{inner_width - 21}}Link Up"
        if st == "link-down":
            return f"WiFi    MAC {w.get('mac', '')}{'':<{inner_width - 38}}Link Down"
        word = {"disabled": "Disabled", "off": "Disabled", "scanning": "Scanning",
                "busy": "Busy", "firmware?": "Firmware?", "no-module": "No Module"}[st]
        detail = {"busy": "Programming ESP32", "off": "", "no-module": ""}.get(
            st, w.get("ident", ""))
        return f"WiFi    {detail:<{inner_width - 17}}{word}"

    def wifi_actions(self) -> list[str]:
        st = self.wifi["state"]
        if st == "link-up":
            return ["Forget APs", "Disconnect", "Disable"]
        if st == "link-down":
            return ["Show APs..", "Connect", "Connect to..", "Forget APs", "Disable"]
        if st in ("disabled", "off"):
            return ["Enable"]
        if st == "no-module":
            return ["Disable"]
        return []

    def advance_wifi(self) -> None:
        """One step along a pending WiFi transition (called per connection)."""
        with self._lock:
            if self._pending_wifi:
                self.wifi = dict(self._pending_wifi.pop(0))

    def tape_actions(self, path: str) -> list[tuple[str, bool]]:
        """The Tape category's shown actions as ``(label, enabled)``, the way
        ``update_task_items`` of both subsystems leaves them for a task menu
        opened at *path*."""
        writable = path != "/" and path not in self.readonly_paths
        pause, resume, stop = TAPE_PLAYER_ACTIONS
        if self.playing is None:
            player = []
        elif self.tape_paused:
            player = [(resume, True), (stop, True)]
        else:
            player = [(pause, True)]
        sample, capture, finish = TAPE_RECORDER_ACTIONS
        if self.recording is not None:
            recorder = [(finish, True)]
        else:
            recorder = [(sample, writable), (capture, writable)]
        acts = recorder + player if self.tape_recorder_first else player + recorder
        if self.tape_extra_action is not None:
            acts.append((self.tape_extra_action, True))
        return [(self.tape_renames.get(label, label), en) for label, en in acts]

    def tasks(self, path: str = "/") -> list[tuple[str, list[tuple[str, bool]]]]:
        """Categories as ``(name, [(label, enabled)])``, shown items only."""
        if self.printer_on:
            printer = [("Flush/Eject", True), ("Reset", True), ("Turn Off", True)]
        else:
            printer = [("Flush/Eject", False), ("Reset", False), ("Turn On", True)]
        cats = [("Printer", printer)]
        cats += [(n, [(a, True) for a in acts]) for n, acts in self.task_categories.items()]
        if self.tape:
            acts = self.tape_actions(path)
            if any(en for _, en in acts):      # TaskMenu::init: countActive()
                cats.insert(1, ("Tape", acts))
        return cats

    def esp_restart(self) -> None:
        """The firmware's EnableRunMode/StartApp, after the popup was answered."""
        with self._lock:
            self.esp_restarts += 1
            seq = [dict(w) for w in self.wifi_after_esp]
            self.wifi = seq[0]
            self._pending_wifi = seq[1:]

    def pop_message(self):
        with self._lock:
            return self.messages.pop(0) if self.messages else None

    def post_message(self, msg) -> None:
        with self._lock:
            self.messages.append(msg)


class _Session:
    """One connection: a fresh UserInterface with a TreeBrowser at the root."""

    def __init__(self, dev: FakeUltimate, conn: socket.socket, log: SessionLog) -> None:
        self.dev = dev
        self.conn = conn
        self.log = log
        self.path = dev.start_path
        self.cursor = 0
        self.first = 0
        self.menu: list[str] | None = None
        self.menu_index = 0
        self.popup: tuple[str, list[str]] | None = None
        self.next_popup: tuple[str, list[str]] | None = None   # shown once this one is answered
        self.popup_esp = False   # the popup is the ESP flash result: its Ok restarts the module
        self.flashing = False    # this session committed the ESP flash
        self.tasks: list | None = None     # the task menu, when open
        self.task_index = 0
        self.sub: list[tuple[str, bool]] | None = None   # the open category
        self.sub_name = ""
        self.sub_index = 0
        self.progress: str | None = None
        #: the open string box: [prompt, text typed so far, the action it belongs to]
        self.box: list | None = None
        #: the progress box's border, left on the wire under a popup
        self.progress_ghost = False
        self.sent = _blank_screen()
        self.silent = False   # the application has stopped: never send again
        self.inner_width = WIDTH - 2 if dev.framed else WIDTH
        self.list_top = 3 if dev.framed else 2
        self.list_rows = 19 if dev.framed else 21
        self.col0 = 1 if dev.framed else 0

    # -- wire ------------------------------------------------------------
    def send(self, data: bytes) -> None:
        if self.silent:
            return
        try:
            self.conn.sendall(data)
            self.log.sent += len(data)
        except OSError:
            pass

    def run(self) -> None:
        try:
            self._run()
        finally:
            self.log.done = True

    def _run(self) -> None:
        dev = self.dev
        if dev.refuse_sessions:
            self.send(b"Too many connections, try again later.\r\n")
            self.conn.close()
            return
        dev.advance_wifi()
        if dev.password is not None:
            self.send(b"Password: \xff\xfb\x01")
            self.conn.settimeout(5)
            self.log.paused = True
            try:
                self.conn.recv(64)
            except OSError:
                pass
            self.conn.close()
            return
        self.send(PREAMBLE + b"\x1bc")
        self.sent = _blank_screen()
        self.redraw(full=True)
        msg = dev.pop_message()
        if msg is not None:
            self.popup = (msg, ["Ok"]) if isinstance(msg, str) else (msg[0], list(msg[1]))
            self.redraw()
        self.conn.settimeout(0.05)
        self.log.ready = True
        buf = b""
        while not dev._stop.is_set():
            try:
                chunk = self.conn.recv(256)
            except socket.timeout:
                self.recorder_popup()
                continue
            except OSError:
                break
            if not chunk:
                self.log.closed_by_client = True
                break
            # Every byte on the wire is recorded, also once the application
            # has stopped: a key sent then sits unread in the device's TCP
            # buffer, but it was still sent (the kit's 2026-11-09 resend).
            self.log.raw.extend(chunk)
            if self.silent:
                self.log.handled = len(self.log.raw)
                continue  # the application is gone; nothing reads the socket
            buf += chunk
            buf = self._consume(buf)
            self.log.handled = len(self.log.raw) - len(buf)
        if not dev._stop.is_set():
            dev._session_ended(self.log.index)
        try:
            self.conn.close()
        except OSError:
            pass

    def recorder_popup(self) -> None:
        """Another task (the recorder's, with its error popup) draws a popup
        on this session, if one is waiting for it."""
        dev = self.dev
        self.log.drawing = True     # set before the pop: _owes reads them in the other order
        with dev._lock:
            popup = dev._popups_for.pop(self.log.index, None)
        if popup is not None:
            self.popup = popup
            self.redraw()
        self.log.drawing = False

    def _consume(self, buf: bytes) -> bytes:
        keys = {b"\x1b[A": "UP", b"\x1b[B": "DOWN", b"\x1b[C": "RIGHT",
                b"\x1b[D": "LEFT", b"\x1b[5~": "PAGEUP", b"\x1b[6~": "PAGEDOWN",
                b"\x1b[11~": "F1", b"\x1b[15~": "F5"}
        while buf:
            if buf[0] == 0x1B:
                for seq, name in keys.items():
                    if buf.startswith(seq):
                        self.key(name)
                        buf = buf[len(seq):]
                        break
                else:
                    if len(buf) < 5:
                        return buf
                    self.key("ESC?" + buf[:5].hex())
                    buf = buf[1:]
                continue
            b = buf[0]
            buf = buf[1:]
            name = {0x0D: "ENTER", 0x11: "RUNSTOP", 0x0A: "LF", 0x01: "CTRL_A",
                    0xFF: "0xFF"}.get(b, chr(b))
            self.key(name)
        return buf

    # -- UI model ----------------------------------------------------------
    def entries(self) -> list:
        if self.path == "/":
            return self.dev.root
        return self.dev.tree.get(self.path, [])

    def key(self, name: str) -> None:
        if self.silent:
            return
        self.log.keys.append(name)
        if self.popup is not None:
            if self.popup[0] == TAPE_ERROR and self.dev.error_popup_ignores_ok:
                return
            if name == "o" and "Ok" in self.popup[1]:
                self.popup, self.next_popup = self.next_popup, None
                if self.flashing:
                    self.dev.esp_window_open = False
                if self.popup_esp:
                    self.popup_esp = False
                    self.dev.esp_restart()
                self.redraw()
            return
        if self.box is not None:
            self.box_key(name)
            return
        if self.menu is not None:
            self.menu_key(name)
            return
        if self.tasks is not None:
            self.task_key(name)
            return
        task_key, page_key = ("F1", "F5") if self.dev.framed else ("F5", "F1")
        if name == task_key and not self.dev.task_key_ignored:
            self.tasks = self.dev.tasks(self.path)
            self.task_index = 0
            self.redraw()
            return
        if name == page_key:
            name = "PAGEDOWN" if name == "F5" else "PAGEUP"
        if name in self.dev.dead_keys:
            return
        n = len(self.entries())
        if name == "DOWN" and n:
            self.cursor = min(n - 1, self.cursor + 1)
        elif name == "UP" and n:
            self.cursor = max(0, self.cursor - 1)
        elif name == "PAGEDOWN" and n:
            self.cursor = min(n - 1, self.cursor + self.list_rows // 2)
        elif name == "PAGEUP" and n:
            self.cursor = max(0, self.cursor - self.list_rows // 2)
        elif name == "RIGHT" and n:
            e = self.entries()[self.cursor]
            if self.path == "/" and e[0] not in ("Net0", "WiFi", "Ftp"):
                self.path = f"/{e[0]}/"
                self.enter_dir()
            elif self.path != "/" and e.kind == "DIR":
                self.path = f"{self.path}{e.name}/"
                self.enter_dir()
        elif name == "LEFT" and self.path != "/":
            parts = self.path.strip("/").split("/")
            self.path = "/" + "/".join(parts[:-1]) + ("/" if len(parts) > 1 else "")
            self.cursor = 0
            self.first = 0
        elif name == "ENTER" and n:
            self.menu = self.context_items()
            self.menu_index = min(self.dev.menu_initial, max(0, len(self.menu) - 1))
            if not self.menu:
                self.menu = None
        self.redraw()

    def enter_dir(self) -> None:
        self.first = 0
        n = len(self.entries())
        self.cursor = n - 1 if (self.dev.enter_cursor_at_end and n) else 0

    def context_items(self) -> list[str]:
        e = self.entries()[self.cursor]
        if self.path == "/":
            return self.dev.wifi_actions() if e[0] == "WiFi" else []
        if e.kind == "TAP" and self.dev.tape:
            return self.dev.context_prefix + TAP_ACTIONS + FILE_ACTIONS
        if e.kind == "ESP" and self.dev.esp_actions:
            return [ESP_ACTION] + FILE_ACTIONS
        if e.kind in UPDATE_EXTENSIONS:
            return ["Run Update"] + FILE_ACTIONS
        return list(FILE_ACTIONS)

    def menu_key(self, name: str) -> None:
        if self.dev.menu_keys_swapped and name in ("UP", "DOWN"):
            name = "UP" if name == "DOWN" else "DOWN"
        if name == "DOWN":
            self.menu_index = min(len(self.menu) - 1, self.menu_index + 1)
        elif name == "UP":
            self.menu_index = max(0, self.menu_index - 1)
        elif name in ("RUNSTOP", "LEFT"):
            self.menu = None
        elif name == "ENTER":
            label = self.menu[self.menu_index]
            self.menu = None
            self.commit(label)
            return
        self.redraw()

    def task_key(self, name: str) -> None:
        if self.sub is not None:
            enabled = [i for i, (_, en) in enumerate(self.sub) if en]
            if name == "DOWN":
                nxt = [i for i in enabled if i > self.sub_index]
                self.sub_index = nxt[0] if nxt else self.sub_index
            elif name == "UP":
                prv = [i for i in enabled if i < self.sub_index]
                self.sub_index = prv[-1] if prv else self.sub_index
            elif name == "LEFT":
                self.sub = None
            elif name == "ENTER" and self.sub[self.sub_index][1]:
                self.run_task_action(self.sub_name, self.sub[self.sub_index][0])
                return
            self.redraw()
            return
        if name == "DOWN":
            self.task_index = min(len(self.tasks) - 1, self.task_index + 1)
        elif name == "UP":
            self.task_index = max(0, self.task_index - 1)
        elif name == "LEFT":
            self.tasks = None
        elif name in ("RIGHT", "ENTER") and not self.dev.task_right_ignored:
            cat, acts = self.tasks[self.task_index]
            if cat == "Tape":
                # Six actions in the category, hidden ones included, so
                # TaskMenu::select_item never runs one on opening it.
                if self.dev.tape_category_runs_capture:
                    self.run_task_action(cat, TAPE_RECORDER_ACTIONS[1])
                    return
            elif len(acts) == 1 and acts[0][1]:   # TaskMenu::select_item
                self.run_task_action(cat, acts[0][0])
                return
            self.sub, self.sub_name = acts, cat
            self.sub_index = next((i for i, (_, en) in enumerate(acts) if en), 0)
        self.redraw()

    def box_key(self, name: str) -> None:
        """UIStringEdit::poll: printable keys are text, RETURN ends the box."""
        prompt, text, label = self.box
        if name == "RUNSTOP":             # KEY_BREAK: poll returns -1
            mode = self.dev.prompt_cancel
            if mode == "ignored":
                return
            self.box = None
            self.tasks = None
            self.sub = None
            if mode.startswith("records:"):
                self.start_capture(label, mode.split(":", 1)[1])
            self.redraw()
            return
        if name == "ENTER":
            self.box = None
            self.tasks = None
            self.sub = None
            if text:                      # request_file: (res > 0) && (*buffer)
                self.start_capture(label, text)
            self.redraw()
            return
        if len(name) == 1 and 32 <= ord(name) < 127:
            if name not in self.dev.box_drops and len(text) < 22:
                self.box[1] = text + name
            after = self.dev.popup_after_chars
            if after is not None and len(self.box[1]) == after[0]:
                self.popup = (after[1], ["Ok"])
            self.redraw()

    def start_capture(self, label: str, text: str) -> None:
        dev = self.dev
        fname = text if "." in text else text + ".tap"
        path = self.path + fname
        self.log.commits.append((f"Tape/{label}:{fname}", self.path))
        self.log.commit_times.append(time.monotonic())
        if dev.capture_error is not None:
            self.popup = (dev.capture_error, ["Ok"])
            return
        if not dev.commit_takes_effect:
            return
        with dev._lock:
            dev.files[path] = TAP_HEADER
            listing = dev.tree.setdefault(self.path, [])
            if not any(e.name == fname for e in listing):
                listing.append(Entry(fname, "TAP", "0K"))
            dev.recording = path
            dev.capture_started_by = self.log.index
        if dev.capture_message is not None:
            self.popup = (dev.capture_message, ["Ok"])

    def run_tape_action(self, label: str) -> None:
        dev = self.dev
        label = {drawn: source for source, drawn in dev.tape_renames.items()}.get(label, label)
        if label == dev.tape_extra_action:
            self.log.commits.append((f"Tape/{label}", "tasks"))
            self.tasks = None
            self.sub = None
            self.redraw()
            return
        if label in TAPE_RECORDER_ACTIONS:
            with dev._lock:           # executeCommand, tape_recorder.cc:60-62
                dev.recorder_ui = self.log.index
        if label in TAPE_RECORDER_ACTIONS[:2]:
            # request_file: the name prompt first; nothing exists until it ends.
            mode = dev.capture_prompt
            if mode == "none":
                return
            if mode.startswith("popup:"):
                self.popup = (mode.split(":", 1)[1], ["Ok"])
            else:
                text = mode.split(":", 1)[1] if mode.startswith("prefilled:") else ""
                self.box = [TAPE_PROMPT, text, label]
            self.redraw()
            return
        self.tasks = None
        self.sub = None
        self.log.commits.append((f"Tape/{label}", "tasks"))
        self.log.commit_times.append(time.monotonic())
        if dev.commit_takes_effect:
            with dev._lock:
                if label == "Finish Rec. to TAP" and dev.recording is not None:
                    data = dev.capture_data
                    size = len(data) if dev.finish_writes_length else 0
                    dev.files[dev.recording] = (
                        TAP_HEADER[:16] + size.to_bytes(4, "little") + data)
                    dev.recording = None
                    dev.capture_finished_by = self.log.index
                elif label == "Pause Tape Playback":
                    dev.tape_paused = True
                elif label == "Resume Tape Playback":
                    dev.tape_paused = False
                elif label == "Stop Tape Playback":
                    dev.playing = None
                    dev.tape_paused = False
        if label == "Finish Rec. to TAP" and dev.finish_popup is not None:
            self.popup = (dev.finish_popup, ["Ok"])
            if dev.finish_error_follows:
                self.next_popup = (TAPE_ERROR, ["Ok"])
        if dev.redraw_after_commit:
            self.redraw()

    def run_task_action(self, cat: str, label: str) -> None:
        dev = self.dev
        if cat == "Tape":
            self.run_tape_action(label)
            return
        self.tasks = None
        self.sub = None
        self.log.commits.append((f"{cat}/{label}", "tasks"))
        self.log.commit_times.append(time.monotonic())
        if dev.flood_after_commit:
            self._start_flood()
        if dev.refuse_after_commit:
            dev.refuse_sessions = True
        if dev.commit_takes_effect and cat == "Printer":
            if label == "Turn Off":
                dev.printer_on = False
            elif label == "Turn On":
                dev.printer_on = True
            elif label == "Flush/Eject" and dev.task_progress_s:
                self.progress = "Flushing/Ejecting page..."
                self.redraw()
                self._delay(dev.task_progress_s)
                self.progress = None
                if dev.flush_outlasts_wait:
                    self.progress_ghost = True
                    self.popup = (STILL_PRINTING, ["Ok"])
        if dev.redraw_after_commit:
            self.redraw()

    def commit(self, label: str) -> None:
        dev = self.dev
        self.log.commits.append((label, self.path))
        self.log.commit_times.append(time.monotonic())
        if dev.flood_after_commit:
            self._start_flood()
        if label == "Run Update":
            self.run_update()
            return
        if label == ESP_ACTION:
            self.esp_flash()
            return
        if label == "Start Tape":
            e = self.entries()[self.cursor]
            if dev.tap_start.startswith("popup:"):
                self.popup = (dev.tap_start.split(":", 1)[1], ["Ok"])
            elif dev.commit_takes_effect:
                with dev._lock:
                    dev.playing = self.path + e.name
                    dev.tape_paused = False
            if dev.redraw_after_commit:
                self.redraw()
            return
        if dev.commit_takes_effect and label in ("Disable", "Enable"):
            seq = dev.wifi_after_disable if label == "Disable" else dev.wifi_after_enable
            with dev._lock:
                dev.wifi = dict(seq[0])
                dev._pending_wifi = [dict(s) for s in seq[1:]]
        if dev.redraw_after_commit:
            self.redraw()

    def esp_flash(self) -> None:
        """StopApp stops the application; the result popup precedes the module restart."""
        dev = self.dev
        self.flashing = True
        with dev._lock:
            dev._pending_wifi = []
            dev.esp_window_open = True
        if dev.esp == "none":
            return
        if dev.esp == "close":
            try:
                self.conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            return
        if dev.esp == "success":
            text = "Flashing ESP32 Success!"
        elif dev.esp == "nodownload":
            text = "Could not switch to download mode."
        elif dev.esp.startswith("popup:"):
            text = dev.esp.split(":", 1)[1]
        elif dev.esp.startswith("yesno:"):
            text = dev.esp.split(":", 1)[1]
            self.popup = (text, ["Yes", "No"])
            self.redraw()
            return
        else:
            text = f"Flashing Error {dev.esp.split(':', 1)[1]}"
        self.popup = (text, ["Ok"])
        # One firmware model (pre-check site / pre-#1122 nodownload); the driver
        # reports module_restarted=None for these because builds differ.
        self.popup_esp = dev.esp != "nodownload" and text not in (
            "File is empty.", "File is truncated.", "Could not read file.")
        self.redraw()

    def _delay(self, seconds: float) -> None:
        """Time the modelled device takes: the driver's clock runs through it."""
        self.log.paused = True
        time.sleep(seconds)
        self.log.paused = False

    def _start_flood(self) -> None:
        self.log.flooding = True
        threading.Thread(target=self._flood, daemon=True).start()

    def _flood(self) -> None:
        end = time.monotonic() + 3.0
        while time.monotonic() < end and not self.dev._stop.is_set():
            self.send(b"\x1b[24;1H\x1b[0;36m\x1b[27m/ ")
            time.sleep(0.01)
        self.log.flooding = False

    def run_update(self) -> None:
        dev = self.dev
        if dev.update.startswith("reject:"):
            self.popup = (dev.update.split(":", 1)[1], ["Ok"])
            self.redraw()
            return
        if dev.update == "ignore":
            if dev.redraw_after_commit:
                self.redraw()
            return
        # Accepted: the menu closes and the listing is redrawn into the
        # socket buffer, the file loads, then the application jumps to the
        # updater. Only the first segment of that redraw ever left the
        # device in the transcripts (1460 B on the C64U).
        if dev.update_load_s:
            self._delay(dev.update_load_s)
        data = self.redraw(full=True, emit=False)
        self.send(data[:1460])
        with dev._lock:
            dev.app_stopped = True
        self.silent = True

    # -- drawing -----------------------------------------------------------
    def compose(self) -> list[list[Cell]]:
        dev = self.dev
        scr = _blank_screen()
        hpos = (WIDTH - len(dev.title)) // 2
        _put(scr, 0, hpos, dev.title, "0;37;1")
        _put(scr, 1, 0, "q" * WIDTH, SGR_FG, glyph=True)
        if dev.framed:
            _put(scr, 2, 0, "l" + "q" * (WIDTH - 2) + "k", SGR_FG, glyph=True)
            for r in range(3, 22):
                _put(scr, r, 0, "x", SGR_FG, glyph=True)
                _put(scr, r, WIDTH - 1, "x", SGR_FG, glyph=True)
            _put(scr, 22, 0, "m" + "q" * (WIDTH - 2) + "j", SGR_FG, glyph=True)
        entries = self.entries()
        if self.cursor < self.first:
            self.first = self.cursor
        if self.cursor >= self.first + self.list_rows:
            self.first = self.cursor - self.list_rows + 1
        iw = self.inner_width
        if not entries:
            _put(scr, self.list_top, self.col0, "< No Items >".ljust(iw), SGR_FG)
        for i in range(self.list_rows):
            idx = self.first + i
            row = self.list_top + i
            if idx >= len(entries):
                break
            sel = idx == self.cursor
            name_sgr = dev.sgr_sel if sel else dev.sgr_fg
            e = entries[idx]
            if self.path == "/":
                if e[0] == "WiFi":
                    text = dev.wifi_row(iw)
                    _put(scr, row, self.col0, text[:51 - (60 - iw)].ljust(51 - (60 - iw)), name_sgr)
                    _put(scr, row, self.col0 + 51 - (60 - iw), text[51 - (60 - iw):].ljust(9), SGR_STATUS)
                else:
                    _put(scr, row, self.col0, f"{e[0]:<8}{e[1]:<{iw - 17}}", name_sgr)
                    _put(scr, row, self.col0 + iw - 9, f"{e[2]:<9}", SGR_STATUS)
            else:
                field_w = iw - 11
                _put(scr, row, self.col0, e.name[:field_w].ljust(field_w), name_sgr)
                if e.kind == "DIR":
                    _put(scr, row, self.col0 + field_w, " DIR".ljust(11), SGR_DIR)
                else:
                    _put(scr, row, self.col0 + field_w, f" {e.kind:>3} {e.size}".ljust(11), SGR_FILE)
        _put(scr, 23, 0, self.path.ljust(WIDTH - 9), SGR_PATH)
        if dev.framed:
            _put(scr, 23, WIDTH - 8, "F7=HELP", "0;37;1")
        else:
            _put(scr, 23, WIDTH - 9, "-F3=HELP-", "0;37;1")
        if self.menu is not None:
            self.compose_menu(scr)
        if self.tasks is not None:
            self.compose_tasks(scr)
        if self.progress is not None:   # UIStatusBox::init: 34x5, centred
            self.compose_box(scr, 9, 13, 34, 5, [self.progress.center(32), "", "####"])
        if self.progress_ghost:
            self.compose_box(scr, 9, 13, 34, 5, [])
        if self.box is not None:
            # UIStringBox::init: max(prompt, max_len) + 3 wide, 5 rows, centred;
            # the prompt on the first row, the edit field on the third.
            prompt, text, _ = self.box
            width = max(len(prompt), 22) + 3
            self.compose_box(scr, (HEIGHT - 5) // 2, (WIDTH - width) // 2, width, 5,
                             [" " + prompt, "", text])
        if self.popup is not None:
            self.compose_popup(scr)
        return scr

    def compose_menu(self, scr) -> None:
        items = self.menu
        max_len = min(25, max(len(a) for a in items))
        rows = len(items) + 2
        sel_line = self.list_top + (self.cursor - self.first)
        top = max(self.list_top, min(sel_line - 1, self.list_top + self.list_rows - rows))
        left = self.col0 + self.inner_width - 2 - max_len
        _put(scr, top, left, "l" + "q" * max_len + "k", SGR_FG, glyph=True)
        _put(scr, top + rows - 1, left, "m" + "q" * max_len + "j", SGR_FG, glyph=True)
        for i in range(1, rows - 1):
            _put(scr, top + i, left, "x", SGR_FG, glyph=True)
            _put(scr, top + i, left + max_len + 1, "x", SGR_FG, glyph=True)
            label = items[i - 1]
            sgr = self.dev.sgr_sel if i - 1 == self.menu_index else self.dev.sgr_fg
            _put(scr, top + i, left + 1, label.ljust(max_len), sgr)
        hook = "q" if sel_line in (top, top + rows - 1) else "k"
        _put(scr, sel_line, left, hook, SGR_FG, glyph=True)

    def compose_box(self, scr, top, left, width, rows, labels, sel=None, sgrs=None):
        _put(scr, top, left, "l" + "q" * (width - 2) + "k", SGR_FG, glyph=True)
        _put(scr, top + rows - 1, left, "m" + "q" * (width - 2) + "j", SGR_FG, glyph=True)
        for i in range(1, rows - 1):
            _put(scr, top + i, left, "x", SGR_FG, glyph=True)
            _put(scr, top + i, left + width - 1, "x", SGR_FG, glyph=True)
            label = labels[i - 1] if i - 1 < len(labels) else ""
            sgr = (sgrs[i - 1] if sgrs and i - 1 < len(sgrs) else self.dev.sgr_fg)
            if sel is not None and i - 1 == sel:
                sgr = self.dev.sgr_sel
            _put(scr, top + i, left + 1, label.ljust(width - 2), sgr)

    def compose_tasks(self, scr) -> None:
        """TaskMenu::init: 28 + 2 wide, at least 8 rows, centred. The
        submenu (ContextMenu::init) sits inside it at its right edge, its top
        border one row above the chosen category (``y_offs = y - 1``) and a
        hook on its left edge at that category's row, as on the U64E
        (bench build G, 2026-11-10)."""
        names = [c for c, _ in self.tasks]
        rows = max(8, min(len(names) + 2, HEIGHT - 4))
        top = (HEIGHT - rows) // 2
        left = (WIDTH - 30) // 2
        self.compose_box(scr, top, left, 30, rows, names, sel=self.task_index)
        if self.sub is not None:
            labels = [a for a, _ in self.sub]
            w = max(len(a) for a in labels) + 2
            srows = len(labels) + 2
            stop = max(top + 1, min(top + self.task_index, top + rows - 1 - srows))
            sleft = left + 30 - 1 - w
            sgrs = [self.dev.sgr_fg if en else SGR_INACTIVE for _, en in self.sub]
            sel = self.sub_index
            if labels[sel] in self.dev.unreadable_items:
                sel = None
            self.compose_box(scr, stop, sleft, w, srows, labels, sel=sel, sgrs=sgrs)
            hook_row = top + 1 + self.task_index
            hook = "q" if hook_row in (stop, stop + srows - 1) else "k"
            _put(scr, hook_row, sleft, hook, SGR_FG, glyph=True)

    def compose_popup(self, scr) -> None:
        """UIPopup::init: one row per message line (split at ``\n``), a blank
        row, the buttons; ``lines + 4`` rows, centred. A one-line message is
        centred in the window, as in the #543 transcripts; the lines of a
        longer one start at its left edge, as in the "still printing"
        recording."""
        msg, buttons = self.popup
        lines = msg.split("\n")
        names = [f" {b} " for b in buttons]
        bw = sum(len(n) for n in names)
        ww = max(max(len(t) for t in lines), bw)
        rows = len(lines) + 4
        x1 = (WIDTH - ww) // 2
        y1 = (HEIGHT - rows) // 2
        _put(scr, y1, x1, "l" + "q" * ww + "k", SGR_FG, glyph=True)
        _put(scr, y1 + rows - 1, x1, "m" + "q" * ww + "j", SGR_FG, glyph=True)
        for r in range(1, rows - 1):
            _put(scr, y1 + r, x1, "x", SGR_FG, glyph=True)
            _put(scr, y1 + r, x1 + 1, " " * ww, SGR_FG)
            _put(scr, y1 + r, x1 + ww + 1, "x", SGR_FG, glyph=True)
        for i, t in enumerate(lines):
            x = x1 + 1 + ((ww - len(t)) // 2 if len(lines) == 1 else 0)
            _put(scr, y1 + 1 + i, x, t, SGR_FG)
        x = x1 + 1 + (ww - bw) // 2
        for i, n in enumerate(names):
            _put(scr, y1 + rows - 2, x, n, SGR_FG, reverse=(i == 0))
            x += len(n)

    def redraw(self, *, full: bool = False, emit: bool = True) -> bytes:
        scr = self.compose()
        out = bytearray()
        for r in range(HEIGHT):
            if full or scr[r] != self.sent[r]:
                out += render_row(r, scr[r])
        self.sent = scr
        if emit and out:
            self.send(bytes(out))
        return bytes(out)


# -- the driver's redraw clock --------------------------------------------

#: Fakes between start() and stop(): the only peers the clock applies to.
_running: set = set()
#: Longest one drain may be held before it is reported as a hang.
_HANG_LIMIT = 60.0
_drain = threading.local()   # the drain in progress on this thread


def _owes(fake: FakeUltimate, name, written: int) -> bool:
    """Whether *fake* still has something to do for the driver socket *name*,
    which has sent *written* bytes."""
    if fake not in _running:
        return False            # stopped: nothing more will come
    for log in list(fake.sessions):
        if log.peer == name:
            break
    else:
        return True             # connected, not yet accepted
    if log.done or log.paused:
        return False
    return (not log.ready or log.handled < written or log.flooding
            or log.index in fake._popups_for or log.drawing)


class _DriverTime:
    """``time`` for the driver: inside a drain on a fake, the drain's clock."""

    def monotonic(self) -> float:
        ctx = getattr(_drain, "ctx", None)
        return time.monotonic() if ctx is None else ctx["now"]

    def __getattr__(self, name):
        return getattr(time, name)


class _DriverSelect:
    """``select`` for the driver. It is the drain's only wait, so the drain's
    clock moves here and nowhere else: a stall of the driver's own thread
    between two reads does not end a redraw either."""

    def select(self, r, w, x, timeout=None):
        ctx = getattr(_drain, "ctx", None)
        if ctx is None:
            return select.select(r, w, x, timeout)
        fake, name, written = ctx["fake"], ctx["name"], ctx["written"]
        start = time.monotonic()
        owed = _owes(fake, name, written)
        flood = False
        while True:
            result = select.select(r, w, x, timeout)
            if result[0] or not owed or not _owes(fake, name, written):
                break
            if time.monotonic() - start > _HANG_LIMIT:
                raise AssertionError(f"fake made no progress on {name}")
        if owed:
            flood = any(s.flooding for s in list(fake.sessions) if s.peer == name)
        # A flood is the screen not going quiet, so max_drain runs through it.
        if not owed or flood:
            ctx["now"] += time.monotonic() - start
        return result

    def __getattr__(self, name):
        return getattr(select, name)


def _install_clock() -> None:
    write = menu_mod._Session._write
    drain = menu_mod._Session.drain

    def counted_write(sess, data: bytes) -> None:
        write(sess, data)
        sess._fake_written = getattr(sess, "_fake_written", 0) + len(data)

    def clocked_drain(sess, *, expect: bool, max_drain: float | None = None) -> int:
        try:
            peer, name = sess.sock.getpeername(), sess.sock.getsockname()
        except OSError:
            peer = None
        fake = next((f for f in list(_running) if f.address == peer), None)
        if fake is not None:
            _drain.ctx = {"fake": fake, "name": name, "now": time.monotonic(),
                          "written": getattr(sess, "_fake_written", 0)}
        try:
            return drain(sess, expect=expect, max_drain=max_drain)
        finally:
            _drain.ctx = None

    menu_mod._Session._write = counted_write
    menu_mod._Session.drain = clocked_drain
    menu_mod.time = _DriverTime()
    menu_mod.select = _DriverSelect()


_install_clock()


# -- lockstep ------------------------------------------------------------

def lockstep(monkeypatch, fakes: list, *, hang_limit: float = 60.0) -> list:
    """Make the driver's reads of *fakes* follow events instead of the clock.

    Call once per test; *fakes* is read live, so fakes started later count too.

    The driver ends a redraw on silence (``idle_gap``) and gives up on a key
    after ``first_byte_timeout``; on a loaded machine the fake's threads can
    stall for longer than a test's short values. With this, sending returns
    once the fake has acted on the bytes, and a drain returns once everything
    the fake sent has been read. *hang_limit* only turns a hang into a
    failure. Not for tests of the drain itself, or with popups another thread
    draws (:meth:`FakeUltimate.popup_on_session`, ``flood_after_commit``).

    Lockstep hides what closing straight after a send would do (the device
    may not have acted yet), so the returned list collects every session the
    driver closed without reading after its last send. Assert it is empty.
    """
    from c64_test_harness.backends import ultimate64_remote_menu as menu_mod

    write = menu_mod._Session._write
    close = menu_mod._Session.close
    written: dict = {}   # driver session -> bytes it has sent
    unread: dict = {}    # driver session -> a send no drain has followed
    closed_unread: list = []

    def wait(sess, predicate) -> SessionLog:
        name = sess.sock.getsockname()
        deadline = time.monotonic() + hang_limit
        while True:
            for fake in list(fakes):
                for log in list(fake.sessions):
                    if (log.peer == name and fake.address == sess.sock.getpeername()
                            and predicate(log)):
                        return log
            if time.monotonic() >= deadline:
                raise AssertionError(f"lockstep: the fake made no progress on {name}")
            time.sleep(0.001)

    def synced_write(sess, data: bytes) -> None:
        write(sess, data)
        unread[sess] = data
        written[sess] = written.get(sess, 0) + len(data)
        wait(sess, lambda log: log.done or log.handled >= written[sess])

    def synced_close(sess) -> None:
        if sess in unread:
            closed_unread.append(unread.pop(sess))
        close(sess)

    def synced_drain(sess, *, expect: bool, max_drain: float | None = None) -> int:
        unread.pop(sess, None)
        if sess.eof:
            return 0
        log = wait(sess, lambda log: log.done or (
            log.ready and log.handled >= written.get(sess, 0)))
        got = 0
        deadline = time.monotonic() + hang_limit
        while not sess.eof:
            behind = sess.received + got < log.sent
            if not select.select([sess.sock], [], [], 0.05 if behind else 0)[0]:
                if not behind:
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError("lockstep: bytes the fake sent never arrived")
                continue
            try:
                chunk = sess.sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                chunk = b""
            if not chunk:
                sess.eof = True
                break
            got += len(chunk)
            sess.screen.feed(chunk)
        sess.received += got
        return got

    monkeypatch.setattr(menu_mod._Session, "_write", synced_write)
    monkeypatch.setattr(menu_mod._Session, "drain", synced_drain)
    monkeypatch.setattr(menu_mod._Session, "close", synced_close)
    return closed_unread
