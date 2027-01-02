# c64-test-harness Patterns & Gotchas

## Pattern 1: VICE Instance Management (MANDATORY)

**ALWAYS use `ViceInstanceManager`** for all tests — single-instance or parallel. This is the only safe way to manage VICE instances when multiple Claude agents may be running concurrently.

### Why ViceInstanceManager is mandatory

- **Port safety**: `ViceInstanceManager` uses `PortAllocator` internally with OS-level `bind()` + file-based `flock()` locks. The file lock eliminates the TOCTOU gap between closing the reservation socket and VICE binding to the port. Without it, another agent can steal the port during that window.
- **PID verification**: After VICE starts, the manager verifies via `lsof -iTCP:<port> -sTCP:LISTEN` (macOS) or `/proc/net/tcp` (Linux) that the correct process is listening. PID mismatches trigger a retry. A sudo-wrapped launch (macOS ethernet) often cannot be inspected by an unelevated `lsof`; the manager then logs a WARNING and skips the check rather than passing it silently.
- **Retry with backoff**: Failed acquisitions retry automatically (configurable `max_retries`, default 3) with exponential backoff.
- **PID tracking**: `inst.pid` reliably identifies your VICE process. Without it, agents resort to `pkill x64sc` which kills other agents' instances.
- **Binary transport creation**: `inst.transport` is a `BinaryViceTransport` pre-configured with the correct port. No manual construction needed. The manager uses a retry-connect pattern internally (TCP connect retries until VICE's binary monitor is ready).
- **Cleanup**: The context manager ensures VICE processes are stopped, file locks released, and ports freed, even on exceptions.

### Single-instance pattern

```python
import sys
from c64_test_harness import ViceConfig, ViceInstanceManager, Labels, wait_for_text, write_bytes

config = ViceConfig(prg_path="build/program.prg", warp=True, ntsc=True, sound=False)

with ViceInstanceManager(config=config) as mgr:
    inst = mgr.acquire()
    print(f"VICE PID={inst.pid}, port={inst.port}")

    transport = inst.transport  # BinaryViceTransport instance

    grid = wait_for_text(transport, "Q=QUIT", timeout=60.0, verbose=False)
    if grid is None:
        print("FATAL: Main menu did not appear")
        sys.exit(1)

    # Safety loop for jsr() (prevents crash when BASIC ROM is banked out;
    # only reachable now with preserve_state=False -- the default restore
    # parks PC elsewhere)
    write_bytes(transport, 0x0339, bytes([0x4C, 0x39, 0x03]))

    # ... run tests using transport ...

    mgr.release(inst)
```

### WRONG — never do this

```python
# WRONG: Manual PortAllocator — race conditions with parallel agents
allocator = PortAllocator(port_range_start=6511, port_range_end=6530)
port = allocator.allocate()
reservation = allocator.take_socket(port)
reservation.close()
config = ViceConfig(prg_path=PRG_PATH, port=port, ...)
with ViceProcess(config) as vice:
    transport = BinaryViceTransport(port=port)  # WRONG: manual transport

# WRONG: Default port — collides with other agents
config = ViceConfig(prg_path=PRG_PATH, port=6502, ...)
with ViceProcess(config) as vice:
    transport = BinaryViceTransport(port=6502)  # WRONG: hardcoded port
```

---

## Pattern 2: Direct-Memory Testing (jsr-based)

The fastest and most reliable pattern. Write data to memory, call assembly routines via `jsr()`, read results from memory. Bypasses the C64 UI entirely.

```python
def test_routine(transport, labels, input_data):
    """Generic pattern for testing any assembly routine via direct memory."""
    # 1. Write input data
    write_bytes(transport, labels["input_buffer"], input_data)
    write_bytes(transport, labels["input_length"], bytes([len(input_data)]))

    # 2. Call routine(s) — sequential jsr() calls work perfectly
    #    Binary transport stays connected between calls (no reconnection)
    jsr(transport, labels["routine_init"], timeout=5.0)
    jsr(transport, labels["routine_process"], timeout=10.0)
    jsr(transport, labels["routine_finalize"], timeout=5.0)

    # 3. Read output (CPU is paused after last jsr)
    result = read_bytes(transport, labels["output_buffer"], 32)
    return result
```

### Why sequential jsr() calls work
The binary transport maintains a persistent TCP connection. After `jsr()` returns the CPU is paused with its pre-call PC restored (see Common Gotchas § 3). The breakpoint is deleted, but the connection stays open and the CPU remains paused. The next `jsr()` writes a new trampoline and resumes — no reconnection needed.

### Probing a routine that may hang (`recover_on_timeout=True`)
By default a routine that never returns surfaces as a bare `TimeoutError` and leaves the boot in a bad state: the CPU is still spinning in the routine and the stack holds the trampoline's return frame (two bytes leaked per hang — a suite probing several hangs walks the stack down). To turn a hang into a result row and keep going in the same boot, opt in per call:

```python
from c64_test_harness import jsr, RoutineHung

try:
    jsr(transport, labels["fp_mod_inv"], timeout=90.0, recover_on_timeout=True)
    got = "returned"
except RoutineHung as e:          # subclass of transport TimeoutError
    got = "HANG/timeout"
    if not e.recovered:           # treat the boot as lost
        pytest.fail(f"hang at ${e.addr:04X} and recovery failed: {e.detail}")
# e.elapsed, e.hung_pc and e.detail are there for the row.
```

What recovery does: captures the register file (A, X, Y, SP, FL) before the call; on timeout reads the registers, restores that file in one command (SP drops the hung frames; FL undoes a `SEI` the routine executed, so later tests do not run with IRQs off), rewrites the five-byte trampoline at `scratch_addr` as `JSR scratch_addr+4; NOP; RTS` (the second `NOP` is never executed in a normal call — the breakpoint sits on the first — so it becomes the `RTS`; no byte outside `$0334-$0338` is touched), runs it with a short timeout and requires the CPU to stop at the post-`RTS` landing (`scratch_addr + 3`, `$0337` by default). `recovered=True` means that probe passed, not that it was assumed.

**Invariant it relies on:** the binary monitor services commands while the CPU spins — every command halts the machine at an instruction boundary and it stays halted between commands — so register and memory writes land inside a hung routine. Because the trampoline is rewritten while halted, a routine that scribbled over `$0334-$0338` *before* hanging is recovered fine. **Its limits** are the state it does not put back: the `$01` banking register, zero page, and the RAM IRQ/NMI/BRK vectors at `$0314-$0319`. A routine that hijacked `$0314` and hung with I clear makes the probe fail — `recovered=False` with the probe's landing PC in `detail`, never a silent success; a routine that banked RAM out under the trampoline or corrupted zero page leaves later tests to find out. A JAM opcode is reported as a `TransportError`, not a timeout, and recovery does not engage. Default behaviour (`recover_on_timeout=False`) is unchanged.

(Address naming: `$0334-$033B` is unused KERNAL RAM — that is where the default trampoline sits; the cassette buffer proper is `$033C-$03FB`.)

---

## Pattern 3: UI-Driven Testing

For testing user-facing flows (menu navigation, screen output, disk I/O).

`wait_for_text()` works correctly with binary transport -- it calls `resume()` between polls internally, so the C64 program continues updating the display while polling, and it resumes again in a `finally` when a screen read has halted the machine since the last resume, so every exit path leaves the machine running (the timeout path skips that last resume because its own loop already did it — issues #189/#190).

```python
def test_via_menu(transport, labels):
    # Navigate menu
    send_key(transport, "2")  # Select option 2
    grid = wait_for_text(transport, "ENTER TEXT", timeout=30.0, verbose=False)
    if grid is None:
        return False, "Menu prompt did not appear"

    send_text(transport, "HELLO WORLD")
    send_key(transport, "\r")

    # Wait for result. Wait on a string that appears ONLY on completion --
    # NOT on the menu banner, which never left the screen (see below).
    grid = wait_for_text(transport, "RESULT:", timeout=30.0, verbose=False)
    if grid is None:
        return False, "Operation did not complete"

    # Read result from memory.  NOTE: wait_for_text() leaves the CPU
    # RUNNING, so the program executes for a few milliseconds before this
    # read halts it again -- the read is no longer coincident with the
    # screen match.  If the routine overwrites its output buffer after
    # printing the needle, wait on a string it prints only once it is
    # idle, or halt explicitly before reading.
    result = read_bytes(transport, labels["output"], 32)
    return True, f"Got: {result.hex()}"
```

### Never wait on a string that is already on screen

`wait_for_text()` checks the current screen first, so a needle that is
already visible **returns immediately and waits for nothing**. Using a
persistent menu banner as an "operation finished" signal is a false
completion signal, and it fails in a way that looks like a dropped keypress:

```python
send_key(transport, "F")                    # start a long operation
wait_for_text(transport, "Q=QUIT")          # BUG: banner was never off screen
send_key(transport, "J")                    # arrives mid-operation
```

The `J` *is* delivered — it lands in the KERNAL buffer at `$0277`/`$C6`
correctly. But the program is still busy, and most menu code flushes
pending keys when it redraws (`LDA #$00 / STA $C6`), so the keypress is
discarded with no error and no screen change. Symptoms that follow from
this and mislead the diagnosis:

- A settle delay before the next poll does not help — the key is already gone.
- Sending a throwaway key first "unsticks" it, which looks like a
  keyboard-buffer quirk but only works because it delays the real key
  until the program is listening again.
- The same key works fine from a freshly-booted menu.

This was diagnosed in issue #138 and reproduced on a minimal GETIN menu
program: a plain busy loop drops nothing, and the symptom only appears
once the key is sent mid-operation against a menu that flushes on
re-entry. It is not a VICE quirk and not a harness/`send_key` bug.

Wait on a **transition** instead:

- a string that appears only on completion (a result value, a `DONE` marker), or
- the in-progress indicator first, then poll until it disappears, or
- a memory-based completion flag the program sets (see "Verify Program
  Startup via Code Bytes" for why memory beats screen text for this).

---

## Pattern 4: Parallel Test Execution

For running many tests across a pool of VICE instances. `ViceInstanceManager` handles all port allocation and PID tracking.

```python
from c64_test_harness import ViceInstanceManager, ViceConfig, Labels, wait_for_text, write_bytes
from concurrent.futures import ThreadPoolExecutor, as_completed

config = ViceConfig(prg_path="build/program.prg", warp=True, ntsc=True, sound=False)

with ViceInstanceManager(config=config) as mgr:
    num_workers = 4
    instances = []
    for i in range(num_workers):
        inst = mgr.acquire()
        print(f"Worker {i}: VICE PID={inst.pid}, port={inst.port}")
        instances.append(inst)

    # Wait for all instances to boot
    for inst in instances:
        wait_for_text(inst.transport, "Q=QUIT", timeout=60.0, verbose=False)
        write_bytes(inst.transport, 0x0339, bytes([0x4C, 0x39, 0x03]))

    # Distribute work
    def worker(wid, transport):
        # ... run tests ...
        return wid, passed, failed

    with ThreadPoolExecutor(max_workers=num_workers) as pool:
        futures = {pool.submit(worker, i, inst.transport): i
                   for i, inst in enumerate(instances)}
        for fut in as_completed(futures):
            wid, passed, failed = fut.result()

    for inst in instances:
        mgr.release(inst)
```

---

## Pattern 5: Cross-Validation (Direct + UI)

Run the same test through both paths to catch bugs in either:

```python
def cross_validate(transport, labels, message):
    input_bytes = message.encode("ascii")

    # Direct path
    direct_result = sha256_direct(transport, labels, input_bytes)

    # After the direct test the CPU is paused inside whatever was running.
    # Return to BASIC through the warm start before typing RUN (see
    # "Program State After jsr()" below); a bare resume() continues the
    # running program, which ignores the typing. STUB is the 4-byte
    # scratch address chosen there.
    transport.write_memory(STUB, bytes([0x58, 0x6C, 0x02, 0xA0]))   # CLI ; JMP ($A002)
    goto(transport, STUB)
    wait_for_stable(transport, timeout=5.0)
    send_text(transport, "RUN")
    send_key(transport, "\r")
    wait_for_text(transport, "Q=QUIT", timeout=60.0, verbose=False)

    # UI path
    enter_text_and_hash(transport, message)
    ui_result = read_bytes(transport, labels["sha256_hash"], 32)

    # Python reference
    reference = hashlib.sha256(input_bytes).digest()

    assert direct_result == ui_result == reference
```

---

## Pattern 6: Process Block Isolation

Test a single processing step (e.g., one SHA-256 block) without the full pipeline:

```python
def test_process_block(transport, labels, block_data):
    # Write block data BEFORE init (init doesn't touch the block buffer)
    write_bytes(transport, labels["sha256_block"], block_data)

    # Initialize state
    jsr(transport, labels["sha256_init"], timeout=5.0)

    # Call process_block directly (skipping update/padding logic)
    jsr(transport, labels["sha256_process_block"], timeout=10.0)

    # Finalize (copy internal state to output)
    jsr(transport, labels["sha256_final"], timeout=5.0)

    return read_bytes(transport, labels["sha256_hash"], 32)
```

---

## Pattern 7: Test Runner Structure with `run_all_tests.py` Integration

To add a new test suite to the parallel runner:

1. Create `tools/test_<name>_direct.py` with a `run_tests(transport, labels, iterations, cross_validate)` function
2. Define a `worker_run(wid, transport, labels, batches)` if using custom distribution
3. In `run_all_tests.py`, add to `ALL_REQUIRED_LABELS` and the `suites` list
4. Use `_import_test_module("test_<name>_direct")` for lazy loading

---

## Pattern 8: Ethernet / CS8900a Bridge Networking

For testing C64 networking code with the CS8900a ethernet cartridge. Two VICE instances share a host L2 link and talk to each other via L2 + IP + ICMP — no host NAT is involved. The primary platform is macOS (`feth(4)` peers + the `pcap` driver, unelevated with the patched `vice-eth` build, under `sudo` with stock VICE); Linux (TAP devices + Linux bridge + `tuntap`) is supported but its last passing run on Linux was 2026-04-10 (the two-VICE demo, 10/10), and `ViceConfig(ethernet=True)` aborts x64sc at launch there (seen on Ubuntu 26.04 arm64, 2026-12-27; other releases not tried; `docs/development.md`). Tests MUST dispatch through `tests/bridge_platform.py` constants — never hardcode `feth*` / `bridge10` / `pcap` or `tap-c64-*` / `br-c64` / `tuntap`.

```python
from bridge_platform import IFACE_A, ETHERNET_DRIVER   # tests/bridge_platform.py (tests/ on sys.path)

config = ViceConfig(
    prg_path="build/network_app.prg",
    warp=True,                       # OK — the orchestrators are wall-clock-driven
    ethernet=True,                   # Enable CS8900a
    ethernet_mode="rrnet",           # RR-Net (the default) — matches ip65 and the physical cart
    ethernet_interface=IFACE_A,      # feth0 on macOS, tap-c64-0 on Linux
    ethernet_driver=ETHERNET_DRIVER, # pcap on macOS, tuntap on Linux
)
```

On macOS, build the patched VICE once with `./scripts/build-vice-eth.sh`: it enables the pcap driver when you can open a `/dev/bpf*` node read-write (`x64sc -features` reports `RAWNET_BPF_PERMISSIONS yes`), and the harness prefers it and launches it as you. With stock VICE, `ViceProcess` wraps the x64sc launch with `sudo -n` whenever the pcap driver is in play: stock VICE admits that driver only when `archdep_rawnet_capability()` (`geteuid()==0`) holds, and `chmod o+rw /dev/bpf*` changes nothing it looks at. Unelevated the launch is refused with `ViceElevationRequiredError` rather than allowed to SIGSEGV. You need a NOPASSWD sudoers entry naming the **exact** x64sc path you launch, symlink form and all (`/opt/homebrew/bin/x64sc`, not its Cellar target — sudoers matches the literal path); the error tells you the entry to add. See `docs/development.md` § "macOS (Homebrew)", step 7 "Passwordless sudo for bridge lifecycle". Linux's `tuntap` driver is ungated and needs no elevation.

A build without raw-network support starts and answers the binary monitor while attaching **no** BPF device, so CS8900 register assertions pass against pure emulation with zero host traffic. `resolve_vice_executable()` refuses such a binary up front via `x64sc -features` (`ViceEthernetBinaryError`), and `probe_vice_pcap_ok()` demands a real BPF attach, read with `bpf_attached_interfaces()` (`netstat -B`) — never `lsof`, which returns nothing for a root-owned VICE. Homebrew's x64sc is **not** such a build: `-features` reports `HAVE_RAWNET yes` / `HAVE_PCAP yes`. Use the PATH binary and leave `$VICE_ETHERNET_BIN` unset; it is an override, not a requirement.

`ViceInstanceManager` auto-generates unique MACs (`02:c6:40:xx:xx:xx`) per instance and programs the CS8900a Individual Address registers after connect — no manual MAC handling needed.

### Use the `bridge_vice_pair` fixture for two-VICE tests

```python
# tests/conftest.py already provides this (a module-scoped generator fixture):
def bridge_vice_pair():
    # Yields (transport_a, transport_b): two VICE instances on IFACE_A/IFACE_B,
    # RR-Net mode, warp=False, at BASIC READY, CS8900a initialised
    # (clockport + RxCTL + LineCTL), MACs BRIDGE_MAC_A / BRIDGE_MAC_B programmed.
    # Skips when x64sc is not on PATH or an interface is missing.
    ...
```

Skip-gate pattern for bridge tests — check all three interfaces through the dispatch module before running:

```python
from bridge_platform import IFACE_A, IFACE_B, BRIDGE_NAME, SETUP_HINT, iface_present

missing = [n for n in (IFACE_A, IFACE_B, BRIDGE_NAME) if not iface_present(n)]
if missing:
    pytest.skip(f"bridge down ({', '.join(missing)} missing); {SETUP_HINT}")
```

The emulated C64s answer on `.2` and `.3` of `10.0.65.0/24` (host `.1`); `C64_BRIDGE_SUBNET` (first three octets) moves the range when another rig on the machine already owns it (`tests/bridge_platform.py` `BRIDGE_SUBNET`). The setup scripts still assign the host `10.0.65.1` themselves.

Host setup lives in three scripts per platform:

- macOS: `scripts/setup-bridge-feth-macos.sh`, `teardown-bridge-feth-macos.sh`, `cleanup-bridge-feth-macos.sh`
- Linux: `scripts/setup-bridge-tap.sh` (ran on 26.04 arm64, 2026-12-27), `teardown-bridge-tap.sh`, `cleanup-bridge-networking.sh` (both last run 2026-04-10, changed since)

Invoke them directly (`sudo -n scripts/setup-bridge-feth-macos.sh`), never as `sudo bash <script>`: the NOPASSWD rule matches the script path, not `bash`. A bench may instead install root-owned copies in `/usr/local/libexec/c64-harness/` (this one does, with `sha256:<hex> … ""` rules: no arguments), and the harness then runs those: resolve the path with `bridge_platform.resolve_bridge_helper(name, repo_root)` rather than hardcoding `scripts/` (`C64_BRIDGE_HELPER_DIR` overrides).

On macOS the setup script pairs `feth0` <-> `feth1` via `ifconfig feth0 peer feth1` and creates `bridge10` for the precondition + the host `10.0.65.1` address, but deliberately leaves the feth peers OUT of `bridge10`. The feth peer relation IS the L2 link; adding them as bridge members creates a second forwarding path that empirically caused asymmetric B->A reply drops. The setup script `deletem`s any stale peer-membership idempotently. The feth pair and `bridge10` may be shared with other rigs on the machine: tearing them down removes them for everyone.

Cleanup of orphaned VICE processes uses the port-range-scoped `scripts/cleanup_vice_ports.py` — NEVER `pkill x64sc`. Since #517 a launcher killed by a signal no longer orphans its x64sc (a watchdog sidecar terminates it, matching PID and start time, never the name); `ViceProcess.detach()` opts out.

### macOS gotcha — drain the CS8900a RX FIFO before each expect-RX phase

libpcap over BPF sets `BIOCSSEESENT=1` when `pcap_set_promisc(1)` is on, so on macOS the sender's own pcap handle receives its own outbound broadcast frames back as inbound. The CS8900a in promiscuous mode queues those into its RX FIFO, so any test that TX's a broadcast then later RX's on the same transport will read its own just-sent frame first.

Reference implementation in `tests/test_ethernet_bridge.py`:

- `_build_drain_rx_code` / `_drain_cs8900a_rx` — 6502 routine that drains any queued CS8900a RX frames before each receive phase (primary defence; a no-op on Linux, where TAP does not loop TX back). The shipped builders have their own equivalent: `drain_first=True` on `build_tx_code` and the ping builders (`_emit_drain_rx`).
- `_build_rx_code(..., expected_src_mac=...)` — optional src-MAC filter (defence in depth): any frame that slips past the drain with a non-matching src MAC is treated as non-matching and drained on the fly.

ICMP tests (`test_bridge_ping.py`, `test_bridge_ping_tod.py`) are not affected because they address frames unicast to the peer's MAC and rely on the CS8900a's built-in Individual Address filter to discard self-echoes. Only broadcast TX-then-RX-on-same-transport tests need the drain.

### RR-Net mode is required (not TFE)

RR-Net (`ethernet_mode="rrnet"`, the default; written as `EthernetCartMode=1` into the `-addconfig` rc) is required: its register layout matches ip65's `cs8900a.s` and the physical RR-Net cartridge. Under TFE, TX-after-RX and full ICMP round trips fail (PR #44).

### RR-Net register map (base $DE00)

| Address | Register | Purpose |
|---------|----------|---------|
| `$DE00` | ISQ | Interrupt status queue |
| `$DE01` bit 0 | Clockport enable | **MUST be set before any CS8900a access** |
| `$DE02` | PPPtr | PacketPage Pointer |
| `$DE04` | PPData | PacketPage Data |
| `$DE08` | RTDATA | RX/TX data port |
| `$DE0C` | TxCMD | TX command |
| `$DE0E` | TxLen | TX frame length |

### Use the orchestrators — don't hand-roll TX/RX

The harness ships high-level helpers that own the wall-clock deadline in Python and call bounded 6502 peek bursts. These work in BOTH VICE normal and warp mode — and **only on VICE**: every call goes through `jsr()`, which `Ultimate64Transport` cannot do. On hardware use the TOD variants below with `run_subroutine` (see "Hardware RR-Net on the U64").

```python
from c64_test_harness import (
    build_echo_request_frame, build_ping_and_wait_code,
    build_icmp_responder_code, run_ping_and_wait, run_icmp_responder,
)

# Layout (same as tests/test_bridge_ping.py): peek routine at $C000 (the
# default peek_addr, 64 B), consume routines at $C200 (up to 738 B since #487), the
# result byte at $C1F0, TX frame at $C500, RX frame at $C700 (small ping
# frames; widen the gap for bigger ones).  Never put result_addr on the
# default consume_addr ($C100): run_ping_and_wait loads the routine there,
# then zeroes the result byte before the jsr — a $00 (BRK) over the
# routine's first opcode.  $C400-$CAC1 is also uci_network's socket-write
# and multi-block read scratch (see docs/memory_safety.md); RR-Net and UCI
# never run in the same test, but don't reuse this layout alongside
# uci_socket_write or uci_socket_read.
PEEK_ADDR, CONSUME_ADDR, RESULT_ADDR = 0xC000, 0xC200, 0xC1F0
TX_FRAME_BUF, RX_FRAME_BUF = 0xC500, 0xC700

# One side: send ICMP echo, poll for the reply
echo = build_echo_request_frame(
    src_mac=mac_a, dst_mac=mac_b, src_ip=ip_a, dst_ip=ip_b,
    identifier=0x1234, sequence=1, payload=b"ping",
)   # -> EchoRequest; the wire bytes are echo.frame (padded to 60)
result = run_ping_and_wait(
    transport_a, tx_frame=echo.frame, rx_buf=RX_FRAME_BUF,
    result_addr=RESULT_ADDR, identifier=echo.identifier, sequence=echo.sequence,
    tx_frame_buf=TX_FRAME_BUF, timeout_s=5.0,
    peek_addr=PEEK_ADDR, consume_addr=CONSUME_ADDR,
)   # arp=True (default): ARPs for dst_ip first, through the same TX buffer
# result: 0x01 on reply match, 0xFF on wall-clock timeout,
# 0x04 (RESULT_TX_NOT_READY) if the chip never became ready to transmit

# Other side: reply to any echo request addressed to us
result = run_icmp_responder(
    transport_b, rx_buf=RX_FRAME_BUF, my_ip=ip_b,
    result_addr=RESULT_ADDR, timeout_s=5.0,
    peek_addr=PEEK_ADDR, consume_addr=CONSUME_ADDR,
    my_mac=mac_b,   # optional: also answer ARP for my_ip (738 B consume routine)
)
```

### Shippable C64 applications — use TOD-timed variants

The host-driven orchestrators above need a Python harness. For code that must run unsupervised on a real C64, U64 Elite (any turbo speed), or VICE normal — but NOT VICE warp — use the CIA1 TOD-based variants. They measure wall-clock via the 6526's TOD counter instead of iteration counts:

```python
from c64_test_harness import (
    build_ping_and_wait_tod_code, build_icmp_responder_tod_code,
    build_rx_echo_reply_tod_code, build_tod_start_code,
)
```

VICE warp accelerates TOD (it's virtual-CPU-clocked, not wall-clock-driven — see gotcha below). On real hardware and VICE normal, TOD is a valid timeout source. Deadline cap is 599 tenths (59.9 s).

### Hardware RR-Net on the U64 (external cartridge)

An RR-Net-compatible cartridge in the U64's expansion port is a real CS8900a at `$DE00` with the register map above (measured on U64E fw 3.15; the C64U is unverified). On this bench it is cabled point-to-point to the Mac's USB NIC `en4` at 10BASE-T (no switch, no DHCP; read `LineST`, PP `$0134`, bit 7 first — `$1214` means no link). Several things differ from the two-VICE bridge, none of which a VICE test can fail on (issues #207–#212; `docs/bridge_networking.md` § "Real silicon diverges from VICE"):

- **The cartridge does not answer until `Cartridge Preference = External`** (`CARTRIDGE_SETTINGS_CATEGORY` / `CARTRIDGE_PREFERENCE_ITEM`, package-root constants since #221). On the default `Auto` the `$630E` identity read fails and the raw `$DE00` bytes are not reproducible (zeros, `fb fb`, `06 fb`, `7c 00` and `ff ff` have all been seen); `Bus Operation Mode` is irrelevant. Config PUTs are memory-only until `save_config_to_flash()`; set it per run and put it back in a `finally` — it does not revert by itself (the "reverts to Auto" folk claim was neighbouring lanes' own restores, retracted 2026-09-05). **Restore to the `default` the device reports for the item, not the value you read at entry** (#447, #412): the bench baseline is `current == default` per item (#334), and an entry value can be a SIGKILLed predecessor's `External`, so putting it back re-installs the drift. Use `tests/live_fixture_teardown.py`'s `read_restore_defaults` (before the `External` PUT; it refuses to start when an item reports no default, and warns on entry drift) with `restore_default_steps` in the `finally` — one bodyless `set_config_item` PUT per item. `snapshot_state`/`restore_state` are entry-value restores and are **not** the right tool for this: they would carry a drifted `Cartridge Preference` straight back onto the device.
- **Put `Cartridge Preference` back to `Auto`, then `reset()` and settle (the measured sequence; see SKILL 15), before any UCI use on the same device.** With External, the Command Interface slot is off the bus (measured after a reset, #359) while `Command Interface` still reads Enabled, so UCI routines raise `UCIInterfaceAbsentError` (they used to time out; #359, U64E, measured 0/3 on External against 3/3 on Auto). The recipe below puts the preference back with `read_restore_defaults`/`restore_default_steps` — its own device default, not a snapshot (#447); the reset and settle are still yours. SKILL pitfall 15 has the rest.
- **The only presence test is the CS8900a identity read, on the 6510: PPPtr = `$0000`, PPData == `$630E`** — what ip65's `init` does before it will initialise (`drivers/cs8900a.s`; `INIT DRIVER: FAILED` is that read failing). A host-side `read_memory` of the I/O window returns bytes unrelated to the cartridge and not reproducible (`0A` ×16 and `3C 00 00 00 …` have both been observed under the same stated conditions). A 6510 raw read of `$DE00` is not a test either: zeros on `Auto`, zeros after `client.run_prg()`, zeros with no cartridge, and the chip's registers (`FF FF …`) when it is working — non-zero but not self-describing (issues #209, #211).
- **The firmware's runner load path deselects the cartridge** (#217, n=3/arm): `client.run_prg()` and `client.load_prg()` both leave the program seeing `$DE00` dead while the config still says `External` (stock ip65 prints `INIT DRIVER: FAILED`); the deselection survives every `reset()` and only a re-PUT of `Cartridge Preference` reselects it. Deselected PP `$0000` is not reliably zeros — only `!= $630E` means anything. Start PRGs with `run_prg_via_sys(target, prg)` — write to RAM + typed `SYS` + resume, with the re-PUT done for you on a U64 (`reselect_cartridge=False` opts out).
- **Host-side `write_memory` never reaches the cartridge on hardware** (and host reads of the window are not meaningful), so `set_cs8900a_mac()` — which works under VICE — is a silent no-op here; program the MAC from the 6510 with `cs8900a_set_mac_inline_code(mac)`.
- **No `jsr()` on hardware**: `run_ping_and_wait` / `run_icmp_responder` / `poll_until_ready` are VICE-only. Use the `*_tod_code` builders (each ends `CLI; RTS`) through `run_subroutine`, which needs BASIC `READY.`.
- **Resolve before the first ping to a host: pass the ARP frame (`arp_frame_buf=`), and give responders `my_mac=` so they answer ARP.** A macOS host with no *complete* neighbour entry for the C64 holds every echo reply (entry absent 0/8, present 8/8 — #218; the stale-entry case is inferred) — a run that never ARPs gets 0/N with the requests visibly leaving the wire (issue #212, closed invalid: not a chip fault); stock ip65 is immune because `icmp_ping` ARPs first and `arp_process` answers. Since #218 the harness does both, opt-in: `build_arp_request_frame(mac, ip_c64, ip_host)` into RAM and `build_ping_and_wait_tod_code(..., arp_frame_buf=ARP_BUF)` transmits it before the echo in one run (the ARP reply is drained as a non-match); `build_icmp_responder_tod_code(..., my_mac=mac)` answers ARP requests for `my_ip` while waiting. Defaults (`None`) emit no ARP code; with ARP on the routines are larger (`len()` after #487, re-checked at 0e56950: `run_icmp_responder`'s consume routine 738 B, `build_icmp_responder_code` 783 B, `build_icmp_responder_tod_code` 907 B, `build_ping_and_wait_code` 472 B, `build_ping_and_wait_tod_code` 596 B, 636 B with `drain_first` — size the code window for them; full table in Pattern 10). The ARP ping path has run on the U64E, on the pre-#487 routine (`tests/test_first_exchange_live.py`; #222 on 2026-09-05, #444/PR #458 on 2026-09-16); the responders' `my_mac` ARP answer is still unmeasured on hardware.
- **Drain the chip's RX queue before the first exchange (`drain_first=True` on the ping builders, issue #222).** Frames that arrive while nobody reads sit in the CS8900a's queue, and an exchange started on top of them loses its reply — the chip counts it in RxMISS and never presents it; on this bench the stale frames are the host's own DHCP DISCOVER broadcasts from `en4` (342 B, ~every 10 s). U64E 2026-09-05, interleaved n=6: first ping after reset + init + 5 s idle 3/6 without the drain, 6/6 with it; every miss had LinkOK, request and reply on the wire, RxMISS +1 and a non-empty queue; the live test injects three such frames and gets MISS 3/3 without / MATCH 3/3 with the drain. The REST `reset()` does not reset the chip, so a "fresh" session inherits the old queue. Not the link, not the capture's promiscuous toggle (no `en4` transition in 30 trials), not ARP. A second ping 1 s after a miss matched 7/7 — so a single retry also covers it, at the cost of a deadline. Read RxMISS (PP `$0130`, count in bits 6-15, read-to-clear) when an exchange misses: +1 says the chip dropped it. Live: `tests/test_first_exchange_live.py` (`RRNET_LIVE=1`).

```python
from c64_test_harness import (
    CARTRIDGE_PREFERENCE_ITEM, CARTRIDGE_SETTINGS_CATEGORY,
    create_manager, run_subroutine, write_bytes, read_bytes, wait_for_text,
    build_arp_request_frame, build_echo_request_frame, build_ping_and_wait_tod_code,
    cs8900a_enable_inline_code, cs8900a_set_mac_inline_code, generate_mac,
)
from c64_test_harness.bridge_ping import PPTR_LO, PPTR_HI, PPDATA_LO, PPDATA_HI
from bridge_platform import host_addr        # tests/bridge_platform.py
from live_fixture_teardown import (          # tests/live_fixture_teardown.py (#447)
    attempt_steps, raise_teardown_failures, read_restore_defaults, restore_default_steps,
)

# The ARP + drain ping routine is 636 bytes ($C000-$C27B, #487), so RESULT sits past it.
CODE, RESULT, TX_BUF, ARP_BUF, RX_BUF = 0xC000, 0xC3F0, 0xC500, 0xC580, 0xC700
mac = generate_mac(1)
# The host NIC on the cartridge's link (en4 on this bench). host_addr() reads the
# MAC with networksetup: under the Homebrew venv interpreter `ifconfig` reports
# every MAC as 02:00:00:00:00:00, and frames sent there reach nobody (#444).
host_mac, ip_host = host_addr("en4")         # pytest.skip()s if either is unreadable
ip_c64 = ip_host[:3] + bytes([201])          # same subnet as en4's current address

def bring_up_and_ping(target):
    t = target.transport
    # Bring the chip up FROM THE 6510: clockport + RxCTL + LineCTL, then the MAC.
    write_bytes(t, CODE, cs8900a_enable_inline_code() + cs8900a_set_mac_inline_code(mac) + b"\x60")
    run_subroutine(target, CODE, timeout=5.0)

    # Presence test — the only valid one (ip65 init does exactly this).
    ident = bytes([0xA9, 0x00, 0x8D, PPTR_LO & 0xFF, PPTR_LO >> 8,      # PPPtr = $0000
                   0xA9, 0x00, 0x8D, PPTR_HI & 0xFF, PPTR_HI >> 8,
                   0xAD, PPDATA_LO & 0xFF, PPDATA_LO >> 8, 0x8D, 0xF0, 0xC3,   # -> $C3F0
                   0xAD, PPDATA_HI & 0xFF, PPDATA_HI >> 8, 0x8D, 0xF1, 0xC3,   # -> $C3F1
                   0x60])
    write_bytes(t, CODE, ident)
    run_subroutine(target, CODE, timeout=5.0)
    assert read_bytes(t, RESULT, 2) == b"\x0e\x63", "no CS8900a on the bus (PP $0000 != $630E)"

    # Ping with the TOD-timed builder; result 0x01 match / 0xFF deadline /
    # 0x04 transmitter never ready.  arp_frame_buf= makes it ARP for the host
    # first, in the same run (#212/#218); drain_first= empties the chip's RX
    # queue before the exchange (#222).
    echo = build_echo_request_frame(src_mac=mac, dst_mac=host_mac, src_ip=ip_c64, dst_ip=ip_host)
    write_bytes(t, TX_BUF, echo.frame)
    write_bytes(t, ARP_BUF, build_arp_request_frame(mac, ip_c64, ip_host))
    write_bytes(t, CODE, build_ping_and_wait_tod_code(
        CODE, TX_BUF, len(echo.frame), RX_BUF, RESULT,
        echo.identifier, echo.sequence, deadline_tenths=40,
        arp_frame_buf=ARP_BUF, drain_first=True))
    write_bytes(t, RESULT, b"\x00")
    run_subroutine(target, CODE, timeout=10.0)
    assert read_bytes(t, RESULT, 1) == b"\x01"


with create_manager(backend="u64", u64_hosts="<device>") as mgr:   # the U64E
    with mgr.instance() as target:
        t, client = target.transport, target.client
        # Read the item's default BEFORE the External PUT (#447): exit writes
        # that, not the entry value, which can be a dead lane's `External`.
        plan = read_restore_defaults(
            client, {CARTRIDGE_SETTINGS_CATEGORY: [CARTRIDGE_PREFERENCE_ITEM]})
        failures = []
        try:
            client.set_config_item(CARTRIDGE_SETTINGS_CATEGORY, CARTRIDGE_PREFERENCE_ITEM, "External")
            t.reset()                                        # run_subroutine needs READY.
            assert wait_for_text(t, "READY.", timeout=25.0, poll_interval=0.3, verbose=False)
            bring_up_and_ping(target)
        finally:
            # The preference back to its device default, one bodyless PUT.
            failures = attempt_steps(restore_default_steps(client, plan))
        raise_teardown_failures("RR-Net teardown", failures)
```

Layout is the bridge layout (peek/consume unused here). **Leave ≥ 0.2 s between `ip65_init` and the first transmit, or run at 1 MHz.** The U64 throttles expansion-port cycles (a cartridge-I/O loop runs only 1.7× faster at 48 MHz than at 1 MHz) and the register interface holds up at 48 MHz — `$630E` identity and ip65's `INIT DRIVER: OK` both read fine there. The clock is *not* the variable behind flaky transmits: **stock ip65's cs8900a driver transmits too soon after its own reset.** A 2×2 (init clock × ping clock, 8 pings per arm, a gated build that pauses between init and ping — c64-wireguard, 2026-09-05) came back 40/40 at 48 MHz, init at 48 MHz included; the un-gated `pingstatic`, which goes init→transmit in microseconds, fails `$82 TRANSMIT_FAILED` about 4 in 5 at 48 MHz and never at 1 MHz. The shortest gap measured was a screen read plus a DMA write (~0.2–0.4 s); anything shorter is untested. Nothing has been filed upstream about ip65.

**Gate-on-a-byte experiments.** The pattern that separated those variables is reusable for any "does X differ across phase boundary Y" question: the C64 program clears a byte, prints a marker, then spins on that byte; the host waits for the marker, changes whatever it wants to vary (clock, a register, a delay), and writes the byte to release. Two arms (init-at-1-then-raise vs init-at-48) would *both* have passed and "proved" the init clock irrelevant while leaving the wrong belief about 48 MHz transmit intact — the 2×2 with a controlled gap is what found the real variable. The driver was a small local script and is not shipped with the repository. Pair trials A/B on this bench: the host's ARP state drifts batch to batch and produced three convincing false "fixes" in #212. The bench-health control is a static-ping PRG built from ip65 with a small static-ping source. It is a local bench artefact that is not shipped with the repository — run it first if you have one; if it fails, the fault is not in your code. **Build it with the current addresses**: the C64 and peer addresses are compiled in and macOS reassigns `en4`'s link-local address, so a stale build pings nobody.

### Critical networking gotchas

1. **Set `$DE01` bit 0 (clockport enable) before any CS8900a access.** Without it the chip silently drops every register read and write. All harness code builders and `set_cs8900a_mac()` do this automatically; only relevant if you hand-roll.

2. **Initialize RxCTL + LineCTL before TX/RX.** Write `RxCTL` (PP `$0104` = `CS8900A_RXCTL_VALUE`, `$0D85`) and enable `SerTxON | SerRxON` in `LineCTL` (PP `$0112 |= $00C0`). Without this the chip silently discards TX frames. `bridge_vice_pair` fixture does this; standalone setups prepend `cs8900a_enable_inline_code()` (clockport + RxCTL + LineCTL, no RTS) to their first routine, or call `cs8900a_rxctl_code()` / `cs8900a_write_linectl_code(lo, hi)` as blobs. The old `$00D8` is wrong on real silicon — the low 6 bits are the read-only register number, so it reads back as `$00C5` with `RxOKA` missing and the receiver accepts nothing (issue #207). ip65 uses `$0D05` (`CS8900A_RXCTL_VALUE_IP65`), the same value without PromiscuousA — pass it as `cs8900a_rxctl_inline_code(value=...)` on a busy segment. The `CS8900A_*` constants live in `c64_test_harness.bridge_ping`, not the package root.

2a. **Read the RX FIFO header high-half-first.** The RxStatus and RxLength words must be read from `$DE09` before `$DE08`; the data body is then read low-half-first. That is ip65's ordering. Getting it backwards desynchronises a real CS8900a by one byte — `RxLength` is garbage and every data word arrives byte-swapped — while VICE tolerates either order, so no VICE test can catch it (issue #210). `_emit_read_frame` does this for you; `tests/test_cs8900a_frame_reader.py` pins it.

2b. **Hardware RR-Net on the U64 needs `Cartridge Preference = External`** (`client.set_config_item(CARTRIDGE_SETTINGS_CATEGORY, CARTRIDGE_PREFERENCE_ITEM, "External")` — named constants since #221, and `read_restore_defaults`/`restore_default_steps` put the item back to its device default, not to a snapshot (#447); on the default `Auto` the cartridge does not answer the `$630E` identity read and the raw `$DE00` bytes are not reproducible, `Bus Operation Mode` is irrelevant), and must NOT be started with `client.run_prg()` or `client.load_prg()` — the firmware's load path deselects the external cartridge, stickily across resets, until `Cartridge Preference` is PUT again (#217). Use `run_prg_via_sys(target, prg)` (resets, waits for `READY.`, writes the PRG to RAM, types the `SYS` parsed from its BASIC stub and resumes; `reset=False` / `sys_addr=` override). Body bytes under BASIC or KERNAL ROM (`$A000-$BFFF`, `$E000-$FFFF`) are written but not read back (a WARNING names each skipped range) and are written a second time after the settle window; a body reaching `$D000-$DFFF` raises `ValueError` before anything is sent; a reset after the call leaves `$55` at `$A000` again, so a caller that resets rewrites that byte (#532; with `reset=True` the first write now waits for the reset to finish, #633). `set_cs8900a_mac()` works under VICE and is useless on hardware: a U64 host write to `$DE02`/`$DE04` never reaches the expansion port, so program the MAC from the 6510 with `cs8900a_set_mac_inline_code(mac)` (prepend `cs8900a_enable_inline_code()`) or the `cs8900a_set_mac_code(mac)` blob. And resolve before the first ping to a host — `arp_frame_buf=` on the ping builders, `my_mac=` on the responders (issues #209, #211, #212, #218). Full recipe: "Hardware RR-Net on the U64" above.

2c. **TxCMD is `$00C9` and the RxEvent poll mask is `$0D`, not `$C0`/`$01`.** Same read-only-register-number rule as RxCTL: `CS8900A_TXCMD_VALUE = 0x00C9` (TxStart-after-full-frame plus regnum 9) and `CS8900A_RXEVENT_MASK = 0x0D` (RxOK | IndividualAdr | Broadcast) are what ip65 writes and what every harness builder now emits (#213). Hand-rolled TX or poll code that still writes `$C0` / masks `$01` matches VICE and misses frames on silicon.

3. **Let `ViceConfig(ethernet=True)` build the launch.** It activates the cart through a temporary rc passed with `-addconfig` (`ETHERNETCART_ACTIVE`, `ETHERNET_INTERFACE`, `ETHERNET_DRIVER`, `EthernetCartMode`), which is sufficient on its own on macOS (measured: elevated, `pcap` on `feth0`, 2026-08-30 (#144)) but not on Linux, where the `tuntap` launch aborts (seen on 26.04 arm64, 2026-12-27); `-ethernetioif` / `-ethernetiodriver` follow as belt-and-braces. There is no VICE flag-ordering quirk (the old one was an artefact of misspelled rc resources — `build_ethernet_rc` in `backends/vice_lifecycle.py`). Hand-passing `-ethernetcart` / `-rrnet` unelevated on macOS SIGSEGVs (`docs/vice_upstream_bugs.md`).

4. **Combined TX+RX in one 6502 routine.** The binary monitor pauses the CPU between commands. VICE's CS8900a only processes incoming frames (from the feth/BPF or TAP side) while the CPU is running, so splitting TX and RX across two `jsr()` calls misses the reply during the pause. The `run_ping_and_wait` orchestrator works around this by driving the wall-clock from Python and running bounded `build_rx_peek_code` bursts.

5. **SEI/CLI around polling loops.** KERNAL IRQ fires ~60×/sec and corrupts zero-page timeout counters ($FD/$FE).

6. **Result addresses must not overlap code.** Combined routines now run to 900+ bytes (the TOD responder with `my_mac` is 907 B; table in Pattern 10); place result/meta buffers past the routine's end. The TX and ping builders refuse a `drain_status_addr` that lands on the routine, `result_addr` or a transmitted frame (`ValueError`, #487); nothing checks `result_addr` itself.

7. **Filter RX frames by EtherType.** The host injects its own traffic (IPv6 MLDv2 multicast on a Linux TAP; DHCP DISCOVER broadcasts on the RR-Net bench's `en4`) — drain non-matching frames before resuming.

8. **Use the `Asm` helper for 6502 branch offsets.** Hand-coded displacements are a major bug source.

9. **Multi-instance MAC uniqueness.** VICE has no CLI flag for CS8900a MACs. `ViceInstanceManager` auto-generates unique ones and calls `set_cs8900a_mac()` after connect. Standalone `ViceProcess` setups must call it manually.

10. **ip65's `cfg_*` defaults are not zero — "non-zero" proves nothing.** `ip65/config.s` ships `cfg_ip = 192.168.1.64`, `cfg_netmask = 255.255.255.0`, `cfg_gateway = 192.168.1.1` and `cfg_mac = 00:80:10:00:51:00` (only `cfg_dns` ships `0.0.0.0`). A "did DHCP acquire an address?" check written as `cfg_ip != 0` passes with the cable unplugged — the unfalsifiable-default trap, in its networking form (credit: c64-wireguard review). Assert the *specific* value instead:
    - Unpinned lease: the address lies inside the DHCP pool the test configured.
    - Pinned host (`dhcp-host` reservation): equals the reservation exactly — reservations sit **outside** the pool by design, so the pool check fails on a correctly pinned host.
    - Either way, reject the shipped default **by name**, with a message distinct from the zeroed case: `192.168.1.64` means "the DHCP code never ran", `0.0.0.0` means "it ran and cleared it" — opposite next steps, so one "invalid address" verdict conflates them.
    The same applies to `cfg_mac`: "did `eth_init` run?" via `cfg_mac != 0` is vacuous, and `drivers/cs8900a.s` rewrites the Individual Address from its *own* table on every init (Cirrus OUI `00:0E:3A:…`, or the RR-Net MK3 EEPROM MAC `28:CD:4C:FF:hi:lo`), so a MAC check must compare against what the driver programmed — read PP `$0158-$015D` back on the 6510 — not against non-zero. See memory `feedback_unfalsifiable_default_assertions`.

**End-to-end validation (Linux only):** `scripts/bridge_ping_demo.py [--warp] [--count N] [--interval S]` runs a visible two-VICE ping with on-screen counters. It hardcodes `tap-c64-0`/`tap-c64-1` and the `tuntap` driver, so it does not run on macOS; its "10/10 in normal and warp modes" predates the skill's check-in (2026-05-18) and is not recorded as re-run since.

---

## Pattern 9: Backend-Agnostic Testing (UnifiedManager)

Write tests that work on both VICE and Ultimate 64 without code changes:

```python
from c64_test_harness import create_manager, read_bytes, write_bytes

# C64_BACKEND env var selects "vice" (default) or "u64"
# U64_HOST env var provides device address(es)
with create_manager() as mgr:
    with mgr.instance() as target:
        transport = target.transport  # Works with both backends

        # Memory I/O works identically on both
        write_bytes(transport, 0xC100, bytes([0xDE, 0xAD]))
        result = read_bytes(transport, 0xC100, 2)
        assert result == bytes([0xDE, 0xAD])

        # Screen/keyboard works identically
        codes = transport.read_screen_codes()
        assert len(codes) == 1000

        # VICE-only features gated by backend check
        if target.backend == "vice":
            from c64_test_harness import jsr
            regs = jsr(transport, 0xC000)
```

### Cross-process safety
`UnifiedManager` wraps U64 access with `DeviceLock` automatically. Multiple agents (separate OS processes) can call `create_manager()` simultaneously — the file lock queues them for the same physical device.

### Cross-backend `run_subroutine` for short routines

`run_subroutine(target, addr, *, timeout=30.0, poll_cadence=0.005, trampoline_addr=0x0360, override=None)` is the cross-backend "call this 6502 sub and wait for RTS" primitive. On VICE it wraps `jsr()` (binary-monitor checkpoint, sub-frame round-trip). On U64 it installs a 14-byte sentinel trampoline at `trampoline_addr` (default `$0360` in the cassette buffer; flags at `$03F0`/`$03F1`), triggers it via a `SYS` keystroke, and host-polls the done flag every `poll_cadence` seconds.

```python
from c64_test_harness import create_manager, run_subroutine

with create_manager() as mgr:
    with mgr.instance() as target:
        # Short / sub-ms routines: drop poll_cadence below 1 ms on U64.
        # Ignored on VICE (event-based, no polling).
        run_subroutine(target, 0xC000, timeout=5.0, poll_cadence=0.0005)
```

The U64 path requires BASIC-READY state (the trampoline is triggered via the keyboard buffer). On U64 timeout, the exception message distinguishes "subroutine never started" (running flag still `0x00`) from "started but never returned" (running flag `0x01`, done flag never `0x02`).

### Queueing for the U64 — `DeviceLock` heartbeat + `DeviceLockTimeout`

See "Pattern 9a" below for the full queueing semantics, the structured `DeviceLockTimeout` diagnostics, and the anti-patterns agents repeatedly hit. The short version: with the heartbeat in place, `lock_timeout` now bounds the wait against **wedged or dead** holders only — a live, progressing holder extends the deadline indefinitely, so widening `lock_timeout` to "wait out" a busy peer is almost never the right move.

Three things the short version leaves out, all in `docs/device_locking.md`: where no timeout is passed, `U64_DEVICE_LOCK_TIMEOUT` supplies it — a budget, not a gate (it changes how long a wait may last, never whether anything runs); a blocked acquire logs a periodic progress line and accepts `on_wait=cb` to observe or cancel the wait; and another thread can rescue a wait on a lock this thread already holds only within the 2.0 s grace (`_SELF_HELD_WAIT_GRACE`), past which the timeout is capped with a WARNING.

---

## Pattern 9a: Queueing for the U64 / Interpreting `DeviceLockTimeout`

The shared U64E hardware is queued behind a single `DeviceLock` per device. Two mechanisms make the queue robust:

1. The lockfile is held with `fcntl.flock(LOCK_EX)`. The kernel releases it automatically when the holder process exits (crash-safe).
2. While held, the holder runs a daemon thread that bumps the lockfile **mtime** every ~15 s (configurable via `DeviceLock(host, heartbeat_interval=...)`; `None` or `0` disables).

Waiters call `acquire(timeout, progress_window=60.0)`. On every poll, if the holder PID is alive AND the lockfile mtime is within `progress_window` seconds, the waiter's deadline is reset. **So a legitimate long-running holder never causes a waiter timeout.**

### What an `acquire()` timeout actually means now

With the heartbeat in place, `acquire()` returning `False` (or `acquire_or_raise()` raising `DeviceLockTimeout`) is a meaningful diagnosis, not a "device is broken" signal. Exactly one of these is true:

- **Holder is dead** — PID gone, lockfile metadata left behind. Self-heals on next `acquire()` (the opportunistic `cleanup_stale()` removes it); just retry.
- **Holder is wedged** — PID alive but hasn't heartbeat'd in > `progress_window` seconds. The holder process, not the device, needs attention.
- **No holder metadata** — race during a stale-cleanup cycle. Retry once.
- **Queued behind a healthy holder with `progress_window=None`** — i.e. you opted out of queue-aware semantics. The holder is still progressing; bump your `timeout` or restore the default `progress_window`.

A timeout is **never** "the device is broken." If you want to know whether the device itself is reachable, read `DeviceLockTimeout.device_reachable_rest`.

### Reading a `DeviceLockTimeout`

`acquire_or_raise()` raises `DeviceLockTimeout` (a `TimeoutError` subclass, exported from the top-level package) with structured fields and a diagnosed-state `__str__`:

```python
from c64_test_harness import DeviceLock, DeviceLockTimeout

lock = DeviceLock("<device>")
try:
    lock.acquire_or_raise(timeout=120.0)
except DeviceLockTimeout as e:
    # Structured fields — log all of them.
    log.error(
        "lock acquire failed: host=%s holder_pid=%s pid_alive=%s "
        "lockfile_age=%ss reachable_rest=%s",
        e.device_host, e.holder_pid, e.pid_alive,
        e.lockfile_age_seconds, e.device_reachable_rest,
    )

    # Branch by message text — these strings are stable and grep-friendly.
    msg = str(e)
    if "stale lock from dead PID" in msg:
        # Self-healing on next acquire — single retry.
        lock.acquire_or_raise(timeout=120.0)
    elif "no holder metadata found" in msg:
        # Race during stale-cleanup; single retry.
        lock.acquire_or_raise(timeout=120.0)
    elif "queued behind live, progressing PID" in msg:
        # Healthy holder. Do NOT reboot the device. Either bump timeout
        # (only when you know how long the holder runs) or wait for it
        # to finish. See anti-patterns below.
        raise
    elif "holder may be wedged" in msg:
        # Holder process needs attention — NOT the U64. Check the holder;
        # do not unilaterally reboot the device.
        raise
    else:
        raise
```

The four diagnosed-state phrases are produced by `DeviceLockTimeout._build_message` and are stable across releases:

| Phrase in `str(e)` | Meaning | Right move |
|---|---|---|
| `queued behind live, progressing PID X` | Healthy holder, queue working | Wait for holder, or bump `timeout` only if you know its duration |
| `holder PID X is alive but the lockfile hasn't been touched in Ns` | Holder wedged | Investigate the holder process; do not reboot the device |
| `stale lock from dead PID X` | Dead holder, self-healing | Retry once |
| `no holder metadata found` | Race | Retry once |

The message is suffixed with `; device REST API responsive` or `; device REST API unreachable` so an agent reading the log can immediately separate "queued" from "device fell off the network."

### Usage patterns

**Direct `DeviceLock` (pytest fixture):** prefer `acquire_or_raise` over `acquire` + manual skip. The exception's `__str__` is the diagnostic; pass it straight to `pytest.skip` and the message ends up in the test log unchanged.

```python
import pytest
from c64_test_harness import DeviceLock, DeviceLockTimeout
from c64_test_harness.backends.ultimate64 import Ultimate64Transport
from live_fixture_teardown import raise_teardown_failures, teardown_then_release  # tests/

@pytest.fixture(scope="module")
def transport():
    lock = DeviceLock(_HOST, allow_nested=True)
    try:
        lock.acquire_or_raise(timeout=120.0)
    except DeviceLockTimeout as e:
        pytest.skip(str(e))  # diagnosed-state message ends up in pytest output
    t = None
    failures = []
    try:
        # Constructed inside the try: a constructor that raises must not leak the lock.
        t = Ultimate64Transport(host=_HOST, password=_PW, timeout=8.0)
        yield t
    finally:
        # Every step attempted, lock.release() last and always (#334, #368).
        failures = teardown_then_release(
            [("t.close()", t.close if t is not None else None)], lock.release)
    raise_teardown_failures("transport teardown", failures)
```

**`UnifiedManager` path:** `_LockedU64Manager.acquire()` raises `DeviceLockTimeout`. `lock_timeout` bounds against **wedged or dead** holders only — the heartbeat makes live holders extend the deadline implicitly, so a long `lock_timeout` is not needed to queue behind a long bench (see anti-patterns).

```python
from c64_test_harness import create_manager, DeviceLockTimeout

try:
    with create_manager(backend="u64", u64_hosts="<device>", lock_timeout=120.0) as mgr:
        with mgr.instance() as target:
            ...
except DeviceLockTimeout as e:
    print(f"queued or wedged: {e}")
```

### Anti-patterns

- **Catching `DeviceLockTimeout` and calling `client.reboot()`.** Almost always wrong. Check `e.pid_alive` and `e.device_reachable_rest` first. If `pid_alive` is `True`, the issue is a holder process, not the device — rebooting the U64 kicks the live holder mid-test and produces nothing useful. Reboot only when the diagnosis is "device unreachable" AND there's no live holder.
- **Catching `DeviceLockTimeout` and calling `client.poweroff()`.** Always wrong. `poweroff()` disconnects the U64 until physical power-cycle (CLAUDE.md "Destructive U64E endpoints and the poweroff guard"). The `confirm_irrecoverable=True` guard exists precisely for this misuse.
- **Bumping `lock_timeout` to "wait out" a known long-running holder.** With queue-aware semantics, a healthy long holder already extends the waiter's deadline — no bump needed. The correct action when a peer is running a multi-hour suite is to wait for the peer to exit (or pre-coordinate), not to widen the timeout. Bumping `lock_timeout` only matters when the holder is wedged or dead, which is rarely the situation you actually want to wait out.
- **Disabling the heartbeat (`heartbeat_interval=None`) because tests are flaky.** The heartbeat is what makes queue-aware semantics work. Disable it only in unit tests that need deterministic mtime control (see `tests/test_device_lock_heartbeat.py::TestHeartbeatStopsOnRelease` for the legitimate use).
- **Treating a `DeviceLockTimeout` as "device unreachable" without reading `device_reachable_rest`.** The field is the dedicated signal for that; the rest of the diagnostics are about the queue.

### Diagnostic recipe

Ask who holds a device **right now** without acquiring — no network traffic, one non-blocking shared `flock` probe:

```python
from c64_test_harness import device_lock_holder

holder = device_lock_holder("<device>")
# -> {"pid": 12345, "ts": 1700000000.0, "device_host": "<device>"}
# or None: nobody else holds it (or only this process does, or it can't be read).
print(holder)
```

Do **not** use `DeviceLock(host).read_info()` for this: it reads the lockfile without consulting the flock, so it names whoever held the lock *last*. `release()` deliberately does not unlink the lockfile, so a file naming a dead PID is the normal state after every completed run, not a stale or wedged holder. `DeviceLock.held_by_this_process` answers the "is it us?" half. Full contract in `docs/device_locking.md`.

---

## Pattern 10: Ultimate 64 Hardware Testing

The U64 has NO CPU control (no `jsr()`, no registers, no breakpoints). To execute code on hardware, use the **DMA trampoline + main_loop hijack** pattern.

For a program that drives an external cartridge (RR-Net), neither `client.run_prg()` nor `set_cs8900a_mac()` works on hardware — see Pattern 8 § "Hardware RR-Net on the U64" for the `Cartridge Preference` / `run_prg_via_sys` / 6510-side MAC / ARP recipe.

**All U64 access must use DeviceLock** for cross-process safety. Use `UnifiedManager` (automatic) or wrap with `DeviceLock` in pytest fixtures.

**`probe_u64(host)` is a reachability check, not a health check.** It reports `reachable=True` on a device whose `writemem` path is dead, because it never exercises a body-carrying call (issue #241). `probe_u64(host, check_write=True)` adds a free write check, reported as `result.write_ok`. It is a query-string `PUT writemem` round trip of 8 bytes at `$0334`, restored afterwards, with zero `/Temp` cost on any firmware (#241). It mutates RAM, so hold the device's `DeviceLock`; `result.scratch_restored` says whether the span was put back. It exercises the PUT path, not POST: a device whose POST path alone is degraded still passes it. The POST check is `liveness_probe()`, which costs two `/Temp` attachments on leak-prone firmware (issue #250).

### `/Temp` attachment hygiene — the C64U wedge (read before writing any upload loop)

Every REST call that carries a **body** leaves a managed attachment (`temp0000`, `temp0001`, ...) in the device's `/Temp` folder. Firmware predating GideonZ/1541ultimate#686 never collects them, and enough accumulation **crashes the device firmware** — the REST API and the UCI bridge go down together and **only a physical power-cycle** recovers it. That is the C64 Ultimate at fw 1.1.0 (the harness grades below 1.2.1 leak-prone and 1.2.1 and later post-safe, #622; only 1.2.1 has a measured run, releases between are unmeasured), on the owner's desk since 2026-10-12, so recovery is the owner's power-cycle. The 2026-08/09 outage cost about two weeks of a shared device and was this failure (owner-confirmed 2026-09-11: REST was down throughout, which rules out a UCI STATE-bit wedge). Its duration is still not a capacity measurement. Every rule in this section is keyed to that firmware and applies whether or not the device is answering right now. Do not take this file's word for device *state*: REST answering is not health (a UCI STATE-bit wedge leaves REST up), so establish state yourself with a bodyless `GET /v1/info` before assuming a device is up or down. Ultimate-line >= 3.15 builds (the bench U64E) and C64 Ultimate >= 1.2.1 carry the fix and self-collect, while `Temp Auto Cleanup` is on and for firmware-managed files only.

**Accumulated attachments fill `/Temp`, and a full `/Temp` crashes the firmware.** The owner, 2026-09-15: "When /Temp is filled then the device firmware crashes. the c64 appears to continue to run but the rest api becomes unresponsive and the local firmware menu switch no longer has an effect. This is the outcome of the writemem garbage collection issue on unpatched firmware." So the machine looks alive (the C64 FPGA keeps running) while the **device firmware is dead**: it stops answering the network *and* stops responding to the physical **menu button** on the case. **Nobody knows how many uploads an unpatched device survives**, and no count is stated, guessed or budgeted against here.

The size of that RAM disk is established: **16 MiB** — `ramdisk.cc` takes its size from the linker symbols `__ram_disk_start` (`0x02000000`) and `__ram_disk_limit` (`0x03000000`) in `target/u64/riscv/ultimate/linker.x` and `target/u64ii/riscv/ultimate/linker.x` at tag `1.1.0`; the "3 MB" in that file is a stale trailing comment and was repeated across this repo (issue #261). It does not translate into a count of uploads: how much of it a given workload fills before the crash has never been measured.

So size the budget conservatively, as though attachments were counted: that is a choice about which error to make, not a measured limit. The earlier guessed wedge count (one U64E on 3.14d, n unrecorded) is **retired** (owner, 2026-09-15): do not cite it, and do not size a budget against it.

**Two consequences that change what the hygiene is for.** First, **FTP cannot recover a wedged device**: the FTP server is part of the firmware that has crashed, so `gc_temp_folder` is unavailable exactly when attachments matter most. Prevention is not the better option here, it is the only one. Second, because a `reboot()` does not delete attachments either (measured — see the recovery section below), the accumulation you are spending against is whatever the device has held since its last successful GC or power-cycle, the previous lane's residue included.

**What leaks and what does not:**

| Call | Wire form | Leaves a `/Temp` attachment? |
|---|---|---|
| `client.run_prg` / `load_prg` / `run_crt` / `sid_play` | POST + body | **Yes — one per call** |
| `client.mod_play` | POST + body | Counted by the harness (reserves budget); by source no `/Temp` file — at 1.1.0 `runners:modplay` binds `&attachment_reu` (`route_runners.cc:125`) and the body goes to REU memory |
| `client.send_input_events(...)` and the `joystick_*` / `keyboard_*` / `input_release_all` calls built on it (#605) | **POST** `/v1/machine:input` + JSON body (`&input_json_writer` at upstream master) | Counted by the harness, one per call (reserves budget, needs the lock); by source the body is kept on the heap and no `/Temp` file is written. Not measured, and a post-safe device cannot measure it (it collects attachments itself). `get_input_state()` is a bodyless GET: no |
| `client.set_config_items_batch(...)` | **POST** `/v1/configs` + JSON body (`&attachment_writer`, `route_configs.cc:251` at 1.1.0) | **Yes — one per call** |
| `client.mount_disk(...)` | **POST** + single-part multipart body with no `filename=` (since #427, so each upload keeps its own GC-collectable `temp%04x` and a mounted one is spared by the sweep's drives exclusion), `type`/`mode` as query arguments (`mount_disk` in `ultimate64_client.py`; before #311 it sent them as form fields ahead of the image, which the U64E rejected with HTTP 400 `Invalid Type ''`) | **Yes — one per call** |
| `client.drive_load_rom(..., bytes)` | **POST** + single-part multipart body with no `filename=`, so the attachment keeps its GC-collectable `temp%04x` name; only 16384/32768-byte ROMs are sent (`drive_load_rom`, same module; it PUT the body until #253, which the firmware rejects with HTTP 400) | **Yes — one per call** |
| `client.write_mem(addr, data)` where `len(data) > write_mem_query_threshold` | POST + body | **Yes — one per call** |
| `client.write_mem(addr, data)` where `len(data) <= write_mem_query_threshold` | `PUT ?data=<hex>` | No |
| `reset` / `reboot` / `pause` / `resume` / `menu_button`, every config **PUT** (`set_config_item(s)`, `configs:*` — not the batch POST above), the drive-slot verbs, `mount_disk_path`, stream start/stop | PUT, no body | No |
| SocketDMA fast path on TCP 64 (`transport.socket_dma = True`, `socket_dma_reu_write`, `SocketDMAClient`) | raw TCP, never HTTP | No — the bulk-write fast path `transport.socket_dma` is opt-in (default off); read the caveat below. `socket_dma_reu_write` / `restore_snapshot(restore_reu=True)` is a separate REUWRITE route that never consults the `socket_dma` switch |

**The threshold is 128 on a C64U, not 48** — and that asymmetry decides most of what follows. `write_mem` picks its wire form at `write_mem_query_threshold`, auto-detected from `DeviceCapabilities.writemem_post_safe`: **48** on Ultimate-line >= 3.15 (which self-collects, so those POSTs are harmless) and **128** on leak-prone firmware.

**This boundary is measured, not inferred** (C64 Ultimate at fw 1.1.0 — product `"C64 Ultimate"`, fpga 122, core 1.49, `writemem_post_safe=False`, `write_mem_query_threshold=128` — 2026-09-10, under the `DeviceLock`, with FTP as the instrument between every step, **n=1 per arm**, writes to `$C000`):

| Write | Path taken | `/Temp` managed attachments after |
|---|---|---|
| baseline, before anything | — | 0 |
| `write_mem` 64 bytes | `PUT ?data=` | **0** |
| `write_mem` **128** bytes (exactly at the ceiling) | `PUT ?data=` | **0** |
| `write_mem` **129** bytes | `POST` + body | **exactly 1** (`temp0000`) |
| then `gc_temp_folder(keep=0)` | FTP | 0 — `ok=True deleted=['temp0000'] error=None` |

So: the ceiling is **exact and inclusive** (128 is still PUT), the POST path leaks **exactly one attachment per call**, and `gc_temp_folder` works end-to-end against a C64U over anonymous FTP. n=1 per arm is deliberate and sufficient — this is a deterministic code-path question, not a flaky-hardware one — but it is n=1; do not cite it as more.

**Every write in that table was read back and byte-compared before the `/Temp` count was taken**, and any future re-measurement must do the same: "no attachment appeared" and "the write never happened" are indistinguishable without the readback, and that is exactly how a regression here would hide.

Four consequences to know before writing the loop:

- `memory.write_bytes()` on an Ultimate transport chunks at the transport's **`rest_put_chunk_size`**: the client's `write_mem_query_threshold`, capped at 128 (128 on a C64U, 48 on a post-safe U64E). Every chunk is therefore a PUT **on every grade** (#252). VICE and other transports keep the fixed 84 bytes, the text-monitor limit. On a post-safe device that is more, smaller requests (48-byte PUTs where it used to send 84-byte POSTs, roughly 1.75x as many), a cost accepted by owner decision 2026-09-15. Everything routed through it — including `run_prg_via_sys(target, prg)`, whose body write goes through `write_bytes` — **stays on the PUT path and leaks nothing on a C64U**, however large the PRG.
- `transport.write_memory(addr, blob)` **chunks only when the device is not graded post-safe** (#252): on a leak-prone, unprobed or unknown grade it splits at the client's `write_mem_query_threshold` (capped at 128), so every piece is a PUT and nothing leaks; on a post-safe device it stays one request (a POST above the threshold, which that firmware collects). The cost on a leak-prone device: a 16 KiB write is ~128 requests and **no longer one DMA transaction** — the 6510 runs between chunks, so pause the machine yourself if a running program must not see a half-written region. A span past `$FFFF` is refused before any byte is sent.
- **`execute.load_code(transport, addr, code)` is a bare alias for `transport.write_memory`**, so it behaves exactly as above — chunked on a leak-prone grade, one request on a post-safe one. A direct `client.write_mem(addr, blob)` call does **not** chunk on any grade and still POSTs above the threshold.
- `client.run_prg(prg)` is one attachment per call, whatever the PRG's size — **or two when the 404 sideload fires, which is precisely when you can least afford it.** With `fallback_on_404=True` (the default), a 404 from `runners:run_prg` makes the client re-send the whole PRG body through `write_mem(load_addr, body)`, **unchunked** (`run_prg`'s 404 sideload path in `ultimate64_client.py`). Any body over `write_mem_query_threshold` goes as a POST (a body at or under it, such as `runner_health_check`'s 1-byte PRG, goes as a PUT and costs nothing extra) — a second body-carrying request on top of the runner POST that already carried the body and 404'd. **And a 404 from that endpoint is itself a wedge symptom**, so the fallback doubles the attachment cost exactly at the moment the device is closest to the edge: a positive-feedback loop you meet for the first time at the worst possible moment. Pass `fallback_on_404=False` on a leak-prone device if you would rather see the 404. (Whether a POST that *returns* 404 still leaves its attachment behind is **unmeasured** — assume it does. A cheap experiment against a bogus `/v1/runners:*` path is informative only if it shows an attachment: a bogus path 404s at routing, possibly before any attachment exists, which a known route on a distressed device need not do.)

**Assembled routines are usually *over* the ceiling — which matters only when you bypass the transport.** Through `transport.write_memory` / `load_code` / `write_bytes` they are chunked into PUTs on every grade that is not post-safe (#252, #294) and cost **zero** attachments on a C64U; a direct `client.write_mem(addr, blob)` sends one POST per blob above 128 bytes and leaks one attachment each. Sizes measured host-side at b412686, 2026-09-24 (`len()` of the builder output — no device involved), unchanged at 0e56950. **Blob size depends on the arguments**, so each figure carries the ones it was taken under.

| Builder | Blob bytes | Conditions the figure was taken under | Over 128? |
|---|---|---|---|
| `build_uci_probe`, `build_uci_status_peek` | 12 (**28** `turbo_safe`) | defaults | no |
| `build_socket_close` | 118 (**366**) | defaults | only with the fence |
| `build_uci_command` | **139** (**410**) | `params=b""`; **+5 bytes per param byte** (+21 `turbo_safe`) | **yes** |
| `build_get_ip` | **144** (**431**) | defaults | **yes** |
| `build_socket_read` | **155** (**474**); **234** (**610**) multi-block | defaults; multi-block at `max_len` > 255 or `multi_block=True` (`uci_socket_read` takes that path above 253; #420, #479) | **yes** |
| `build_tcp_connect`, `build_udp_connect` | **165** (**509**) | defaults | **yes** |
| `build_socket_write` | **176** (**446**) | payload-independent — 176 at payloads 0, 10, 128, 800, 892 | **yes** |
| `build_tx_code` | **159-180** | 159 at `frame_len` 42, 60, 256; 164 at 512, 1024 (whole pages); 180 at 258, 1514 (#404 page loop); +60 for #487's skip phase | **yes** |
| `build_rx_peek_code` | 64 | 64 at `batch_size` 1, 8, 32 | no |
| `build_tx_code(..., drain_first=True)` | **199-223** | 199 at `frame_len` 42, 60, 256; 204 at 512, 1024; 220 at 258, 1514; +3 with `drain_status_addr` (#303, #487) | **yes** |
| the eight `cs8900a_*` snippets | **18-69** | `linectl_or_inline` 18, `rxctl_inline` 28, `rxctl` 29, `write_linectl(0,0)` 29, `read_linectl` 31, `enable_inline` 46, `set_mac_inline` 60, `set_mac` 69 | no |
| `build_rx_echo_reply_code` | **193** | invariant in `identifier` / `sequence` | **yes** |
| `build_ping_and_wait_code` | **336** | plain — no ARP, no drain; all rows here at `tx_frame_len` ≤ 256, +21 for a page-loop length | **yes** |
| " | **472** | `arp_frame_buf` + `arp_frame_len` only | **yes** |
| " | **376** | `drain_first=True` only | **yes** |
| " | **512** | ARP + drain, **no** `drain_status_addr` | **yes** |
| " | **515** | ARP + drain + `drain_status_addr` | **yes** |
| `build_rx_echo_reply_tod_code` | **317** | defaults | **yes** |
| `build_ping_and_wait_tod_code` | **460** | plain; `tx_frame_len` ≤ 256, +21 for a page-loop length | **yes** |
| " | **636** | ARP + drain, **no** `drain_status_addr` | **yes** |
| " | **639** | ARP + drain + `drain_status_addr` | **yes** |
| `build_icmp_responder_code` | **783** | **`my_mac` set** — the form the RR-Net pattern tells you to use | **yes** |
| " | 481 | `my_mac=None` — does not answer ARP; see below | **yes** |
| `build_icmp_responder_tod_code` | **907** | `my_mac` set | **yes** |
| " | 605 | `my_mac=None` | **yes** |

**Plan against 783, not 481.** `my_mac` is what makes the responder answer ARP for its own IP, and on this bench that is not optional: macOS holds every reply while it has no complete neighbour entry for the C64 (#218), so the RR-Net recipe in Pattern 8 passes it. Same shape for `build_ping_and_wait_code`: with ARP and the #222 drain it is 512, or 515 once `drain_status_addr` is passed, not the plain 336.

The `turbo_safe=True` fence roughly triples every UCI blob. Practical readings:

- **A UCI socket operation through `Ultimate64Transport` on a leak-prone or unknown grade costs no attachment.** `uci_socket_write` issues four writes — `socket_id` (1 byte), the payload (only `if data:`), the length (2 bytes), then the 176-byte routine via `_execute_uci_routine` — and every one goes through `transport.write_memory`, which chunks into PUTs there. Each chunk is still a round trip. On a post-safe device the over-threshold writes are single POSTs that the firmware collects.
- **`enable_uci` / `disable_uci` cost nothing.** They are `set_config_items` — bodyless config PUTs, not the code-write path.
- **An RR-Net ping or responder blob loaded with `load_code` costs nothing on a C64U** (chunked PUTs); only a direct `client.write_mem` of it leaks.

**The U64 trampoline stays under the ceiling, and a test holds it there.** Only one trampoline reaches REST at all: `run_subroutine`'s 14-byte U64 sentinel (`$0360`). `jsr()`'s 5-byte trampoline is the **VICE branch** — `run_subroutine` dispatches to `_run_subroutine_u64` on a U64 target and calls `jsr()` only otherwise, and `jsr()` needs checkpoints and register writes `Ultimate64Transport` does not have — so its bytes never cross a REST wire. `tests/test_run_subroutine_trampoline_size.py` (#254) pins the U64 trampoline to the PUT path from the request log of a full `run_subroutine` call.

**A SocketDMA write that falls back to REST, and a `uci_socket_write` payload,** used to be able to exceed any chunk ceiling (#242, closed): both now reach `transport.write_memory`'s chunked path on a non-post-safe grade.

So on a leak-prone device **`run_prg_via_sys(target, prg)` is the low-risk way to start a program and `client.run_prg(prg)` is the costly one** — the opposite of the intuition that the purpose-built endpoint must be the cheaper path. (`run_prg_via_sys` is also what an external cartridge needs; see Pattern 8 § "Hardware RR-Net on the U64".)

**Caveat on the SocketDMA row — reasoned from the code path, not measured.** It is the one row in that table still resting on reasoning rather than on a device measurement. `SocketDMAClient` speaks a raw binary protocol on TCP 64 that never enters the firmware's HTTP server, and the attachment is created by that server's body/attachment handling, so it should not be able to leak. That is an argument from the code (`u64_socket_dma.py`; firmware `software/network/socket_dma.cc`) and from the scope `ultimate64_temp_gc.py` states for the leak — it has **not** been confirmed by counting `/Temp` before and after a SocketDMA run on a device. Treat it as strong but unverified; do not rest a bulk-write budget on it alone. And note that a SocketDMA write which **falls back to REST** (connect, send, barrier or verify failure — it logs a WARNING) takes `write_memory`'s REST path: chunked PUTs on any grade that is not post-safe, so nothing leaks there, and a single POST only on a post-safe device, which collects it.

**Rules for tests and scripts:**

1. **Hygiene is the harness's job, not the test author's.** If you find yourself adding a manual cleanup call to a test, the guard belongs one layer down instead.
   That guard is in place: `Ultimate64Client`
   arms a `/Temp` hygiene pass on its own when the device's capabilities say the
   firmware is leak-prone — `client.temp_hygiene_armed`
   (`backends/ultimate64_client.py`) decides from `temp_hygiene=` first, then
   `$U64_AUTO_TEMP_GC` (truthy forces on for *any* device, falsy forces off), then
   `DeviceCapabilities.runner_wedge_possible is not False`. Armed, the client
   sweeps `/Temp` before its process's first attachment-creating request after
   each `DeviceLock` acquire (the *handover*, #511), and before every further one
   once one attachment is pending. `client.temp_gc_budget` is
   `DEFAULT_LEAK_BUDGET = 1` in `backends/ultimate64_temp_gc.py`; override it with
   `temp_gc_budget=` or `$U64_TEMP_GC_BUDGET`. The sweep keeps the youngest file
   (`DEFAULT_KEEP = 1`), one more per upload still in flight in this process, and
   any mounted image. It deletes nothing, and fails, if `GET /v1/drives` cannot be
   read. **Only a process holding the device's `DeviceLock` sweeps.** An unlocked
   process's attachment-creating requests to a leak-prone device are refused
   (#513). The client drains again on
   `close()` and on `DeviceLock` release. **The guard also refuses.** Once hygiene
   is armed and a sweep it needed has failed (FTP down, say), this and every later
   attachment-creating request
   raises `Ultimate64TempHygieneError` (`_before_temp_attachment` /
   `_refuse_or_warn` in `backends/ultimate64_client.py`) rather than walking the
   device toward the wedge. **It is not a package-root export**: import it from
   `c64_test_harness.backends.ultimate64_client`, or catch the root-level
   `Ultimate64Error`, which is its base class.
   That is a hard exception from a layer below your test, and its message names the
   remedy. Both opt-outs are deliberate: set `U64_TEMP_GC_REQUIRED=0` to downgrade
   a failed-sweep refusal to a WARNING and proceed (it does not lift the refusal of
   a process that does not hold the `DeviceLock`, #513), or pass
   `temp_hygiene=False` to disarm the pass entirely.
   One residue to know: a client that never probed capabilities — one constructed
   with an explicit `write_mem_query_threshold=`, which by contract issues no HTTP
   at construction — stays **disarmed**. A device whose construct-time probe merely
   timed out is *not* in that class: `_maybe_reprobe_capabilities` re-probes once
   at the full timeout after the client completes any
   request, so a slow-probed device arms from its **second** attachment-creating
   request, the first having been decided on the stale unknown grade (counted, and
   swept by the second's handover sweep). Only if that second probe also fails does it stay disarmed, with
   a WARNING saying so (#262). Force arming with `temp_hygiene=True` or
   `U64_AUTO_TEMP_GC=1`. The drain on `close()` / `DeviceLock` release also sweeps for a client that **leaked nothing**, so a lane inheriting a dirty `/Temp` collects it on the way out (issue #264). That inherited-only sweep runs only under the device lock (lock release, or `close()` while holding it). If it fails it writes no config and sets no block: it logs a WARNING that FTP File Service must be enabled by hand. It does not count as a sweep, though, so the next upload sweeps first and is refused if that fails too (#511). The automatic FTP-enable attempt — a `Network Settings` write that persists until a firmware power-on (issue #263) — is made only by a client that leaked, or by the handover sweep before a process's first upload (#511; skipped under `U64_TEMP_GC_REQUIRED=0`); an inherited-only drain never makes it. **The budget is per device within one process** (#295):
   every client of one host shares one count, so a fresh client per upload does not
   reset it, and a lock release sweeps once per host however many clients exist. A
   name and its IP address, or a device's ethernet and WiFi addresses, are separate
   ledgers (no DNS, no probe) unless they are listed together in the offline alias
   map (`~/.config/c64-test-harness/devices.toml`, folded to `uid-<unique_id>`, #519);
   otherwise use one spelling per device. A non-default `:port` in the host string is likewise a separate ledger,
   matching how `DeviceLock` keys devices (only `:80` folds). It is **not** shared
   across processes, and it does not have to be: a new process's ledger has never
   swept, so its first upload sweeps first (enabling FTP File Service once if FTP
   refuses, owner decision 2026-09-28) and is refused if the sweep still fails
   (#511, replacing #433's "each process spends a budget").
   Because the budget counts the **device**, the client that crosses it need not be
   the one that leaked — so the FTP-enable write is gated separately, on the
   client's *own* uncollected share, or on the call being the handover sweep (#511).
   Otherwise a client that leaked nothing sweeps and may block, but writes no config.
2. **Never loop an upload against a leak-prone device without a hygiene pass.** Nobody knows how many uploads an unpatched device survives before `/Temp` fills and the firmware crashes, so there is no count to stay under: the harness sweeps before every upload (`DEFAULT_LEAK_BUDGET = 1`, #511) because the 1.1.0 source holds no attachment open after its request returns, except a mounted image, which the sweep keeps. **Budget across runs, not within one:** a `reboot()` does not delete attachments (measured), so what you are spending is whatever the device has accumulated since its last GC or power-cycle — including everything the previous lane left behind. Parametrization multiplies quietly: four `mhz` params x three vectors is twelve uploads in one session.
3. **A hygiene result with `.error` set is a failed pass, not a benign skip.** `gc_temp_folder` never raises — it reports. The GC needs the device's **FTP File Service**, which is **`Disabled` by default on 1.1.0**: verify it is on before relying on a hygiene pass, never assume it. Where it is off the sweep silently no-ops and the failure mode is "cleanup appeared to run, device wedged anyway". Stop uploading after an `.error`; do not keep going. And know what the harness does about it: on a failed pass `Ultimate64Client._run_temp_hygiene` **enables FTP File Service itself** — a `Network Settings` write it logs at WARNING and never restores, persisting until a firmware power-on, since `machine:reboot` does not clear firmware RAM. So the setting you find on a device may be a previous lane's hygiene pass rather than anyone's decision, and that write targets a store the entry-baseline code lists in `BASELINE_NEVER_TOUCH`. Those are two contracts, not a contradiction (owner decision on #263): `BASELINE_NEVER_TOUCH` means `apply_factory_baseline` never resets or asserts those stores, while the hygiene pass may write exactly this one item, once per device per process (#295), and only for a client holding an uncollected leak of its own or for the handover sweep before a process's first upload (#511, owner decision 2026-09-28; skipped under `U64_TEMP_GC_REQUIRED=0`) — otherwise a client that leaked nothing writes no config. The second sanctioned write of the same item is yours to make: `enable_ftp_service(client)` (#546, package root) refuses unless this process holds the device's `DeviceLock`, reads first and writes only when FTP is off, verifies by read-back (`set_config_item(..., verify=True)`), never saves to flash, and logs a WARNING that FTP is open on the LAN until power-off.
4. **Run hygiene while holding the `DeviceLock`.** `gc_temp_folder` acquires no lock of its own.
5. **Prefer the routes that do not leak** for bulk data — the opt-in SocketDMA write fast path is the fast route (see § "SocketDMA write fast path" below). Without it, the non-leaking route for bulk data is `write_bytes` / `run_prg_via_sys`, whose threshold-sized chunks (128 on a C64U) stay on the PUT path on every grade (#252). Measured on the U64E (fw 3.15, bce4535e, 2026-09-15, host on Wi-Fi (en0), link not instrumented, every write verified, n=2-4 per arm, interleaved, #267): `write_bytes` runs about 1.3 KiB/s at 48-byte chunks and about 3.2 KiB/s at 128-byte chunks, median ~36-52 ms per PUT, observed 34-79 ms, so 16 KiB takes ~12.5 s or ~5.0 s, where a single 16 KiB POST took ~0.1 s on that device. The per-PUT time barely moves with chunk size, so it is dominated by the host link and per-request overhead, not the payload. The 128-byte arm is the chunk a C64U uses, but its per-request latency over its own link is not measured on the C64U, so do not read 3.2 KiB/s as that device's rate.
6. **Where you drive the protocol decides your exposure.** UCI driven from host Python through `Ultimate64Transport` on a leak-prone or unknown grade costs no attachment (the routine writes are chunked PUTs, #252), but every `uci_socket_*` operation is several round trips; through a direct `client.write_mem` it is a POST per routine. The same protocol driven C64-side, inside an uploaded PRG, costs only the upload that put it there. When a run needs many operations against a leak-prone device, **moving the loop onto the 6510 removes the leak rather than cleaning up after it** — which beats managing it with a GC.
7. **Do not export a live gate as a side effect of unrelated work.** Every live test here skips unless its gate is set; keep it that way unless the device run is the point of the task.
8. **Diagnose a suspected wedge with bodyless calls.** `liveness_probe()` costs
   **two attachments per call** on leak-prone firmware (measured on the C64U
   2026-09-10: `/Temp` 0 -> 2 for one call) because it deliberately exercises the
   POST `writemem` path, and `assert_healthy()` wraps it — so the call you reach
   for when you already suspect a wedge spends twice the default budget, and
   probing again on a bad result converges on the wedge you are diagnosing
   (issue #250). `get_info()`, `get_version()` and `read_mem()` cost nothing; use
   those, and reach for `liveness_probe` once, deliberately, knowing the price.
   The client counts both POSTs, reserves them before probing, and raises
   `Ultimate64TempHygieneError` instead of probing once hygiene is known to be
   impossible — and since #450 the module-level `ultimate64_probe.liveness_probe`
   (the `c64_test_harness.liveness_probe` re-export) does the same against the
   same per-device ledger, grading the firmware from its own bodyless
   `/v1/info`. Neither spelling is a free health check. Three consequences for
   the free one: it now **raises** where it used to return, it now **sweeps**
   at handover and on a budget crossing (never a `/Temp` image a drive reports
   mounted, #418), and when nothing here holds the device's `DeviceLock` it
   logs a notice once per process and host on every grade (#194/#460). It
   is then **refused** on a leak-prone grade with hygiene armed, after its bodyless
   `/v1/info` and before it reads or writes any RAM (#513; `U64_TEMP_GC_REQUIRED=0` does not lift that, only
   `U64_AUTO_TEMP_GC=0` disarms); on a post-safe device it runs, writing
   `$0334-$03B3` and writing it back. An
   unreadable `/v1/info` **arms** rather than disarms: step 1 has already
   reported the device reachable, so a version that will not parse is the
   half-wedged device, not an empty address.
9. **A malformed `address` is not rejected by the firmware — it writes to `$0000`.**
   `PUT /v1/machine:writemem?address=0xZZZZ&data=...` returns HTTP 200 and lands at
   zero page (measured 2026-09-10, issue #251). `Ultimate64Client.write_mem`
   validates `0..0xFFFF` before sending, so ordinary callers are safe; anyone
   building the query themselves, or calling `_request` directly, gets a silent
   zero-page clobber reported as success.

### Known state on entry — reset, then set only what you need (issues #227, #276)

**The practice: a live test reconciles the device to a known baseline when it starts, and then sets only the items it needs. It does not depend on the previous run having cleaned up after itself.** Entry-time reconciliation, not exit-time restore.

Setup is verifiable, teardown is not — and teardown is missing exactly when it matters most. On 2026-09-10 a live run against the bench U64E was SIGKILLed about 30 s in, and `tests/test_ultimate64_transport_live.py`'s teardown — which put the device back at 1 MHz — never ran. The device had been flashed to defaults minutes earlier, so the residue was unambiguous: `U64 Specific Settings / CPU Speed` read `' 8'` against a default of `' 1'`, and nothing in the harness noticed (issue #276; the attribution to that window is strong but circumstantial). An 8× device does not fail anybody's test — it produces plausible, wrong timing numbers for every later run, on a bench shared by several projects. That module now reconciles at entry through its `speed_baseline` fixture.

`finally` covers exceptions and normal exit. It does not cover SIGKILL, a host crash, or a worker reaped by a parallel launcher — which is the shape that occurred. So **restore-on-exit is a courtesy; the correctness mechanism is reconciliation at entry**, the only point at which a process is present to notice the leftovers and fix them.

> **Do not hand-roll this, and never with the raw endpoint.** The naive form of the advice — "just call `configs:reset_to_default`" — is dangerous on this bench, and the repo already knows why: see `BASELINE_NEVER_TOUCH` in `src/c64_test_harness/backends/ultimate64_baseline.py`, where each of the five refused stores carries its reason.
>
> - **`SID Sockets Configuration`** — the reset **cuts socket power**. `ConfigStore::reset` sets `SID Socket 1/2=Disabled` and the store's `effectuate_settings` writes regulator bits 0 to the PLD SIDCTRL/I2C (`u64_config.cc:744-800`). Measured on the U64E with two 8580s, n=3, 2026-09-05: all six items flip (`Enabled→Disabled`, `8580→None`, `22 nF→470 pF`) — and because every item now equals its default, "the report reads clean, so the socketed SIDs are POWERED OFF with nothing to say so". Detection never re-runs over REST (only at boot or from the on-device menu).
> - **`Ethernet Settings`** — the reset **drops the DHCP lease mid-request**. `ConfigStore::reset` is followed by `effectuate()`, and `NetworkInterface::effectuate_settings` on an initialised, link-up interface calls `dhcp_stop()` → `dhcp_release_and_stop` (`lwip/src/core/ipv4/dhcp.c:1325-1390`): DHCP_RELEASE goes out and `netif_set_addr(netif, IP4_ADDR_ANY4, ...)` zeroes the address the REST request arrived on. The guard that makes this a live no-op arrived in `6b5ffc21` (upstream #805, merged to test-merge 2026-08-27, now on GideonZ master and in the public v3.15 and v3.15a release tags). Every recorded U64E build carries it (builds A, B and C and `bce4535e`, defined in `docs/u64_recovery.md` § "Builds named in this repository's measurements"); the C64U's 1.1.0 does not, and calls `dhcp_stop()` unconditionally. On a statically addressed device the same path takes the `else` branch — which is why **tests must never configure a static address**.
> - **`Network Settings`** — the reset blanks the Network Password and the syslog server, restores the hostname to the product default, and **re-enables** every service (Ultimate Ident/DMA, Telnet, FTP, Web, SNTP all default to `1 = Enabled`, `network_config.cc:15-36`). It turns them on, not off: a security-shaped change on a shared bench that silently undoes a deliberate service-off state.
> - **`WiFi settings`** — device-loss risk. Its **reconnection after a power cycle is known unreliable** on the C64 Ultimate: the owner has seen it fail to rejoin, saved a working configuration to flash deliberately, and confirmed the rejoin only by standing at the device (owner testimony, 2026-09-11). A reset would discard that configuration in RAM and re-effectuate the stack the device is reached over, and if it does not come back there is no remote remedy at all.
> - **`Clock Settings`** — the RTC: the reset shows neither drift nor mismatch while arming the next PUT to the category to write the 2015 defaults to the clock chip (`rtc.cc:350-409`).
>
> The global route touches every one of them, which is why it is never sent; and a glob is the global route by another name, because the firmware's per-category route is a pattern match.

The supported form is `apply_factory_baseline()` (same module). It resets **per category** over the fixed `BASELINE_CATEGORIES`, refuses every `BASELINE_NEVER_TOUCH` store and every glob with `ValueError` *before any request*, asserts per item that the reset took, logs pre-existing drift at INFO rather than failing on it, and takes an `exempt=[(category, item)]` list for detection-derived values inside a covered store. Hold the device's `DeviceLock` when you call it — the manager path does; a bare client gets the #194 unlocked-client notice, which is a notice and not a refusal, while `create_manager(backend="u64", baseline_on_entry=True)` refuses outright if `device_lock` cannot be imported (`backends/unified_manager.py`, the `"baseline_on_entry requires DeviceLock"` `RuntimeError`).

**You do not opt in — a lane on Ultimate-line (3.x) firmware or the C64 Ultimate's 1.x firmware already gets this.** Since [#285](https://github.com/JC-000/c64-test-harness/pull/285) (closing #266) the manager resolves the reset from the device's generation at `acquire()`, not from a flag: `BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION` is on for Ultimate-line (3.x) firmware on any hardware, on for the C64 Ultimate's 1.x firmware (#533), off for an unreadable generation. `U64_BASELINE_ON_ENTRY=0` is the opt-out, `=1` the opt-in, either way and an explicit `baseline_on_entry=` beats both; off means no requests at all, and the resolved value plus what decided it is logged at INFO on every acquire. So the manager puts the device at the firmware's factory defaults **inside the `DeviceLock`, before you get the target** (`_LockedU64Manager.acquire` in `backends/unified_manager.py`: a reset that does not take fails the acquire, not your test):

```python
from c64_test_harness import create_manager, apply_factory_baseline, U64BaselineError

# No argument needed on a U64E: the reset resolves from the device generation.
# baseline_on_entry=True/False is the explicit override; U64_BASELINE_ON_ENTRY=1/0
# (or HarnessConfig.u64_baseline_on_entry / [u64] baseline_on_entry) is the env one.
with create_manager(backend="u64", u64_hosts="<device>") as mgr:
    with mgr.instance() as target:       # acquire(): lock -> reset covered categories -> assert current == default
        ...                              # build your state on top; restore_state on exit stays a courtesy

# Scripts: the same step by hand, with the report.
report = apply_factory_baseline(target.client)          # or dry_run=True to look without writing
print(report.summary())   # U64E, e.g. "12 categories reset; 3 item(s) drifted before; 0 still off after;
                          #   2 skipped (absent): Speaker Mixer, Keyboard Lighting"
for cat, item in report.drifted_items():                # what the previous lane left behind (logged at INFO too)
    print(cat, item, report.drifted[cat][item])         # (value_before, default)
```

Rules the implementation enforces, and why:

- **Reset first, assert second.** `current != default` *before* the reset is the normal state of a shared device — that is the leak the step exists to remove — so it is logged per item as "inherited drift", never raised. `current != default` *after* the reset means the reset did not take (accepted, not applied — the #204 shape) and raises `U64BaselineError` naming category, item, current and default. Downstream tools that assert the baseline without performing the reset will refuse to run on a device in its ordinary shared state.
- **The baseline is the firmware's `default`, per item, from the item map** (`get_config_item`, #214) — no harness-owned table, self-updating across firmware versions; a release that moves a default is a deliberate bench change. Items without a `default` key (preset/info types) are reported in `report.unasserted`, not compared.
- **Per-category route only** (`PUT /v1/configs/<category>:reset_to_default`, over the covered `BASELINE_CATEGORIES`). **Never** the global `configs:reset_to_default`: it iterates *every* store — `Ethernet Settings` (drops the DHCP lease mid-request), `Network Settings` (blanks the password and syslog server, re-enables every service), the WiFi store, the SID socket store and the RTC included. Every `BASELINE_NEVER_TOUCH` store is refused as an argument with its reason, so is any glob (the route is a pattern match; `*` is the global reset by another name). Categories the device does not list (the C64U's set differs) are skipped with a log line.
- **Two hardware stores are never touched, and the reason is the reset itself, not the assertion.** `SID Sockets Configuration`: `ConfigStore::reset` sets `SID Socket 1/2=Disabled` and the store's `effectuate` writes regulator bits 0 to the PLD SIDCTRL/I2C (`u64_config.cc:744-800`) — measured on the U64E (n=3): all six detection items flip (`Enabled→Disabled`, `8580→None`, `22 nF→470 pF`), the socketed SIDs lose power, and the report reads *clean* because every item now equals its default. Detection never re-runs over REST; recovery is a per-item PUT of the detected values (which re-effectuates the regulators — both 8580s alive on the OSC3 stride probe afterwards, 3/3), and on a 6581 bench that PUT applies socket voltage without the human 12 V approval detection waits for (`u64_config.cc:698-705`). `Clock Settings` is the RTC: `effectuate` is empty, RAM already reads the 2015 defaults (`at_open_config` fills from the chip only when the on-device menu opens), so a reset shows neither drift nor mismatch while arming the next PUT to write 2015 to the chip (`rtc.cc:350-409`). That reason is **Ultimate-line only**: the C64 Ultimate has no `Clock Settings` store (its `u64ii` target at tag 1.1.0 builds `rtc_dummy.cc`, `target/u64ii/riscv/ultimate/Makefile:70`; absent from the device's `GET /v1/configs`, measured 2026-09-15), so the entry protects nothing there and stays for the U64E. Both devices' category lists are recorded with their source in `BASELINE_RECORDED_CATEGORY_SETS`; a store a device lists in neither list is recorded in `BASELINE_UNCLASSIFIED_CATEGORIES` (the C64U-only `Speaker Mixer` and `Keyboard Lighting` were there until the owner classified both as covered, #310 — the U64E lists neither, so its entry reset skips them), and a structural test fails on one nobody recorded. Both live in `BASELINE_NEVER_TOUCH` with these reasons, are refused as arguments, and can never enter the covered set (structural test). An assertion-level exemption (the first fix) would have left the reset PUT — the damage — in place. `exempt=[(category, item)]` remains for a detection-derived *item* inside a covered store.
- **Memory-only.** Flash is untouched; `load_config_from_flash` undoes it and a reboot reloads flash. The bench premise is flash == factory default — `tests/test_flash_baseline_live.py` (`FLASH_BASELINE_LIVE=1`) is the instrument; run it after every firmware flash.
- **Inside the lock, or with the notice.** The manager path runs the reset after `DeviceLock` is taken; calling `apply_factory_baseline` on a bare client logs the #194 unlocked-client notice. No second mechanism.
- Cost: one category GET + one reset PUT + one item GET per item per category, so the item GETs one run makes are the covered total for the device's record (its hardware type within a generation) in `BASELINE_RECORDED_CATEGORY_SETS` (`ultimate64_baseline.py`) — the one table of per-category item counts and covered / never-touch / neither / all totals, each count with its basis, firmware and date. It is cited here by name and not restated: while the figure lived in prose it moved four times in three days ([#342](https://github.com/JC-000/c64-test-harness/issues/342)). The Ultimate line has two records, the Elite (`ultimate`) and C64 Ultimate hardware on Ultimate-line firmware (`ultimate-c64u`), told apart by their category lists (`recorded_set_for`; the Elite lists `Clock Settings`, the C64 Ultimate hardware `Speaker Mixer`). Both were device-read on 3.15a development builds based on upstream master (2026-12-15, [#641](https://github.com/JC-000/c64-test-harness/issues/641)); item counts are a compile-time property of a build and may move with upstream. The `cbm` record (1.1.0) is source-derived only — its category list was read once (2026-09-15, 20 categories, [#287](https://github.com/JC-000/c64-test-harness/issues/287)) but its item lists never have (the `cbm-1.2.1` record for the official 1.2.1 image was device-read 2026-12-18 and is chosen by the reported firmware version), so no Ultimate-line figure carries over to the CBM line. `tests/test_entry_baseline_live.py` records `apply_seconds`, and `tests/test_entry_baseline_table_live.py` (`BASELINE_TABLE_LIVE=1`, read-only, bodyless GETs) compares a device against its record. Every one of those requests is bodyless, so the reset costs **zero `/Temp` attachments** even on the leak-prone C64U; the zero-length body gate (`routes.cc:40-46`) was read on the 3.15 line, and on 1.1.0 every PUT route binds a NULL writer (read from the route table in `route_configs.cc`; `reset_to_default` takes no body there), so no PUT can attach whatever the gate does (#436). Per acquire on a C64 Ultimate: 199 bodyless requests on official 1.2.1 in the one measured run (2026-12-18, #533); duration not measured.
- **The C64 Ultimate gets the entry reset by default since #533** (it was off from #266 until then, because the device was reached over WiFi). Every request is bodyless, so no `/Temp` cost, and the network, WiFi, SID socket and clock stores are never touched (`BASELINE_NEVER_TOUCH`, enforced on every call). Measured once on official 1.2.1 over WiFi, n=1; the flipped default itself and a wired link are not measured. `U64_BASELINE_ON_ENTRY=0` opts out. `tests/test_ultimate64_transport_live.py`'s `speed_baseline` fixture, which calls `apply_factory_baseline` by hand, follows the same per-generation default and opt-out (#675); the difference is that it never resets a generation the manager does not default on, even with `U64_BASELINE_ON_ENTRY=1` (it logs a WARNING that the reset was refused). An `unknown` generation (unreadable or timed-out probe, #262) resolves off: never arm a reset on a device the harness failed to identify. `HarnessConfig.u64_baseline_on_entry` stays `None`-by-default (tri-state, "nobody asked") so wiring the config through does not turn an inherited default into an explicit request (`config.py`; the contract is in the `ultimate64_baseline` module docstring, pinned by `tests/test_entry_baseline_default_on.py`).

**Worked example — a module that constructs its own transport.** Reconcile first, then set the one item the module needs, on top of a state you have asserted rather than inherited:

```python
import os, pytest
from c64_test_harness import DeviceLock, apply_factory_baseline
from c64_test_harness.backends.ultimate64 import Ultimate64Transport
from c64_test_harness.backends.ultimate64_helpers import (
    check_measurement_environment, restore_speed_defaults, set_turbo_mhz,
)
from live_fixture_teardown import raise_teardown_failures, teardown_then_release  # tests/

_HOST = os.environ.get("U64_HOST")
_MUTATE = os.environ.get("U64_ALLOW_MUTATE") == "1"   # this module writes config — gate it (#268)

@pytest.fixture(scope="module")
def transport():
    if not (_HOST and _MUTATE):
        pytest.skip("needs U64_HOST and U64_ALLOW_MUTATE=1")
    lock = DeviceLock(_HOST, allow_nested=True)
    if not lock.acquire(timeout=120.0):
        pytest.skip(f"could not acquire device lock for {_HOST}")
    t = None
    failures = []
    try:
        # Inside the try, not before it: a constructor raise (unreachable host,
        # bad password) would otherwise leak the lock we just took.
        t = Ultimate64Transport(host=_HOST, password=os.environ.get("U64_PASSWORD"), timeout=8.0)

        # 1. Entry reconciliation, inside the lock: clears whatever the last
        #    lane left — including a lane that was killed and restored nothing.
        #    NOTE: apply_factory_baseline has NO generation gate — that lives in
        #    _LockedU64Manager.acquire, so calling it by hand arms the reset on
        #    whatever U64_HOST names, whatever its generation. (The manager gates it by
        #    generation; this hand-written fixture has none of that.)
        report = apply_factory_baseline(t.client)     # raises U64BaselineError if a reset did not take
        print("inherited drift:", report.drifted_items())   # INFO-logged too; never a failure

        # 2. Set only what this module needs, on top of the asserted baseline.
        set_turbo_mhz(t.client, 8)
        yield t
    finally:
        # Courtesy, not the guarantee. What actually guarantees the next lane a
        # known device is *its own* step 1 — this block does not run on SIGKILL.
        # Every step is attempted; lock.release() runs last, always (#334, #368).
        # Both speed items go back to the firmware default (#365) — not
        # set_turbo_mhz(t.client, 1), which writes Turbo Control = Manual.
        failures = teardown_then_release([
            ("restore_speed_defaults", (lambda: restore_speed_defaults(t.client)) if t is not None else None),
            ("t.close()", t.close if t is not None else None),
        ], lock.release)
    raise_teardown_failures("transport teardown", failures)   # after the release, never masking the body
```

Three things the example is making a point of. The `try`/`finally` opens **immediately after `lock.acquire()` succeeds** and the transport is built inside it, so the `DeviceLock` is released on every path a live process survives — including a constructor that raises. Put the construction above the `try` and an unreachable host leaks the lock for the heartbeat's lifetime. The `t is not None` guards are what make that ordering safe, and `teardown_then_release` attempts every step independently, releases last, and hands failures back to be raised after the release (a bare post-`yield` teardown is refused structurally for `test_*_live.py`). And a measurement module that needs 1 MHz should still call `check_measurement_environment(t.client)` after step 1 (gotcha 28): the entry reset makes turbo-at-default *likely*, the guard makes it *checked*, and the two are not the same claim.

`create_manager(backend="u64")` does step 1 for you — no argument needed on a U64E — and is the better choice whenever the module can take its target from the manager; roll the fixture by hand only when it cannot.

### Two device generations — detect via `capabilities`, don't assume

There are two hardware generations with real behavioral differences. The harness grades the generation from the firmware major version, not the product string: `client.capabilities.generation` (or `client.cached_capabilities`, which never probes) is `"ultimate"` for 3.x and newer, `"cbm"` for 1.x and `"unknown"` when the probe could not tell. The stock releases report product `"Ultimate 64 Elite"` (fw 3.14/3.15) and `"C64 Ultimate"` (fw 1.1.0), but C64 Ultimate hardware on a 3.15a development build reports `"Ultimate 64-II"` and grades `ultimate`, so do not branch or skip on `get_info()["product"]`. Never hardcode one generation's behavior; on `"unknown"`, skip with the observed `get_info()` payload rather than guessing. Known asymmetries (each live-verified):

- **CPU-speed enum**: Elite has `" 5"` but not `"64"`; C64U has `"64"` but not `" 5"`. The harness schema is the cross-generation superset — `set_turbo_mhz` probes the device's actual CPU-Speed presets (once, cached per client) and raises `ValueError` locally for a foreign speed; only when the probe is inconclusive does the write reach the firmware, which rejects it with HTTP 400 *before* Turbo Control is enabled (`set_turbo_mhz` writes CPU Speed first, on purpose). `max_cpu_speed_mhz(client)` / `set_speed(None)` resolve "max" from the same probe (64 on C64U, 48 on U64E; 48 fallback). Contract test: `tests/test_turbo_contract_live.py` (`TURBO_CONTRACT_LIVE=1` gate).
- **REU / Cartridge preset**: only U64E firmware 3.14 exposed `Cartridge` as an enum with a `"REU"` preset that had to be written to enable the REU. U64E 3.15 replaced it with a `.crt` file chooser (`presets: [""]`; firmware `c64.cc:73`, `CFG_TYPE_STRFUNC`/`list_crts`) and the REU is controlled by `RAM Expansion Unit` + `REU Size` alone; the C64U (1.1.0) likewise has no `"REU"` preset — its `Cartridge` value merely mirrors REU state, and writing it back is rejected with HTTP 400. `set_reu` / `restore_state` handle all three by probing the item's presets (preset write ordered first, so a rejection never half-enables the REU). Don't hand-write `Cartridge: "REU"` config updates; use the helpers. `REU Size` read-back is trustworthy — a value that changes between reads means a config write, a flash reload, or a reboot/power-cycle in between (PUTs are volatile until `save_config_to_flash()`); see `tests/test_reu_size_readback_live.py`.
- **REST `POST writemem` cliff (C64U)**: ~100–160 ms up to 12 KiB, then ~6 s per request at ≥16 KiB (sometimes exceeding a 10 s client timeout). Per-request pathology, not a wedge — the device stays healthy. Without the opt-in SocketDMA fast path (see below), a C64U's bulk-write route is `write_bytes` / `run_prg_via_sys`, which is ~128 128-byte PUT round trips for 16 KiB **on a C64U** (`write_bytes` chunks at the client threshold, so every chunk is a PUT on every grade, #252; on a post-safe device that means 48-byte PUTs, a cost accepted by owner decision 2026-09-15), and the only timing is from the U64E. Measured there (fw 3.15, bce4535e, 2026-09-15, host on Wi-Fi (en0), link not instrumented, n=2-4 per arm, interleaved, #267): `write_bytes` runs about 1.3 KiB/s at 48-byte chunks (16 KiB in ~12.5 s) and about 3.2 KiB/s at 128-byte chunks (~5.0 s), median ~36-52 ms per PUT, observed 34-79 ms, dominated by the host link rather than the payload, while a single 16 KiB POST took ~0.1 s on that device, with no cliff at that size. It is not measured on the C64U: the 128-byte chunk is the same arm, but the latency over that device's link is unknown, so budget for it being slow and do not assume it beats the ~6 s cliff.

### Firmware flash and the Remote Menu

Both change persistent device state, so neither belongs in a test: they are operator tools, run deliberately, under one `DeviceLock` hold. (The device time zone has its own guarded flash save, `save_time_zone_to_flash`, which needs a restart from flash that the caller supplies: REFERENCE "Device time zone".) Contract in REFERENCE.md (`backends.ultimate64_remote_menu`, `backends.ultimate64_firmware_flash`); narrative and measurements in `docs/firmware_flashing.md`.

**Remote Menu: read first, dry-run the action, then act once.**

```python
from c64_test_harness import DeviceLock, Ultimate64RemoteMenu

lock = DeviceLock(host)
lock.acquire_or_raise(timeout=300)
try:
    menu = Ultimate64RemoteMenu(host)
    print(menu.wifi_status())                       # telnet only, zero /Temp
    plan = menu.set_wifi_enabled(False, dry_run=True)
    print(plan.before.state, plan.menu)              # menu == () when already disabled
    # On a U64E the real call writes the WiFi config store to flash.
    done = menu.set_wifi_enabled(False)              # one ENTER, verified on a fresh session
    print(done.after, done.messages, menu.dismissed_messages)
finally:
    lock.release()
```

If a call raises with `exc.enter_sent` set, the device may have acted: read the state again with a fresh call, never repeat the action blind.

**Guarded flash: dry run first, then the real run with a person at the device.**

```python
from pathlib import Path
from c64_test_harness import DeviceLock, FirmwareFlashError, FirmwareImage, flash_firmware

image = FirmwareImage(
    local_path=Path("build/update.ue2"),            # .ue2 for a C64U, .u64 for a U64E
    device_path="/SD/updates/update.ue2",           # never /Temp or /Flash
    sha256="<the SHA-256 recorded when the image was built>",
    expected_git_commit_hash="<the commit the image was built from>",
    kind="dev",                                     # checked against the image itself
)
lock = DeviceLock(host)
lock.acquire_or_raise(timeout=300)
try:
    # reformat_flash_disk is required: NO on this bench, True only when a test
    # needs a formatted flash disk (owner, 2026-11-14).
    plan = flash_firmware(host, image, reformat_flash_disk=False,
                          dry_run=True)             # validate + /v1/info, no upload, no ENTER
    print(plan.family, plan.operator_instruction, plan.warnings)
    # Only once someone at the device has read plan.operator_instruction:
    record = flash_firmware(host, image, reformat_flash_disk=False,
                            confirm_device_powers_off=True)
    assert record.identity_verified, record.warnings
except FirmwareFlashError as exc:
    print(exc.step, exc.record.steps)               # never retry blind after run_update
    raise
finally:
    lock.release()
```

The dry run navigates to the image only when it is already on the device; otherwise it records a warning and stops after the upload check. A prompting image ends with the machine switched off and needs one press of the power button; a C64U SILENT image (`kind="silent"`) asks nothing. On an official C64U image the instruction says **NO** to "Reset Configuration?" and the harness resets the non-network categories itself. A ROM in `roms` that `/Flash/roms` already holds byte-for-byte is not written (`record.roms_unchanged`).

**Reading the WiFi module IDENT outside a flash** (`read_wifi_ident`, package root): Disables WiFi only if it is on, reads the IDENT, Enables it again and waits for Link Up. On the U64E each toggle writes flash.

```python
from c64_test_harness import DeviceLock, read_wifi_ident

with DeviceLock(host) as lock:          # or acquire_or_raise / release as above
    got = read_wifi_ident(host)         # WifiIdentReading(ident, before, after, toggled)
    print(got.ident, got.before.state, got.after.state)
```

**Flashing the ESP32 WiFi module** (`Ultimate64RemoteMenu.flash_esp`, U64E only): use the CLI, which checks the image, uploads and reads it back, reads the ident before and after, flashes, and cleans up. Run it against the **ethernet** address, since the flash stops WiFi.

```
python -m c64_test_harness.tools.flash_esp --host <ethernet address> --esp X.esp --platform u64e \
    --esp-image-tool /path/to/esp_image.py --dest /USB1/espflash/X.esp \
    --expect-ident "<tag> WiFi Bridge V1.507" --wifi-ip <module WiFi address> --confirm-module-flash
```

Exit 0 means verified and proven (the ident changed; or, with `--allow-same-ident`, verified with a ping reply); 3 means verified but unproven; 1 means failed after the ENTER (do not re-run blind: read the WiFi row and the ident first); 2 means refused before the ENTER. Each ident read writes the WiFi config store to flash on the U64E, four writes per default run. `docs/firmware_flashing.md` also covers the bench scripts `ram_run_u64.py`, `jtag_load.py` and `power_outlet.py`, and `volatile_load.py`, the one volatile load above `ram_run_u64.py`, `jtag_load.py` and `blaster_load_u64.py` (same call and result for both products, baseline restore, one DeviceLock across load, rows and restore).

### SocketDMA write fast path (TCP 64)

> The write fast path is opt-in (`transport.socket_dma = True`, default off); a write must lie wholly within `$0000-$FFFF`. Without it, bulk data goes through `write_bytes` / `run_prg_via_sys`, whose threshold-sized chunks stay on the PUT path on every grade (#252).

The firmware serves a binary "SocketDMA" channel on TCP port 64 (client: `SocketDMAClient`, package-root export; capabilities: DMA load/run, raw memory write, REU write, keyboard inject, reset, identify). On the C64U it ships disabled — enable **Network Settings → "Ultimate DMA Service"**. `Ultimate64Transport` wires it in as an opt-in bulk-write route gated on two attributes: **`socket_dma`** (the master switch, default `False`) and **`socket_dma_min_bytes`** (default 8192 — the payload size at or above which `write_memory` takes DMAWRITE instead of REST). The README's "SocketDMA write fast path" section has the recipe.

Semantics, for reading such code: same `MemoryPolicy` checks as the REST path; chunked at 32 KiB; `DMAWRITE` is fire-and-forget, so the transport finishes each write with an in-band **`IDENTIFY` completion barrier** (commands on one connection are serviced in order, so the reply proves every chunk was applied), then a REST tail read-back as a sanity check (`socket_dma_verify_timeout`, default 2 s; it compares the last bytes that read back as RAM, and a span wholly under ROM or in the I/O window rests on the barrier alone, #649) — a tail read-back alone is not a barrier. A connect/send/barrier/verify failure logs a WARNING and falls back to REST, and a connect failure latches the fast path off for the transport's lifetime (`_socket_dma_unusable`, never cleared). Firmware from fdb521a5 on sets `SO_RCVTIMEO = 1 s` in `socket_dma.cc`; a 3.15 build closed an idle connection (2026-09-05, #223), two 3.15a development builds did not (2026-12-14, #647). `SocketDMAClient` therefore reopens one idle for `IDLE_RECONNECT_SECONDS` (0.8 s) and the transport retries a failed send/barrier once on a fresh connection before falling back (a span touching `$D000-$DFFF` is never re-sent). Live tests: `tests/test_socketdma_barrier_live.py`, `tests/test_socketdma_live.py` (`SOCKETDMA_LIVE=1`).

### DMA Trampoline Pattern
```python
from c64_test_harness import Labels, wait_for_memory
from c64_test_harness.memory import write_bytes, read_bytes

# `transport` is target.transport from create_manager(backend="u64") (locked);
# `labels` is the program's ld65 label file; RESULT_ADDR is the program's output.
labels = Labels.from_file("build/program.labels")
SENTINEL = 0x0350      # Scratch byte for completion signaling
# These two belong to the program under test, not to you. Read them from that
# build's ld65 label listing instead of pasting an address: the literals that
# used to sit here went stale when the layout moved, and the mismatch only
# surfaced from the polling loop — after a full session of uploads (#439; see
# _resolve_labels in tests/test_u64_turbo_bench_live.py).
MAIN_LOOP = labels["main_loop"]      # Program's parking JMP (JMP main_loop)
TARGET_SUB = labels["x25519_clamp"]  # Subroutine to call
# Same low byte as MAIN_LOOP, so the hijack below rewrites one byte (#426).
# Page $CD: $CD00 | lo plus the trampoline ends by $CE0A for any lo, clear of
# HARNESS_SCRATCH ($CF00) -- the scripts and turbo bench use it too (#477).
TRAMPOLINE = 0xCD00 | (MAIN_LOOP & 0xFF)

# Build trampoline: JSR target; LDA #$42; STA sentinel; JMP * (park)
trampoline = bytes([
    0x20, TARGET_SUB & 0xFF, (TARGET_SUB >> 8) & 0xFF,  # JSR target
    0xA9, 0x42,                                           # LDA #$42
    0x8D, SENTINEL & 0xFF, (SENTINEL >> 8) & 0xFF,       # STA sentinel
    0x4C, (TRAMPOLINE + 8) & 0xFF, ((TRAMPOLINE + 8) >> 8) & 0xFF,  # JMP *
])
# Write trampoline + zero sentinel via DMA
write_bytes(transport, TRAMPOLINE, trampoline)
write_bytes(transport, SENTINEL, bytes([0x00]))

# Hijack the program's main_loop: JMP main_loop -> JMP TRAMPOLINE, high byte only.
# Only after the startup check (§ "Verify Program Startup via Code Bytes" below)
# has read MAIN_LOOP back as JMP MAIN_LOOP: the one-byte write assumes that JMP.
# The 6510 is executing that JMP while the write lands, and a DMA write can halt
# it between the two operand fetches. Rewriting both operand bytes can then run a
# torn JMP (old low byte, new high byte) into the middle of whatever is there --
# #426: 8 of 14 paired runs failed this way, 0 of 14 with the one-byte write
# (U64E fw bce4535e, 2026-09-22/23, paired).
write_bytes(transport, MAIN_LOOP + 2, bytes([TRAMPOLINE >> 8]))

# Poll sentinel for completion.  wait_for_memory, not a read_memory loop: the
# same code then works on VICE, where every read halts the CPU until resume()
# and a bare loop would freeze the program at its first read (#514).
if wait_for_memory(transport, SENTINEL, 0x42, timeout=30.0, poll_interval=0.1) is None:
    raise TimeoutError("subroutine did not complete")

# Read results from memory
result = read_bytes(transport, RESULT_ADDR, 32)
```

### U64 Turbo Speed Changes (reboot required)
When switching turbo speeds between REU-heavy workloads, use `reboot()` not `reset()`:
```python
# WRONG: soft reset leaves stale REU DMA state → hangs at some speeds
client.reset()
set_turbo_mhz(client, 32)
client.run_prg(prg_data)  # may hang!

# RIGHT: reboot() restarts the C64 side with cartridge + REU re-initialised
client.reboot()
time.sleep(8.0)  # ~8s before the device answers again
set_reu(client, enabled=True, size="512 KB")  # config write; see Gotcha 18
set_turbo_mhz(client, 32)
client.run_prg(prg_data)  # works reliably
```

On leak-prone firmware this loop is also the wedge shape: one `/Temp` attachment per `run_prg`, and a reboot between speeds does not collect them. Count the uploads a parametrized sweep will make before you run it, and see § "`/Temp` attachment hygiene" above.

#### Cross-backend speed/reset variant
When you hold a `C64Transport` (or `target.transport` from `UnifiedManager`), prefer the protocol APIs over `client.*` so the same code drives VICE and U64 (PR #122 / commit 4e70c84):

```python
target.transport.reset(scope="machine")   # VICE hard reset / U64 reboot()
time.sleep(8.0)                            # U64 only; VICE returns near-instantly
target.transport.set_speed(32)             # VICE: NotImplementedError; U64: 32 MHz
target.transport.set_speed(1)              # 1 MHz on both backends (warp off / turbo off)
target.transport.set_speed(None)           # "max speed" — VICE warp / U64 probed max (64 on C64U, 48 on U64E)
```

VICE raises `NotImplementedError` for `set_speed` multipliers other than `1` and `None` because the 6510 has no discrete CPU-speed steps natively; both work on default VICE targets (no text monitor needed — see Gotcha 20). On U64, `set_speed(None)` resolves to the device's true maximum via a cached CPU-Speed preset probe (48 fallback when inconclusive), and a generation-foreign multiplier raises `ValueError` locally when the probe succeeded. REU configuration is U64-only — there's no protocol-level cartridge-state shim, so REU-heavy benches drop to `client.*` for `set_reu(...)`.

### Verify Program Startup via Code Bytes (not screen text)
After `run_prg()`, screen RAM ($0400) may contain stale text from a prior run. Always verify startup by polling for known code bytes:
```python
# WRONG: stale screen text gives false positive
grid = wait_for_text(transport, "Q=QUIT", timeout=60.0)

# RIGHT: poll for known code at a program address (wait_for_memory keeps a VICE
# program running between reads; a bare read_memory loop would freeze it, #514)
parked = bytes([0x4C, MAIN_LOOP & 0xFF, (MAIN_LOOP >> 8) & 0xFF])  # JMP MAIN_LOOP
if wait_for_memory(transport, MAIN_LOOP, parked, timeout=60.0, poll_interval=0.5) is None:
    raise TimeoutError("program never parked at MAIN_LOOP")
```

### Don't read C64 memory during IEC I/O on an Ultimate (#573)

**In force until a released core carries the fix for
GideonZ/1541ultimate#1120** (none as of 2026-11-21; no core or FPGA version to
key on yet). Tracked by **#573**: every place this rule lives carries the tag
`#573`, so `grep -rn '#573' src .claude docs` lists them for retirement. Keep
`PrgFile.verify_load` (its docstring hits the grep too): a complete-LOAD check
stays correct on any core. The other `#573` tags on the Ultimate transport's
"each access stops the 6510 briefly" sentences stay true until the fix ships
and get reworded, not deleted, then.

A REST memory read stops the 6510 inside the firmware while the CIA timers and
the IEC processor keep running (on firmware with upstream #1252 a default read
no longer does; `mode=stop` still does, and see the next rule for what
the default read does instead, #705). A 1000-byte read halted it for 1.0-1.5 ms (U64E,
n=20, the development builds named in #1120); smaller reads, writes and the C64U
have not been timed. Treat every read as unsafe on every current core: that is
policy until a fix ships, not a measurement of each core. It covers `read_memory`/`read_bytes`, every screen and memory waiter
(`wait_for_text`, `wait_for_stable`, `wait_for_memory`, `ScreenGrid.from_transport`),
`watch_progress` and `verify_region`. If the halt lands in an IEC transfer, the
transfer can break. Measured on the U64E (builds in #1120):

- **LOAD from the emulated 1541 ends early with ST=$40 and no error.** 20/20
  exact with no reads, 16/20 with a 1000-byte read every 0.5 s, 1/13 back to back.
- **Printing to the virtual printer hangs the C64 at `$ED55`** (interrupts off, no
  timeout) or drops the end of the job. 6-8 of 10 runs froze with a read every 0.5 s;
  1 of 4 at 5 s; 0 of 4 at 30 s.
- `get_info()` does not halt (0 halts in 20 calls; 0 of 10 print freezes).

A longer poll interval lowers the rate; it does not remove it. VICE is not
affected (its monitor freezes the whole machine, drive included; reasoned, not
measured), so a test that polls during a LOAD can pass in the emulator and fail
on hardware. The one firmware-only change tried did not help (#1120: skipping
the stop left the halt in place, and no LOAD completed in 3 runs).

**Rule, on an Ultimate:** while the C64 is doing IEC I/O (LOAD, SAVE, printing,
SoftIEC) do not read its memory and do not type. Wait out a bound you know (poll
`client.get_info()` if you need a liveness signal), then read, and check every
LOAD with `PrgFile.verify_load`:

```python
prg = PrgFile.from_file("build/data.prg")
transport.write_memory(0xAE, b"\x00\x00")   # clear EAL: a LOAD that never runs then reads short
send_text(transport, 'LOAD"DATA",8,1')
send_key(transport, "\r")        # the last key: inject_keys polls $C6 only before a chunk
time.sleep(LOAD_BOUND_S)          # no screen or memory reads while the LOAD runs
check = prg.verify_load(transport)   # LOAD"DATA",8 (no ,1): start=0x0801
assert check.complete, check
```

Do not accept ST=$40 or matching bytes as proof: a complete LOAD also leaves
ST=$40, and a repeated LOAD of the same file leaves the earlier copy's tail in
RAM. Only the end pointer `$AE/$AF` (`check.end_pointer`, `check.short`) tells
them apart, and only for this LOAD if you cleared it first: a LOAD that was
never run (a dropped key, `?SYNTAX ERROR`) leaves the earlier LOAD's pointer.
`$AE/$AF` is registered harness scratch (`HARNESS_SCRATCH`): that matters for a
`MemoryArbiter` with an explicit zero-page `window=` (the default starts at
`$0200`) and for the `MemoryPolicy.from_prg` overlap warning.
Printing has no such check; compare the printer's output file.

### Don't make a default REST read while a program pushes to the Command Interface (#705)

On firmware with upstream GideonZ/1541ultimate#1252 a default `readmem` (the
"live" read) issued while the 6510 is writing command bytes to `$DF1D` can
duplicate one of them, with an OK status. Any address does it; longer reads do
it more often, and a screen read is 1000 bytes. So while the program under
test is pushing: no `read_memory`/`read_bytes`, no screen or memory waiter
(`wait_for_text`, `wait_for_memory`, `ScreenGrid.from_transport`), no
`watch_progress`. **Wait the push out, or read with
`transport.read_memory_stopped(addr, length)`** (or
`client.read_mem(..., mode="stop")`). The stopped read was clean in the 1-byte
measurements; longer stopped reads during a push are untested, and it is the
#573 read, so not during IEC or tape I/O.

The `uci_*` helpers' own routines already poll with the stopped read. This
rule is for your program and your reads. Numbers and evidence grades:
`docs/uci_networking.md` § "Host reads while a program pushes to `$DF1D`".

### Tape on an Ultimate: capture, playback, stimulus (#584)

**The recorder and the player are FPGA options, so check the device.** By
source: Ultimate-II+ / II+L have both; a 1541 Ultimate-II plays tapes but
captures only on a dual-drive build. Measured (2026-11-28, n=1 each,
read-only): an Ultimate 64 Elite and an Ultimate 64-II on firmware 3.15a
offer a capture item (on the Ultimate 64-II the driver first answered a
"SID changed. Please review settings" popup with Ok); that Ultimate 64-II is
a C64 Ultimate board on a build without the `COMMODORE` define, which
reports that product name. On the Elite and on the C64 Ultimate a capture and a playback have run
(below), and other Ultimate 64 family products are unknown. A device that
offers neither raises
`TapeUnsupportedError`.
Run `tape_require_supported(host, directory)` first; `tape_status` alone
cannot tell "unsupported" from "idle". A directory the firmware will not
write to also reads as unsupported unless you pass `tap_path=`; then a device
with a player and no capture item raises `TapeCaptureNotOfferedError` (the
directory is not writable, or the build has no recorder). **Source-read (menu names from
1541ultimate upstream `cc4af99e5`), and run on two devices:** `tests/test_tape_live.py` on an
Ultimate 64 Elite, 2026-11-30, n=2, 5 passed each time, on a work-in-progress firmware build
carrying the fix from GideonZ/1541ultimate#1167 (a capture started and finished on one
session; a played `.tap` loaded), and on a C64 Ultimate, 2026-11-30, n=2, 5 passed each time,
on the head of that pull request loaded into RAM, on its SD volume. Not
run on released firmware (the C64 Ultimate's 1.1.0 included) or on
firmware without #1167, and the harness has never been run against an Ultimate-II+. Full
page: `docs/tape.md`.
The firmware has no tape REST route, so these go through the Remote Menu
(telnet) and `storage_*` (FTP). Hold the `DeviceLock` for the whole sequence.

Capture what the C64 writes to the cassette port:

```python
tape_require_supported(host, "/USB1/captures")                # raises if none is offered
stim = build_tape_pulse_stimulus(3000, tap_value=0x30,        # 3000 pulses, 384 cycles each (CPU at 1 MHz)
                                 lead_in_units=120)           # after about 40 s of waiting
run = start_tape_stimulus(target, stim)                       # at a BASIC prompt; typed SYS: the last RAM write
with tape_capture(host, "/USB1/captures", "run1") as cap:     # Tape > "Capture save to TAP"
    in_time = run.seconds_to_first_pulse()                    # > 0: the capture was in time
    run.wait()                                                # a sleep; no read, no write
res = cap.result                                              # Finish, on the same session
assert in_time > 0 and run.finished() and res.status == "ok", res
near = [p for p in res.tap.pulses() if abs(p - stim.period_cycles) <= 8]
assert len(near) >= stim.pulses - 1
```

Play a tape and prove the C64 loaded from it:

```python
prg = tape_test_program()                                     # valid BASIC at $0801
storage_put_file(host, "/USB1/captures/known.tap", build_tap_from_prg(prg))
res = tape_load_and_verify(target.transport, host, "/USB1/captures/known.tap", prg)
assert res.loaded, res.check
```

Rules:

- **Never capture to `/Temp` or `/Flash`** (refused before any menu key), never
  to fill a volume, and always use the `with` form, which finishes on the way
  out: the file grows with every pulse. An existing name is refused; a capture
  never overwrites.
- **One Remote Menu session per capture (GideonZ/1541ultimate#1166).** The
  recorder keeps the user interface of the session that sent it its last
  command, and a session's user interface is deleted when the session ends.
  `tape_capture` keeps the starting session open, finishes on it, and closes
  it only once nothing records behind it. If the session is gone it raises
  `TapeCaptureSessionLostError`; if it is connected but shows something the
  driver does not act on it raises `TapeCaptureSessionStuckError`, leaves the
  session open and does not drive it again. The Finish ENTER is never sent
  twice, also when the lock is lost right after it. Either way no other session
  finishes, and the capture may still be recording (`docs/tape.md`
  § "One session per capture" has the ways out). If entering the `with` raised
  after the capture began, `tape_capture_in_progress(host)` returns the handle. `Error during tape capture.`
  on the session is answered with one Ok and raised as `TapeCaptureFailedError`;
  while it stays on the session the session is never closed by the harness.
  Never send a UCI Finish (`uci_control_command`) after a Remote Menu capture
  or cancel on firmware without #1167.
- **No memory write inside a capture either (#573).** Like a read, a REST write stops
  the 6510. Start the C64's program before the block (`start_tape_stimulus`
  with `lead_in_units`), sleep inside it, read after it.
- **No memory or screen reads while the 6510 does cassette I/O (#573).** A
  REST read stops the CPU while the tape hardware runs on, which stretches the
  pulse being read or written (reasoned from the IEC measurement; not measured
  for tape). Wait by time, then read. `tape_load_and_verify`, `run_tape_stimulus`
  and `TapeStimulusRun` do; do not add a `wait_for_text("READY.")` in between.
- **The cassette buffer `$033C-$03FB` is the KERNAL's during a tape LOAD/SAVE.**
  No `jsr()`/`run_subroutine` on a U64 (trampoline at `$0360`), no
  `liveness_probe`/`assert_healthy` (`$0334-$03B3`, and it bypasses the
  transport policy), no REU extract (`$03C0` park). Start programs with
  `run_prg_via_sys`. `cassette_buffer_reserved(transport)` reserves the buffer
  in the transport's `MemoryPolicy` for a block, so a stray
  `transport.write_memory` raises instead of corrupting the header.
- **Delete a capture only after `tape_status(host).recording` reads False.**
  A Tape menu with a label the driver does not know raises instead of reading
  as idle, and the capture's finish raises `TapeCaptureNotStoppedError` when it
  stopped nothing but the file's length field is still zero.
- **Menu items are chosen by name**; `Stop Tape Playback` exists only while
  paused, so `tape_stop` pauses first. `tape_status(host).playing` can stay
  true after a load has finished: it is not a completion signal.
- A plain `LOAD` relinks BASIC line pointers: load a real BASIC program
  (`tape_test_program`) or the bytes will not compare equal.

### Debug stream is rate-capped at 1 MHz-equivalent (turbo gives a 1/N sampled view)

The U64E FPGA emits the UDP debug stream at a fixed rate of **~1.02M bus-cycle entries/sec** (2,842-2,843 packets/sec on the NTSC U64E at 1 MHz, wired host, #432) regardless of the CPU's actual turbo speed. That matches the 6510's native rate at 1 MHz, so `DebugCapture` at 1 MHz is essentially cycle-accurate. At higher turbo speeds you receive a **uniformly sampled 1/N view** of the real bus — at 48 MHz only ~2% of cycles reach the host; turbo speed itself adds no sequence gaps, because the rate limit is at the FPGA source. Measured in `tests/test_u64_debug_stream_speed_live.py`. **`packets_dropped` is not zero in general** (#424): the bench's own loss ran 0.4-45% of packets per 1 s capture, placed at the host's Wi-Fi downlink and load-dependent (#356).

```python
# WRONG: try to capture a complete trace while running at turbo speed
set_turbo_mhz(client, 48)
cap = DebugCapture(port=11002, multicast_group="239.0.1.66", device_host=client.host)
cap.start()
client.stream_debug_start("239.0.1.66:11002")
# ... run the target routine ...
# result.trace contains ~1/48 of the cycles. Fine for PC-distribution
# statistics; useless for exact call graphs, cycle counts, or sequential
# bus-state analysis.

# RIGHT: drop to 1 MHz for the capture window when you need completeness.
# restore_speed_defaults writes CPU Speed and Turbo Control back to the
# firmware defaults (1 MHz, turbo Off on a factory-default device);
# set_turbo_mhz(client, 1) also runs at 1 MHz but leaves Turbo Control = Manual.
restore_speed_defaults(client)
cap.start()
client.stream_debug_start("239.0.1.66:11002")
# ... run the target routine ... (it runs 48x slower — budget accordingly)
# result.trace is now essentially every bus cycle.
```

What to use turbo-speed capture for: aggregate statistics that tolerate uniform subsampling (which addresses are hit, hot-path frequency, read/write ratios). What *not* to use it for: call-graph reconstruction, exact cycle counting, transition chains (any read-modify-write, IRQ-entry sequence, or timing-sensitive inspection).

The `multicast_group=` argument on `DebugCapture` receives the U64's default `Stream Debug to` destination, the multicast group `239.0.1.66:11002`. **A multicast join receives only when it is made towards the device** (#399, U64E fw bce4535e, 2026-09-23, host wired on the device's LAN, n=3 per arm): `device_host=` (or an explicit `multicast_interface=`) on `AudioCapture`/`DebugCapture`/`VideoCapture` received the group in every arm, while the default INADDR_ANY join received 0 in 6/6 because the kernel routes `239.0.1.x` via the VPN on this bench; a default join whose route is a tunnel now logs a WARNING naming it (#494). Over Wi-Fi no join received anything (#461), so unicast is the fallback there.

### Suspected debug-stream rate degradation (unverified)

**Unverified (#431).** Delivery was observed to drop to 30–90% of the configured rate after long runs and to recover after `reboot()` but not `reset()` (#81) — but the host's Wi-Fi downlink reproduces that signature with no FPGA involvement, and there has been no wired-host reproduction. Treat `reboot()` as a remedy that helped, not a diagnosis; it is a C64-level reset and neither the FPGA nor the firmware is reloaded. For multi-routine benches, `DebugCapture.with_fresh_fpga(client)` reboots, settles (`reboot_settle_seconds=12.0`) and returns a freshly constructed `DebugCapture` ready to `.start()`.

```python
from c64_test_harness.backends.u64_debug_capture import DebugCapture

for routine in routines:
    cap = DebugCapture.with_fresh_fpga(
        client,
        capture_kwargs={"port": 11002, "multicast_group": "239.0.1.66",
                        "device_host": client.host},
    )
    cap.start()
    client.stream_debug_start("239.0.1.66:11002")
    run_routine()
    result = cap.stop()
```

This helper never calls `poweroff()` — `reboot()` is the right primitive for clearing REU/DMA stuck state.

### Recovering a stuck Ultimate 64

Three failure modes show up when driving a U64 hard from a test run:

- **CPU stuck (alive-but-hung 6510):** HTTP still works, but the running program has wedged the CPU. A soft `reset()` clears it instantly.
- **REU / DMA stuck:** typically after turbo-speed switches with REU-heavy workloads. A soft reset is not enough; only `reboot()` (~8s, a C64-level restart with cartridge and REU re-initialised) clears it.
- **Runner subsystem wedged:** the device is otherwise reachable (HTTP + `/v1/version` respond) but `run_prg` returns the firmware's `"Cannot open file"` signature and refuses new programs. `recover()` clears it **when the cause is runner state**.
- **`/Temp` attachment accumulation (leak-prone firmware only):** the *same* `"Cannot open file"` signature, and the one failure mode on this list that `recover()` cannot touch — because past a point it is not a runner fault at all but a **firmware crash** (issue #153; the C64 keeps running while the firmware stops answering both the network and the physical menu button). The attachments are the trigger and **neither `reset()` nor `reboot()` deletes them**, so both "succeed" and the next upload wedges identically, and the UCI bridge goes with it. That is measured, not inferred: on the C64U (2026-09-10, under the lock, FTP either side) one POST left `temp0008`, and a `reboot()` plus 6 s settle left `temp0008` exactly where it was. The mechanism agrees — `/Temp` is a FAT filesystem on a firmware **RAM disk** (`ramdisk.cc:25-42`) and `machine:reboot` is a C64-level reset that never restarts the firmware. **So accumulation is across runs, not within one**: a fresh test session inherits every attachment the previous one left, and "I rebooted between runs" is not cross-run protection. Distinguish it by history, not by the error: if the session has been uploading (`run_prg`, `load_prg`, POST `writemem` above the threshold) against a device whose `DeviceCapabilities.writemem_post_safe` is `False`, assume this one first. The fix is a `/Temp` GC, not a reboot; once the device is in this state it is out until the owner power-cycles it. See § "`/Temp` attachment hygiene" above.

`recover()` escalates `reset()` -> probe -> `reboot()` -> probe and returns `"reset"` or `"reboot"` to indicate which step succeeded. `runner_health_check()` posts a tiny no-op PRG and raises `Ultimate64RunnerStuckError` on the wedged-runner signature.

**`runner_health_check()` is itself a body-carrying call** — it POSTs that tiny no-op PRG, so on leak-prone firmware every probe costs one more attachment. Never poll it in a retry loop on such a device: a health check used to "wait for the runner to come back" is the fastest way to add attachments to the `/Temp` that fills and crashes the firmware.

**Caveat — `recover()`'s liveness probe is REST-only.** It declares success the moment REST answers, so for wedges that live *below* REST (FPGA / REU / DMA / UCI state, where REST typically stays healthy throughout) it returns `"reset"` without fixing anything, and the next run wedges identically. For FPGA-tier symptoms call `client.reboot()` directly instead of `recover()`. Known worst case: the UCI STATE-bit wedge after sustained `SOCKET_WRITE` (issue #112) survives even `reboot()` — fail fast and require a physical power-cycle rather than papering over it with a retry loop.

```python
from c64_test_harness.backends.ultimate64_helpers import recover, runner_health_check
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64RunnerStuckError, Ultimate64UnreachableError,
)

try:
    runner_health_check(client)
except Ultimate64RunnerStuckError:
    # Runner wedged but device alive — recover() will clear it.
    step = recover(client)  # returns "reset" or "reboot"
    runner_health_check(client)  # confirm the runner is back
```

If both `reset()` and `reboot()` fail to bring the device back, `recover()` raises `Ultimate64UnreachableError` and the device needs a physical power-cycle.

**Never use `poweroff()` for recovery — it disconnects the device until manual physical power-cycle. Use `reboot()` (or `recover()` which escalates to it).**

---

## Pattern 11: UCI Networking on Ultimate 64 Elite

U64E cannot emulate CS8900a/RR-Net, but firmware exposes socket-level TCP/UDP via the **Ultimate Command Interface** at `$DF1C-$DF1F`. `c64_test_harness.uci_network` provides 6502 code builders + Python helpers.

```python
from c64_test_harness import (
    uci_probe, uci_get_ip, uci_tcp_connect,
    uci_socket_write, uci_socket_read, uci_socket_close,
)

# Enable UCI (must be on in firmware config — see gotcha below)
assert uci_probe(transport) == 0xC9   # UCI_IDENTIFIER

ip = uci_get_ip(transport)
print(f"U64 IP: {ip}")

sock = uci_tcp_connect(transport, host="192.168.1.10", port=80)
uci_socket_write(transport, sock, b"GET / HTTP/1.0\r\n\r\n")
data = uci_socket_read(transport, sock, max_len=893)   # above 253 drains every Data More block (#420)
# Up to 1472 (NET_MAX_SOCKET_READ) needs firmware carrying upstream #802: above 893
# raises ValueError before any write on a grade that rules it out or is missing
# (the C64U on 1.1.0, an unprobed client), and 894 exactly on a bare "3.15" grade until a read above 893 has come back whole (#479, #644; a "3.15a" string grades True).
uci_socket_close(transport, sock)
```

### Turbo-safe fence — use at U64 speeds ≥ 4 MHz

On real U64E, the FPGA behind `$DF1C-$DF1F` needs ~38 µs wall-clock between consecutive register accesses. At 1 MHz the bus cycle is slow enough; at 4/8/24/48 MHz the CPU outruns the FPGA → double-latched writes, stale reads, UCI protocol corruption. Every builder and helper accepts an opt-in `turbo_safe: bool = False`:

```python
# At U64 turbo speeds, pass turbo_safe=True to every UCI call
uci_probe(transport, turbo_safe=True)
uci_get_ip(transport, turbo_safe=True)
sock = uci_tcp_connect(transport, "host", 80, turbo_safe=True)
```

This emits a nested delay-loop fence (~52 µs at 48 MHz, ~2.5 ms at 1 MHz, 16 bytes per site), adds a 255-iteration settle after every `PUSH_CMD`, and converts short branches over fence expansions to `JMP` trampolines. Fence tuning is exposed as public constants: `UCI_FENCE_OUTER=5`, `UCI_FENCE_INNER=100`, `UCI_PUSH_SETTLE_ITERS=0xFF` — minimum is OUTER=3/INNER=122 (~38.4 µs), defaults provide 35% margin. Default is `turbo_safe=False` for backward compat.

**`scripts/probe_uci_network.py` and `tests/test_uci_tcp_echo_live.py` are NOT turbo-safe** (they hand-write 6502 outside the builders) — they only run at stock 1 MHz.

### UCI gotchas

1. **UCI must be enabled in U64 config.** "C64 and Cartridge Settings" → "Command Interface" → "Enabled". Use `get_uci_enabled()` / `enable_uci()` / `disable_uci()` for transient activation in tests — do not save it to flash (the bench baseline is flash == factory default, where it is Disabled). No reset is needed after `enable_uci` on the U64E (#270, PR #409). `Cartridge Preference = External` takes the slot off the bus while `Command Interface` still reads Enabled; routines then raise `UCIInterfaceAbsentError` (#359, PR #394).
2. **Every routine opens with an ABORT and waits for the firmware to take it.** The builders write `CMD_ABORT` (`$04` to `$DF1C`) and poll until `BIT_ABORT_PENDING` (`$04`) clears before writing the command (#476); a fixed delay lost the command bytes intermittently at 48 MHz. Hand-written routines must do the same.
3. **Wait for the reply to be valid, not for bit 0.** After `PUSH_CMD`, poll `$DF1C` until STATE bit 5 or ERROR (`$28`) is set (#490): bit 0 clears before the firmware copies the reply, and a drain in that window stores nothing while the status still reads `00,OK`. Then read `$DF1E` / `$DF1F` consecutively with **no** control write between bytes (the read strobe advances the queue), and write `CMD_NEXT_DATA` (`$02`) **once**, after both queues are drained — a per-byte `$02` truncates the reply to one byte (#155). The builders do all of this.
4. **`GET_IP_ADDRESS` needs an interface index byte (0x00) as parameter.** Helper does this.
5. **Routine dispatch uses SYS + keyboard buffer.** `_execute_uci_routine` writes the routine, types SHIFT+RETURN (so a character left on the cursor line cannot turn it into `XSYS49152`, #658), then `SYS<addr>`, and presses RETURN — it does NOT patch `IMAIN`. Don't assume IMAIN is touched.
6. **UCI builders emit `turbo_safe` delays that widen short branches.** If you copy builder output into your own routine, preserve the `JMP` trampolines over fence expansions.

### Reference

- Docs: `docs/uci_networking.md`
- Live tests: `tests/test_uci_turbo_live.py` (gated by `U64_HOST` + `U64_ALLOW_MUTATE`)
- The control target, not sockets: `uci_control_command` (identify only by default) and the whole REU to or from a file on the device's storage, `reu_save_to_file` / `reu_load_from_file` (#607). Both need the `DeviceLock` and enable nothing; the REU pair refuses unless `RAM Expansion Unit` is `Enabled` and `REU Preload Offset` is `0 KB`. Contract and evidence in REFERENCE (`uci_network`) and `docs/uci_networking.md` § "The REU to and from a file". `extract_reu_contents` / `extract_snapshot(include_reu=True)` use that path by default on an Ultimate for a REU of at least 512 KB when its prerequisites hold (Command Interface already enabled, FTP File Service on, a writable volume, a BASIC prompt, REU size equal to the request) and stage otherwise; pass `method="staging"` (`reu_method=` on the snapshot) when the point is to exercise the staging window, `method="file"` to fail instead of falling back. A REC transfer must not cross a 512 KB line of the REU (the part past it lands 512 KB lower): split it.
- The same fence approach is mirrored in c64-https (`src/net/uci/uci_regs.inc` — `uci_fence` macro with identical tuning).

---

## Pattern 12: Memory Safety with `MemoryPolicy`

The harness writes to fixed scratch addresses (authoritative list: `HARNESS_SCRATCH` in `memory_policy.py`, rendered into `docs/memory_safety.md` by `scripts/gen_memory_table.py`; highlights: `$0334` jsr trampoline, `$0360`+`$03F0`-`$03F1` `run_subroutine`, `$0277`/`$00C6` keyboard buffer, `$C000-$C3FF` UCI block, `$C400-$CAC1` UCI socket-write and multi-block read scratch, `$C000-$C03F` + `$C100-$C3E1` RR-Net peek and consume routines, `$C000`+`$0339`+`$033C` SID player, `$CF00` test-suite BASIC-restore stub). If the consumer's program also occupies those addresses, host-side `write_memory()` calls silently corrupt RAM — the 6502 has no MMU and no exception fires. `MemoryPolicy` is the transport-layer guard that catches collisions before any byte hits the wire.

### Default is permissive — no behaviour change for existing tests

`MemoryPolicy()` (and `MemoryPolicy.permissive()`) is the empty policy with `unknown=ALLOW`. Every existing test passes unchanged. The check is short-circuited when the policy is permissive, so the zero-config path has no overhead.

### Opt in: cheapest signal is `MemoryPolicy.from_prg(prg)`

Reserves the PRG's load span and defaults `unknown=UnknownPolicy.WARN` so writes outside the load image emit a `UserWarning` but pass:

```python
from c64_test_harness import MemoryPolicy, UnknownPolicy
from c64_test_harness.verify import PrgFile

prg = PrgFile.from_file("build/program.prg")
target.transport.memory_policy = MemoryPolicy.from_prg(prg)
# Now any write into the PRG's load span raises MemoryPolicyError.
```

### Programmatic: declare safe + reserved regions explicitly

```python
from c64_test_harness import MemoryPolicy, MemoryRegion, UnknownPolicy

policy = (
    MemoryPolicy.permissive()
    .with_reserved(MemoryRegion.parse("$4200-$50FF", note="X25519 RODATA"))
    .with_safe(MemoryRegion.parse("$C000-$CFFF", note="harness scratch"))
    .with_unknown(UnknownPolicy.DENY)
)
target.transport.memory_policy = policy
```

`MemoryPolicy` is frozen — every `with_*` returns a new instance. `MemoryRegion.parse` accepts `"$XXXX-$YYYY"` (inclusive), `"$XXXX+N"`, or a bare `"$XXXX"` (single byte).

### Wire-up via `HarnessConfig` / `UnifiedManager`

`HarnessConfig.from_toml(...)` parses `[memory]` sections automatically. `UnifiedManager(memory_policy=cfg.memory_policy)` stamps the policy onto every acquired transport — no per-test wiring needed:

```toml
# config.toml
[memory]
prg = "build/program.prg"          # optional: reserves the PRG load span
unknown_policy = "warn"            # allow | warn | deny
safe_regions = ["$C000-$CFFF", { range = "$0334", note = "jsr scratch" }]
reserved_regions = [{ range = "$4200-$50FF", note = "X25519 RODATA" }]
```

```python
from c64_test_harness import HarnessConfig, UnifiedManager

cfg = HarnessConfig.from_toml("config.toml")
with UnifiedManager(backend="vice", memory_policy=cfg.memory_policy) as mgr:
    with mgr.instance() as target:
        # target.transport.memory_policy is set automatically
        ...
```

### Per-call override escape hatch

When you genuinely need to write into a reserved region for one call (fault injection, deliberate corruption testing), pass `override="<reason>"`. The override is logged at WARNING level so it's visible in test output:

```python
target.transport.write_memory(0x4200, payload, override="fault injection")
```

### `MemoryArbiter` is the allocator helper, not the safety net

```python
from c64_test_harness import MemoryArbiter

arbiter = MemoryArbiter(policy=cfg.memory_policy)
trampoline_addr = arbiter.alloc(117, name="trampoline")
# trampoline_addr is guaranteed to pass policy.check_write
```

The arbiter walks the policy's free space and hands out addresses guaranteed to pass `check_write` — the guarantee is enforced: `alloc()` verifies every candidate via `policy.check_write` before returning it (a reserved-only policy with `unknown="deny"` and no `safe_regions` is unallocatable, and the `MemoryArbiterError.trace` says so). **But even code that bypasses the arbiter and hardcodes an address is still checked at the transport** — the policy is the safety mechanism; the arbiter is just ergonomics for "where can I put this scratch?". `arbiter.policy_with_allocations()` produces a derived policy reserving the allocations, useful when you want the arbiter's claims visible to subsequent checks.

### What the policy does NOT cover (acknowledged residual risk)

- Writes the running 6502 makes itself (no host visibility — mitigation is `PrgFile.verify_region` as a post-test structural check).
- Banking transitions (toggling `$01` to expose RAM under ROM): the 16-bit MemoryPolicy plane can't disambiguate. Declaring `$A000-$BFFF` is safe but over-conservative.
- REU / cartridge overlays: separate address plane; deferred.
- Dynamic runtime allocation by the consumer's program: policy is static at write-time.

Full design and the harness's own scratch-address table in `docs/memory_safety.md`.

---

## Pattern 13: Cross-Backend Snapshot

Round-trip the running RAM + CPU port state (and optionally REU contents) between VICE and Ultimate 64 using VICE's native `.vsf` format as the wire (PR #115 / commit 45a5844). Useful for "capture a state on the fast emulator, replay it on hardware to confirm timing-sensitive behaviour" — or the reverse.

**Wired layers**: RAM + CPU port (Phase A) and REU contents (issue #134; `extract_snapshot(..., include_reu=True)` staging-window extract, SocketDMA `REUWRITE` restore). CPU registers, CIA/VIC/SID register state, drive images, and cartridge bytes are **not** captured yet (see `docs/snapshot_interop.md` for the per-layer matrix). On the U64 side, several layers are not even observable: the REST API has no readback for cart bytes, disk images, or REU memory; the 6510's registers aren't directly observable.

**I/O window caveat**: extract captures I/O-view bytes for `$D000-$DFFF` (live register reads, not RAM under I/O), and `restore_snapshot` **skips** that window except color RAM `$D800-$DBFF` — blind writes into live registers could fire a spurious REU DMA via the REC command register at `$DF01`. The RAM round-trip guarantee is `$0000-$CFFF` + color RAM + `$E000-$FFFF`, not the full 64 KB.

```python
from c64_test_harness import (
    extract_snapshot, restore_snapshot, Snapshot,
)

# Capture on whichever backend currently has interesting state.
snap = extract_snapshot(source_target.transport)

# Persist as VICE-consumable .vsf — usable both as a checkpoint and as
# something you can hand to a stock VICE x64sc -snapshot <file>.
vsf_bytes = snap.to_vsf()
open("checkpoint.vsf", "wb").write(vsf_bytes)

# Later, on the same or other backend: load and restore.
loaded = Snapshot.from_vsf(open("checkpoint.vsf", "rb").read())
restore_snapshot(dest_target.transport, loaded)
```

`restore_snapshot()` threads `override="snapshot-restore"` through every `write_memory` call automatically so the bulk restore crosses `MemoryPolicy`-reserved regions without raising; one WARNING is logged per restore so the bypass is visible in test logs.

**Why the rename**: top-level helpers were originally `extract_state` / `restore_state` and were renamed in PR #126 (373da4e) to avoid colliding with the U64 helper `snapshot_state` / `restore_state` in `ultimate64_helpers` (which captures turbo + REU + cartridge **config**, not RAM). Both APIs coexist.

**What you cannot do yet**:
- Resume execution from a captured PC — the snapshot is a seed, not a resume.
- Snapshot live drive image contents on U64 (REST has no readback).
- Round-trip CIA/VIC/SID register state or CPU registers (planned phases — restore skips the I/O window, see above).

---

## Common Gotchas

### 1. Never Use ViceProcess or PortAllocator Directly
**Wrong:**
```python
allocator = PortAllocator(port_range_start=6511, port_range_end=6530)
port = allocator.allocate()
config = ViceConfig(prg_path=PRG_PATH, port=port, ...)
with ViceProcess(config) as vice:
    transport = BinaryViceTransport(port=port)
```
**Right:**
```python
config = ViceConfig(prg_path=PRG_PATH, warp=True, ntsc=True, sound=False)
with ViceInstanceManager(config=config) as mgr:
    inst = mgr.acquire()
    transport = inst.transport  # port, PID, transport all managed
```
**Why:** Parallel Claude agents using `ViceProcess` directly will collide on ports (default 6502) and kill each other's VICE processes. `ViceInstanceManager` uses OS-level `bind()` + file-based `flock()` locks for cross-process-safe port reservation, verifies PID ownership after startup, and retries with backoff on failure.

### 2. PETSCII Filename Case
c1541 stores uppercase ASCII as shifted PETSCII ($C1-$DA), but the C64 keyboard generates unshifted ($41-$5A). Always use **lowercase** `c64_name`:
```python
# WRONG: C64 can't find "MYFILE" from keyboard
img.write_file("myfile.seq", c64_name="MYFILE", file_type=FileType.SEQ)

# RIGHT: lowercase matches keyboard input
img.write_file("myfile.seq", c64_name="myfile", file_type=FileType.SEQ)
```

### 3. Program State After jsr()
After `jsr()` returns the CPU is paused and the breakpoint is deleted, but **where** it is paused depends on `preserve_state`:

- **Default (`preserve_state=True`)** — `PC`/`SP`/`FL`/`A`/`X`/`Y` have been written back to their pre-call values in one register command, so the CPU is parked wherever the monitor originally halted it, not on the trampoline, holding the registers it had there. `resume()` carries on with the interrupted program, interrupt handler included. This is what stops a mid-IRQ call from abandoning the handler's frame and masking interrupts for the rest of the run, and a call that landed mid-loop from resuming an `STA $02,X` with the routine's `X` (#556).
- **`preserve_state=False`** — nothing is put back and the CPU sits on the NOP after the trampoline's JSR with the routine's registers, which is the pre-0.13 behaviour. Use it when the code that runs next must receive what the routine left in `A`/`X`/`Y`.

Either way the returned dict holds the *routine's* registers. Read the return value, not the machine. To return to the running program:
```python
transport.resume()  # Resumes the pre-call program (or the trampoline, if preserve_state=False)
```

**Typing `RUN` after direct `jsr()` calls: return to BASIC first.** With the default, `resume()` continues whatever was running when the monitor halted the machine. If that was your program's own loop and not the BASIC prompt, a typed `RUN` goes to that program, which ignores it, and nothing reports an error. Before 0.13.0 the CPU was left paused on the trampoline instead, and a `resume()` ran on into the bytes after it; the downstream report in #552 says its tests relied on the machine drifting back to BASIC from there.

Re-enter BASIC through its warm start, the target of the vector at `$A002`, then type:
```python
STUB = 0xCF00   # 4 free bytes. The library does not write $CF00 (this repo's test fixture and two probe scripts do); check your own program's map
transport.write_memory(STUB, bytes([0x58, 0x6C, 0x02, 0xA0]))   # CLI ; JMP ($A002)
goto(transport, STUB)                    # one-way jump; sets PC and resumes
wait_for_stable(transport, timeout=5.0)  # let READY. land; resumes on exit
send_text(transport, "RUN")
send_key(transport, "\r")
wait_for_text(transport, "Q=QUIT", timeout=60.0, verbose=False)
```
- **Do not jump into the KERNAL idle loop (`$E5CD`) instead.** That address is inside a call frame, so it works only if the stack already holds that frame. The monitor halts the CPU at an arbitrary point, sometimes inside the interrupt handler, and the next RETURN then pops the wrong frame. The warm start rebuilds the stack pointer, so it does not depend on where the halt landed. This is the defect fixed in this repository's own `_restore_basic` fixture (`tests/test_vice_core.py`, issue #170; details in `docs/vice_upstream_bugs.md`).
- **No public helper does this.** `goto()` is the public part; the stub is four bytes. In-tree users of the same idiom are `_restore_basic` (the stub above at `$CF00`, then it clears the keyboard buffer count at `$C6` and waits for the screen to settle) and `sid_player.play_sid_vice` (`JMP ($A002)` at `$0339`).
- **What it leaves alone.** By that fixture's reading of the ROM, the warm start does no `NEW` and no `CLR`, so a loaded BASIC program survives. It is not a reset: whatever your program changed (vectors, I/O, zero page) stays changed. That differs from the old path: per the comment in `sid_player.py`, the pre-0.13 drift went through a BRK into the KERNAL's BRK handler, which calls RESTOR and resets the IRQ vector (not reproduced here). A program that hooks `$0314` or changes I/O must undo that itself, or be restarted with a reset. The jump goes through a BASIC ROM vector, so the ROM must be mapped in when it runs.
- **VICE only.** `goto()` needs CPU register access, which the U64 does not have.
- **Evidence.** `tests/test_return_to_basic_vice.py` (VICE 3.10, 2026-12-08; 12 consecutive module runs, each test and each arm 12/12). Setup: a BASIC program, the CPU parked in a `JMP *` loop with `goto(cold=True)`, one `jsr()`, then a typed `RUN`. The recipe above makes `RUN` print the program's output. A `JMP $E5CD` stub instead does not (12/12). Paired contrast, `resume()` then `RUN` with no recipe: after the default `jsr()` (`preserve_state=True`) nothing prints, `RUN` stays unread in the KERNAL keyboard buffer and the RETURN is still held in VICE's feed queue (12/12); after `jsr(preserve_state=False)`, the pre-0.13 behaviour, `RUN` prints (12/12). So the recipe is needed because a default `jsr()` returns the CPU to wherever it was parked. Not shown: the downstream project's own suites (#552), or why the pre-0.13 path ends in BASIC. The equivalent steps `CLI` (the ROM warm start does its own) and the `wait_for_stable` before typing were not load-bearing in mutation runs of this test; the recipe keeps them.

### 4. Large Memory Operations
`read_bytes()` and `write_bytes()` work for any size — binary transport has no limits (4096+ verified):
```python
write_bytes(transport, addr, large_data)  # Any size works
data = read_bytes(transport, addr, 512)   # Any size works
```

### 5. SEQ File Secondary Address
For reading sequential files on the C64, SETLFS secondary address must be >= 2:
```python
# SA=0 is LOAD mode, SA=1 is SAVE mode, SA>=2 is data channel
# In 6502: LDA #$02; LDX #$08; LDY #$02; JSR SETLFS
```

### 6. wait_for_text() Verbose Flag
Default `verbose=True` dumps the entire screen on every poll. Use `verbose=False` unless actively debugging:
```python
# WRONG: floods output with screen dumps
grid = wait_for_text(transport, "READY", timeout=30.0)

# RIGHT: quiet polling
grid = wait_for_text(transport, "READY", timeout=30.0, verbose=False)
```

### 7. Timing Between Keyboard Operations
No sleep is needed between `send_text()` and `send_key()`, and on VICE one does nothing. VICE's Keyboard Feed queues the keys in the emulator and, like every monitor command, leaves the 6510 halted: the KERNAL sees them only once something resumes the machine -- normally the `wait_for_text()` that follows (measured: `PRINT` typed then `time.sleep(0.5)` without a resume, 0/5 echoed; with `resume()`, 5/5). On the U64 `inject_keys` itself waits for the 10-byte KERNAL buffer to drain between batches.
```python
send_text(transport, "HELLO")
send_key(transport, "\r")
wait_for_text(transport, "RESULT:", timeout=10.0, verbose=False)  # resumes: keys delivered
```

### 8. Window Focus Stealing
VICE windows steal keyboard focus when launched, disrupting the user's work — on macOS the GTK3 build activates the app even with `-minimized`. `ViceConfig.console` defaults to `True`, passing `-console`: the full emulation runs headless (binary monitor, screen RAM, palette, `-exitscreenshot` all work) and no window is ever created. Do **not** set `console=False` unless the user explicitly needs a visible window:
```python
# Default — headless, no window, no focus steal (correct for automated testing)
config = ViceConfig(prg_path="build/prog.prg", warp=True, sound=False)

# Only if user needs to see the VICE window (minimize= then applies)
config = ViceConfig(prg_path="build/prog.prg", console=False, minimize=False)
```

That `-console` actually suppresses the window — rather than merely appearing in argv — is measured by `tests/test_vice_headless.py`, which launches and asks LaunchServices. If you touch that probe, judge **only** the name field, the first line of `lsappinfo info -only name <pid>`: an unbundled binary like `x64sc` reports `bundleID`, `bundle path` and `executable path` as `[ NULL ]` even while its window is up, so testing the whole output for `[ NULL ]` returns 0 for every process — Finder and Dock included — and quietly turns the two `-console` assertions into vacuous passes (measured 2026-09-16, macOS Darwin 27).

### 9. Multi-Agent VICE Process Safety
When multiple agents run VICE in parallel, never `pkill x64sc` — it kills other agents' instances. Use the PID from `ViceInstance` to manage only your own processes:
```python
inst = mgr.acquire()
my_pid = inst.pid  # Track this PID

# Later, if you need to force-kill YOUR instance only:
import os, signal
if my_pid is not None:
    os.kill(my_pid, signal.SIGTERM)
```

After `run_parallel()`, each `SingleTestResult` has a `.pid` field identifying which VICE process ran it.

**Port allocation is cross-process safe.** `ViceInstanceManager` uses `PortAllocator` internally with dual-layer protection: OS-level `bind()` reservations and file-based `flock()` locks. The file lock bridges the TOCTOU gap between closing the reservation socket and VICE binding to the port, so overlapping startup from independent processes is completely safe — no stagger delay needed. After VICE starts, PID ownership is verified via `/proc/net/tcp` (Linux) or `lsof` (macOS) to ensure the correct VICE process is listening. Failed acquisitions retry with exponential backoff (configurable via `max_retries`, default 3).

**VICE startup crashes:** When 5+ VICE instances launch simultaneously, ~2 of 5 have crashed with rc=1 from X11/GTK resource contention (observed on Linux with windowed VICE; not re-measured under the default headless `console=True`). The manager detects this within ~1s and retries automatically. No special handling needed by callers.

**Validated:** 3 concurrent agents x 6 workers x 5 phases (lock-only, vice, mixed, crash, exhaustion), zero failures. See `scripts/stress_cross_process.py`.

### 10. jsr() Uses Events, Not Polling
`jsr()` uses binary monitor checkpoints and `wait_for_stopped()` — no polling overhead. It works reliably for both short and long-running computations, even in warp mode:
```python
# Event-based — works for any duration
regs = jsr(transport, labels["fast_fn"], timeout=5.0)
regs = jsr(transport, labels["slow_fn"], timeout=300.0)
```

### 11. Build Verification
Always build fresh and verify the PRG exists before testing:
```python
subprocess.run(["make", "clean"], capture_output=True, cwd=PROJECT_ROOT)
result = subprocess.run(["make"], capture_output=True, text=True, cwd=PROJECT_ROOT)
if result.returncode != 0:
    print(f"Build failed:\n{result.stderr}")
    sys.exit(1)
assert os.path.exists(PRG_PATH), f"{PRG_PATH} not found after build"
```

### 12. Label Verification
Check all required labels before starting tests:
```python
labels = Labels.from_file(LABELS_PATH)
required = ["sha256_init", "sha256_hash", ...]
for name in required:
    if labels.address(name) is None:
        print(f"FATAL: '{name}' label not found")
        sys.exit(1)
```

### 13. U64: Always Use DeviceLock for Cross-Process Safety
**Wrong:**
```python
# NO LOCK — another agent's tests will corrupt yours
transport = Ultimate64Transport(host="<device>")
transport.write_memory(0xC000, b"\xDE\xAD")
```
**Right (pytest fixture):**
The module-scoped `transport` fixture in Pattern 9a § "Usage patterns" is the shape to copy: lock first, transport constructed inside the `try`, teardown through `tests/live_fixture_teardown.py` (`teardown_then_release`, release last).
See Pattern 9a for how to read `DeviceLockTimeout` (queued vs wedged vs dead vs unreachable) and which branches warrant a reboot vs a retry.
**Right (standalone script):**
```python
with create_manager(backend="u64", u64_hosts=["<device>"]) as mgr:
    with mgr.instance() as target:
        target.transport.write_memory(0xC000, b"\xDE\xAD")
```
**Why:** Without `DeviceLock`, multiple OS processes can send REST API commands to the same U64 simultaneously. One agent writes memory, another reads back garbage from the first agent's write. `DeviceLock` uses `fcntl.flock()` to serialize access across processes.

### 14. U64: Probe Before Connecting
```python
from c64_test_harness import probe_u64, is_u64_reachable

# Quick check
if not is_u64_reachable("<device>"):
    print("Device offline — skipping")

# Detailed probe (ping -> TCP -> API, fail-fast)
result = probe_u64("<device>")
if not result.reachable:
    print(f"Probe failed: {result.error}")
```
`Ultimate64InstanceManager.acquire()` probes automatically and skips unreachable devices.

### 15. U64: reset() vs reboot()
`reset()` is a soft C64 reset (6510 CPU only). `reboot()` is a **C64-level reset**, not a firmware reboot (`C64::start_cartridge(NULL)`): the C64 side restarts with cartridge and REU re-initialised, which is why it clears REU/DMA stuck state, while the firmware keeps running — so firmware-RAM config, `/Temp` attachments and lwIP/UCI state all survive it. **Use `reboot()` when switching turbo speeds with REU-heavy workloads** — stale DMA state causes hangs. Allow ~8s for the device to become responsive after reboot.

In backend-agnostic code, prefer `target.transport.reset(scope="cpu")` (soft) and `target.transport.reset(scope="machine")` (the backend's fullest — VICE hard reset, U64 C64-level `reboot()`). The dispatch maps to `client.reset()` / `client.reboot()` on U64 and `CMD_RESET 0` / `CMD_RESET 1` on VICE. See Pattern 10 § "Cross-backend speed/reset variant".

### 16. U64: Stale Screen RAM After Reset
`run_prg()` does a soft reset internally, but screen memory at $0400 persists. Never use `wait_for_text()` alone to detect program startup — poll for known code bytes (e.g. main_loop JMP) instead. See Pattern 10.

### 17. U64: Runner Endpoints Use POST
All U64 runner endpoints (`run_prg`, `load_prg`, `run_crt`, `sidplay`, `modplay`) require HTTP POST. PUT returned HTTP 400 on firmware 3.14; the harness POSTs these on every generation it supports (`_post_binary` in `ultimate64_client.py`), and PUT has not been re-tried since.

That POST carries the program as its body, so on firmware predating GideonZ/1541ultimate#686 (the C64U on 1.1.0) **each of `run_prg` / `load_prg` / `run_crt` / `sidplay` leaks one `/Temp` attachment** (`modplay` is counted by the harness, but by source its body goes to REU memory), and enough of them fill `/Temp` and crash the firmware (no safe count is known) — see Pattern 10 § "`/Temp` attachment hygiene". `run_prg_via_sys(target, prg)` writes the program through `write_bytes` (chunked at the client threshold, which on that firmware is its 128-byte PUT ceiling; #252) and leaks nothing there.

### 18. U64: REU Must Be Enabled for REU Programs
Programs that use the REU (e.g. x25519) need `set_reu(client, True, size="512 KB")` before loading. The setting is firmware-RAM config, so it survives `reboot()`, and by firmware source (1.1.0 `c64.cc`) the reboot re-applies the REU enable from config — except when an external cartridge holds the bus (e.g. `Cartridge Preference = External`) or the configured `.crt` prohibits the REU. A power-on reloads flash, where this bench keeps the default `2 MB`. Read `REU Size` back rather than assuming.

### 19. VICE Binary Monitor Must Not Use Port 6510
Port 6510 is VICE's default TEXT monitor port. VICE misbehaves when the BINARY monitor is bound there. `PortAllocator` starts at 6511 (range 6511-6531) and `ViceConfig.port` defaults to 6502 for this reason. Don't override to 6510.

### 20. VICE 3.10 WarpMode is Not a Resource — set_warp/get_warp Are Hybrid
`resource_get("WarpMode")` returns error 0x1 — WarpMode is a static C variable in vsync.c, not in the resource system — and the `Speed` resource rejects the documented "unlimited" value 0. `set_warp`/`get_warp` handle this: with a text monitor connected they use the real `warp on` / `warp off` toggle (and `get_warp` sees warp enabled via the `-warp` CLI flag); on default targets (no text monitor) they fall back to pseudo-warp via the binary monitor's `Speed` resource (`Speed=1000000`; warp off restores `Speed=100`), so protocol-level `set_speed`/`get_speed` work on every VICE target. Caveat on the fallback path: `get_warp` only reflects pseudo-warp set through the transport — CLI `-warp` is not observable without a text monitor. The `ViceInstanceManager(enable_text_monitor=True)` flag allocates both ports automatically.

### 21. VICE 3.10 Ethernet: Let `ViceConfig(ethernet=True)` Build the Launch
The `-addconfig <rc>` that `ViceConfig` writes (`ETHERNETCART_ACTIVE=1`, `ETHERNET_INTERFACE`, `ETHERNET_DRIVER`, `EthernetCartMode`) activates the CS8900a and attaches the interface on its own on macOS (measured: elevated, `pcap` on `feth0`, 2026-08-30 (#144)); on Linux the `tuntap` launch aborts, because the cartridge is activated before the interface is named (seen on 26.04 arm64, 2026-12-27); the `-ethernetioif` / `-ethernetiodriver` flags it also emits are belt-and-braces, and their order is not load-bearing. The earlier "needs both, `-addconfig` first" rule came from an rc that misspelled the interface/driver resources (`build_ethernet_rc`, `backends/vice_lifecycle.py`).

### 22. TOD Zero-Page Footprint is $F0-$F5 (Don't Collide)
The `tod_timer.py` helpers and every `bridge_ping.build_*_tod_code` routine claim:
- `$F0/$F1` — current elapsed tenths (LE16)
- `$F2/$F3` — deadline (LE16)
- `$F4` — BCD ones scratch
- `$F5` — BCD raw scratch

`bridge_ping._emit_read_frame` used to park RxStatus/RxLength in `$F1-$F4`, corrupting the TOD deadline on every dropped frame (issue #208); since #213 it uses only `$FB/$FC`. Your own routines must still keep `$F0-$F5` clear while a TOD deadline is live.

### 23. VICE TOD is Virtual-CPU-Clocked — Warp Accelerates It
CIA TOD behavior differs by platform:
- **Real U64 Elite:** TOD is true wall-clock (verified: 5.0s wall → 5.1s TOD delta). Decoupled from CPU.
- **VICE 3.10:** TOD is virtual-CPU-clocked. Verified: warp mode 3.0s wall = 94.1s TOD (~31× acceleration).

**Consequence:** any 6502-side timeout mechanism in VICE is warp-accelerated regardless of source (iteration counter, CIA timer A/B, TOD, jiffy, raster). Code that must work in VICE warp AND on real U64 needs host-side wall-clock timeouts with bounded 6502 peek bursts — which is why `run_ping_and_wait` / `poll_until_ready` exist. On real U64 only, TOD is a valid pure-6502 timeout source (see `build_*_tod_code`).

### 24. U64 SID Source Isolation Uses Address Routing, Not Socket Type Switching
Route unwanted SID engines to Unmapped addresses (e.g. `$D500`) so they don't contribute audio. "SID Socket" config is just Enabled/Disabled; chip type is firmware auto-detected (read-only). **Disable "SID Player Autoconfig" and "Auto Address Mirroring"** before mapping multiple SIDs to adjacent addresses. SID address routing changes take effect on the config PUT with **no reset** (measured #204, U64E fw 3.15, 27/27 across three interleaved rounds — the old "reset + ~3 s settle" advice was never measured); `isolated_sid_addressing()` reads the whole map back and raises on mismatch. **Digital audio stream does NOT reflect Audio Mixer panning** (analog-only) — use frequency analysis (Goertzel DFT) not stereo separation for multi-SID validation.

### 25. Labels is a Mapping — Use It as a Dict
As of v0.12.4, `Labels` inherits from `collections.abc.Mapping[str, int]`. `dict(Labels.from_file(path))` works; `for name, addr in labels.items(): ...` iterates all entries. `.get()`, `__eq__`, and `__ne__` are inherited for free.

### 26. UDP Test Fixtures: Let the Listener Own the Ephemeral Port
When a test needs a free UDP port to point a listener at (e.g. `AudioCapture`, any future U64 UDP stream consumer), the obvious helper — bind to port 0, return the assigned port as a bare int — is a TOCTOU trap. Between the helper's close and the listener's `bind()`, any other process on the host can have the OS hand it the same ephemeral port, producing intermittent `OSError [Errno 48] Address already in use` (#91, and again in the PR #229 full suite: #230). UDP has no TIME_WAIT, and `SO_REUSEADDR` does not protect against this because the colliding socket is freshly bound, not in CLOSED state.

The reserve-then-close-just-before-bind workaround (the old advice here) only ever narrowed the window, and only against *sibling tests in the same process* — the collision that actually happened came from another lane's process on a shared host, which that trick cannot see. The fix is not to shrink the race but to remove it: never hand a port number between two sockets.

**Wrong:**
```python
port = _free_port()          # or _reserve_port() + close()
cap = AudioCapture(port=port)
cap.start()                  # races anything else on the host
```
**Right:**
```python
from c64_test_harness import AudioCapture, EPHEMERAL_AUDIO_PORT

cap = AudioCapture(port=EPHEMERAL_AUDIO_PORT)   # 0
cap.start()
port = cap.port              # the port actually bound; never 0
```
**Why:** the socket that binds the port is the one that keeps it, so there is no window at all. Read `cap.port` after `start()` — before it, the property reports what was *requested*. Anything that must tell the device where to stream (`stream_audio_start`, and so `capture_sid_u64` / `capture_u64_audio`'s auto-detected `stream_destination`) reads it after the bind for the same reason; a destination computed from a requested `0` streams into nowhere.

A genuinely busy fixed port now raises `AudioCapturePortInUseError` (an `OSError` subclass) naming the port and, where `lsof` is available, its holder — rather than a bare `Errno 48` that says neither. That took removing `SO_REUSEADDR` from the unicast path: with it set, a loopback squatter and a wildcard capture (`bind_addr=""`, the default) **both bound and neither complained**, which is the silent half of #230 — measured here 2026-09-07, all four squatter/capture address combinations raise `EADDRINUSE` once the flag is clear, so the flag was the cause, not the address: detection failed whenever the capture bound something *broader* than the holder (wildcard over `127.0.0.1`), and the kernel then delivered to the more specific socket — a neighbour's capture became a silent zero-packet run. Both are AF_INET; it is specificity, not address family. Multicast is the deliberate exception and keeps `SO_REUSEADDR` + `SO_REUSEPORT`: several listeners on one group and port is the normal case, and BSD needs both flags before two wildcard binds may share a port. Reference: `tests/test_u64_audio_capture.py::TestPortBinding`. This is the UDP-test analogue to what `PortAllocator` (with its `flock()` bridge) does for VICE TCP ports.

### 27. Suspected flakey `read_bytes()`? Use `read_bytes_verified()` as the diagnostic
If a test reports byte-mismatched `read_bytes()` results that the C64-side math says can't be a 6502 bug (typical telltale: a round-trip operation like `(a+b)-b == a` closes correctly even though the intermediate displayed `a+b` byte sequence disagrees with `(a+b) mod p`), the prime suspect is the **VICE binary monitor protocol parser** — specifically a response-type misrouting where bytes from one response get fed into another response's parser.

PR #88 tightened the binary read path to validate `response_type` against a `CMD_TO_RESPONSE_TYPE` map. A wire-level desync now raises `TransportError` naming both the expected and the actual response type — that error message identifies the desync directly, no bisection needed.

As a diagnostic for downstream tests, use `read_bytes_verified()`:

```python
from c64_test_harness import read_bytes_verified, FlakeyReadError

try:
    data = read_bytes_verified(transport, 0x4200, 256, max_attempts=2)
except FlakeyReadError as e:
    # e.addr, e.length, e.attempts (list[bytes] of disagreeing reads)
    for i, attempt in enumerate(e.attempts):
        print(f"attempt {i}: {attempt.hex()}")
    raise
```

**Use `read_bytes()` everywhere else** — `read_bytes_verified()` doubles the wire traffic per read and is only worth the cost when a flake is actively suspected. Once the issue is reproduced and rooted out (e.g., via the new `response_type` mismatch error), revert callsites to plain `read_bytes()`.

### 28. Turbo CPU Speed Survives `reset()` and Silently Corrupts CIA-Timer Measurements

**Symptom:** A 500-cycle calibration loop reads as ~10 cycles (or some other `target / turbo_factor` fraction); no exception is raised. `recover()` and `reset()` do not normalize turbo — this is intentional, because they are minimum-disruption primitives. The pattern-match is: `measured ≈ expected / turbo_factor`. The CIA timer ticks at its fixed 1 MHz rate regardless of CPU speed, so if the CPU runs 48× faster, the loop completes ~48× sooner in CIA ticks.

**Fix:** At the top of any benchmark or CIA-timer test setup, call `check_measurement_environment(client)` — it raises `Ultimate64MeasurementEnvironmentError` loudly if turbo is non-1:

```python
from c64_test_harness.backends.ultimate64_helpers import (
    check_measurement_environment,
    restore_speed_defaults,
)

# Guard — raises if a prior session left turbo on:
check_measurement_environment(client)

# If you want to enforce 1 MHz explicitly (e.g., after reset()): both speed
# items back to the firmware default, turbo Off on a factory-default device.
restore_speed_defaults(client)
check_measurement_environment(client)  # now guaranteed clean
```

`check_measurement_environment` calls `get_turbo_mhz()` internally and raises `Ultimate64MeasurementEnvironmentError` (a subclass of `Ultimate64Error`) with a message naming the actual MHz and pointing at `restore_speed_defaults(client)` as the fix (`set_turbo_mhz(client, 1)` also runs at 1 MHz but writes `Turbo Control = Manual`, which is off its default — #365). See GitHub issue #102.

### 29. A C64U "connection dropped" on a `write_mem` does not mean the write failed (#538)

`_request` maps `ConnectionResetError`, `BrokenPipeError` and `http.client.HTTPException` (so `RemoteDisconnected`) to `Ultimate64TimeoutError("connection dropped: ...")`; the harness never retries. **Reported by another project (c64-https lane), never reproduced in this repo, cause not established.** On a C64 Ultimate at fw 1.1.0, 64 MHz, the one-byte keyboard-buffer count write `PUT writemem?address=00C6&data=01` (what `send_text("Q")` sends), issued just after an HTTPS fetch, dropped in 15 of 24 attempts (issue body) and 28 of 38 (its follow-up comment); the issue body reports the write applied every time but does not name an exception, and in the follow-up set every cause was `RemoteDisconnected` and the key had landed every time. No bodyless GET dropped in that window. The U64E on 3.15 reportedly does not show it. Nothing is known about other writes. So a drop does not say whether the bytes landed. Re-sending to RAM is idempotent; a keyboard-buffer write is not, because the C64 may already have consumed the key. Verify by reading back what the write's effect leaves behind (the screen, a RAM flag) before re-sending, rather than resending blindly.

---

## Memory Map Conventions

Common C64 addresses used in testing:

| Address | Purpose |
|---------|---------|
| `$0334` | Unused KERNAL RAM (`$0334-$033B`) — default `jsr()` trampoline; the cassette buffer proper is `$033C-$03FB` |
| `$0339` | JMP-self safety loop target (write `4C 39 03` here) |
| `$0400` | Screen RAM (40x25 = 1000 bytes) |
| `$0277` | Keyboard buffer (10 bytes) |
| `$00C6` | Keyboard buffer count |
| `$D020` | Border color |
| `$D021` | Background color |
