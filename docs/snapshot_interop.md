# Cross-backend snapshot interop

The harness can capture the running state of one backend (VICE emulator or Ultimate 64 hardware) and restore it onto the other. The on-disk wire format is VICE's native `.vsf` snapshot file, optionally wrapped in a sidecar directory bundle that carries the things `.vsf` doesn't (raw disk images, cartridge bytes).

This document covers the architecture and per-layer limitations. The canonical API lives in `src/c64_test_harness/snapshot.py` and is re-exported from the package root.

## The `Snapshot` dataclass

`Snapshot` is a frozen dataclass with optional fields for each captured layer. Default values mean "not captured" — every layer can be skipped independently and the snapshot still round-trips.

Fields that exist today:

| Field | Type | What |
|---|---|---|
| `ram` | `bytes` (65536) | $0000–$FFFF as seen through the CPU view; $D000–$DFFF holds I/O-view bytes, not RAM under I/O (see "The I/O window" below) |
| `cpu_port_data`, `cpu_port_dir` | `int` | $01 / $00 |
| `exrom`, `game` | `int` | Cartridge control lines |
| `reu_size_bytes`, `reu_contents` | `int \| None`, `bytes \| None` | REU configuration and bank dump (issue #134) |

Planned fields for later phases — **not on the dataclass yet**:

| Field | Type | What |
|---|---|---|
| `drives` | `tuple[DriveState, ...]` | Mounted disk images per CBM device |
| `cia1_regs`, `cia2_regs`, `vic_regs`, `sid_regs` | `bytes` | Memory-mapped I/O register banks |
| `cpu_registers` | `CpuRegisters \| None` | 6510 A/X/Y/SP/PC/P |
| `cartridge` | `CartridgeState \| None` | Active `.crt` image bytes |

Adding optional fields to `Snapshot` is the supported extension pattern. Existing callers that construct `Snapshot(ram=..., cpu_port_data=..., cpu_port_dir=...)` continue to work unchanged across feature additions.

## `.vsf` wire format

VICE's `.vsf` carries ~30 module sections (MAINCPU, C64MEM, CIA1, CIA2, VIC-II, SID, REU1764, DRIVE0, …). VICE 3.10 refuses snapshots that don't include the full module set, so the harness ships `_vsf_template.vsf` — a 179 KB capture from a fresh `x64sc` at BASIC READY — and replaces the **C64MEM** module body (RAM image + CPU port) with the snapshot's. Every other module is carried over verbatim from the template.

The design for the register phases patches prefix overlays into the other modules — **none of this is implemented**:

- **MAINCPU**: first 7 register bytes (A, X, Y, SP, PC, P at body offset 8..14); clock counter and last-opcode info preserved from template.
- **VIC-II**: first 47 bytes (the visible register file); internal sequencer state preserved.
- **CIA1 / CIA2**: first 16 bytes (the visible register file); internal timer state preserved.
- **SID**: first 32 bytes after the 4-byte engine prefix; voice/envelope phase counters preserved.
- **REU1764**: built fresh and injected when REU contents are present (the template has no REU module). Today REU bytes travel only in the sidecar bundle.

The format details (file header layout, machine name `C64SC`, format major 2 minor 0, `C64MEM` VMINOR=1 with its 15-byte trailer) are all in `snapshot.py`. The schepers `VICE_FRZ.TXT` spec is partly outdated — what's in `snapshot.py` is what VICE 3.10 actually accepts.

## Sidecar bundle format

Some state can't live in the `.vsf`:

- Disk images (`.vsf` references them by host path, not embedded bytes)
- Cartridge `.crt` bytes (same — referenced by path)
- Image bytes that the U64 REST API can't read back

The bundle format is a directory:

```
mysnapshot/
  snapshot.vsf       # full .vsf with all in-band state
  manifest.json      # which sidecar layers are present
  drive8.d64         # raw disk image per CBM device (planned — drive phase)
  drive9.d81
  cartridge.crt      # active cartridge image (planned — cartridge phase)
  reu.bin            # raw REU dump (wired; NOT embedded in the .vsf today)
```

Use `Snapshot.to_bundle(path)` / `Snapshot.from_bundle(path)` to round-trip the directory. The `.vsf` inside is also valid on its own. The wired implementation currently carries `snapshot.vsf`, `manifest.json`, and `reu.bin`; the drive and cartridge files are the design target for their phases. REU bytes travel **only** in the sidecar — `to_vsf()` output is byte-identical with or without the REU layer (no `REU1764` module is emitted yet).

## Extract / restore semantics

```python
from c64_test_harness import extract_snapshot, restore_snapshot

snap = extract_snapshot(
    transport,
    include_reu=True,            # opt-in; staging-window extract is slow
    reu_size_bytes=None,         # None = auto-detect from the U64 config
    reu_settle=0.05,             # per-bank DMA settle delay
)

restore_snapshot(transport, snap)                    # REU restored when present
restore_snapshot(transport, snap, restore_reu=False)  # explicit REU opt-out
```

(Registers, drives, and cartridge layers — `include_registers`, `host_image_paths`, `host_cart_path`, `known_pc` — are later phases and not yet part of the signatures.)

**On VICE**, extract uses the binary monitor `read_memory`; restore uses bulk `write_memory`. The `.vsf` template carries the modules VICE expects. (The planned register phase will add `read_registers`/`set_registers` on this side.)

**On U64**, extract reads memory via DMA and DMA-stages REU contents through C64 RAM (pending the upstream firmware feature request below). Restore writes memory directly and uses SocketDMA `reu_write` for fast REU restore. The planned later phases add a shadow for the write-only SID registers, a sideloaded snoop routine/trampoline for CPU registers, and `client.run_crt` / `client.mount_disk` for cartridges and drives — none of these are implemented yet (see the per-layer matrix below).

### The I/O window ($D000–$DFFF)

Neither backend banks out I/O for host memory access — the VICE binary monitor uses the CPU view and U64 `readmem`/`writemem` is real bus DMA. Two consequences (audited 2026-07):

- **Extract captures I/O-view bytes** for `$D000–$DFFF`: live VIC-II/SID/CIA/REC register *reads* plus color RAM — not the RAM under I/O. The full 64 KB is still read for fidelity of everything else.
- **Restore skips the I/O window**, with one exception: color RAM `$D800–$DBFF`, which through the CPU view *is* the real (only) color RAM and whose writes are side-effect-free. Blind byte-writes into live registers are wrong (register restore is a later phase) and dangerous: an ascending write through `$DF01` lands in the REC command register while `$DF02–$DF0A` still hold stale values, firing a spurious REU DMA that clobbers just-restored RAM.

So the RAM round-trip guarantee is `$0000–$CFFF`, color RAM `$D800–$DBFF`, and `$E000–$FFFF` — **not** the full 64 KB. `restore_snapshot` writes those three slices, then re-asserts the CPU port bytes at `$0000`/`$0001`.

### SocketDMA writes are opt-in

Bulk `write_memory` over SocketDMA (TCP/64) is opt-in: set
`transport.socket_dma = True` (the default is `False`). A write must lie
wholly within `$0000-$FFFF`.

`Ultimate64Transport.socket_dma_reu_write` does not consult the
`socket_dma` master switch because REU memory has no REST fallback at all.

### REU layer status (wired — issue #134)

The REU layer is implemented, not just designed:

- **Capture** — `extract_reu_contents(transport, size_bytes)` (also reachable via `extract_snapshot(..., include_reu=True)`) runs, on Ultimate hardware for a REU of at least 512 KB when its prerequisites hold, the file path described under "Upstream firmware feature request" below, and otherwise the 32 KB staging-window extract described under "Memory-safety contracts" (`method="staging"` forces it). The staging extract needs only the `C64Transport` read/write surface. **It runs unpaused by default and must stay that way on Ultimate hardware**: live-verified on C64U fw 1.1.0 (2026-07-21), `machine:pause` freezes the machine clock including the REC's DMA engine, so a paused extract returns stale RAM instead of REU contents. Consequence: the capture is not atomic — don't extract while the running program is actively mutating REU. **Stability check (#648):** on a transport that does not halt the CPU on access (Ultimate hardware), `extract_reu_contents` reads each bank's window twice and raises `REUExtractUnstableError` (after restoring the window to the bytes stashed before the extract, so a running program's own writes during the extract are rewound; fields `bank`, `reu_offset`, `staging_addresses`, `reu_offsets`, `total_differing`) when the reads differ, because a program writing in `$0800–$87FF` during the extract otherwise corrupts the capture silently (an Ultimate 64 Elite, a stub incrementing eight window bytes: 10 of 10 extracts wrong, 0 of 10 on an idle machine). A short second read is a plain `RuntimeError`. Cost measured on that device: ~0.26 s more per 96 KiB extract (1.11 s against 0.85 s, 12 each, interleaved). Reset, wait for the new `READY.`, then settle about 5 s: the U64 has been observed to zero `$0801/$0802` 2-5 s after the banner (#216, older firmware, two observers). Measured on an Ultimate 64 Elite (a 3.15a development build based on upstream master), non-zero bytes written right after the new `READY.` and sampled every 100 ms for 10 s, n=10 resets: the 3 writes that landed before 2.3 s after the reset call were zeroed at 2.33 s, the 7 that landed later were not changed, and 6 further writes at +0.5, +1.5 and +3 s after `READY.` never changed, nor did two control bytes (`$0900`, `$4000`). An earlier n=13 sampling of `$0800-$0810` that pre-set the bytes before the reset could not have seen a write of the same value. This says nothing about other firmware; or pass `check_stable=False` (`extract_snapshot(..., reu_check_stable=False)`). The check cannot prove a capture clean: a writer slower than the gap between the two reads, or one writing the same value, slips through. A halting transport (VICE, which parks the CPU) makes no second read; a halting transport that cannot park is **unprotected** against writes between the commands before the first read.
- **Restore** — `restore_snapshot` routes `snap.reu_contents` through `Ultimate64Transport.socket_dma_reu_write(offset, data)`, which reuses the transport's **managed SocketDMA client** (the same lazily-connected, teardown-closed TCP/64 client as the `write_memory` fast path) and respects its connect-failure latch. `SocketDMAClient.reu_write` chunks transparently at 65 532 data bytes per `REUWRITE` command (the 16-bit length field covers the 3-byte 24-bit offset prefix) and finishes with an in-band `IDENTIFY` completion barrier — `REUWRITE` has no per-command ack, and without the barrier a read-back races the firmware's socket drain. The drain rate on C64U fw 1.1.0 is erratic (0.4–19 s live-measured for the same 96 KiB burst; the U64E-era ~3 s/16 MB figure does not hold there), so each command's send and the barrier's recv scale their timeouts with payload size at the worst-observed rate (the send alone was a flat 5 s until a 1 MB REUWRITE timed out on the C64U, 2026-10-09). Both barriers ride on a reused TCP/64 connection, and a 3.15 build closed one that had been idle for >1 s (issue #223; two 3.15a development builds did not, #647) — the client reopens it before the next command after a gap of `IDLE_RECONNECT_SECONDS` (0.8 s), so a REU restore that follows a slow RAM restore does not lose its first `REUWRITE` to a socket the device already dropped. (The transport's `DMAWRITE` bulk-`write_memory` fast path finishes with the same `IDENTIFY` barrier before its tail read-back sanity check.) Related C64U fw 1.1.0 findings: `machine:pause` freezes REC DMA (why the extract runs unpaused), and the "Ultimate DMA Service" setting reverts to Disabled on a physical power-cycle (it does survive `reboot()`), so re-enable it via `Network Settings` after power-cycling.
- **REU enablement during restore** goes through the generation-aware `set_reu` helper (the C64U has no `"REU"` Cartridge preset; writing it raw is an HTTP 400).
- **No fallback, no silent skip** — REU memory has no REST write or read endpoint on either generation. If the SocketDMA service is unavailable (TCP/64 refused, or the latch is set), restore raises `Ultimate64Error` with the fix ("Ultimate DMA Service" in Network Settings). A transport without the SocketDMA path at all (VICE) raises `SnapshotRestoreError`; pass `restore_reu=False` to skip the layer explicitly.
- **Fidelity** — **live-verified byte-exact on C64U fw 1.1.0 (2026-07-21)** via the gated `test_reuwrite_byte_fidelity` in `tests/test_socketdma_live.py` (96 KiB pattern via REUWRITE → staging-window read-back → compare; crosses both the 65 532-byte chunk seam and three 32 KiB staging banks). No U64E run of that test is recorded here.

Restoring drives (planned phase) will use temp files for VICE (`attach_drive` takes paths) and direct byte upload for U64 (`mount_disk` takes bytes).

## Per-layer limitations

Rows marked **(planned)** describe the design target for a later phase, not shipped behaviour — today only the RAM/CPU-port and REU layers are wired.

| Layer | U64→VICE | VICE→U64 | Notes |
|---|---|---|---|
| RAM, CPU port | ✓ | ✓ | Symmetric for `$0000-$CFFF`, color RAM `$D800-$DBFF`, `$E000-$FFFF`; the rest of the I/O window is captured (I/O-view bytes) but skipped on restore — see "The I/O window" above |
| Drives (config + image bytes) **(planned)** | partial | ✓ | U64 REST has no `:get_image` endpoint; caller must supply image bytes via `host_image_paths` |
| Drive slot count **(planned)** | partial | partial | U64 has 2 slots (a/b → devices 8/9); devices 10/11 in a snapshot log a WARNING and are skipped on U64 restore |
| CIA1 / CIA2 / VIC-II registers **(planned)** | ✓ | ✓ | Memory-mapped, DMA-readable; internal latches are degraded both ways but the visible register file round-trips |
| SID registers **(planned)** | via shadow (not implemented) | ✓ | 28 of 32 SID registers are write-only on real hardware; the design is a write shadow for `$D400-$D41F` in `Ultimate64Transport` so extract can read the shadow — **the shadow does not exist yet**, so U64-side SID extraction reads back garbage register values today |
| REU contents | slow | fast | **Wired.** Extract via staging window (~30s/16MB native, ~5-10s turbo); restore via SocketDMA `REUWRITE` (~3s/16MB), chunked at 65 532 bytes/command through the transport's managed client — no REST fallback exists, unavailable DMA service raises. Byte fidelity live-verified on C64U fw 1.1.0 (2026-07-21, `test_reuwrite_byte_fidelity`); no U64E run recorded. Extract must run unpaused (`machine:pause` freezes REC DMA); direct extract pending upstream firmware feature |
| CPU registers **(planned)** | active snoop (not implemented) | ✓ | U64 has no `read_registers` REST endpoint; the design is a sideloaded snoop routine at `$0334` (PHP/PHA/STX/STY/TSX → scratch area) read back over DMA — **not implemented yet**. PC of arbitrary running code can't be recovered even then — the design passes `known_pc=` or accepts the snoop entry address |
| Cartridge bytes **(planned)** | not extractable | ✓ | Neither backend reads cart bytes back; caller supplies via `host_cart_path`. VICE runtime attach works for `generic`/`generic-8k`/`generic-16k`/`ultimax`/`easyflash`; `freezer`/`action-replay`/others need `ViceConfig.extra_args=["-cartcrt", path]` at launch |

## Memory-safety contracts

The snapshot work introduces two new harness scratch usages:

- **REU extract staging window**: 32 KB at `$0800–$87FF`. The original 32 KB is stashed via `read_memory`, REU→C64 DMA transfers fill the window per bank, and `read_memory` reads each bank out. The original 32 KB is restored afterwards. The extract runs **unpaused** by default (`machine:pause` freezes REC DMA on hardware — see the REU layer section above), so code executing in the window meanwhile runs REU data on hardware (on VICE the extract parks the CPU on a `JMP *` at `$03C0` for the duration, #514); `extract_reu_contents` warns when the transport's `MemoryPolicy` declares a region inside the window and it cannot park the CPU (hardware, or a halting transport without register access) (see [`docs/memory_safety.md`](memory_safety.md)). The window is opt-in (gated by `include_reu=True`) and writes carry `override="reu-snapshot-staging"`.
- **CPU register snoop / trampoline** *(planned phase — not implemented)*: the design is 19 bytes at `$0334` (snoop) or 16 bytes at `$0334` (restore trampoline) plus 5 bytes save area at `$0350-$0354`, restored after use. These would overlap the harness-reserved `$0334` scratch range and use `override="snapshot-snoop"` / `override="snapshot-restore"`.

`MemoryPolicy` enforces both via the override mechanism. Callers can engineer a stricter policy (`MemoryPolicy.from_prg(...)`) and the snapshot path still works because the overrides are scoped to the snapshot's own write calls.

## Upstream firmware feature request

The U64 REU extract path is slow (DMA-via-staging) because **no firmware this harness has been checked against exposes a REST endpoint for REU memory readback** — neither the U64E build from upstream test-merge bce4535e (public v3.15 + #884, read 2026-09-15) nor the C64U's 1.1.0. The feature request is [GideonZ/1541ultimate#697](https://github.com/GideonZ/1541ultimate/issues/697), "REST endpoint for REU memory read back" (opened 2026-05-19; open). The `GET /v1/machine:reumem` verb it originally proposed was withdrawn in that thread in favour of a `space=` parameter on the existing `readmem`/`writemem` (so REU readback would be `readmem` with `space=reu`). When it lands, the staging-window dance in `extract_reu_contents` can be swapped for a direct chunked `readmem`. The restore path is already on the fast SocketDMA `REUWRITE` (opcode `0xFF07`) and doesn't change.

A second route exists in firmware: the UCI control target's `SAVE_REU` / `LOAD_REU` write and read the whole REU as a file on the device's storage. By source the commands are in the public `v3.15` and `v3.15a` tags and in the public `u64ii` branch; whether the C64 Ultimate's 1.1.0 release has them is not established. The harness has `reu_save_to_file` / `reu_load_from_file` for it (#607; see [`docs/uci_networking.md`](uci_networking.md) § "The REU to and from a file"), and **`extract_reu_contents` / `extract_snapshot` use it by default on Ultimate hardware** (owner decision 2026-12-19: a writable device is normally present, so lean on speed).

### The extract by file (`method="auto"`, the default)

`extract_reu_contents(transport, size_bytes, *, method="auto" | "file" | "staging", file_timeout=None, ...)`:

- **`auto`** uses the file path on an `Ultimate64Transport` when the REU is at least 512 KB (`uci_reu_file.REU_FILE_AUTO_MIN_BYTES`; the default is by measured speed, see "Measured" below; smaller sizes stage without reading the device and log `reu-size-below-threshold`) and every prerequisite below holds, otherwise the staging window exactly as before, and logs one INFO line saying which ran and, on a fallback, which prerequisite failed. **`file`** raises `REUFileUnavailableError` (`.prerequisite`) instead of falling back, and ignores the size threshold. **`staging`** never touches the file path (this is the way to the old behaviour). VICE and any other transport have no file path and always stage. `extract_snapshot(..., reu_method=...)` passes the choice through.
- **Prerequisites**, all checked by reads before anything is written: the transport is an Ultimate's (`transport`); the `DeviceLock` is held (`lock`); `Command Interface` reads `Enabled` (`command-interface`; `auto` enables a `Disabled` one itself for the save and puts it back, see below; `method="file"` never does, so a manager that resets to the baseline on entry, where it is Disabled, makes an explicit `file` raise); the REU is enabled (`reu-enabled`), `REU Preload Offset` reads `0 KB` (`reu-offset`) and `REU Size` equals `size_bytes` (`reu-size`, because a file always holds the whole REU); `Cartridge Preference` is not `External` (`cartridge-preference`, which takes the Command Interface off the bus, #359); the transport's `MemoryPolicy` accepts the routine's writes (`memory-policy`: `$C000` and the routine's length, `$C3FE`, `$C3FF`, `$DF1C`, `$0277-$0280`, `$00C6`, asked of the policy's own `check_write`; `auto` stages, explicit `file` raises, and no `MemoryPolicyError` escapes from `auto`); the machine is running (`machine-running`: the jiffy clock `$A0-$A2` advances over 0.1 s, which a machine paused with `pause()` and one with its IRQ masked both fail); the machine looks like it sits at a BASIC prompt (`basic-prompt`: the nearest text above the cursor on the screen is `READY.`). **What these checks cannot detect:** a running program, BASIC or machine code, that keeps the KERNAL IRQ going with `READY.` above the cursor; a program that is waiting for a key with `READY.` above the cursor. In those cases the typed `SYS` never runs, the call waits for its timeout and the harness then resets the 6510 (below). BASIC's `$3A` is not usable as a flag: it reads `$00` after a reset until the first direct command (measured on an Ultimate 64 Elite) and still holds the last line's high byte after a program ends (BASIC ROM, not measured). The checks are memory reads, which stop the 6510 for a moment (not during IEC I/O, #573) and which do not resume a machine the caller paused (#189); FTP File Service answers (`ftp`; **never enabled by the extract**: `Network Settings` is not touched); a volume other than `/Temp` and `/Flash` lets the work directory be made or used (`volume`); the per-call target and its `.bu` name do not exist (`file-name`).
- **What it writes on the device:** the work directory `/<volume>/c64h-reu/` (created if missing, removed again only if this call created it and it is empty), one file `<8 hex>.reu` in it (unique per call, 27 characters on a four-character volume, the firmware's `REU Preload Image` item holds 31), and `REU Preload Image`, which the helper puts back. Every other config item is untouched, so `current` before equals `current` after. The file and directory are removed only once the save is finished: it returned, the firmware answered with a failure (a `UCIError`), or it was never started. When it was started and did not answer (`TimeoutError`, `KeyboardInterrupt`, `SystemExit`, a REST or transport error while polling) the firmware may still be writing, so both stay, `REU Preload Image` is put back, and the path is logged at WARNING and noted on the exception (the contract of `reu_load_from_file`).
- **C64 side, what this path does that staging did not:** the UCI routine is uploaded to `$C000` and its scratch `$C000-$C3FF` is **overwritten and not restored** (a default extract changes about a quarter of those 1024 bytes in the model); the keyboard buffer (`$0277`, count `$00C6`) and the UCI registers (`$DF1C`) are written; and a `SYS` line is typed, so it shows on the screen and the cursor moves. All of it is `HARNESS_SCRATCH`. **What it no longer does:** the staging window `$0800-$87FF` is not used (nothing stashed or restored there), the CPU is not parked, and the "declared region sits in the staging window" warning is not emitted. A test that asserts the screen or `$C000-$C3FF` after a default snapshot sees the difference. **If a timeout happens** (the machine was not at a prompt after all, or the firmware did not answer) `_execute_uci_routine` resets the 6510 with `reset(scope="cpu")`, so whatever was running is gone; the staging path never did that. The routine's polling reads memory while the firmware writes the file; do not run it during IEC I/O (#573). **`auto` enables `Command Interface` for the save (#678; the owner has not yet confirmed this choice):** a device acquired through a manager with the entry baseline on has it Disabled, so after every other prerequisite has passed and just before the save `auto` writes `Command Interface` = `Enabled` (a bodyless PUT, read back), and when the save is over (finished, failed or interrupted) writes the value it read back (read back again). A put-back that fails raises `Ultimate64ReuFileError`, or is noted on the exception already propagating. A failure after the enable keeps raising: there is no fallback to staging once the save has started. The environment variable `C64H_REU_EXTRACT_NO_ENABLE=1`, read at every call, keeps `auto` from enabling it: with the item Disabled it then stages as before this change (it does not stop the file path's `REU Preload Image` write on a device that already has the Command Interface enabled). `method="file"` never enables it. Measurements: see CHANGELOG.
- **Timeouts:** `reu_save_to_file` / `reu_load_from_file` and the extract default to `reu_file_timeout(size)` = `max(120, 60 + 10 * MiB)` seconds (120 s up to 6 MB, 220 s at 16 MB). It bounds **the firmware's command only**; the FTP transfer has its own per-operation socket timeout and is not under it. The worst command times measured (#607, either device) were 53.2 s for a 16 MB save, 19.4 s for a 16 MB load; the whole helper call took up to 145.9 s for a 16 MB load on C64 Ultimate hardware over WiFi (FTP 126 s of it), which the command timeout never covered. An explicit `timeout=` wins.
- **Measured** (`extract_reu_contents(method="file")` against `method="staging"` on the same REU content, n=3 per cell, 2026-12-19, 3.15a development builds based on upstream master; C64 Ultimate hardware on its wired link): 512 KB, file 2.46-3.49 s against staging 4.19-4.23 s on an Ultimate 64 Elite, file 3.97-4.22 s against 4.38 s on C64 Ultimate hardware (about 5%, **not separated from an order effect**: every run timed the file first and staging second; the Elite's margin is clear); **128 KB, the file path is slower**: 1.70-2.05 s against 1.21-1.22 s (Elite), 2.06-2.48 s against 1.24-1.27 s (C64 Ultimate). Bytes equal in all 12 pairs. A 16 MB file extract with the default timeout: 42.8 s (Elite), 84.2 s (C64 Ultimate), n=1 each; 16 MB by staging was not measured (about 135 s on the Elite is an extrapolation). For comparison only, the `reu_save_to_file` helper alone (not an extract) took 2.3 s wall at 512 KB (Elite n=3, #607 sweep).

### The REC does not carry across a 512 KB line

On both bench devices a single REC transfer whose range crosses a 512 KB boundary does not carry into the next bank register: the part past the line lands 512 KB lower. Measured on an Ultimate 64 Elite (n=2 at 1 MB and at 16 MB, a control at 512 KB with no crossing: all matched) and on C64 Ultimate hardware (n=1 at 1 MB); a real 1750/1764 was not measured. VICE 3.10's `reu.c` (source read in review, no line numbers) increments only the low 19 bits of the REU address and latches the upper bank bits, so VICE wraps at the same line and the guard applies on every transport; a 1750 or 1764 has no line inside its size, only the wrap at 512 KB, which also lands 512 KB lower. `_rec_transfer` also refuses a length outside 1..65536 (the REC reads a length register of 0 as 65536, so 0 would have programmed 64 KB past the guard, and 65537 or more was cut to its low 16 bits). The file helpers do not use REC transfers and are unaffected, and the staging extract's 32 KB banks, aligned to 32 KB, never cross a line. A caller that issues its own REC transfers must split them at 512 KB lines; the harness's `_rec_transfer` now refuses a crossing range with `ValueError` before writing anything.

## Files

- `src/c64_test_harness/snapshot.py` — the full implementation
- `src/c64_test_harness/_vsf_template.vsf` — bundled 179 KB template
- `tests/test_snapshot.py` — Phase A round-trip + .vsf format guards
- `tests/test_snapshot_reu.py` — REU staging extract, `REUWRITE` chunking, SocketDMA restore routing, sidecar round-trip (mock-only)
- `tests/test_socketdma_live.py` — gated live tests (`SOCKETDMA_LIVE`), including the `REUWRITE` byte-fidelity validation (passed on C64U fw 1.1.0, 2026-07-21)

The drive, register, CPU-register and cartridge phases have no test files
yet.
