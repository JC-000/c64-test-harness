# Changelog

What a project that pins a tag of `c64-test-harness` needs to read before it
moves to a newer one.

Each release lists **Behaviour changes** first: changed defaults, changed
return values or exceptions, new refusals, removed names, changed script exit
codes and changed test gates. Each entry says what changed, where (commit or
PR), who is affected and what to do. **Additions** follow, briefly. **Not
assessed** names changes in the range whose effect on callers was not
established when this file was written; treat those as unknown, not as safe.

How the entries were derived: `git log <previous tag>..<tag>`, the merged
pull requests in that range, the diff of `src/c64_test_harness/__init__.py`
exports, and a comparison of every public signature and default under
`src/c64_test_harness/` between the two tags. PR numbers refer to
<https://github.com/JC-000/c64-test-harness>.

The log starts at 0.13.0, the first tagged release. Earlier versions were
never tagged and have no entries.

## Unreleased

Changes merged to `master` after `v0.16.0` that are not yet in a tag.

### Behaviour changes

- **UCI routines poll with a stopped read on an Ultimate (#705).** (PR #707)
  - *What changed:* between releasing the `SYS` and the sentinel reading done, `_execute_uci_routine` (every `uci_*` helper) and `scripts/probe_uci_network.py` read with `readmem?mode=stop`. On firmware with upstream GideonZ/1541ultimate#1252 the default read made there can duplicate a byte the routine pushes (measured). Firmware that does not declare `mode` answers HTTP 400; the client then reads without it, logs one WARNING and does not send `mode` again. Only a 400 falls back; any other status raises.
  - *Who is affected:* anyone using `uci_*` on an Ultimate: on firmware without #1252, expect one extra request and one WARNING per client. Fakes of `read_mem` behind an `Ultimate64Transport` must accept `mode`. Do not make default reads while your own program pushes to `$DF1D` (skill PATTERNS). Not yet run on a device whose firmware has #1252.

### Additions

- `Ultimate64Client.read_mem(..., mode="stop")` and `Ultimate64Transport.read_memory_stopped(addr, length)` (#705). (PR #707)
- Docs: on the official 1.2.1 "Power & Reset" menu layout, the `power_cycle_via_menu` dry run has now passed (2027-01-02, C64 Ultimate, n=1); a real power cycle there is still untested. (PR #707)

## 0.16.0 (tag `v0.16.0`, 2026-12-28)

Compared with `v0.15.0`. No public name was removed or renamed; the package
root gained 99 names. Where an entry about an API that is itself new since
`v0.15.0` says how it behaved before, "before" means an earlier state of
`master`.

### Behaviour changes

- **`scripts/ram_run_u64.py` loads an image whose git hash equals the running one, and proves the restart by a config marker (#570).** (PR #701)
  - *What changed:* it used to refuse such a load before the upload. It now sets `Printer Settings` / `Page top margin (default is 5)` one below its value in RAM (never saved), runs the image, and requires the item to read its flash value again; an item still reading the marker is the error `NOT RESTARTED`. The same applies to a device that reports no git hash before the load. Both cases now refuse (stage `marker`) a device whose item differs from its default or that lacks it. A run without the proof writes the value back (up to three tries, only after `/v1/info` has named the bound device). A non-default margin saved to flash is not supported. The record gains `restart_proof` (`hash-change` or `marker`). A load that changes the hash reads and writes no config, as before.
  - `scripts/volatile_load.py` follows: a same-hash or unknown-hash RAM-run now loads with `restart_proof` `marker` where it was refused, so `volatile_restore(force=True)` and `volatile_session(baseline_first=True)` work on a U64-line device already on the baseline. `volatile_session`'s exit restore now always loads the baseline file (an image it ran may be another build of the same commit), and `volatile_load.py restore` takes `--force`. A load failure that is not a `JtagLoadError` now carries the marker outcome in its message and result.
  - *Who is affected:* anyone who relied on the same-hash refusal to mean "nothing was loaded". Run once on a device (Ultimate 64 Elite, 3.15a, 2026-12-27, n=1): a same-hash load ended ok with proof "marker". Not run on a device: volatile_load.py restore --force beyond a dry run.

- **`bench.toml` takes an optional `product` key, which `scripts/power_outlet.py` uses for a board that does not answer (#621).** (PR #699)
  - *What changed:* when `/v1/info` is silent before the cut, the key stands in for the product in the outcome and the hints: a silent Ultimate 64 board that stays silent now ends `off-awaiting-button` (exit 3) instead of exit 2 with a generic hint. It never permits a poweroff, and a board that answers is taken at its word, with a log line when the two disagree. A silent "C64 Ultimate (MK1)" board named by the key is accepted when it answers after the cycle. The cycle record gains `bound_product`, which `status` also prints when the key is set. Without the key, outcomes are unchanged; one record value differs: a board silent before the cut that answers afterwards as a U64-line board now has `expect_off_until_button` true (it was false). The message of the stay-off outcome now says not to press the button a second time.
  - *Who is affected:* only a bench file that has the key. Such a file is refused as a whole (`unknown key(s) ['product']`) by every older copy of the bench scripts, `v0.15.0` included, so add it only once every checkout that reads the file has this change.

- **Thirteen more device-driving test modules join a lock shell (#692).** (PR #698)
  - *What changed:* twelve live modules' module-scoped fixtures, and the class-scoped U64 fixture of `tests/test_bridge_ping_tod.py`, build the device lock with `allow_nested=True`, as `tests/test_ultimate64_transport_live.py` already did. Run under a lock shell (`docs/device_locking.md`), a plain `DeviceLock(host)` queued behind the shell's own hold and never got the device. `tests/test_live_device_lock_nesting.py` now requires the argument on every `DeviceLock(...)` call in a module that drives a device (`conftest.drives_a_device_file`), not only at function time. The live-fixture patterns in the c64-test skill pass it too.
  - *Who is affected:* anyone running those modules under a lock shell, and anyone adding a module that drives a device. The harness itself is unchanged.

- **`tests/test_ultimate64_transport_live.py` skips its framebuffer test on HTTP 404 "Network Host Resolve Error" (#693).** (PR #695)
  - *What changed:* `test_read_framebuffer_returns_one_frame` already skipped on the HTTP 500 rejection of a stream start; it now also skips on this 404, with the device's error text in the skip reason. Official C64 Ultimate 1.2.1 answered stream starts this way soon after a cold load (3 of 3 loads, one device, 2026-12-24/25): three attempts over about 7 s all failed in one, and a start about 20 s later worked in the other two. Any other 404 still fails the test. The harness itself is unchanged.
  - *Who is affected:* anyone running that live module against that firmware.
- **`tests/test_ultimate64_transport_live.py` now resets a `cbm`-graded device (official C64 Ultimate 1.x firmware) at entry, as the manager does (#675).** (PR #690)
  - *What changed:* its `speed_baseline` fixture reset only a device graded `ultimate`. It now follows the manager's per-generation default, so `cbm` is reset too. `U64_BASELINE_ON_ENTRY=0` still opts out; an unidentified device is still never reset by this module. Run twice on official C64 Ultimate 1.2.1 (2026-12-24): the reset ran by default and left no item off its default, and the opt-out left the config alone. The module's framebuffer test failed in the default arm of both runs (HTTP 404, #693; skipped since PR #695).
  - *Who is affected:* anyone running that live module with `U64_ALLOW_MUTATE=1` against official 1.x firmware.
  - *What to do:* set `U64_BASELINE_ON_ENTRY=0` to keep the device's config.
- **`U64SyslogListener.configure_device` writes the firmware's real config item, `Network Settings` / `Log to Syslog Server`.** (PR #691) It wrote `Network` / `REMOTE_SYSLOG_SERVER`, which no upstream release defines. Restore code that reads the previous value should read the `Network Settings` category. v3.16 is the first release that applies the value at runtime (09dd9fce0); earlier releases read it only when the firmware starts. A `host` that is not a dotted IPv4 address, or is `0.0.0.0`, now raises `ValueError` before any request: the firmware leaves logging off for it.
- **`Ultimate64Client.create_d64` accepts `tracks` 35..41** (PR #691), the range of the firmware route; it used to accept only 35 and 40.
- **`uci_tcp_listen_start` / `_state` / `_socket` / `_stop` raise `UCIError` on `21,UNKNOWN COMMAND`.** (PR #691) Upstream firmware's network target has no listener commands, so `start` and `stop` returned silently, `state` read 0 and `socket` returned a leftover byte.
- **Recorded build identifiers in data strings and messages were replaced by the labels from `docs/u64_recovery.md` (#645).** (PR #688) The baseline records' `firmware=` text (the version word that selects a record is unchanged), a few firmware-flash and Remote Menu messages and notes now say "build C", "build D", "bench build E" or "tag 1.1.0" instead of a git hash. Test constants and the recorded Remote Menu screens use same-length placeholders. No selection or comparison behaviour changed. *Who is affected:* callers that compare the baseline records' `firmware=` text, their notes or the changed messages. *What to do:* match the version word (`firmware.split()[0]`) or select a record with `recorded_set_for` (`backends/ultimate64_baseline.py`).
- **The Linux installer has now been run on Ubuntu 26.04 LTS, arm64 only (#512).** (PR #702)
  - *What changed:* documentation and comments only. On 2026-12-27, in a lima VM with no display, `scripts/setup-dev-env.sh` installed; a second run left installed packages, `/usr/local`, the venv's files, the interfaces, iptables rules and the checkout unchanged (apt did mark `git`, `curl` and `ca-certificates` as manually installed); `verify-dev-env.sh --smoke` was READY; all apt package names resolved. The pytest suite did not pass there. `ViceConfig(ethernet=True)` aborts x64sc at launch on Linux (seen on 26.04 arm64; other releases not tried; see `docs/development.md`). x86_64 is not run.
  - *Who is affected:* anyone using the harness on Linux, mainly for VICE ethernet tests.
  - *What to do:* nothing to install differently; do not rely on VICE ethernet on Linux.
- **`scripts/setup-dev-env.sh` targets Ubuntu 26.04 LTS and prefers the distro's `python3` on Linux (#512).** (PR #680)
  - *What changed:* 26.04 passes the OS check cleanly; 25.04 and 25.10 (both past end of life) are now refused without `--force`, which still lets them through with an end-of-life caution; any other Ubuntu release is refused without `--force` as before. Stage 3 on Linux now tries plain `python3` before `python3.14` ... `python3.10`, so a stray versioned interpreter on PATH no longer beats the distro's.
  - *Who is affected:* Users on Ubuntu 25.04 / 25.10 (now need `--force`); Linux users of the installer whose PATH holds a newer `python3.1x` than the distro `python3`: the new venv is built on the distro's. An existing venv is reused as before.
  - *What to do:* on 25.04 / 25.10, move to 26.04 or pass `--force`; nothing else for a new install; to move an existing venv onto the distro python, delete it and re-run. Run on 26.04 arm64 since (the entry above).
- **`extract_reu_contents(method="auto")` enables `Command Interface` for the save and puts it back (#678).** (PR #683)
  - *What changed:* on Ultimate hardware, for a REU of 512 KB or more, a device whose `Command Interface` reads `Disabled` (the factory default, and what a manager with the entry baseline on leaves) no longer makes `auto` stage for that reason alone: once every other prerequisite has passed and just before the save, `auto` writes `Command Interface` = `Enabled` in RAM (a bodyless per-item PUT, read back) and after the save, finished, failed or interrupted, writes the value it read and reads it back. A failed put-back raises `Ultimate64ReuFileError` (or is noted on the exception already propagating); a failure after the enable keeps raising, there is no fallback to staging once the save has started. New `extract_reu_via_file(..., enable_command_interface=False)`; `method="file"` never enables it. The environment variable `C64TEST_REU_EXTRACT_STAGING` (`1`/`true`/`yes`/`on`, read at each call; `snapshot.REU_EXTRACT_STAGING_ENV`) makes `auto` always stage, whatever the device's state: it never takes the file path and writes no config. `method="file"` ignores it.
  - *Who is affected:* anything that extracts a 512 KB or larger REU on Ultimate hardware from the default state: it takes the file path now (one more transient config write, and the file path's C64-side effects listed below), where it staged before. Set `C64TEST_REU_EXTRACT_STAGING=1` to keep the old behaviour (staging) on every device state.
  - *Measured* (`tests/test_reu_extract_auto_live.py`, 3.15a development builds based on upstream master, from Command Interface Disabled, n=3 rounds per size with the first two arms alternating in order, bytes equal in every arm, `Command Interface`, the `C64 and Cartridge Settings` category and the volume's top-level listing equal after every arm; final head, 2026-12-22): at 512 KB `auto` 2.5-3.1 s against staging 4.2-4.3 s on an Ultimate 64 Elite, and 4.28-4.38 s against 4.35-4.48 s on C64 Ultimate hardware (a margin of 0-4%, file ahead in all three rounds, including the staging-first one, but not separated from noise or order at n=3); at 1 MB 3.6-4.9 s against 8.1-8.7 s (Elite) and 6.7-7.0 s against 8.6-8.8 s (C64 Ultimate); at 256 KB the file path is not faster (2.2-2.4 s against 2.2 s on the Elite, 3.0-3.1 s against 2.4 s on C64 Ultimate), so the 512 KB threshold stands. The opt-out arm staged in every round and wrote no config (4.3-4.4 s at 512 KB on the Elite, 4.4 s on C64 Ultimate).
- **`recorded_set_for` chooses among a generation's entry-baseline records by category list, then firmware version, then item counts (#676).** (PR #679) The function is new since v0.15.0 (#641); its `firmware_version` and `item_counts` arguments are optional. Two `cbm` records with the same category list no longer tie to `None` when the version is known, and `BASELINE_RECORDED_CATEGORY_SETS` gains a device-read record `"cbm-1.2.1"` for official C64 Ultimate firmware 1.2.1 (five categories differ from the 1.1.0 record). `BASELINE_NEVER_TOUCH_BY_GENERATION` carries the new key. The entry reset does not use the counts; only the live table comparison does, and it now compares a 1.2.1 device with the 1.2.1 record.
- **`flash_esp` answers the failure popups of upstream GideonZ/1541ultimate PR #1122 (#635).** (PR #682) "File is empty.", "File is truncated.", "Could not read file.", "Could not read segment." and "Flashing Error -7" / "-8" now raise `EspFlashFailedError` (popup answered once with `o`) instead of `RemoteMenuUnexpectedScreenError`; `module_restarted` is now `bool | None`: False for "File is empty." and "File is truncated." (drawn before the module is touched), `None` (unknown) for "Could not read file." (two sites, one after the segments were written), "Could not switch to download mode.", "Could not read header." and "Incorrect signature in file." (firmware-generation dependent). The CLI now deletes the upload after these popups too, since they are `EspFlashFailedError`. Any other unknown popup still raises with no key sent.
- **`run_prg_via_sys` waits 2 s, not 6 s, after `READY.` on an Ultimate 64 (#664).** (PR #684)
  - *What changed:* `execute._U64_POST_READY_SETTLE` is 2.0 (was 6.0). The
    head re-verification and rewrite are unchanged. Measured with
    `scripts/post_ready_settle_probe.py` on an Ultimate 64 Elite and on C64
    Ultimate hardware (3.15a development builds based on upstream master):
    nothing rewrote `$0801/$0802` after the new `READY.` in 60 of 60 trials.
  - *Who is affected:* every `run_prg_via_sys(reset=True)` on an Ultimate: up to 4 s
    faster (a body write longer than 2 s saves less). Firmware not measured is not covered.
  - *What to do:* nothing; `settle_after_ready=` still overrides it.
- **`extract_reu_contents` and `extract_snapshot(include_reu=True)` use the firmware's REU-as-a-file path on Ultimate hardware by default (#607).** (PR #677)
  - *What changed:* `extract_reu_contents` has new keyword-only arguments
    `method="auto"` and `file_timeout=None`; `extract_snapshot` has
    `reu_method="auto"`. On an `Ultimate64Transport`, `auto` has the firmware
    save the REU to a file on the device's storage and fetches it
    (`extract_reu_via_file`) when the REU is at least 512 KB
    (`uci_reu_file.REU_FILE_AUTO_MIN_BYTES`; below it `auto` stages exactly as
    before, so nothing changes for a 128 KB or 256 KB REU) and its
    prerequisites hold: `DeviceLock` held,
    `Command Interface` enabled (or Disabled, which `auto` enables for the save
    and puts back, #678), FTP File Service already enabled, a
    writable volume, the machine at a BASIC prompt, the REU enabled at the
    requested size with `REU Preload Offset` `0 KB`, `Cartridge Preference`
    not `External`. Otherwise it uses the staging window as before and logs
    at INFO which prerequisite failed. Every config item reads the same
    afterwards (`Command Interface` is enabled only for the save, #678); it creates `/<volume>/c64h-reu/`
    and one file in it and removes both again. It does not touch
    `$0800-$87FF` and does not park the CPU. Measured as
    `extract_reu_contents(method="file")` against `method="staging"` on the
    same REU content, n=3 per cell, bytes equal in every run (3.15a
    development builds based on upstream master; C64 Ultimate hardware on its
    wired link): at 512 KB the file path took 2.5-3.5 s against 4.2 s on an
    Ultimate 64 Elite and 4.0-4.2 s against 4.4 s on C64 Ultimate hardware (about 5%, not separated
    from an order effect: every run timed the file first and staging second);
    **at 128 KB it is slower**, 1.7-2.1 s against 1.2 s (Elite) and 2.1-2.5 s
    against 1.25 s (C64 Ultimate), which is why `auto` stages below 512 KB
    (256 KB was not measured, so it stages too; an explicit `method="file"`
    ignores the threshold). A 16 MB file extract took 42.8 s (Elite)
    and 84.2 s (C64 Ultimate), n=1 each, staging not measured at 16 MB. VICE
    and other transports are unchanged.
  - *Who is affected:* callers on Ultimate hardware that extract the REU
    with FTP on (a Disabled Command Interface is enabled for the save, #678). Bytes and length are the same as the staging path
    returns. **What the file path does to the C64 that staging did not:** it
    overwrites `$C000-$C3FF` (the UCI routine's scratch) and does not restore
    it, writes the keyboard buffer (`$0277`, `$C6`) and the UCI registers, and
    types a `SYS` line, so the screen and cursor change. A test that asserts
    the screen or `$C000-$C3FF` after a default extract or snapshot sees that.
    **What it no longer does:** the stash and restore of `$0800-$87FF`, the
    parking of the CPU, the `REUExtractUnstableError` check. It falls back to
    staging when the transport's `MemoryPolicy` would refuse the routine's
    writes, or the machine looks paused or has its IRQ masked (the jiffy
    clock does not advance). It cannot detect a running program that shows
    `READY.` above the cursor. **If the machine is not at a
    prompt and those checks miss it, the call waits for its timeout (120 s or
    more) and then resets the 6510, which ends whatever was running.**
  - *To get the old behaviour:* `extract_reu_contents(..., method="staging")`
    or `extract_snapshot(..., reu_method="staging")`.
- **`_rec_transfer` refuses a transfer that crosses a 512 KB line of the REU
  (#607).** (PR #677) On both bench devices the REC does not carry into the next bank
  there (the part past the line lands 512 KB lower); the helper used to
  program such a range silently. It raises `ValueError` before writing. The
  staging extract's 32 KB banks never cross a line. (A private helper, used
  by the live tests.)
- **The entry baseline now runs by default on the C64 Ultimate's 1.x firmware too (#533).** (PR #673)
  - *What changed:* `BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION["cbm"]` is
    `True`, the same as `ultimate` (owner decision 2026-12-09, so a test
    does not start from a different state depending on which device it
    locked). With neither switch set, `create_manager(backend="u64")` on a
    device graded `cbm` now resets the covered categories
    (`BASELINE_CATEGORIES`) to the firmware's defaults in RAM at lock
    acquire, then asserts `current == default`. `unknown` stays off. The
    manager no longer logs the WARNING it gave when the reset was armed
    explicitly on a `cbm` device; it follows the `ultimate` path, with the
    INFO line naming the generation and what decided it. The network, WiFi,
    SID socket and clock stores are never touched (`BASELINE_NEVER_TOUCH`),
    and every request is bodyless (no `/Temp` cost).
  - *Who is affected:* anyone running tests against a C64 Ultimate (1.x
    firmware) through the manager: config items a previous run left off
    default (ROM file names, volumes, drive and UI settings, ...) are put
    back to the firmware's defaults before the test starts. Cost: the one
    measured run (official 1.2.1, 2026-12-18, #533) made 199 bodyless
    requests per acquire; the duration was not measured, and a suite that
    acquires per test pays it on every test.
  - *What to do:* nothing, if tests expect factory defaults. To keep the
    device's current state, set `U64_BASELINE_ON_ENTRY=0` (or
    `baseline_on_entry=False`, or `[u64] baseline_on_entry = false`).
  - *Evidence:* one run on official 1.2.1 (n=1, over WiFi, the unmodified
    manager path with `U64_BASELINE_ON_ENTRY=1`): 12 items off default
    before, none after; the network, WiFi, SID socket and clock stores
    byte-identical. The flipped default itself has since run on official
    1.2.1 through the transport live test's fixture (#675, two runs,
    2026-12-24), not through the manager. Not measured: the manager on a
    wired link, official 1.1.0.
- **C64 Ultimate firmware 1.2.1 and later grades `writemem_post_safe=True` (#622).** (PR #672)
  - *What changed:* `_CBM_WRITEMEM_FIXED_FROM` is `(1, 2, 1)` instead of `None`.
    On a C64 Ultimate reporting 1.2.1 or later, `DeviceCapabilities` now
    grades `writemem_post_safe=True`, so `write_mem_query_threshold` is 48
    (single POST for larger writes, no chunking in `write_memory`), `/Temp`
    hygiene is not armed, and an unlocked client's attachment-creating
    requests are no longer refused. Below 1.2.1, including 1.1.0 and any
    unmeasured release between, nothing changes. `CbmFixConstantStaleWarning`
    now fires for a release above 1.1.0 and below 1.2.1 (it fired for every
    release above 1.1.0 while the constant was `None`).
  - *Evidence and limits:* one run (n=1, `POST machine:writemem`, factory
    defaults) on an official 1.2.1 image loaded volatile over JTAG, plus a
    string check of the image. The firmware's cleanup is a cap of 10 managed
    files and only while `Temp Auto Cleanup` is on; the grade reads the
    version, not that setting, and files written to `/Temp` by path are never
    covered. Other routes and a flashed unit were not measured.
  - *Who is affected / what to do:* suites on a C64 Ultimate at 1.2.1+ lose the
    harness's `/Temp` sweeps and gain the 48-byte POST path. Keep
    `User Interface Settings` / `Temp Auto Cleanup` on: the harness does not
    read it, and there is no supported way to force the full harness hygiene
    on a post-safe grade (#674, closed as not planned).

- **`DeviceLock(allow_nested=True)` joins a verified lock shell's hold instead of queueing behind it (#661).** (PR #670)
  - *What changed:* an `acquire` with `allow_nested=True` that finds no hold in
    this process checks `lock_shell_holds` (the lockfile's live holder, after
    alias folding, is `C64U_LOCK_PID`, and that PID is an ancestor of this
    process; default lock directory only) and, when the claim verifies, joins
    that hold. Before, a live module run as a child of a lock shell waited
    behind its own parent until the timeout. A claim that does not verify
    queues as before and logs a WARNING once per process and device.
    Joining processes take turns on `<lockfile>.join` (one at a time, with the
    acquire's timeout; a wait that runs out while the shell still holds
    returns `False` after one WARNING and never queues behind the shell), and
    each first join advances the acquire epoch, so the
    `/Temp` ledger treats it as a handover. A joined hold owns no flock and
    never touches the shell's lockfile; the last joined release runs this
    process's `/Temp` drain while the shell still holds the lock.
  - *What a joined child may and may not do:* every lock question it asks
    (`DeviceLock.held_by_this_process`, `held_by_this_process_in_any_dir`, so
    the storage, Remote Menu, tape and UCI gates and the leak-prone refusal) is
    answered by a fresh verification of the shell's claim, so a shell that
    released or died stops its child at the next question (an operation in
    flight is not interrupted). `flash_firmware`, `save_config_item_to_flash`
    and `save_time_zone_to_flash` refuse a joined hold and need a flock this
    process took (new `owned_by_this_process_in_any_dir`, `lock_owned_for`);
    `enable_ftp_service` (a RAM-only write) accepts a freshly verified join.
    A process tree under a lock shell gets one joined process at a time: a
    joined process must not spawn another process that takes the lock while it
    still holds its join (the grandchild fails after one timeout with the same
    WARNING). When the process table cannot be read (`ps` fails) the refusal
    says so instead of "not an ancestor"; behaviour stays fail-closed.
  - *Who is affected:* callers that pass `allow_nested=True` (the live
    fixtures, `tests/conftest.py`'s guard, `create_manager`, `hold_device_lock`)
    when the environment names a lock shell; nobody else. A plain
    `DeviceLock` is unchanged.

- **Harness-typed starts into BASIC begin with SHIFT+RETURN (#658).** (PR #671)
  - *What changed:* `_execute_uci_routine` (every UCI routine), `run_prg_via_sys`,
    the `run_subroutine` trampoline start on an Ultimate, the typed `RUN`/`SYS` of the `Ultimate64Client.run_prg` 404 fallback (`send_text(clean_line=True)`) and the typed `LOAD` of
    `tape_load_and_verify` now type `$8D` first, through the new
    `keyboard.type_command(transport, command)`. Typed keys are appended to the
    BASIC cursor line, so one stray character left by an earlier step (the
    input-route tests tap keys without RETURN) turned `SYS49152` into
    `XSYS49152`: `?SYNTAX  ERROR`, the routine never ran, and the sentinel wait
    timed out (measured 2026-12-16 on 3.15a development builds: 8 of 8 on C64
    Ultimate hardware and 6 of 6 on an Ultimate 64 Elite with one stray
    character, against 0 of 8 and 0 of 6 for the control with RETURN after
    it). SHIFT+RETURN leaves the line without executing it and ends
    quote mode. The keyboard buffer now holds one more byte (a 5-digit `SYS`
    address still fits in 10), and a blank row is added to the screen.
  - *Also:* the `TimeoutError` of a UCI routine now names the last non-blank
    screen rows (read before the reset), so a rejected typed line shows as such.
  - *Who is affected:* code that asserts on the exact keys typed by these
    helpers, or on screen rows right after them. `keyboard.send_text` is
    unchanged. `Ultimate64Client.send_text` gains `clean_line=False` (default
    output unchanged); a fake or override of it with an explicit signature must
    accept `clean_line`, which `run_prg`'s 404 fallback now passes. The package
    root also exports `type_command` and `SHIFT_RETURN`.

- **`HARNESS_SCRATCH` registers `$00AE-$00AF` (#634).** (PR #667)
  - *What changed:* `tape_load_and_verify` zeroes the KERNAL end pointer
    (EAL) from the host, an address the registry omitted. It is now an
    entry owned by `backends.ultimate64_tape.tape_load_and_verify`, non-transient
    (the prior value is not written back and no reset follows to wipe it).
  - *Who is affected:* `MemoryArbiter` with an explicit zero-page `window=`
    no longer returns `$AE/$AF` (`is_free` is False there); `MemoryPolicy.from_prg`
    now warns for a PRG whose load image covers them. The default window starts
    at `$0200`, so default allocations are unchanged. Code that enumerates
    `HARNESS_SCRATCH` sees one more entry.

- **`headless_sid_config(base=...)` keeps every field of `base` (#630).** (PR #665)
  It copied a subset and silently reset the rest (`limit_cycles`,
  `joyport_io_simulation`, the `ethernet*` fields, `event_*`, `seed`,
  `sound_record_*`, `exit_screenshot`, `run_as_root`). It now uses
  `dataclasses.replace`, overriding only `sound`, `sounddev`, `soundarg`,
  `soundrate`, `soundoutput`, `soundvolume` and a copy of `extra_args`. Callers
  that passed a `base` carrying any of those fields now get them. A `base` with
  `ethernet=True` now launches the cartridge in the SID run and may elevate or be
  refused (see `run_as_root`). With `silent=True` a `base` that sets
  `sound_record_driver` or `sound_record_file` now raises `ValueError` (the
  recording would be silence); pass `silent=False` or drop those fields.
- **`ViceInstanceManager` forwards every `ViceConfig` field to its instances (#630).** (PR #665)
  - *What changed:* `_start_instance` rebuilt the config field by field and
    dropped ten: `load_user_config`, `soundvolume`, `event_snapshot_mode`,
    `event_snapshot_dir`, `event_image_include`, `seed`, `sound_record_driver`,
    `sound_record_file`, `exit_screenshot` and `run_as_root`. It now uses
    `dataclasses.replace` on the caller's config, overriding only `port`,
    `text_monitor_port` and a private copy of `extra_args`, so a field added
    later cannot be dropped.
  - *Who is affected:* callers who set any of those ten on a config passed to
    `ViceInstanceManager` or `UnifiedManager(vice_config=...)`: they were silently
    ignored before and now take effect (for example
    `headless_sid_config(silent=True)`'s `-soundvolume 0`). File-valued fields are
    forwarded as given and are not made unique per instance, so several instances
    sharing one path overwrite each other.
  - *What to do:* a file-path field is safe only when the manager runs a single
    instance; leave those fields unset when running instances in parallel.
  - *A run that works today can change:* `run_as_root=False` with ethernet on
    stock VICE used to launch elevated (the flag was dropped) and now raises
    `ViceElevationRequiredError`; `run_as_root=True` without ethernet now goes
    through `sudo -n`, or raises `ViceElevationRequiredError` before launch when
    sudo is not authorised for that binary; `load_user_config=True` now reads the user's vicerc.
- **`BASELINE_RECORDED_CATEGORY_SETS` re-read on 3.15a development builds; a second Ultimate-line record.** (PR #652, PR #666; #641)
  - *What changed:* the `"ultimate"` record is now the Ultimate 64 Elite on a
    3.15a development build based on upstream master (`SoftIEC Drive Settings`
    4 items, `User Interface Settings` 11; totals 154 / 40 / 12 / 206) and a new
    `"ultimate-c64u"` record covers C64 Ultimate hardware on Ultimate-line
    firmware (`Speaker Mixer`, no `Clock Settings`, `U64 Specific Settings` 29;
    167 / 33 / 12 / 212). New `recorded_set_for(generation, categories)`
    selects between them by category list. Records are keyed by name, so
    `BASELINE_NEVER_TOUCH_BY_GENERATION` gained an `"ultimate-c64u"` entry per store.
  - *Who is affected:* code indexing `BASELINE_RECORDED_CATEGORY_SETS["ultimate"]`
    for C64 Ultimate hardware, and anything comparing against the old 3.15
    counts. `apply_factory_baseline` does not read the record and is unchanged.

- **`run_prg_via_sys(reset=True)` no longer matches a prompt from before the reset (#633).** (PR #654)
  - *What changed:* the old screen stays readable for about 2.2 s after the
    reset call while the KERNAL RAM test runs (measured on an Ultimate 64
    Elite and on C64 Ultimate hardware, 3.15a development builds, n=10 each:
    the old `READY.` wait returned after about 45 ms). The function now plants
    a sentinel byte at `$FE` before the reset and accepts `READY.` only once the
    sentinel reads back as zero and the jiffy clock (`$A0-$A2`) is running.
    It makes one extra one-byte write before the reset (declared as a transient
    `HARNESS_SCRATCH` entry; it carries an `override=` reason so a `MemoryPolicy`
    does not refuse it; the override is logged at WARNING under a non-permissive
    policy) and polls the `$A0-$FE` window
    (95 bytes, every 50 ms) while waiting. On timeout it still raises
    `TimeoutError`; the message now says the reset had not finished when that
    was the cause. The boot wait is bounded by `boot_timeout` as before, and a reset
    now takes about 2.3 s on these devices before the program is written.
  - *Who is affected:* callers of `run_prg_via_sys` with the default
    `reset=True`; a transport whose memory reads return zeros for `$A0-$FE`
    (a fake) will now time out, and so will a machine whose reset does not run
    the KERNAL RAM test and start the jiffy clock, such as one with an
    autostart cartridge (unmeasured): the call raises `TimeoutError` after
    `boot_timeout`; pass `reset=False` to run under one.

- **The SocketDMA write fast path verifies only bytes that read back as RAM (#649).** (PR #651) A span ending under BASIC or KERNAL ROM used to compare ROM contents against the tail, fail after `socket_dma_verify_timeout` (2 s) and rewrite over REST. The verify now takes the last up to 16 bytes that lie outside ROM and the I/O window; a span with no such byte is accepted on the in-band barrier alone (an INFO line says the read-back was skipped). Those bytes can lie well before the end of the span (a 44 KiB write at `$5000` verifies the bytes just below `$A000`), so the read-back is a sanity check on that part only and the IDENTIFY barrier is the proof of completion. A readable tail that mismatches still falls back to REST.

- **Three capabilities grade from the version string's letter and from behaviour (#644).** (PR #669)
  - *What changed:* `uci_socket_read_multiblock`, `uci_sockets_close_on_reset` and
    `readmem_rejects_zero_length` were `None` on every Ultimate 3.15+ string. Upstream
    bumped the string to `3.15a` (dddd29b2) after all three landed (#760, #802, #808;
    each an ancestor of the public `v3.15` and `v3.15a` tags), so `from_info` now grades
    `True` for `3.15a` and later letters and for 3.16 and up. The bare `3.15` stays
    `None`: the release candidate that began the line (without the work) and the public
    `v3.15` tag (with it) both report it. On that `None`, `uci_socket_read` now records
    the answer in the client's cached grade after its first read above one block: a whole
    reply longer than 893 bytes sets `True`, `82,PARAMETER(S) OUT OF RANGE` sets `False`
    (new `Ultimate64Client.record_capability()`, restricted to those three names). A fork
    that bumps its string to `3.15a` without the work would be graded wrongly; use
    `overrides=`.
  - *Who is affected:* `uci_socket_read(max_len=894)` is no longer refused on a `3.15a`
    device (it was refused on every 3.15 grade); on the bare `3.15` it is still refused
    until a read above 893 has returned whole. A wrong `True` would let a read of 894
    reach a build without #802, where the 896-byte reply buffer fills exactly, is never
    reported drained, and the routine spins until the timeout reset (source-read only, `network_target.cc` and `command_protocol.vhd`; never measured, and what the device does after that reset is unmeasured). Code that expected
    `None` from these fields on a `3.15a` device now sees `True`.

- **`extract_reu_contents` raises `REUExtractUnstableError` on a staging window that changes during the extract (hardware).** (PR #657)
  - *What changed:* on a transport that does not halt the CPU on access
    (Ultimate hardware) each 32 KB
    bank is now read twice; if the two reads differ the function restores the
    window and raises `REUExtractUnstableError` (new, a `RuntimeError`,
    exported at the package root and from `snapshot`) carrying `bank`,
    `reu_offset`, the first differing `staging_addresses`, their
    `reu_offsets` and `total_differing`. Before, a program writing inside `$0800-$87FF` during the
    extract made it return a silently wrong capture (#648: 10 of 10 extracts
    with a stub incrementing eight window bytes on an Ultimate 64 Elite, 0 of
    10 on an idle machine). Cost measured on that device: one extra window
    read per bank, about 0.26 s per 96 KiB extract (1.11 s against 0.85 s,
    12 each, interleaved). VICE and any other halting transport make no
    second read and are unchanged: the CPU is stopped through both reads, so
    the check could never fire there (a halting transport that cannot park is
    unprotected against writes before the first read).
  - *Who is affected:* callers that extract REU contents on hardware, directly
    or through `extract_snapshot(..., include_reu=True)`, while a program is
    running that writes in the window. Bring the machine to an idle state
    first: `reset()`, wait for the new `READY.`, then settle about 5 s as a
    conservative margin (`$0801/$0802` has been seen zeroed shortly after a
    reset, #216, #664; on
    an Ultimate 64 Elite, a 3.15a development build based on upstream master,
    non-zero bytes written right after the new `READY.` were zeroed at 2.33 s
    after the reset call when written before that instant, 3 of 10 resets,
    and 13 later writes never changed in 10 s; an earlier n=13 sampling that
    pre-set the bytes before the reset could not have seen a same-value
    write; nothing is established for other firmware), or
    pass `check_stable=False` (`extract_snapshot(..., reu_check_stable=False)`,
    new, default `True`) to keep the old behaviour. A passing check does not
    prove the capture clean (a slow or same-value writer slips through). The
    window restore writes back the bytes stashed before the extract, so a
    running program's own writes to the window during the extract are
    rewound, as before.

- **`SocketDMAClient.dma_write` / `dma_load` / `inject_keys` refuse a span past `$FFFF`.** (PR #650)
  - *What changed:* all three raise `ValueError` when `address + len(data)`
    exceeds `$10000` (`inject_keys` counts from `$0277`), before a connection is opened or a byte is sent
    (previously only the start address was checked). `dma_jump` takes a
    two-byte target and writes no data, so it needs no span check. The
    transport's `write_memory` already enforced the same bound.
  - *Docs:* the SocketDMA write fast path (`transport.socket_dma = True`)
    is described as opt-in, default off, throughout README, skill and docs.

- **`CbmFixConstantStaleWarning` message ending changed.** (PR #646)
  - *What changed:* the text no longer refers to a private file. It now ends
    "until then the device keeps being graded leak-prone and its /Temp
    hygiene stays armed." (`backends/u64_capabilities.py`).
  - *Who is affected:* a suite that matches the old ending ("the CLAUDE.md
    hardware-safety clause stays in force."). The warning class, its trigger
    and the rest of the message are unchanged. "Armed" holds by default: a
    client built with `temp_hygiene=False`, with `U64_AUTO_TEMP_GC=0` or with
    an explicit write threshold stays disarmed.

- **`run_prg_via_sys` accepts a PRG body that reaches under ROM** (PR #628; issue
  #532).
  - *What changed:* the parts of the body under BASIC ROM (`$A000-$BFFF`)
    and KERNAL ROM (`$E000-$FFFF`) are written but no longer read back (a
    bank-0 host read sees ROM there, so the check used to raise "program body mismatch
    at $A000"). A WARNING names each skipped range; the rest of the body
    keeps its full check, including a checked span above a skipped one
    (`$9F00-$C100`). The skipped spans are written a second time after the
    post-`READY.` settle window, since the KERNAL RAM test leaves `$55` at
    `$A000` when it runs after the first write (first device run: the byte at
    `$A000`, body offset `$100` in that test, read `$55`). The mechanism was
    measured afterwards (#633): the RAM test runs before the screen is
    cleared, and the old prompt stays readable about 2.19 s after the reset
    call, so a `READY.` wait matched it; `reset=True` now waits for the
    reset to finish before the first write, and the second write is defence
    in depth. The wait is also applied to a body that starts under
    ROM. A body that touches the I/O window `$D000-$DFFF` is
    refused with `ValueError` before any config PUT, reset or write. Bodies
    entirely below `$A000` behave as before. The spans under ROM are
    written twice (extra query-string PUTs only, no new `/Temp`
    attachment); the chunking is unchanged.
  - *Who is affected:* callers whose PRG reaches `$A000` or above (they
    used to get `TransportError`), and any that relied on a body in
    `$D000-$DFFF` raising `TransportError` at read-back (now `ValueError`,
    earlier).
  - *Known limit on VICE:* the skip is a choice there, not a necessity: the
    monitor has a `ram` bank that could verify the RAM under ROM, but the
    transport reads bank 0 only and this is not implemented.
  - *Device record:* `tests/test_run_prg_via_sys_rom_shadow_live.py` is the
    opt-in run that the skipped bytes land in the RAM under ROM (BASIC,
    KERNAL and reset legs, per-run random payload, and a check that the host
    really reads ROM there). On a U64 Elite (3.15a development build,
    2026-12-14) it failed once at an early head (the byte at `$A000` read
    `$55`), passed 3 of 3 at the next head, and passed 3 of 3 on the final
    head including the leg for a body starting at `$A000` with a reset.
    Unpaired; the cause was measured separately (#633). Not run on C64
    Ultimate hardware.

- **`inject_joystick` on VICE now works, and needs
  `ViceConfig(joyport_io_simulation=...)`** (PR #629; issue #558).
  - *What changed:* on VICE 3.10 the call never reached the CIA: the binary
    monitor's `JOYPORT_SET` takes a 0-based port (harness port 2 was refused
    with error 0x01 and port 1 landed on port 2), writes a device that is not
    attached by default, takes raw active-low lines, and refuses values
    above 0xFF. `BinaryViceTransport.inject_joystick` now translates the
    port, inverts bits 0-4 so the documented active-high contract holds
    (port 2 is read at `$DC00`, port 1 at `$DC01`), refuses a value outside
    `0..0xFF` with `ValueError` before sending, and raises the new
    `ViceJoyportNotAttachedError` (a `TransportError`, in
    `backends.vice_binary`, not a root export) when the port's
    `JoyPortNDevice` resource is not the I/O-simulation device. The new
    option takes `False` (default, argv unchanged), a collection of ports
    such as `(2,)` or `(1, 2)`, or `True` (both); only those ports get
    `-controlport<N>device 37`, and an unlisted port raises. A bad value
    raises `ValueError` at config time. It is never attached behind the
    caller's back. `ViceInstanceManager` releases the attached ports to idle
    and resumes the machine after connecting (the device powers up with
    every line low); a hand-launched `ViceProcess` must call
    `inject_joystick(N, 0)` for each attached port itself. The manager does
    not retry a missing-device error (it is deterministic: `extra_args` or
    a user config re-set the device).
  - *Who is affected:* anyone calling `inject_joystick` on VICE (it was a
    silent no-op or an error before; a u16 value such as `0xABCD` was
    accepted and is now refused).
  - *What to do:* launch with `joyport_io_simulation=(2,)` unless port 1 is
    needed. Attaching port 1 makes the guest's keyboard matrix scan see keys
    held (VICE ANDs the device's zero bits 5-7 into every `$DC01` read;
    measured on VICE 3.10: `$CB=$3F`, `$028D=$03`, charset toggled;
    `send_text` still works because it uses the keyboard buffer). Port 2
    alone is clean. An attached port also stops host keyboard-as-joystick
    input. Bits 5-7 of `value` are dropped on VICE and written on the U64.
- **The device alias map is built with the normaliser each caller passes** (PR #627)
  (issue #602).
  - *What changed:* `configured_spellings`, `configured_unique_id` and
    `fold_alias` in `backends/device_aliases.py` used to build the map once
    per process with the first caller's `normalize` and ignore every later
    caller's. The file and environment are still read once per process,
    but each distinct normaliser now gets the map built from them with
    that normaliser (kept by the callable's identity, at most eight at a
    time, so an unhashable callable still works), so keys are never in
    another caller's convention. A configuration that fails to build on
    the first read is not frozen, so a corrected file is picked up by the
    next call. A listing that conflicts only under one normaliser raises
    `DeviceAliasConfigError` for that normaliser only; a conflict that a
    later caller's normaliser creates persists until a new process.
  - *Who is affected:* callers that pass a normaliser other than
    `normalize_device_host` or the spelling-only one (the in-repo callers
    all pass those two, which give identical maps). `bound_device_id` and
    `lock_shell_holds` take a `normalize=` and see no change.
  - *What to do:* nothing.
- **`scripts/volatile_load.py` refuses a C64 Ultimate load whose host-side
  prerequisites are missing before it takes the `DeviceLock`** (PR #625; issue #591).
  `volatile_load`, `volatile_restore` and `volatile_session` (and the CLI,
  exit 2) now find, in their pre-flight, a missing pyserial, an adapter that
  is not found at the bound USB location (or a `JTAG_PORT` naming another
  port, or a port that is not there), an unset or wrong `ESP_JTAG_DIR`, and a
  `.bit` that is not the pinned file or not for the C64 Ultimate's FPGA.
  Before, `volatile_load` found each of them only inside `jtag_load`, after
  it had taken the lock and read `/v1/info` (one read, three 2 s apart when
  the device did not answer). The dry run already refused through
  `jtag_load`'s dry run without a lock; only where it refuses changed.
  U64-line loads are unaffected.
- **Unlocked-refusal messages name the deliberate disarm; the VICE probe
  script checks the BPF attach** (PR #623; issues #541, #538 docs only).
  - *What changed:* the `Ultimate64TempHygieneError` raised for a process
    that holds no `DeviceLock` on a leak-prone device now names both
    `temp_hygiene=False` and `U64_AUTO_TEMP_GC=0` (the latter is ignored by a
    client built with `temp_hygiene=True`); the free `liveness_probe`'s
    refusal names only `U64_AUTO_TEMP_GC=0`, its only disarm. When either
    refusal fires is unchanged. `scripts/probe-vice-feth.sh` now fails, with
    a diagnosis, when `netstat -B` shows no descriptor bound to the feth
    interface for VICE or its sudo children, and when `netstat -B` itself is
    unusable.
  - *Who is affected / what to do:* only code that matches the message text,
    and runs of the probe script, which can now exit 1 where they used to
    pass. Read the new `[fail]` line; it says whether the cause is BPF
    access or `netstat`.

- **`scripts/run_parallel_sha256.py` takes its external project path from
  `C64_CRYPTO_ROOT`** (PR #615, issue #580). It used to hard-code a
  home-directory path. Set `C64_CRYPTO_ROOT` to your c64-aes256-ecdsa
  checkout before running it; without it the script exits with status 1 and
  an error message, as it also does when the variable is not a checkout
  (no `tools/test_sha256_direct.py` under it). The three VICE probe scripts
  (`jsr_mid_irq_occupancy_probe.py`, `vice_raster_hold_probe.py`,
  `vice_stall_probe.py`) now derive the repository path from their own
  location.
- **`scripts/validate_ping.py` calls routines through `execute.jsr`** (PR #624,
  issue #597). Its private `_jsr` restored nothing after a call; the script now
  gets `jsr()`'s default `preserve_state=True`, so the CPU is left where the
  monitor halted it (PC/SP/FL/A/X/Y written back). Same trampoline address and
  timeout error. Behaviour change: the two `rx_only` waits are 30 s, not 15 s,
  because the routine's RX countdown runs ~16.9 s on PAL; a quiet wire now
  prints "RX timeout" instead of ending in a `TimeoutError` traceback.
  Linux-only script; nothing to do.
- **`warn_unlocked_client` and `advisory_lock_check` accept a lock shell's
  hold** (PR #620; issue #590).
  - *What changed:* the construct-time "unlocked client" WARNING (#194) and
    the destructive-call check (#136) no longer treat a verified
    `C64U_LOCK_PID` lock shell (`lock_shell_holds(host)`) as a colliding
    holder (the check excuses only a holder whose PID is the shell's). Under `U64_REQUIRE_DEVICE_LOCK=1` the check no longer raises
    `DeviceLockContentionError` for the shell's own child. A claim that does
    not verify, or any error while checking it, still gets the warning (and
    the raise). The `/Temp` hygiene refusal is unchanged.
  - *Who is affected:* scripts run as a child of a lock shell, which used to
    be told they were about to collide with their own shell, or refused
    under `U64_REQUIRE_DEVICE_LOCK=1`. Nothing to do.

- **`jsr()` restores `A`/`X`/`Y` by default** (PR #598, 52f299e; issue
  #556).
  - *What changed:* `jsr(preserve_state=True)`, the default since 0.13.0,
    now writes the pre-call `A`, `X` and `Y` back together with `PC`, `SP`
    and the status register once the routine returns, so the interrupted
    program resumes with the CPU register file it was halted with.
    `run_subroutine()` on VICE inherits this. Only the register file is
    put back. Not undone: the trampoline bytes, memory the routine wrote,
    the two stack bytes the trampoline's `JSR` pushed below `SP`, the time
    that passed while the routine ran, and any interrupt serviced
    meanwhile. Nothing is restored on a timeout. The returned dict is
    still the routine's registers.
  - *Who is affected:* code that reads a routine's result off the machine
    after a default `jsr()` (for example `transport.read_registers()["A"]`)
    and not from the returned dict, and code that relies on the routine's
    `A`/`X`/`Y` reaching whatever runs next, a second `jsr()` that takes
    its argument from the first one's registers included.
  - *What to do:* read results from the dict `jsr()` returns, or pass
    `preserve_state=False` where the routine's registers must carry over.
- **The alias-map readers no longer hang on `normalize_device_host`** (PR
  #601, 7ec3e9d; issue #557).
  - *What changed:* `configured_spellings`, `configured_unique_id` and
    `fold_alias` in `backends/device_aliases.py` used to hang when given
    `normalize_device_host` on the first read of the device alias map in a
    process. The map is now read outside its cache lock and published
    under it. It is still fixed once per process; threads that race the
    very first read may each read the file, and the first complete map is
    the one every thread gets.
  - *Who is affected:* callers of these three functions, and anyone who
    worked around the hang.
  - *What to do:* pass `normalize_device_host`; a workaround is no longer
    needed. See `docs/device_locking.md` § "Multi-interface devices".
- **`scripts/ram_run_u64.py` and the `flash_esp` CLI honour a lock shell**
  (PR #587, 9548e9c).
  - *What changed:* a process whose ancestor holds the device's `DeviceLock`
    and exports `C64U_LOCK_PID` / `C64U_LOCK_HOST` (a "lock shell") is now
    accepted by the storage helpers, the Remote Menu driver and
    `read_wifi_ident`, not only by the bench scripts. `ram_run_u64.py` used
    to refuse whenever `C64U_LOCK_PID` was set; it now runs under a verified
    shell and joins a lock its own process already holds. A claim that
    cannot be verified (another holder, no holder, not an ancestor, another
    host) is refused before anything is sent. The `flash_esp` CLI used to
    ignore such a claim and upload; it now exits 2 first.
  - *Not changed:* `flash_firmware` and `save_config_item_to_flash` still
    need a lock this process took itself. `Ultimate64Client`'s `/Temp`
    hygiene needs the lock held in this process, or a lock shell's hold
    joined with `DeviceLock(allow_nested=True)` (PR #670, above).
  - *Who is affected:* wrappers that run these tools as children of a
    process holding the lock, and anything that sets `C64U_LOCK_PID` without
    holding it.
  - *What to do:* export both variables only from the process that holds
    the lock. See `docs/device_locking.md` § "Lock shells".
  - *Also* (PR #587, PR #670): the refusal messages of the storage helpers,
    the Remote Menu driver, `read_wifi_ident`, `enable_ftp_service`,
    `flash_firmware` and `save_config_item_to_flash` changed wording (a lock
    shell claim that does not count now says why). The exception types are
    unchanged; only code that matches the text is affected.
- **New `bench.toml` keys are refused by older checkouts** (PR #586,
  8b1b5d9; PR #588, 0a21ce6).
  - *What changed:* the bench-script bindings file gained the
    `jtag_blaster_*` keys and the `volatile_baseline_*` keys. The loader
    refuses a device table with a key it does not know, so a harness tree
    from before these PRs refuses the whole file once it carries them.
  - *Who is affected:* a machine where an older checkout (v0.15.0 included)
    and a newer one read the same `bench.toml`.
  - *What to do:* add the keys only when every tree reading the file knows
    them, or point the older tree at its own file with
    `C64_BENCH_BINDINGS_FILE`. See `docs/firmware_flashing.md`.
- **Test gate: the hard-coded-host scan reads the local alias map** (PR
  #581, 26b454c).
  - *What changed:* `tests/test_u64_runner_script_gates.py` no longer keeps
    its list of denied device addresses in the file. It reads them from the
    local device alias map. With no map the check skips with a reason;
    `C64_REQUIRE_DEVICE_MAP=1` makes that a failure. A map that is refused
    or lists nothing fails either way; a map that lists only hostnames
    skips either way.
  - *Who is affected:* anyone running the suite on a machine without an
    alias map and counting skips.
  - *What to do:* nothing, or set `C64_REQUIRE_DEVICE_MAP=1` where the
    check must run. See `docs/development.md` § "Live test gates".

- **`scripts/power_outlet.py cycle` exits 3 when a U64-line board stays
  off** (PR #595, 1432377).
  - *What changed:* after the outlet is switched back on, a board of the
    Ultimate 64 line that does not answer within the wait is reported as
    the expected outcome: the command prints the record with result
    `off-awaiting-button` and exits 3, and `outlet_cycle()` raises
    `OutletStaysOffError` (a subclass of `OutletError`). It used to end as
    a failed cycle, exit 2. The record gains `expect_off_until_button`.
    The timeout error from `jtag_load.wait_info` gains `last_info`. In
    this script a `DeviceLock` timeout still exits 2.
  - *Who is affected:* automation that reads this command's exit code or
    record. Code that catches `OutletError` still catches the new error.
  - *What to do:* treat 3 as "power is on at the outlet, the board needs
    its power button", and 2 as refused or failed. See
    `docs/firmware_flashing.md`.
- **Test gate: the bridge-cleanup live tests skip on a machine that is in
  use** (PR #600; issue #554).
  - *What changed:* `tests/test_cleanup_vice_ports_macos_live.py` and
    `tests/test_cleanup_vice_ports_live.py` (`BRIDGE_CLEANUP_LIVE=1`) used
    to run the bridge setup script and then the cleanup script
    unconditionally. They now skip before setup, having run nothing, when
    any of the bridge interfaces already exists (macOS `feth0`, `feth1`,
    `bridge10`; Linux `tap-c64-0`, `tap-c64-1`, `br-c64`), when a rig
    process is alive (macOS: a pid file under `/var/run/c64-harness` names
    a live process, or cannot be read; Linux: a `dnsmasq` bound to the
    test interfaces), when a VICE they did not start listens in the port
    ranges the cleanup script scans, or when the ranges read from that
    script cannot be read or do not cover the harness's configured VICE
    port range. If a rig process or a foreign listener appears after
    setup, the test fails without running the cleanup and leaves the
    bridge up. On exit the tests stop only the VICEs they started and run
    the teardown script, which removes the interfaces, only if they set
    the bridge up; they no longer run the cleanup script a second time.
    The scripts themselves are unchanged.
  - *Who is affected:* anyone who runs these two live tests on a shared
    machine, or who expects them to run while a bridge, a rig or another
    VICE is up.
  - *What to do:* run them on a quiet machine with the bridge down. The
    skip or failure reason names the blocker. After a failure that left
    the bridge up, take it down by hand once the other user is done. See
    `docs/development.md` § "Live test gates".

- **Test gate: the turbo-contract and capability live tests key on what the
  device reports, not on its product string** (PR #653, issue #642).
  - *What changed:* `tests/test_turbo_contract_live.py` took its speeds from
    a table of product strings and skipped a product it did not list (C64
    Ultimate hardware on an Ultimate-line build reports `Ultimate 64-II`). It
    now takes them from the device's probed CPU Speed presets: it skips when
    they cannot be read and **fails** when the device offers both 5 and 64
    MHz. `TestSocketLifetime` in `tests/test_u64_capabilities_live.py` ran on
    an `Ultimate 64 Elite` only; it now runs on any post-safe Ultimate-line
    device (it enables the Command Interface and resets the C64, and still
    needs `U64_ALLOW_MUTATE`).
  - *Who is affected:* anyone running those live modules against hardware
    they used to skip.

- **`scripts/power_outlet.py`: the message refusing a graceful cycle of a
  C64 Ultimate, and its log line, changed wording** (PR #646). They name the
  reason (a poweroff stores last-state OFF) instead of a rule number. The
  refusal and the exit code are unchanged.

### Additions

- **The other fake Remote Menu tests no longer depend on the machine's load
  either.** (PR #703) Test code only. For a session connected to
  `tests/remote_menu_fake.py`, the clock inside the driver's `drain` now stands
  still while the fake still owes that session something, so a late fake thread
  is no longer read as the end of a redraw. The driver's `drain` runs
  unchanged. Four `run_update` probe tests in
  `tests/test_ultimate64_remote_menu.py` also get a longer wall-clock budget,
  or measure from the driver's ENTER. New tests stall the fake's threads on
  purpose, so a clock that stops working fails the suite without any load, and
  delay the fake's answers past `idle_gap`, so a driver that stops waiting up
  to `first_byte_timeout` for one is caught. A stopped fake no longer counts as
  owing a session anything.

- **The ESP32 flash tests no longer depend on the machine's load.** (PR #700) Test
  code only; nothing in the package changed. `tests/test_flash_esp.py` now reads
  the fake Remote Menu in lockstep (`lockstep()` in `tests/remote_menu_fake.py`)
  instead of ending a redraw on 30 ms of silence, and the ident test also fails
  on any connection made between the flash's ENTER and its popup being answered. Every test
  in that module now also fails if the driver closes a session without reading
  after its last key.

- **`power_cycle_via_menu(client)`: power cycle a device through its Remote Menu (#639).** (PR #696)
  - Presses the task menu's "Power Cycle" item (C64 Ultimate and other `U64 == 2` builds; the U64 Elite has none) under the `DeviceLock`, with one ENTER after the highlight is read back, and returns only after REST stopped answering and then answered with the same `unique_id`. A real restart, unlike `reboot()`: flash is reloaded into RAM and `/Temp` is emptied.
  - Usable as `restart_from_flash` of `save_time_zone_to_flash` through `functools.partial`.
  - `dry_run=True` stops after the highlight read-back and sends no ENTER. The client passed in is re-graded after the restart (`Ultimate64Client.regrade_after_power_cycle`); other clients of the device must be rebuilt. After a failed cycle, `close()` and lock release sweep `/Temp` only if a probe finds the same `unique_id` still needing it.
  - As a zone-save restart step, an identity mismatch raises `TimeZoneDeviceChangedError` and nothing more is written.
  - New package-root names: `power_cycle_via_menu`, `PowerCycleResult`, `PowerCycleError`, `PowerCycleAuthError`, `PowerCycleItemNotFoundError`, `PowerCycleHighlightError`, `PowerCycleNotProvenError`, `PowerCycleNoReturnError`, `PowerCycleIdentityError`. `run_task` and `TASK_CATEGORIES` are unchanged.
  - Tested against a fake. The dry run and one real power cycle passed on a C64 Ultimate on a 3.15a development build ("C64 Machine" menu layout, REST outage 12.0 s, n=1); the official 1.2.1 "Power & Reset" layout is untested.

- `uci_set_device_time`, `DeviceTimeSetResult`, `DeviceTimeError`, `DeviceTimeMismatchError`, `DeviceTimeOffsetError` (#638): set the device clock through UCI DOS `SET_TIME` from an aware datetime, converted to the device's zone, verified by the reply and a second read; an error of about an hour (the reported daylight-saving defect on C64 Ultimate hardware) raises `DeviceTimeOffsetError`. The result carries `sntp_enabled`: with SNTP on a later reply overwrites the set; see the module docstring. (PR #685)
- `extract_reu_via_file`, `reu_file_timeout`, `REUFileUnavailableError`, `REU_EXTRACT_DIR` (#607). `reu_save_to_file` /
  `reu_load_from_file` take `timeout=None`, meaning
  `reu_file_timeout(REU size)` = `max(120, 60 + 10 * MiB)` seconds (120 s up
  to 6 MB, 220 s at 16 MB). It bounds the firmware's command only, not the FTP
  transfer. `uci_reu_load` / `uci_reu_save` default to 120.0. (PR #677)
- **New `sweep_stale_vice_rc_files()` and `cleanup_vice_ports.py --sweep-rc-files` remove rc files a killed launcher left behind (#636).** (PR #668)
  - *What changed:* `ViceProcess` writes its ethernet rc file under the user's temp directory (on macOS `/var/folders/.../T/`), while the root bridge scripts sweep only `/tmp`, so a launcher killed before `stop()` (the watchdog does not remove the file) left it for good. The scripts are unchanged, because root must not delete by path in a user-owned directory. The new user-side function (in `backends/vice_lifecycle.py`) and the opt-in CLI flag remove leftovers: regular files named `vice_eth_*.rc`, owned by the caller, at least 60 s old, not named on any running process's command line; it refuses to run as root and deletes nothing when the process listing fails or is empty.
  - *Who is affected:* nobody unless they call it (exit codes 4 and 5 of the flag are new); nothing runs it automatically.

- `c64_test_harness.input_tap_observer` (#605): a C64-side observer for the width and spacing of a firmware input tap. `build_tap_observer` assembles a 6502 routine that, with interrupts masked, stamps the falling and rising edge of a CIA1 line with CIA2 timers A+B (24-bit cycle counter, no zero page, state restored); `observe_taps` arms it, sends the taps through a callable, reads nothing while they play and decodes widths, gaps and an upper bound on request-to-edge time; `decode_tap_result` and `keyboard_matrix_line` are the pieces. Live module `tests/test_input_tap_observer_live.py` (`INPUT_ROUTE_LIVE=1`; resets the machine). Measured on an Ultimate 64 Elite on a 3.15a development build based on upstream master: joystick tap 0.19-18.4 ms, keyboard tap about 40 ms. The live module also passed on C64 Ultimate hardware (3.15a development build, 2026-12-16, 2 tests); its widths there are not recorded. (PR #656)
- **`send_input_events` / `mouse_*` raise `Ultimate64InputMouseUnsupportedError`
  on firmware whose input route has no mouse events** (PR #662; #605). It is an
  `Ultimate64Error` subclass, exported from the package root (`status` 400),
  raised for a batch holding a mouse event that the device refuses with HTTP
  400, saying the event `kind` must be one of kinds that do not include
  `mouse`. Any other 400 is a plain `Ultimate64Error`. Measured 2026-12-16
  (UTC) on an Ultimate 64 Elite running a build of the upstream v3.15a tag
  source (not the shipped binary): keyboard, joystick and `release_all` work,
  a mouse event is refused. The mouse live tests skip when the state has no
  `mouse` member, and one live test checks the error on such firmware.
- **Mouse events on the firmware input route** (PR #655; issue #605,
  `backends/ultimate64_input.py`). `send_input_events` takes `mouse` events, with
  `client.mouse_press` / `mouse_release` / `mouse_tap` / `mouse_move` /
  `mouse_wheel` / `mouse_path`, builders `mouse_buttons_event` /
  `mouse_move_event` / `mouse_wheel_event` / `mouse_path_event`, read-back
  helpers `mouse_position_delta`, `decode_cia_mouse_buttons`,
  `mouse_inputs_held`, `mouse_pending`, and constants `MOUSE_*`. Measured on
  an Ultimate 64 Elite and C64 Ultimate hardware (3.15a development builds
  based on upstream master, defaults): the virtual mouse is on control port 1;
  `left` / `right` / `middle` pull fire / up / down; POT reads
  `(2 * position) & $7F`, Y inverted, one position that `release_all` does not
  reset (compare changes, not values); the POST answers before the queue
  drains (`mouse.pending`).
- **Device time zone helpers and a guarded flash save of the zone** (PR #632; issue
  #631, `backends/ultimate64_time.py`, 14 root exports:
  `RECOMMENDED_UTC_TIME_ZONE`, `TIME_ZONE_CATEGORY`, `TIME_ZONE_ITEM`,
  `get_time_zone`, `set_time_zone`, `time_zone`, `uci_get_device_time`,
  `save_time_zone_to_flash`, `TimeZoneSaveResult`, `TimeZoneSaveError`,
  `TimeZoneSaveRefusedError`, `TimeZoneSaveVerifyError`,
  `TimeZoneDeviceChangedError`, `TimeZoneRestartNotObservedError`).
  `get_time_zone`,
  `set_time_zone` (validated against the device's own list) and the
  `time_zone(client, zone)` context manager (restores what it found, never
  masks the body's exception) are bodyless per-item config calls.
  `RECOMMENDED_UTC_TIME_ZONE` is `"Iceland"` (UTC+0 with no daylight saving
  at upstream master, December 2026; there is no `UTC` entry; the zone table
  was rewritten upstream in October 2026, so older builds are not
  established). `uci_get_device_time(transport)` reads the clock through UCI
  DOS `GET_TIME` (2026-12-14, 3.15a development builds: passed on a U64 Elite; on C64 Ultimate hardware it timed out once at an early head, then passed on both hardware models once the live test enabled the Command Interface, reset to BASIC and settled first (which of the two open causes it was is not established)). `save_time_zone_to_flash(client,
  zone, *, restart_from_flash, dry_run=False)` is a second, narrow exception
  to "nothing saves to flash": the caller supplies the restart
  (`power_cycle_via_menu`, PR #696, is one where the device's menu has a
  Power Cycle item); each restart is proven with a marker zone, the device's
  `unique_id` is checked after every wait, only bodyless config requests are
  sent, the `Network Settings` category alone is saved, and the zone is read
  back after a second observed restart. Failures after the save verb was
  sent carry `save_issued=True`. `save_config_item_to_flash` is unchanged.
  Measured 2026-12-14 on 3.15a development builds only, two hardware models,
  one firmware generation (a U64 Elite and C64 Ultimate hardware, which reported product "Ultimate 64-II"
  on that build): the zone helpers and the save (dry run, then real, three
  restarts each, read back and `unique_id` unchanged) passed on both. Official
  1.x firmware is not measured.
- `.claude/skills/c64-test/EXPORTS.md`: a generated list of every root export
  (name in `c64_test_harness.__all__`: kind, defining module, one-line
  summary), written by `scripts/gen_exports_table.py --write` (`--check`
  reports a stale file; a test fails when its list of names differs from
  `__all__`). No behaviour change. (PR #626)
- `run_prg_via_sys`'s body read-back refusal now reports how much differs (issue
  #540, diagnostic half): the number of differing bytes, the first and last
  differing address and a few expected/got bytes at the first difference,
  also as `mismatch_count`, `mismatch_first`, `mismatch_last`,
  `mismatch_expected`, `mismatch_got` and `mismatch_read_length` on the
  `TransportError`; a short read says "read back X of Y bytes". Type and
  the leading message text are unchanged. (PR #617)
- `bound_device_id(host, *, normalize=None)` (package root and
  `backends.device_lock`; issue #592): the upper-case `unique_id` the
  offline alias map binds a host to, or `None` for an unlisted host. No
  device traffic. The bench scripts (`jtag_load`, `ram_run_u64`,
  `blaster_load_u64`, `volatile_load`, `power_outlet`) now resolve a host
  through it instead of six separate copies (`scripts/_u64_host.py` keeps
  one fallback for a harness tree from before #592, pinned to the helper by
  a test); their errors are unchanged, except that the empty spelling
  `uid-` is now unbound (`None`; it returned `''`), so `volatile_restore`
  on it reports stage `binding` where it reported `baseline`. A spelling
  already of the form `uid-<id>` passes through whether or not the map
  lists it. A script run with `C64_HARNESS_SRC` naming a harness tree from
  before this helper (v0.15.0 included) still imports and computes the same
  answer itself (`scripts/_u64_host.py`). (PR #619)
- The REU to and from a file on an Ultimate's storage, through the UCI
  control target's `LOAD_REU` / `SAVE_REU` (issue #607): `build_reu_load`,
  `build_reu_save`, `uci_reu_load`, `uci_reu_save` (`UCIReuReply`,
  `UCIReuError`, `CTRL_CMD_LOAD_REU`, `CTRL_CMD_SAVE_REU`), and
  `reu_save_to_file` / `reu_load_from_file` (`Ultimate64ReuFileError`,
  `reu_backup_path`, `REU_IMAGE_PATH_MAX`), which point the firmware's
  `REU Preload Image` config item at the file for the call and move the
  file with `storage_*`. Built from the firmware source. Live module
  `tests/test_uci_reu_file_live.py` (`UCI_REU_FILE_LIVE=1`,
  `UCI_REU_FILE_DIR`, `U64_ALLOW_MUTATE=1`): run on an Ultimate 64 Elite
  running upstream GideonZ/1541ultimate master 9709c50b2 unmodified (it
  reports 3.15a), 2026-11-30, n=2 runs, all passed and none skipped, with a
  128 KB REU; later also on C64 Ultimate hardware (2026-12-19, 3.15a
  development build), with sizes from 128 KB to 16 MB on the two devices
  (#607). Not run on a released firmware build or with a non-zero
  `REU Preload Offset`. `extract_reu_contents` and `extract_snapshot` use
  this path by default since PR #677 (see "Behaviour changes"). See
  `docs/uci_networking.md` § "The REU to and from a file". (PR #610)
- The firmware input route, `GET` / `POST /v1/machine:input` (PR #608, issue #605;
  upstream GideonZ/1541ultimate#698), on `Ultimate64Client`:
  `get_input_state`, `send_input_events`, `joystick_press` /
  `joystick_release` / `joystick_tap` (ports 1 and 2; up, down, left, right,
  fire, fire2, fire3), `keyboard_press` / `keyboard_release` /
  `keyboard_tap` (named matrix keys and `restore`) and `input_release_all`.
  By source, keyboard events go to the Ultimate menu while it is open, not
  to the C64.
  Batches are validated locally (`ValueError`, nothing sent). A firmware
  build without the route raises `Ultimate64RouteUnavailableError` (the
  #606 error, by the same test: a 404 without the API's JSON envelope; on
  the POST it is confirmed with one bodyless GET, so a degraded POST path
  is not called a missing route). Hardware without the block that drives
  the lines (HTTP 501) raises the new `Ultimate64InputUnavailableError`,
  which is not a subclass of it. `Ultimate64RouteUnavailableError` now
  survives pickling. New module
  `c64_test_harness.backends.ultimate64_input` with the vocabulary, event
  builders, `input_session` (a context manager that sends `release_all` on
  entry and exit, because a press persists on the device until released),
  `input_release_all_or_reset` (release, or reset the machine when the
  release is refused: for teardown, and only while this process holds the
  device's `DeviceLock`),
  and the read-backs `read_joystick_cia` (`$DC00`/`$DC01`) and
  `read_joystick_pots` (SID POT X/Y per port) with `decode_pot_buttons`.
  Package-root exports: `Ultimate64InputUnavailableError`, `input_session`,
  `read_joystick_cia`, `read_joystick_pots`, `JoystickCiaRead`. The POST is
  counted as a `/Temp` attachment, so on leak-prone firmware it needs the
  `DeviceLock` like every body-carrying call. Mouse events are a separate
  entry above. Live module `tests/test_input_route_live.py`
  (`INPUT_ROUTE_LIVE=1`): run on an Ultimate 64 Elite running upstream
  GideonZ/1541ultimate master 9709c50b2 unmodified (it reports 3.15a),
  2026-11-30, n=2 runs, all passed and none skipped. Later runs: C64
  Ultimate hardware on a 3.15a development build (2026-12-16, 41 passed, 1
  skipped, PR #662), and the released v3.15a application loaded into RAM on
  an Ultimate 64 Elite (2026-12-23, no failures; the mouse tests skip, PR
  #689). Swapped ports were measured by hand on both (PR #660), not by this
  module. Not run against a build without the route. `inject_joystick` is
  unchanged.
- `Ultimate64Client.get_menu_screen()` and `get_heap_stats()` (PR #609,
  landed through #608; issue #606): `GET /v1/machine:menu_screen` as a `MenuScreen` (the Ultimate
  menu's 40 by 25 character and colour cells, with decoded text rows), or
  `None` while the firmware has no menu screen to return, and
  `GET /v1/machine:heap` as `HeapStats(free, min_ever_free, total)`. Both
  are bodyless GETs and cost no `/Temp` attachment. A build without the
  route raises the new `Ultimate64RouteUnavailableError` (an
  `Ultimate64Error`), told apart from the menu route's own 404 by the
  response body. All three names are package-root exports. Both routes are
  in firmware v3.15 (upstream GideonZ/1541ultimate #703 and #766), so the
  error means older firmware. `HeapStats.free` does not reflect `/Temp`
  occupancy. Response shapes are read from upstream firmware source; the
  live module
  `tests/test_menu_screen_heap_live.py` (`MENU_HEAP_LIVE=1`) ran on an
  Ultimate 64 Elite running upstream master 9709c50b2 unmodified,
  2026-11-30, n=2 runs, all passed and none skipped (heap figures ordered;
  the menu screen followed the menu button with Interface Type Freeze).
  Not run on a C64 Ultimate, a released firmware build, the Overlay
  interface type, or a build without the routes.
- `scripts/blaster_load_u64.py`: a volatile (no flash write) reload of a
  U64-line application over JTAG through a USB-Blaster-compatible adapter
  (PR #586).
- `scripts/volatile_load.py`: one volatile firmware load for both Ultimate
  products, with `volatile_load`, `volatile_restore` and `volatile_session`
  (PR #588).
- Examples, docs and test fixtures use documentation addresses or
  `<device>` / `<host>` placeholders (PR #581).
- Tape on an Ultimate, driven through the Telnet Remote Menu (PR #589,
  issue #584): `tape_require_supported`, `tape_status`,
  `tape_capture` (a context manager, `TapeCaptureSession`: it records the
  cassette write line to a named `.tap`, starting on entry and finishing on
  exit on one Remote Menu session that stays open in between, because of
  GideonZ/1541ultimate#1166, and is closed only once nothing records
  behind it; a session that is gone raises `TapeCaptureSessionLostError`,
  one the driver cannot drive further is left open and raises
  `TapeCaptureSessionStuckError`, and no other session finishes for either
  (`tape_capture_in_progress(host)` returns a capture this process still
  holds; two recovery calls live in `c64_test_harness.backends.ultimate64_tape`
  only and are not package-root exports: `tape_abandon_left_open(host)` and
  the driver method `Ultimate64TapeMenu.finish_orphaned_capture()`); the
  recorder's "Error during tape capture." popup is answered and raised as
  `TapeCaptureFailedError`), `tape_play` / `tape_stop`, and
  `tape_load_and_verify` (type `LOAD`, start the tape, wait the load out,
  check the program), with `Ultimate64TapeMenu`, the result types
  `TapeStatus`, `TapeCaptureResult`, `TapePlayResult` and
  `TapeLoadResult`, and the errors `TapeUnsupportedError`,
  `TapeCaptureNotOfferedError`, `TapeCaptureNotStoppedError` and
  `TapeMenuRejectedError`. Every one needs the caller to hold the
  `DeviceLock`, and a capture never targets `/Temp` or `/Flash`. TAP file
  helpers and a cassette-port stimulus that need no device: `build_tap`,
  `build_tap_from_prg`, `parse_tap`, `decode_tap_blocks`, `TapFile`,
  `TapeBlock`, `tape_test_program`, `build_tape_pulse_stimulus`,
  `run_tape_stimulus`, `start_tape_stimulus` / `TapeStimulusRun` (start a
  stimulus built with `lead_in_units` before a capture, so that no memory
  write falls inside it, and read its result after), `TapeStimulus`,
  `CASSETTE_BUFFER` and `cassette_buffer_reserved`. No existing behaviour
  changes. Evidence grade: menu names and recorder behaviour are read from
  firmware source. The live module (`TAPE_LIVE=1`, `U64_HOST`, and
  `TAPE_LIVE_DIR`, the device directory it may create its own subdirectory
  in) ran on an Ultimate 64 Elite on 2026-11-30, n=2: 5 passed each time,
  on a work-in-progress firmware build carrying the fix from
  GideonZ/1541ultimate#1167, loaded into RAM; a capture was started and
  finished on one session and a played `.tap` loaded. It also ran,
  unchanged, on a C64 Ultimate on 2026-11-30, n=2: 5 passed each time, on
  the head of GideonZ/1541ultimate#1167, unmodified
  and loaded into RAM, which is a development build and not released C64
  Ultimate firmware. Not run on any released firmware (the C64 Ultimate's
  1.1.0 included) or on any firmware without #1167. See `docs/tape.md`.
- `tape_capture_cancel(host, directory)`: opens Tape > "Capture save to
  TAP", cancels at the name prompt, and then requires from a fresh
  connection that no capture is running and that the directory holds no
  new name (`TapeCancelResult`, `TapeCancelVerifyError`). Nothing is typed
  and nothing is recorded (PR #596, issue #594). Run once on a device
  (2026-11-29, n=1, Ultimate 64 Elite), and since by the live module's
  cancel test in the runs above. See `docs/tape.md`.
- `uci_control_command(transport, cmd, params=b"")`: sends one command to
  the UCI control target and returns its status string and reply data
  (`UCIControlReply`). It needs the `DeviceLock` and an Ultimate transport
  (`UCILockError`). Only the target's identify command
  (`CTRL_CMD_IDENTIFY`) is named and sent by default; any other needs
  `allow_unlisted=True` and is the caller's responsibility. A reply longer
  than 255 bytes raises `UCIError`. `build_uci_command` gains a
  keyword-only `count_reply_overflow`, off by default, so the routines it
  built before are byte for byte the same (PR #596, issue #594). Run once
  on a device (2026-11-29, n=1, Ultimate 64 Elite). On firmware without
  GideonZ/1541ultimate#1167, a control-target command that acts on the tape
  recorder must not follow a capture or cancel made over a Remote Menu
  session that has closed (GideonZ/1541ultimate#1166). See
  `docs/uci_networking.md`. (PR #596)

- **New `Ultimate64Client.probe_readmem_zero_length()` fills `readmem_rejects_zero_length`.** (PR #653)
  - *What changed:* the method sends a bodyless `readmem?length=0` itself (`read_mem`
    refuses a zero length locally, so it never reached the device), maps HTTP 400 naming
    the length to `True` and a 2xx to `False`, and stores a conclusive answer in the
    cached grade. Anything else returns `None` and records nothing. Measured on an
    Ultimate 64 Elite and on C64 Ultimate hardware, both on a 3.15a development build
    based on upstream master: HTTP 400 `Invalid length` (n=1 per device, 2026-12-14/15,
    unpaired; not repeated). An unknown grade (`firmware_version` `None`) is not
    written onto: the value is returned uncached.
  - *Who is affected:* callers of the new method only. (The version boundary added
    for #644, above, now grades these fields from the string.)

### Not assessed

- Two harness versions working side by side on one machine: the lock-shell
  join (`<lockfile>.join`, PR #670) and the alias-map changes (PR #601, PR
  #627): what happens with a `v0.15.0` checkout running beside this one was
  not established. (What an older checkout does with a newer `bench.toml` is stated above.)
- The device measurements quoted in these entries were recorded when each
  change merged and were not repeated for the release. Most were made on
  development firmware builds; where an entry does not name released
  firmware, its behaviour there is unknown.

## 0.15.0 (tag `v0.15.0`, 2026-11-21)

Compared with `v0.14.0`.

### Behaviour changes

- **`flash_firmware()` and `operator_instruction()` require
  `reformat_flash_disk`** (PR #569, 0a1fb69).
  - *What changed:* both gained a keyword-only `reformat_flash_disk`
    argument with no default. A non-bool is refused before any device
    contact. The answer is recorded in `FlashRecord.reformat_flash_disk`.
  - *Who is affected:* every caller of these two 0.14.0 functions; a call
    without the argument now fails.
  - *What to do:* pass `reformat_flash_disk=False` unless the run needs the
    flash disk reformatted. See `docs/firmware_flashing.md`.
- **`flash_firmware()` skips a ROM that is already on the device** (PR
  #569, 0a1fb69).
  - *What changed:* a ROM whose name, size and SHA-256 match the file in
    `/Flash/roms` is not written and is listed in
    `FlashRecord.roms_unchanged`. In 0.14.0 an identical stock-named ROM
    raised `FileExistsError`. The ROM step now also reboots when the
    category reset ran, not only when a ROM was written.
  - *Who is affected:* callers that pass `roms=` and caught that error or
    relied on a write happening.
  - *What to do:* read `roms_unchanged` if you need to know what was
    skipped.
- **Remote Menu popup detection** (PR #568, 8906ab2).
  - *What changed:* the popup parser accepts the firmware's real popup
    shape (message lines, a blank row, buttons). A three-item menu ending
    in "Cancel" is no longer read as a popup, and a two-line popup is no
    longer read as a menu. `run_update` raises `UpdateImageRejectedError`
    on two-line popups too.
  - *Who is affected:* code driving `Ultimate64RemoteMenu` that depended on
    which screens count as popups.
  - *What to do:* re-run any recorded-screen tests of your own.
- **`scripts/build-vice-eth.sh --check` exit codes** (PR #567, e403217).
  - *What changed:* `--check` fetches Homebrew's pinned `vice` formula over
    HTTPS and verifies its checksum instead of needing homebrew/core
    tapped. New exit 3: built and patched, but the formula could not be
    fetched or verified (0.14.0 reported that as 1, "stale"). A checksum
    mismatch exits 2. `verify-dev-env.sh` reports 3 as unknown.
  - *Who is affected:* scripts that branch on the `--check` exit code, and
    machines without network access.
  - *What to do:* treat 3 as "not compared", not as "rebuild".

### Additions

- `PrgFile.verify_load()` and `LoadCheck`: check that a KERNAL LOAD
  delivered the whole file (PR #574). The docs gain the rule "don't read
  C64 memory during IEC I/O on an Ultimate" (#573).
- `Ultimate64RemoteMenu.run_task()`, `task_items()`, `task_categories()`
  (PR #568); `read_wifi_ident()` with `WifiIdentReading` and its errors (PR
  #569); `Ultimate64RemoteMenu.flash_esp()` and the CLI
  `python -m c64_test_harness.tools.flash_esp` (PR #575).
- `storage_rename_file()` (PR #571).
- Bench scripts `scripts/ram_run_u64.py`, `scripts/jtag_load.py` and
  `scripts/power_outlet.py` (PR #571, PR #577), with their per-device
  bindings read from a local `bench.toml` whose loader refuses unknown keys
  (PR #578). All are new in this release.
- The text of `flash_firmware`'s recovery-check warning
  (`RECOVERY_CHECK_NOTE`) was reworded (PR #579).

## 0.14.0 (tag `v0.14.0`, 2026-11-09)

Compared with `v0.13.1`. No public name was removed or renamed.

### Behaviour changes

- **`Ultimate64Client.save_config_to_flash()` and
  `load_config_from_flash()` parse the reply** (PR #560, 3216de9).
  - *What changed:* `save_config_to_flash()` used to ignore the firmware's
    reply and return `None`. It now returns the firmware's `written` list
    and raises `Ultimate64ProtocolError` on a non-empty `errors` array, a
    non-object reply, or a `written` that is not a list.
    `load_config_from_flash(category)` returns the `loaded` list with the
    same checks; the form without a category still returns `None`.
  - *Who is affected:* a caller that relied on a reply carrying `errors`
    passing silently. A caller that ignored the return value is not.
  - *What to do:* handle `Ultimate64ProtocolError`.
- **Storage paths refuse wildcards and trailing dots or spaces** (PR #551,
  e0fd441).
  - *What changed:* a storage path containing `*` or `?` is refused (the
    PR's device check records the refusal for put, get and delete). Writes
    also refuse a path component that ends in `.` or a space.
  - *Who is affected:* callers of the 0.13.0 `storage_*` functions that
    passed such names.
  - *What to do:* use literal names.
- **macOS: an ethernet VICE launch prefers the patched build** (PR #547,
  e32bc69).
  - *What changed:* `resolve_vice_executable` picks the keg-only
    `vice-eth` build when it is installed and can run ethernet as the
    user (a `/dev/bpf*` node opens), unless `$VICE_ETHERNET_BIN`,
    `ethernet_executable` or a non-default `executable` is set.
    `plan_vice_launch` runs that build as the user, without sudo, when a
    `/dev/bpf*` node opens read-write. The refusal message names the
    patched build or the BPF remedy.
  - *Who is affected:* macOS users of `ViceConfig(ethernet=True)` who have
    the patched build installed; the binary and the privilege of the
    launch can both differ from 0.13.1.
  - *What to do:* nothing, or set one of the overrides to keep a specific
    binary. See `docs/development.md` § "VICE ethernet without root".
- **Live test gates for elevation** (PR #542, 831a010; PR #547; PR #548,
  2dbf8eb).
  - *What changed:* `bpf_nodes` passes for a node that is group-readable
    and -writable for one of the user's groups, not only world-rw.
    `vice_root` passes without a sudoers rule when the patched VICE can
    open a BPF node; `require_sudo=True` asks for the rule alone.
    `bridge_scripts` looks for root-owned copies of the bridge helpers in
    `/usr/local/libexec/c64-harness` (macOS) before the checkout, honours
    `$C64_BRIDGE_HELPER_DIR`, and understands digest-pinned and
    argument-free sudoers rules.
  - *Who is affected:* anyone whose skip counts for the ethernet and
    bridge suites are a baseline.
  - *What to do:* expect tests that skipped to run.
- **`scripts/setup-dev-env.sh` exit code and interpreter** (PR #542,
  831a010; PR #553, c5e65bb).
  - *What changed:* any failed stage now makes the installer exit 1; it
    used to exit 0 when the verify step passed on an existing venv. On
    macOS the venv is built from Homebrew's `python3` (`$BREW_PYTHON3`
    overrides), a Python older than 3.10 is refused with no fallback to
    `PATH`, and `--system-site-packages` is no longer used. On Linux it
    takes the newest `python3.1x` at 3.10 or above. `verify-dev-env.sh`
    accepts ChmodBPF's group-rw BPF nodes.
  - *Who is affected:* automation that runs the installer and reads its
    exit code.
  - *What to do:* treat exit 1 as a failed install.
- **Message text** (PR #549, ac2dc95; PR #539, c89f9cf).
  - *What changed:* the `/Temp` hygiene refusal, the probe hint and the
    storage error now name `enable_ftp_service` and the release-and-retake
    of the lock; the alias-collision message reports an unknown holder PID
    differently.
  - *Who is affected:* code that matches on these messages.
  - *What to do:* match on the exception type.

### Additions

- `flash_firmware()` with `FirmwareImage`, `FlashRecord`, `RomImage` and
  `inspect_update_image()` (PR #563).
- `Ultimate64RemoteMenu`, a telnet Remote Menu driver (PR #562).
- `save_config_item_to_flash()`, a guarded single-key config save (PR
  #560); `save_config_to_flash(category=)`.
- `storage_put_rom()` / `storage_delete_rom()` for `/Flash/roms` (PR
  #551).
- `Ultimate64Client.set_config_item(..., verify=False)` with
  `Ultimate64ConfigVerifyError`, and `enable_ftp_service()` (PR #549).
- `scripts/build-vice-eth.sh` and `vice/rawnet-bpf-permissions.patch` (PR
  #547).

## 0.13.1 (tag `v0.13.1`, 2026-10-14)

Compared with `v0.13.0`.

### Behaviour changes

- **`probe_u64` no longer calls a host unreachable for lack of a `ping`
  binary** (PR #535, 624436c).
  - *What changed:* `ping` is looked up on `PATH` and then in `/sbin`,
    `/bin`, `/usr/sbin` and `/usr/bin`. When none exists the ping stage is
    skipped, `ping_ok` is `None`, and the TCP connect decides. In 0.13.0 a
    `PATH` without `ping` (as under `env -i`, cron or launchd on macOS)
    made the probe report a reachable device as unreachable.
  - *Who is affected:* callers that read `ping_ok` as a bool.
  - *What to do:* allow `None`.
- **macOS ping wait** (PR #535, 624436c).
  - *What changed:* on macOS the single ping is bounded with `-t
    <seconds>` instead of `-W`; Linux keeps `-W`.
  - *Who is affected:* nobody is expected to be; the ping stage's duration
    on macOS changes.
  - *What to do:* nothing.

### Additions

- None. PR #534 changed prose and the wording of one WARNING.

## 0.13.0 (tag `v0.13.0`, 2026-10-13)

`v0.13.0` is the first tag, so there is no previous tag to compare with.
These entries compare it with commit 4e4d142 (2026-04-19), where
`pyproject.toml` first read 0.12.4; the version stayed 0.12.4 until it
became 0.13.0. A checkout taken between those two points already has some
of these changes: check a commit with
`git merge-base --is-ancestor <commit> <your checkout>`.

The range is 1043 commits. The entries below are the changes that were
established; the "Not assessed" list is long, and a change absent from both
lists was not shown to be safe.

### Behaviour changes

- **`jsr()` restores PC, SP and the status register by default**
  (32b738e, PR #185).
  - *What changed:* new keyword `preserve_state`, default `True`. After
    the routine returns, `jsr()` writes back the PC, SP and status
    register it read before the call, so a later `resume()` continues the
    program that was running. Before, the CPU was left paused on the
    trampoline, and a later `resume()` ran on into the bytes after it
    (per the comment in `sid_player.py`: a BRK into the KERNAL's BRK
    handler, which calls RESTOR and so resets the IRQ vector; not
    reproduced for this file). The returned dict is unchanged. In this
    release `A`/`X`/`Y` are not restored (0.16.0 restores them, PR
    #598), nothing is restored on a timeout, and a transport without
    `read_registers` is left as before.
  - *Who is affected:* tests that call `jsr()` into a running program and
    then expect the machine to be somewhere else, for example at the BASIC
    prompt for a typed `RUN`. One downstream project reported its UI
    suites failing with no error for this reason (issue #552; a field
    report from one project, not reproduced in this repository). Also
    routines whose purpose is their own `SEI`/`CLI` or stack change.
  - *What to do:* return to BASIC explicitly before typing (the recipe is
    in the c64-test skill, `PATTERNS.md` § "Program State After jsr()"), or
    pass `preserve_state=False` for the old behaviour.
- **`wait_for_text()` and `wait_for_stable()` leave the CPU running**
  (ad3a0ff, PR #185; 99cfb0c, PR #197).
  - *What changed:* on VICE both waiters resume the machine on every exit.
    Before, a match returned with the CPU halted and a timeout with it
    running.
  - *Who is affected:* code that read memory right after a match and
    relied on the machine being stopped.
  - *What to do:* do not assume a halted machine after a screen wait.
- **`read_registers` is no longer part of `C64Transport`** (ab49939, PR
  #121).
  - *What changed:* removed from the protocol, from `HardwareTransportBase`
    and from `Ultimate64Transport`, where it only raised
    `NotImplementedError`. It remains on `BinaryViceTransport`.
  - *Who is affected:* cross-backend code that called it on a hardware
    transport and caught `NotImplementedError`; it now gets
    `AttributeError`.
  - *What to do:* use it on VICE transports only.
- **`C64Transport` gained six members, and `write_memory` a keyword**
  (3cdcdfb, PR #74; 4e70c84, PR #122; 1aa88da, PR #95).
  - *What changed:* the protocol now also declares `inject_joystick`,
    `read_framebuffer`, `read_palette`, `set_speed`, `get_speed` and
    `reset`, and `write_memory` takes a keyword-only `override=None`. The
    protocol is runtime-checkable.
  - *Who is affected:* anyone with their own transport or test fake
    written for the old protocol: it no longer passes
    `isinstance(t, C64Transport)` or a type check, and harness code that
    passes `override=` to it raises `TypeError`.
  - *What to do:* add the six methods and accept `override` in
    `write_memory`.
- **`SID_TYPE_VALUES` is removed, and the SID socket helpers changed
  meaning** (853e2bd, PR #159).
  - *What changed:* the constant is gone from the package root and from
    `ultimate64_schema`. `set_sid_socket(..., sid_type=)` now takes the
    enable state and raises `ValueError` for a chip type.
    `get_physical_sid_sockets()` and `get_sid_socket_types()` read the
    detected-type item.
  - *Who is affected:* importers of `SID_TYPE_VALUES`, and callers that
    passed a chip type.
  - *What to do:* use `SID_SOCKET_ENABLE_VALUES` and
    `get_detected_sid_types()`.
- **`Ultimate64Client.poweroff()` refuses by default** (9b4b368, PR #72).
  - *What changed:* it raises `Ultimate64UnsafeOperationError` unless
    called with the keyword `confirm_irrecoverable=True`.
  - *Who is affected:* every caller of `poweroff()`.
  - *What to do:* use `reboot()` or `reset()` to recover a device; pass
    the keyword only when someone can power the device back on.
- **`Ultimate64Client.run_prg()` falls back on HTTP 404** (e891588, PR
  #86).
  - *What changed:* new keyword `fallback_on_404`, default `True`: on a
    404 from the runner endpoint the PRG is written to memory and started
    with a typed `RUN` (load address `$0801`) or `SYS <addr>` (any other),
    with a WARNING, instead of raising.
  - *Who is affected:* callers that relied on the 404 error.
  - *What to do:* pass `fallback_on_404=False` for the old behaviour.
- **`/Temp` hygiene is armed on firmware that does not collect its own
  upload attachments** (f2b46ce, PR #259; PR #513).
  - *What changed:* on such a device (the C64 Ultimate on firmware 1.1.0)
    the client counts every body-carrying request and sweeps `/Temp` over
    FTP. When a sweep fails, the next such request raises
    `Ultimate64TempHygieneError` before anything is sent. When FTP
    refuses, the client itself makes one attempt per device per process to
    enable FTP File Service, which is a `Network Settings` config write.
    `U64_TEMP_GC_REQUIRED=0` turns that refusal into a WARNING;
    `temp_hygiene=False` or `U64_AUTO_TEMP_GC=0` disarms the hygiene.
    Devices that collect their own attachments are not affected.
  - *Who is affected:* anyone uploading to a C64 Ultimate.
  - *What to do:* expect that config write, or enable FTP File Service
    yourself first; read `docs/u64_recovery.md` before disarming anything.
- **Uploads to such a device are refused without the `DeviceLock`** (PR
  #513, 685d0d4).
  - *What changed:* `run_prg`, `load_prg`, `run_crt`, `sid_play`,
    `mod_play`, `write_mem` above the query threshold, `mount_disk`,
    `drive_load_rom`, `set_config_items_batch` and `liveness_probe` raise
    `Ultimate64TempHygieneError` unless this process holds the device's
    `DeviceLock`. `U64_TEMP_GC_REQUIRED=0` does not lift this.
  - *Who is affected:* any code that builds a raw `Ultimate64Client` for a
    C64 Ultimate without taking the lock.
  - *What to do:* go through `UnifiedManager`, or hold a `DeviceLock`
    around the client. See `docs/device_locking.md`.
- **An unlocked `Ultimate64Client` logs a WARNING** (18a40fe, PR #202).
  - *What changed:* constructing a client while this process holds no
    lock for the host logs one WARNING per process per host.
  - *Who is affected:* runs that fail on unexpected log output.
  - *What to do:* take the lock, or pass `warn_unlocked=False` or set
    `U64_UNLOCKED_CLIENT_WARNING=0`.
- **`Ultimate64Transport.write_memory()` chunks large writes** (3023478,
  PR #294).
  - *What changed:* unless the device is known to collect its own
    attachments, a write is split into query-string PUTs of at most the
    client's `write_mem_query_threshold` (128 bytes at most). The 6510
    runs between chunks. `memory.write_bytes` chunks at the transport's
    `rest_put_chunk_size` when it has one; other transports keep 84.
  - *Who is affected:* code that needs a large write to land in one
    request while the program runs.
  - *What to do:* write while the target code is not executing.
- **Addresses must not be `bool`** (33eb2a8, PR #350; c2abdbe, PR #354;
  fcff720, PR #376; PR #388).
  - *What changed:* memory, execution and code-builder entry points raise
    `ValueError` for `True`/`False` where an address is expected. Before,
    `True` was sent as address 1.
  - *Who is affected:* callers that passed a flag in an address position
    by mistake.
  - *What to do:* fix the call.
- **Memory addresses go on the wire as bare hex** (PR #284, 789499f).
  - *What changed:* `readmem`/`writemem` requests carry `address=0400`,
    not `address=0x0400`. `Ultimate64WireFormatError` is new.
  - *Who is affected:* tests that assert on the request URL of a mocked
    client.
  - *What to do:* update the expected URL.
- **`DeviceLock` timeouts read `U64_DEVICE_LOCK_TIMEOUT`** (943679c, PR
  #101; 773860e, PR #308).
  - *What changed:* `DeviceLock.acquire(timeout=)` and the managers'
    `lock_timeout` default to `None`, which reads the variable at call
    time and otherwise uses the old 30 s and 60 s. A malformed, zero,
    negative or non-finite value raises `DeviceLockTimeoutConfigError`
    before any lock is tried. The manager raises `DeviceLockTimeout` (a
    `TimeoutError`) on a timeout instead of a bare `RuntimeError`.
  - *Who is affected:* environments that export the variable, and code
    that caught `RuntimeError` from the manager.
  - *What to do:* catch `DeviceLockTimeout`.
- **Lockfile names follow a normalised host, and an alias map can fold
  addresses** (PR #472, e67383c; PR #521, 0f6bae3).
  - *What changed:* the lock key is the normalised host (lower case, no
    scheme, no path, no `:80`), so a spelling that was not already
    canonical maps to a different lockfile than before. An optional local
    alias map (`devices.toml`, `C64_DEVICE_ALIASES`) folds a device's
    addresses to one key; a broken map, or a key other than `hosts`,
    raises `DeviceAliasConfigError` before anything is locked.
  - *Who is affected:* a machine where harness versions from before and
    after this change share a device: they can hold different lockfiles
    for it.
  - *What to do:* drain a lane before upgrading it, and run one harness
    version per shared device. See `docs/device_locking.md`.
- **A U64-line device's covered configuration is reset to factory
  defaults on entry** (d1e3aae, PR #285).
  - *What changed:* acquiring a device through the manager resets the
    covered configuration categories (`BASELINE_CATEGORIES`; the stores in
    `BASELINE_NEVER_TOUCH`, the network stores among them, are left alone)
    by default for the Ultimate 64 line, and not for the C64 Ultimate or a
    device whose generation cannot be read. If an item is not at its
    default afterwards, the acquire raises `U64BaselineError`.
  - *Who is affected:* lanes that relied on configuration left by an
    earlier run.
  - *What to do:* set what you need after acquiring, or opt out with
    `baseline_on_entry=False` or `U64_BASELINE_ON_ENTRY=0`.
- **VICE no longer loads the user's `vicerc`** (c50b4d6 and 28d5338, PR
  #173).
  - *What changed:* every launch passes `-default`, pins the resources it
    used to inherit, and pins `-jamaction 0` when the binary monitor is on.
  - *Who is affected:* setups that relied on a personal VICE
    configuration.
  - *What to do:* pass the resources through `ViceConfig.extra_args`.
    `ViceConfig.load_user_config=True` loads the `vicerc` again; its
    docstring reserves it for tests of config inheritance.
- **VICE launches without a window by default** (3b9ea3e, PR #173).
  - *What changed:* new `ViceConfig.console`, default `True`: the launch
    passes `-console` and no window is created. `minimize` applies only
    with `console=False`.
  - *Who is affected:* anyone who watched or interacted with the VICE
    window.
  - *What to do:* pass `console=False`.
- **An ethernet VICE launch that cannot get raw-network access is
  refused** (c3fe7aa, PR #173).
  - *What changed:* `ViceProcess.start()` raises
    `ViceElevationRequiredError`, carrying the command and the sudoers
    line, before spawning. `ViceEthernetBinaryError` is raised when the
    binary lacks ethernet support.
  - *Who is affected:* macOS users of `ViceConfig(ethernet=True)` without
    a sudoers rule.
  - *What to do:* follow the message, or see `docs/bridge_networking.md`.
- **A `ViceProcess` is stopped when its launcher exits** (45a3709 and
  d93f2c3, PR #515; PR #518).
  - *What changed:* an at-exit hook stops every `ViceProcess` that was
    started and not stopped, a failed launch stops its `x64sc`, and a
    watchdog stops `x64sc` when the launcher dies from a signal.
  - *Who is affected:* scripts that started VICE and left it running on
    purpose.
  - *What to do:* call `ViceProcess.detach()`.
- **The binary monitor read path raises on a mismatched reply** (039a2fd,
  PR #89).
  - *What changed:* a reply of the wrong type, or a memory reply of the
    wrong length, raises `TransportError` instead of being parsed.
  - *Who is affected:* nobody is expected to be, short of a protocol
    fault.
  - *What to do:* nothing.
- **UCI routines fail differently** (PR #332, d6a1e79; PR #394, 0dce608;
  PR #480, cbb79f8; PR #344; PR #355).
  - *What changed:* a timed-out routine now resets the 6510 and waits 3 s
    before raising `TimeoutError`. A routine raises
    `UCIInterfaceAbsentError` at once when the UCI identifier register
    does not answer. A read, write or close on a socket the firmware does
    not own raises `UCISocketNotOwnedError`; before, the read returned
    `b""` and the write and close did not look at the status. The
    builders' address defaults are `None` and resolve per `turbo_safe`, so
    the turbo variants stage their input at different addresses.
  - *Who is affected:* UCI callers that handled timeouts or empty reads,
    and code that assumed the old staging addresses.
  - *What to do:* catch the new `UCIError` subclasses; read the addresses
    from `docs/memory_safety.md`.
- **`run_ping_and_wait()` sends an ARP request first** (bded2df, PR
  #226).
  - *What changed:* new keyword `arp`, default `True`.
  - *Who is affected:* tests that count frames on the wire.
  - *What to do:* pass `arp=False` for the single transmit.
- **Device scripts need a named host and take the `DeviceLock`** (PR
  #296, b2f3312; PR #329, 93b0797).
  - *What changed:* scripts under `scripts/` that drive a device no longer
    fall back to a built-in address: without an argument or `U64_HOST`
    they exit 2. They hold the device's lock for the run and exit 3 on a
    lock timeout.
  - *Who is affected:* automation calling these scripts.
  - *What to do:* name the host, and treat 2 and 3 as "did not run".
- **Test gates** (PR #178; PR #179; PR #296; PR #335).
  - *What changed:* live modules that write device configuration need
    `U64_ALLOW_MUTATE=1` as well as `U64_HOST`. Live modules no longer
    default to a device address. Tests needing elevation carry
    `@pytest.mark.elevation`, print an `ELEVATION REQUIRED` section when
    skipped, and fail under `C64_REQUIRE_ELEVATION=1`. The ethernet TX/RX
    tests fail, rather than skip, when capture is available and no frame
    arrives.
  - *Who is affected:* anyone running this repository's live suites.
  - *What to do:* see `docs/development.md` § "Live test gates".

### Additions

Too many to list in full; the package root gained 141 names. The larger
ones: `MemoryPolicy` and `MemoryArbiter`; `Snapshot`; `run_subroutine`,
`run_prg_via_sys`, `wait_for_memory`, `watch_progress`,
`goto(cold=True)` and `jsr(recover_on_timeout=True)`; `liveness_probe`,
`uci_wedge_probe` and `gc_temp_folder`; `device_lock_holder`; the
`storage_*` functions; `apply_factory_baseline` and
`restore_speed_defaults`; the SID addressing and bus-timing helpers; ARP
and CS8900a builders; `headless_sid_config`; `capture_u64_audio`. The
SocketDMA client classes are exported, and the write fast path is disabled
pending a stability review.

### Not assessed

- Pull requests that bundle many fixes, read here by title only: #75,
  #111, #124, #143, #171, #172, #229, and the parts of #74, #86, #122,
  #159, #173 and #226 not listed above.
- The bytes of the generated 6502 routines for UCI and the CS8900a (#213,
  #300, #307, #326, #425, #471, #476, #490, #495): sizes and contents
  changed; a caller that pins either was not assessed.
- Audio, video and debug stream capture results (#201, #240, #443, #449,
  #468, #473).
- The wire form of `mount_disk` and `drive_load_rom` (#417, #421, #525).
- The `Ultimate64Client.WRITE_MEM_QUERY_THRESHOLD` class attribute and
  the per-instance threshold (#86, #259, #320).
- Changes that reached the tree through pull requests #1 to #69.
