# Tape: TAP capture, TAP playback and a cassette-port stimulus

Issue #584. The firmware's tape recorder and TAP player have no REST route,
so the harness drives them through the Telnet Remote Menu and checks the
files over FTP (`storage_*`). The TAP file helpers and the C64-side stimulus
need no device and work on any backend.

## Supported products

The recorder and the player are two separate FPGA options
(`CAPAB_C2N_RECORDER`, `CAPAB_C2N_STREAMER`; generics `g_c2n_recorder` /
`g_c2n_streamer` in the top levels), so capture and playback have different
product lists. The cartridge rows mean the cartridge in a real C64.

| Product | Playback (player) | Capture (recorder) | Source |
|---|---|---|---|
| Ultimate-II+, II+L | yes | yes | `u2p_riscv_lattice.vhd`, `u2p_riscv.vhd`, `u2p_nios2_solo.vhd` set both |
| 1541 Ultimate-II, dual-drive image | yes | yes | `ultimate_mb_700a.vhd`, `ultimate_riscv_700a.vhd`: `g_c2n_recorder => g_dual_drive`; built with `g_dual_drive=true` (`target/fpga/mb700dd`, `mb700gm`, `rv700dd`) |
| 1541 Ultimate-II, single-drive image | yes | **no** | same files; built with `g_dual_drive=false` (`target/fpga/mb700`, `rv700au`) |
| Ultimate 64 Elite | yes: a played `.tap` loaded | yes: a capture recorded the stimulus | measured 2026-11-30, n=2, on a work-in-progress firmware build; see below and "Evidence grade" |
| C64 Ultimate (reports `Ultimate 64-II` on a build without the `COMMODORE` define; see below) | yes: a played `.tap` loaded | yes: a capture recorded the stimulus | support check measured 2026-11-28, n=1, firmware 3.15a (core 1.50); capture and playback measured 2026-11-30, n=2, on a development firmware build, not on released firmware; see below and "Evidence grade" |
| other Ultimate 64 family products and firmware | unknown | unknown | gateware not in the firmware repository |

The single-drive and dual-drive 1541 Ultimate-II builds ship as separate
update images, so which one a cartridge runs depends on the image it was
flashed with.

**The Ultimate 64 family.** Its gateware is not in the firmware repository,
so the source cannot say which options it has. Measured 2026-11-28, n=1 per
device: `tape_require_supported` on a writable directory returned the product
title on an Ultimate 64 Elite and on an Ultimate 64-II (products as
`/v1/info` reports them; both firmware 3.15a, core 1.50). So the Tape task
menu there listed a capture item (`Capture save to TAP` or
`Finish Rec. to TAP`; which, and the full label list, were not recorded): the
recorder is offered on those two products at that firmware. Nothing was
chosen. On the Ultimate 64-II the Remote Menu opened on a "SID changed. Please
review settings" popup, which the driver answered with Ok before browsing, as
it does for that message. On the Ultimate 64 Elite a capture and a playback
have since run (2026-11-30, n=2; "Evidence grade" below says on what
firmware).

The device reported as Ultimate 64-II is a C64 Ultimate board. `/v1/info`
reports `Ultimate 64-II` on a build without the `COMMODORE` define (upstream
builds, including the one in the support check) and `C64 Ultimate` on the
`COMMODORE` build that official firmware is; an Ultimate 64 Elite II on a
build without that define reports `Ultimate 64-II` too. On that board a
capture and a playback have since run too (2026-11-30, n=2, on a development
build; "Evidence grade"). Those runs are attributed to the C64 Ultimate
board by the operator's account; by source that build reports
`Ultimate 64-II`; the product name the device reported was not recorded.

A device that offers neither part raises `TapeUnsupportedError`, which names
the product. Do not assume a product either way; run the check.

From the browser root an idle device and a product without tape hardware
look the same (no `Tape` category), so `tape_status` cannot tell them apart.
`tape_require_supported(host, directory)` can: inside a writable directory a
product with a recorder always lists a capture item. Call it first.

One case still looks like "unsupported" there: a directory the firmware does
not treat as writable (a write-protected card, a volume mounted read-only).
The capture items are then disabled and the menu lists no `Tape` category,
whatever FTP allows. Pass `tap_path=` with a `.tap` already on the device and
the TAP player is asked as well, since its menu items do not depend on
writability: a player without a capture item raises
`TapeCaptureNotOfferedError`, and neither raises `TapeUnsupportedError`.
`TapeCaptureNotOfferedError` has two possible causes that the menus cannot
tell apart: the directory is not writable to the firmware, or the build has a
player and no recorder (a single-drive 1541 Ultimate-II). Playback works in
both.

## Evidence grade

Device contact so far:

- The read-only support check above: one call per device on two products. It
  shows that the driver found the `Tape` category and a capture label it
  knows there.
