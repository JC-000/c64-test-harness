# c64-test-harness API Reference

## Installation

```bash
pip install -e /path/to/c64-test-harness
```

On this bench, other projects use a separate venv of their own (harness `master` from GitHub), not this repo's checkout venv.

Working on this repo itself, use the existing venv at `~/.local/share/c64-test-harness/venv/` (created by `scripts/setup-dev-env.sh`; never a new one inside the repo or a worktree).

The package is `c64_test_harness`. Most public symbols are re-exported from the top-level `__init__.py`; entries below that are not (e.g. `ShortReadError`, `max_cpu_speed_mhz`, `Ultimate64TempHygieneError`, the `CS8900A_*` constants) say which module to import from. The package version is exposed as `c64_test_harness.__version__` (via `importlib.metadata`).

Before writing a helper, check `EXPORTS.md` (next to this file): a generated list of the package's root exports (`from c64_test_harness import ...`) with kind, defining module and a one-line summary. It omits `backends.*`-only names and class methods; this hand-written file covers part of those.

---

## Memory Safety (`MemoryPolicy`)

The harness has fixed scratch addresses (authoritative list: `HARNESS_SCRATCH` in `memory_policy.py`, rendered into `docs/memory_safety.md` by `scripts/gen_memory_table.py`; highlights: `$0334` jsr trampoline, `$0360`+`$03F0`-`$03F1` `run_subroutine`, `$0277`/`$00C6` keyboard buffer, `$C000-$C3FF` UCI block, `$C400-$CAC1` UCI socket-write and multi-block read scratch, `$C000`+`$0339`+`$033C` SID player, `$CF00` test-suite BASIC-restore stub). Any host-side `write_memory()` into a region the consumer also uses silently collides — the 6502 has no MMU. `MemoryPolicy` enforces an allow-list / deny-list at the transport boundary; violations raise `MemoryPolicyError` before any byte crosses the wire.

```python
from c64_test_harness import MemoryPolicy, MemoryRegion, UnknownPolicy
from c64_test_harness.verify import PrgFile

# Cheapest signal — auto-reserve the PRG's load span:
prg = PrgFile.from_file("build/program.prg")
target.transport.memory_policy = MemoryPolicy.from_prg(prg, unknown=UnknownPolicy.WARN)

# Or fully programmatic:
policy = (
    MemoryPolicy.permissive()
    .with_reserved(MemoryRegion.parse("$4200-$50FF", note="X25519 RODATA"))
    .with_safe(MemoryRegion.parse("$C000-$CFFF", note="harness scratch"))
    .with_unknown(UnknownPolicy.DENY)
)
target.transport.memory_policy = policy

# Override escape hatch (logged at WARNING):
target.transport.write_memory(0x4200, payload, override="fault injection")
```

`UnifiedManager(memory_policy=cfg.memory_policy)` stamps the policy onto every acquired transport. `HarnessConfig.from_toml(...)` parses `[memory]` sections automatically.

`MemoryArbiter` is the ergonomic complement — it walks the policy's free space and hands out addresses guaranteed to pass `check_write` (`alloc()` verifies every candidate via `policy.check_write` before returning it):

```python
arbiter = MemoryArbiter(policy=cfg.memory_policy)
trampoline_addr = arbiter.alloc(117, name="trampoline")
```

