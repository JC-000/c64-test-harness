# Firmware flashing and the Telnet Remote Menu

Five harness APIs can change what an Ultimate device keeps across a
power cycle. All are reached from the package root, need the caller
to hold the device's `DeviceLock` for the whole call, and cost zero
`/Temp` attachments on any firmware.

| API | Module | What it writes |
|---|---|---|
| `Ultimate64RemoteMenu` (#543) | `backends/ultimate64_remote_menu.py` | Its reads write nothing. Its WiFi Disable/Enable writes the WiFi config store to flash on the U64E. `run_update` starts the firmware updater. `run_task`'s printer Turn On/Off changes the IEC printer setting in RAM and marks the store for a flash save (#566). |
| `Ultimate64RemoteMenu.flash_esp` (#575) | `backends/ultimate64_remote_menu.py`, CLI `tools/flash_esp.py` | The ESP32 WiFi module's own flash, from a `.esp` image you supply. U64E only. |
| `flash_firmware` (#561) | `backends/ultimate64_firmware_flash.py` | The firmware, from an update image you supply, and optionally ROMs in `/Flash/roms`. |
| `save_config_item_to_flash` (#559) | `backends/ultimate64_flash.py` | One config key, and only when it is the only RAM-vs-flash difference. Contract in the c64-test skill's `REFERENCE.md`. |
| `save_time_zone_to_flash` (#631) | `backends/ultimate64_time.py` | `Network Settings > TimeZone` only, via a caller-supplied restart-from-flash before and after. Contract in the module docstring. |

The API contract (every parameter and error) is in
`.claude/skills/c64-test/REFERENCE.md`. The short worked patterns are in
`.claude/skills/c64-test/PATTERNS.md` § "Firmware flash and the Remote
Menu". This page explains how the pieces fit and what has been measured.
The bench scripts that load firmware into RAM or over JTAG, or power-cycle
through a switched outlet, are further down
(§ "Bench scripts: RAM-run, JTAG load, Blaster reload, outlet power cycle").

## The Telnet Remote Menu (`Ultimate64RemoteMenu`)

The firmware serves its file browser over telnet on port 23 (the "Telnet
Remote Menu" service in Network Settings; on by default on 3.x and on the
bench images, off by default on the official C64U 1.1.0). The harness has
its own small telnet client and VT100 screen model: Python 3.13 removed
`telnetlib`, and the harness has no runtime dependencies.

```python
from c64_test_harness import DeviceLock, Ultimate64RemoteMenu

lock = DeviceLock(host)
lock.acquire_or_raise(timeout=120)
try:
    menu = Ultimate64RemoteMenu(host)
    rows = menu.read_screen()        # the root screen as 24 text rows
    wifi = menu.wifi_status()        # WifiStatus(state, ident, ip, mac, detail, row)
    labels = menu.context_actions("/SD/updates/update.ue2")
finally:
    lock.release()
```

Each call opens its own connections and closes them before it returns.

| Call | Sends | Notes |
|---|---|---|
| `read_screen()` | No key (only `o` for a dismissable popup) | The root screen of a fresh session. |
| `wifi_status()` | Same | `state` is one of `link-up`, `link-down`, `disabled`, `scanning`, `busy`, `firmware?`, `no-module`, `unknown`. `ident` (the module's IDENT) is shown only while WiFi is Disabled. |
| `context_actions(path)` | Cursor keys, and the ENTER that opens the menu | Opens the entry's context menu and chooses nothing. |
| `set_wifi_enabled(enabled, *, dry_run=False, verify_timeout=15.0)` | One state-changing ENTER (none on a dry run) | Returns `WifiChangeResult`. |
| `run_update(path, *, dry_run=False, confirm_device_powers_off=False, verify_timeout=60.0)` | One state-changing ENTER (none on a dry run) | Returns `RunUpdateResult`. |
| `task_categories()`, `task_items(category)` | F5 (F1 on the framed layout), cursor keys | Read the task menu and a category's submenu; choose nothing. |
| `run_task(category, item, *, dry_run=False, settle_timeout=10.0, verify_timeout=15.0)` | F5/F1, cursor keys, one state-changing ENTER (none on a dry run) | Returns `TaskRunResult`. Only categories in `TASK_CATEGORIES` (Printer) are opened. |
| `power_cycle_via_menu(client, *, menu=None, timeout=180.0, outage_timeout=30.0, poll_interval=0.5, sleep=..., clock=..., dry_run=False)` | F5/F1, cursor keys, one ENTER on "Power Cycle" only (none on a dry run) | A function, not a method. Returns `PowerCycleResult`. See [Power cycle](#power-cycle-639). |

### What the driver will and will not send

- **The lock comes first, on every connection**, reads and verification
  probes included: a telnet session is a UI session on a shared device.
  Without the lock it raises `RemoteMenuLockError` and sends nothing.
- **It never answers telnet negotiation.** The server's `IAC` options are
  parsed and discarded. On the C64U's riscv32 target `char` is unsigned,
  so the firmware's `IAC` skip in `SocketStream::get_char` never matches
  (source read), and a reply such as `IAC DO ECHO` would reach the menu as
  three keys; the last, `$01`, is Ctrl-A, "select all". On 2026-11-09 the
  C64U drew its root screen with zero bytes sent by the client (n=3).
- **Only allow-listed keys**: the cursor keys, PageUp/PageDown
  (`ESC[5~`/`ESC[6~`), ENTER as a bare CR, `o` for an `Ok` popup, and one
  F-key, only to open the task menu from the browser. F-keys mean different
  things per build: the task menu is F5 on the Ultimate line and F1 on the
  framed COMMODORE layout of official 1.1.0, where F5 is PageDown (source
  read), so the driver picks the key from the layout. Never LF (Ctrl-J swaps
  the joysticks), never `ESC[2~` (Insert deletes the selection), and never a
  letter in the browser (the official C64U defaults to WASD navigation).
  A menu is closed by closing the session, never with a key.
- **The highlight is read, not assumed.** The driver learns the selection
  colour on each session's root screen, moves one key at a time and reads
  the highlight back after every key. A key with no visible effect raises
  `RemoteMenuNavigationError`; nothing is resent.
- **A state-changing ENTER is sent exactly once.** It is never resent, and
  its effect is read on a fresh connection.
- **Modal popups stop the call**, with one exception: the `Ok`-only popup
  "SID changed. Please review settings" (`DISMISSABLE_MESSAGES`), which a
  fresh session can open on. The driver answers it with one `o`, logs it at
  WARNING and records it in `dismissed_messages`. ENTER is never used on a
  popup, because it picks the active button, which on a Yes/No popup is
  Yes. A popup that a task action draws after its ENTER does not raise:
  `run_task` returns it in `TaskRunResult.popup` (lines joined with `\n`)
  and `popup_buttons`, with `closed=False`, and leaves it unanswered.
  Closing the session ends the firmware's popup loop
  (`UserInterface::popup` runs while `host->exists()`, 700c7f2fa). On
  builds before 1f3212c8b, the C64U's 1.1.0 among them, it ends
  through the closed socket instead: `SocketStream::get_char` returns -2,
  `Keyboard_VT100::getch` passes it through and the popup's `poll` returns
  -1, which ends its `do ... while (!ret)` loop. An
  example is Flush/Eject when the page is still rendering after the
  printer's 20 s wait: "The page is still printing.\nIt is saved when it
  is done.", with `Ok` (`iec_printer.cc:345`, 700c7f2fa; seen on the U64E,
  3.15a, 2026-11-13). The page is saved all the same. To get that popup
  rather than the progress box, pass `settle_timeout` above 20 s.
- **A new session can take queued device messages**, even a read-only
  call: the firmware queues messages device-wide (up to four), and the next
  session to poll shows one per poll. When each is dismissable the session
  answers it and the next can follow, up to four; a verification probe
  never answers one, so it shows at most one. So a call can consume
  messages meant for someone at the device. Each result's `messages` lists
  what that call's sessions showed.
- **No REST or FTP request**, so zero `/Temp` cost.

A **dry run** still connects, navigates and opens the context menu, then
stops with the action highlighted and closes the session without the
ENTER. That proves the path exists and the action is offered. Those keys
move only the connection's own UI state, which the firmware discards on
close; the one device-wide effect a dry run can have is consuming queued
messages.

### Power cycle (#639)

`power_cycle_via_menu(client)` restarts the device with its own task-menu
"Power Cycle" item. It is a real restart, which `reboot()` is not: the
device reloads flash into RAM, so every unsaved config change is lost,
`/Temp` is emptied, a C64 Ultimate's "Ultimate DMA Service" is read from
flash again, and whatever was running ends. Nothing is written to flash.

- **Which devices.** The item exists on `U64 == 2` builds only (C64 Ultimate
  and Ultimate 64 Elite II, by source); the U64 Elite has none. The category
  is "C64 Machine" at v3.15a and "Power & Reset" at 1.1.0 (source-read) and on
  official 1.2.1 (#639). Only those two exact (category, item) pairs
  (`POWER_CYCLE_ITEMS`) are pressed; the same categories hold "Power OFF", so
  `run_task` still refuses them.
- **Refusals before the ENTER.** No `DeviceLock` (`RemoteMenuLockError`,
  nothing contacted); no `unique_id` (`PowerCycleIdentityError`); no such item
  (`PowerCycleItemNotFoundError`); a highlight that cannot be read, or that
  reads anything but Power Cycle at the last look
  (`PowerCycleHighlightError`). On official 1.2.1 a bench telnet driver could
  not read the highlight back below Power OFF (#639); if this driver cannot
  either, it refuses and the device is not restarted. `dry_run=True` runs
  everything up to and including that last read-back, sends no ENTER and
  closes the session, so it answers the question without pressing anything.
- **After the one ENTER.** REST must stop answering (two polls in a row,
  within `outage_timeout`, else `PowerCycleNotProvenError`), answer again
  within `timeout` (else `PowerCycleNoReturnError`), and report the same
  `unique_id` (else `PowerCycleIdentityError`; discard the client then, because a
  later upload through it goes to whatever device answers at that address).
  HTTP 401 or 403 after the
  outage stops at once with `PowerCycleAuthError`: flash may hold a different
  Network Password. All have `enter_sent=True`; do not simply repeat the call.
  After `PowerCycleNotProvenError` the device may still have restarted unseen,
  so read its RAM config again.
- **What is proven.** A REST outage and the same id, not the power cycle
  itself. A config value set in RAM and read back changed is the stronger
  proof.
- **The client afterwards.** The restart can boot other firmware (a volatile
  image gives way to the flashed one), so the helper re-grades the client it
  was given and clears its cached lists and `/Temp` accounting; after a
  failure once the ENTER may have gone, the client is treated as leak-prone
  until a probe answers, and `close()` and the lock release sweep `/Temp` only
  if a probe first finds the same `unique_id` there on a grade that still needs
  it. Otherwise they skip the sweep: with a WARNING if nothing answers or
  another device does, and with only the INFO grading line if the same device
  answers on a grade that no longer needs it. Build new objects for every other
  client of the device.

REST answering again does not mean every other service is up. This driver's
own telnet navigation of the item has passed a dry run and one real power
cycle on a C64 Ultimate on a 3.15a development build ("C64 Machine" layout,
REST outage 12.0 s, n=1). On the official 1.2.1 "Power & Reset" layout the
dry run has passed on a C64 Ultimate (2027-01-02, n=1, this repo's live test
at 80ceee7); a real power cycle on that layout is untested.

### WiFi Disable and Enable

`set_wifi_enabled` reads the WiFi row first and does nothing if it is
already where you asked (for Enable, any state but `disabled`,
`no-module` and `unknown`). Otherwise it refuses, without a key, unless
the row's menu offers the action: Disable from `link-up`, `link-down` or
`no-module`, Enable from `disabled`. It also refuses Disable when the
session is connected through the WiFi address itself. Verification polls
fresh connections until the row moves or `verify_timeout` passes (`RemoteMenuVerifyError`, `enter_sent=True`).

What the action changes depends on the product (source read):

- **U64E** (and the rest of the Ultimate line): it sets `WiFi Enabled` and,
  when the value changes, **writes the WiFi config store to flash**. The
  choice survives a power cycle.
- **C64U**: it switches the radio off or on, with no config write.

Enable verifies only that the row left `disabled`, not that WiFi rejoined.
On 2026-11-09 both devices read `link-down` right after Enable (3 cycles
each) and reached `link-up` later, so wait for Link Up if you need the
WiFi address back. `flash_firmware`'s WiFi step does that.

### Reading the WiFi module IDENT (`read_wifi_ident`)

`read_wifi_ident(host, *, link_timeout_s=90.0, poll_interval_s=5.0) ->
WifiIdentReading(ident, before, after, toggled)` (package root) reads the
module IDENT (e.g. `ESP32 WiFi Bridge V1.494`) outside a flash, on the U64E
and the C64U alike. The firmware shows the IDENT only while WiFi is
Disabled, so the function always leaves WiFi as it found it:

- A row already `disabled` is read and left alone (`toggled=False`).
- A `link-up` or `link-down` row is Disabled, read, Enabled again, and then
  polled until it is back where it was (`toggled=True`): a row found
  `link-up` must read Link Up again; a row found `link-down` counts as
  restored at Link Down or Link Up, so a module with no access point to
  join is not a failure. The Enable is also sent when the Disable or the
  read fails, unless the failure says the Disable's ENTER was never sent.
- Any other state (`scanning`, `busy`, `firmware?`, `no-module`, `unknown`)
  raises `WifiIdentUnreadableError` with nothing sent.
- Not back within `link_timeout_s`: `WifiLinkTimeoutError`; its `reading`
  holds the IDENT and the last row. WiFi has been enabled again.
- A `KeyboardInterrupt` during the re-Enable itself can leave WiFi
  Disabled. That cannot be avoided; check WiFi after an interrupted call.

It needs the `DeviceLock` (`RemoteMenuLockError` otherwise, before any
connection). It costs zero `/Temp`. **On the U64E each Disable and Enable writes
the WiFi config store to flash**, as above. `flash_firmware`'s `wifi_ident`
step runs the same code, but always waits for Link Up.

### Run Update

`run_update` refuses a real run unless `confirm_device_powers_off=True`,
because every updater ends by switching the machine off
(`Ultimate64UnsafeOperationError` otherwise; a dry run needs no
confirmation). After the one ENTER it watches the committing session for a
popup (`UpdateImageRejectedError`, nothing flashed) and polls fresh
connections. Two in a row with no answer mean the application has stopped:
`started=True`. That is **not** proof that the flash worked. The first
probe waits `RemoteMenuTiming.first_probe_delay` (5 s), and polling goes on
until `verify_timeout`, then `RemoteMenuVerifyError`.

**The updater's prompts are not visible over telnet.** The application
jumps to an updater that runs with no network stack and draws on the C64
screen. Someone at the keyboard answers the prompts (`prompts_visible` is
always `False`).

**The firmware does not check a `.u64` or `.ue2` image.** It loads the
records and jumps to them. Only a `.cfw` (in v3.15 and later, upstream 094d1674f; 1.1.0 has no
`.cfw` loader) is checked. So check the image on the host before
uploading it; `flash_firmware` does.

### Errors

All are `Ultimate64RemoteMenuError` (an `Ultimate64Error`), which carries
`enter_sent` and the last `screen`. If `enter_sent` is `True` the device may
have acted, so do not just repeat the call.

| Error | Meaning |
|---|---|
| `RemoteMenuLockError` | The lock is not held. Nothing was sent. |
| `RemoteMenuConnectError` | No usable session: unreachable, refused, a password prompt, the session cap, or nothing drawn. |
| `RemoteMenuUnexpectedScreenError` | An unknown popup, a state with no action, or a layout the driver cannot read. |
| `RemoteMenuNotFoundError` | The path, entry or label is not there, or cannot be matched exactly on a 60-column screen. |
| `RemoteMenuNavigationError` | A key had no visible effect, or the wrong one. |
| `RemoteMenuVerifyError` | The ENTER was sent and fresh connections did not show its effect in time. |
| `UpdateImageRejectedError` | A popup appeared after Run Update's ENTER (`popup` is its text). Nothing was flashed. |

### What has been measured

2026-11-09, both devices over ethernet on bench build E
(neither was on official 1.1.0):

- `read_screen` / `wifi_status`: n=3 per device, 60×24 layout, about
  0.24 s per read.
- Dry runs of `run_update` and `set_wifi_enabled` on both devices:
  `enter_sent=False`, WiFi still Link Up afterwards.
- `context_actions` paged through a 134-entry directory with
  PageUp/PageDown, and resolved files in subdirectories.
- Real WiFi Disable then Enable, 3 cycles per device: each ENTER sent
  once took effect, 12 of 12.

2026-11-10, U64E on bench build G:
`task_categories`, `task_items("Printer")`, dry runs, then a real Turn On,
Flush/Eject, Reset and Turn Off. One ENTER each, every one took effect; Turn
On/Off read back on fresh connections; 2.4-7.1 s per call. The Printer
submenu draws inside the task window, as `TaskSubMenu` places it.

Not measured: the official C64U 1.1.0 framed layout (read from source
only), and a "SID changed" popup during these runs. One was dismissed on
the first telnet read after the flash below.

## Flashing firmware (`flash_firmware`)

`flash_firmware(host, image, *, reformat_flash_disk,
confirm_device_powers_off=False, roms=(), dry_run=False, wait_up_s=900.0,
poll_interval_s=5.0, wifi_link_timeout_s=90.0) -> FlashRecord` takes an
update image from the host to a verified running firmware. It returns a
`FlashRecord`, and writes nothing to the host's disk.

`reformat_flash_disk` is required and has no default (new after 0.14.0, so
0.14.0 callers must add it): it is the answer the operator is told to give to
"Reformat Flash Disk?", and it is stored in
`FlashRecord.reformat_flash_disk`. Omitting it is a `TypeError`, and a
value that is not a `bool` is refused at `validate`. Both happen before
any traffic.

It never answers an updater prompt, never presses a button, never cuts
power, and never retries Run Update.

### Rules

- **The caller holds the `DeviceLock` for the whole call.** It refuses
  before any traffic without it, and checks again before the Run Update
  ENTER and before every step after the wait. The storage helpers and the
  Remote Menu check on every call too.
- **Zero `/Temp`.** The image goes up over FTP (`STOR` writes the target
  directly), Run Update goes through telnet, and every REST call is
  bodyless: `GET /v1/info`, `PUT /v1/machine:reboot` and, on an official
  C64U, the per-category `reset_to_default` PUTs. Never
  `set_config_items_batch`.
- **The image is validated on the host**, because the firmware does not
  validate it: the SHA-256 must match the caller's record; the extension
  must be the product's (`.u64` for a U64E, `.ue2` for a C64U); and the
  records must parse as the loader reads them (`inspect_update_image`).

### Image kinds

`FirmwareImage.kind` is one of `"silent"`, `"dev"` or `"official"`, and the
harness checks it against the image itself:

| Class read from the image | Kinds it can be | Verified afterwards on |
|---|---|---|
| All three prompt strings (`PROMPT_STRINGS`) | `dev`, `official` | `dev`: `git_commit_hash`. `official`: `product` and `firmware_version`; on a C64U the hash must be absent, and on a U64E it is checked too when given. |
| The SILENT marker and none of the prompts | `silent` (C64U only) | `git_commit_hash` |
| Anything else | refused | — |

"Anything else" covers an image with no prompts and no marker (a RAM
application image, say) or only some of the prompts. Run Update would jump
into it and nothing would be flashed. The marker alone proves nothing,
because prompting bench builds print it too.

**The `git_commit_hash` gate.** A `dev` or `silent` image is verified on
`git_commit_hash`, so it must contain that string: a firmware built from an
image without it could never report one. This is also what stops the
official C64U 1.1.0 image (which reports no hash) being flashed as `dev`.
A hash matches as a prefix either way, at least 7 hex digits, because the
firmware reports `git rev-parse --short`, whose length varies.

`dev` and `silent` need `expected_git_commit_hash`. `official` needs
`expected_firmware_version`, and on a C64U `expected_git_commit_hash` must
be `None`.

If the device already reports the target identity before the flash, the
check afterwards cannot tell a flash from none: `flash_distinguishable`
and `identity_verified` stay `False` and a warning is recorded. The flash
is not refused.

### The prompts, and the button

`operator_instruction(family, kind, *, reformat_flash_disk)` (import it from
`c64_test_harness.backends.ultimate64_firmware_flash`) builds the text the
person at the device is given. The harness logs it at WARNING before the
ENTER and again before the wait, and stores it in
`FlashRecord.operator_instruction`.

| Prompt (on the C64 screen) | Answer |
|---|---|
| "Reformat Flash Disk?" (asked only when the flash disk has files) | The caller's `reformat_flash_disk`: NO on this bench, YES only when a test needs it (owner, 2026-11-14) |
| "About to update. Continue?" | YES |
| "Reset Configuration? (Recommended)" | YES, except **NO on an official C64U image** |
| An ESP32 "Flashing ESP32 ..." popup waiting for OK | OK |
| Anything else | Do not answer; report it |

Official C64U 1.1.0 defaults every network service to Disabled, so a reset
there would leave no remote way back. After the NO, the harness resets the
non-network categories itself (`apply_factory_baseline`). On the U64E, 3.x
defaults keep the network services on, so YES is safe.

A prompting updater ends with "Turning OFF machine in 5 seconds" and
switches the machine off. **Press the power button once** to switch it
back on. The U64E has no SILENT path, so every U64E flash needs that
press. A U64E flash on 2026-11-09, not driven by this function, took
684 s including the press; `wait_up_s` defaults to 900 s.

A SILENT image asks nothing and resets the configuration itself. By
source, its updater then has the module switch the machine off and on
again, with no button press.

### Steps

`FlashRecord.steps` lists the steps that finished; on an error,
`record.failed_step` names the one that raised.

1. `validate`: lock, confirmation, `reformat_flash_disk`, kind, hashes,
   extension, image class, and each `RomImage`'s SHA-256, size and
   signature. No traffic.
2. `preflight`: `GET /v1/info` gives the product (and so the family and
   extension), `unique_id` and the running hash. An unknown product, a
   SILENT image for a U64E, or ROMs for a U64E is refused. On a C64U a
   JTAG-recovery warning is always recorded (it cannot be checked offline).
3. `upload`: reuses a file already at `device_path` with the same SHA-256;
   otherwise `storage_put_file(verify=True)`. A file of that name with other
   content is never overwritten: the step fails.
4. `run_update`: `Ultimate64RemoteMenu.run_update` must report `started`.
   If it fails, the error says whether the ENTER was sent, was not, or is
   unknown, and unknown is to be treated as sent. Do not retry.
5. `wait`: polls `GET /v1/info` until REST answers, up to `wait_up_s`
   (`FirmwareFlashTimeoutError` after it).
6. `verify`: the same `unique_id`, the same product family, and the
   identity the kind calls for.
7. `reset_categories`: official C64U only.
8. `wifi_ident`: only with `expected_wifi_ident`. Disable, read the module
   IDENT, Enable, wait for Link Up (`read_wifi_ident`'s cycle). On the U64E
   the Disable and the Enable each write the WiFi config store to flash. A
   row already Disabled is read and left as it was.
9. `roms`: C64U only, when `roms` are given. A ROM that `/Flash/roms`
   already holds with the same SHA-256 (matched by name as
   `storage_put_rom` matches it, then size, then the file read back over
   FTP) is not written; its path goes in `FlashRecord.roms_unchanged`. Every
   other ROM goes through `storage_put_rom`, so a stock file with other
   content still needs `overwrite=True, replace_stock=True`. If any ROM was
   written, or `reset_categories` ran (it resets the ROM selection in RAM,
   and a config change does not reload ROMs), `reboot()` follows so the C64
   loads its ROMs again, then `/v1/info` is read and the identity checked
   again. That proves the same firmware still answers; it proves nothing
   about the ROMs. Otherwise there is no reboot (`rebooted=False`).

### Dry run

`dry_run=True` needs no `confirm_device_powers_off`. It validates the image
and reads `/v1/info`, then lists the target's directory (and reads the file
back if one of the same size is there) to see whether the image is already
on the device. It uploads nothing and changes no config, WiFi or ROMs. If
the image is on the device, it navigates to it with
`run_update(dry_run=True)`, which opens the context menu and stops without
the ENTER; if not, it records a warning and stops. The operator instruction
is logged either way. A file of the same name with other content fails
the dry run's `upload` step, as it would fail a real run.

### Errors

`FirmwareFlashError` (an `Ultimate64Error`) carries the partial
`FlashRecord` as `record`; `.step` is `record.failed_step`.

| Error | Meaning |
|---|---|
| `FirmwareImageError` | Host-side validation failed. Raised before the image is uploaded or selected. |
| `FirmwareFlashRefusedError` | A precondition failed: the lock, the confirmation, a `reformat_flash_disk` that is not a `bool`, the product, ROMs on a U64E. |
| `FirmwareFlashTimeoutError` | REST, or the WiFi link, did not come back in time. |
| `FirmwareFlashVerifyError` | The device came back with the wrong identity, hash or IDENT, or the upload or Run Update did not verify. |
| `FirmwareFlashStepError` | A building block raised during a step; the original is `__cause__`. |

### What has been measured

**One live flash, on 2026-11-09 (n=1, one device):** the C64U over
ethernet, a SILENT bench image, unattended with the owner's authorisation.

| | before | after |
|---|---|---|
| `git_commit_hash` | bench build E | bench build F |
| `unique_id` | the bench C64U's | unchanged |
| `firmware_version` / `product` | 3.15a / Ultimate 64-II | 3.15a / Ultimate 64-II |

- Steps `validate` → `preflight` → `upload` → `run_update` → `wait` →
  `verify`; `identity_verified=True`, `flash_distinguishable=True`.
- REST answered about 125 s after the Run Update ENTER, with **no button
  press**. `wait_seconds` reads 105: it counts from when `run_update`
  returned, which was when the updater was seen to start, and REST was
  polled every 5 s. The whole call took 176 s.
- `run_update`'s evidence: fresh sessions still answered at the root at
  about 5 s and 7 s after the ENTER, then the committing session received
  1460 bytes, then two fresh connections got no answer (`started=True`).
- Afterwards REST, FTP and telnet answered and WiFi was Link Up. The SILENT
  configuration reset had run (the syslog target was cleared).
  `/Flash/roms` was still present.
- The first telnet read after the flash showed "SID changed. Please review
  settings"; the driver answered `Ok` and logged it.

Not yet run live: the U64E, prompting (`dev`) and `official` images, the
`wifi_ident` step and the `roms` step.

## Saving one config key to flash

`save_config_item_to_flash(client, category, item, value, *, dry_run=False)`
is the only sanctioned arbitrary-key config save in the harness; the time zone has its own (`save_time_zone_to_flash`, below).
(`Ultimate64Client.save_config_to_flash` is public, but it saves every
dirty store, and the harness calls it only from this function and from
`save_time_zone_to_flash`.)
Its job is to
put back a key that a run persisted. It refuses unless that key is the only
RAM-vs-flash difference among the stores it can compare. Reading flash means
loading it into RAM, so the comparison has side effects even when it
refuses. The full contract is in the skill's `REFERENCE.md` § "Guarded
single-key save to flash (#559)".

## Flashing the ESP32 WiFi module (`flash_esp`)

`Ultimate64RemoteMenu.flash_esp(path, *, expect_ident=None,
confirm_module_flash=False, ...)` chooses the file browser's
"Flash into ESP32" action on a `.esp` image that is already on the device
(`FileTypeESP::execute`). The firmware stops the application, WiFi
included, flashes the module, shows a result popup, and only then restarts
the module. The driver answers that popup with exactly one `o`, and only
when its text is one of the firmware's exact strings: `Flashing ESP32
Success!`, `Flashing Error -4`, `Flashing Error -5`, `Flashing Error -7`,
`Flashing Error -8`, `File is empty.`, `File is truncated.`, `Could not read
file.`, `Could not read segment.`, `Could not read
header.`, `Incorrect signature in file.`, `Couldn't alloc mem to load
segment.` or `Could not switch to download mode.`, with an `Ok`-only button
row. Anything else raises
`RemoteMenuUnexpectedScreenError` without a key. By source (not tested live), a
session that dies does not leave the module in download mode: the popup
loop ends with the socket and the module restarts. A refusal drawn before the module is touched ("File is empty.", "File is
truncated.") restarts nothing; whether the module restarts after "Could not
switch to download mode.", "Could not read file.", "Could not read header." and
"Incorrect signature in file." depends on the firmware generation or on which of
two sites drew the text, so `module_restarted` is `None` for them.

**Before upstream PR #1122 (merged) the firmware checks nothing.** It does not
check the ident or the chip, and it does not check that the file was read
whole: a truncated upload still ends in "Success!". Firmware that carries
#1122 does check the image and shows a failure popup instead ("File is
empty.", "File is truncated.", "Could not read file.", "Could not read
segment."; read from the PR's diff, not run here), and after writing it
compares the flash's MD5 with the image ("Flashing Error -7" for no answer,
"-8" for a mismatch). The driver knows those six popups: each raises
`EspFlashFailedError`, answered once; "File is empty." and "File is
truncated." come before the module is touched, so `module_restarted` is False
for them; "Could not read file." is drawn at two sites (one before the module
is touched, one after every segment was written), so it is `None`. A popup text not
listed still raises `RemoteMenuUnexpectedScreenError` with no key sent. Neither the ident nor the chip is checked in either
case, and an image identical to the one running looks exactly like nothing
written. So:
- check the image before uploading it (the CLI runs an external
  `esp_image.py check`; the harness carries no copy of that tool);
- verify the upload's size and hash on the device before the ENTER (the
  CLI reads it back and compares bytes);
- read the ident before and after the flash. `EspFlashResult.proven` is
  true only when both were read and the ident changed. A verified flash
  whose ident did not change is reported `UNPROVEN`.

**Refused before any connection:** without `confirm_module_flash=True`;
without the `DeviceLock`; a path that is not a `.esp`, or is on `/Temp` or
`/Flash`; an `expect_ident` longer than 31 characters (the module reports
at most 31).

**Refused before the ENTER, after reads:** a driver host that is, or
resolves to, the module's WiFi address, or that is not the address the
`Net0` row shows (the flash stops WiFi, so a WiFi session would die
mid-flash), checked after two read sessions; an `expect_ident` equal to the
ident before the flash (`allow_same_ident=True` overrides), checked after
the ident read, which through the CLI is `read_wifi_ident` and so already
cost two WiFi config flash writes on the U64E; and a file whose menu has no
"Flash into ESP32" (C64U builds lack it), checked after the navigation keys.

**After the popup** it verifies on fresh sessions: the WiFi row back at Link
Up, a ping of the module's WiFi address (`ping=False` skips it, and the
result is then never proven), and the ident against `expect_ident`.
Errors carry `.result`: `EspFlashFailedError` (a failure popup, answered
once, never retried), `EspFlashNoPopupError` (no popup in time or the
device closed the session: nothing pressed, outcome unknown, check the
module first) and `EspFlashVerifyError` (success popup but WiFi, ping or
ident failed). An error after the ENTER carries `enter_sent=True`,
including a `DeviceLock` lost after the flash.

**The CLI** does the whole sequence on a U64E:

```
python -m c64_test_harness.tools.flash_esp --host <ethernet address> \
    --esp raw_u64.esp --platform u64e --esp-image-tool /path/to/esp_image.py \
    --dest /USB1/espflash/raw_u64.esp --expect-ident "<ident>" \
    --wifi-ip <module WiFi address> --confirm-module-flash
```

It checks the image with `esp_image.py`, takes the `DeviceLock`
(`--lock-timeout`, else `U64_DEVICE_LOCK_TIMEOUT`, else 60 s; joined when
the calling process already holds it, and not taken under a verified lock
shell, whose claim is refused with exit 2 before anything is sent when it
does not hold: `docs/device_locking.md` § "Lock shells"), uploads to
`--dest` (refusing an existing file), reads the upload back, reads the ident
with `read_wifi_ident` before and after (never inside the flash window),
runs `flash_esp`, and prints one result line. It deletes the upload, and its
directory if empty, after a normal return, a failure popup, a verification
failure or a refusal before the ENTER. After anything else (an interrupt,
no popup, an unexpected popup, a session or lock lost after the flash) the
file is kept and its path printed, because the firmware may still be
reading it.
Exit codes: **0** verified and proven (or, with `--allow-same-ident`,
verified with a ping reply); **3** verified but unproven (no ident change,
or `--no-ping`); **1** failed or unverified after the ENTER; **2** refused
before the ENTER, including a `DeviceLock` timeout or an unreadable lock
budget (`--lock-timeout nan`, a malformed `U64_DEVICE_LOCK_TIMEOUT`).

Costs and limits:
- Each ident read disables and re-enables WiFi, and on the U64E each toggle
  writes the WiFi config store to flash, so a default CLI run costs four
  such writes. The owner kept both reads (2026-11-21): the change of ident
  is the proof.
- The firmware's action has no mutex: nothing stops someone starting the
  same flash from the device's own menu at the same time. Do not touch the
  keyboard or the menu during the flash window.
- C64U: out of scope. Its builds have no "Flash into ESP32" action, and
  the CLI accepts `--platform u64e` only.

**Measured** (U64E over ethernet, 2026-11-21): four tagged-then-restore
pairs during PR #575's review, every flash `PROVEN`, 61.8-69.4 s each. Run
4 (on `6535087`) recorded the device on bench build H, firmware 3.15a, core
1.50, and exited 0; run 3 was the same device and day. The ident went
`ESP32 WiFi Bridge V1.507` → the same string with a build-specific prefix in place of `ESP32` → back, WiFi
came back at Link Up each time, and each upload was read back byte-exact
before the ENTER. Upstream, GideonZ/1541ultimate#1121 (issue, closed) and its fix
#1122 (PR, merged) make the action check the image and stop reporting
"Success!" for an empty or truncated file.

## Bench scripts: RAM-run, JTAG load, Blaster reload, outlet power cycle

Four scripts under `scripts/` (#571, #583) load firmware without writing flash,
or power-cycle a device. They are bench tools, not test steps. Each acts
only on a device bound in the local `~/.config/c64-test-harness/bench.toml`
(`[devices.<unique_id>]` tables; `C64_BENCH_BINDINGS_FILE` overrides the
path) and refuses any other: `ram_run = true` for `ram_run_u64.py`;
`jtag_adapter_location` and `jtag_adapter_baud` for `jtag_load.py`, plus
`jtag_scan_only = true` for a device that may only be scanned;
`jtag_blaster_ssh` and `jtag_blaster_cable` for `blaster_load_u64.py`;
`outlet` and `outlet_kind` for `power_outlet.py`, plus an optional
`product`. The host still reaches its
`unique_id` through `devices.toml`, so a `bench.toml` table alone binds
nothing; `docs/development.md` has the details. Each takes the device's `DeviceLock`,
joins it when the calling process already holds it (`allow_nested`), and
takes none under a verified ancestor lock shell (since #582 that includes
`ram_run_u64.py`: the storage helpers and the Remote Menu driver it uses
accept the same claim; `docs/device_locking.md` § "Lock shells"). All
four are gated by `tests/test_u64_runner_script_gates.py`.

- **`ram_run_u64.py run HOST IMAGE --sha256 H --expect-hash G`** runs a
  U64E application from RAM through Run Update, with no flash write. The
  flashed application comes back only with a power cycle.
  - **The image must be a RAM-run build** (`check_ramrun_image`: the app
    record at `0x3001000`, the stub at `0x3000000`, a `RAMR` parameter
    block). This is checked before any lock, client or upload. Run Update
    on a plain `update.u64` *flashes* the device; a plain image passed by
    mistake on 2026-11-13 did.
  - The image's SHA-256 is pinned. The upload goes to a USB volume, the
    Remote Menu browses to the exact file, and `/v1/info` must then report
    the expected git hash. The upload is deleted afterwards.
  - **The restart proof.** A device that reports another git hash before
    the load is proven by the change to the expected one, and no config
    item is read or written. A device that already reports the expected
    hash (several builds of one commit), or none, is proven by a RAM-only
    config marker (#570): `Printer Settings` / `Page top margin (default
    is 5)` is set one below its value before the Run Update and never
    saved. A restarted firmware reads its config from flash, so the item
    reads its flash value again; one still reading the marker after
    `down_timeout` + `up_timeout` is `NOT RESTARTED` (stage `restart`).
    - REST cannot read a flash value without loading it over RAM, so the
      item's `default` stands in for it (this bench keeps factory defaults
      in flash). An item that differs from its default, and a device
      without the item, are refused before anything is written or
      uploaded (stage `marker`). So a non-default margin saved to flash is
      not supported: the default has to be in flash. Were flash to hold
      another value while RAM held the default, a restarted device would
      read that value and be reported `NOT RESTARTED` or not proven, never
      as restarted.
    - A run that ends without the proof writes the flash value back and
      says what happened (`[marker: ...]` in the message, a `marker:` line
      from the CLI). It writes only after `/v1/info` has named the bound
      device, and only over the marker or an item it cannot read, in up to
      three tries. A device that does not answer reads its flash value
      after its next restart.
    - Measured on an Ultimate 64 Elite (core 1.51), reported on #570 by
      the firmware bench lane: the marker read its flash value after each
      of six same-hash RAM loads (Run Update and JTAG) and kept the marker
      over 60 s with no load. That measurement used the value 7. The
      script's own path was run once (Ultimate 64 Elite, 3.15a,
      2026-12-27, n=1): a same-hash load, proof `marker`, exit 0.
- **`jtag_load.py`** loads a `.bit` and an application image into a C64
  Ultimate over its P5 JTAG header (an ESP32 running esp-jtag), again with
  no flash write. It checks file SHA-256s, the bitstream's and the live
  FPGA's IDCODE, the user ID after the load, and the device's identity and
  git hash afterwards. `$ESP_JTAG_DIR` and `$C64U_TESTS_DIR` must be set;
  neither has a default. It finds the adapter by USB location with
  pyserial, which the harness's own venv does not install
  (`pyproject.toml` has no such dependency): run it, and
  `volatile_load.py` for a C64 Ultimate, with an interpreter that has
  both pyserial and the harness on its path (the esp-jtag kit's venv with
  `PYTHONPATH=<checkout>/src` was used for the 2026-11-27 run below).
  Without it the run is refused with
  `[adapter] pyserial is needed ...` (exit 2) before any JTAG access, before
  the `DeviceLock` and before any device read. `volatile_load.py` for a C64
  Ultimate does the host-side checks of `jtag_load.py` in its pre-flight too
  (`check_binding`, `check_loader`; the dry run included): the adapter is
  found by USB location (pyserial lists ports, none is opened) and its port
  must exist, `$ESP_JTAG_DIR` must hold the esp-jtag kit, and the `.bit` must
  match its pinned SHA-256 and be for the C64 Ultimate's FPGA. A U64-line load
  through `volatile_load.py` needs none of these, nor does
  `jtag_load.py power-cycle`.
- **`blaster_load_u64.py load HOST ELF --sha256 H --expect-hash G`**
  (#583) reloads a U64 or U64E application over JTAG with
  `nios2-download -g`, through a USB-Blaster-compatible adapter (USB id
  `09fb:6001`) served by `jtagd`. No flash write; the flashed application
  comes back with a power cycle. It is the way back for a U64E whose
  application hangs, and it has a path for a box that no longer answers.
  - **The route is local configuration.** The Quartus tools run where the
    adapter is attached (here an x86 Linux VM) and are reached over `ssh`
    and `scp`. Required in the device's `bench.toml` table:
    `jtag_blaster_ssh` (the ssh destination; an `ssh_config` Host alias
    keeps the port, user and key out of the table) and `jtag_blaster_cable`
    (text that the one cable's name in `jtagconfig` must contain). Optional:
    `jtag_blaster_ssh_port`, `jtag_blaster_ssh_identity`,
    `jtag_blaster_env` (shell text run before every command there, for
    `PATH`; its own output is discarded) and `jtag_blaster_jtagd_start` (the command that starts `jtagd`
    when it is not running; without it a stopped `jtagd` is a refusal).
    On a VM where `jtagd` exits when idle, bind
    `jtag_blaster_jtagd_start = "jtagconfig"`: a plain `jtagconfig` starts
    `jtagd` by itself. Measured on this bench's VM, 2026-11-27, n=1:
    without the key the preflight refused (`jtagd is not running`), with
    it the preflight started `jtagd` and passed. Another lane saw the same
    auto-start earlier.
    ssh runs with `BatchMode=yes`, so it never prompts, and host-key
    checking stays on: the far side's host key must already be in
    `known_hosts` for the bound destination and port (and the key file
    usable without a passphrase prompt), or the first step refuses with
    `[remote] tools: exit 255 ... Host key verification failed` (seen on
    the first live preflight, 2026-11-27; nothing is touched).
    A harness tree older than this change refuses a device table that
    carries the `jtag_blaster_*` keys (an unknown key fails the whole
    file), so add them only once every tree that reads the file knows
    them, or point older trees elsewhere with `C64_BENCH_BINDINGS_FILE`.
  - **These keys are a capability of their own.** `jtag_scan_only = true`
    and `jtag_adapter_*` describe the esp-jtag adapter of `jtag_load.py`.
    The Blaster script neither reads nor lifts them: a table may carry
    both, and `jtag_load.py` still refuses to load that device.
  - **Refused before any lock or command:** a device without the binding,
    `ssh` or `scp` missing, an ELF whose SHA-256 is not the pinned one (a
    copy is hashed, and the copy is what gets uploaded), anything but a
    little-endian Nios II ELF32 with its segments below `0x1000000` and its
    entry inside one, and an ELF that does not embed the first 7 digits of
    `--expect-hash`.
  - **Under the device's `DeviceLock` and the route's own lock:** `/v1/info`
    must answer as the bound `unique_id` and a U64 product. With `--dark`
    the box counts as dark after three unanswered requests in a row; if it
    answers on the way, it is identity-checked and the load goes on as for
    any answering box.
  - **Preflight, before the Nios is paused:** the tools exist on the far
    side; no `nios2-download` or `jtagconfig` is still running there (a
    refusal, never a kill: a download whose ssh timed out here can outlive
    the locks); the work directory is one from this script's own `mktemp`
    template; the upload hashes to the pin there; with `--srec-sha256`, so does
    the far side's `nios2-elf-objcopy` SREC conversion; no stray
    `nios2-gdb-server` or `nios2-elf-gdb` (a refusal, or killed with
    `--kill-stray-gdb`); `jtagd` runs; `jtagconfig -n` shows exactly one
    cable, the bound one, with exactly one `5CE` device and a `Nios II`
    node, and no line the parser does not know. The layout is observed:
    one `jtagconfig -n` listing recorded from the bench on 2026-11-27 (a
    cable line, a device line, a `Node` line and a `Design hash` line) is
    a test fixture, and any other line is a refusal.
    `--preflight-only` stops here.
  - **One download, never retried.** A non-zero exit or a timeout is a
    failure that says to stop: the Nios may be left paused.
  - **Afterwards** `/v1/info` must answer with the bound `unique_id`, a U64
    product and the expected git hash. Another device answering is an
    identity failure.
  - **What the result proves** (`restart_proof`; #570 is the limit):
    `hash-change` when the device reported another hash before and the
    expected one afterwards (a device that reported none has not changed
    it); `no-answer-before` when three requests in a row went unanswered
    before the load and the bound device answers afterwards; `rest-drop`
    when the hash could not be seen to change and three requests in a row
    then went unanswered. Each request waits up to 5 s and they are 1 s
    apart, so that is an outage of roughly 3 to 18 s; a network fault of
    that length looks the same. Without it the load ends `ok-unproven`
    with exit 3: the tool returned 0 and the device answers, as it did
    before. **Measured on a U64E (3.15a), 2026-11-27, n=1:** a same-hash
    reload of an answering box ended exactly so (`rest_drop_seen` false
    over the 90 s watch, download exit 0): that same-image JTAG reload
    was not proven by a REST outage (n=1); expect exit 3.
  - `--dry-run` runs the local checks, prints the plan and sends nothing.
    Exit 0 is loaded and proven, 3 loaded but unproven, 2 refused or failed.
  - **Run on a device once** (U64E 3.15a, 2026-11-27, n=1 per case):
    dry run, preflight, a hash-changing load (up after 22.1 s), a load
    back under a DeviceLock the caller already held (21.5 s), and a
    same-hash load from a child of a lock shell (unproven, as above). Not
    run on a device: `--dark` on a box that does not answer, `--srec-sha256`,
    `--kill-stray-gdb`, a failed download. Those are exercised against
    fakes only; the lane's out-of-tree loader the sequence was read from
    reported 7 recoveries of a hung box on 2026-11-25.
- **`power_outlet.py cycle HOST`** cold-cycles a device through a switched
  outlet (Shelly gen2 or Tasmota), bound in `bench.toml`. Whether it powers
  the device off first is decided under the lock from the `/v1/info`
  `product` (#577):
  - "Ultimate 64" and "Ultimate 64 Elite": a graceful
    `poweroff(confirm_irrecoverable=True)`, then the cut (`--no-graceful`
    skips the poweroff). **The board is then expected to stay off until
    its power button is pressed, with or without the poweroff.** Basis:
    the repo owner's two statements about the U64E hardware (2026-11-28):
    a software poweroff is simply off and a power cut after it does not
    change that; and after a plain cut with no poweroff the board does
    not power on when power returns. Neither is measured on this bench
    (#576's paired runs were not made), and the non-Elite "Ultimate 64"
    is covered only because the source shows both names switching off
    through the same power register. The run says this before it sends
    or switches anything and again once the outlet is back on, sets
    `expect_off_until_button` in its record, and still waits for
    `/v1/info` (240 s): press the button in that time and it ends `ok`,
    exit 0 (with `--expect-hash`, only if it answers with that hash). If
    nothing at all answers, the command prints the record with result
    `off-awaiting-button` and exits **3**, with the outlet on
    (`outlet_cycle` raises `OutletStaysOffError`, an `OutletError` that
    carries the record). In this script 3 means only that; a lock timeout
    exits 2. An unattended caller must not expect a U64-line board back
    from a cycle.
  - A board of any product that answers after the cycle with another
    hash than `--expect-hash` is running: exit 2, both hashes named, and
    no advice to press anything (the power button of a running U64
    switches it off).
  - "C64 Ultimate" and "Ultimate 64-II": the cut only, unless
    `--c64u-poweroff` is given. A poweroff stores last-state OFF in the
    module, so the machine then comes back only with power-on mode ON.
  - Any other product, none, or REST down: the cut only. An explicit
    `graceful=True` or `--c64u-poweroff` is refused there, before the
    outlet is switched.
  - **A board that does not answer before the cut** (#621) has no
    product to read. The optional `product` key of its `bench.toml`
    table supplies one, spelled as `/v1/info` reports it: "Ultimate 64",
    "Ultimate 64 Elite", "C64 Ultimate (MK1)", "C64 Ultimate" or
    "Ultimate 64-II"; anything else refuses the file before the outlet
    is read or switched. With it, a silent U64-line board ends
    `off-awaiting-button` (exit 3) if nothing answers, a silent C64U-class
    board gets the power-on mode hint, and "C64 Ultimate (MK1)" the generic
    one. A board that answers after the cycle with the named product is
    accepted. The key never permits a poweroff. A
    board that does answer is taken at its word, and the log says when
    that disagrees with the key. The record keeps `product` as what
    `/v1/info` said and puts the key under `bound_product`; `status` prints
    the key as `bound_product` too.
    **Before adding the key:** every copy of the bench scripts from
    before it existed (tag `v0.15.0` included) refuses the whole
    `bench.toml` with `unknown key(s) ['product']`, for every device and
    every script that reads the file.
  - The outlet is never left off: any error after switching it off
    switches it back on before raising.

### One volatile load for both products: `volatile_load.py` (#585)

`scripts/volatile_load.py` sits above `ram_run_u64.py`, `jtag_load.py` and
`blaster_load_u64.py` and gives both products one call, one result shape and one way back. It
adds no device I/O of its own beyond a bodyless `/v1/info` read; each
backend keeps its gates.

```python
from volatile_load import VolatileImage, volatile_load, volatile_restore, volatile_session

image = VolatileImage(path, sha256, expected_hash)              # U64 line: a RAM-run .u64
image = VolatileImage(app, sha256, expected_hash, bit=bit, bit_sha256=bit_sha)   # C64U class

with volatile_session(host, image, baseline_first=True) as s:   # one DeviceLock across all of it
    ...                                                         # the rows; s.load_image(other) for a second image
```

- **Backend.** Chosen under the lock from the `/v1/info` product:
  "Ultimate 64" and "Ultimate 64 Elite" get `ram_run`; "C64 Ultimate" and
  "Ultimate 64-II" get `jtag_cold`. Any other product is refused. A box
  that does not answer three polls is dark: the backend then follows the
  image's family, which the device's `bench.toml` table must enable, and
  the identity is checked on `/v1/info` after the load. A dark U64-line
  box goes to `blaster_load_u64.blaster_load` with `dark=True` (the
  `u64_jtag_reload` backend; the callable is
  `volatile_load.U64_JTAG_RELOAD`, replaceable per call). That script
  keeps its own binding (`jtag_blaster_*`) and gates, and the image must
  name the application ELF it loads (`jtag_image`, `jtag_sha256`); without
  one a dark U64-line box is refused and the way back is a power cycle.
- **Images.** Checked before any lock, upload or JTAG pin. Exactly two
  shapes pass: a RAM-run file (`check_ramrun_image`) for the U64 line, and
  a one-record `ultimate.app` at `0x30000` plus the FPGA `.bit` for the
  C64U class (the DRAM image is extracted with `payload_from_app`; a raw
  `ultimate.bin` carries nothing to check and is not accepted). Update
  images, `.cfw` files and garbage are refused, and so is any file holding
  an updater prompt string or the SILENT marker, whatever its shape. The
  image's family must be the device's. What this refuses is update images
  as they are built, by structure and by the updater's strings. It cannot
  tell what an application does: a hand-made RAM-run wrapper around an
  updater that carries none of those strings would pass.
- **The image must be the build the caller names.** Both formats carry
  the application's System Info line, `Git hash:   <hash>`
  (`system_info.cc`), where the hash is the build's
  `git rev-parse --short HEAD` (`target/common/rules.mk`), the same macro
  `/v1/info` reports as `git_commit_hash`. Pre-flight reads it from the
  file. An image with no such line, or with two different ones, is
  refused. So is an expected hash that does not begin with every digit
  the image carries, which includes one with fewer digits than the image
  has. After the load `/v1/info` must report exactly the image's hash.
  Read offline from builds on this bench (2026-11-26, no device): three
  RAM-run `.u64` files and one u64ii `ultimate.app` each carry exactly
  one such line with a 9-digit hash and none of the updater strings, and
  pass; an `update.u64`, an `update.ue2`, a raw u64ii `ultimate.bin` and a
  U64 `ultimate.app` (one record at `0x0`) are refused. The image a U64
  JTAG reload loads (`jtag_image`) is not read here: that check is its
  backend's.
- **Result.** `VolatileResult`: `ok`, `backend`, `family`, `product`,
  `git_hash` (reported by the running firmware), `expect_git_hash`,
  `image_git_hash` (read from the file),
  `loaded`, `dark_before`, `hash_changed`, `restart_proof`, `timings`
  (seconds per step), `notes`, and the backend's own `record`. A failure
  raises `VolatileLoadError` (a `JtagLoadError`, so it has a `stage`) whose
  `result` has `ok` False.
- **What a result proves.** After a load the running firmware must report
  the bound `unique_id`, a product of the image's family and the expected
  hash. `restart_proof` then says why the load is believed to have
  started: `hash-change`; `jtag-reconfigured` (the FPGA was reloaded cold
  and the user ID read back, which also covers a same-hash load);
  the reload's own `no-answer-before` or `rest-drop` (and its
  `hash-change`), carried through as `blaster_load` reports them; or
  `none`. A reload that `blaster_load` ends as `ok-unproven` is not ok
  here: the call fails with the stage `unproven` (CLI exit 3) and the
  result keeps what was read. Measured once (Ultimate 64 Elite,
  2026-11-27, n=1): a same-hash JTAG reload showed no REST outage, so that
  case is real. A same-hash RAM-run, and one onto a U64-line device that
  reports no hash before the load (no `git_commit_hash`, or one that is
  not 7 or more hex digits), is proven by `ram_run`'s config marker
  (`restart_proof` `marker`, above; #570). `hash_changed` is `None`
  whenever the hash before is unknown. `volatile_restore` on a U64-line
  device that already reports the baseline hash loads nothing without
  `force` and returns `ok` True, `loaded` False with `restart_proof`
  `none` (and a note): the hashes agree, and that the running image is the
  baseline file is not proven. With `force=True` (`restore --force`), which
  `baseline_first` and the session's exit restore use, it is loaded and
  proven by the marker.
- **The two products differ when the baseline is already running.** On a
  C64 Ultimate `volatile_restore` always performs the cold JTAG load, even
  when the device already reports the baseline: the load proves itself (the
  user ID read back, `restart_proof` `jtag-reconfigured`), so there is
  nothing to skip. A downstream lane reported about 90 s for it (one run,
  2026-11-27; not measured here). On
  a U64 it is a no-op (above). A caller that uses a restore as a route
  check therefore gets a real reload on the one and nothing on the other;
  `ok` True with `loaded` False (and the note) is how the no-op is told
  apart; a failed load carries `loaded` False too, with `ok` False. For a
  U64 route check run `blaster_load_u64.py --preflight-only` (the checks
  above, no download).
- **The device a host is bound to.** `bound_device_id(host)` (package
  root; `backends.device_lock`) returns the upper-case `unique_id` the
  offline alias map (`devices.toml`) binds the host to, or `None` for an
  unlisted host. It reads local configuration only: no device traffic, no
  lock. `jtag_load`, `ram_run_u64`, `blaster_load_u64`, `volatile_load`
  and `power_outlet` all resolve a host through it, then look the id up in
  the `bench.toml` tables (the scripts reach it through
  `scripts/_u64_host.py`, which computes the same answer against a harness
  tree from before #592; see `docs/device_locking.md`). A spelling that is
  already `uid-<id>` passes through unlisted; `uid-` alone is `None`; a
  library caller that needs the id for its own table or record names uses
  the same function.
- **Baseline and restore.** `volatile_restore(host)` loads the baseline
  from the device's `bench.toml` table: `volatile_baseline_image`,
  `volatile_baseline_sha256`, `volatile_baseline_git_hash`; for the C64U
  class also `volatile_baseline_bit` and `volatile_baseline_bit_sha256`;
  optionally, for the U64 line, `volatile_baseline_jtag_image` and
  `volatile_baseline_jtag_sha256` (what a JTAG reload loads into a dark
  box). **Upgrade hazard, as for the `jtag_blaster_*` keys:** a harness
  tree older than this change refuses a device table that carries the
  `volatile_baseline_*` keys (an unknown key fails the whole file), so
  every bench script run from such a tree stops until the keys are
  removed or that tree is pointed at another file with
  `C64_BENCH_BINDINGS_FILE`. Every path here reads the file that variable
  names, so a run can keep its baseline in a private bindings file and
  leave the shared one unchanged. The session restores on the way out, also when the load or the
  body raised, and always loads the baseline file then: an image the
  session ran may be another build of the baseline's commit, which the
  hash cannot tell apart. The body's exception propagates; a restore failure is then
  kept in `session.restore_error` and logged, and is raised only after a
  clean body. A `KeyboardInterrupt` or `SystemExit` starts no restore
  (`session.restore_skipped` says so): the device keeps running what was
  loaded last, and `volatile_restore` is the operator's next step. A
  restore of minutes behind a Ctrl-C would invite the second Ctrl-C that
  cuts a JTAG load half-way.
- **Lock.** The session takes the `DeviceLock` in this process
  (`allow_nested`), so the backends and the harness helpers called in the
  body join it; a hold this process already has is joined as well, even
  when it has exported its own PID as a lock shell for its children.
  Under a verified ancestor lock shell it takes none
  (`session.lock_in_process` is False) and both backends, the storage
  helpers and the Remote Menu driver accept the shell's hold (#582). A
  claim that does not hold (another holder, nobody, not an ancestor,
  unreadable parents) is refused with the stage `lock` before any
  `/v1/info` read; a shell bound to another device covers nothing and the
  lock is taken normally. `Ultimate64Client`'s `/Temp` hygiene on a
  leak-prone device, `flash_firmware` and `save_config_item_to_flash`
  still need the lock held by this process, so a body that uses those runs
  with an in-process hold, not under a shell.
- **Adapter.** Only the adapter bound to the device in `bench.toml` is
  used. A `jtag_scan_only` device and a missing binding are refused before
  the lock, and so is a `JTAG_USB_LOCATION` that names another location
  (`jtag_load.py` alone lets that variable override the table).
  `jtag_load.py`'s live IDCODE gate still runs before the FPGA is touched.
- **Cold only.** The C64 Ultimate load is always cold. There is no option
  for a warm load, and `JTAG_LOAD_WARM` is not honoured here.
- **JTAG timeout.** `jtag_timeout` under 300 s is refused (300 passes,
  and is the default). It is the budget handed to the U64 JTAG reload
  (`blaster_load`'s `download_timeout`, around its one `nios2-download`).
  One measured hash-changing reload came up in about 22 s (n=1), so 300 s
  is over ten times a good download. The floor is kept anyway: a cut
  download leaves the Nios paused and the box dark until a power cycle,
  a hung one only costs the wait, and one run does not justify less. It
  applies to nothing else: it does not reach `jtag_load.py`, so it changes nothing for a C64
  Ultimate. `volatile_load.py` puts no deadline around the cold esp-jtag
  load, but `jtag_load.py` runs it with the kit's link timeout of 10 s per
  adapter transaction, and after a link error once the FPGA is programmed
  it retries the whole load once and then leaves the box dark. Whether a
  single transaction can need more than 10 s is not known; the two cold
  loads of the live run below (2026-11-27, n=1 each) needed no retry and
  recorded no link error, which measures those two loads only.
- **Storage.** On the RAM-run path the only storage calls are
  `ram_run_u64.py`'s: one staged file, deleted again. The upload never
  overwrites: a file already on the volume under the staging name
  (`rr` plus six hash digits, `.u64`) stops the load and is neither
  replaced nor deleted.
- **Dark.** A box is dark only after three unanswered `/v1/info` reads in
  a row; one or two misses choose nothing.

```
volatile_load.py load    HOST IMAGE --sha256 H --expect-hash G [--bit F --bit-sha256 H]
                         [--jtag-image F --jtag-sha256 H] [--baseline-first] [--dry-run] [--record F]
volatile_load.py restore HOST [--force] [--dry-run] [--record F]
```

`--dry-run` prints the plan (the backend's own dry run included) and
takes no lock and opens no client, storage, menu or adapter.

**Measured** (2026-11-27, n=1 per row, one device of each product, both on
bench builds of 3.15a, bindings from a private file through
`C64_BENCH_BINDINGS_FILE`). These are single runs, not typical figures:

- Ultimate 64 Elite, `ram_run`: a load and a restore through the CLI took
  23.5 s and 26.0 s for the whole call, each `hash-change`, with no staged file left on the
  volume. One `volatile_session` under a `DeviceLock` the caller held in
  process loaded in 26.9 s, read the image's hash in its body with the
  lock still held, and restored in 25.1 s on the way out.
- C64 Ultimate, `jtag_cold`: a cold load and a cold restore took 89.3 s
  and 89.9 s for the whole call, each with `cold` true, the user ID read back, no retry and
  `jtag-reconfigured`. Before them, each `.app`'s extracted payload was
  compared offline with the `.bin` form that bench had loaded until then:
  byte-identical. The only traffic to that device was `GET /v1/info` and
  JTAG; its `/Temp` hygiene was disarmed for the run
  (`U64_AUTO_TEMP_GC=0`), since no body-carrying request was sent.

- Ultimate 64 Elite, `u64_jtag_reload` (2026-11-27, n=1 per direction),
  on a device that answered throughout. The backend was reached by
  failing the wrapper's first three status reads inside the driver's
  process only; nothing made the device dark. A load of another build
  took 41.3 s (4.0 s of injected misses, 37.3 s in the reload, the device
  up 21.2 s after the download started) and the way back to the baseline
  36.7 s (up 21.5 s after the download started). Each was `ok` and `loaded`, with `hash-change`
  carried through from the reload's own record, `dark=True` passed, the
  reload's own read before the load answered by the device, and no
  cleanup error. Before the first of the two reloads `jtagd` was not
  running and was started by the bound start command; the second did not
  have to start it. `dark_before` true in those two results is the injected
  belief, not a fact about the device.

Not run on a device: a real `no-answer-before` proof; a U64 that is in
fact dark, and its recovery; the same-hash (`ok-unproven`) case through
this call; the three-poll dark detection against a device that is
silent; a C64 Ultimate that does not answer (`jtag_cold` chosen for a
dark box); a restore that loads nothing because the U64 already reports
the baseline; `baseline_first`; a failed load with the restore that follows
it; an interrupt; and a lock-shell parent. Those rest on the stand-in
tests.

## Time zone save (#631)

`save_time_zone_to_flash(client, zone, *, restart_from_flash, dry_run=False)`
exists because `save_config_item_to_flash` refuses `Network Settings`
(comparing it needs a load from flash, which a differing Network Password
can turn into a lock-out). It never loads. The caller's restart reloads RAM
from flash, and **the harness proves each restart happened**: it writes a
marker zone into RAM first and requires the reload to have removed it (a
no-op or merely issued restart is refused with
`TimeZoneRestartNotObservedError`, nothing saved; after the save, a restart
that did not happen is an error that says the save was issued). It reads
`unique_id` before the first restart and requires the same id after every
wait. From the first wait until the save, it uses only bodyless config
requests through a restricted client view (this guards the function's own
calls only). It reports items that differ from default, sets the zone, saves
that category only, restarts and reads the zone back. Every failure after the
save verb was sent says so (`save_issued=True`, with `flash` and `ram`
fields). A bench script calls it under the `DeviceLock`:

```python
with DeviceLock(host):
    client = Ultimate64Client(host)
    result = save_time_zone_to_flash(
        client, RECOMMENDED_UTC_TIME_ZONE,
        restart_from_flash=my_power_cycle_and_wait_for_boot,
        dry_run=True)   # then again with dry_run=False
```

The step is whatever power-cycles the device and returns once it has gone
down and reloaded. On a device with a "Power Cycle" menu item, pass
`functools.partial(power_cycle_via_menu, client)` (see
[Power cycle](#power-cycle-639)); otherwise (the U64 Elite) it is the
caller's, for example a switched outlet. The bench script
`scripts/jtag_load.py` has one for a C64 Ultimate: `power_cycle(host, ...)`
(CLI `jtag_load.py power-cycle HOST`) drives "C64 Machine > Power Cycle" over
telnet under the `DeviceLock` and needs the device's bench binding and
`$C64U_TESTS_DIR` (see the bench scripts above); it is a script, not part of
the installed package. `reboot()` does not
reload configuration.

Limits: the restricted view does not stop another thread of the same
process, which also counts as holding the lock, from sending an
attachment-creating request mid-sequence; on a leak-prone grade that can
trigger the hygiene's FTP enable, a `Network Settings` write that the save
would then persist. Run nothing else against the device during the call. The
restarts discard every unsaved RAM change in every category.

Firmware facts were read at upstream master (December 2026); the time zone
table was rewritten upstream in October 2026, so on older builds the UTC+0
entry's rule differs and its behaviour is not established. Measured 2026-12-14 on 3.15a development builds only, two hardware models, one firmware generation: the zone helpers and the guarded save ran on a U64 Elite and on C64 Ultimate hardware (which reported product "Ultimate 64-II" on that build, so it graded as the Ultimate line). Official 1.x firmware is not measured. The save ran dry (saved=False, nothing written) and then for real (saved=True, verified, `Network Settings` written, zone read back after the final restart, `unique_id` unchanged, three restarts per device, none refused) on each; the restart was a JTAG FPGA reconfiguration on the U64 Elite and the Remote Menu "C64 Machine > Power Cycle" action on the C64 Ultimate hardware.