- One run of `tape_capture_cancel` and of `uci_control_command` (2026-11-29,
  n=1, an Ultimate 64 Elite, firmware 3.15a, core 1.50, running a
  work-in-progress firmware build loaded into RAM; driven by a bench runner,
  not by the pytest module). `tape_capture_cancel` in a writable directory
  returned with the Tape items `Sample tape to TAP` and `Capture save to TAP`
  read, nothing recording and no file created. `uci_control_command` with
  `CTRL_CMD_IDENTIFY` returned status `00,OK` and data `CONTROL TARGET V1.1`;
  one other control-target command, sent with `allow_unlisted=True`, returned
  `00,OK` with empty data. The device answered afterwards.

- The live module `tests/test_tape_live.py` (gates `TAPE_LIVE=1`,
  `TAPE_LIVE_DIR`): two separate runs on an Ultimate 64 Elite, 2026-11-30,
  n=2, 5 passed each time (about 162 s each), no skips. Firmware: a
  work-in-progress build carrying the fix from
  GideonZ/1541ultimate#1167, loaded into RAM for the run; the device's
  installed firmware was restored afterwards. In both runs:
  - the capture was started and finished on one Remote Menu session, so on
    that build the session that sent the name's ENTER kept drawing; no
    handle went `stuck` and no session was lost;
  - the stimulus's 120-unit lead-in (about 40 s) was long enough for the
    capture to be running before the first pulse;
  - the played `.tap` loaded, so the TAP player is measured on that product;
  - the listing of the operator's `TAPE_LIVE_DIR` was identical before and
    after.

- The same module, from master unchanged, on a C64 Ultimate (the board of
  the Ultimate 64-II support check above): two separate runs, 2026-11-30,
  n=2, under the `DeviceLock`, 5 passed each time (about 145 s each), no
  skips. Firmware: the head of GideonZ/1541ultimate#1167 (the fix for
  #1166; merged to upstream master afterwards, on 2026-12-01, as `54140fc3d`,
  a squash merge with the same source tree, so the pull request's own head is
  not on upstream master), unmodified, loaded into
  RAM for the run, nothing flashed. It is a development build that carries
  the tape-capture fix, not released C64 Ultimate firmware. In both runs:
  - all five tests passed: the Tape menu is idle and readable; the capture
    and start-tape items exist under their source names; a capture
    cancelled at the name prompt records nothing; a capture records the
    stimulus's pulses; a known program loads from tape;
  - the module ran against the device's SD volume, and the listing of the
    operator's `TAPE_LIVE_DIR` was the same before and after both runs;
  - no hygiene refusal occurred and no capture handle went `stuck`;
  - the Remote Menu driver needed no change for that build.

Not run on either device: any released firmware (the C64 Ultimate's 1.1.0
included) and any firmware without #1167. Not run on the C64 Ultimate's USB
volume. The `stuck`, lost-session
and error-popup paths have not been exercised on a device; they rest on the
fake and on the source. The harness has also never been run against an
Ultimate-II+ or a 1541 Ultimate-II, so its REST transport,
`create_manager(backend="u64")`, the storage helpers and the lock's address
handling are unproven there.

The menu names and the recorder's behaviour are read from the 1541ultimate
source at upstream commit `cc4af99e5` (the tape files were not compared with
a release tag), except where upstream master `9709c50b2` is named. The
offline tests run against a fake built from that reading.
`tests/test_tape_vice_live.py` checks the TAP encoder and the stimulus
against a real KERNAL under VICE: 2 passed in 6.7 s, run alone on 2026-11-30
(macOS, x64sc, VICE 3.10), and it passed inside each full-suite run before
that.