The arbiter is NOT the safety mechanism (the policy on the transport is). Even code that bypasses the arbiter and hardcodes an address is still checked. By default it withholds every non-transient `HARNESS_SCRATCH` entry (issue #169) — `MemoryArbiter(policy, exclude_harness_scratch=False)` opts out; `arbiter.is_free(addr, length=1)` asks whether a span would be handed out. `MemoryPolicy.from_prg()` warns when the load image overlaps harness scratch; `policy.harness_scratch_overlaps()` lists the pairs. Full design in `docs/memory_safety.md`.

---

### Execution guard (`ExecutionPolicy`)
The sibling of `MemoryPolicy`, one operation over: it asks "may the 6510 *execute* here?" rather than "may the host write here?". A span can be both dead and writable (reclaimed init code becomes BSS), so it is a separate declaration. Calling reclaimed code does not fault cleanly; it surfaces only as a bare `TimeoutError`, so the guard is prevention. Permissive by default: a transport with no `execution_policy`, or a policy with no regions, changes nothing.
```python
from c64_test_harness import ExecutionPolicy, ExecutionPolicyError
target.transport.execution_policy = ExecutionPolicy.from_labels(
    labels, dead=[("__INIT_CODE_LOAD__", "__INIT_CODE_SIZE__")],   # (load symbol, size symbol[, reason]) pairs
    reason="reclaimed as BSS after boot")
jsr(target.transport, labels["init"])            # raises ExecutionPolicyError before anything reaches the machine
jsr(target.transport, labels["init"], override="why")   # one call allowed, logged at WARNING
```
Declare spans with `from_labels` (addresses move between links; a literal goes stale); `from_regions` is for code with no label file. `jsr()` and `run_subroutine()` both check it first, before the trampoline is written, a breakpoint set or a resume issued. `check_execution_policy(holder, addr, *, override=None)` is the function they call (reads `holder.execution_policy` with `getattr`); `ExecutionPolicyError` is not a `TimeoutError` and carries `.addr` and `.region`. `goto()` is not checked. No device or `/Temp` involvement.

`ScratchRegion` (frozen dataclass: `start`, exclusive `end`, `owner`, `purpose`, `configurable`, `transient`) is the element type of `HARNESS_SCRATCH`; `harness_scratch_regions(*, include_transient=False)` returns it as `MemoryRegion`s, omitting the transient spans (prior bytes written back afterwards, e.g. the REU staging window) unless asked. "Transient" promises only the write-back, not that the span is safe to execute from meanwhile.

---

## Backend-Agnostic Testing (RECOMMENDED)

For tests that should work on both VICE and Ultimate 64, use `UnifiedManager` / `create_manager()`. It selects the backend at runtime and handles all cross-process locking automatically.

### `UnifiedManager`
```python
from c64_test_harness import create_manager, UnifiedManager, TestTarget

# From environment (C64_BACKEND, U64_HOST, U64_PASSWORD)
with create_manager() as mgr:
    with mgr.instance() as target:  # -> TestTarget
        target.transport  # C64Transport (BinaryViceTransport or Ultimate64Transport)
        target.backend    # "vice" or "u64"
        target.pid        # VICE PID or None for hardware

# Explicit backend
mgr = UnifiedManager(backend="u64", u64_hosts=["<device>"])
target = mgr.acquire()
mgr.release(target)
mgr.shutdown()
```

Environment variables:
- `C64_BACKEND` — `"vice"` (default) or `"u64"`
- `U64_HOST` — hostname/IP (comma-separated for multiple devices)
- `U64_PASSWORD` — optional device password

### `TestTarget` (dataclass)
- `.transport: C64Transport` — the live transport
- `.backend: str` — `"vice"` or `"u64"`
- `.pid: int | None` — VICE OS process PID, or `None` for hardware
- `.client -> Ultimate64Client` (property) — returns the underlying `Ultimate64Client` on U64-backed targets. Raises `AttributeError` on VICE-backed targets. Use this to reach U64-only endpoints (e.g. `target.client.reboot()`, `target.client.send_text(...)`) from cross-backend code that already has a `TestTarget`.

### `BackendManager` (Protocol)
Structural protocol satisfied by both `ViceInstanceManager` and `Ultimate64InstanceManager`:
- `acquire() -> Any`
- `release(instance) -> None`
- `shutdown() -> None`

### `create_manager(backend="auto", *, lock_timeout=None, **kwargs) -> UnifiedManager`
Factory function. `backend="auto"` reads `C64_BACKEND` env var (defaults to `"vice"`).

- `lock_timeout: float | None` — cross-process device-lock timeout in seconds (U64 only); threaded through `UnifiedManager` to `_LockedU64Manager`, which calls `lock.acquire_or_raise(...)` and raises `DeviceLockTimeout` on failure (see below). `None` (the default) resolves at acquire time to `$U64_DEVICE_LOCK_TIMEOUT`, else 60 s (`unified_manager.DEFAULT_LOCK_TIMEOUT`); a malformed, non-positive or non-finite env value raises `DeviceLockTimeoutConfigError` (a `ValueError`) before any device contact. It bounds the wait against **wedged or dead** holders only — healthy holders heartbeat the lockfile every ~15 s. Raising `lock_timeout` does not help you queue behind a healthy holder (its heartbeat already extends your deadline); it only lengthens how long you wait on a wedged or dead one. See PATTERNS § "Pattern 9a: Queueing for the U64".

**U64 cross-process safety:** When the U64 backend is selected, `UnifiedManager` automatically wraps device access with `DeviceLock` via `_LockedU64Manager`. Multiple agents (separate OS processes) queue for the same physical device automatically. They queue on the same lock **per key**: a device's ethernet and WiFi addresses, or a name and its IP, are one key only once they are listed together in the offline alias map (module `backends.device_aliases`, not a package-root export; `~/.config/c64-test-harness/devices.toml`, `[devices.<unique_id>] hosts = [...]`, folded to `uid-<unique_id>`; fixed once per process; a broken map raises `DeviceAliasConfigError`). After acquire, three cases raise `Ultimate64DeviceAliasError` (from `backends.ultimate64_client`, a subclass of `Ultimate64TempHygieneError`) before an upload on a leak-prone grade with hygiene armed: an unlisted alias held by another lane the device has answered, a listed raw address held by an older harness, or a listed address that answers as a different device. Otherwise they log a WARNING, or refuse under `U64_REQUIRE_DEVICE_LOCK=1` (#519; `docs/device_locking.md` § "Multi-interface devices").

- `baseline_on_entry: bool | None` (U64 only, issues #227/#285) — `True` runs `apply_factory_baseline(client)` on every `acquire()`, inside the `DeviceLock` and before the target is handed out; `False` opts out and means no requests at all. `None` (the default) is resolved **at acquire time, per device generation**: the environment first (`C64TEST_U64_BASELINE_ON_ENTRY` wins, else `U64_BASELINE_ON_ENTRY`, either direction), then `BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION` — keyed on the firmware generation (version major, not the hardware): on for `ultimate` (3.x, any hardware, so a C64 Ultimate on a 3.x build gets it) and for `cbm` (1.x, the official C64U line; #533), off for an unreadable generation (`unknown`, #262). It is **not** opt-in: a lane on an `ultimate` or `cbm` device that passes nothing gets the reset, and `U64_BASELINE_ON_ENTRY=0` is the opt-out; the resolved value and what decided it are logged at INFO on every acquire. `HarnessConfig.u64_baseline_on_entry` is the TOML/env form and is tri-state — pass it here as is. A reset that does not take fails the `acquire()` with `U64BaselineError` (lock and device released). The entry reset never runs on a bare client, but the two ways of asking for it part company on a host where `DeviceLock` will not import: an **explicit** ask — `True` here, or `U64_BASELINE_ON_ENTRY=1` — is a hard refusal (`RuntimeError`, "baseline_on_entry requires DeviceLock"), while a reset merely **inherited** from the generation default degrades to off with a WARNING rather than turning a working configuration into a crash.

### `apply_factory_baseline(client, *, categories=BASELINE_CATEGORIES, dry_run=False, exempt=()) -> BaselineReport`
Module `backends.ultimate64_baseline`; package-root export. Reset-on-entry to the firmware's factory defaults (issue #227): per category present on the device, one category GET, one `PUT /v1/configs/<category>:reset_to_default` (`Ultimate64Client.reset_config_category_to_default`), then one item GET per item asserting `current == default` from the item map. **Reset, then assert** — pre-reset drift is logged at INFO per item ("inherited drift"), never raised; a post-reset mismatch raises `U64BaselineError` (an `Ultimate64Error`; `.mismatched` is `category -> item -> (current, default)`, `.report` the full report) after every category has been processed. Items without a `default` key are listed in `report.unasserted`, not compared. Items in the caller's `exempt=[(category, item), ...]` (the detection-derived class) are listed in `report.detection_derived` with `(current, default)`, never compared and never PUT — their category is still reset. A mismatch on any *other* item is the hard failure, and the message says how to exempt one for a run and where a hardware store belongs (`BASELINE_NEVER_TOUCH`). Categories the device does not list go to `report.skipped` with a log line. Never the global `configs:reset_to_default`; never a `BASELINE_NEVER_TOUCH` store — passing one (as a category or in `exempt`), or any glob (`*`/`?`), raises `ValueError` carrying the reason before any request. Memory-only: flash untouched. Calling it without holding the device's `DeviceLock` logs the #194 unlocked-client notice (same mechanism, not a second one).

- `BaselineReport` — `.drifted` / `.mismatched` (`category -> item -> (value, default)`), `.reset` (categories the firmware reports reset), `.skipped`, `.unasserted`, `.dry_run`; `.ok`, `.drifted_items()`, `.mismatched_items()`, `.summary()`.
- `BASELINE_CATEGORIES` — the covered stores: `C64 and Cartridge Settings`, `U64 Specific Settings`, `SID Addressing`, `Audio Mixer`, `Drive A/B Settings`, `SoftIEC Drive Settings`, `Tape Settings`, `Printer Settings`, `LED Strip Settings`, `Modem Settings`, `User Interface Settings`, and the C64U-only `Speaker Mixer` and `Keyboard Lighting` (#310; skipped on a device that does not list them). Per-generation item counts and their basis: `BASELINE_RECORDED_CATEGORY_SETS`.
- `BASELINE_NEVER_TOUCH` — `dict[category, reason]`, pinned literally by `tests/test_entry_baseline.py`: `Ethernet Settings`, `Network Settings`, `WiFi settings`, **`SID Sockets Configuration`** (a reset there cuts socket power and detection state — `u64_config.cc:744-800`, measured U64E n=3 — with the report reading clean; detection never re-runs over REST; recovery is a PUT of the detected values, which on a 6581 bench applies socket voltage without the human approval, `u64_config.cc:698-705`), **`Clock Settings`** (the RTC: reset shows no drift and no mismatch while arming the next PUT to write the 2015 defaults to the chip, `rtc.cc:350-409`). `BASELINE_EXCLUDED_CATEGORIES` is the tuple of its keys.
- `BASELINE_ON_ENTRY_ENV` (`"U64_BASELINE_ON_ENTRY"`, the one switch shared with `HarnessConfig.from_env`), `resolve_baseline_on_entry(generation, *, requested=None) -> (enabled, reason)`, `baseline_default_for_generation(generation) -> bool`, `baseline_on_entry_enabled(generation=None)`, `BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION` (`{"ultimate": True, "cbm": True, "unknown": False}`; anything unlisted is off) — the env half is resolved by `config.resolve_baseline_on_entry_env()` (`C64TEST_U64_BASELINE_ON_ENTRY` wins, else the shared name, else `None`). Precedence: explicit `requested`, then the env var either way, then the generation default. Called with no generation, `baseline_on_entry_enabled()` answers the environment or off — the conservative reading for a caller with no device in hand.
- `Ultimate64Client.reset_config_category_to_default(category) -> list[str]` — the per-category route; returns the store names the firmware reports reset (empty when nothing matched). `reset_config_to_default()` (global) stays, documented as touching every store including the network ones.

---

## VICE Instance Management (MANDATORY for VICE-only tests)

**ALWAYS use `ViceInstanceManager`** to launch and manage VICE instances. Never use `ViceProcess`, `BinaryViceTransport`, or `PortAllocator` directly. This is critical for safety when multiple Claude agents run in parallel.

### Standard Pattern (single instance)

```python
from c64_test_harness import ViceConfig, ViceInstanceManager, wait_for_text, write_bytes

config = ViceConfig(prg_path="build/program.prg", warp=True, ntsc=True, sound=False)

with ViceInstanceManager(
    config=config,
    port_range_start=6511,
    port_range_end=6531,
) as mgr:
    inst = mgr.acquire()
    print(f"VICE PID={inst.pid}, port={inst.port}")

    transport = inst.transport
    wait_for_text(transport, "Q=QUIT", timeout=60.0, verbose=False)
    write_bytes(transport, 0x0339, bytes([0x4C, 0x39, 0x03]))  # safety loop

    # ... use transport for testing ...

    mgr.release(inst)
```

### Why not ViceProcess directly?

- **Port collisions**: `ViceConfig` defaults to port 6502. Multiple agents using `ViceProcess` directly will fight over the same port.
- **PID conflicts**: Without `ViceInstanceManager`, agents use `pkill x64sc` to clean up "zombie" instances, killing other agents' active VICE processes.
- **Manual plumbing**: `ViceInstanceManager` handles `PortAllocator.allocate()` -> `take_socket()` -> `close()` -> `ViceProcess.start()` -> retry-connect `BinaryViceTransport` -- all automatically.

---

## Module: backends.vice_manager

### `ViceInstanceManager`
Manages a pool of VICE instances with cross-process-safe port allocation.
```python
with ViceInstanceManager(
    config=ViceConfig(prg_path="build/prog.prg", warp=True),
    port_range_start=6511,
    port_range_end=6531,
    max_retries=3,  # retry with exponential backoff on failure
) as mgr:
    inst = mgr.acquire()  # -> ViceInstance
    # inst.port, inst.transport, inst.process, inst.pid
    mgr.release(inst)
```

### `ViceInstance`
Returned by `mgr.acquire()`. This is the primary handle for all VICE interaction.
- `.port: int` -- The allocated port (from PortAllocator)
- `.transport: BinaryViceTransport` -- Pre-configured binary transport on the correct port
- `.process: ViceProcess` -- The underlying VICE process
- `.pid: int | None` -- PID of the VICE OS process (`None` if adopted/unmanaged)

### `PortAllocator`
Cross-process-safe port allocator. **Used internally by `ViceInstanceManager`** -- do not use directly.

Uses OS-level `bind()` + file-based `flock()` locks to hold ports so concurrent processes cannot claim the same port. The file lock bridges the TOCTOU gap between closing the reservation socket and VICE binding.
- `allocate(allow_in_use=False) -> int` -- Reserve next free port (held via `bind()` + file lock)
- `take_socket(port) -> socket | None` -- Retrieve and remove the reservation socket (close it before VICE starts)
- `take_lock(port) -> PortLock | None` -- Retrieve and remove the file lock (caller becomes responsible for releasing)
- `release(port)` -- Free port and close any held socket/lock
- `allocated_ports -> frozenset[int]` -- Snapshot of allocated ports
- `is_port_in_use(port) -> bool` -- Check for active TCP listener (static method)

### `PortLock`
File-based cross-process lock using `fcntl.flock()`. **Used internally by `PortAllocator`** -- do not use directly.

Lockfiles are stored in `/tmp/c64-test-harness-{uid}/` on macOS (where `$XDG_RUNTIME_DIR` is normally unset), else `$XDG_RUNTIME_DIR/c64-test-harness/`. The kernel auto-releases locks when the process exits (crash-safe).
- `acquire() -> bool` -- Non-blocking exclusive lock; writes metadata (PID, timestamp)
- `release()` -- Unlock fd (best-effort). Does NOT delete lockfile (inode race safety)
- `update_vice_pid(pid)` -- Update metadata with VICE process PID
- `read_info() -> dict | None` -- Read metadata without locking (diagnostics)
- `cleanup_stale(lock_dir=None) -> int` -- Class method; removes lockfiles from dead PIDs
- Context manager support (`with PortLock(port):`)
- `.port` / `.held` properties

---

## Module: transport

### `C64Transport` (Protocol)
Abstract transport interface. Concrete implementations: `BinaryViceTransport`, `Ultimate64Transport`, `HardwareTransportBase`.

Methods:
- `read_memory(addr: int, length: int) -> bytes` -- Read raw bytes. A span that would run past `$FFFF` raises `ValueError` (no silent wrap to `$0000`). On VICE it halts the 6510 until `resume()` (so does `write_memory`, and every other monitor command); on the U64 it is DMA and the machine keeps running.
- `write_memory(addr: int, data: bytes | list[int], *, override: str | None = None) -> None` -- Write bytes to C64 memory. `override="reason"` bypasses `MemoryPolicy` for one call (logged at WARNING). A span that would run past `$FFFF` raises `ValueError` — `override` does not bypass that check.
- `read_screen_codes() -> list[int]` -- Read raw screen code bytes (cols * rows values)
- `inject_keys(petscii_codes: list[int]) -> None` -- Inject PETSCII key codes into keyboard buffer
- `inject_joystick(port: int, value: int) -> None` -- Joystick port 1 or 2; value bits 0-4 = up/down/left/right/fire. **Active-high protocol convention**: bit set = pressed; both backends invert internally for their active-low lines (U64 CIA ports; VICE's raw `JOYPORT_SET` lines, which also take a 0-based port the transport translates). **On VICE this needs `ViceConfig(joyport_io_simulation=...)`**: `(2,)`, `(1,)`, `(1, 2)` or `True` (both) attaches the I/O-simulation joyport device (`-controlport<N>device 37`) to those ports only; without it VICE accepts the write and delivers it nowhere, so the transport raises `ViceJoyportNotAttachedError` (naming the option and port; an `extra_args`/user config that re-sets the device is the likely cause when the option is set; not retried by the manager). **Prefer `(2,)`**: with port 1 attached VICE ANDs the device's always-zero bits 5-7 into every `$DC01` read, so the guest's keyboard scan sees keys held (measured VICE 3.10: `$CB=$3F`, `$028D=$03`, charset toggled; `send_text` still works). Bits 5-7 are not portable (U64 writes them, VICE drops them). The device powers up with every line low; `ViceInstanceManager` releases the attached ports to idle and resumes at launch, a hand-launched `ViceProcess` must `inject_joystick(N, 0)` for each itself. Port 2 is read at `$DC00`, port 1 at `$DC01`; sample them on the 6510 (KERNAL scan off, CIA ports as inputs), not from the host (`tests/test_inject_joystick_vice.py`). Persistence differs: VICE holds the state until the next call; the U64 write is one-shot (KERNAL rewrites the CIA ports at ~60 Hz), so sustained input needs re-injection or a paused machine.
- `set_speed(multiplier: int | None) -> None` -- Backend-agnostic CPU-speed control. `multiplier=1` is native 1 MHz (warp off / turbo off); `multiplier=None` is max speed (VICE warp on / U64 probed device maximum — 64 MHz on C64U, 48 on U64E, 48 fallback). U64 accepts discrete turbo multipliers (2–48, plus 64 on the C64 Ultimate generation; generation-foreign speeds raise `ValueError` locally when the preset probe succeeded); VICE raises `NotImplementedError` for any multiplier other than `1` / `None` because the 6510 has no discrete CPU-speed steps natively.
- `get_speed() -> int | None` -- Current multiplier; `None` means "as fast as possible" (VICE warp / unrecognised U64 turbo step).
- `reset(scope: str = "cpu", *, drive: str | int | None = None) -> None` -- `scope="cpu"` soft-resets the 6510; `scope="machine"` is the backend's fullest reset — deliberately loose cross-backend wording, since it is a VICE hard reset but on U64 a C64-level `reboot()` that leaves the firmware running (see `Ultimate64Transport.reset`); `scope="drive"` requires `drive=` (0..3 on VICE, "a"/"b" on U64).
- `read_framebuffer() -> dict` -- Captures one frame. Backend-specific layout (`debug_rect`, `inner_rect`, `bpp`, `palette`, `bytes`); on U64 captures one UDP video frame, on VICE pulls via the binary-monitor display command.
- `read_palette() -> list[tuple[int,int,int]]` -- Active VIC palette as 16 RGB triples.
- `resume() -> None` -- Resume CPU execution
- `close() -> None` -- Release resources / close connection

Properties:
- `screen_cols -> int` -- Number of screen columns (typically 40)
- `screen_rows -> int` -- Number of screen rows (typically 25)

`read_registers()` is **VICE-only** — see `BinaryViceTransport` below. It was removed from the cross-backend protocol in PR #121 (ab49939) because the U64 REST API has no CPU-register endpoint.

### Exceptions
- `TransportError` -- Base exception
- `ConnectionError` -- TCP connection to VICE monitor failed (port not ready)
- `TimeoutError` -- Operation timed out

---

## Module: memory

All functions take `transport` as first arg (stateless).

- `read_bytes(transport, addr, length) -> bytes` -- Read bytes from addr. Contains legacy auto-chunking at 256 bytes (unnecessary with binary transport but harmless). A snapshot primitive: it never resumes, so on VICE the machine stays halted after it — like every read helper in this module except `wait_for_memory`.
- `wait_for_memory(transport, addr, expected, *, length=None, timeout=10.0, poll_interval=0.05) -> bytes | None` -- (v0.13.0+) Poll until memory matches, keeping the program running (#514). `expected` is an int byte, `bytes`, or a predicate over the bytes read (`length` defaults to 1, or to `len(expected)`). Returns the matching bytes, `None` on timeout; memory is always read at least once. On a transport whose accesses halt the CPU (VICE, and anything that does not declare `halts_cpu_on_access = False`; `HardwareTransportBase` declares `False`, so the U64 and any backend built on it are non-halting) it resumes after every non-matching read and in a `finally`, so the machine is running on every exit path; on the U64 it never resumes. Re-exported from the package root. The way to wait on a flag after `goto()`.
- `read_bytes_chunked(transport, addr, length, chunk_size=128) -> bytes` -- Explicitly chunked read for large regions. A chunk that comes back short is retried once, then raises `ShortReadError` instead of silently returning a truncated, misaligned result.
- `ShortReadError` -- Raised by `read_bytes_chunked` on a persistent short chunk. Attributes: `.addr`, `.requested`, `.got`. (Import from `c64_test_harness.memory`; not re-exported from the package root.)
- `read_bytes_verified(transport, addr, length, *, max_attempts=2) -> bytes` -- Re-reads on disagreement until two consecutive reads match; raises `FlakeyReadError` if `max_attempts` reads all disagree pairwise. Diagnostic added in PR #88 for downstream tests suspecting issue-#88-style flakey reads (VICE binary monitor response-type misrouting). Doubles wire traffic per read — only use when a flake is actively suspected; the PR also tightened the read path to raise `TransportError` on `response_type` mismatch, which is usually the faster diagnostic.
- `FlakeyReadError` -- Raised by `read_bytes_verified` on persistent disagreement. Attributes: `.addr`, `.length`, `.attempts: list[bytes]` (the disagreeing reads in order). Inspect to distinguish structured corruption (every-other-byte ±1) from random truncation.
- `write_bytes(transport, addr, data) -> None` -- Write data to addr (accepts bytes or list[int]). Auto-chunks. On an Ultimate transport it chunks at `transport.rest_put_chunk_size` (the client's `write_mem_query_threshold`, capped at 128), so every chunk is a PUT on every grade (#252). On a post-safe device that is more, smaller requests, a cost accepted by owner decision 2026-09-15. On VICE and other transports it chunks at 84 bytes, the legacy text-monitor limit (unnecessary with the binary transport but harmless). Subject to `MemoryPolicy` enforcement at the transport (see "Memory Safety" section above).
- `read_word_le(transport, addr) -> int` -- Read 16-bit little-endian
- `read_dword_le(transport, addr) -> int` -- Read 32-bit little-endian
- `hex_dump(transport, addr, length) -> str` -- Formatted hex dump string

---

## Module: execute

All functions take `transport: BinaryViceTransport` as first arg (stateless). These functions use the binary monitor's native checkpoint and register commands.

- `load_code(transport, addr, code) -> None` -- Write executable bytes (semantic alias for `write_memory`). It chunks exactly as `write_memory` does (#252): on a U64 not graded `writemem_post_safe` (leak-prone, unprobed or unknown) a blob above `write_mem_query_threshold` is split into PUT-sized pieces that leave no `/Temp` attachment — at the price of no longer being one DMA transaction, so the 6510 runs between pieces — while on a post-safe device it stays one POST, which that firmware collects. That matters because most real builder output is over the ceiling, and the size depends on the arguments — at 0e56950: `build_socket_write` 176 (446 with `turbo_safe=True`; payload-independent), `build_ping_and_wait_code` 336 plain but 515 with ARP + drain + `drain_status_addr`, `build_icmp_responder_code` 783 with `my_mac` set (481 without, but `my_mac` is the form the RR-Net pattern requires). Every variant is over 128, so on a leak-prone grade every one of them is chunked. `memory.write_bytes` gives the same PUT-only result on **every** grade, post-safe included: it chunks at the transport's `rest_put_chunk_size` (the client threshold, capped at 128), a choice made by owner decision 2026-09-15 (#252). See PATTERNS § "`/Temp` attachment hygiene".
- `set_register(transport, name, value) -> None` -- Set CPU register via `transport.set_registers({name: value})`
- `goto(transport, addr, *, cold=False) -> None` -- Set PC via `transport.set_registers({"PC": addr})` then `transport.resume()`. A **one-way** jump: control never returns, so nothing is restored. This is **not** the `jsr()` defect of #183 despite that issue's wording (corrected in a comment there; see #192) -- a restore needs a moment when control comes back, and `goto()` has none. By default the target inherits the stack frame and `I` flag of whatever the monitor halted, interrupt handler included. `cold=True` writes `SP=$FF` and `FL=$20` (`I` and `D` clear) alongside `PC` in the same register command: "start this as if nothing was running". It does **not** reset the machine (vectors, I/O and zero page are as the previous program left them) and does **not** acknowledge a pending interrupt, so a target entered with `I` newly cleared may take that interrupt at once. It needs `SP` and `FL` in the transport's register map; a map without them refuses the whole write, leaving the CPU halted where it was. The alternative is caller-side: rebuild `SP` in the target, e.g. the warm-start `JMP ($A002)` idiom in `sid_player.py` (which wants BASIC running afterwards and so cannot use `cold`). Not the same knob as `jsr()`'s `preserve_state`, which asks for the opposite. The target runs only until the next monitor command: a later `read_bytes` halts it again until `resume()`, so wait on it with `wait_for_memory` or `wait_for_text`, never a bare read loop (#514).
- `set_breakpoint(transport, addr) -> int` -- Calls `transport.set_checkpoint(addr)`, returns checkpoint ID
- `delete_breakpoint(transport, bp_id) -> None` -- Calls `transport.delete_checkpoint(bp_id)`
- `wait_for_pc(transport, addr, timeout=5.0) -> dict` -- Calls `transport.wait_for_stopped()` then verifies PC; returns register dict; CPU is **paused** on return
- `jsr(transport, addr, timeout=5.0, *, scratch_addr=0x0334, override=None, recover_on_timeout=False, preserve_state=True) -> dict` -- Call subroutine via trampoline, wait for RTS; CPU is **paused** on return. Works reliably for both short and long-running computations (event-based, no polling). With `recover_on_timeout=True`, a routine that never returns raises `RoutineHung` (a `TimeoutError` subclass) after restoring SP and proving the trampoline live with an `RTS` probe; `recovered`, `elapsed`, `addr`, `hung_pc`, `detail` carry the outcome (PATTERNS § "Probing a routine that may hang"). Default `False`: a bare `TimeoutError`, as before. `preserve_state=True` (default) reads the pre-call `PC`/`SP`/`FL`/`A`/`X`/`Y` before the hijack and writes them back in one register command after the `RTS`, so a call that landed mid-interrupt no longer abandons the handler's frame or leaves `I` set forever, and one that landed mid-loop does not resume the loop with the routine's index (#556). The returned dict is read before that restore and is the only place the routine's `A`/`X`/`Y` can be read. **Nothing** is put back on timeout. Pass `preserve_state=False` where the routine's own flag, stack or register effects must survive on the machine.
- `RoutineHung(TimeoutError)` -- Raised by `jsr(..., recover_on_timeout=True)` when the routine hangs. `recovered=False` means the next call on that transport is not safe. Re-exported from the package root.
- `RECOVERY_PROBE_TIMEOUT = 5.0` -- Seconds the recovery `RTS` probe waits for its landing.
- `run_subroutine(target, addr, *, timeout=30.0, poll_cadence=0.005, trampoline_addr=0x0360, override=None) -> None` -- Cross-backend "call sub and wait for RTS". Takes a `TestTarget` (not a transport). On VICE wraps `jsr()`. On U64 installs a 14-byte sentinel trampoline at `trampoline_addr` (default `$0360`, cassette buffer; flag bytes at `$03F0`/`$03F1`), triggers it via `SYS <addr>` keystroke (assumes BASIC READY), and host-polls the done flag every `poll_cadence` seconds — sub-millisecond cadence is permitted and useful for short routines (issue #82). Raises `TimeoutError` on U64 only; the message distinguishes "never started" (running flag still `0x00`) from "started but never returned" (running flag `0x01`, done flag never `0x02`). Re-exported from the package root.
- `parse_basic_sys_address(prg, *, basic_start=0x0801) -> int | None` -- Walks the tokenised BASIC stub line by line and returns the `SYS` operand (`10 SYS2061` as cc65 emits it; `SYS(2061)` accepted; text inside quotes and after `REM` ignored), or `None`. A PRG not loading at *basic_start* is not BASIC and yields `None` whatever bytes it holds.
- `run_prg_via_sys(target, prg, *, sys_addr=None, reset=True, boot_timeout=25.0, verify_timeout=10.0, settle_after_ready=None, reselect_cartridge=True) -> int` -- Load a PRG by `write_memory`, re-verify its head by read-back until the post-`READY.` settle has elapsed (default 2 s on a U64 after a reset (6 s before #664), 0 otherwise — #216 saw `$0801/$0802` zeroed 2–5 s after a banner that could be the old prompt; #664 measured 60 of 60 trials on two 3.15a development builds (2026-12-16/22) with nothing rewriting them after the new `READY.`, other firmware unmeasured; the re-verification is the guarantee, the settle an optimisation), start it with a typed `SYS`, then resume; returns the entry address used. Raises `TransportError` if the head never reads back intact `verify_timeout` s past the window, or if the body past the head reads back different (refuses to `SYS`; the error carries `mismatch_count`, `mismatch_first`, `mismatch_last` as addresses, `mismatch_expected`/`mismatch_got` bytes from the first difference, and `mismatch_read_length`; the byte total and read length cover the span after the 64-byte head, and bytes missing from a short read-back count as differing). Body bytes under BASIC ROM (`$A000-$BFFF`) and KERNAL ROM (`$E000-$FFFF`) are written but not read back, because a bank-0 host read sees ROM there (on VICE the monitor's `ram` bank could verify it; not implemented): a WARNING names each skipped range and the rest keeps its full check. The spans under ROM are written a second time once the settle window has passed. The KERNAL RAM test stops at `$A000` and leaves `$55` there, and the pre-reset prompt stays readable about 2.19 s after the reset call (measured, n=10 on each of an Ultimate 64 Elite and C64 Ultimate hardware, 3.15a development builds), so a bare `READY.` wait used to return while the test was still running (#633). With `reset=True` the function now plants a sentinel at `$FE` before the reset and writes only once it has cleared and the jiffy clock runs; the second write is defence in depth. A reset after the call leaves `$55` at `$A000` again. Device check: `tests/test_run_prg_via_sys_rom_shadow_live.py` (`ROMSHADOW_LIVE=1`) ran 3 of 3 on a U64 Elite on a 3.15a development build, 2026-12-14, on the final head of PR #628, all three legs including the body starting at `$A000` with a reset (before that it failed once at an early head and passed 3 of 3 at the next); unpaired. A body touching the I/O window `$D000-$DFFF` raises `ValueError` before any config PUT, reset or write. Takes a `TestTarget` or a bare transport; works on both backends. Exists because the firmware's runner load path (`Ultimate64Client.run_prg()`/`load_prg()`) deselects an external cartridge, stickily across every `reset()`, until `Cartridge Preference` is PUT again (#217); on a U64 whose preference reads `External` the helper re-PUTs it before writing (`reselect_cartridge=False` opts out; a failed PUT is a WARNING). `reset=True` resets and waits for `READY.` (`TimeoutError` if the reset does not finish, or `READY.` does not appear, within `boot_timeout`; a machine whose reset does not run the KERNAL RAM test, e.g. under an autostart cartridge, needs `reset=False`); `sys_addr` defaults to the stub's own `SYS` (`ValueError` if none). Re-exported from the package root. Unit test: `tests/test_run_prg_via_sys.py`.

### `jsr()` internals
0. Reads the register file, unless `preserve_state=False`
1. Writes trampoline at `scratch_addr`: `JSR $addr; NOP; NOP` (5 bytes)
2. Sets checkpoint at `scratch_addr + 3`
3. Sets PC to `scratch_addr` and resumes CPU
4. Calls `wait_for_stopped()` until checkpoint fires, verifies PC
5. Deletes checkpoint
6. Writes `PC`/`SP`/`FL`/`A`/`X`/`Y` back in one `set_registers` command. **Success path only** — the restore sits outside the `try`/`finally`, so a timeout leaves the register file alone for the recovery probe to read. Note this is the opposite structural choice from the screen waiters, which resume in a `finally` precisely so every path is uniform; here a hung routine must stay visibly hung.

Step 0/6 preserve `PC`/`SP`/`FL`/`A`/`X`/`Y`. Recovery (below) restores `A`/`X`/`Y`/`SP`/`FL`. The sets differ by `PC` deliberately: recovery is putting a *usable* machine back, step 6 is putting the *interrupted* one back, and only the latter needs `PC`.

With `recover_on_timeout=True`, step 4 timing out adds: read registers (binmon answers while the CPU spins), restore the register file (A, X, Y, SP, FL) captured before step 1 in one command, rewrite the trampoline as `20 lo hi EA 60` — `JSR scratch_addr+4; NOP; RTS`, the spare second `NOP` byte becoming the `RTS` — and run steps 2-5 against it with `RECOVERY_PROBE_TIMEOUT`, require PC == `scratch_addr + 3`, then raise `RoutineHung`. Recovery writes nothing outside the five trampoline bytes the call already owns.

---

## Module: disasm

- `disassemble(mem, base, *, upper=True) -> list[str]` -- Render a memory window (`bytes`) as one line per 6502/6510 instruction in classic monitor layout (`C000  AD 01 DE  LDA $DE01`), starting at address `base`. All 256 opcodes decode, illegal ones included, each with its real length, so a listing never desynchronises at an illegal instruction — the exact place a `RoutineHung.hung_pc` diagnostic looks. Dependency-free; not wired into `jsr()`/`RoutineHung` itself, but useful alongside `.hung_pc` for rendering what the CPU was executing. `scripts/dis6502.py` is a thin CLI over this module (no opcode table of its own).
- `instruction_length(opcode) -> int` -- Byte length of one instruction from its opcode.

---

## Module: screen

- `ScreenGrid` -- Parsed screen state (40x25 character grid)
- `wait_for_text(transport, needle, timeout=60.0, poll_interval=2.0, verbose=True, on_progress=None) -> ScreenGrid | None` -- Poll screen RAM until text appears. Returns `None` on timeout. **Note:** `verbose` defaults to `True` (dumps screen on every poll) — pass `verbose=False` for quiet operation. The CPU is **running** on return, on every exit path; the grid was captured before that resume, so if you need the machine halted alongside the grid your next read halts it again. Best-effort: a `resume()` that raises is logged at WARNING on `c64_test_harness.screen` and swallowed (issue #191).
- `wait_for_stable(transport, timeout=10.0, poll_interval=0.5, stable_count=3) -> ScreenGrid | None` -- Wait for screen to stop changing. Returns `None` on timeout. The CPU is **running** on return, on every exit path, same caveat as `wait_for_text()`.

---

## Module: keyboard

- `send_text(transport, text) -> None` -- Type text into C64 keyboard buffer (max 10 chars at a time, auto-chunks)
- `type_command(transport, command) -> None` -- `send_text` with SHIFT+RETURN (`SHIFT_RETURN = 0x8D`) first, so the command starts on the next line: the line it leaves is not executed, and quote/insert/reverse mode is cleared (#658). It does not clear the row it lands on, so old text on that row past the command is still read. Use it to type `SYS`/`LOAD`; `command` carries its own `\r`.
- `send_key(transport, char_or_code) -> None` -- Send single keypress: a one-char `str` (e.g., `"\r"` for RETURN) or a PETSCII `int`

---

## Module: labels

### `Labels`
Inherits from `collections.abc.Mapping[str, int]` (v0.12.4+). Parses both standard `al C:XXXX .name` lines and ld65's address-space-neutral `al XXXXXX .name` form (labels with addresses above 0xFFFF — e.g. REU offsets).

- `Labels.from_file(path) -> Labels` -- Parse VICE-format label file
- `labels.address(name) -> int | None` -- Lookup address by label name
- `labels.name(addr) -> str | None` -- Reverse lookup
- `labels[name] -> int` -- Dict-style access (raises `KeyError`)
- `name in labels` -- Membership test
- `len(labels)` / `iter(labels)` / `for name, addr in labels.items()`
- `labels.keys()` / `.values()` / `.items()` / `.get(name, default)` -- inherited from `Mapping`
- `dict(labels)` -- round-trip to plain dict (main reason the Mapping inheritance was added)

---

## Module: config

### `HarnessConfig`
Dataclass with all settings. Load from:
- `HarnessConfig.from_toml(path)` -- TOML config file
- `HarnessConfig.from_env(prefix="C64TEST_")` -- Environment variables

Key fields:
- `vice_executable` (default "x64sc")
- `vice_port` (default 6502)
- `vice_warp` (default True)
- `vice_console` / `vice_minimize` (default True) -- recorded but **not wired**: nothing builds a `ViceConfig` from a `HarnessConfig`, so these do not reach the launch. `-console` / `-minimized` are controlled by `ViceConfig(console=..., minimize=...)`.
- `vice_prg_path` (default "")
- `vice_acquire_retries` (default 3) -- retry count for `ViceInstanceManager.acquire()` on startup failure
- `screen_poll_interval` (default 2.0) -- poll interval for `wait_for_text()`/`wait_for_stable()`. Decrease for graphics-heavy tests.
- `vice_ethernet` (default False) -- enable CS8900a ethernet cartridge emulation
- `vice_ethernet_mode` (default "rrnet") -- "rrnet" or "tfe"
- `vice_ethernet_interface` (default "") -- host network interface. Values typically come from `tests/bridge_platform.py` (`feth0`/`feth1` on macOS, `tap-c64-0`/`tap-c64-1` on Linux).
- `vice_ethernet_driver` (default "") -- `"pcap"` on macOS, `"tuntap"` on Linux (see `bridge_platform.ETHERNET_DRIVER`).
- `vice_ethernet_base` (default 0xDE00) -- I/O base address
- `u64_baseline_on_entry` (default `None`, tri-state) -- U64 reset-on-entry to factory default (issue #227). TOML `[u64] baseline_on_entry = true` (a TOML `false` is an explicit off); env `U64_BASELINE_ON_ENTRY=1` — the one name, resolved by `from_env()` through the same precedence the manager uses (`C64TEST_U64_BASELINE_ON_ENTRY` wins when both are set). `None` means "nobody asked": pass it straight through as `UnifiedManager(..., baseline_on_entry=cfg.u64_baseline_on_entry)` and the manager resolves it at `acquire()` — env var first, then the device's generation (on for the `ultimate` and `cbm` generations, off for an unreadable generation; #285, #533). Keeping it `None` is what stops the wiring from turning an inherited default into an explicit request, and what keeps the shell switch working for consumers that wire the config.

**Note:** `HarnessConfig` does not include `vice_ethernet_mac`. MAC addresses are configured directly via `ViceConfig.ethernet_mac` or auto-generated by `ViceInstanceManager`.

---

## Module: backends.vice_lifecycle

### `ViceConfig`
Dataclass for VICE configuration. **Pass to `ViceInstanceManager`, not `ViceProcess` directly.**

**Jams follow `monitor`.** With `monitor=True` (default; `ViceInstanceManager` forwards its base config's value) the harness emits `-jamaction 0`; while a binary-monitor client is *connected* (S `monitor_binary.c:2110-2113`) VICE hands the jam to it (S `machine.c:131-139`), the machine stops, and `wait_for_stopped()` raises `TransportError` naming the jammed PC. With `monitor=False` it emits `-jamaction 1`: `0` would open a blocking GTK jam dialog in a windowed VICE with no monitor client (S `machine.c:140`), and under `1` the 6510 halts silently in place — `JAM()` does `CLK++` and never advances the PC (S `maincpu.c:607-628`) — so a jam looks like a hang. With `monitor=True` but no client connected, `console=True` halts silently and `console=False` opens the GTK dialog. Keep the monitor on and connected if you need jams reported.
```python
ViceConfig(
    executable="x64sc",
    prg_path="build/program.prg",
    port=6502,              # Overridden by ViceInstanceManager
    warp=True,
    ntsc=True,
    sound=False,
    monitor=True,           # Binary monitor on; also selects -jamaction 0 (jam -> TransportError) vs 1 (silent halt)
    console=True,           # Headless (-console): no window, no focus stealing
    minimize=True,          # Only when console=False: start window minimized
    extra_args=[],
    disk_image=None,        # DiskImage instance
    drive_unit=8,
    # Ethernet / CS8900a
    ethernet=False,         # Enable CS8900a ethernet cartridge
    ethernet_mode="rrnet",  # "rrnet" (matches ip65 + physical cart) or "tfe"
    ethernet_interface="",  # Host interface; use bridge_platform.IFACE_A / IFACE_B
    ethernet_driver="",     # "pcap" (macOS) or "tuntap" (Linux); see bridge_platform.ETHERNET_DRIVER
    ethernet_base=0xDE00,   # I/O base address
    ethernet_mac=b"",       # 6-byte MAC (empty = auto-generated by manager)
    joyport_io_simulation=False,  # (2,) / (1,) / (1, 2) / True: attach the I/O-simulation joyport device so inject_joystick reaches the CIA (see C64Transport.inject_joystick)
    # Platform: launch VICE as root via `sudo -n` (macOS BPF attach needs it)
    run_as_root=None,       # None = auto: ethernet + root-gated driver + no capability
)
```

**`ViceInstanceManager` forwards the whole `ViceConfig` to every instance** (`dataclasses.replace`, #630), overriding only `port` and `text_monitor_port`; `run_as_root` and `soundvolume` therefore take effect on the manager path. File-valued fields (`sound_record_file`, `soundarg`, `exit_screenshot`, `event_snapshot_dir`) are forwarded as given, not made unique per instance: with several instances a shared path is written by all of them, so a file-path field is safe only when the manager runs a single instance.

**Platform behavior — `run_as_root`**: Tri-state. `None` (the default) resolves to `True` when `ethernet=True`, the driver is one VICE gates behind `archdep_rawnet_capability()` (pcap — every macOS launch; Linux `tuntap` is ungated), and the launch lacks that capability (`geteuid()==0`, or `CAP_NET_RAW` on Linux; for a binary reporting `RAWNET_BPF_PERMISSIONS yes` — the patched build from `scripts/build-vice-eth.sh`, which the harness prefers on macOS — also an openable `/dev/bpf*` node). For stock VICE `/dev/bpf*` permissions are **not** part of it — `bpf_capture_available()` has been removed. Setting `False` on a launch that needs root is *refused* (`ViceElevationRequiredError`), because unelevated VICE SIGSEGVs rather than degrading; `VICE_ETHERNET_ALLOW_UNELEVATED=1` opts out. When True, `ViceProcess` launches x64sc via `sudo -n`, tracks the root-owned x64sc (a child or, under sudo's `use_pty`, a grandchild of the wrapper) via `_find_x64sc_child_pid()`, and `stop()` signals the sudo wrapper, which relays to x64sc; its `sudo -n kill -9` escalation needs a NOPASSWD rule for `kill` that the bench sudoers does not grant, so an x64sc that survives is logged at WARNING with its PID. The NOPASSWD entry must name the exact x64sc path launched.

A `rawnet_arch_pre_reset+8` NULL deref during `cs8900_activate` means **no driver was selected**, which on macOS means a stock binary was launched without root: its `archdep_rawnet_capability()` gates driver selection on `geteuid()==0` and never reads `/dev/bpf*` (the patched build also accepts a read-write `/dev/bpf*` node; with neither, the harness refuses the launch). (Issue #144 read the same crash as "ethernet compiled out"; that was wrong — Homebrew's bottle has the full rawnet surface.) The harness now refuses such a launch instead of crashing; see `docs/development.md` macOS caveats.

**RR-Net is the default** (changed from TFE in PR #44). The register layout matches ip65's `cs8900a.s` and the physical RR-Net cartridge. Requires setting `$DE01` bit 0 (clockport enable) before any CS8900a access — all harness code builders do this automatically.

**MAC address handling**: VICE has no CLI flag for CS8900a MAC addresses. When `ethernet=True` and `ethernet_mac` is empty, `ViceInstanceManager` auto-generates a unique locally-administered MAC (`02:c6:40:xx:xx:xx`) per instance and programs the CS8900a Individual Address registers after transport connects. Set `ethernet_mac` explicitly to override.

### `ViceProcess`
**Used internally by `ViceInstanceManager`** -- do not use directly.

Context manager for VICE lifecycle. Always launches VICE with `-binarymonitor`.
```python
# INTERNAL USE ONLY -- use ViceInstanceManager instead
with ViceProcess(config) as vice:
    # vice.pid -> int | None
    # vice.stop() called automatically on __exit__
    pass
```

`ViceInstanceManager._start_or_adopt()` uses a retry-connect pattern to establish a `BinaryViceTransport` connection after starting VICE, rather than a dedicated wait method.

Static methods:
- `ViceProcess.kill_on_port(port) -> bool` -- Kill process listening on port (macOS `lsof`, Linux `/proc/net/tcp`)
- `ViceProcess.get_listener_pid(port) -> int | None` -- Return PID of process listening on port (macOS `lsof`, Linux `/proc/net/tcp`)

---

### SID emulation predicates and ethernet launch planning (`backends.vice_lifecycle`, `backends.vice_elevation`; package-root exports)
- `headless_sid_config(wav_path=None, *, base=None, silent=True, soundrate=44100, soundoutput=1) -> ViceConfig` -- a config whose SID is really emulated with no audio hardware: sound on, `wav` sound device draining into a file (`None` allocates a temp file the caller owns), `-soundvolume 0` when `silent`. For register-domain reads (`$D41B`/`$D41C`, envelopes); the WAV is silence while `silent=True`. `base` keeps every field except the sound ones it sets; with `silent=True` a base that sets `sound_record_driver` / `sound_record_file` raises `ValueError`. For audio-domain work use `render_wav`.
- `sid_emulation_enabled(config) -> bool` -- a configuration predicate: True when the launch will clock reSID. `sound=False` leaves the core off and `$D400-$D41F` answers from the sound-off fallback (`$D41B` reads `maincpu_clk % 256`, plausible data that is not SID data); a configured `sounddev` forces sound on regardless.
- `sid_sound_device_drains(config) -> bool` -- False only for a device known not to drain (`"dummy"`: the core runs and registers go stale); file writers (`wav`, `iff`, `aiff`, `voc`) drain, and an empty `sounddev` counts as draining because the platform default cannot be known here.
- `warn_if_sid_reads_unemulated(config, addr, length=1) -> bool` -- logs a WARNING (never raises) when a read at `addr` for `length` would hit the sound-off fallback; True when it warned.
- `plan_vice_launch(cfg, argv) -> ViceLaunchPlan` -- what `ViceProcess` calls to decide how to exec an ethernet launch: `ViceLaunchPlan(argv, elevated, sudo_wrapped)`, `sudo -n` wrapped when root is needed and obtainable; raises `ViceElevationRequiredError` when it is needed and not (opt out with `VICE_ETHERNET_ALLOW_UNELEVATED=1`). `ViceEthernetError` (a `RuntimeError`) is the base of `ViceEthernetBinaryError` (no ethernet-capable x64sc) and `ViceElevationRequiredError`, so one `except ViceEthernetError` covers both launch refusals. `vice_binary_supports_ethernet(path) -> bool` -- whether the x64sc at `path` was built with raw-network support (False for a missing path). No device contact.

## Module: backends.vice_binary

### `BinaryViceTransport`
The sole VICE transport backend, using VICE's binary monitor protocol (`-binarymonitor`). Provides a persistent TCP connection with ~0.08ms per command.

```python
# INTERNAL USE -- get transport from ViceInstance instead
transport = BinaryViceTransport(host="127.0.0.1", port=6502, timeout=5.0)
```

**TCP semantics**: Single persistent connection. CPU does NOT pause on connect. Commands are binary-framed with request IDs. `resume()` (Exit 0xAA) keeps the connection open. VICE pushes async Stopped events when checkpoints fire.

**C64Transport protocol methods:**
- `read_memory(addr, length) -> bytes`
- `write_memory(addr, data, *, override=None) -> None`
- `read_screen_codes() -> list[int]`
- `inject_keys(petscii_codes) -> None`
- `inject_joystick(port, value) -> None`
- `set_speed(multiplier)` / `get_speed()` -- maps `None`/`1` to VICE warp on/off; other multipliers raise `NotImplementedError` (no discrete CPU-speed steps natively). Works on default targets — warp control is hybrid: real `warp on`/`off` via the text monitor when connected (sees CLI `-warp` too), `Speed`-resource pseudo-warp (`Speed=1000000` / restore `Speed=100`) over the binary monitor otherwise; on the fallback path `get_warp` only reflects pseudo-warp set through this transport.
- `reset(scope="cpu", *, drive=None)` -- dispatches to VICE `CMD_RESET` 0 (cpu) / 1 (machine) / 8+idx (drive).
- `read_framebuffer() -> dict`
- `read_palette() -> list[tuple[int,int,int]]`
- `resume() -> None`
- `close() -> None`
- `screen_cols -> int` (property)
- `screen_rows -> int` (property)

**VICE-only methods (not on the cross-backend protocol):**
- `read_registers() -> dict[str, int]` -- every register VICE advertises at connect (`PC`, `A`, `X`, `Y`, `SP`, `FL`, `LIN`, `CYC`, …); `jsr()`'s `preserve_state` relies on `FL` being present. The U64 REST API has no CPU-register endpoint, so this was removed from `C64Transport` in PR #121.

**Binary monitor methods (used by execute.py functions):**
- `set_checkpoint(addr, *, temporary=False, stop_when_hit=True, enabled=True) -> int` -- Set execution checkpoint, returns checkpoint number
- `delete_checkpoint(num) -> None` -- Delete checkpoint by number
- `set_registers(regs: dict[str, int]) -> None` -- Set multiple registers at once (e.g. `{"PC": 0xC000, "A": 0x42}`)
- `wait_for_stopped(timeout=None) -> int` -- Wait for VICE Stopped event, returns PC value

**Key characteristics:**
- No write size limit (4096+ bytes verified)
- No reconnection overhead (persistent connection)
- Async checkpoint events (no polling needed for `jsr()`/`wait_for_pc()`)
- `resume()` does NOT destroy the connection
- CPU auto-pauses on every command -- `wait_for_text()` resumes between polls so the screen updates, and again in a `finally` whenever a read has halted the machine since, so it never hands back a stopped machine

---

## Module: parallel

- `run_parallel(manager, tests, max_workers=None) -> ParallelTestResult`
  - `manager`: any `BackendManager` — `ViceInstanceManager`, `Ultimate64InstanceManager`, or `UnifiedManager` (PR #124 / commit 940b711 generalised this from VICE-only).
  - `tests`: list of `(name, fn)`. What `fn` receives depends on the manager:
    - `ViceInstanceManager` → `fn(transport: BinaryViceTransport)` — legacy signature preserved by unwrapping `instance.transport` before invoking the callable.
    - Any other manager → `fn(instance)` — receives the acquired instance directly. For `UnifiedManager` that's a `TestTarget`; for `Ultimate64InstanceManager` it's an `Ultimate64Instance`. Both expose `.transport`.
- `ParallelTestResult` -- `.results`, `.all_passed`, `.exit_code`, `.print_summary()`
- `SingleTestResult` -- `.name`, `.passed`, `.message`, `.duration`, `.pid: int | None` (VICE process PID; `None` on hardware).
- Failure isolation: an `acquire()` failure (e.g. port exhaustion) is recorded as a failed `SingleTestResult` for that test — it does not abort the run or discard completed results. `max_workers=None` defaults to `len(tests)` capped at 10 (the port-allocator budget can't serve more concurrent instances); an empty `tests` list returns an empty `ParallelTestResult`.

---

## Module: disk

### `DiskImage`
Wraps VICE's `c1541` CLI for D64/D71/D81 image management.
```python
img = DiskImage.create("/tmp/test.d64", name="TEST DISK", fmt=DiskFormat.D64)
img.write_file("hello.seq", c64_name="hello", file_type=FileType.SEQ)
data = img.read_file_bytes("hello")
entries = img.list_files()  # -> list[DirEntry]
```

**Important**: Use **lowercase** `c64_name` so PETSCII filenames match C64 keyboard input.

### `DiskFormat` -- Enum: `D64`, `D71`, `D81`
### `FileType` -- Enum: `PRG`, `SEQ`, `USR`, `REL`, `DEL`
### `DirEntry` -- `.name`, `.blocks`, `.file_type`
### `DiskImageError`
Raised when a `c1541` operation fails (format, list, a file operation) or `c1541` is not on `PATH`.

---

## Module: ethernet

Helpers for CS8900a MAC address management. VICE has no CLI flag for MAC — must be programmed at runtime via PacketPage registers. `set_cs8900a_mac()` does a read-modify-write on `$DE01` (clockport enable) before the first PP access.

### `generate_mac(index: int) -> bytes`
Deterministic locally-administered MAC: `02:c6:40:xx:xx:xx` from index (0-16777215).

### `parse_mac(mac_str: str) -> bytes`
Parse `"02:c6:40:00:00:01"` (colon or dash separated) → 6 bytes.

### `format_mac(mac: bytes) -> str`
6 bytes → `"02:c6:40:00:00:01"`.

### `set_cs8900a_mac(transport, mac, base=0xDE00)`
Program the CS8900a Individual Address registers via PPPtr/PPData at PP offsets 0x0158-0x015D with host-side `write_memory`. CPU must be stopped (normal after binary monitor connect). **Works under VICE** (host `write_memory` reaches the emulated chip; measured 2026-09-05 by 6510 read-back of the IA) and is **useless on hardware**: a U64 host write to `$DE02`/`$DE04` never reaches the expansion port and host reads of the window are neither meaningful nor reproducible (issue #209) — use `bridge_ping.cs8900a_set_mac_inline_code(mac)` / `cs8900a_set_mac_code(mac)` from the 6510 there.

```python
from c64_test_harness import set_cs8900a_mac, generate_mac, parse_mac

# Auto-generate
mac = generate_mac(0)  # b"\x02\xc6\x40\x00\x00\x00"
set_cs8900a_mac(transport, mac)

# Explicit
mac = parse_mac("02:c6:40:00:00:42")
set_cs8900a_mac(transport, mac, base=0xDE00)
```

**Note**: `ViceInstanceManager` calls `set_cs8900a_mac()` automatically for ethernet-enabled instances. Manual use is only needed for standalone `ViceProcess` setups or non-standard base addresses.

---

## Module: capture

Host-side raw ethernet capture/injection for TX/RX ethernet tests, platform-selected: macOS `/dev/bpf*` via `BIOCSETIF` (issue #158; needs a BPF node this user can open — other-rw, or group-rw via ChmodBPF's `access_bpf` — and every dnsmasq rig on the bench holds one, so a chmod must cover `bpf4+` — see `docs/bridge_networking.md` § "Host-side capture on macOS (issue #158)" for the chmod/reboot caveats), Linux `AF_PACKET`/`SOCK_RAW` (needs `CAP_NET_RAW`/root; added 2026-09-01 and exercised only against faked syscalls — no Linux run is recorded). `open_capture(iface) -> PacketCapture` (import from `c64_test_harness.capture`, as `CaptureUnavailable`; neither is a package-root export) returns the platform implementation or raises `CaptureUnavailable` naming the remedy verbatim — skip tests with that message, not a paraphrase. `parse_bpf_records()` is the pure BPF-buffer parser, pinned without a device by `tests/test_capture.py`. Full design in `docs/bridge_networking.md`.

---

## Module: tests.bridge_platform

Platform-dispatch module for bridge/ethernet tests. **Tests MUST import from here instead of hardcoding `feth*`, `bridge10`, `pcap`, or the Linux `tap-c64-*` / `br-c64` / `tuntap` names.** Lives in `tests/` so it's importable from pytest fixtures and conftest without touching the library package.

### Constants (platform-dispatched at import time)

| Name | macOS (primary) | Linux (last passing run 2026-04-10; ethernet launch aborts, seen on 26.04 arm64 2026-12-27) |
|------|-------|-------|
| `IFACE_A` | `feth0` | `tap-c64-0` |
| `IFACE_B` | `feth1` | `tap-c64-1` |
| `BRIDGE_NAME` | `bridge10` | `br-c64` |
| `ETHERNET_DRIVER` | `pcap` | `tuntap` |
| `SETUP_HINT` | `"run sudo -n /usr/local/libexec/c64-harness/setup-bridge-feth-macos.sh"` when that copy is installed, else `"run sudo scripts/setup-bridge-feth-macos.sh"` | `"run sudo scripts/setup-bridge-tap.sh"` (same rule) |

### Helpers

- `iface_present(name: str) -> bool` — dispatches `ifconfig <name>` (macOS) vs `/sys/class/net/<name>` (Linux). Use in skip gates.
- `first_available_ethernet_iface() -> str | None` — returns the first interface whose name prefix matches the platform (`feth` / `tap`), or `None`.
- `bpf_attached_interfaces(pid) -> list[str]` — macOS: the interfaces a process holds a BPF attach on, read from `netstat -B` (never `lsof`, which returns nothing for a root-owned process). `probe_vice_pcap_ok` uses it to require a real attach.
- `probe_vice_pcap_ok(iface: str | None = None, timeout: float = 3.0) -> tuple[bool, str]` — **macOS-only** active probe. Launches a throwaway x64sc via `sudo -n` using the production `-addconfig` invocation to see whether the pcap driver survives cart activation; returns `(ok, reason)` where `reason` is a human-readable skip message on failure. Cached per-process — cheap to call many times.

### Env overrides for `probe_vice_pcap_ok`

- `MACOS_PCAP_DISABLED=1` — skip the probe, return `(False, ...)`. Use on hosts where pcap is known broken.
- `MACOS_PCAP_ENABLED=1` — skip the probe, return `(True, ...)`. Use on hosts where pcap is known working and you want to save the ~3s probe cost per test session.

### Skip-gate idiom: `elevation(kind, **kwargs)`, not ad hoc `skipif`

Don't hand-roll `iface_present`/`sudo_can_run` checks per module. `tests/conftest.py` registers one marker, `@pytest.mark.elevation(kind, **kwargs)`, covering four elevated prerequisites — each probed **at most once per session** (cached) and, on a miss, skipped with the remedy verbatim (the exact `sudo`/`visudo` line, or `sudo chmod o+rw /dev/bpf*`):

| `kind` | Checks | Default probe |
|---|---|---|
| `"vice_root"` | raw-network capability for the ethernet `x64sc`: the patched build with an openable `/dev/bpf*` node, or NOPASSWD sudo for the exact path | resolved ethernet binary; override with `binary="/path/to/x64sc"` |
| `"bridge_scripts"` | NOPASSWD sudo for the bridge lifecycle scripts | the platform's setup/teardown/cleanup trio at their **canonical repo path** (never a worktree's); override with `scripts=("name.sh", ...)` |
| `"bpf_nodes"` | a usable `/dev/bpf*` node (macOS only; always satisfied elsewhere) | opens and immediately closes at most one node |
| `"bridge_iface"` | the bridge interface(s) present and up | `IFACE_A`, `IFACE_B`, `BRIDGE_NAME`; override with `ifaces=(...)` for a subset |

```python
pytestmark = [
    pytest.mark.vice_live,
    pytest.mark.elevation("bridge_iface"),  # IFACE_A + IFACE_B + BRIDGE_NAME
]
```

Keep a module-specific gate (e.g. `probe_vice_pcap_ok`'s active launch-and-crash probe, or `BRIDGE_CLEANUP_LIVE` opt-in) as its own `skipif` alongside the marker — only the four *static* prerequisites above belong to `elevation(...)`.

A fixture that launches `ViceProcess(ethernet=True)` (rather than a test carrying the marker) should route through `start_vice_or_skip(config)` (in `tests/conftest.py`) instead of `with ViceProcess(config) as vice:` — it converts a mid-launch `ViceElevationRequiredError` (e.g. a bypassed preflight probe) into the same skip/fail + record, so the session-end notice covers it too.

`C64_REQUIRE_ELEVATION=1` mirrors `C64_REQUIRE_VICE=1` (the env var that fails a run instead of silently certifying the VICE backend from mocks when no `vice_live` test executes): a missing elevation prerequisite fails at setup instead of skipping, and `pytest_sessionfinish` always prints an `ELEVATION REQUIRED: N test(s) skipped` section — kind, count, remedy — whenever anything was skipped for elevation, without needing `-rs`. See `docs/development.md` "Live test gates" for the full writeup of both knobs.

---

## Module: verify

### `PrgFile`
Parse and verify C64 .PRG files:
```python
prg = PrgFile.from_file("build/program.prg")
# prg.load_address -> int
# prg.data -> bytes
```

- `prg.verify_load(transport, *, start=None) -> LoadCheck` -- after a KERNAL LOAD
  has finished, reads the end pointer EAL (`$AE/$AF`), ST (`$90`) and the payload at
  *start* (default: the file's load address; `start=0x0801` for `LOAD"NAME",8`).
  `LoadCheck` (frozen; exported at the package root) has `start`, `expected_end`,
  `end_pointer`, `status`, `content_diffs`, and the properties `complete` (end
  pointer and bytes both match) and `short` (the pointer stopped early). Gate on
  `complete`: ST=$40 and matching bytes also follow a short LOAD over an earlier
  copy, and clear `$AE/$AF` before typing the LOAD or a LOAD that never ran reads
  as the earlier one. A file ending at `$FFFF` completes with the pointer wrapped
  to `$0000`. Refuses a bool, out-of-range or past-`$FFFF` *start* with
  `ValueError` before any read. A short EAL or ST read, or a short chunk of a
  payload over 256 bytes, raises `ShortReadError`; a short read of a payload of
  256 bytes or less is counted in `content_diffs`.
  On an Ultimate, call it only once IEC I/O has stopped (#573; see PATTERNS
  § "Don't read C64 memory during IEC I/O on an Ultimate").

---

## Module: debug

- `dump_screen(transport, label="") -> str` -- Capture the screen, print the formatted dump to stdout and return it. A snapshot, not a waiter: like `ScreenGrid.from_transport`, it **leaves the CPU paused on VICE**, so calling it in a loop never advances the machine.

---

## Module: backends.hardware

### `HardwareTransportBase`
Optional base class for hardware backends. Provides default screen dimensions. Subclasses must implement all methods of the `C64Transport` protocol.

```python
class MyHardwareTransport(HardwareTransportBase):   # Ultimate64Transport is one
    def read_memory(self, addr, length):
        return self._device.read_mem(addr, length)
    # ... etc
```

Methods (all raise `NotImplementedError` -- subclasses must override -- except `close()`, which is a no-op):
- `read_memory(addr, length) -> bytes`
- `write_memory(addr, data, *, override=None) -> None`
- `read_screen_codes() -> list[int]`
- `inject_keys(petscii_codes) -> None`
- `inject_joystick(port, value) -> None`
- `set_speed(multiplier)` / `get_speed()`
- `reset(scope, *, drive=None)`
- `read_framebuffer() -> dict`
- `read_palette() -> list[tuple[int,int,int]]`
- `resume() -> None`
- `close() -> None`

---

## Module: backends.ultimate64

### `Ultimate64Transport`
Hardware transport for Ultimate 64 via REST API. Implements `C64Transport` protocol. All memory I/O is DMA-backed: the harness sends no pause or resume, but the firmware stops the 6510 briefly for each access (#573); on firmware with upstream GideonZ/1541ultimate#1252 a default read does not stop it, and must not overlap a Command Interface push (#705).

```python
from c64_test_harness import Ultimate64Transport
transport = Ultimate64Transport(host="<device>", password=None, timeout=10.0)
```

**C64Transport methods** (memory ops DMA-backed; each stops the 6510 briefly in the firmware, #573, except a default read on firmware with upstream #1252, #705):
- `read_memory(addr, length) -> bytes`
- `read_memory_stopped(addr, length) -> bytes` (#705; this transport only, not in the `C64Transport` protocol) -- the same read with `mode=stop`, for reads while a program may be pushing to `$DF1D`. It is the #573 read: not during IEC or tape I/O. Older firmware: see `client.read_mem`.
- `write_memory(addr, data, *, override=None) -> None` -- The span must lie wholly within `$0000-$FFFF` (`ValueError` before any wire path). Without the opt-in SocketDMA fast path below, bulk data goes through `write_bytes` / `run_prg_via_sys`: ~128 128-byte PUT round trips for 16 KiB **on a C64U** (`write_bytes` chunks at the client threshold, #252). Measured on the U64E (fw 3.15, bce4535e, 2026-09-15, host on Wi-Fi (en0), link not instrumented, n=2-4 per arm, interleaved, #267), `write_bytes` runs about 1.3 KiB/s at 48-byte chunks and about 3.2 KiB/s at 128-byte chunks (median ~36-52 ms per PUT, observed 34-79 ms, dominated by the host link), and a single 16 KiB POST took ~0.1 s there; on a post-safe U64E `write_memory` itself is a single request. The rate is not measured on the C64U. The SocketDMA fast path: set `transport.socket_dma = True` (constructor kwarg or attribute; default False) and payloads >= `socket_dma_min_bytes` (default 8192) route via DMAWRITE on TCP 64 instead of REST (~150 ms vs >6 s for 16 KiB on C64U fw 1.1.0, whose POST writemem degrades at >=16 KiB). Same `MemoryPolicy` checks. DMAWRITE is fire-and-forget, so the write finishes with an in-band IDENTIFY completion barrier (FIFO command servicing means the reply proves every chunk was consumed and applied; recv timeout scales with payload size — same pattern as `reu_write`), then a REST tail read-back as a post-barrier sanity check (up to `socket_dma_verify_timeout`, 2 s; it compares the last bytes that read back as RAM, and a span wholly under ROM or in the I/O window rests on the barrier alone, #649). WARNING + REST fallback on connect/send/barrier/verify failure (connect failure latches the fast path off). A send or barrier failure is first retried once on a fresh connection (issue #223: a 3.15 build closed a SocketDMA connection idle for >1 s and never read what was written into it (measured on a 3.15 build (2026-09-05); two 3.15a development builds did not close an idle connection (2026-12-14, #647)); the client also reopens a connection idle for `IDLE_RECONNECT_SECONDS` = 0.8 s before the next command, so the retry is the second line). Requires the device's DMA service on TCP 64 (C64U: enable Network Settings → "Ultimate DMA Service", ships disabled; present on the bench U64E — measured in issue #223 on a fork build; availability on 3.14 builds untested — connect failure just falls back to REST). `socket_dma_reu_write` (REUWRITE) is a separate route and never consults the `socket_dma` switch.
- `read_screen_codes() -> list[int]`
- `inject_keys(petscii_codes) -> None`
- `inject_joystick(port, value) -> None` -- Active-high protocol value (bit set = pressed); inverts bits 0-4 before the CIA write (`$DC01` port 1 / `$DC00` port 2, active-low hardware) and routes through `write_memory` with `override="inject-joystick"` so it stays `MemoryPolicy`-visible. One-shot: the KERNAL keyboard scan rewrites the CIA ports at ~60 Hz, so sustained input needs periodic re-injection or a paused machine (VICE holds injected state instead).
- `set_speed(multiplier)` -- maps `None` → the device's probed maximum turbo speed (`max_cpu_speed_mhz`: 64 on a C64 Ultimate, 48 on a U64E; 48 fallback when the probe is inconclusive), `1` → turbo off, other supported MHz (cross-generation superset: 2/3/4/5/6/8/10/12/14/16/20/24/32/40/48/64; the U64E lacks 64 on both 3.14 and the bench's 3.15 builds, C64 Ultimate fw 1.1.0 lacks 5) → set Turbo Control to "Manual" at that MHz. Wraps `set_turbo_mhz`. Multipliers outside the superset raise `ValueError` locally (no request hits the wire); a speed valid only on the *other* device generation also raises `ValueError` locally when the device's CPU-Speed preset probe succeeded (probed once, cached per client) — only when the probe is inconclusive does it reach the wire, where the firmware rejects it with HTTP 400 (`Ultimate64Error`) before Turbo Control is enabled. See `tests/test_turbo_contract_live.py`.
- `get_speed() -> int | None` -- `1` when turbo off; integer MHz when turbo on at a known step; `None` only when turbo is on but the CPU-Speed enum is unrecognised (treated same as VICE warp).
- `reset(scope="cpu", *, drive=None)` -- `scope="cpu"` → `client.reset()` (soft 6510); `scope="machine"` → `client.reboot()` (C64-level restart with cartridge/REU re-init, not a firmware reboot; ~8s before reachable); `scope="drive"` → `client.drive_reset(drive)` (drive `"a"` / `"b"` or `0` / `1`).
- `read_framebuffer() -> dict` -- captures one frame via the U64 UDP video stream. Auto-detects local IP that can reach the device. Raises `TransportError` with diagnostics if no frame arrives within `timeout`. Layout matches `BinaryViceTransport`: `debug_rect`, `inner_rect`, `bpp`, `palette`, `bytes`.
- `read_palette() -> list[tuple[int,int,int]]` -- canonical 16-entry VIC-II palette via `u64_video_capture.VIC_PALETTE`.
- `resume() -> None`
- `close() -> None`

**Not available on hardware** (require VICE binary monitor):
- `read_registers()`, `jsr()`, `wait_for_pc()`, `set_breakpoint()`, `set_registers()`, `set_checkpoint()`, `wait_for_stopped()`
- Design tests to self-report results via memory writes + sentinel polling

### `Ultimate64Client`
REST API wrapper for U64 firmware endpoints.
```python
from c64_test_harness.backends.ultimate64_client import Ultimate64Client
client = Ultimate64Client(host="<device>", password=None, timeout=10.0)

# Optional: override the per-instance write_mem PUT/POST cutoff (bytes).
# When omitted, auto-detected from firmware capabilities: 128 on firmware without the
# Temp-folder fix (C64U below 1.2.1, or Ultimate-line < 3.15); 48 on Ultimate-line >= 3.15 and C64U >= 1.2.1.
client = Ultimate64Client(host="<device>", write_mem_query_threshold=128)
```

Exception mapping: timeouts, unreachable device, and connection drops mid-request (`ConnectionResetError` / `BrokenPipeError` / truncated HTTP response — fw 3.14d drops connections under load) all raise `Ultimate64TimeoutError`; unparseable or wrong-shaped responses raise `Ultimate64ProtocolError`. Catch `Ultimate64Error` to cover the whole hierarchy — raw socket exceptions no longer escape.

Two exceptions worth catching by name: `Ultimate64AuthError` (HTTP 401/403, bad or missing `X-Password`) and `Ultimate64WireFormatError` (HTTP 400 from `readmem` / `writemem` / `debugreg`, which firmware with upstream GideonZ/1541ultimate#884 parses strictly: bare hex only, `address=0xC000` is refused). The latter is also what `assert_healthy` raises when the liveness probe is tagged `wire_format`, in place of `U64WritememDegradedError`: the device is not degraded, so do not `reboot()` / `recover()` on it. For `readmem` / `writemem` a 400 can also be an out-of-range `address + length`; the message says so and carries the device's body (for `debugreg` the hint says the `0x` prefix is not the cause and points to the body). `CbmFixConstantStaleWarning` (a warning category) is issued, once per firmware version per process, when a C64 Ultimate reports a version above the last known-unfixed release but below the first fixed one, so it is graded leak-prone without anyone having checked; `-W error::c64_test_harness.CbmFixConstantStaleWarning` turns it into an error at the first `DeviceCapabilities.from_info` (in practice at `Ultimate64Client` construction). `auto_gc_enabled() -> bool` is the older boolean read of `U64_AUTO_TEMP_GC` (truthy requests the `/Temp` hygiene pass); `Ultimate64Client.temp_hygiene_armed` is what decides.

**Machine control:**
- `client.reset()` -- Soft reset the C64 (6510 CPU only; does NOT re-initialise cartridge/REU state)
- `client.reboot()` -- **C64-level reset, not a firmware reboot** (`C64::start_cartridge(NULL)`): the C64 side restarts with cartridge and REU re-initialised — which is why it clears REU/DMA stuck state and why it is required when switching turbo speeds with REU-heavy workloads — while the firmware keeps running, so firmware-RAM config, `/Temp` attachments and lwIP/UCI state all survive it. Allow ~8s settle.
- `client.pause()` -- Halt the emulated CPU
- `client.resume()` -- Resume the emulated CPU

**PRG/runner endpoints** (all POST — verified on 3.14; unchanged on the bench U64E's 3.15 builds and the C64U 1.1.0). **Every one carries the payload as an HTTP body, so on firmware predating GideonZ/1541ultimate#686 each call leaks one managed `/Temp` attachment**, and `run_prg`'s 404 sideload fallback leaks a second: it re-sends the whole PRG through an unchunked `write_mem`, a POST for any body over `write_mem_query_threshold` (whether the 404'd runner POST also leaves one is unmeasured). A 404 from that endpoint is a wedge symptom, so pass `fallback_on_404=False` on a leak-prone device to see the 404 instead. A full `/Temp` **crashes the device firmware** (owner, 2026-09-15): REST and the UCI bridge go down together, the FPGA keeps running, the physical menu button stops responding, and only a physical power-cycle recovers it. The RAM disk is **16 MiB** (`ramdisk.cc` sizes it from `__ram_disk_start`=`0x02000000` / `__ram_disk_limit`=`0x03000000` in `target/u64{,ii}/riscv/ultimate/linker.x` at tag `1.1.0`; its "3 MB" comment is stale — issue #261); how many uploads fill it is not known and no count is kept. The GC cannot rescue you afterwards — **FTP is part of the firmware that crashes** — so prevention is the only option. `DeviceCapabilities.writemem_post_safe` is the per-device switch; see PATTERNS § "`/Temp` attachment hygiene" for the leak/no-leak table and the budget.
- `client.run_prg(data, *, fallback_on_404=True)` -- Load and RUN a PRG (resets C64 internally). When `fallback_on_404=True` (default) and the runner endpoint returns HTTP 404 (fw 3.14d wedged-runner symptom), the call transparently sideloads via `write_mem(load_addr, body)` using the PRG's first two header bytes as the load address (little-endian) and triggers via `send_text("RUN")` for load address `$0801` (BASIC-stub PRG — `SYS 2049` would execute the BASIC line-link bytes as opcodes) or `send_text("SYS <addr>")` for any other load address (pure ML). A `logging.warning` naming the trigger is emitted when the fallback fires. Pass `fallback_on_404=False` to surface the 404 as a plain `Ultimate64Error`.
- `client.load_prg(data)` -- Load a PRG into memory without running
- `client.run_crt(data)` -- Start a cartridge image
- `client.sid_play(data, songnr=0)` -- Play a .sid tune
- `client.mod_play(data)` -- Play a .mod file
- `client.gc_temp_folder(*, keep=None, ftp_port=None, ftp_username=None, ftp_password=None, timeout=None) -> TempGCResult` -- best-effort FTP sweep of the device's leaked `/Temp` attachments, oldest-first, keeping the youngest `keep` (default 1, #511) and any image a drive reports mounted (#418). **Never raises** — an FTP or network failure comes back as `result.error`, and `result.ok` is False. A result with `.error` set is a *failed* hygiene pass, not a benign skip — and once a pass by a client that leaked has failed, **every later attachment-creating request on that client raises `Ultimate64TempHygieneError`** (`_before_temp_attachment` / `_refuse_or_warn` in `backends/ultimate64_client.py`) instead of proceeding. `Ultimate64TempHygieneError` is **not** a package-root export — import it from `c64_test_harness.backends.ultimate64_client`, or catch the root-level `Ultimate64Error` it derives from. Opt out with `U64_TEMP_GC_REQUIRED=0` (refusal downgrades to a WARNING) or `temp_hygiene=False` (disarms the pass). It needs the device's FTP File Service, which is `Disabled` **by default** on 1.1.0 — verify it is on rather than assuming it; where it is off the sweep silently no-ops and the failure mode is "cleanup appeared to run, device wedged anyway". Verified end-to-end against a C64U over anonymous FTP on 2026-09-10 (`keep=0` deleted the one attachment a 129-byte POST had just created). Acquires no lock of its own — call it while already holding the device's `DeviceLock`. **You rarely call it yourself**: since PR #259 the client arms hygiene on its own against leak-prone firmware (`client.temp_hygiene_armed` — `temp_hygiene=` kwarg first, then `$U64_AUTO_TEMP_GC` as a both-ways override, then `DeviceCapabilities.runner_wedge_possible is not False`). The client sweeps before its process's first attachment-creating request after each `DeviceLock` acquire (or ever), makes the process's one FTP-enable attempt if FTP refuses (owner decision 2026-09-28), and refuses that request if the sweep still fails (#511). All of that needs this process to hold the device's `DeviceLock`; without it, attachment-creating requests to a leak-prone grade are refused outright, even under `U64_TEMP_GC_REQUIRED=0` (#513). A sweep keeps one extra file per upload still in flight, and deletes nothing (failing the pass) when `GET /v1/drives` cannot be read. The budget (`DEFAULT_LEAK_BUDGET = 1`, a sweep before every upload once one is pending; `temp_gc_budget=` or `$U64_TEMP_GC_BUDGET`) is counted **per device**, in a `TempLedger` shared by every client of that host in the process (#295); `client.pending_temp_attachments` is that device count — an upper bound, not a reading of the device. The drain has two cases (#264): a client that **leaked** drains on `DeviceLock` release, and on `close()` only while this process still holds the lock (on a leak-prone grade a `close()` after the lock is gone neither sweeps nor writes config, #513; the next holder's handover sweep covers the rest), and a failed pass may make one attempt per device to enable FTP File Service (a `Network Settings` write, #263) and then blocks that client; a client that **leaked nothing** sweeps inherited `/Temp` only while holding the device's lock, writes no config and sets no block on failure; it logs a WARNING, and the next upload's own sweep decides. A client that never probed capabilities — including one given an explicit `write_mem_query_threshold=`, which issues no HTTP at construction — stays **disarmed**; force it with `temp_hygiene=True` or `U64_AUTO_TEMP_GC=1`. Documented limits: each process has its own ledger, and the handover sweep is what bounds the step between processes (#511, which narrows #433); a hostname and the address it resolves to, or the ethernet and WiFi addresses of one device, are two keys — for both the ledger and the lock — unless listed together in the offline alias map (`~/.config/c64-test-harness/devices.toml`, `[devices.<unique_id>] hosts = [...]`, folded to `uid-<id>`; #519, `docs/device_locking.md` § "Multi-interface devices"); otherwise use one spelling per device (#434; other spellings of one address are folded by `normalize_device_host`). The root-exported `liveness_probe(host, ...)` reserves its two POSTs against the same device ledger (#450). Env overrides: `U64_TEMP_GC_KEEP`, `U64_TEMP_GC_BUDGET`, `U64_TEMP_GC_REQUIRED`, `U64_TEMP_GC_FTP_USER`, `U64_TEMP_GC_FTP_PASSWORD`. A no-op on firmware carrying #686.

**Input route (`/v1/machine:input`, #605):** the firmware drives the joystick lines and the keyboard matrix itself and holds them until released. Needs firmware with upstream GideonZ/1541ultimate#698: upstream's public `v3.15` and `v3.15a` tags have it (keyboard, joystick and `release_all`; `mouse` is later, on upstream master and on the bench's 3.15a development builds). A firmware build without it raises `Ultimate64RouteUnavailableError` (`.route`; an HTTP 404 without the REST API's JSON envelope, the same test as for `get_menu_screen` / `get_heap_stats`; on the POST the client confirms it with one bodyless GET, so a degraded POST path on a build that has the route (#107) stays a plain `Ultimate64Error`, as does a 404 the route itself answers). Hardware with no block to drive the lines answers HTTP 501 and raises `Ultimate64InputUnavailableError`, which is a separate class, not a subclass: catch both for "inputs cannot be driven here". A build with the route but no mouse events (the upstream `v3.15a` application; measured 2026-12-16 (UTC) on an Ultimate 64 Elite running a build of the tag source; the released application loaded into RAM on FPGA core 1.51 made the client raise the same error on 2026-12-23, so it answered a 400 of that shape, text not recorded) answers a mouse event HTTP 400 (`` `kind` must be one of `keyboard`, `joystick`, or `release_all` ``) and the client raises `Ultimate64InputMouseUnsupportedError` (an `Ultimate64Error`, `status` 400; raised only when the batch holds a mouse event and the 400 lists the accepted kinds without `mouse`; any other 400 stays plain). Vocabulary, event builders and read-backs live in `c64_test_harness.backends.ultimate64_input`. Evidence: route rules source-read at upstream master; joystick and POT levels measured by hand on a U64E, 2026-11-30, n=1 run (3 repeats per input), on a work-in-progress firmware build whose input code matches upstream master; and the harness's own calls ran through `tests/test_input_route_live.py` (gate `INPUT_ROUTE_LIVE=1`) on an Ultimate 64 Elite running upstream GideonZ/1541ultimate master 9709c50b2 unmodified (it reports 3.15a), 2026-11-30, n=2 runs under the `DeviceLock`, all passed and none skipped: state and CIA read-back for every joystick input on both ports, `release_all`, the POT lines for `fire2`/`fire3`, a held key in the state, tapped keys typed at BASIC. Also run 2026-12-23 on an Ultimate 64 Elite with the released v3.15a application (upstream tag commit `dddd29b2`, loaded into RAM from the updater package, FPGA core 1.51 not the package's core): `tests/test_input_route_live.py` and `tests/test_input_tap_observer_live.py`, n=1 run, 33 passed, 11 skipped (all mouse tests but the refusal: the state has no `mouse` member); covered the keyboard, joystick, `release_all`, tap-observer and mouse-refusal tests. Not measured: `v3.15`, `v3.15a` with the release's own FPGA core, swapped ports, the latency of any tap as the C64 sees it (widths: see `docs/development.md`), a running program reading the ports, a build without the route.

**Measuring a tap on the C64** (`c64_test_harness.input_tap_observer`, #605): a tap is invisible to host polling, so `observe_taps(transport, send_tap, taps=N, mask=..., port=..., ...)` starts a small 6502 observer (interrupts masked, CIA2 timers A+B as a 24-bit cycle counter, resolution about +-19 cycles, longest width `timeout_units * 65536` cycles), calls `send_tap(i)` N times and reads nothing until the taps are over; `keyboard_matrix_line("a")` gives the arguments for a key. It resets the machine (typed `SYS`). Widths and gaps are the C64's; the request-to-edge figure is only an upper bound that includes network and HTTP time. The clock for milliseconds is the KERNAL PAL flag, not a measurement. See the module docstring and `docs/development.md` for the figures.
- `client.get_input_state() -> dict` -- bodyless GET: `{"keyboard": {"inputs": [...]}, "joysticks": [{"port": 1, "inputs": [...]}, {"port": 2, "inputs": [...]}], "mouse": {...}}`. The cheap way to ask whether the route exists. `joystick_inputs_held(state, port)` picks one port.
- `client.send_input_events(events) -> dict` -- POST a batch of 1..64 events (body under 4096 bytes), applied in order, validated whole by the firmware before any is applied; returns the resulting state. Validated locally first (`ValueError`, nothing sent). Build events with `joystick_event(port, inputs, transition)`, `keyboard_event(inputs, transition)`, `release_all_event()`; transitions `press` / `release` / `tap`. `mouse` events are built with `mouse_buttons_event` / `mouse_move_event` / `mouse_wheel_event` / `mouse_path_event` (below). **Counted as one `/Temp` attachment per call**, as deliberate caution (by source the body stays on the heap; only a leak-prone device row with a positive control could show the count is unnecessary, and a post-safe row says nothing), so on leak-prone firmware it needs the `DeviceLock`, and a failed hygiene pass refuses it.
- `client.joystick_press(port, *inputs)` / `joystick_release(...)` / `joystick_tap(...)` -- port 1 or 2; inputs `up` `down` `left` `right` `fire` `fire2` `fire3`. **A press persists until released, across requests** (measured). **A tap cannot be verified from the host** (measured: REST polling never saw one); it needs a program on the C64 reading the port.
- `client.keyboard_press(*keys)` / `keyboard_release(*keys)` / `keyboard_tap(*keys)` -- up to 8 keys of `KEYBOARD_INPUTS` per event, pressed together: real matrix presses (`keyboard_tap("left_shift", "a")`, held keys, `run_stop`), which `send_text` cannot do. `restore` is the NMI line and only taps; with matrix keys (`keyboard_tap("run_stop", "restore")`) it needs upstream #869, which the public `v3.15` tag has (an older build of the route answers 400, harmlessly). Taps are queued and play out after the call returns (about 60 ms per key by source: 40 ms down, 20 ms up); to type text send one tap event per key in one batch and wait for the screen (seven tapped keys were typed at the BASIC prompt on the device run above; the per-key timing was not measured). **While the Ultimate menu is open, keyboard events (press, release and tap) go to the menu, not to the C64**: by source (`route_input.cc`, v3.15 and upstream master) the route hands them to the menu when the matrix is disabled, or when the menu was opened by `machine:menu_button` in the last 60 s, so a typed RETURN can pick a menu item. Check `get_menu_screen() is None` before sending keys. Joystick events always drive the lines. Source-read; not measured.
- `client.mouse_press` / `mouse_release` / `mouse_tap(*buttons)` (`left` `right` `middle`), `mouse_move(x, y)` (-127..127), `mouse_wheel(vertical, horizontal)`, `mouse_path(steps, interval_ms)` (1..256 `[x, y]` steps, 20..1000 ms apart); builders `mouse_*_event`. **Measured 2026-12-15 on an Ultimate 64 Elite and C64 Ultimate hardware (3.15a development builds based on upstream master, default mouse settings; identical rows):** the mouse is virtual 1351 on control port 1 -- `left` pulls fire (`$DC01` `$EF`), `right` up (`$FE`), `middle` down (`$FD`), and they show in `mouse.inputs`, not in the state's `joysticks`; position reads on SID POT as `(2 * position) & $7F` (even, wraps every 64 counts, POT Y inverted); the position is one value nothing resets (`release_all` detaches the mouse, POT `$FF/$FF`, keeps it), so compare with `mouse_position_delta(before, after)` (change folded into -32..31 counts), never an absolute value. The POST answers before queued reports are sent: wait for `mouse_pending(state) == 0` before reading. One vertical detent (`mouse_wheel(vertical=1)`) moved POT Y by +40 raw (20 counts, the opposite sense to `mouse_move` `y`; an earlier measurement); three detents read -8 raw (`mouse_position_delta` `dy` +4), which is what 20 counts per detent gives once the POT readout wraps (-60 is +4 modulo 64), but the readout cannot tell 20 from other values that are 20 modulo 64: read a wheel back one detent at a time. Elite 2026-12-16 (UTC), C64 Ultimate hardware 2026-12-15, build identity recorded on both, n=1 per step, reads taken 0.5 s after the queue drained (a short pulse or a typed key would not show): `Cursor` shows no POT/CIA change for a move or wheel (it sends cursor keys, see below); `Mouse + Cursor` (cursor keys for the wheel, see below) and `Mouse + Wheel` show no wheel effect (POT, CIA, route keyboard state) and moves work; only `Mouse` moves POT Y with the wheel. `Mouse Sensitivity` (1..16, default 8; both devices, n=3 per cell, 5 of 16 values sampled) moves `count * sensitivity / 8` counts with the remainder carried across moves. **Wheel, measured 2026-12-16 on an Ultimate 64 Elite and C64 Ultimate hardware (identical; Mouse Sensitivity 1, 8 and 16, wheel settings default, one detent per read, n=9 per sign):** one detent is 20 counts vertically and 16 horizontally, not scaled by `Mouse Sensitivity`; in `mouse_position_delta` terms a positive vertical detent gives `dy` -20 (POT Y raw +40, opposite sense to `mouse_move` `y`) and a positive horizontal detent `dx` -16 (POT X raw -32). Wheel Sensitivity 1 / 4 / 8 / 16: vertical about 2.5 x the setting per detent (2 or 3 at 1, 10 at 4, 20 at 8, wrapped at 16), horizontal 2 x the setting (2, 8, 16 at 1, 4, 8; wrapped, reading 32, at 16); Wheel Direction Reversed reverses both axes (n=3); n for the sensitivity cells was not recorded. **Mouse Acceleration** (Sensitivity 8, n=3 per cell): `Off` keeps the sum (one move of 40, 8 of 5 or 40 of 1 all give 40, wrapped); `Adaptive` scales each event (5 -> 7, 10 -> 15, 20 -> 30, 1 -> 1; 40 as one move gives 60, 8 x 5 gives 56, 40 x 1 gives 40), the same for a batch, separate requests, a path or 0.3 s spacing; one request clamps at 127 (inferred from a move of 100 reading as 127 wrapped). **Paddle Override** `Disabled`/`Enabled` (n=3 each): mouse events move the POT pair in both, idle POT is `$FF/$FF` on both ports and the left button clears `$DC01` bit 4 in both; the setting changed nothing observable. **Cursor mode** (`Mouse Mode` = `Cursor`; Elite, n=3, read from the BASIC cursor position since the keyboard buffer count stays 0): moves and the wheel arrive as cursor keys (x +20 = 5 right, x -20 = 5 left, y +20 = 5 down, y -20 = 4 up; vertical wheel up/down, horizontal wheel left/right); in `Mouse + Cursor` only the wheel moves the cursor; large moves and paths give a varying repeat count. On C64 Ultimate hardware the directions agree but step sizes are less certain (stray text on the BASIC line), a mouse left-button press in `Mouse` mode and a port 1 fire tap with no mouse attached each typed characters on the BASIC line (the Elite typed none; cause not established), so expect stray text on a screen read after route input there. **Still unmeasured:** keyboard-driven WASD with a physical keyboard, a real paddle (#663). **`Joystick Swapper` `Swapped` moves the mouse too** (buttons to `$DC00`, position to port 2's POT pair; both devices, n=3); C64 Ultimate hardware also offers `WASD Port 1` (as Swapped, for route events) and `WASD Port 2` (as Normal, for route events). The route's state GET reports the port the event named under every setting.
- `client.input_release_all()` -- drop everything the route holds. `with input_session(client):` (package root) sends it on entry and on exit, also when the block raises; use it around anything that presses. The release is itself a counted POST, so on leak-prone firmware a failed hygiene pass refuses it and the inputs stay held (the error is raised). `client.reset()` / `reboot()` release every hold too, by source, and are bodyless: `ultimate64_input.input_release_all_or_reset(client)` releases, or resets the machine when the release fails (returns `"released"` / `"reset"`; for teardown, since the reset ends the running program). It resets only while this process holds the device's `DeviceLock`; unlocked, or when the device has no route, or when the release was answered in an unexpected shape, it re-raises the release failure and sends nothing more.
- `read_joystick_cia(client, *, pause=True) -> JoystickCiaRead` (package root) -- what the C64 sees at `$DC00` (port 2) / `$DC01` (port 1); `.held(port)` gives the names, `.port_a` / `.port_b` the bytes (active-low; measured: up `$FE`, down `$FD`, left `$FB`, right `$F7`, fire `$EF`, idle `$FF`). Pauses the machine, turns both CIA1 ports to inputs, reads, puts the direction registers back, resumes. Not `fire2`/`fire3`.
- `read_joystick_pots(client, *, settle=0.1, pause=True) -> {1: (potx, poty), 2: (potx, poty)}` (package root) -- SID `$D419`/`$D41A` for each port, selected through `$DC00` bits 6-7 with the machine paused. Measured for route-driven buttons: idle `$FF/$FF`, `fire2` `$00/$80`, `fire3` `$80/$00`, both `$00/$00`, other port unchanged (the `$80` on the other axis is observed, not explained). `decode_pot_buttons(pair)` gives `fire2`/`fire3` (bit 7 clear = held). **There is no way to inject a paddle position**: the route offers the two buttons only.
- Both read-backs are REST memory reads, so the #573 rule applies (never during IEC or tape I/O), and both go straight to the client, past a transport's `MemoryPolicy` (I/O registers). `Joystick Swapper` (`U64 Specific Settings`) on `Swapped` or `WASD Port 1` moves events, mouse included, to the other port (measured, see the `mouse_*` bullet); the harness does not change it. For a transport, pass `transport.client`.
- `transport.inject_joystick` is a different thing: a one-shot write of the CIA ports that the KERNAL scan overwrites within a frame, on any firmware.

**Keyboard injection:**
- `client.send_text(text, *, finish_with_return=True) -> None` -- PETSCII-encode `text` and write into the KERNAL keyboard buffer at `$0277` (count byte at `$00C6`); appends a CR (`0x0D`) when `finish_with_return=True`. Canonical for triggering `SYS <addr>` after `run_prg` lands at READY. Respects the buffer's 10-byte hardware limit by polling `$00C6` and waiting for the buffer to drain **to empty** (`$C6 == 0`) before writing each chunk at offset 0 — topping up a partially-full buffer races the KERNAL's dequeue (three HTTP round-trips apart) and can corrupt offset and count. Raises `Ultimate64Error` if the buffer never drains. (`Ultimate64Transport.inject_keys` uses the same drain-to-empty convention.)

**Memory (DMA-backed):**
- `client.liveness_probe(http_timeout=2.0) -> LivenessResult` / `client.assert_healthy(...)` -- actively exercises the `POST /v1/machine:writemem` path that `probe_u64` does not (issue #107), so on leak-prone firmware **one call costs two `/Temp` attachments** (measured C64U 2026-09-10: 0 -> 2; issue #250) — twice the default budget of 1, spent exactly when you suspect a wedge. It still goes through whole when nothing is pending, and the next upload sweeps it. `get_info()` / `get_version()` / `read_mem()` are bodyless and cost nothing; diagnose with those. Both POSTs (`Ultimate64Client.LIVENESS_PROBE_TEMP_ATTACHMENTS` = 2) are reserved against the device's shared budget before the probe sends anything — the root-exported `liveness_probe(host, ...)` too (#450); once hygiene is known to be impossible it raises `Ultimate64TempHygieneError` without probing. `assert_healthy` raises `U64UnreachableError` or `U64WritememDegradedError`.
- `client.read_mem(address, length, *, mode=None) -> bytes` -- `mode=None` sends no `mode` argument; `mode="stop"` adds `mode=stop` (#705: the read to use while a program pushes to `$DF1D` on firmware with upstream #1252); anything else is `ValueError` before any request. A firmware that does not declare `mode` answers 400 (upstream `v3.15`/`v3.16` source): the read is repeated without it, one WARNING is logged, and no `mode` is sent again. That memory belongs to the client object and is cleared only by `regrade_after_power_cycle`: after any other firmware change under a live client, make a new client. Every other status raises (423 on #1252 firmware is contention, and a plain read there would be live). Official 1.x unmeasured. Raises `Ultimate64ProtocolError` when the device returns a payload shorter or longer than requested (prevents silently short/misaligned chunked reads).
- `client.write_mem(address, data)` -- DMA-backed write. Uses the legacy `PUT ?data=<hex>` form for payloads `<= self.write_mem_query_threshold` bytes, the `POST` raw-byte form above. Threshold is per-instance and auto-detected at construction from `DeviceCapabilities.writemem_post_safe` (128 on firmware without the Temp-folder fix — C64U below 1.2.1, or Ultimate-line < 3.15; 48 on Ultimate-line ≥ 3.15 and C64U ≥ 1.2.1); override via the `write_mem_query_threshold=` constructor kwarg. The class attribute `Ultimate64Client.WRITE_MEM_QUERY_THRESHOLD` (shipped value 48) is an override, not a default: an untouched client takes the grade. Precedence is the kwarg, then a poke of that name (class, subclass, or instance after construction; applied with a WARNING, and unlike the kwarg it still probes, so hygiene still arms; clamped to 128, and a poke below 128 is refused on any grade that is not post-safe, since it would only add `/Temp` attachments), then the grade. Use the constructor kwarg. The wire form is also what decides whether the call leaks, and the boundary is **measured** on a C64U at fw 1.1.0 (2026-09-10, n=1 per arm, every write read back and byte-compared first): 64 bytes and **128** bytes both take the `PUT ?data=` form and leave `/Temp` at zero; **129** bytes takes the `POST` form and leaves exactly one attachment. The ceiling is inclusive, and the POST path costs exactly one attachment per call. Note the direction — the leak-prone device has the *higher* ceiling (128), so on a C64U anything chunked at or below it never reaches the leaking path. `memory.write_bytes` (and `run_prg_via_sys`, which writes through it) chunks at the transport's `rest_put_chunk_size`, and since #252 `transport.write_memory` itself chunks on any grade that is not post-safe. A direct `client.write_mem(addr, blob)` of 16 KiB is still a single POST and a single attachment. Addresses are validated `0..0xFFFF` here before anything is sent — which matters because the firmware does **not** validate: `PUT /v1/machine:writemem?address=0xZZZZ&data=...` returns HTTP 200 and writes to `$0000` (measured 2026-09-10, issue #251). Anyone hand-building the query or calling `_request` directly gets a silent zero-page clobber reported as success.

**Drives and disk images** (slots `"a"`, `"b"`, `"softiec"`; `"a:"` and `"A"` are normalised; anything else raises `ValueError` before sending):
- `client.mount_disk(drive, image: bytes, image_type, mode="readwrite") -> None` -- `POST /v1/drives/<drive>:mount`, an upload-and-mount (DESTRUCTIVE). `image_type` is sent as given (any non-empty string; only `mount_disk_file` checks the extension); the firmware knows `d64`/`d71`/`d81`/`g64`/`g71` (`DISK_IMAGE_TYPES`; by source the C64U's 1.1.0 route maps only d64/d71/d81, not measured); `mode` is `readwrite`, `readonly` or `unlinked` (`MOUNT_MODES`; `ValueError` otherwise, `TypeError` for non-bytes). One multipart file part with `type` and `mode` in the query (#311). **Costs one managed `/Temp` attachment per call**, so on leak-prone firmware it needs the `DeviceLock` and a failed hygiene pass refuses it (the same rules as `run_prg`). The part carries no `filename=` (#427): each upload keeps its own `temp%04x` instead of sharing `/Temp/image.<type>`, which on a C64U 1.1.0 let a second same-type mount rewrite the image another drive had mounted (a `SAVE` to drive 8 landed in drive 9's image; n=1). The hygiene sweep reads `GET /v1/drives` and spares any image a drive has mounted (#418).
- `client.mount_disk_path(drive, image_path, image_type=None, mode="readwrite") -> None` -- `PUT /v1/drives/<drive>:mount` for an image already on the device (a device path such as `/USB1/games/disk.d64`); no body, so zero `/Temp` cost. `image_type` defaults to the file extension on the device. Prefer it whenever the image can be put on the device with `storage_put_file` first.
- `client.unmount_disk(drive)` -- alias for `drive_remove_disk` (`PUT :remove`).
- `mount_disk_file(client, drive, path, mode="readwrite")` and `unmount(client, drive)` (package root; `backends.ultimate64_helpers`) -- thin wrappers: `mount_disk_file` reads a **host** file, takes the type from its extension (`ValueError` for an extension outside `DISK_IMAGE_TYPES`, or a mode outside `MOUNT_MODES`) and calls `mount_disk`, so it carries the same attachment cost; `unmount` calls `unmount_disk`.
- Bodyless PUTs (zero `/Temp`, DESTRUCTIVE, advisory lock check applies): `drive_remove_disk`, `drive_unlink`, `drive_on`, `drive_off`, `drive_reset`, `drive_set_mode(drive, "1541"|"1571"|"1581")`, and the image creators `create_d64(path, tracks=35, diskname="")` (35..41), `create_d71`, `create_d81`, `create_dnp(path, tracks=1, diskname="")` (1..255), which create an empty image at a device path. `list_drives()` and `file_info(path)` are GETs.
- A mounted image is read by the C64 over IEC. **Do not read C64 memory while it is being used** (#573: every REST read stops the 6510 while the IEC timers run on, so a `LOAD` can end early with ST=$40 and no error); wait the I/O out, then check a LOAD with `PrgFile.verify_load` (see Module: verify and PATTERNS § "Don't read C64 memory during IEC I/O on an Ultimate"). `wait_for_text` and the memory waiters are such reads.

**Other client methods that send a body or change the machine** (each one line; the rest of the public methods are GETs or listed above):
- `client.set_debug_register(value)` -- `PUT machine:debugreg?value=` (0..255), writes the byte at `$D7FF` (DESTRUCTIVE); `get_debug_register()` reads it.
- `client.stream_video_start(destination)` / `stream_audio_start(...)` / `stream_debug_start(...)` and the matching `stream_video_stop()` / `stream_audio_stop()` / `stream_debug_stop()` (no arguments) -- bodyless `PUT /v1/streams/<kind>:start|stop`; `destination` is `host` or `host:port`.
- `client.measure_bus_timing() -> bytes` -- `GET /v1/machine:measure`, the raw VCD bytes of a bus-timing capture (bodyless; nothing parsed).
- `client.log_device_grading()` -- logs at INFO (the client calls it at construction and again after a re-grade; each call logs), which device this is and how it graded (host, graded firmware, capability, resulting write threshold), whether or not anything acts on the grade. No request.
- `client.probe_readmem_zero_length() -> bool | None` -- sends the bodyless `GET readmem?length=0` itself (`read_mem` refuses zero locally): `True` = HTTP 400 naming the length, `False` = a 2xx, `None` = inconclusive (nothing recorded). A conclusive answer is stored in the cached grade as `readmem_rejects_zero_length`; with an unknown grade the value is returned but not cached. No `/Temp` cost.
- `client.record_capability(name, value) -> bool` -- stores a behaviourally observed capability in the cached grade; only `uci_socket_read_multiblock`, `uci_sockets_close_on_reset` and `readmem_rejects_zero_length` are accepted (other names `ValueError`, non-bool `TypeError`); returns False and stores nothing when no grade exists or it is unknown.

**Config:**
- `client.get_version() -> dict`
- `client.get_info() -> dict`
- `client.get_menu_screen() -> MenuScreen | None` -- `GET /v1/machine:menu_screen` (#606): the Ultimate menu's own 40 by 25 screen, not the C64 program's. `MenuScreen` (package-root export) has `.chars` and `.colors` (1000 bytes each, reading order), `.raw` (the 2000 bytes as sent), `.rows` (25 strings of 40) and `.text`. A character cell is not a VIC screen code: by source it is the printed character's low seven bits, with bit 7 for reverse video or the cursor, `0` for blank and `0x01-0x1F` for the menu font's own glyphs; `.rows` drops bit 7 and gives a space for blank, ASCII for `0x20-0x7E` and U+FFFD for anything else. A colour cell is foreground in the low nibble, background in the high. `None` is the route's own 404 (`"Menu screen unavailable."`): the menu is closed, or open where the firmware cannot copy it (not 40 by 25, the C64 not reachable, or only in a Telnet Remote Menu session); the response does not say which. Bodyless GET, zero `/Temp` cost, no lock check. Raises `Ultimate64RouteUnavailableError` (an `Ultimate64Error`, package-root export, `.route`) when the build has no such route: an unknown path gets a 404 with no JSON envelope, which is how the two 404s are told apart. The route came with upstream GideonZ/1541ultimate #703 and is in v3.15 (source identical there and at master 9709c50b2), so a missing route means older firmware; the C64U's 1.1.0 is not established. Source-read; on an Ultimate 64 Elite running upstream master 9709c50b2 (2026-11-30, n=2 runs, `Interface Type` `Freeze`) it returned `None`, a screen with text after `menu_button()`, and `None` again once closed. The cell encoding, the `Overlay` interface type and a build without the route were not compared with a device.
- `client.get_heap_stats() -> HeapStats` -- `GET /v1/machine:heap` (#606): the firmware's FreeRTOS heap in bytes, `HeapStats(free, min_ever_free, total)` plus `.used`. Compare `free` before and after a body of work to look for a heap leak; `min_ever_free` is the low-water mark since boot and never recovers. **It does not show `/Temp` occupancy**: by source (`software/filesystem/ramdisk.cc`) the RAM disk is a fixed linker region outside the heap (one fixed 1 MB block on U2 builds), so `free` stays flat as attachments accumulate. Bodyless GET, zero `/Temp` cost. `Ultimate64RouteUnavailableError` when the build has no such route; `Ultimate64ProtocolError` when a figure is missing or not an integer. The route came with upstream #766 and is in v3.15. Source-read; on an Ultimate 64 Elite running upstream master 9709c50b2 (2026-11-30, n=2 runs) the figures came back ordered `0 < min_ever_free <= free <= total`, and nothing more was measured.
- `client.list_configs() -> list[str]`
- `client.get_config_category(name) -> dict`
- `client.get_config_item(category, item) -> dict` -- the **item's own map**, unwrapped from the REST envelope (issue #214): `{'current': 'External', 'values': ['Auto', 'Internal', 'External', 'Manual'], 'default': 'Auto'}`. The key set is the item's type (firmware `emit_store`): `"values"` = enum (never empty), `"presets"` = preset-file item such as `Cartridge` (may be empty), `"min"`/`"max"`/`"format"` = integer range, only `"current"`/`"default"` = free string — so "no `values` key" means non-enum, never empty enum. Names resolve the way the firmware matches them (exact, then case-insensitive; a `*`/`?` glob only when it matches exactly one category and one item). Raises `Ultimate64ProtocolError` if the item is absent (message lists the keys present), a glob matches several, or the envelope's `errors` is non-empty; an unknown category is `Ultimate64ProtocolError` on 1.1.0 / 3.14d (HTTP 200, no category key) but a plain `Ultimate64Error` with `status == 404` on firmware carrying upstream #805 (6b5ffc21; the public v3.15 and every U64E build on this bench).
- `client.get_config_value(category, item) -> Any` -- the item's `"current"` value; the accessor for snapshot-then-restore (`prev = get_config_value(...)`, `set_config_item(..., prev)` puts the original back).
- `client.get_config_choices(category, item) -> list[str]` -- `"values"` of an enum item, else `"presets"` of a preset-file item (may be `[]`); a string or range item **raises** `Ultimate64ProtocolError` rather than answering `[]`, so an `if allowed and prev not in allowed` guard cannot be switched off silently.
- `client.get_config_item_raw(category, item) -> dict` -- the untouched envelope `{'<category>': {'<item>': {...}}, 'errors': []}` for callers that had adapted to it, and the only accessor for a multi-match pattern.
- `client.set_config_item(category, item, value, *, verify=False) -> None` -- `PUT /v1/configs/<category>/<item>?value=<value>`; the call for one-off items such as `("C64 and Cartridge Settings", "Cartridge Preference", "External")`. Volatile until `save_config_to_flash()`. `verify=True` (#545) re-reads the item (one bodyless GET, zero `/Temp` cost) and raises `Ultimate64ConfigVerifyError` (an `Ultimate64Error`, package-root export; `.category`, `.item`, `.requested`, `.readback`; the message hides both values when the item name contains `password`) when `current` differs from what was written. On 1.1.0 `route_configs.cc` stores the value before answering 200, so a difference means truncation (`setString` past the item's maximum length), a hook rewriting the item, or other firmware; none of it is measured. The compare follows 1.1.0 `set_item` by item type: enum (`"values"`) case-folded (`strcasecmp`), and stripped as a defensive measure (1.1.0 echoes the stored choice verbatim, CPU Speed's `" 5"` included); range (`"min"`) as integers parsed like `strtol(..., 0)` (`"0xA"` == `10`, `"011"` == `9`); any other item exactly, whitespace and case included (`setString` stores it verbatim). An item map without `current` raises `Ultimate64ProtocolError`, and so does a glob that matches several items: the PUT has applied the first match by then. Default off: the PUT alone, as before.
- `client.set_config_items(category, updates)` -- `updates` is a dict of item to value; iterates per-item (no batch endpoint)
- `client.save_config_to_flash(category=None) -> list[str]` -- `PUT /v1/configs:save_to_flash`, or `PUT /v1/configs/<category>:save_to_flash` (DESTRUCTIVE). Writes every store whose RAM is marked dirty. Any config PUT marks its store dirty, even one that changes nothing. Returns the firmware's `written` list (`[]` = nothing was dirty), and raises `Ultimate64ProtocolError` on a non-empty `errors`, a non-object answer, or a `written` that is not a list. A save writes the whole flash page, which can hold several stores (`U64 Specific Settings`, `Audio Mixer`, `SID Sockets Configuration`, `UltiSID Configuration` and `SID Addressing` share one). Config PUTs are otherwise volatile; a power-on reloads flash, and `reboot()` does not. **Nothing in the harness calls this except `save_config_item_to_flash` and `save_time_zone_to_flash`, both below** (the callers are `ultimate64_flash.py` and `ultimate64_time.py`; owner decision for the first, #559).
- `client.load_config_from_flash(category=None) -> list[str] | None` -- `PUT /v1/configs:load_from_flash` (DESTRUCTIVE). Discards unsaved in-memory changes and re-runs each store's `effectuate()`, even when no value changes. With `category`, it reloads only that category (`PUT /v1/configs/<category>:load_from_flash`; a path depth above 1 is HTTP 400) and returns the firmware's `loaded` list. The global form returns `None`.
- `client.reset_config_category_to_default(category) -> list[str]` -- `PUT /v1/configs/<category>:reset_to_default` (DESTRUCTIVE, memory-only; issue #227). Resets every store whose name pattern-matches `category` (glob, case-insensitive; a plain name is exact) and returns the store names the firmware reports as reset (`[]` when nothing matched). This is the primitive `apply_factory_baseline` uses; the global `client.reset_config_to_default()` iterates *every* store, `Ethernet Settings`/`Network Settings`/WiFi included — the Ethernet reset drops the DHCP lease mid-request and the WiFi reset re-effectuates the link a C64U is reached over.

### SID configuration, enums and config restore (`backends.ultimate64_helpers`, `backends.ultimate64_schema`; package-root exports)
Config PUTs, bodyless (no `/Temp` cost), memory-only until a save; a test that calls any setter below is a config write and falls under `U64_ALLOW_MUTATE`, and restores what it changed (`snapshot_state` / `restore_state` carry the SID Addressing category only; `SID Sockets Configuration` and `Audio Mixer` items must be read first and put back by the caller, e.g. with `restore_config_items`).
- `restore_config_items(client, category, updates)` -- the restore-shaped write: PUTs every item, then raises `Ultimate64RestoreError` if any failed (the others stay applied). `set_config_items` is the opposite shape (it stops at the first rejection), right for a write path such as `set_reu`, wrong for a teardown.
- Reads: `get_sid_config(client) -> dict` (`sockets` and `addressing` items); `get_sid_socket_enabled(client) -> {1: bool, 2: bool}`; `get_sid_addresses(client) -> {1: "$D400", ...}` (the two sockets only); `get_sid_address_map(client) -> {SidSlot: str}` (all four decodes, UltiSID cores included, absent items omitted); `get_detected_sid_types(client) -> {1: "8580", 2: "None"}` with `get_sid_socket_types` as its alias and `get_physical_sid_sockets(client) -> [1, 2]`. **The detected type is advisory:** REST can write that item although the menu marks it read-only, so it holds the last value written, not necessarily what is fitted (measured on an Ultimate 64 Elite, 2026-08-30); nothing in the harness writes it. `get_ultisid_config(client)` and `get_audio_mixer_config(client)` return the raw category dicts (`CAT_ULTISID` = `"UltiSID Configuration"`, `CAT_AUDIO_MIXER` = `"Audio Mixer"`).
- Writes: `enable_sid_socket(client, socket, enabled: bool)` and `set_sid_socket(client, socket, sid_type, address)` (socket 1 or 2; despite its name `sid_type` is `"Enabled"` / `"Disabled"`, a chip type raises `ValueError` locally); `configure_multi_sid(client, [SIDSocketConfig(sid_type, address), ...])` (index 0 = socket 1, all validated before any write, 1..2 entries); `set_sid_address_map(client, {SidSlot | item name: address}, *, allow_conflicts=None)`; `set_sid_auto_mirroring(client, enabled)` (`Auto Address Mirroring`; re-reads and raises `Ultimate64Error` if the device did not take the value); `set_audio_mixer_item(client, item, value)`.
- `set_sid_address_map` validates addresses against `SID_ADDRESS_VALUES` and the device's own probed choices before writing, reads the current map and **refuses a write that would introduce an overlap** (two slots on one base; the firmware checks nothing). The check is a delta: overlap that was already there (the factory state has all four slots on `$D400` under Auto Address Mirroring) is tolerated, and it cannot tell mirroring from an accident. `allow_conflicts="<reason>"` permits an overlap on purpose, logs the reason at WARNING and skips the read; a bare `True` is rejected.
- Schema: `SidSlot` (`SOCKET1`, `SOCKET2`, `ULTISID1`, `ULTISID2`), `SID_SLOT_ADDRESS_ITEMS` (slot to address item name), `SIDSocketConfig`, `SidAddressConflict(address, slots)`; `sid_address_offset(address)` (firmware decode byte, e.g. `0x40` for `"$D400"`, `SID_UNMAPPED_OFFSET` = 1 for `"Unmapped"`), `SID_ADDRESS_OFFSETS` (all 49), `sid_address_occupancy(mapping) -> {address: slots}` and `sid_address_conflicts(mapping) -> [SidAddressConflict]` (`"Unmapped"` never conflicts; exact base equality only; unknown slot or address `ValueError`).
- Value tuples (the legal strings for each item; use them instead of literals): `SID_ADDRESS_VALUES`, `SID_SOCKET_ENABLE_VALUES`, `SID_DETECTED_TYPE_VALUES`, `SID_STEREO_SPLIT_VALUES`, `SID_AUTO_MIRRORING_ITEM` / `SID_AUTO_MIRRORING_VALUES`, `ULTISID_SPLIT_VALUES`, `ULTISID_FILTER_VALUES`, `ULTISID_RESONANCE_VALUES`, `ULTISID_WAVEFORM_VALUES`, `ULTISID_DIGI_VALUES`, `BADLINE_TIMING_VALUES`, `BUS_OPERATION_MODE_VALUES`, `BUS_SHARING_VALUES`, `DRIVE_TYPE_VALUES` (`"1541"`, `"1571"`, `"1581"`). Converters: `cpu_speed_enum(mhz)` / `cpu_speed_mhz(enum_value)` (`ValueError` on an unsupported value), `reu_size_enum(size_spec)` (an enum string or a byte count to a `REU_SIZE_VALUES` member), `validate_enum(value, allowed, name)` (returns `value` or raises `ValueError`).

### Device time zone (#631)

Package root, `backends/ultimate64_time.py`. Category `Network Settings`, item `TimeZone` (`TIME_ZONE_CATEGORY`, `TIME_ZONE_ITEM`). Facts read at upstream master, December 2026 (the zone table was rewritten upstream in October 2026; older builds have another rule string for the UTC+0 entry and are not established; measured results below). `get_time_zone(client)`, `set_time_zone(client, zone, *, verify=True)` (validated against the device's own values, `ValueError` names them) and `with time_zone(client, zone):` (restores what it found on exit, never masks the body's exception) are bodyless and memory-only. `RECOMMENDED_UTC_TIME_ZONE = "Iceland"`: UTC+0, no daylight saving at master, no `UTC` entry exists; the default is `"Western Europe"`. Applying it restarts SNTP only (no link change) and only takes effect while `SNTP Enable` is on. `uci_get_device_time(transport, *, timeout=5.0, turbo_safe=False)` reads the RTC (local time) through UCI DOS `GET_TIME`; it needs the `DeviceLock` (`UCILockError` otherwise), the Command Interface enabled and the machine at a BASIC prompt, and costs no `/Temp` attachment; measured 2026-12-14, 3.15a development builds only (a U64 Elite and C64 Ultimate hardware, one firmware generation): on the C64 Ultimate hardware it timed out once at an early head, then passed on both hardware models once the live test enabled the Command Interface, reset to BASIC and settled first (which of the two open causes it was is not established); official 1.x firmware not measured; an unset RTC raises `UCIError`. `uci_set_device_time(transport, when=None, *, tz=None)` sets the clock through UCI `SET_TIME` (#638): `when` is an aware datetime (default now, UTC; naive is refused), converted to the device's zone, then verified by the reply and a second read; it returns a `DeviceTimeSetResult` with the measured difference and raises `DeviceTimeOffsetError` for an error of about an hour. That guards the firmware lane's report (bench measurement on a development build, not made here; fixed upstream in GideonZ/1541ultimate#1197, December 2026, official 1.x and earlier builds unmeasured) that on a C64 Ultimate, in a zone with daylight saving, a winter `SET_TIME` is stored one hour early; exact in a no-DST zone such as "Iceland", and exact on a U64 Elite. Measured on 3.15a development builds in "Iceland" only (2026-12-23; a U64 Elite and C64 Ultimate hardware, n=3 each; the SET_TIME reply exact, read-backs 0-1 s after the request); the daylight-saving zones were not run. `save_time_zone_to_flash(client, zone, *, restart_from_flash, dry_run=False, restart_timeout=180, poll_interval=2) -> TimeZoneSaveResult` persists it: needs the `DeviceLock` and a caller-supplied restart that reloads flash into RAM (no harness helper exists). Errors, all subclasses of `TimeZoneSaveError` (a root export, an `Ultimate64Error`; `.save_issued` says whether the save verb was sent): `TimeZoneSaveRefusedError` (no `DeviceLock`, no `restart_from_flash`, no `unique_id`, too few zones to build markers, or a failed set that was put back; the first three before any write) and the base class itself (a restart raised, the device did not come back within `restart_timeout`, HTTP 401/403 after a restart, or anything after the save verb that has no subclass); an unknown zone is a `ValueError` before any restart. It proves each restart with a marker zone (`TimeZoneRestartNotObservedError`), requires the same `unique_id` after every wait (`TimeZoneDeviceChangedError`), sends only bodyless config verbs, saves `Network Settings` only, and reads the zone back (`TimeZoneSaveVerifyError`). Failures after the save verb carry `save_issued=True`, `flash` and `ram`. Another thread of the process can still send attachment-creating requests mid-sequence; run nothing else against the device. The restarts discard all unsaved RAM config. Measured 2026-12-14 on 3.15a development builds only, two hardware models, one firmware generation: the zone helpers and the guarded save ran on a U64 Elite and on C64 Ultimate hardware (which reported product "Ultimate 64-II" on that build, so it graded as the Ultimate line). Official 1.x firmware is not measured. The runtime helpers' live test passed on both; the save ran dry then real on both (zone read back after the final restart, `unique_id` unchanged).

### Guarded single-key save to flash (#559)
`save_config_item_to_flash(client, category, item, value, *, dry_run=False) -> FlashSaveReport` (package root, `backends/ultimate64_flash.py`). It is the sanctioned flash write for an arbitrary key. It persists one key, e.g. to undo a run that saved `C64 and Cartridge Settings > Fast Reset`.
- **Firmware has no read-only path to flash values.** The function loads each comparable category from flash, reads it, and puts every differing item back with `set_config_item(verify=True)`. It then refuses unless the target is the only RAM-vs-flash difference. After that it sets the key (verified), saves that one category (`written == [category]`), and confirms by reloading it from flash. All requests are bodyless, so zero `/Temp` cost. When RAM and flash already hold the value it writes nothing; when only flash does, it sets RAM and skips the save (`saved=False`).
- **Refused before any request:** no `DeviceLock` held (dry run included), a glob category or item, a store in `FLASH_DIFF_SKIPPED` (Ethernet, WiFi, Network, SID Sockets, Clock; each with a one-line reason pointing to `BASELINE_NEVER_TOUCH[name]`), or a per-socket SID-chip store (`FLASH_DIFF_SKIPPED_PATTERNS`: `SID Socket N: ARMSID/PDsid/SidKick[ Pico]/FPGASID/SwinSID Ultimate`, 1.1.0 `... in Socket N`; the pageless ones fake a `written` with nothing persisted). Also refused: a target on a page shared with a skipped store (`FLASH_SHARED_PAGES`: `U64 Specific Settings`, `Audio Mixer`, `UltiSID Configuration`, `SID Addressing`). After GETs only, it refuses a category the device does not list, an item the category lacks, and a value the item map rejects (an enum value is matched case-insensitively and stored in the device's spelling; a range value is parsed like `strtol(..., 0)` and bounds-checked). An empty or non-string category or item raises `ValueError`. The skipped stores are reported in `report.skipped_categories` and never loaded.
- **Dry run is plan-only:** bodyless GETs, nothing written to the device or disk (the caller's lockfile is the only implied disk write). It returns `flash_compared=False` with the reason and `planned_requests`. It cannot predict a refusal.
- **Side effects, even on refusal:** every compared store re-runs `effectuate()`. Examples: an REU/Command Interface slot pulse; CPU speed, palette and possibly the video PLLs re-applied; a likely emulated-drive reset. Config values are put back; these transient effects are not. Blind spot: an item missing from the old flash page compares equal, and the save then persists its RAM value.
- **Errors**, all `Ultimate64Error`s:
  - `FlashSaveRefusedError`: refused, nothing saved, RAM verified back; `.report`.
  - `FlashSaveRestoreError`: RAM could not be verified back, or a step failed after a load; every item is put back first; `.category`, `.items`, `.report`. The put-back stops at the first connection timeout and counts every item not yet written as not back. Also raised when a `load_from_flash` reports reloading other stores, and when the target's set fails and putting its RAM value back fails too (a set that fails alone is put back and refused). A `KeyboardInterrupt` after a load gets the same put-back and then propagates unchanged.
  - `FlashSaveVerifyError`: the save's `written` answer, the confirming load, or the flash read-back was wrong; flash may not hold what was intended.
- **`FlashSaveReport`** (returned, and `.report` on every error): `saved`, `written`, `value` (as the device stores it), `ram_before`, `flash_before`, `flash_compared` / `flash_compared_reason`, `compared_categories`, `skipped_categories`, `differences` (`{(category, item): (ram, flash)}`), `planned_requests`, `side_effects`. Values of items whose name contains `password` are shown as `<redacted>` in messages.
- **Live:** U64E on bench build E, 2026-11-09, with the save stubbed out: the refusal path twice (14 category loads each, 0 categories drifted, RAM verified back) and a dry run once (0 non-GET requests). A real `save_to_flash` through this function has not been run on a device, and the C64U is unmeasured. Config moved between those two runs, so do a fresh dry run and refusal check right before a real save, in the same lock hold. A RAM-only runtime change (e.g. `Command Interface` enabled for UCI) is a difference too, and refuses the save until it is put back. Offline tests: `tests/test_flash_single_key_save.py`.

### `ultimate64_helpers` key functions
```python
from c64_test_harness.backends.ultimate64_helpers import (
    set_turbo_mhz, get_turbo_mhz, get_turbo_enabled,
    set_reu, get_reu_config,
    set_badline_timing, get_badline_timing,
    set_bus_operation_mode, get_bus_config,
    snapshot_state, restore_state,
    reset, reboot,
    recover, runner_health_check,
    check_measurement_environment,
    run_prg_file, load_prg_file,
)
```

- `set_turbo_mhz(client, mhz)` -- Set turbo to given MHz (int), or `None` to disable. Probes the device's CPU-Speed presets (once, cached per client) and raises `ValueError` locally for a generation-foreign speed when the probe is conclusive; an inconclusive probe preserves the legacy firmware-side HTTP 400 rejection.
- `get_turbo_mhz(client) -> int | None` -- Current speed, or None if turbo off
- `enable_ftp_service(client) -> bool` -- turns on `Network Settings > FTP File Service` (#546); package-root export. Refuses with `Ultimate64Error` before any request unless this process holds the device's `DeviceLock` (any lock dir, the hygiene pass's check; a fresh-verified join of a lock shell's hold counts, #661). Reads the item first and writes nothing when it is already enabled (returns `False`); otherwise one `set_config_item(..., verify=True)` and returns `True`, raising `Ultimate64ConfigVerifyError` if it does not read back enabled. Logs a WARNING after a write: the FTP server is then open on the LAN, anonymous login included, until power-off. **Never saves to flash**; the setting lives in firmware RAM until a power-on (`machine:reboot` keeps it). It is the second sanctioned write into a `BASELINE_NEVER_TOUCH` store, after the `/Temp` hygiene pass's own automatic enable (which does not call this helper and keeps its one-attempt-per-device-per-process ledger). All bodyless: zero `/Temp` cost on any grade. Use it before the `storage_*` helpers on a device that has FTP off (C64U 1.1.0 after power-on or a config reset).
- `restore_speed_defaults(client, *, defaults=None) -> dict[str, str]` -- Pass `defaults=` the `{item: default}` you already read and validated (e.g. at fixture entry, so a missing default refuses before any write) and it reads nothing, writing exactly those values; it must name exactly `CPU Speed` and `Turbo Control` with non-empty strings, else `ValueError` before any write (#370). The speed restore: writes `CPU Speed`, then `Turbo Control`, back to the `default` each item reports. Reads both first (bodyless GETs), then one query-string PUT per item — zero `/Temp` attachments on any grade; never the body-carrying `set_config_items_batch`. Use it wherever a module that changed speed puts the device back: `set_turbo_mhz(client, None)` leaves `CPU Speed` behind and `set_turbo_mhz(client, 1)` leaves `Turbo Control = Manual`, both `!= default` (#360, #365). Both items are written unconditionally (on a U64E the entry baseline leaves them clean and the drift comes later). Raises `Ultimate64ProtocolError` before writing anything when an item has no non-empty default; otherwise attempts both writes and raises `Ultimate64RestoreError` naming every item that failed. Returns `{item: value}` as written. Package-root export. Not a replacement for `snapshot_state`/`restore_state`, which restore entry values and stay as they are (#365).
- `max_cpu_speed_mhz(client) -> int` -- The device's maximum turbo speed from the same preset probe (64 on C64U fw 1.1.0, 48 on the U64E — 3.14 and the bench's 3.15 builds alike; 48 fallback when inconclusive). Backs `Ultimate64Transport.set_speed(None)`. Module-level export, not re-exported from the package root.
- `set_reu(client, enabled, size=None)` -- Enable/disable REU; size as str ("512 KB") or int (MB). Cross-generation: probes the device's `Cartridge` presets and writes `Cartridge: "REU"` only where offered (U64E fw 3.14 yes; U64E 3.15 no — `Cartridge` is a `.crt` file chooser there and the REU is controlled by `RAM Expansion Unit` alone; C64 Ultimate no — its Cartridge value mirrors REU state and rejects the write with HTTP 400). The preset write is ordered first so a rejection never half-enables the REU. `restore_state` applies the same probe to the snapshotted cartridge value.
- `set_badline_timing(client, enabled)` / `get_badline_timing(client) -> bool` -- VIC-II badline DMA, which costs the 6510 ~20-25% of its cycles at 1 MHz. Disabling it is the clean way to measure badline cost while holding the PRG byte-identical (vs `$D011` blanking, which changes the shipped image). **Runtime-only state that persists until power cycle on a queue-shared device** — a run that disables badlines and dies leaves every later run quietly ~20-25% fast. `snapshot_state`/`restore_state` cover it and `check_measurement_environment` fails closed on it. Live-verified on the U64E while it ran fw 3.14d (`"Enabled"`/`"Disabled"`); not re-verified on its current build (upstream test-merge bce4535e (public v3.15 + #884)), and the C64U spelling is **unverified** — the helpers raise rather than silently no-op if the item is absent. See issue #150.
- `get_bus_config(client) -> BusConfig` / `set_bus_operation_mode(client, mode)` -- Cartridge-port `Bus Operation Mode` (`"Quiet"`, `"Writes"`, `"Dynamic"`, `"Dyn. & Writes"`; default `"Quiet"`) plus the four read-only `Bus Sharing - *` values in `BusConfig.sharing`. A plausible input to the REU-DMA-bound wall-clock floor, so record `get_bus_config()` alongside any benchmark artifact. Same runtime-only caveat as the REU helpers. See issue #145.
- `snapshot_state(client) -> U64StateSnapshot` -- Capture turbo + REU + cartridge + badline + bus-mode + SID-addressing + `Cartridge Preference` state (the last since #221 — it is memory-only, survives `machine:reboot`, and used to leak between lanes). The later fields default to `""`, and `restore_state` skips empty values, so snapshots taken before they existed still restore.
- `restore_state(client, snap)` -- Restore a snapshot. Orders the `Cartridge` item first in its config batch — the same abort-before-half-applied invariant as `set_reu` (a firmware rejection of the Cartridge write aborts the batch before the REU is half-enabled) — and `Cartridge Preference` last (its PUT is what re-selects the expansion port, #217).
- `CARTRIDGE_SETTINGS_CATEGORY` / `CARTRIDGE_PREFERENCE_ITEM` -- the `"C64 and Cartridge Settings"` / `"Cartridge Preference"` strings the RR-Net recipe and the #217 re-PUT use (issue #221). Package-root exports; `CARTRIDGE_SETTINGS_CATEGORY` is the same string as `CAT_CART`.
- `reset(client)` -- Soft reset (CPU only)
- `reboot(client)` -- C64-level reset with cartridge/REU re-init, not a firmware reboot (clears REU/DMA stuck state, ~8s settle)
- `recover(client, *, reset_settle_seconds=2.0, reboot_settle_seconds=12.0, escalate_to_reboot=True) -> str` -- Escalate `reset()` -> probe -> `reboot()` -> probe; returns `"reset"` or `"reboot"`. Raises `Ultimate64UnreachableError` on total failure. Never calls `poweroff()`.
- `runner_health_check(client) -> None` -- Post a tiny no-op PRG; raises `Ultimate64RunnerStuckError` on the firmware's "Cannot open file" wedged-runner signature.
- `check_measurement_environment(client) -> None` -- Assert turbo is off (1 MHz) **and** badline DMA is enabled; raises `Ultimate64MeasurementEnvironmentError` if a prior session left either dirty. Turbo is checked first. The badline check is skipped (not failed) when the device does not expose `Badline Timing`, since an unreadable item is not evidence of a dirty environment. Call before any CIA-timer benchmark. See GitHub issues #102 and #150.

### `ultimate64_schema` constants
- `CPU_SPEED_VALUES` -- tuple of 17 speed enum strings (" 1" through "48", plus "64") — the cross-generation superset; a given device offers a subset (probed at runtime by the helpers above)
- `CPU_SPEED_BY_MHZ` -- dict mapping int MHz to enum string
- `REU_SIZE_VALUES`, `REU_ENABLED_VALUES`, `TURBO_CONTROL_VALUES`

---

## Module: backends.ultimate64_storage

Files on a device's persistent storage over the firmware's FTP server. Everything below is exported at the package root.

- `storage_volumes(host) -> list[str]`: the usable volumes at the FTP root. An empty media slot is left out: the root lists it, but `CWD` into it fails. What a device has depends on the media inserted, so read it at run time rather than assuming one: on 2026-10-21 the C64U listed `Flash`, `SD` and `Temp`, and the U64E has had `Flash`, `Temp` and `USB1`.
- `storage_writable_volumes(host) -> list[str]`: `storage_volumes` without `/Temp` and `/Flash`. Use it rather than filtering with `WRITE_REFUSED_VOLUMES`, which is casefolded while the device spells them `Temp`/`Flash`. It is a name filter plus a `CWD`, not a write test: the C64U listed `SD` with a card in and `MKD` answered 553 until the card was unlocked and reformatted (2026-10-09).
- `storage_list_dir(host, path) -> list[StorageEntry(name, kind, size)]`: sorted by name, from `MLSD`. Any volume, including a volume root such as `/USB1`, may be listed. A disk image is a `"file"`. Names starting with `.` and hidden-attribute files are omitted by the firmware, so an empty listing does not prove a directory is empty; writes refuse `.`-names for that reason.
- `storage_get_file(host, path) -> bytes`: any volume may be read.
- `storage_put_file(host, path, data: bytes | Path, *, overwrite=False, verify=True) -> StoragePutResult(path, size, sha256, verified, replaced)`. Creates missing parents. Checks `SIZE` after the write and, with `verify`, reads the file back and compares SHA-256. A `str` for `data` is refused.
- `storage_mkdir(host, path, *, exist_ok=True) -> bool`
- `storage_delete_file(host, path, *, missing_ok=False) -> bool`: directories are refused.
- `storage_rename_file(host, src, dst)`: FTP RNFR/RNTO on one volume, no data copied. Both paths obey the write rules (no `/Temp`, no `/Flash`); across volumes is a `ValueError` before connecting. *src* must be a file and *dst* must not exist, in an existing folder. Raises `Ultimate64StorageError` if afterwards *dst* is not a file or *src* still exists.
- `storage_rmdir(host, path, *, missing_ok=False) -> bool`: removes an empty directory. A non-empty one raises `Ultimate64StorageNotEmptyError`: visible entries are caught before `RMD` (named in `.entries`), and hidden ones turn `RMD`'s 550 into the same error with empty `.entries`. Volume roots, `/Temp` and `/Flash` are refused.
- `storage_put_rom(host, kind, name, data: bytes | Path, *, overwrite=False, replace_stock=False, check_signature=True) -> StoragePutResult`: the only write under `/Flash`. It writes one ROM image as `/Flash/roms/<name>` (`ROM_DIRECTORY`, the firmware's `ROMS_DIRECTORY`). `kind` is `"kernal"`, `"basic"`, `"chars"` or `"drive"` (1541/1571/1581). Before connecting, it refuses a size the firmware would not list or load (`ROM_SIZES`: 8192, 8192, 4096, and 16384 or 32768 for a drive ROM). It also refuses a kernal/BASIC/char image that fails the firmware menu's signature check (pass `check_signature=False` for a ROM you know is good), and a name that is not a single component, breaks the rules below, or is longer than the config item that selects it holds (30 characters, or 32 for a drive ROM). The name must be ASCII, because MLST folds case for ASCII only (`pattern_match`) while FatFS also upcases non-ASCII (`ff_wtoupper`, CP437). For a name like `jiffyä.bin` the two would disagree about whether `JIFFYÄ.bin` exists. On the device the name is matched against the `MLSD` listing with ASCII-only folding, as MLST does, and an existing file keeps its spelling. An 8.3 alias of a long non-stock name, such as `JIFFYD~1.BIN`, is not in the listing, so `overwrite` cannot see the file it reaches. The stock names are already 8.3. An existing file needs `overwrite=True`. A firmware stock file (`STOCK_ROM_NAMES`: kernal/basic/chars `.bin`, `1541/1571/1581.rom`, `snds1541.bin`, `snds1571.bin`, `snds1581.bin`) also needs `replace_stock=True`, because recovery depends on those files. The file is always read back and compared, and a new file that fails is removed. Selection is the config items `C64 and Cartridge Settings` / `Kernal ROM`, `Basic ROM`, `Char ROM`, and `Drive A Settings` / `ROM for 1541 mode` (and 1571, 1581). A new name is not selected until one of those items names it. A missing stock file you write may be selected at once, because the item defaults name it: the drive ROMs on every firmware, and `kernal/basic/chars.bin` on the C64U dev line. A missing or wrong-sized drive ROM has no built-in fallback (the drive is switched off), and drive images get no signature check. `/Flash` also holds the saved config, so delete what you upload. The C64 ROMs reload on `client.reboot()`, not on `reset()`. A JiffyDOS install is a `kernal` and a `drive` image under new names, then those config items. FTP costs no `/Temp` attachment. `client.drive_load_rom(drive, bytes)` does cost one, because it sends a multipart REST body. `client.drive_load_rom(drive, "/Flash/roms/<name>")` names the uploaded file instead and sends no body. Either form loads the ROM into the drive without changing config (`load_dos_from_file`, c1541.cc:1105 at 1.1.0).
- `storage_delete_rom(host, name, *, missing_ok=False) -> bool`: the only delete under `/Flash`. It removes one non-stock file from `/Flash/roms`. A `STOCK_ROM_NAMES` name, in any case, raises `ValueError` before connecting. The name rules are the same as for `storage_put_rom`. The target must be an entry of the `MLSD` listing, compared with ASCII folding, and it is deleted under its own spelling, so `DELE` never matches by pattern and never reaches an 8.3 alias. A directory raises `IsADirectoryError`. If the listing still shows the file after `DELE`, it raises `Ultimate64StorageError`. The name must be ASCII, as for `storage_put_rom`.

Rules:
- Every call needs the device's `DeviceLock`, on every grade: held by this process, or by a verified lock shell (`C64U_LOCK_PID` naming an ancestor that is the lockfile's holder; #582, `docs/device_locking.md` § "Lock shells"). Otherwise it raises `Ultimate64StorageError` before connecting. The `/Temp` hygiene accepts this process's own hold, or a verified shell's hold that this process joined with `DeviceLock(host, allow_nested=True)` (#661; the live fixtures do, joiners take turns, each join is a handover for the ledger, and the last release runs this process's drain).
- Writes refuse `/Temp` and `/Flash` (`WRITE_REFUSED_VOLUMES`), except `storage_put_rom` and `storage_delete_rom`, which touch one file directly in `/Flash/roms`. Paths must be absolute and normalised. They must not contain a backslash (the firmware treats `\` as a separator and resolves `..`) or a `%` (1.1.0's `MLST` formats the name as a format string, fixed upstream in #713), or a `*` or `?` (`MLST`/`SIZE`/`DELE` match each component as a case-insensitive pattern), and no component may exceed 60 characters. A write also refuses a component ending in `.` or a space, because FatFS strips them when it creates a file, so `x.bin.` would rewrite `x.bin` while `MLST` reported it missing. Two spellings still get past `storage_put_file`'s `overwrite` check, and it stays allowed for them: an 8.3 alias of a long name, and a non-ASCII name in a different case from the device's (`übung.d64` reaches `Übung.d64`). Spell names exactly as the device lists them. Each of these raises `ValueError` before connecting, and so does an empty payload, because the U64E creates no file for one.
- Files and directories are told apart with `MLST`, because `CWD` into a `.d64`/`.d81`/`.t64` succeeds on the firmware (it mounts the image). A failed upload of a new file is deleted, best effort, so a retry is not refused. Before an overwrite the old bytes are read. A failed overwrite puts them back and verifies them, and the error says whether the device holds the old file or a truncated one.
- A path whose volume is absent or empty raises `Ultimate64StorageVolumeError`, which carries `.available`. Rigs should skip on it.
- `FileExistsError`, `FileNotFoundError`, `IsADirectoryError` and `NotADirectoryError` (an ancestor is a file, such as a disk image; classification is top-down, so nothing is stat'ed through an image) propagate as is. Any other FTP failure becomes `Ultimate64StorageError`, a subclass of `Ultimate64Error`.
- The helpers never write config, so FTP File Service must already be on. Turning it on is the caller's call: `enable_ftp_service(client)` under the same `DeviceLock`.
- FTP `STOR` costs no `/Temp` attachment (by source: ftpd.cc:538 -> `vfs_open` vfs.cc:32 -> `f_open`, 1.1.0).
- Live test: `tests/test_ultimate64_storage_live.py`, gated by `STORAGE_LIVE=1` and `U64_HOST`.

## Module: backends.ultimate64_remote_menu

`Ultimate64RemoteMenu(host, *, port=23, timing=None, connector=None)` drives the firmware's Telnet Remote Menu (#543, PR #562; task menu #566). Package-root export, as are `RemoteMenuTiming`, `WifiStatus`, `WifiChangeResult`, `RunUpdateResult`, `TaskRunResult` and the errors below. The "Telnet Remote Menu" service must be on (on by default on 3.x and the bench images, off by default on official C64U 1.1.0). Each call opens its own connections and closes them before it returns. How the pieces fit, and what was measured: `docs/firmware_flashing.md`.

- `read_screen() -> tuple[str, ...]`: the root screen of a fresh session as 24 rows of 60 columns. Sends no key unless a dismissable message is showing.
- `wifi_status() -> WifiStatus(state, ident, ip, mac, detail, row)`: the WiFi row on the browser root. `state` is `link-up`, `link-down`, `disabled`, `scanning`, `busy`, `firmware?`, `no-module` or `unknown`. `ident` is the module's IDENT (e.g. `ESP32 WiFi Bridge V1.494`) only while the row reads Disabled and names it, else `None`. An unrecognised row raises `RemoteMenuUnexpectedScreenError`.
- `context_actions(path) -> tuple[str, ...]`: the labels of the entry's context menu. Navigates, opens the menu, chooses nothing. `path` is absolute with a volume and a name (`/SD/dir/file.ue2`), printable ASCII, no `.`/`..`; the volume must be shorter than 8 characters and each name shorter than the listing's name field (49 columns, or 47 in the framed 1.1.0 layout), or `RemoteMenuNotFoundError`, because a name that fills the field cannot be told from a longer one.
- `set_wifi_enabled(enabled, *, dry_run=False, verify_timeout=15.0) -> WifiChangeResult(action, dry_run, before, after, enter_sent, changed, menu, messages)`: Disable/Enable through the WiFi row's menu. No-op (no menu opened) when the row is already there: Disable from `disabled`; Enable from `link-up`, `link-down`, `scanning`, `busy` or `firmware?`. Otherwise refused without a key unless the menu offers the action: Disable only from `link-up`, `link-down` or `no-module`, Enable only from `disabled`. Disable is also refused when the session's peer address is the WiFi IP. Verified on fresh connections: Disable must read `disabled`, Enable only "not `disabled`" (it reads `link-down` before `link-up`; 2026-11-09, both devices, 3 cycles each), so wait for Link Up yourself if you need the address. **On the U64E it writes the WiFi config store to flash** when the value changes (source read, `network_esp32.cc` `set_enabled`); on the C64U it switches the radio only.
- `run_update(path, *, dry_run=False, confirm_device_powers_off=False, verify_timeout=60.0) -> RunUpdateResult(path, dry_run, menu, enter_sent, started, evidence, prompts_visible=False, messages)`: chooses "Run Update" on an image already on the device. A real run without `confirm_device_powers_off=True` raises `Ultimate64UnsafeOperationError` before anything is sent: every updater ends by switching the machine off. `started=True` means two fresh connections in a row got no answer while the committing session stayed open; it does **not** mean the flash worked. The updater's prompts are on the C64 screen, never on telnet. The firmware does not check a `.u64`/`.ue2` image, so validate it first (`flash_firmware` does).
- `task_categories() -> tuple[str, ...]`: the task menu's categories (F5 from the browser root, F1 on the framed layout). Opens no category.
- `task_items(category) -> tuple[str, ...]`: the category's submenu, disabled items included. Chooses nothing.
- `run_task(category, item, *, dry_run=False, settle_timeout=10.0, verify_timeout=15.0) -> TaskRunResult(category, item, dry_run, categories, items, enter_sent, closed, verified, after_items, screen, messages, popup, popup_buttons)`: Tasks > *category* > *item* with one ENTER (none on a dry run), e.g. `run_task("Printer", "Flush/Eject")`. Only categories in `TASK_CATEGORIES` (`("Printer",)`) are opened, any other is refused before connecting: the firmware runs a category's only action the moment it opens (`TaskMenu::select_item`), so a category is listed only once the source shows it always holds several. An item not offered (Turn Off while the printer is off) raises `RemoteMenuNotFoundError`; a disabled one (Flush/Eject and Reset while it is off) raises `RemoteMenuNavigationError`, because the cursor skips it. Neither sends the ENTER. `verified=True` for Turn On/Turn Off, read back on a fresh connection; `None` for Flush/Eject and Reset, whose effect telnet cannot show. `closed` is whether the committing session redrew without a menu within `settle_timeout` (`False` = a menu, progress box or popup was still up, or it was still redrawing; `None` = it drew nothing). A popup after the ENTER ends the wait without an error: `popup` is its text (lines joined with `\n`) and `popup_buttons` its buttons (`None`/`()` when there was none), and it is left unanswered. Closing the session ends the firmware's popup loop. Flush/Eject shows one when the page is still rendering after the printer's 20 s wait: `"The page is still printing.\nIt is saved when it is done."`, `("Ok",)` (`iec_printer.cc:345`, 700c7f2fa; U64E 3.15a, 2026-11-13); the page is still saved. Pass `settle_timeout` > 20 to see it. **Turn On/Off change config:** they set "IEC printer" (`CFG_PRINTER_ENABLE`, default Disabled) and mark the store as needing a flash write (`ConfigStore::setChanged`). Nothing here saves it, but a later Auto Save Config or `save_config_to_flash` would. Put the printer back before releasing the lock. Live on the U64E (bench build G, 2026-11-10): all four actions, one ENTER each, 2.4-7.1 s.
- `power_cycle_via_menu(client, *, menu=None, timeout=180.0, outage_timeout=30.0, poll_interval=0.5, sleep=time.sleep, clock=time.monotonic, dry_run=False) -> PowerCycleResult(unique_id, category, outage_seconds, info, dry_run)` (#639; a function, package root): presses the task menu's "Power Cycle" item on `client.host`. **A real restart, unlike `reboot()`**: flash is reloaded into RAM (unsaved config lost), `/Temp` emptied, a C64 Ultimate's "Ultimate DMA Service" read from flash again; nothing is written to flash. `U64 == 2` builds only; the U64 Elite raises `PowerCycleItemNotFoundError`. Only `POWER_CYCLE_ITEMS` (("C64 Machine", "Power Cycle"), ("Power & Reset", "Power Cycle")) are pressed; `TASK_CATEGORIES` is unchanged, so `run_task` still refuses those categories and their "Power OFF". Needs the `DeviceLock` (or a verified lock shell). One ENTER after the highlight reads Power Cycle, else `PowerCycleHighlightError`. `dry_run=True` stops after that read-back: no ENTER, the session closed, `outage_seconds` 0.0. Returns only after two unanswered polls in a row (else `PowerCycleNotProvenError`), a new answer within `timeout` (else `PowerCycleNoReturnError`) and the same `unique_id` (else `PowerCycleIdentityError`; HTTP 401/403 after the outage stops at once with `PowerCycleAuthError`); all subclass `PowerCycleError`. What is observed is a REST outage, so a marker value in RAM is the stronger proof. The client is re-graded from the new `/v1/info` (`client.regrade_after_power_cycle`; leak-prone until probed after a failure, and no `/Temp` sweep on close/release unless the same `unique_id` answers); build new ones for any other client of the device. As a zone-save restart: `restart_from_flash=functools.partial(power_cycle_via_menu, client)`. Live test: `tests/test_power_cycle_via_menu_live.py` (`U64_POWER_CYCLE_LIVE=1`, `U64_HOST`; the real cycle also needs `U64_ALLOW_MUTATE=1`, the dry run does not).
- `flash_esp(path, *, expect_ident=None, confirm_module_flash=False, timeout=300.0, verify_timeout=90.0, wifi_ip=None, ping=None, allow_same_ident=False, ident_probe=None) -> EspFlashResult(path, duration_s, popup, flash_ok, wifi_before, wifi_after, wifi_ip, wifi_back, ping_ok, ident_before, ident_after, expect_ident, ident_ok, enter_sent, messages)` (#575, U64E only): "Flash into ESP32" on a `.esp` already on the device, one ENTER, then exactly one `o` to the result popup, and only when its text is one of the firmware's exact strings (`Flashing ESP32 Success!`, `Flashing Error -4`/`-5`/`-7`/`-8`, `File is empty.`, `File is truncated.`, `Could not read file.`, `Could not read segment.`, `Could not read header.`, `Incorrect signature in file.`, `Couldn't alloc mem to load segment.`, `Could not switch to download mode.`) with an `Ok`-only row. Refused before any connection: no `confirm_module_flash=True` (`Ultimate64UnsafeOperationError`), no `DeviceLock`, not a `.esp`, a path on `/Temp` or `/Flash`, `expect_ident` over `ESP_IDENT_MAX` (31). Refused before the ENTER, after reads: a driver host that is or resolves to the module's WiFi address or is not the `Net0` row's address (after two read sessions), `expect_ident` equal to the ident before (after the ident read, which through the CLI toggles WiFi; `allow_same_ident=True` overrides), no "Flash into ESP32" action (C64U builds; after the navigation keys). Afterwards: WiFi back at Link Up on a fresh session, a ping of the WiFi IP (`ping=False` skips it: `ping_ok=None`, never proven), the ident against `expect_ident`. `result.ok` is the verdict; `result.proven` needs the ident read before and after and changed (a same-image flash looks like nothing written); `summary()` gives `OK`/`UNPROVEN`/`FAILED`. Firmware without upstream #1122 checks nothing (a truncated upload still says "Success!"), so check the image and the upload's bytes first; the CLI does both. Each ident read toggles WiFi, which writes flash on the U64E. Errors, all `EspFlashError` with `.result`: `EspFlashFailedError` (`.popup`, `.module_restarted`, `None` when the text does not say; answered once, never retried), `EspFlashNoPopupError` (no popup in time or the session closed: nothing pressed, outcome unknown), `EspFlashVerifyError`. Any error after the ENTER has `enter_sent=True`. CLI: `python -m c64_test_harness.tools.flash_esp --host <ethernet> --esp X.esp --platform u64e --esp-image-tool <esp_image.py> --dest /USB1/<dir>/X.esp --confirm-module-flash [--expect-ident ...] [--wifi-ip ...] [--no-ping] [--allow-same-ident] [--no-ident-probe] [--lock-timeout S]`; exit 0 proven (or, with `--allow-same-ident`, verified with a ping reply), 3 unproven, 1 failed after the ENTER, 2 refused before it (a lock timeout, an unreadable lock budget or a lock-shell claim that does not hold included); a lock the calling process already holds is joined (`main([...])` in process), and none is taken under a verified lock shell (#582); the upload is deleted after a normal return, a failure popup, a verification failure or a refusal before the ENTER, and kept, with its path printed, after anything else (an interrupt, no popup, an unexpected popup, a session or lock lost after the flash). Narrative and live record: `docs/firmware_flashing.md` § "Flashing the ESP32 WiFi module".
- `dismissed_messages: list[str]`: the Ok-only popups this object answered.
- `RemoteMenuTiming(connect_timeout=5.0, first_byte_timeout=2.0, idle_gap=0.2, max_drain=10.0, poll_interval=2.0, first_probe_delay=5.0)`.

Rules:
- **The `DeviceLock`** is checked before every connection, reads and probes included (`lock_held_for`: any lock dir, alias-folded; failing that, a verified ancestor lock shell, `lock_shell_refusal`, #582). Otherwise `RemoteMenuLockError`.
- **No telnet negotiation replies.** `IAC` sequences are parsed and discarded. On the C64U's riscv32 target `char` is unsigned, so `SocketStream::get_char`'s `IAC` skip never matches and a reply would reach the menu as keys, the last (`$01`) Ctrl-A, select all (source read).
- **Allow-listed keys only:** cursor keys, `ESC[5~`/`ESC[6~`, ENTER as a bare CR, `o` for an `Ok` popup, and one F-key to open the task menu: F5 (`ESC[15~`) on the Ultimate line, F1 (`ESC[11~`) on the framed COMMODORE layout of official 1.1.0, where F5 is PageDown (source read). Never LF, `ESC[2~`, or a letter in the browser.
- **One state-changing ENTER per call**, never resent; the verdict comes from a fresh connection.
- **The highlight is read back after every key**; a key with no visible effect stops the call.
- **Modal popups stop the call**, except an `Ok`-only popup whose text is in `DISMISSABLE_MESSAGES` (`"SID changed. Please review settings"`): one `o`, logged at WARNING, recorded in `dismissed_messages`. A popup after `run_task`'s ENTER is returned in the result, unanswered, not raised.
- **A new session can consume queued device messages** (the firmware queues them device-wide and shows one per poll). A session answers each dismissable one and the next can follow, up to four (`_settle_modals`); a verification probe answers none, so it shows at most one. Each result's `messages` lists what that call's sessions showed.
- **Zero `/Temp`:** no REST or FTP request.
- **Dry run** (`dry_run=True`): connects, navigates, opens the menu and highlights the action, then closes the session without the ENTER. Only the session's own UI state moves.

Errors (all `Ultimate64RemoteMenuError`, an `Ultimate64Error`, with `.enter_sent` and `.screen`; `enter_sent=True` means the device may have acted, so do not repeat the call):
- `RemoteMenuLockError`: lock not held, nothing sent.
- `RemoteMenuConnectError`: unreachable, refused, a password prompt, `Too many connections` (upstream #713, in v3.15 and later, allows four telnet sessions), or nothing drawn.
- `RemoteMenuUnexpectedScreenError`: an unknown popup, a state with no action, an unreadable layout.
- `RemoteMenuNotFoundError`: the path, entry or label is missing or ambiguous.
- `RemoteMenuNavigationError`: a key had no visible effect, or the wrong one.
- `RemoteMenuVerifyError`: the ENTER was sent and fresh connections did not show its effect in time.
- `UpdateImageRejectedError`: a popup on the committing session after Run Update's ENTER (`.popup`); nothing was flashed.
- `EspFlashError` and its subclasses `EspFlashFailedError`, `EspFlashNoPopupError`, `EspFlashVerifyError`: `flash_esp` only (above).

Live (2026-11-09, U64E and C64U over ethernet, both on bench build E): reads n=3 per device, dry runs on both, paging through a 134-entry directory, and 12 of 12 single ENTERs taking effect on real WiFi Disable/Enable (3 cycles per device). The official 1.1.0 framed layout is source-read only. No test module drives a device; the offline tests use `tests/remote_menu_fake.py` and recorded transcripts.

## Module: backends.ultimate64_tape and tape (#584)

Tape capture and playback through the Remote Menu, plus TAP file helpers and
a C64-side pulse stimulus that need no device. Everything below is a
package-root export except `tape_abandon_left_open`, `DEFAULT_VERIFY_TIMEOUT` and `TAPE_NAME_MAX`, which are imported from `backends.ultimate64_tape`. **Device functions need the tape recorder and/or the TAP
player, which are FPGA options: by source, Ultimate-II+ / II+L have both and a
1541 Ultimate-II has the player, and the recorder only on dual-drive builds;
measured (2026-11-28, n=1 each, read-only), an Ultimate 64 Elite and an
Ultimate 64-II on firmware 3.15a offer a capture item (on the Ultimate
64-II the driver first answered a "SID changed. Please review settings" popup
with Ok; that Ultimate 64-II is a C64 Ultimate board on a build without the `COMMODORE` define, which reports that product name), and other Ultimate 64 family products are unknown. A device that
offers neither gets `TapeUnsupportedError` (`.product` names it). Source-read
at 1541ultimate upstream `cc4af99e5`. Run on two devices: `tests/test_tape_live.py` on an
Ultimate 64 Elite, 2026-11-30, n=2, 5 passed each time, on a work-in-progress
firmware build carrying the fix from GideonZ/1541ultimate#1167 (a
capture started and finished on one session; a played `.tap` loaded), and on a
C64 Ultimate, 2026-11-30, n=2, 5 passed each time, on the head of that pull
request loaded into RAM, on its SD volume; not on
released firmware (the C64 Ultimate's 1.1.0 included) or firmware without
#1167. The harness
has never been run against an Ultimate-II+.**
Guide: `docs/tape.md`; recipe: PATTERNS § "Tape on an Ultimate".

Device functions (each refuses with `RemoteMenuLockError` before any
connection unless this process holds the device's `DeviceLock` or is the child of a verified lock shell (#582); `menu=` takes
an `Ultimate64TapeMenu` for tests; `verify_timeout=None` means `DEFAULT_VERIFY_TIMEOUT`, 15 s, for a fresh connection to show the effect):

- `tape_require_supported(host, directory, *, tap_path=None) -> str`: reads the Tape menu inside a writable *directory*, where a product with a recorder always lists a capture item; returns the product title or raises `TapeUnsupportedError`. Chooses nothing. A directory the firmware does not treat as writable looks the same (no capture item); with `tap_path=` (a `.tap` on the device) the player is asked too, and a player without a capture item raises `TapeCaptureNotOfferedError` instead: the directory is not writable to the firmware, or the build has a player and no recorder (single-drive 1541 Ultimate-II). A malformed `tap_path` is refused before any connection.
- `tape_status(host) -> TapeStatus(items)` with `recording`, `playing`, `paused`: the Tape task menu as a fresh session at the browser root shows it. `items == ()` when the menu lists no Tape category: idle, **or a product without tape hardware** (use `tape_require_supported` to tell). A Tape menu holding a label outside the six known ones raises `RemoteMenuUnexpectedScreenError`. `playing` stays true until the tape's last pulse has played or it is stopped.
- `tape_capture(host, directory, name, *, dry_run=False, read_file=True, settle_timeout=30.0, verify_timeout=None) -> TapeCaptureSession` (`directory`, `name`, `path`, `state` = `new` / `dry-run` / `recording` / `stuck` / `finished` / `lost`, `started`, `menu`, `result`; a context manager, or `.start()` / `.finish()`): **one Remote Menu session per capture** (GideonZ/1541ultimate#1166: the recorder keeps the user interface of its last command's session, and a session's user interface is deleted when the session ends). `ValueError` at the call, before any connection, for a bad target. **Entry / `.start()`**: Tape > `Capture save to TAP` (the cassette **write** line) into `<directory>/<name>.tap`; the session that sent it stays open, and fresh connections (which choose nothing) confirm the capture. From the name's ENTER on, nothing closes the session over a capture that may be recording: if the confirmation fails, the lock goes or a `KeyboardInterrupt` arrives, the starting session is asked once to finish what it started, and the exception says what happened; if it could not, the session stays open and `tape_capture_in_progress(host) -> TapeCaptureSession | None` returns the handle (the process holds it while it is `recording` or `stuck`; *host* is matched as the `DeviceLock` keys it, so any spelling or listed alias finds it; a second `start()` on that device is refused before any connection while one is held; a forked child holds none). A popup instead of a started capture raises `TapeMenuRejectedError`; the session is closed only after a fresh connection showed no capture. `dry_run=True` highlights the item, sends no ENTER, closes its session; `started` is `False`. `.session_open()` reads the socket without sending; `.abandon()` is the only call that closes a connected session over a capture that may be recording (logged; the #1166 state). `TapeUnsupportedError` when the directory lists no Tape category. Nothing is typed unless an empty prompt opened; a popup over the prompt stops the call. `ValueError` before any connection for `/Temp`, `/Flash`, any path `storage_put_file` would refuse, or a name that is not 1..18 (`TAPE_NAME_MAX`) letters, digits, `_`, `-`. `FileNotFoundError` for a missing directory, `FileExistsError` for a taken name (no overwrite), `Ultimate64RemoteMenuError` if a capture is already running, `TapeMenuRejectedError` (`.popup`) for a firmware error popup, `RemoteMenuVerifyError` if no capture shows afterwards. Each typed character is read back; the creating ENTER is sent once.
- **Exit / `TapeCaptureSession.finish()` `-> TapeCaptureResult(path, size, status, declared_length, data_length, was_recording, popup, tap, capture_error)`** (also `cap.result`): Tape > `Finish Rec. to TAP` **on the starting session** (nothing sent if not offered), its `Tape capture stopped.` popup answered with one `o` (and `Error during tape capture.`, if it follows, with one more), a fresh connection confirming that recording ended, the session closed only then, then the file from `storage_list_dir` / `storage_get_file`. The exit finishes also when the block raised (the block's exception propagates; a failed finish is logged and noted on it). `RemoteMenuLockError` without the lock: nothing sent, session kept, call `finish()` again once it is held. `TapeCaptureSessionLostError` (`.path`, `.enter_sent`) when the session is gone (the device closed it, a key could not be sent): state `lost`. `TapeCaptureSessionStuckError` (`.path`, `.enter_sent`) when it is connected but shows a screen the driver does not act on: nothing is resent, **the session is left open**, state `stuck`, and `finish()` raises it again without sending. After the Finish ENTER the ENTER is never sent twice: a failure there (a popup that stays, the lock lost before the fresh-connection check) closes the session and raises with `enter_sent` once a fresh connection shows nothing recording (`finish()` then reports the file), and otherwise is this error with `enter_sent` true, after which a later `finish()` asks a fresh connection again. A session left open on a recorder popup can make other recorder commands be silently not executed (source-read at 9709c50b2, not measured; `docs/tape.md`). `RemoteMenuVerifyError` when Finish was sent and fresh connections still show a capture: session left open, state `stuck`. In all three the capture was not shown finished and no other session is tried (`Ultimate64TapeMenu.finish_orphaned_capture()` is the explicit recovery, refused while this process still holds the capture's own session; see `docs/tape.md`). `TapeCaptureFailedError` (`.popup`, `.result`, `.session_open`) when the session showed `Error during tape capture.`, after answering it with one `o`. A capture the recorder reported as failed never comes back `ok`, also when something else failed afterwards. While that popup is still on the session (the `o` did not take, or it arrived late) the harness never closes the session, whatever a fresh connection shows: `TapeCaptureSessionStuckError` (`.capture_error`), then `TapeCaptureFailedError` with `session_open` true on every later `finish()`; only `abandon()` closes it (that popup is the recorder task's, not the session's command's; GideonZ/1541ultimate#1167 does not cover it outliving its session). By source (9709c50b2, not measured) the popup parks the recorder's task, which is what writes a capture out, so while this process has a session open under it (a stuck handle, or an unowned one in which the popup stayed after its one `o`) `tape_capture`, `tape_capture_cancel` and `finish_orphaned_capture` on that device are refused before any connection; `ultimate64_tape.tape_abandon_left_open(host) -> int` closes the unowned ones. Between start and finish the handle makes no REST request (telnet only; FTP after the Finish). `status`: `ok`, `empty`, `length-mismatch`, `bad-header`, `missing`, `unread`. `.ok` is `status == "ok"` and no capture error. Raises `TapeCaptureNotStoppedError` when Finish was not offered but the file read back has a zero length field (it may still be open; do not delete it). `read_file=False` skips that check along with the read: `unread` does not show the file is closed.
- `tape_capture_cancel(host, directory) -> TapeCancelResult(directory, menu, status)` (#594; run once on a device, 2026-11-29, n=1, Ultimate 64 Elite, and since by the live module's cancel test on that product and on a C64 Ultimate, 2026-11-30, n=2 each; its session is closed with the recorder still holding it, so no UCI Finish afterwards on firmware without GideonZ/1541ultimate#1167, see #1166): Tape > `Capture save to TAP` in *directory*, the empty name prompt read on the screen, one RUN/STOP (`$11`) to cancel it, the prompt read gone, the session closed; then a fresh connection must show no capture running and the directory no new name, else `TapeCancelVerifyError` (`.status`, `.new_files`; nothing is stopped or deleted). Nothing is typed. Same refusals as a capture before any menu key (`/Temp`, `/Flash`, missing directory, a capture already running); `RemoteMenuNavigationError` if the prompt stays after the one key (not resent). The fresh-connection check also runs when the menu step failed after its session opened: a dirty device raises `TapeCancelVerifyError` from the step's error, a clean one re-raises the step's error.
- `tape_play(host, path, *, dry_run=False, verify_timeout=None) -> TapePlayResult(path, dry_run, menu, enter_sent, status)`: `Start Tape` on a `.tap` already on the device. Presses play only; the C64 needs its own `LOAD`. `TapeUnsupportedError` when a `.tap` file's menu has no tape action.
- `tape_stop(host, *, verify_timeout=None) -> TapeStatus`: Pause, then Stop. Sends nothing when no tape is loaded.
- `tape_load_and_verify(transport, host, tap_path, prg, *, start=None, clock_hz=985248, found_pause=15.0, margin=5.0, stop_after=True) -> TapeLoadResult(check, waited_seconds, play, after)`: zeroes the load area and `$AE/$AF`, types `LOAD`, starts the tape, sleeps (lead-in + playing time + `found_pause` + `margin`), stops the tape, then `prg.verify_load`. `.loaded` = `check.complete` and no tape error bit in ST (`$3C`). No read between the typed `LOAD` and the end of the wait (#573). Reserves the cassette buffer in the transport's `MemoryPolicy` for the duration; a policy that refuses its clearing writes stops it before `LOAD` is typed. Before anything is written or typed: `ValueError` for a negative or non-finite `found_pause`/`margin` or a non-positive `clock_hz`, and a dry run of `Start Tape` (`TapeUnsupportedError` on a product without a player). Machine must be at a BASIC prompt; if starting the tape fails after `LOAD` was typed, the tape is stopped on the way out and the C64 needs a reset.

No-device helpers (`c64_test_harness.tape`):

- `build_tap_from_prg(prg: PrgFile, *, name="HARNESS", file_type=None) -> bytes`: a TAP the KERNAL loads (header and data block, each twice). `file_type` 1 (relocatable BASIC; default at `$0801`) or 3.
- `build_tap(data, *, version=1) -> bytes`, `parse_tap(raw) -> TapFile(version, declared_length, data)` with `length_matches`, `pulses()` (cycles, overflow-aware) and `duration_seconds(clock_hz)`.
- `decode_tap_blocks(tap) -> list[TapeBlock(countdown, payload, checksum_ok, parity_errors)]`: KERNAL-format blocks out of a TAP's pulses (for a captured `SAVE`).
- `tape_test_program(lines=6, *, text="C64-TEST-HARNESS TAPE") -> PrgFile`: a valid BASIC program of `REM` lines at `$0801`, safe under the relink a plain `LOAD` does.
- `build_tape_pulse_stimulus(pulses=2000, *, tap_value=0x30, load_address=0x0801, lead_in_units=0) -> TapeStimulus(prg, load_address, sys_address, done_address, pulses, tap_value, period_cycles, lead_in_cycles)` (`lead_in_units` 0..255: wait that many units of 328716 CPU cycles, about a third of a second each at 1 MHz, before anything else; 0 gives the program it always was): `pulses` (1..65535) pulses on `$01` bit 3, each period exactly `tap_value * 8` CPU cycles (`tap_value` 8..255), which the recorder (it counts phi2 ticks) stores as `tap_value` only with the CPU at 1 MHz. `SEI`, sprites off, screen blanked for the duration; `$D011`, `$D015`, `$01` restored; no zero page besides `$01`, nothing in `$033C-$03FB`; no motor or sense handling. At `$0801` the PRG has a `10 SYS2061` stub. `ValueError` if the routine would cross a page.
- `start_tape_stimulus(target, stimulus, *, reset=False, clock_hz=985248, margin=1.0) -> TapeStimulusRun`: `run_prg_via_sys`, then returns. For an Ultimate capture: call it before `tape_capture`, with a stimulus that has a lead-in. `.seconds_to_first_pulse()` (a lower bound; must still be positive once the capture runs), `.wait()` (a sleep), `.finished()` (the one read; `RuntimeError` before the routine can have returned; call it after the capture is finished).
- `run_tape_stimulus(target, stimulus, *, reset=False, clock_hz=985248, margin=1.0) -> bool` (its writes fall inside a capture that is already running, so not inside `tape_capture` on an Ultimate): `run_prg_via_sys`, a sleep for the pulse train, then one read of `done_address`. Nothing is read while the pulses are written (#573). `ValueError` first for a negative or non-finite `margin` or a non-positive `clock_hz`.
- `cassette_buffer_reserved(transport)`: context manager; adds `$033C-$03FB` (`CASSETTE_BUFFER`) to the transport policy's reserved regions for the block and restores the previous policy. Does not cover writes that bypass the transport (`liveness_probe`, `probe_u64(check_write=True)`).

Tests: `tests/test_tape.py` (encoder through an independent decoder; the stimulus on a cycle-counting 6502 model), `tests/test_ultimate64_tape.py` and `tests/test_ultimate64_tape_cancel.py` (against `tests/remote_menu_fake.py` with `tape=True`, a source-read model), `tests/test_tape_vice_live.py` (the KERNAL loads a built TAP), `tests/test_tape_live.py` (`TAPE_LIVE=1`, `U64_HOST` and `TAPE_LIVE_DIR`; no config writes), `tests/test_tape_live_safeties.py` (that module's directory gate and cleanup, on fakes).

---

## Module: backends.ultimate64_firmware_flash

`flash_firmware(host, image, *, reformat_flash_disk, confirm_device_powers_off=False, roms=(), dry_run=False, wait_up_s=900.0, poll_interval_s=5.0, wifi_link_timeout_s=90.0, client_factory=None, menu_factory=None) -> FlashRecord` (#561, PR #563) validates an update image on the host, uploads it over FTP, starts Run Update through `Ultimate64RemoteMenu`, tells the operator what to answer, waits for REST, and verifies the firmware that answers. Package-root exports: `flash_firmware`, `FirmwareImage`, `RomImage`, `FlashRecord`, `UpdateImageInfo`, `inspect_update_image`, `read_wifi_ident`, `WifiIdentReading` and the errors. `operator_instruction`, `FIRMWARE_IMAGE_KINDS`, `PROMPT_STRINGS`, `SILENT_MARKER`, `HASH_FIELD` and `LOAD_WINDOW` are imported from the module. Narrative, prompt table and live record: `docs/firmware_flashing.md`.

- `FirmwareImage(local_path, device_path, sha256, expected_git_commit_hash, kind, expected_wifi_ident=None, expected_firmware_version=None)`. `device_path` must be a writable storage path (not `/Temp` or `/Flash`), with the same extension as `local_path`: `.ue2` for a C64U, `.u64` for a U64E. `kind` is `"silent"`, `"dev"` or `"official"`. `dev` and `silent` need `expected_git_commit_hash` (7-40 hex digits); `official` needs `expected_firmware_version`, and on a C64U `expected_git_commit_hash` must be `None` (1.1.0 reports no hash).
- `RomImage(kind, name, local_path, sha256, overwrite=False, replace_stock=False, check_signature=True)`: a ROM to install after a C64U flash with `storage_put_rom`. SHA-256, size, name and signature are checked in step 1.
- `inspect_update_image(data: bytes) -> UpdateImageInfo(size, sha256, records, start, padding, has_silent_marker, prompts_present, reports_git_commit_hash)`: parses format-0 `{load, length, start}` records as the firmware loader reads them. `ValueError` for a `.cfw` fingerprint, a truncated record, a non-multiple-of-4 length before another record, more trailing bytes than the last record's padding, a record or start address outside `LOAD_WINDOW` (`0x03000000`-`0x04000000`), or a start address of 0.
- `operator_instruction(family, kind, *, reformat_flash_disk) -> str`: the text for the person at the device (`family` is `"c64u"` or `"u64e"`).
- `reformat_flash_disk` (required, no default; new after 0.14.0): a `bool`, the answer the operator is told to give to "Reformat Flash Disk?". The rule is `False` (NO), and `True` only when a test needs a formatted flash disk (owner, 2026-11-14). Omitted: `TypeError`; not a `bool`: `FirmwareFlashRefusedError` in `validate`; both before any traffic. Stored in `FlashRecord.reformat_flash_disk`.
- `read_wifi_ident(host, *, link_timeout_s=90.0, poll_interval_s=5.0, menu_factory=None) -> WifiIdentReading(ident, before, after, toggled)`: reads the WiFi module IDENT outside a flash, on the U64E and the C64U, and leaves WiFi as it found it. A `disabled` row is read and left (`toggled=False`); a `link-up`/`link-down` row is Disabled, read, Enabled and polled until it is back where it was (`toggled=True`): found `link-up` needs Link Up again, found `link-down` is restored at Link Down or Link Up, and the Enable is sent after a failed Disable or read unless that failure carries `enter_sent=False`. Needs the `DeviceLock` (`RemoteMenuLockError` before any connection). Errors (all `WifiIdentError`, an `Ultimate64RemoteMenuError`, with `.reading`): `WifiIdentUnreadableError` (row in a state with no IDENT; nothing sent), `WifiLinkTimeoutError` (enabled again, not back in its found state in time). On the U64E each toggle writes the WiFi config store to flash. `flash_firmware`'s `wifi_ident` step uses the same code but always requires Link Up. A KeyboardInterrupt during the re-Enable itself can leave WiFi Disabled (unavoidable); check WiFi after an interrupted call.

Rules:
- **The caller holds the `DeviceLock` for the whole call.** Refused before any traffic without it, and re-checked before the Run Update ENTER and before `verify`, `reset_categories`, `wifi_ident` and `roms` (the REST client's `reboot()` and `reset_to_default` PUTs do not check it themselves).
- **A real run needs `confirm_device_powers_off=True`**; a dry run does not.
- **Zero `/Temp`:** FTP `STOR`, telnet, and bodyless REST only (`GET /v1/info`, `PUT machine:reboot`, and the per-category `reset_to_default` PUTs of `apply_factory_baseline` on an official C64U). Never `set_config_items_batch`.
- **Image class comes from the image.** All three `PROMPT_STRINGS` = prompting (`dev` or `official`); `SILENT_MARKER` with no prompt = `silent`; anything else is refused as not an updater. The caller's `kind` must agree. A `dev`/`silent` image must contain `HASH_FIELD` (`b"git_commit_hash"`), or it is refused: a firmware built from it could never report a hash. That gate is what stops the official 1.1.0 image being flashed as `dev`.
- **Verification by kind.** `dev`/`silent`: `git_commit_hash`, prefix match either way, at least 7 digits. `official`: `product` and `firmware_version`; an official C64U must report `product` `"C64 Ultimate"` and no hash; an official U64E is also checked on the hash when one is given. Always: the same `unique_id` and product family. If the device already reports the target identity, `flash_distinguishable` and `identity_verified` stay `False`, with a warning; the flash is not refused.
- **Prompt answers** (`operator_instruction`, logged at WARNING before the ENTER and before the wait): Reformat Flash Disk = the caller's `reformat_flash_disk` (NO on this bench, YES only when a test needs it; owner, 2026-11-14); About to update = YES; Reset Configuration = YES, **except NO on an official C64U**, after which the harness runs `apply_factory_baseline` itself; an ESP32 popup = OK; anything else, report. A SILENT image asks nothing and resets the configuration itself. A prompting updater ends in "Turning OFF machine in 5 seconds", and the power button must be pressed once; the U64E has no SILENT path, so every U64E flash needs the press.
- **Never** answers a prompt, presses a button, cuts power or retries Run Update. A failed `run_update` says whether the ENTER was sent, was not, or is unknown (treat unknown as sent).

Steps (`FlashRecord.steps`, in order): `validate` (no traffic) → `preflight` (`/v1/info`: product, family, extension, `unique_id`, hash; unknown products, SILENT for a U64E and ROMs for a U64E are refused; a C64U always records the JTAG-recovery warning) → `upload` (reuse an identical file at `device_path`, else `storage_put_file(verify=True)`; a same-name file with other content is never overwritten) → `run_update` (must report `started`) → `wait` (`/v1/info` until it answers, up to `wait_up_s`) → `verify` → `reset_categories` (official C64U) → `wifi_ident` (with `expected_wifi_ident`: Disable, read IDENT, Enable, wait for Link Up; writes flash twice on a U64E; a row already Disabled is read and left) → `roms` (C64U with `roms`: a ROM `/Flash/roms` already holds with the same SHA-256 is not written and goes in `roms_unchanged`; the rest go through `storage_put_rom`, whose `overwrite`/`replace_stock` refusals still apply; if any was written or `reset_categories` ran (it resets the ROM selection in RAM, which a config change does not reload), `reboot()`, then `/v1/info` and the identity checked again; otherwise no reboot).

**Dry run** (`dry_run=True`): validate, preflight, a listing of the target directory (and a read-back of a same-size file) to see whether the image is already there, and, if it is, `run_update(dry_run=True)` navigation without the ENTER. No upload, no config, WiFi or ROM change. If the image is not on the device, navigation is skipped with a warning.

`FlashRecord`: returned on success and carried as `.record` by every error. Nothing is written to disk. Fields include `steps`, `failed_step`, `image` (`UpdateImageInfo`), `image_silent`, `product`, `family`, `unique_id_before`/`_after`, `firmware_version_before`/`_after`, `git_commit_hash_before`/`_after`, `product_after`, `device_path_used`, `upload_reused`, `upload`, `reset_configuration_answer`, `reformat_flash_disk`, `operator_instruction`, `run_update`, `wait_seconds`, `flash_distinguishable`, `identity_verified`, `baseline`, `wifi_before_check`, `wifi_ident`, `wifi_ident_verified`, `wifi_after`, `roms`, `roms_unchanged`, `rebooted`, `git_commit_hash_after_reboot`, `recovery_check` and `warnings`.

Errors (all `FirmwareFlashError`, an `Ultimate64Error`, with `.record` and `.step`):
- `FirmwareImageError`: host-side validation (hash, extension, records, kind, hash field); before the image is uploaded or selected.
- `FirmwareFlashRefusedError`: lock, confirmation, a `reformat_flash_disk` that is not a `bool`, unknown product, ROMs on a U64E.
- `FirmwareFlashTimeoutError`: REST, or the WiFi link, did not come back in time.
- `FirmwareFlashVerifyError`: wrong identity, hash or IDENT, or the upload or Run Update did not verify.
- `FirmwareFlashStepError`: a building block raised; the original is `__cause__`.

Live: one flash, 2026-11-09, n=1: the C64U over ethernet, SILENT bench image, bench build E -> bench build F, `unique_id` unchanged, `identity_verified=True`, unattended, no button press; REST answered about 125 s after the Run Update ENTER (`wait_seconds` 105, counted from when the updater was seen to start; 5 s polling), 176 s for the whole call; the SILENT configuration reset ran (the syslog target was cleared); the first telnet read after the flash showed "SID changed", which the driver dismissed and logged. Not run live: the U64E, `dev` and `official` images, the `wifi_ident` and `roms` steps. The offline tests that use real images read `C64_FLASH_IMAGE_DIR` and skip when it is unset.

## Module: snapshot

Cross-backend VICE/U64 snapshot interop using VICE's native `.vsf` format as the on-disk wire. **Phase A** (PR #115 / commit 45a5844): RAM + CPU port round-trip — explicitly RAM + color RAM, I/O window excluded on restore: extract captures I/O-view bytes for `$D000-$DFFF`, but restore skips that window except color RAM `$D800-$DBFF` (blind register writes could fire spurious REU DMA via `$DF01`), so the round-trip guarantee is `$0000-$CFFF` + `$D800-$DBFF` + `$E000-$FFFF`. **REU layer** (issue #134): `reu_size_bytes` + `reu_contents` capture/restore, live-validated byte-exact on C64U fw 1.1.0 (2026-07-21). Later phases will add CIA/VIC/SID register state, drive images, and cartridge bytes — see `docs/snapshot_interop.md` for the per-layer asymmetry matrix and the U64-side limitations (REST cannot read cart bytes / disk images / REU memory back; 6510 registers aren't directly observable; 28 of 32 SID registers are write-only on hardware).

### `Snapshot` (frozen dataclass)
- `.ram: bytes` -- 64 KB image as seen through the CPU view (`$D000-$DFFF` holds I/O-view bytes, not RAM under I/O)
- `.cpu_port_data: int` -- value at `$0001`
- `.cpu_port_dir: int` -- value at `$0000`
- `.exrom: int` (default 1), `.game: int` (default 1) -- cartridge control lines
- `.reu_size_bytes: int | None`, `.reu_contents: bytes | None` -- REU layer; travels only in the sidecar bundle (`reu.bin`), never in the `.vsf`

### Functions
- `extract_snapshot(transport, *, include_reu=False, reu_size_bytes=None, reu_settle=0.05, reu_check_stable=True) -> Snapshot` -- Reads RAM + CPU port via the protocol; `include_reu=True` adds the staging-window REU extract (`reu_size_bytes=None` auto-detects from the U64 config; `reu_check_stable` is forwarded as `check_stable`). Same code path for VICE and U64. Re-exported from the package root.
- `restore_snapshot(transport, snap, *, override_memory_policy=True, restore_reu=True) -> None` -- Writes RAM back in three slices (`$0000-$CFFF`, color RAM `$D800-$DBFF`, `$E000-$FFFF` — the live I/O window is skipped, see above) plus the CPU port; when `snap.reu_contents` is present, enables the REU via generation-aware `set_reu` and writes contents via `Ultimate64Transport.socket_dma_reu_write` (SocketDMA `REUWRITE` — a separate route from the opt-in bulk-write fast path, which it never consults; **no REST fallback**; unavailable DMA service raises `Ultimate64Error`, VICE-shaped transports raise `SnapshotRestoreError`; `restore_reu=False` opts out). Logs one WARNING per restore and threads `override="snapshot-restore"` through every `write_memory` so the bulk restore crosses `MemoryPolicy`-reserved regions without raising. Re-exported from the package root.
- `extract_reu_contents(transport, size_bytes, *, settle=0.05, pause=False, check_stable=True, method="auto", file_timeout=None) -> bytes` -- **On an Ultimate transport `method="auto"` (default) first tries, for a REU of at least 512 KB (`uci_reu_file.REU_FILE_AUTO_MIN_BYTES`; smaller sizes stage, measured faster, and `method="file"` ignores this), the REU-as-a-file path (`extract_reu_via_file`, #607: no staging window, no parked CPU; needs the `DeviceLock`, `Command Interface` already Enabled, FTP File Service already on, a writable volume, a BASIC prompt, REU enabled at `size_bytes`, offset `0 KB`, `Cartridge Preference` not External; enables nothing and leaves config, files and directories as found) and falls back to the staging window below, logging which ran and the failed prerequisite; `method="file"` raises `REUFileUnavailableError` (`.prerequisite`) instead, `method="staging"` always stages (the old behaviour); VICE and other transports always stage. `extract_snapshot(reu_method=...)` forwards it. `settle`/`pause`/`check_stable` apply to staging only.** Staging-window REU readback ($0800–$87FF, 32 KB banks via REC-programmed REU→C64 transfers). **Must run unpaused on Ultimate hardware** — `machine:pause` freezes the machine clock including REC DMA (live-verified C64U fw 1.1.0), so a paused extract returns stale RAM. Capture is therefore not atomic. On VICE (#514) the extract resumes the CPU after each REC command until the execute bit clears (x64sc runs the transfer only while the CPU runs; `settle` is not slept) and parks the CPU on a `JMP *` at `$03C0` with `I` set meanwhile, restoring `PC`/`FL` afterwards, so a program in the window never runs REU data. Each 32 KB transfer stalls the CPU ~1.67 PAL frames, which makes VICE queue a spare monitor trap; the extract consumes those with a confirmed resume while parked, so the caller's next `resume()` really runs the program. `check_stable` (#648): on a transport that does not halt the CPU on access (Ultimate hardware) each bank's window is read twice and `REUExtractUnstableError` (package root; `bank`, `reu_offset`, `staging_addresses`, `reu_offsets`, `total_differing`) is raised, after the window is restored to the bytes stashed before the extract (a running program's own writes during the extract are rewound), if the reads differ (a running program writes in `$0800-$87FF`); a short second read is a plain `RuntimeError`. Reset, wait for the new `READY.`, then settle about 5 s as a conservative margin (#216 saw `$0801/$0802` zeroed 2-5 s after a banner that could be the old prompt; on the 3.15a build measured below it happened once, at 2.33 s after the reset call, just after the new `READY.` appeared (#216). Measured on an Ultimate 64 Elite (a 3.15a development build based on upstream master), non-zero bytes written right after the new `READY.` and sampled every 100 ms for 10 s, n=10 resets: the 3 writes that landed before 2.3 s after the reset call were zeroed at 2.33 s, the 7 that landed later were not changed, and 6 further writes at +0.5, +1.5 and +3 s after `READY.` never changed, nor did two control bytes (`$0900`, `$4000`). An earlier n=13 sampling of `$0800-$0810` that pre-set the bytes before the reset could not have seen a write of the same value. This says nothing about other firmware). Cost: ~0.26 s per 96 KiB (12 each, interleaved). It cannot prove a capture clean (slow or same-value writers slip through); `check_stable=False` opts out. Halting transports (VICE, parked) make no second read; a halting transport that cannot park is unprotected against writes before the first read. Any plain `resume()` issued right after a command that met a guest-side REU DMA can be swallowed the same way; the waiters' exit resumes are confirmed for that reason.
- `Snapshot.to_bundle(path)` / `Snapshot.from_bundle(path)` -- Sidecar directory round-trip: `snapshot.vsf` + `manifest.json` + `reu.bin`.
- `Snapshot.to_vsf() -> bytes` -- Emit a complete VICE-consumable `.vsf`. A bundled ~180 KB template captured from VICE 3.10 at BASIC READY supplies the ~30 modules VICE 3.10 requires (MAINCPU, CIA1/2, SID, VIC-II, GLUE, drives, joyports, ...); the codec overwrites only the C64MEM module body.
- `Snapshot.from_vsf(data: bytes) -> Snapshot` -- Parse a VICE-emitted `.vsf` back into RAM + CPU port.
- `SnapshotFormatError` -- Raised on malformed `.vsf` input.

### Not to be confused with
`snapshot_state` / `restore_state` in `ultimate64_helpers` capture U64 *config* (turbo, REU, cartridge, …), not RAM. The RAM helpers here are `extract_snapshot` / `restore_snapshot` (renamed from `extract_state` / `restore_state` in PR #126 to avoid that collision).

---

## Module: progress

Backend-agnostic live memory watcher ("pexpect for DMA"). Polls memory addresses through `C64Transport.read_memory` (PR #123) and yields `ProgressEvent` instances until a sentinel matches or a timeout fires. On VICE it resumes after each poll's reads, before yielding, so the watched program keeps running (before #514 it never resumed, and a running VICE program was reported `Stalled`); on the U64 it never resumes.

- `watch_progress(transport, addresses, *, poll_interval=10.0, idle_timeout=120.0, overall_timeout=5400.0, stop_when=<never>) -> Iterator[ProgressEvent]` -- canonical entry point (defaults are tuned for hour-long DMA benches — pass `poll_interval` explicitly for anything interactive). Re-exported from the package root.
- `ProgressEventKind` -- the `Literal` type of `ProgressEvent.kind` (the five strings below), for annotations.
- `ProgressEvent` -- frozen dataclass with `.kind` ("Advanced" / "Stalled" / "Finished" / "Timeout" / "PollError"), `.elapsed`, `.changed` (dict of label → `(old, new)` byte deltas), `.values` (dict of label → current bytes), `.error`.

```python
from c64_test_harness import watch_progress

for event in watch_progress(
    target.transport,
    addresses={"sentinel": (0xC000, 1), "counter": (0xC001, 2)},
    poll_interval=0.5,
    overall_timeout=30.0,
    stop_when=lambda v: v["sentinel"] == b"\xFF",
):
    if event.kind == "Finished":
        break
```

A legacy `from c64_test_harness.backends.ultimate64_helpers import watch_progress` shim is preserved for backwards compatibility (it wraps a client in a tiny `read_memory` adapter). New code should use the top-level import.

---

## Module: backends.device_lock

### `DeviceLock`
Cross-process exclusive lock for hardware devices using `fcntl.flock()`. The key difference from `PortLock`: `acquire()` is blocking with a timeout, so multiple agents queue for the same device.

```python
from c64_test_harness import DeviceLock, DeviceLockTimeout

# Preferred: structured diagnostics on timeout.
lock = DeviceLock("<device>")
try:
    lock.acquire_or_raise(timeout=120.0)
except DeviceLockTimeout as e:
    # str(e) is a diagnosed-state message; e.holder_pid / e.pid_alive /
    # e.lockfile_age_seconds / e.device_reachable_rest are the fields.
    raise
try:
    ...
finally:
    lock.release()

# Bool API (legacy) is still supported and unchanged.
lock = DeviceLock("<device>")
if lock.acquire(timeout=30.0):
    try:
        ...
    finally:
        lock.release()
```

- `__init__(device_host, lock_dir=None, *, heartbeat_interval=15.0, allow_nested=False)` -- `heartbeat_interval` is the cadence (seconds) at which a daemon thread bumps the lockfile mtime while held, so queue-aware waiters see this holder as "progressing". `None`/`0`/negative disables the heartbeat (rarely useful outside unit tests that need deterministic mtime control).
- `acquire(timeout=None, *, progress_window=60.0, on_wait=None) -> bool` -- `timeout=None` resolves to `$U64_DEVICE_LOCK_TIMEOUT`, else 30 s (`DEFAULT_ACQUIRE_TIMEOUT`); an explicit value wins. `on_wait(elapsed, holder_pid, lockfile_age, queue_depth)` is called from the waiting thread alongside the periodic progress log line (an exception from it abandons the wait). Blocking acquire (polls with LOCK_NB every 0.1s). Writes JSON metadata (PID, timestamp, device_host). Verifies inode after flock. Starts the heartbeat thread on success.
  - **Queue-aware semantics (default).** `timeout` bounds time spent waiting on **wedged or dead** holders only. A live holder whose lockfile mtime is within `progress_window` seconds is "progressing"; the waiter's deadline is reset on every poll iteration. With the heartbeat, healthy holders stay "progressing" indefinitely. Pass `progress_window=None` for legacy hard-timeout behavior.
  - **Optional `watchdog` wakeup.** When the optional `c64-test-harness[notify]` extra is installed (`watchdog>=3.0`), queued acquirers wake on lockfile fs-events instead of waiting the full poll interval. The release path emits a cooperative `os.utime(lockfile)` so other waiters wake immediately. The 100 ms polling backstop is preserved for kernel-released flocks (`kill -9` holders where `release()` never ran and no fs-event fires).
- `acquire_or_raise(timeout=None, *, progress_window=60.0, on_wait=None) -> None` -- Wraps `acquire()` and raises `DeviceLockTimeout` on timeout with structured diagnostics (holder PID, liveness, lockfile age, REST reachability). Prefer this over `acquire()` for live tests.
- `release()` -- Release flock and stop the heartbeat thread. Does NOT delete lockfile (inode race safety, same as PortLock). Touches lockfile mtime via `os.utime` to wake `watchdog`-based waiters cooperatively (best-effort).
- `read_info() -> dict | None` -- Read metadata without locking (diagnostics).
- `queue_depth -> int | None` -- Property, lazily computed. Number of **live** waiters currently blocked in `acquire()` for this device (holder not counted). `0` = empty queue; `None` = unobservable (sidecar path unreadable). Read-only: never touches the flock.
- `peek_queue_depth(device_host, lock_dir=None) -> int | None` -- Class method; same semantics as `queue_depth` but needs no instance and no lock — the pre-flight "should I even try to queue?" check for CI bots. Mechanism: each waiter registers an intent file in a `<lockfile>.queue/` sidecar directory before blocking (removed on exit from `acquire()`); dead-PID entries are excluded and garbage-collected, so crashed waiters don't inflate the count.
- `cleanup_stale(lock_dir=None) -> int` -- Class method; removes lockfiles from dead PIDs.
- `held_by_this_process(device_host, lock_dir=None) -> bool` -- Class method; whether *this OS process* holds the device lock (dict lookup — no filesystem, no network) or has joined a lock shell's hold (#661), which is verified afresh on every call (`ps` walk + lockfile probe). Backs the advisory check below.
- `foreign_holder(device_host, lock_dir=None) -> dict | None` -- Class method; metadata for **another live process** holding the device, else `None`. Liveness comes from a non-blocking shared `flock` probe, not the lockfile contents, so the leftover lockfile `release()` keeps is correctly reported as "not held".
- `allow_nested=True` (constructor) -- acquire joins an existing hold by this same process (refcounted) instead of blocking on the flock, and (#661) a hold of a verified ancestor lock shell (`C64U_LOCK_PID` is the lockfile's live holder and an ancestor; default lock dir only) instead of queueing behind it: joining processes take turns on `<lockfile>.join`, every lock question of a joined process is re-verified (a shell that let go stops its child at the next one; an operation in flight is not interrupted), and the flash and persistence gates (`flash_firmware`, `save_config_item_to_flash`, `save_time_zone_to_flash`) refuse a join and need a flock this process took (`enable_ftp_service`, a RAM-only write, accepts a fresh-verified join). A wait for the join turn that runs out while the shell still holds returns `False` after one WARNING (it never queues behind the shell). A process tree under a lock shell gets one joined process at a time: a joined process must not spawn another process that takes the lock while it still holds its join. An unverifiable `C64U_LOCK_PID` claim logs a WARNING once and the acquire queues. For re-entering the library while already holding the lock — a pytest fixture holding it while the test calls `create_manager()`. Default `False` keeps two in-process `DeviceLock` instances contending exactly as two processes do. Two worker threads sharing a device are concurrent users, not nested ones: don't use it there.
- `.device_host` / `.held` properties
- Context manager support

Lockfiles at `device-<key>.lock`, where the key is the sanitised, normalised, alias-folded host (a listed device is `uid-<unique_id>`; see the alias map above), in the same directory as PortLock (`/tmp/c64-test-harness-{uid}/` unless `$XDG_RUNTIME_DIR` is set); `device_lock_path(host)` gives the path. Kernel auto-releases locks on process exit (crash-safe).

### `DeviceLockTimeout(TimeoutError)`
Raised by `DeviceLock.acquire_or_raise()` and by `_LockedU64Manager.acquire()` (i.e. `create_manager(backend="u64", ...)`) on lock-acquire timeout. Exported from the top-level package.

Fields:
- `.device_host: str`
- `.holder_pid: int | None` — PID from the lockfile metadata, or None if unreadable.
- `.pid_alive: bool | None` — whether the holder PID is still alive (`os.kill(pid, 0)`).
- `.lockfile_age_seconds: float | None` — seconds since the lockfile mtime was last bumped.
- `.device_reachable_rest: bool | None` — quick `GET /v1/version` probe (3 s budget); `True` on 2xx, `False` on connection/timeout failure, `None` if the probe was skipped.
- `.timeout: float` — the timeout passed to `acquire_or_raise`.
- `.progress_window: float | None`

`str(e)` produces one of four stable diagnosed-state phrases — "queued behind live, progressing PID X" / "holder PID X is alive but the lockfile hasn't been touched in Ns; holder may be wedged" / "stale lock from dead PID X; will be cleaned on next acquire — retry" / "no holder metadata found" — suffixed with "; device REST API responsive" or "; device REST API unreachable". See PATTERNS § "Pattern 9a: Queueing for the U64" for the worked example, branch table, and anti-patterns.

**When to use:** `UnifiedManager` uses `DeviceLock` automatically for U64 backends. Use directly only when creating `Ultimate64Transport` outside of `UnifiedManager` (e.g., in pytest fixtures for live tests).

### `advisory_lock_check(device_host, operation, *, lock_dir=None, logger=None)`
Advisory enforcement of the shared-device contract (issue #136). Called by `Ultimate64Client` before every non-GET request and by `SocketDMAClient` before every destructive opcode; call it directly only when adding a new transport that mutates a device.

- This process holds the lock, or the holder is this process's own verified lock shell (#590) → silent.
- Nobody holds it → `DEBUG` line. **Single-user flows never see a warning.**
- Another live process holds it → `WARNING` naming the holder PID, once per holder (not once per request).
- `U64_REQUIRE_DEVICE_LOCK=1` → raises `DeviceLockContentionError` instead, before the request goes out.

Filesystem-only (one `open` + one non-blocking `flock` + one small read), never networked, and swallows its own errors — an advisory check must never be why a device call fails.

### Unlocked-client notice and device identity
- `warn_unlocked_client(device_host, *, what="device client", lock_dir=None, logger=None) -> bool` -- called when a client is built while this process holds no `DeviceLock` for the host: one WARNING per process and host naming the lockfile, True if it warned. Unlike `advisory_lock_check` it needs no foreign holder to be visible (the lane that collided in #194 took no lock at all). Silent when this process holds the lock, when a verified lock shell holds it (the shell check reads the default lock dir, not `lock_dir`), for an already-warned host, inside `suppress_unlocked_warning`, or when the notice is off. Never raises.
- `unlocked_warning_enabled() -> bool` -- the notice is on unless `UNLOCKED_WARNING_ENV` (`U64_UNLOCKED_CLIENT_WARNING`) is `0` / `false` / `no` / `off`; read at call time. `REQUIRE_DEVICE_LOCK_ENV` is the name of `U64_REQUIRE_DEVICE_LOCK` (`1` / `true` / `yes` / `on` makes `advisory_lock_check` raise instead of warn).
- `bound_device_id(host, *, normalize=None) -> str | None` -- the upper-case `unique_id` the offline alias map binds `host` to, else `None` (a `uid-<id>` spelling passes through; `uid-` alone is `None`). Local configuration only: no device traffic, no lock; a broken alias file raises `DeviceAliasConfigError`. The bench scripts use it to pick their `bench.toml` table.

### `DeviceLockContentionError(RuntimeError)`
Raised by `advisory_lock_check` under `U64_REQUIRE_DEVICE_LOCK=1`. Fields: `.device_host`, `.holder_pid`. Deliberately **not** an `Ultimate64Error` subclass — a caller that blanket-catches device errors to retry must not swallow it, because the fix is to acquire the lock, not to retry.

### Live-test fixture: `device_lock_guard`
Autouse fixture in `tests/conftest.py`. Holds the device lock around every `*_live.py` test for the host it resolves (module `_HOST`/`HOST`/`U64_HOST` attribute, else the `U64_HOST` env var), logging acquire and release to `c64_test_harness.tests.device_lock`. Non-live tests return immediately. `U64_DEVICE_LOCK_TIMEOUT` overrides the 300 s queue timeout. New live tests need no locking code of their own; a live test that still acquires its own `DeviceLock` must pass `allow_nested=True`.

---

## Module: backends.ultimate64_probe

### `ProbeResult` (frozen dataclass)
- `.host: str`, `.port: int`
- `.reachable: bool` -- True if all executed checks passed
- `.ping_ok: bool | None` -- None if skipped
- `.port_ok: bool | None` -- None if skipped
- `.api_ok: bool | None` -- None if skipped
- `.latency_ms: float | None` -- Fastest successful check
- `.error: str | None` -- Human-readable failure message, None on success
- `.write_ok: bool | None` -- `check_write=True` only: the PUT write path round-tripped (`None` when not asked)
- `.scratch_restored: bool | None` -- `check_write=True` only: whether `$0334-$033B` was put back (`False` is logged at WARNING)
- `.summary: str` -- One-line status string (property)

### Functions

- `ping_host(host, timeout=2.0) -> tuple[bool, float | None]` -- ICMP ping via subprocess
- `check_port(host, port=80, timeout=2.0) -> tuple[bool, float | None]` -- TCP connect
- `check_api(host, port=80, timeout=3.0, password=None) -> tuple[bool, dict | None]` -- GET /v1/version
- `probe_u64(host, port=80, password=None, ping_timeout=2.0, tcp_timeout=2.0, api_timeout=3.0, skip_ping=False, skip_api=False, check_write=False, request=None) -> ProbeResult` -- Full probe, fail-fast. `check_write=True` adds a zero-cost query-string `PUT writemem` round trip of 8 bytes at `$0334` (inverse written, read back, restored), reported as `ProbeResult.write_ok` (`None` when not asked; `reachable` stays reads-only; PUT path only, not POST — #241). `request` is the injectable HTTP sender for that check.
- `is_u64_reachable(host, port=80, password=None) -> bool` -- Quick boolean check

**Fail-fast:** If ping fails, TCP and API checks are skipped. If TCP fails, API is skipped.

**Integration:** `Ultimate64InstanceManager.acquire()` calls `probe_u64(..., skip_api=True)` before creating a transport. Unreachable devices are rotated to the end of the pool and the next device is tried. If all devices fail, raises `Ultimate64PoolExhaustedError` with collected probe errors.

### Error message examples
- `"U64 at <device> unreachable (ping failed, timeout 2.0s)"`
- `"U64 at <device> port 80 not responding (TCP connect failed, timeout 2.0s)"`
- `"U64 at <device> API not responding (GET /v1/version failed: <reason>)"`

---

## Module: backends.ultimate64_manager

### `Ultimate64InstanceManager`
Pool-based manager for multiple Ultimate 64 devices. Analogous to `ViceInstanceManager` but allocates from a fixed device list. Thread-safe with blocking acquire.
```python
from c64_test_harness import (
    Ultimate64Device, Ultimate64InstanceManager, Ultimate64PoolExhaustedError,
)

devices = [Ultimate64Device(host="10.0.0.10"), Ultimate64Device(host="10.0.0.11")]
with Ultimate64InstanceManager(devices, acquire_timeout=30.0) as mgr:
    with mgr.instance() as inst:
        inst.transport  # Ultimate64Transport
        inst.device     # Ultimate64Device
        inst.pid        # Always None (hardware)
```

### `Ultimate64Device` (frozen dataclass)
- `.host: str`, `.password: str | None`, `.port: int` (default 80), `.timeout: float` (default 10.0), `.name: str`
- `.label -> str` — human-readable name (falls back to host)

### `Ultimate64Instance`
- `.device: Ultimate64Device`, `.transport: Ultimate64Transport`, `.pid -> None`
- `.stop()` — close transport (idempotent)

### Exceptions
- `Ultimate64ManagerError` — base class
- `Ultimate64PoolExhaustedError` — all devices busy or unreachable

---

## Module: backends.u64_socket_dma

The SocketDMA write fast path is opt-in (`transport.socket_dma = True`, default off); a write must lie wholly within `$0000-$FFFF`. Without it, use `write_bytes` / `run_prg_via_sys` for bulk data.

Binary "SocketDMA" command channel on TCP port 64, distinct from REST. Covers capabilities REST lacks (keyboard inject, REU write, raw reset, DMA load/jump) and is the transport behind the `Ultimate64Transport.socket_dma` bulk-write fast path. Wire format: 2-byte LE opcode + 2-byte LE length + payload; mostly fire-and-forget (no reply — confirmation is the connection staying open), so pair every write with a read-back where correctness matters. Commands on one connection are serviced strictly in order, so a replying command (IDENTIFY) doubles as a completion barrier — `reu_write` does this by default, and the transport's `DMAWRITE` bulk-write fast path finishes with the same barrier before its tail read-back sanity check. A 3.15 build closed a connection idle for >1 s (`SO_RCVTIMEO` in `socket_dma.cc`; measured on a 3.15 build (2026-09-05); two 3.15a development builds did not close an idle connection (2026-12-14, #647)), so `SocketDMAClient(..., idle_reconnect=IDLE_RECONNECT_SECONDS)` (0.8 s; `None` disables) reopens a reused connection before the first command after such a gap — `idle_reconnects` counts them, `idle_seconds` reports the current gap. On the C64 Ultimate the service ships disabled (enable Network Settings → "Ultimate DMA Service"); present on the bench U64E (issue #223, measured on a fork build), untested on 3.14 builds. Both classes are package-root exports.

### `SocketDMAClient(host, port=64, password=None, timeout=5.0, *, idle_reconnect=0.8)`
Context manager — `with` opens one connection reused across commands; outside `with`, each call opens/closes its own (slow for chains; every connect re-authenticates when a network password is set).
- `identify() -> dict` — `{"title": "*** C64 Ultimate (V1.49) 1.1.0 ***"}`-style; cheap protocol/liveness probe
- `dma_write(address, data)` — raw memory write (opcode 0xFF06), no autostart; payload ≤ 65535 bytes/command
- `dma_load(address, data, run=False)` — PRG-style load (0xFF01), `run=True` → DMARUN (0xFF02) autostart
- `dma_jump(address)` — 0xFF09
- `reu_write(offset, data, *, sync=True)` — 0xFF07; 24-bit LE offset, ≤16 MB REU space; chunks transparently at `REU_WRITE_MAX_CHUNK` (65 532) data bytes/command. `sync=True` ends with an in-band IDENTIFY completion barrier — REUWRITE has no per-command ack and the C64U fw 1.1.0 drains large bursts erratically (0.4–19 s live-measured for 96 KiB), so without the barrier an immediate read-back sees stale contents; each command's send and the barrier's recv scale their timeouts with payload size. No REST readback exists on any firmware — extraction goes through the snapshot staging window (issue #134, wired).
- `inject_keys(text)` — 0xFF03; firmware DMAs into the 10-byte keyboard buffer
- `reset()` — 0xFF04; recoverable, menu-equivalent
- `authenticate()` — 0xFF1F; required first on password-protected devices (fw 3.12+)
- Raises `Ultimate64Error` on connect/send/recv failure

### `SocketDMAIdentifyUDP`
- `identify(host="<broadcast>", timeout=2.0, port=64, probe=b"json") -> list[dict]` — static; UDP/64 discovery, one dict per responding device; JSON reply with `probe=b"json"`, else `"<echo>,<hostname>,<menu_header>"`. Governed by the separate "Ultimate Ident Service" config item on the C64U (TCP identify works even with it disabled).

---

## Module: sid

### `SidFile`
Parsed PSID/RSID file with all header fields and the raw bytes.
```python
from c64_test_harness import SidFile

sid = SidFile.load("tune.sid")        # or SidFile.from_bytes(raw)
sid.name          # str — title from header
sid.author        # str
sid.songs         # int — number of sub-tunes
sid.init_addr     # int — 6502 init entry point
sid.play_addr     # int — 6502 play entry point (0 = uses IRQ)
sid.c64_data      # bytes — just the 6502 code/data
sid.effective_load_addr  # int — resolved load address
sid.song_is_60hz(0)      # bool — True if CIA-timed (60 Hz)
```

### `build_test_psid(load_addr=0x1000, init_code=b"", play_code=b"", name="TEST", author="HARNESS", released="2026", version=2, songs=1) -> bytes`
Build a minimal PSID v2 binary for testing.

### Exceptions
- `SidError` — base
- `SidFormatError` — parse failure (bad magic, truncated header, etc.)

---

## Module: sid_player

Cross-backend SID playback dispatcher.

- `play_sid(transport, sid, song=0, stub_addr=0xC000)` — dispatches to VICE or U64 based on transport type
- `play_sid_vice(transport, sid, song=0, stub_addr=0xC000)` — VICE: loads SID data, installs IRQ stub, calls init via `jsr()`
- `play_sid_ultimate64(transport, sid, song=0)` — U64: uses native `POST /v1/runners:sidplay` endpoint
- `stop_sid_vice(transport)` — restores KERNAL IRQ vector ($EA31) on VICE
- `build_vice_stub(play_addr, stub_addr=0xC000) -> bytes` — builds 18-byte IRQ installer + wrapper
- `DEFAULT_STUB_ADDR = 0xC000`
- `SidPlaybackError` — raised on dispatch or execution failure

**Key gotcha:** After `jsr()` installs the stub/runs init, the play routine's PC must jump back to BASIC warm-start (`JMP ($A002)`). `play_sid_vice` sets PC explicitly rather than relying on whatever `jsr()` leaves behind; before `preserve_state` that was load-bearing, since the CPU would otherwise run into stale NOPs or hit BRK, resetting IRQ vectors and killing playback. It is now belt and braces, and still correct.

---

## Module: backends.render_wav

Headless VICE audio capture to WAV files.

### `render_wav(prg_path, out_wav, duration_seconds, sample_rate=44100, mono=True, pal=True, config=None, timeout=None) -> RenderResult`
Launch VICE with `-sounddev wav`, run for the specified duration via `-limitcycles`, write WAV.

### `RenderResult` (dataclass)
- `.wav_path: Path`, `.pid: int | None`, `.exit_code: int`
- `.duration_seconds: float`, `.cycles: int`, `.sample_rate: int`

### Constants
- `PAL_CLOCK_HZ = 985248`
- `NTSC_CLOCK_HZ = 1022727`

---

## Module: backends.render_wav_u64

Capture SID audio from Ultimate 64 hardware to WAV via UDP audio stream.

### `capture_sid_u64(client, sid, out_wav, duration_seconds, song=0, sample_rate=48000, listen_port=11001, ...) -> U64CaptureResult`
End-to-end: configure U64 audio stream destination, play SID, capture UDP packets, write WAV.

### `U64CaptureResult` (dataclass)
- `.wav_path: Path`, `.duration_seconds: float`, `.sample_rate: int`
- `.total_samples: int`, `.packets_received: int`, `.packets_dropped: int`, plus the sequence-tracking, fill and `payloads_discarded` fields listed under `CaptureResult` below, same meanings

---

## Module: backends.u64_audio_capture

Low-level UDP audio stream receiver for Ultimate 64.

### `AudioCapture`
Background-thread UDP receiver.
```python
from c64_test_harness import AudioCapture

cap = AudioCapture(port=11001, sample_rate=48000)
cap.start()
# ... play SID, wait ...
result = cap.stop(wav_path="output.wav")  # -> CaptureResult
```

### `CaptureResult` (dataclass)
- `.wav_path: Path`, `.duration_seconds: float`, `.sample_rate: int`
- `.total_samples: int`, `.packets_received: int`, `.packets_dropped: int`, `.packets_reordered: int` (packets that arrived behind the highest sequence seen, #205; **one per packet since #430** — it counted backward steps before, so `[0,5,1,2,3,4,6]` read 1 and now reads 4; a late packet un-counts its drop and fills its own slot, a duplicate — same number already received, identical PCM — is discarded, so neither is a drop or shifts the index), `.sequence_resyncs: int` (restarted counter — including one over byte-identical PCM, recognised when the re-sent run continues past its own numbers while still behind the highest number, or when more than `MAX_HELD_DUPLICATES` (8) of them arrive, with the held packets kept — a forward loss ≥ 32,768, or a packet ≥ 1024 late; appended where it arrived; the over-late case overcounts `packets_dropped` by about its lateness; residuals in `backends/_stream_seq.py`)
- `.packets_filled: int`, `.fill_fraction: float`, `.filled_frame_ranges: tuple[(start_frame, frame_count), ...]` — each lost packet is 768 zero bytes (192 frames) at its own position (#410); zeros are not signal, so bound the fraction or skip the ranges
- `.nonstandard_payloads: int` — datagrams whose PCM is not 768 B; while any fill exists this voids the fill's timing
- `.payloads_discarded: int` — packets that arrived and were counted in `packets_received` but whose PCM never reached the WAV: held re-sent runs decided to be duplicates, both mid-capture and at `stop()`. `packets_received` == packets in the WAV + `payloads_discarded` − `packets_filled` (the filled packets are in the WAV but were never received; before #410 nothing was filled and the term was zero). A true duplicate's PCM is a *correct* discard, so non-zero is not by itself a fault — but a silent counter restart discards real audio here while `packets_dropped`, `sequence_resyncs` and `time_base_intact` all read clean, so assert on it when a capture's completeness matters (#443 round 3; residuals in `backends/_stream_seq.py`)
- `.time_base_intact: bool` — every drop filled at a trusted length (no unfilled drop, no `sequence_resyncs`, no nonstandard payload when anything was filled); not "nothing lost" — that is `packets_dropped == 0`. Before #410 (and on #430 alone) gaps were concatenated and this was `packets_dropped == 0`; a result without `packets_filled` never padded. Deliberately **not** affected by `payloads_discarded`
- `.sample_rate_exact: Fraction | None` — the rate the capture was actually timed at (e.g. the NTSC `2109375/44` Hz, see `docs/sid_audio.md`)

`U64CaptureResult` carries every `CaptureResult` field, `payloads_discarded` included (#505), so `capture_sid_u64` and `capture_u64_audio` results can be bounded the same way

### `write_wav(path, pcm_data, sample_rate=48000, channels=2, sample_width=2) -> Path`
Write raw PCM data to a WAV file.

### Constants
- `DEFAULT_AUDIO_PORT = 11001`
- `DEFAULT_SAMPLE_RATE = 48000`
- `CHANNELS = 2` (stereo)
- `SAMPLE_WIDTH = 2` (16-bit)
- `coherent_block_cycles(samples) -> int` -- the phi2 cycle count spanning exactly `samples` audio samples (`samples * 64 / 3`), so a measurement block starts and ends on a sample boundary; `samples` must be a positive multiple of 3 (`ValueError` otherwise, because a nearly coherent block is the failure it prevents).
- Exact rate constants (`fractions.Fraction`): `NTSC_COLOR_CARRIER_HZ` (39375000/11), `NTSC_PHI2_HZ` (11250000/11), `U64_NTSC_AUDIO_RATE_HZ` (2109375/44, about 47940.34 Hz, not 48000) and `PHI2_CYCLES_PER_AUDIO_SAMPLE` (64/3). NTSC only; no PAL constant is published because it is unmeasured.

---

## Module: backends.u64_debug_capture

Cycle-accurate 6510/VIC bus trace capture from U64 debug stream over UDP.

**Rate cap — read this before designing any turbo-speed test that relies on the trace.** The U64E FPGA emits the debug stream at a fixed rate of **~1.02M entries/sec** (2,842-2,843 UDP packets/sec on the NTSC U64E at 1 MHz, wired host, #432 — consistent with one entry per NTSC phi2 cycle: a rate match, 360 entries/packet, n=3, Debug Stream Mode presumed at default 6510 Only, not recorded) regardless of CPU turbo speed. This matches the native 6510 rate at 1 MHz, so at 1 MHz the trace is essentially complete. At higher turbo speeds you get a **uniformly sampled 1/N view** of the real bus (1/4 of cycles at 4 MHz, 1/48 at 48 MHz). Turbo speed itself adds no sequence gaps at any speed, because the rate limit is at the source, not in the UDP path. **`packets_dropped` is not zero in general** (#424): the bench's own loss ran 0.4-45% of packets per 1 s capture, placed at the host's Wi-Fi downlink, load-dependent, with a small device-side residual not excluded (#356). Drop to 1 MHz for the capture window with `restore_speed_defaults(client)` if you need a complete trace (`set_turbo_mhz(client, 1)` also runs at 1 MHz but writes `Turbo Control = Manual`, which is off its default — #365); turbo-speed capture is only sound for uniform-sample aggregate statistics (PC-hit distribution, frequency maps). Measurement lives in `tests/test_u64_debug_stream_speed_live.py`.

### `BusCycle` (frozen dataclass)
Parsed 32-bit bus cycle entry. Properties:
- `.is_cpu -> bool` / `.is_vic -> bool` — PHI2 clock phase
- `.is_read -> bool` / `.is_write -> bool` — R/W# line
- `.address -> int` — 16-bit address bus
- `.data -> int` — 8-bit data bus
- `.irq -> bool`, `.nmi -> bool` — True when asserted (active-low firmware signals at bits 26/25 inverted).
- `.ba -> bool` — True when bus is available to the CPU (active-HIGH at bit 27; **NOT** inverted). Fixed in PR #125 (0ff4e15); earlier harness versions read bit 28 incorrectly.
- `.game -> bool`, `.exrom -> bool` — cartridge control lines (active-low bits 30/29 inverted).
- `.cart_rom_active -> bool` — True when at least one cartridge ROM line is asserted (firmware-derived `not (ROMH# AND ROML#)` at bit 28, active-HIGH; the firmware already applies the negation). Preferred name introduced in PR #125. `.rom` is preserved as a backwards-compatible alias for the same bit.
- `.raw -> int` — original 32-bit word

### `DebugCapture`
Background-thread UDP receiver. Same pattern as `AudioCapture`.
```python
from c64_test_harness import DebugCapture

cap = DebugCapture(port=11002)
cap.start()
# ... run code on the C64 ...
result = cap.stop()  # -> DebugCaptureResult

for cycle in result.trace:
    if cycle.is_cpu and cycle.is_write and cycle.address == 0xD020:
        print(f"Border color write: {cycle.data}")
```

Accumulates raw bytes in the recv loop; parses into `BusCycle` objects on `stop()` for performance at ~32 Mbps.

**Classmethod constructor for per-routine stream refresh:**
- `DebugCapture.with_fresh_fpga(client, *, capture_kwargs=None, reboot_settle_seconds=12.0) -> DebugCapture` -- Calls `client.reboot()` — a C64-level reset with cartridge/REU re-init, not a firmware or FPGA reboot, despite this helper's name (issue #269) — sleeps `reboot_settle_seconds` (default 12.0s, matches `recover()`'s reboot-settle), then constructs and returns a fresh `DebugCapture` instance with `**(capture_kwargs or {})` forwarded to `__init__` (e.g. `port`, `multicast_group`, `max_bytes`, `filter`). Caller still has to call `.start()`. It exists for the UDP-rate degradation seen under sustained workload (issue #81), where `reboot()` restored delivery and a soft `reset()` did not — a remedy that helped, not a diagnosis: **that the FPGA emitter is the cause is unverified (#431)**, since the host's Wi-Fi downlink reproduces the same signature with no FPGA involved. Never calls `poweroff()`.

### `DebugCaptureResult` (dataclass)
- `.trace: list[BusCycle]`, `.duration_seconds: float`
- `.packets_received: int`, `.packets_dropped: int`, `.total_cycles: int`, `.packets_reordered: int` (datagrams that arrived behind the highest sequence seen, one per datagram, #430: a late one un-counts its drop and its cycles are appended in arrival order; a duplicate — same number already received, identical payload — has its cycles discarded), `.sequence_resyncs: int` (same meaning as on `CaptureResult`), `.payloads_discarded: int` (datagrams received whose cycles never reached the trace — held re-sent runs decided to be duplicates, both mid-capture and at `stop()`; `packets_received` == datagrams in the trace + this. An upper bound on datagrams of lost time rather than lost content, and not a gate: a genuine retransmission is a correct discard. Same meaning and same caveats as on `CaptureResult`)

### Constants
- `DEFAULT_DEBUG_PORT = 11002`
- `ENTRIES_PER_PACKET = 360`

### Debug stream modes (constants in `backends.ultimate64_helpers`, also package-root exports; set via the config helpers below)
- `DEBUG_MODE_6510 = "6510 Only"` — 6510 CPU cycles only
- `DEBUG_MODE_VIC = "VIC Only"` — VIC access cycles only
- `DEBUG_MODE_6510_VIC = "6510 & VIC"` — interleaved, distinguished by `cycle.is_cpu`
- `DEBUG_MODE_1541 = "1541 Only"` — 1541 drive CPU
- `DEBUG_MODE_6510_1541 = "6510 & 1541"` — interleaved

---

## Module: backends.u64_video_capture

VIC-II video frame capture from U64 video stream over UDP.

### `VideoFrame` (frozen dataclass)
An assembled frame with 1-byte-per-pixel color indices (0-15).
- `.frame_number: int`, `.width: int`, `.height: int`
- `.pixels: bytes` — `width × height` bytes, VIC-II color indices
- `.pixel_at(x, y) -> int` — color at position
- `.row(y) -> bytes` — one row of pixel data

### `VideoCapture`
Background-thread UDP receiver. Assembles packets into complete frames.
```python
from c64_test_harness import VideoCapture, VIC_PALETTE

cap = VideoCapture(port=11000)
# Multicast: join towards the device (#399, received on a wired host); the
# default INADDR_ANY join lets the kernel pick (the VPN here, which WARNs).
#   VideoCapture(port=11000, multicast_group="239.0.1.65",
#                device_host=client.host)     # or multicast_interface=<this host's address on the device's segment>
cap.start()
# ... wait for frames ...
result = cap.stop()  # -> VideoCaptureResult

for frame in result.frames:
    # Check border color at a known border pixel
    color_idx = frame.pixel_at(10, 10)
    r, g, b = VIC_PALETTE[color_idx]
```

PAL: 384×272 @ 50fps (68 packets/frame). NTSC: 384×240 @ 60fps. 4-bit packed pixels (2 per byte, low nibble first).

### `VideoCaptureResult` (dataclass)
- `.frames: list[VideoFrame]`, `.duration_seconds: float`
- `.packets_received: int`, `.packets_dropped: int`
- `.frames_completed: int`, `.frames_dropped: int`
- `.packets_reordered: int` — datagrams that arrived behind the highest sequence number seen (late, held or resync), one per datagram (#442)
- `.sequence_resyncs: int` — backward steps the tracker could not repair (restarted counter, forward loss ≥ 32768, a datagram past the 1024-packet reorder window)
- `.payloads_discarded: int` — datagrams held as possible duplicates and then decided to be duplicates; a true duplicate is a correct discard, so non-zero is not by itself a fault
- `.stale_packets: int` — late datagrams whose frame was already finalised; their lines are lost (`packets_dropped` stays 0 — the datagram did arrive; the frame counts in `frames_dropped`, finalised with a hole or without its end marker, #452)
- `.stop_tail_packets: int` — datagrams sent after `stream_video_stop` took effect, set aside unapplied: the U64E sends the rest of the frame in flight with sequence, frame and line all 0 (#452). A frame without its end marker counts in `frames_dropped` and never reaches `.frames`

### `VIC_PALETTE`
Tuple of 16 `(R, G, B)` tuples — standard VIC-II colors (index 0=black, 1=white, ..., 15=light grey).

### Constants
- `DEFAULT_VIDEO_PORT = 11000`

---

## Data Streams Configuration

Config helpers for the "Data Streams" category (in `ultimate64_helpers`).

### Functions
- `get_data_streams_config(client) -> dict[str, str]` — read all stream config items
- `set_stream_destination(client, stream_type, destination)` — set default dest for `"video"`, `"audio"`, or `"debug"`
- `get_debug_stream_mode(client) -> str` — current debug stream mode
- `set_debug_stream_mode(client, mode)` — set mode (validates against `DEBUG_MODES`)

### Constants
- `DEBUG_MODES` — tuple of 5 valid mode strings
- `CAT_DATA_STREAMS = "Data Streams"` — config category name

---

## Module: uci_network

Ultimate Command Interface (UCI) socket-level TCP/UDP networking for U64 Elite. Registers at `$DF1C-$DF1F`; firmware handles TCP/IP via lwIP. **Every builder and helper accepts `turbo_safe: bool = False`** — set to `True` on real U64E at speeds ≥ 4 MHz. See `docs/uci_networking.md` and Pattern 11 in `PATTERNS.md`.

### High-level helpers (take a `C64Transport`)
- `uci_probe(transport, *, timeout=10.0, turbo_safe=False) -> int` — returns `0xC9` if UCI present
- `uci_get_ip(transport, *, timeout=10.0, turbo_safe=False) -> str` — dotted-quad IP
- `uci_get_interface_count(transport, *, timeout=10.0, turbo_safe=False) -> int`
- `uci_tcp_connect(transport, host, port, *, timeout=10.0, turbo_safe=False) -> int` — returns socket handle
- `uci_udp_connect(transport, host, port, *, timeout=10.0, turbo_safe=False) -> int`
- `uci_socket_write(transport, socket_id, data, *, timeout=10.0, turbo_safe=False) -> None` -- `data` must be at most 892 bytes (`SOCKET_WRITE_MAX_BYTES`; empirical firmware ceiling, theoretical 893 truncates by one byte on the wire). For UDP, one call == one datagram (no firmware coalescing). Larger payloads must be split into multiple calls; each emits its own datagram. See `docs/uci_networking.md § Datagram size limits`. The cost depends on the grade (since #294). All four writes go through `transport.write_memory`, which splits anything over the threshold into PUT-sized pieces unless the cached grade says `writemem_post_safe is True`. So on a leak-prone or unknown grade (the C64U) a call costs **no** `/Temp` attachment. On a post-safe grade the 176-byte routine is one POST, plus a second when the payload exceeds the threshold, and that firmware collects them. Calling `client.write_mem` directly bypasses the chunking and POSTs on any grade. Driving the same protocol C64-side from an uploaded PRG costs only the upload; see PATTERNS § "`/Temp` attachment hygiene".
- `uci_socket_read(transport, socket_id, max_len=255, *, timeout=10.0, turbo_safe=False) -> bytes` — `max_len` above `NET_MAX_SOCKET_READ` (1472) raises `ValueError`; up to 253 it drains one reply block, above that every Data More block (#420); returns only the payload; `b""` when nothing is queued; a handle the target does not own raises `UCISocketNotOwnedError`. Refused locally with `ValueError`, before any write: anything above 893 when the cached `uci_socket_read_multiblock` grade is `False` or missing (the C64U on 1.1.0, pre-3.15, an unprobed client), and exactly 894 when it is `None` (a build reporting the bare "3.15": upstream #802 is in the public v3.15 but not in the release-candidate commit that began the line, and both report "3.15"; without it an 894-byte reply never drains; "3.15a" and later grade `True`, #644). 895 and up stay allowed on a `None` grade: firmware without #802 answers `82,PARAMETER(S) OUT OF RANGE`, which returns `b""` with a WARNING and records `False`; a whole reply above 893 records `True`. A multi-block reply shorter than its header raises `UCISocketReadTruncatedError` (`.data` holds what arrived)
- `uci_socket_close(transport, socket_id, *, timeout=10.0, turbo_safe=False) -> None`
- The four `uci_tcp_listen_*` calls below raise `UCIError`: upstream firmware defines no listener commands and answers `21,UNKNOWN COMMAND`.
- `uci_tcp_listen_start(transport, port, *, timeout=10.0, turbo_safe=False) -> None`
- `uci_tcp_listen_state(transport, *, timeout=10.0, turbo_safe=False) -> int` — NOT_LISTENING / LISTENING / CONNECTED / BIND_ERROR / PORT_IN_USE (no handle argument)
- `uci_tcp_listen_socket(transport, *, timeout=10.0, turbo_safe=False) -> int`
- `uci_tcp_listen_stop(transport, *, timeout=10.0, turbo_safe=False) -> None`
- `uci_status_peek(transport, *, timeout=10.0, turbo_safe=False) -> int` -- runs a short UCI routine (typed `SYS` at a BASIC prompt, code in the harness's `$C000` block, 6510 reset on timeout, `UCIInterfaceAbsentError` pre-check on an Ultimate) whose only UCI access is one read of the status register `$DF1C`, so it does not wait on the UCI (bit 7 DATA_AV, bit 6 STAT_AV, bits 5:4 STATE, bit 3 ERROR, bit 0 CMD_BUSY). `uci_wedge_probe(transport, *, samples=4, sample_interval=0.25, timeout=10.0, turbo_safe=False) -> UciWedgeProbeResult` takes `samples` (>= 2) peeks and returns `UciWedgeProbeResult(samples, classification, recommendation)`: `"idle"`, `"busy_transient"`, or `"wedged"` (STATE or CMD_BUSY set in every sample; `reset()` / `reboot()` will not clear it, a power-cycle is needed). `recommendation` is `None` when idle.
- `NET_CMD_GET_LISTENER_SOCKET` (`0x15`) and `NET_CMD_TCP_LISTENER_STOP` (`0x13`) are the net-target command codes behind `uci_tcp_listen_socket` and `uci_tcp_listen_stop`.
- `uci_control_command(transport, cmd, params=b"", *, timeout=10.0, turbo_safe=False, allow_unlisted=False) -> UCIControlReply(command, status, data)` (#594; run once on a device, 2026-11-29, n=1, Ultimate 64 Elite: identify returned `00,OK` / `CONTROL TARGET V1.1`; on firmware without GideonZ/1541ultimate#1167 a command that acts on the tape recorder must not follow a capture or cancel made over a Remote Menu session that has closed, #1166): one command to the control target (`TARGET_CONTROL` = 4) through the same routine and `$C000-$C3FF` block; returns the status string and reply bytes whatever the status says (`.status_code`, `.ok` = status starts `00`). Before anything is sent: `UCILockError` (a `UCIError`) unless this process holds the device's `DeviceLock` (or is the child of a verified lock shell, #582) and the transport is an `Ultimate64Transport`; `ValueError` for a non-byte, or for any command but `CTRL_CMD_IDENTIFY` (`$01`) unless `allow_unlisted is True` (another truthy value is refused). What the other control-target commands do to the machine and the firmware is not established by this harness: with `allow_unlisted=True` they are the caller's responsibility. Needs the Command Interface enabled (enables nothing; `UCIInterfaceAbsentError` from the `$DF1D` pre-check) and a BASIC prompt; do not send it while disk or tape I/O is in progress (#573). Zero `/Temp` through the transport; a reply longer than 255 bytes raises `UCIError` (the command has run); a timeout resets the 6510 like every routine
- `uci_reu_load(transport, *, timeout=120.0, turbo_safe=False) -> UCIReuReply(command, status, transferred, message)` / `uci_reu_save(...)` (#607; source-read at GideonZ/1541ultimate 9709c50b2; run on one device, an Ultimate 64 Elite on that build, 2026-11-30, n=2, 128 KB REU; not on a C64 Ultimate, released firmware or another size): control-target `LOAD_REU` (`$08`, `CTRL_CMD_LOAD_REU`) / `SAVE_REU` (`$09`, `CTRL_CMD_SAVE_REU`). The command names no file: the firmware uses the `REU Preload Image` config item (31 characters), from `REU Preload Offset` to `REU Size`. `transferred` is the firmware's byte count; a short file loads short with `00,OK`. A save first deletes `<name>.bu` and renames an existing target to it. `UCIReuError` (`.status_code` 84 REU not enabled, 85 file cannot be opened, 86 offset not below size, 81; `.result`, `.message`) on a failure status; `UCILockError` without the `DeviceLock` (or a verified lock shell). Zero `/Temp`. Builders: `build_reu_load(code_addr=0xC000, turbo_safe=False)`, `build_reu_save(...)`
- `reu_save_to_file(transport, path, *, timeout=None, turbo_safe=False, keep_file=False) -> bytes` / `reu_load_from_file(transport, path, data, *, ...) -> UCIReuReply` (#607; run on an Ultimate 64 Elite and on C64 Ultimate hardware, 3.15a development builds based on upstream master, every REU size 128 KB-16 MB with times; not on released firmware or with a non-zero offset; `timeout=None` means `reu_file_timeout(REU size)` = `max(120, 60 + 10*MiB)` s, for the firmware's command only, not the FTP transfer; the REC does not carry across a 512 KB line, split transfers there, `_rec_transfer` refuses a crossing): the whole REU to or from `/<volume>/<directory>/<name>.<ext>` (at most `REU_IMAGE_PATH_MAX` = 31 characters, existing directory, never `/Temp` or `/Flash`, extension required and not `.bu`, no `~` in the name). Writes `REU Preload Image` with a read-back and puts the entry value back; moves the file with `storage_get_file` / `storage_put_file` and deletes it unless `keep_file`. Refuses (`Ultimate64ReuFileError`) unless `RAM Expansion Unit` is `Enabled` and `REU Preload Offset` is `0 KB`, when data is longer than the REU, or when a byte count is not the expected one; save refuses (`FileExistsError`) when the target or `reu_backup_path(path)` exists, each asked for by name with `MLST` so a hidden file counts (residual: a name that is another file's 8.3 short-name alias is not found by the check; by source the firmware's delete and rename do not find it either and the create fails with status 85, so nothing is destroyed; not measured, and `~` is refused as extra caution). Enables nothing (`set_reu`, `enable_uci`, `enable_ftp_service` are the caller's). A file is left in place when the command started and did not answer (timeout, interrupt, REST error), for a save as for a load. `extract_reu_contents` uses the save by default on an Ultimate (`extract_reu_via_file`; its own entry says what it does to the C64 and when it falls back). See `docs/uci_networking.md` § "The REU to and from a file"
- `REU_EXTRACT_DIR` (`"c64h-reu"`) -- the work directory, directly below the chosen volume, that the file path of `extract_reu_contents` creates (and removes again only if it created it and it is empty); short because the config item holding the file name takes 31 characters.
- `get_uci_enabled(client) -> bool` / `enable_uci(client)` / `disable_uci(client)` — config-side helpers, take an `Ultimate64Client`. Bodyless config PUTs (`set_config_items`), so they cost no `/Temp` attachment on any firmware
- `UCIInterfaceAbsentError(identifier, cartridge_preference=None)` — a `UCIError`, exported at the package root (PR #394, #359). On an `Ultimate64Transport`, `_execute_uci_routine` reads the UCI identifier at `$DF1D` before every routine: one bodyless GET, so zero `/Temp` cost on any firmware. If the byte is not `$C9`, it raises before anything is written or typed, instead of timing out at the sentinel. Attributes: `identifier` (the byte read) and `cartridge_preference` (the item's current value from one more bodyless GET, or `None` if that read failed). The usual cause is `Cartridge Preference` = External (see SKILL pitfall 15); the harness never changes it for you. `uci_probe` does not pre-check (`check_identifier=False`), because reporting the identifier is its job. Other transports skip the read. A `$C9` shows only that the slot is on the bus; it does not rule out a STATE-bit wedge (`uci_wedge_probe`)

### 6502 code builders (return raw bytes — `load_code()` + `jsr()`)
All address arguments default to the `$C000` UCI block (`code_addr=0xC000`, data `$C100`, `resp_addr=0xC200`, `status_addr=0xC300`, `resp_len_addr=0xC3F0`, `stat_len_addr=0xC3F2`, `sentinel_addr=0xC3FE`, `error_addr=0xC3FF`); `turbo_safe` is a plain keyword, not keyword-only. Host/socket arguments are the RAM addresses the high-level helpers write the value to, not the value itself.
- `build_uci_probe(result_addr=0xC200, sentinel_addr=0xC3FE, code_addr=0xC000, turbo_safe=False) -> bytes`
- `build_uci_command(target=3, cmd=2, params=b"", resp_addr=..., status_addr=..., resp_len_addr=..., stat_len_addr=..., error_addr=..., sentinel_addr=..., code_addr=..., turbo_safe=False, *, count_reply_overflow=False) -> bytes` — `count_reply_overflow=True` (#594) makes the reply drain count past its 256-byte page into the high byte of the length word, 3 bytes longer (5 with `turbo_safe`), default layout unchanged; a `target` with the no-reply bit (`$80`) raises `ValueError`, since every routine waits for a reply after the push (#486); with `turbo_safe=True` the builder still emits a fifth `params` byte (515 B), but at the default `$C000` that routine reaches the `$C200` reply area and `_execute_uci_routine` refuses it, so 4 is the practical limit
- `build_get_ip(result_addr=0xC200, ..., turbo_safe=False) -> bytes`
- `build_tcp_connect(host_addr=None, port=80, result_addr=0xC200, ..., turbo_safe=False) -> bytes` — `host_addr` holds the NUL-terminated hostname; `None` resolves to `$C100` for a plain routine and `$C500` for a turbo one (a turbo routine covers `$C100`); an explicit address inside the emitted routine raises `ValueError` (#322)
- `build_udp_connect(host_addr=None, port=53, ..., turbo_safe=False) -> bytes` — `host_addr` as for `build_tcp_connect`
- `build_socket_write(socket_id_addr=None, data_addr=None, data_len_addr=None, status_addr=0xC300, ..., turbo_safe=False) -> bytes` — `None` resolves to `$C100` / `$C101` / `$C1FF` for a plain routine and `$C403` / `$C500` / `$C87C` for a turbo one; an explicit socket id, data start or either length byte inside the emitted routine raises `ValueError` (#346)
- `build_socket_read(socket_id_addr=None, result_addr=None, max_len=255, actual_len_addr=0xC3F0, ..., turbo_safe=False, multi_block=None) -> bytes` — `socket_id_addr=None` resolves to `$C100` for a plain routine and `$C403` for a turbo one; an explicit address inside the emitted routine raises `ValueError` (#322). `multi_block=None` picks the multi-block drain when `max_len > 255` (#420); `result_addr=None` is `$C200` single-block, `$C500` multi-block
- `build_socket_close(socket_id_addr=None, ..., turbo_safe=False) -> bytes` — `socket_id_addr` as for `build_socket_read`

### Fence tuning (public constants)
- `UCI_FENCE_OUTER = 5` — outer-loop iterations (minimum: 3)
- `UCI_FENCE_INNER = 100` — inner-loop iterations (minimum: 122 at OUTER=3)
- `UCI_PUSH_SETTLE_ITERS = 0xFF` — post-`PUSH_CMD` settle iterations

### Register + protocol constants
- Registers: `UCI_DEVICE_REG`, `UCI_CONTROL_STATUS_REG`, `UCI_CMD_DATA_REG`, `UCI_RESP_DATA_REG`, `UCI_STATUS_DATA_REG`
- Status bits: `BIT_DATA_AV`, `BIT_STAT_AV`, `BIT_ERROR`, `BIT_CMD_BUSY`
- States: `STATE_BITS`, `STATE_IDLE`, `STATE_BUSY`, `STATE_LAST_DATA`, `STATE_MORE_DATA`
- Commands: `CMD_PUSH`, `CMD_NEXT_DATA`, `CMD_ABORT`, `CMD_CLR_ERR`
- Targets: `TARGET_DOS1`, `TARGET_DOS2`, `TARGET_NETWORK`, `TARGET_CONTROL`
- Control-target commands: `CTRL_CMD_IDENTIFY` (`0x01`)
- Net commands: `NET_CMD_IDENTIFY`, `NET_CMD_GET_INTERFACE_COUNT`, `NET_CMD_GET_NETADDR`, `NET_CMD_GET_IPADDR`, `NET_CMD_SET_IPADDR`, `NET_CMD_TCP_CONNECT`, `NET_CMD_UDP_CONNECT`, `NET_CMD_SOCKET_CLOSE`, `NET_CMD_SOCKET_READ`, `NET_CMD_SOCKET_WRITE`, `NET_CMD_TCP_LISTENER_START/STOP`, `NET_CMD_GET_LISTENER_STATE/SOCKET`
- Queue limits: `DATA_QUEUE_MAX`, `STATUS_QUEUE_MAX`
- Listener states: `NOT_LISTENING`, `LISTENING`, `CONNECTED`, `BIND_ERROR`, `PORT_IN_USE`
- ID: `UCI_IDENTIFIER = 0xC9`

### Exceptions
- `UCIError` — raised on protocol/timeout/error-bit conditions
- `UCIReuError` — a `UCIError` (#607): `uci_reu_load` / `uci_reu_save` ran and the firmware answered a failure status (`.status`, `.status_code`, `.result`, `.message`)
- `Ultimate64ReuFileError` — an `Ultimate64Error` (#607): `reu_save_to_file` / `reu_load_from_file` refused the device's configuration, or a byte count, file length or config put-back did not add up
- `UCILockError` — a `UCIError` (#594): `uci_control_command` was refused before anything was sent, for want of the `DeviceLock` or of an `Ultimate64Transport`
- `UCISocketNotOwnedError` — a `UCIError`, exported at the package root (#492): `uci_socket_read` / `uci_socket_write` / `uci_socket_close` named a handle the network target does not own (`EBADF`; #428). Since #808 a **C64 reset closes every UCI socket** — `client.reset()` (measured on the U64E at bce4535e, `TestSocketLifetime`) and so the same `machine:reset` that `_execute_uci_routine` issues after a routine timeout — so open a new handle after one. The firmware also drops a handle when a read returns 0 (a TCP peer closed it, or a zero-length UDP datagram arrived; that read returns `b""`), so the next call on it raises

---

## Module: bridge_ping

Bridge networking helpers — two VICE instances on a host bridge (macOS `feth` + `bridge10`, or Linux TAP + `br-c64`) talking L2 + IP + ICMP via CS8900a. See Pattern 8 in `PATTERNS.md`.

### High-level orchestrators (own the wall-clock deadline in Python; **VICE-only** — they drive the 6510 with `jsr()`)
- `run_ping_and_wait(transport, *, tx_frame, rx_buf, result_addr, identifier, sequence, tx_frame_buf, timeout_s=5.0, peek_addr=..., consume_addr=..., arp=True) -> int` — returns `0x01` on matched reply, `0xFF` on timeout. `arp=True` (default, #218) first transmits an ARP request derived from `tx_frame`'s source MAC / source IP / destination IP through the same buffer; `ValueError` if `tx_frame` is not IPv4 — pass `arp=False` to send it raw.
- `run_icmp_responder(transport, *, rx_buf, my_ip, result_addr, timeout_s=5.0, peek_addr=..., consume_addr=..., my_mac=None) -> int` — reply to any echo request addressed to `my_ip`; with `my_mac` also answers ARP requests for `my_ip` while waiting (re-polls on `RESULT_ARP_REPLY_SENT`)

### Frame + code builders
- `build_echo_request_frame(src_mac, dst_mac, src_ip, dst_ip, identifier=0x1234, sequence=1, payload=b"PING_FROM_C64") -> EchoRequest` — pass `.frame` (padded to 60 bytes, word-aligned) as `tx_frame`
- `build_arp_request_frame(src_mac, src_ip, target_ip) -> bytes` — broadcast "who has *target_ip*" (#218); `ARP_FRAME_LEN` = 60 bytes, RFC 826 at ip65's `ap_*` offsets. Feed to `build_bridge_tx_code` or `arp_frame_buf=` below
- `build_arp_reply_frame(src_mac, src_ip, target_mac, target_ip) -> bytes` — unicast reply; the host-side twin of what the responders emit
- `parse_arp(frame) -> ArpPacket | None` — `None` unless ethernet/IPv4 ARP (accepts the unpadded 42-byte packet). Both builders raise `ValueError` on a MAC/IP of the wrong length
- `build_bridge_tx_code(load_addr, frame_buf, frame_len, result_addr, *, allow_odd_frame_len=False, drain_first=False, drain_status_addr=None)` — package-root alias of `bridge_ping.build_tx_code`; transmit a pre-built frame via CS8900a (159-180 B since #487's skip phase, 199-223 with `drain_first=True`, so over 128 — upload through `load_code`, which chunks on a leak-prone grade). `frame_len` must be even and 2..1514 unless `allow_odd_frame_len=True`; `drain_first=True` SkipNows the queued RX frames first (#303), `allow_odd_frame_len=True` accepts an odd length (#438, measured on silicon). Result `0x04` means `Rdy4TxNOW` never asserted; its measured cause on silicon is a TX buffer starved by unread RX frames (#303, provoked), unprovoked `0x04`s are attributed to it, and #234 is inferred to be the same state
- `build_rx_peek_code(...)` — bounded peek into RX FIFO (drives orchestrator polling)
- `build_rx_echo_reply_code(...)` — full-routine echo-reply match (legacy, virtual-cycle timing)
- `build_read_and_match_echo_reply_code(...)` — read a pending frame, match against expected reply
- `build_read_and_respond_echo_request_code(..., my_mac=None)` — read request, respond with reply in one pass; with `my_mac` an ARP request for `my_ip` is answered and the result is `RESULT_ARP_REPLY_SENT` (`0x03`, re-poll)
- `build_ping_and_wait_code(..., arp_frame_buf=None, arp_frame_len=None)` — legacy TX+RX combined, virtual-cycle timing; with `arp_frame_buf` the ARP frame there (length defaults to `ARP_FRAME_LEN`) is transmitted before the echo request in the same run, and the ARP reply is drained as a non-match (#218)
- `build_icmp_responder_code(..., my_mac=None)` — legacy responder, virtual-cycle timing; with `my_mac` answers ARP requests for `my_ip` while waiting, then keeps waiting for the echo
- ARP defaults (`None`) emit no ARP code (pinned by SHA-256 in `tests/test_cs8900a_arp.py`, re-taken when #487 added the TX skip phase). ARP on makes them larger — consume 738 B, responder 783 B, TOD responder 907 B, ping-and-wait 472 B, TOD ping 596 B — so size code windows accordingly. Proven under VICE and on the simulated chip (`tests/cs8900a_sim.py`). The ARP ping path has run on the U64E, on the pre-#487 routine (`tests/test_first_exchange_live.py`; #222 on 2026-09-05, #444/PR #458 on 2026-09-16); the responders' `my_mac` ARP answer is still unmeasured on hardware.
- Init helpers (blob = ends in `RTS`; inline = no `RTS`, prepend to a routine). All enable the RR clockport first.
  - `build_cs8900a_reset_code(load_addr, result_addr, *, mac=None, rxctl_value=CS8900A_RXCTL_VALUE, max_polls=65536) -> bytes` — SelfCTL RESET (`PP $0114` low byte `$40`), a bounded wait for it to self-clear, then re-init (clockport enable, `RxCTL`, the Individual Address when `mac` is given, `LineCTL |= SerRxON|SerTxON`). Stores `$01` at `result_addr` when the reset cleared and the chip was re-initialised, `RESULT_RESET_TIMEOUT` (`$05`) when it did not clear within `max_polls`. Cleared 10 of 10 starved chips on an Ultimate 64 Elite (5 at 1 MHz, 5 at 48 MHz, 2026-09-23; the starved TX state from unread RX frames, #303); a bare RX drain freed the next transmit 4 of 4, with one failure on the transmit after that.
  - `cs8900a_enable_inline_code()` — RxCTL = `CS8900A_RXCTL_VALUE`, then LineCTL |= SerRxON|SerTxON; everything a fresh chip needs
  - `cs8900a_rxctl_inline_code(value=CS8900A_RXCTL_VALUE)` / `cs8900a_rxctl_code()`
  - `cs8900a_linectl_or_inline_code(mask=CS8900A_LINECTL_ENABLE)` / `cs8900a_write_linectl_code(lo_value, hi_value)` / `cs8900a_read_linectl_code(dest_addr)`
  - `cs8900a_set_mac_inline_code(mac)` / `cs8900a_set_mac_code(mac)` — program the Individual Address (PP `0x0158-0x015D`) from the 6510; the only route that reaches a hardware cartridge (issue #209). `ValueError` unless `len(mac) == 6`.
- Constants (import from `c64_test_harness.bridge_ping`; not package-root exports): `CS8900A_RXCTL_VALUE = 0x0D85` (PromiscuousA|RxOKA|IndividualA|BroadcastA + regnum), `CS8900A_RXCTL_VALUE_IP65 = 0x0D05` (same, non-promiscuous — ip65's value), `CS8900A_TXCMD_VALUE = 0x00C9`, `CS8900A_RXEVENT_MASK = 0x0D`, `CS8900A_LINECTL_ENABLE = 0x00C0`. The low 6 bits of every CS8900a control register are the read-only register number (issue #207) — the old `0x00D8`/`0x00C0` only ever worked under VICE.

### TOD-timed variants (shippable on real C64 / U64E / VICE normal; NOT usable under VICE warp)
- `build_ping_and_wait_tod_code(..., deadline_tenths=50, *, arp_frame_buf=None, arp_frame_len=None)` — same ARP-first option as the counter variant `drain_first=True` (both ping builders, issue #222) SkipNows every frame already queued in the chip (at most `DRAIN_RX_MAX_FRAMES` = 8) before the first transmit — on silicon an exchange started over stale frames loses its reply (RxMISS +1); default `False` keeps the bytes identical.
- `build_icmp_responder_tod_code(..., deadline_tenths=50, *, my_mac=None)` — same ARP answer as the counter variant, against the same TOD deadline
- `build_rx_echo_reply_tod_code(...)`

### Dataclasses
- `EchoRequest` — `.frame`, `.identifier`, `.sequence`, `.payload`; what `build_echo_request_frame` returns
- `ArpPacket` — `.dst_mac`, `.src_mac`, `.opcode`, `.sender_mac`, `.sender_ip`, `.target_mac`, `.target_ip`, `.is_request`, `.is_reply`; what `parse_arp` returns. Package-root exports: `ArpPacket`, `build_arp_request_frame`, `build_arp_reply_frame`, `parse_arp`; `ARP_FRAME_LEN`, `RESULT_ARP_REPLY_SENT`, `ETHERTYPE_ARP` live in `c64_test_harness.bridge_ping`

**Test fixture:** `bridge_vice_pair` in `tests/conftest.py` brings up two VICE instances on `BRIDGE_NAME` (`bridge10` on macOS, `br-c64` on Linux), RR-Net mode, warp off, unique MACs, CS8900a initialised.

---

## Module: tod_timer

CIA1 TOD-based 6502 timeout helpers for **shippable C64 applications**. Works correctly on real C64, real U64 Elite (any turbo speed), and VICE normal. **NOT usable under VICE warp** — VICE TOD is virtual-CPU-clocked, not wall-clock (see gotcha #23 in `PATTERNS.md`).

Zero-page footprint: `$F0`-`$F5` (PATTERNS gotcha #22). `bridge_ping`'s frame reader no longer touches `$F1-$F4` (#208), so frame reads inside a TOD loop are safe; the counter-timed `bridge_ping` routines (`build_rx_peek_code`, the non-TOD ping/responder builders) use `$F0-$F2` as poll counters and must not be nested inside one.

### Builders
- `build_tod_start_code(load_addr) -> bytes` — reset CIA1 TOD to 00:00:00.0 and start it
- `build_tod_read_tenths_code(load_addr, result_addr) -> bytes` — store elapsed tenths (LE16) at `result_addr`; `$FFFF` if > 59.9s elapsed
- `build_poll_with_tod_deadline_code(load_addr, peek_check_snippet, result_addr, deadline_tenths) -> bytes` — poll a device-specific "ready?" snippet with a TOD deadline; returns result byte + timeout sentinel

### Constants
- `MAX_DEADLINE_TENTHS = 599` — 59.9s cap (CIA1 TOD minutes field trips after this)

---

## Module: poll_until

Host-side wall-clock polling helper. Works in BOTH VICE normal and VICE warp because the deadline lives in Python.

### `poll_until_ready(transport, code_addr, result_addr, *, timeout_s=5.0, batch_timeout_s=5.0) -> int`
Calls a pre-loaded 6502 peek routine at `code_addr` repeatedly via `jsr`. Between calls, zeroes `result_addr`, runs the peek, then reads back the result byte. Loops until:
- Result is `0x01` → success, returns `0x01`
- Result is any non-`0xFF` value → device-specific sentinel, returned as-is
- Wall-clock has passed `timeout_s` → returns `0xFF`

Caller is responsible for loading the peek routine before calling. The peek routine should be bounded (a few hundred 6502 cycles) — `build_rx_peek_code` is one example.

---

## Module: runner

Scenario-based sequential test runner with recovery functions.

### `TestRunner`
- `runner.add_scenario(name, run_fn, recovery_fn=None)` — `run_fn: () -> (bool, str)`, `recovery_fn: () -> bool`
- `runner.run_all() -> list[TestResult]`
- `runner.results -> list[TestResult]`
- `runner.all_passed -> bool`
- `runner.exit_code -> int`
- `runner.print_summary()`

### `TestScenario` — dataclass for a single scenario
### `TestResult` — dataclass with `.status: TestStatus` and metadata
### `TestStatus` — enum: `PASS`, `FAIL`, `ERROR`, `SKIP`

---

## Module: encoding

C64 character encoding tables. Imported as `c64_test_harness.encoding`.

### Screen codes
- `SCREEN_CODE_TABLE` — tuple of 256 unicode chars indexed by C64 screen code
- `screen_code_to_char(code) -> str`

### PETSCII
- `char_to_petscii(ch) -> int` -- raises `ValueError` for a character with no mapping
- `register_petscii(ch, code)` — extend the encoder with project-specific chars
- Named codes: `PETSCII_RETURN`, `PETSCII_HOME`, `PETSCII_CLR`, `PETSCII_DEL`, `PETSCII_F1/F3/F5/F7`, `PETSCII_CRSR_{DOWN,RIGHT,UP,LEFT}`, `PETSCII_RUN_STOP`