For `tape_capture_cancel` (#594), the key that cancels the name prompt and
what the firmware does after it are read from 1541ultimate upstream master
`9709c50b2`; the offline tests (`tests/test_ultimate64_tape_cancel.py`) run
against a fake built from that reading. The one-session rule below, the
recorder's two popups and the telnet keepalive are read from the same
commit.

## The pieces

| What | Where |
|---|---|
| `tape_require_supported`, `tape_capture` (a `TapeCaptureSession`), `tape_play`, `tape_stop`, `tape_status`, `tape_load_and_verify` | `c64_test_harness.backends.ultimate64_tape` (package-root exports) |
| `tape_capture_cancel` (#594) | `c64_test_harness.backends.ultimate64_tape` (package-root exports) |
| `build_tap_from_prg`, `parse_tap`, `build_tap`, `decode_tap_blocks`, `tape_test_program` | `c64_test_harness.tape` (package-root exports) |
| `build_tape_pulse_stimulus`, `start_tape_stimulus`, `run_tape_stimulus`, `cassette_buffer_reserved` | `c64_test_harness.tape` (package-root exports) |
| `tape_capture_in_progress` | `c64_test_harness.backends.ultimate64_tape` (package-root export) |
| `tape_abandon_left_open`; `Ultimate64TapeMenu.finish_orphaned_capture` (a driver method) | `c64_test_harness.backends.ultimate64_tape` only: recovery calls, **not** package-root exports |

## Rules the helpers enforce

- **The `DeviceLock` first.** Every device-touching function checks that this
  process holds the device's lock before any FTP or telnet connection, reads
  included.
- **Never `/Temp`, never `/Flash`.** A capture target goes through the same
  path check as `storage_put_file` before any menu key. A capture grows with
  every pulse for as long as it runs, so use the `with` form (it finishes on
  the way out), keep it short, and use a volume with ample free space. Do not
  use a capture to fill a volume.
- **One session per capture.** The Remote Menu session that starts a capture
  stays open until that same session has finished it and a fresh connection
  has shown that recording ended. A session that is gone is reported
  (`TapeCaptureSessionLostError`), one the driver cannot drive further is
  left open and reported (`TapeCaptureSessionStuckError`), and no other
  session finishes for either. See "One session per capture" below.
- **Never overwrite.** The target name must be free (compared without case).
- **Menu items by name.** The driver reads the menu, finds the label, moves
  the highlight one key at a time and reads it back. It never counts cursor
  steps. The Tape menu's order is not fixed by the source (two subsystems add
  their items), which is one reason.
- **Unknown labels stop the call.** The recording / playing / paused state is
  read from the Tape menu's labels. A menu with any label outside the six in
  the table below raises `RemoteMenuUnexpectedScreenError`; it is never read
  as "idle".
- **A finish that stopped nothing says so.** If the finish finds no
  `Finish Rec. to TAP` to choose but the capture's file still has a zero
  length field, it raises `TapeCaptureNotStoppedError` instead of reporting a
  status: the recorder writes that field when it closes the file. Do not
  delete the file until `tape_status` reads "not recording". (An empty
  capture that something else already finished also has a zero field, so it
  raises too.)
- **The recorder's popups are read and answered on the capture's session.**
  After Finish the firmware shows `Tape capture stopped.` there and waits;
  the driver answers it with one `o`. `Error during tape capture.` is
  answered the same way and then raised as `TapeCaptureFailedError`, which
  carries the text. Any other popup, or any other unexpected screen, stops
  the call without a key.
- **One ENTER per change.** The ENTER that creates the capture file, starts
  the tape, or pauses/stops it is sent once and its effect read from a fresh
  connection. It is never resent. (Those fresh connections open the Tape menu
  and choose nothing, so they send the recorder no command.)
- **The cancel key goes only into the name prompt.** `tape_capture_cancel`
  sends one RUN/STOP (`$11`) after it has read an empty name prompt on the
  screen, reads the screen again, and never sends it twice. In the browser
  the same key is another command.

## The menu, as read from source

| Where | Item | Source |
|---|---|---|
| task menu (F5; F1 on the framed C64U layout) | `Tape` | `tape_recorder.cc:108`, `tape_controller.cc:76` |
| Tape, not recording | `Sample tape to TAP`, `Capture save to TAP` | `tape_recorder.cc:109-110` |
| Tape, recording | `Finish Rec. to TAP` | `tape_recorder.cc:111` |
| Tape, a tape playing | `Pause Tape Playback` | `tape_controller.cc:77` |
| Tape, a tape paused | `Resume Tape Playback`, `Stop Tape Playback` | `tape_controller.cc:78-79` |
| a `.tap` file's context menu | `Enter (index)`, `Run Tape`, `Write to Tape`, `Start Tape` | `filetype_tap.cc:153-159` |
| name prompt | `Give name for tap file..` (22 characters) | `tape_recorder.cc:335` (`:382` at upstream master `9709c50b2`) |
| name prompt, cancelled | RUN/STOP (`$11`): no file, no capture | `ui_elements.cc:438-440`, `tape_recorder.cc:382-383` (upstream master `9709c50b2`) |
| after Finish | popup `Tape capture stopped.` (Ok) | `tape_recorder.cc:75` |
| a capture error | popup `Error during tape capture.` (Ok), from the recorder's own task | `tape_recorder.cc:327` (upstream master `9709c50b2`) |

What follows from the source:

- **A capture goes to the directory the browser is in** when the task menu is
  opened, so the driver browses into the target directory first. The capture
  items are disabled where the path is not writable; the browser root is not,
  so from the root the `Tape` category appears only while something is
  recording or playing.
- **`Capture save to TAP` records the cassette write line**: rising edges,
  timed in phi2 ticks (the C64's 1 MHz clock), and it pulls the sense line
  itself while it records. The motor line is not consulted. `Sample tape to TAP` records the
  read line (a real datasette) and is not driven by the harness.
- **Stop is two steps.** `Stop Tape Playback` is offered only while the tape
  is paused, so `tape_stop` chooses Pause, then Stop.
- **`Start Tape` presses play and types nothing.** The C64 needs its own
  `LOAD`. `Run Tape` resets the machine and types it; the harness does not
  use it.
- **A tape stays loaded** until its last pulse has played or it is stopped.
  The KERNAL stops reading before the file's trailer, so "playing" in
  `tape_status` can stay true after the load has finished. It is not a
  completion signal; the helpers wait by time.

## Capturing

```python
from c64_test_harness import (
    DeviceLock, build_tape_pulse_stimulus, start_tape_stimulus,
    storage_delete_file, tape_capture, tape_require_supported,
)

with DeviceLock(host):
    tape_require_supported(host, "/USB1/captures")           # TapeUnsupportedError if none is offered
    stim = build_tape_pulse_stimulus(3000, tap_value=0x30,   # 3000 short pulses,
                                     lead_in_units=120)      # after about 40 s of waiting
    # The machine is at a BASIC prompt (reset it and wait for READY. first).
    run = start_tape_stimulus(target, stim)                  # the last RAM write
    with tape_capture(host, "/USB1/captures", "run1") as cap:   # -> /USB1/captures/run1.tap
        in_time = run.seconds_to_first_pulse()
        run.wait()                                           # a sleep; no read
    res = cap.result                                         # finished on the same session
    assert in_time > 0, "the capture started after the lead-in: make it longer"
    assert run.finished() and res.status == "ok", res        # the first read, after the Finish
    near = [p for p in res.tap.pulses() if abs(p - stim.period_cycles) <= 8]
    assert len(near) >= stim.pulses - 1
    storage_delete_file(host, res.path)
```

`tape_capture(host, directory, name)` returns a `TapeCaptureSession`. Entering
the `with` block starts the capture; leaving it finishes the capture on the
same Remote Menu session, also when the block raises (the block's exception
propagates; a failure to finish is logged and noted on it). `cap.start()` and
`cap.finish()` are the same two steps for code that cannot use `with`.
`dry_run=True` browses to the capture item, highlights it, sends no ENTER and
closes its session; `cap.started` is then `False`.

`cap.result` (also the return value of `cap.finish()`) is a
`TapeCaptureResult`: `path`, `size`, `status`, `declared_length` (the TAP
header's length field), `data_length`, the popup the firmware showed, and the
parsed file. Statuses: `ok`, `empty` (no pulses), `length-mismatch` (the
header's length field disagrees with the file), `bad-header`, `missing`,
`unread`. With `read_file=False` the header is not read, so the still-open
check does not run: `unread` does not show that the file is closed.

A capture name is 1 to 18 letters, digits, `_` or `-`; the firmware adds
`.tap`. Nothing is typed unless an empty name prompt opened, and a popup that
appears over the prompt stops the call before the next key. The directory must exist (`storage_mkdir`).

### One session per capture

Upstream issue [GideonZ/1541ultimate#1166](https://github.com/GideonZ/1541ultimate/issues/1166)
(closed; fix: PR [#1167](https://github.com/GideonZ/1541ultimate/pull/1167),
merged to upstream master on 2026-12-01 as `54140fc3d`) reports, for upstream
master `9709c50b2`:

- the recorder stores the user interface of the last tape command that had
  one and never clears it (`tape_recorder.cc:60-62`);
- a Remote Menu session deletes its user interface when the session ends
  (`socket_gui.cc:205`);
- a Finish sent over the UCI (`CTRL_CMD_FINISH_CAPTURE`, the firmware's name
  for control-target command `$03`; the harness has no constant for it) has no user interface
  of its own, so it uses the stored one; and the recorder's task uses the
  same pointer for the `Error during tape capture.` popup
  (`tape_recorder.cc:324-327`), which a FIFO overflow, a failed write or a
  medium that has gone also reach;
- the sequence was not run on hardware without the fix, so what the call on
  freed memory does on a device is not known.

So a capture that is started in one session and finished in another runs,
in between, with the recorder holding a deleted object. `TapeCaptureSession`
therefore keeps the starting session open, finishes on it, closes it only
once nothing records behind it, and the tape helpers send no UCI command at
all.

**The session while it waits** (source-read at `9709c50b2`; other firmware
not read, nothing measured): the firmware has no idle timeout for a Remote
Menu session (`UserInterface::run_remote` runs for as long as the socket
exists). It arms TCP keepalive on the socket: a probe after 20 s of silence,
then every 5 s, and the session is dropped after three unanswered probes
(`socket_keepalive.h`), that is after about 35 s without the peer. The host's
TCP stack answers those probes by itself; the driver sends nothing while it
waits, because every byte on that connection is a key to the menu. So the
session lasts for as long as the process and the network do. The firmware
allows four telnet sessions at a time (`TELNET_MAX_SESSIONS`, `socket_gui.cc`);
the capture holds one of them.
`cap.session_open()` reads the socket without sending and is `False` once the
device has closed it.

**Inside the `with` block**

- Keep the `DeviceLock` held. The start and the finish check it before
  anything is sent. A finish without it raises `RemoteMenuLockError`, sends
  nothing and keeps the session open, so the capture can still be finished:
  take the lock again and call `cap.finish()`.
- Make no REST memory read or write on an Ultimate (next section and
  "No memory reads during cassette I/O"). The handle itself makes no REST
  request: telnet while it records, FTP for the file after the Finish.
- Other harness calls are fine: REST calls that touch no C64 memory, and
  Remote Menu calls such as `tape_status`, which open a session of their own
  and choose nothing, so they send the recorder no command and do not replace
  the session it holds (source-read).

**When the session is closed.** The handle closes it only once nothing
records behind it: after its own Tape menu offered no Finish, or after a
fresh connection showed that recording ended (and, at a start the firmware
answered with a popup, after a fresh connection showed no capture). A session
that is already gone is closed too. **While the recorder's
`Error during tape capture.` popup is on the session, the handle does not
close it at all**, whatever a fresh connection shows: that popup is not the
session's own command's (see below). `cap.abandon()` is the one call that
closes a connected session over a capture that may still be recording, or
under that popup. A session no handle owns (a start or a
`tape_capture_cancel` that stopped before the name's ENTER, an orphan finish)
that has that popup on it gets one `o`, as a finish gives it, and is closed
only if the popup is then gone; if it stays, the session is left open, the
log says so, and
`c64_test_harness.backends.ultimate64_tape.tape_abandon_left_open(host)` (not
a package-root export) is its explicit close. While
a capture is recording or stuck the process itself holds the handle
(`tape_capture_in_progress(host)` returns it, under any spelling or listed
alias of the device, as the `DeviceLock` keys it), so a handle the caller
dropped does not close its connection by being collected; the process ending
does. While one is held, a second capture on that device is refused before
any connection. A forked child holds none.

**If the start does not complete** after the name's ENTER (the confirmation
fails, the lock goes, a `KeyboardInterrupt`), the starting session is asked
once to finish whatever it started, and the exception that propagates says
what happened. If it could not (no lock, a stuck session), the session stays
open and `tape_capture_in_progress(host)` is the way back to it, also when
`with` never bound the handle.

**If the session is gone** (the device closed it, or a key could not be
sent), `cap.finish()` raises `TapeCaptureSessionLostError` and the block's
exit raises it too. State `lost`.

**If the session is connected but shows something the driver does not act
on** (a popup it does not know, no browser, no task menu after the task key,
a Tape menu with an unknown label), `cap.finish()` raises
`TapeCaptureSessionStuckError`. Nothing is resent, **the session is left
open**, and `finish()` will not drive it again. State `stuck`. While the
session is open the recorder still holds a live user interface, so this is
not the state the issue describes; it becomes that state when the process
ends or `cap.abandon()` is called.

**If something fails after the Finish ENTER** (a popup that stays, the
`DeviceLock` lost before the fresh-connection check), the ENTER is never sent
a second time, and a fresh connection decides what happens to the session:

- it shows nothing recording: the capture is over, the session is closed, and
  the failure is raised (`enter_sent` true). `cap.finish()` then reports the
  file. What the session had read before the failure is kept: if it had read
  the recorder's error popup, `cap.finish()` raises `TapeCaptureFailedError`,
  never a result that reads `ok`.
- it still shows a capture, or it cannot be asked (no lock, no connection):
  `TapeCaptureSessionStuckError` with `enter_sent` true (a Finish that simply
  did not take raises `RemoteMenuVerifyError`), session left open, state
  `stuck`. A later `cap.finish()` asks a fresh connection again and, once it
  shows nothing recording, closes the session and reports the file. It does
  not send Finish again.

The exception is the recorder's error popup. If `Error during tape capture.`
is still on the session (the one `o` did not make it go away, or it arrived
after everything else had gone well), the session is left open and `stuck`
even though nothing records: `TapeCaptureSessionStuckError` with
`capture_error` set, and from then on `cap.finish()` raises
`TapeCaptureFailedError` with `session_open` true and the file in `.result`.
Why: by the source (upstream master `9709c50b2`) that popup is shown by the
recorder's own task on the session's user interface
(`tape_recorder.cc:322-329`), and closing the session deletes that user
interface (`socket_gui.cc:205`); #1167 lists popups from the recorder's task
on a telnet session, which can outlive that session, among what it does not
cover. What closing under it does on a device is not known, so the harness
does not do it; `cap.abandon()` does, on the caller's word.

A lock that is missing when `finish()` is called is the only case reported as
"nothing sent" (`RemoteMenuLockError`).

**A stuck session can keep the recorder's other commands out** (read from
source at upstream master `9709c50b2`, not measured). A recorder command runs
under the recorder's own lock (`subsys.cc:19-25`: a command that does not get
the lock within its wait is not executed, and only the firmware's console
says so), and the popups the recorder shows from inside a command (the
file-error popups of a capture start, `tape_recorder.cc:393` and `:398`;
`Tape capture stopped.`, `:75`) are shown with that lock held. So while a
session is left open on one of those popups, a Finish from the device's own
menu, a Finish from another session and a new capture can all be silently
not executed. That is why the handle closes a session that sits on one of
those popups, which are its own command's, as soon as a fresh connection
shows nothing recording. `Error during tape capture.` is not one of them: the
recorder's task shows it outside any command (`tape_recorder.cc:322-329`), so
by the source it does not hold that lock, and the session under it is left
open. Both bear on the choices below.

**A session left under the error popup parks the recorder's own task** (read
from source at upstream master `9709c50b2`, not measured). The popup is shown
from inside the recorder task's loop and blocks until it is answered or the
session goes (`userinterface.cc:766-770`), and that same loop is the only
place that writes captured blocks to the file and notices an overflow
(`tape_recorder.cc:344-363`). A capture started while it waits would
therefore not be written correctly. So while this process has a session open
under that popup, whether a stuck handle holds it or nobody does, it refuses
`tape_capture(...)`, `tape_capture_cancel` and `finish_orphaned_capture()`
on that device, under any spelling or alias, before any connection. A handle
stuck under the error popup keeps new captures on that device refused for
the life of the process, unless `cap.abandon()` is called; for a session
nobody owns the call is
`c64_test_harness.backends.ultimate64_tape.tape_abandon_left_open(host)`. Answering the popup
at the device lets the recorder go on, but the process keeps refusing until
one of those calls or its end. Another process is not told any of this.

In both cases the capture was not shown finished and may still be recording;
`tape_status(host)` says. The handle does **not** finish it from a new
session by itself, because that would hide what happened from the caller,
who is the one who can stop the C64 writing pulses first. Choose one:

- stop the C64 writing pulses, then finish the capture at the device's own
  menu. With a stuck session that is still open this keeps the recorder's
  user interface live while you do it, but if that session sits on one of the
  recorder's popups the Finish may be silently not executed (see above): then
  `cap.abandon()` first.
- call `Ultimate64TapeMenu(host).finish_orphaned_capture()` (a method of the
  driver class, not a package-root function). By the source a
  Finish chosen in a Remote Menu session carries that session's user
  interface and the recorder stores it before the Finish branch uses it
  (`tape_recorder.cc:60-63`), so that Finish shows its popup on a live
  session. It refuses while this process still holds the capture's own
  session, so a stuck capture must be abandoned first. Not run on a device.
- power-cycle the device. Nothing else clears what the recorder holds;
  `reboot()` restarts the C64, not the firmware.
- run firmware that carries #1167.

**What stays on firmware without #1167, whatever the harness does**

- A session that drops in the middle of a capture, for a reason outside the
  harness (the process is killed, the network is away for longer than the
  keepalive allows), leaves the recorder recording with a deleted user
  interface. The harness can report this and cannot prevent it.
- A process that ends while a capture is still recording or stuck ends the
  session with it. That includes a capture the handle could not finish (no
  lock, a stuck session) and nobody finished at the device before the exit.
- A session left open on a popup that a recorder command shows can keep
  every other recorder command out until it is closed (source-read, not
  measured; see "A stuck session can keep the recorder's other commands
  out"). The handle leaves a session open only while a capture still shows,
  cannot be asked about, or the recorder's error popup is on it; then the
  choice between an open session and a closed one is the caller's
  (`cap.abandon()`).
- A session that sits under the recorder's `Error during tape capture.` popup
  when it ends (the process exits, the device drops it, `cap.abandon()`) is
  the case #1167 says it does not cover. The harness never ends it by itself.
- After every capture and every cancelled capture the stored pointer remains,
  because every session ends eventually. By the issue, the uses are a UCI
  Finish and the capture-error popup; nothing in the tape helpers sends the
  first, and no capture runs to reach the second. Do not send the firmware's
  finish command (control-target command `$03`) with `uci_control_command`
  after a capture or a cancel made over the Remote Menu.
- A capture error while the session is open is shown on that session by the
  recorder's own task, while the session's own task runs the browser on the
  same screen and keyboard. Whether that is safe is not established: #1166
  does not say, and #1167 lists popups from the recorder's task on a telnet
  session, which can outlive that session, among what it does not cover. The
  driver answers the popup with one `o` before any other key and raises
  `TapeCaptureFailedError`; if the popup is still there after that one key it
  stops (which task read the key is not known) and leaves the session open
  under it.

### The stimulus

`build_tape_pulse_stimulus(pulses, tap_value=0x30)` returns a small program
that writes `pulses` pulses on the cassette write line (`$01` bit 3), each
period exactly `tap_value * 8` CPU cycles. The recorder times rising edges in
phi2 ticks, so **with the CPU at 1 MHz** it stores `tap_value` for each of the
`pulses - 1` intervals between them, plus one interval before the first edge
and one when it is stopped. At any other CPU speed a CPU cycle is not a phi2
tick and the stored values differ. The routine sets `SEI`, turns sprites off and blanks the
screen so the VIC steals no cycles, drives the line low before the first
pulse, and puts `$D011`, `$D015` and `$01` back (if bit 3 was set on entry,
which is not the KERNAL's default, putting it back is one more rising edge).
It does not touch the motor or sense lines, and it keeps its counters inside
itself: no zero page besides `$01`, nothing in the cassette buffer.

`lead_in_units=N` makes the routine wait first, with interrupts off, for N
units of 328716 CPU cycles (about a third of a second each at 1 MHz;
`stim.lead_in_seconds()` is exact). That is what lets an Ultimate capture hold
the pulses without a memory write inside it:

- `start_tape_stimulus(target, stim)` writes the program with
  `run_prg_via_sys` (a typed `SYS`, no `jsr()` trampoline) and returns a
  `TapeStimulusRun` without waiting. Call it **before** the capture starts,
  with the machine already at a BASIC prompt: `reset=True` works, but the
  boot wait then counts against the lead-in in `seconds_to_first_pulse()`.
- `run.seconds_to_first_pulse()` is a lower bound on the time left before the
  first pulse. Read it once the capture is running: zero or less means the
  capture was not shown to be in time, so lengthen the lead-in. How long a
  capture start takes is not timed; 120 units (about 40 s) were enough in
  both live runs on an Ultimate 64 Elite and in both on a C64 Ultimate
  (2026-11-30, n=2 each).
- `run.wait()` sleeps until the routine has returned and reads nothing.
- `run.finished()` reads the done marker. It refuses (`RuntimeError`) before
  the routine can have returned; call it after the capture is finished.

`run_tape_stimulus(target, stim)` does the write, the sleep and the read in
one call. It suits VICE, or a recorder outside the harness; on an Ultimate it
cannot be used inside `tape_capture`, because its memory writes would then
fall inside the capture.

A KERNAL `SAVE` to device 1 also produces a recording (the recorder holds the
sense line, so the KERNAL sees the keys as pressed). Its pulses are the
KERNAL's own; decode the capture with `decode_tap_blocks`. If you go that way,
see the cassette buffer section below.

## Cancelling a capture at the name prompt

`tape_capture_cancel(host, directory)` walks the capture path without
recording anything: it browses into *directory*, chooses Tape >
`Capture save to TAP` by name, reads the empty name prompt on the screen,
cancels it with one RUN/STOP, sees the prompt gone and closes the session.
Then a fresh connection must show no capture running and the directory must
hold no name it did not hold before; otherwise it raises
`TapeCancelVerifyError` (`.status`, `.new_files`) and stops or deletes
nothing. Nothing is typed into the prompt. The directory rules are those of a
capture: not `/Temp`, not `/Flash`, and it must exist.

```python
from c64_test_harness import DeviceLock, tape_capture_cancel

with DeviceLock(host):
    res = tape_capture_cancel(host, "/USB1/captures")   # TapeCancelResult
    assert not res.status.recording
```

The same check runs when the menu step itself fails after its session was
opened (no prompt appeared, a popup opened instead, the prompt stayed after
the key): the capture item may have been entered by then. If the check finds
a capture or a new name, `TapeCancelVerifyError` is raised from the step's
error; if it finds nothing, the step's error is raised unchanged.

By source, RUN/STOP ends the prompt without a result
(`UIStringEdit::poll`, `ui_elements.cc:438-440`), and the recorder opens a
file only for a positive result with a name (`TapeRecorder::request_file`,
`tape_recorder.cc:382-383`; upstream master `9709c50b2`), so it creates
nothing and starts nothing. The device runs are under "Evidence grade".

Choosing the capture item is a tape command, so the recorder stores this
call's session before the prompt opens, and the session is closed when the
call returns (GideonZ/1541ultimate#1166). Nothing records, so nothing uses
the stored pointer by itself. On firmware without #1167, do not follow a
cancel with the UCI finish command (the firmware's control-target command
`$03`): that sequence is the issue's reproduction.

## Playing a tape and proving it

```python
from c64_test_harness import (
    build_tap_from_prg, storage_put_file, tape_load_and_verify, tape_test_program,
)

prg = tape_test_program()                       # a valid BASIC program at $0801
storage_put_file(host, "/USB1/captures/known.tap", build_tap_from_prg(prg))
res = tape_load_and_verify(target.transport, host, "/USB1/captures/known.tap", prg)
assert res.loaded, res.check
```

`tape_load_and_verify` first checks, with a dry run, that the device offers
`Start Tape` for the file, and refuses a negative or non-finite `found_pause`
or `margin` (either would end the wait early). Then it zeroes the load area
and `$AE/$AF`, types `LOAD`, starts the tape, sleeps for the tape's playing time plus an allowance, stops
the tape, and then calls `prg.verify_load`. `loaded` needs the end pointer at
the program's end, every byte equal, and no tape error bit in ST (`$3C`).
For a tape the KERNAL sets the end pointer from the tape header before it
reads the data, so the pointer alone proves less than it does for a disk
load; the zeroed area is what makes the byte compare meaningful.

Use a real BASIC program for a load at `$0801` (`tape_test_program`): a plain
`LOAD` relinks the line pointers afterwards and would rewrite arbitrary bytes.

`tape_play` / `tape_stop` are the two halves if you want to drive the C64
side yourself.

## No memory reads during cassette I/O (#573)

On an Ultimate a REST memory or screen read stops the 6510 while the rest of
the machine runs on (#573). For IEC that is measured. For tape it is reasoned
from the same mechanism and not measured: the KERNAL times tape pulses with a
CIA timer, and the recorder times the write line in phi2 ticks, which run on
while the CPU is stopped, so a stop stretches the pulse being read or written.

So: between typing `LOAD` (or starting the stimulus) and the end of the wait,
do not call `read_memory`, `read_bytes`, `wait_for_text`, `wait_for_memory`,
`watch_progress` or anything else that reads. Wait a computed time, then read.
`tape_load_and_verify`, `run_tape_stimulus` and `TapeStimulusRun` do this. The
Remote Menu calls are telnet and read no C64 memory. These sites carry the
`#573` tag and belong to that issue's retirement list.

A REST memory **write** stops the 6510 in the same way. For a capture that
means: write and start the C64's program before `tape_capture` is entered
(`start_tape_stimulus` with a lead-in), and read its result after the block.
What runs between a capture's start and its Finish, in the helpers:

| Call | Transport |
|---|---|
| `TapeCaptureSession.start`: the confirmation that the capture runs | telnet, fresh sessions |
| `TapeStimulusRun.seconds_to_first_pulse`, `.wait` | none (a clock, a sleep) |
| `TapeCaptureSession.session_open` | a read of the capture's telnet socket |
| `TapeCaptureSession.finish`: Finish and its popup | telnet, the capture's session |

After the Finish: a fresh telnet session confirms that recording ended, the
capture's session is closed, then FTP lists the directory and reads the file.

For a load, the window is the KERNAL's cassette I/O, not the tape's playing
time. Between `Start Tape` and the end of its computed wait,
`tape_load_and_verify` makes telnet calls and sleeps; its two clearing writes
and the typed `LOAD` come before the tape starts, and `verify_load` reads
after the wait. With the default `stop_after=True` the tape has been stopped
by then. With `stop_after=False` it may still be playing its trailer while
`verify_load` reads: the load itself is over, the tape is not.

## The cassette buffer and `MemoryPolicy`

KERNAL tape I/O keeps its header in `$033C-$03FB`. Harness scratch lives
there too: the liveness probe (`$0334-$03B3`), the U64 `jsr()` trampoline
(`$0360`), the VICE REU park (`$03C0`). During a tape `LOAD` or `SAVE`:

- Do not call `jsr()` / `run_subroutine` on a U64, `liveness_probe`,
  `assert_healthy`, `probe_u64(check_write=True)` or the REU extract.
- Start programs with `run_prg_via_sys` (a typed `SYS`).

`cassette_buffer_reserved(transport)` enforces what it can: inside the block
the transport's `MemoryPolicy` has `$033C-$03FB` reserved, so a
`transport.write_memory` into it raises `MemoryPolicyError` before anything
is sent. The previous policy comes back on exit. `tape_load_and_verify` uses
it. It only adds a reserved region; nothing is allowed that was refused
before, and the tape helpers never pass `override=`. If your policy refuses
the helper's own writes (the cleared load area, `$AE/$AF`, which is a `HARNESS_SCRATCH` entry), the call stops
before `LOAD` is typed. Declare that area safe or clear it yourself.

It cannot stop a write that bypasses the transport: `liveness_probe` and
`probe_u64(check_write=True)` use the raw REST client.

The pulse stimulus does not use the cassette buffer at all.

## Not covered

- The capture write-error path is handled (`TapeCaptureFailedError`) but has not been exercised on a device; #584's optional item 4 for it was closed unpursued.
- `Sample tape to TAP`, `Run Tape`, `Write to Tape`, Pause/Resume as a pair,
  and `.idx` index entries are not driven.
- Motor and sense handling on the C64 side is left to the caller's program.
