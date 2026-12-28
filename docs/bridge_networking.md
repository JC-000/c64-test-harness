# Bridge networking for two-VICE tests

This document describes how to set up and use the **two-VICE bridge**
pattern for tests that need to exchange ethernet frames between two C64
emulator instances, and — from § "CS8900a register layout" on — what the
harness's CS8900a (RR-Net) routines do on real silicon.

The primary bench is **macOS** (27.0, Apple Silicon) with Homebrew's VICE
3.10 bottle, which reports `HAVE_RAWNET yes` / `HAVE_PCAP yes` /
`HAVE_TUNTAP no` to `x64sc -features`: the bridge is a `feth` peer pair,
VICE attaches with its `pcap` driver over BPF, and a stock ethernet VICE runs
as root (the harness's patched build runs as you). Linux (TAP devices + a Linux bridge, VICE's `tuntap` driver) is also
supported, but its **last passing run on Linux was 2026-04-10** (the
two-VICE demo, 10/10 in normal and warp mode), and **ethernet VICE as the
harness launches it aborts on Linux** (seen on Ubuntu 26.04 arm64,
2026-12-27; other releases not tried); see § "Linux (TAP + Linux bridge)".

The cross-platform dispatch module is `tests/bridge_platform.py`
(constants `ETHERNET_DRIVER`, `IFACE_A`, `IFACE_B`, `BRIDGE_NAME`,
`SETUP_HINT`, `BRIDGE_HOST_IP`, `BRIDGE_IP_A`, `BRIDGE_IP_B`).

## Overview

| | macOS | Linux (last passing run 2026-04-10; see § "Linux") |
|---|---|---|
| L2 link between the two VICEs | `feth0` ⇄ `feth1` peer pair | `tap-c64-0` / `tap-c64-1` on bridge `br-c64` |
| Host address `10.0.65.1/24` on | `bridge10` (no members) | `br-c64` |
| VICE driver | `pcap` (stock VICE must run as root; the patched build does not) | `tuntap` (unprivileged) |
| Host capture of C64 traffic | `feth0` or `feth1` | `br-c64` |

On macOS the **feth peer mechanism is the L2 link**: a frame transmitted on
`feth0` is received on `feth1` and vice versa. `bridge10` is created only so
the host has somewhere to hold `10.0.65.1` and so the fixtures'
`iface_present(BRIDGE_NAME)` precondition passes; `feth0`/`feth1` are
deliberately **not** its members (adding them creates a second forwarding
path and duplicated replies, and the setup script removes them if a prior
run added them). So a capture on `bridge10` sees none of the C64 traffic —
capture on `feth0`/`feth1`.

## Reference pattern for VICE agents

When an agent working on c64-test-harness needs two VICE instances that
can exchange ethernet frames, use this canonical lifecycle:

Where `/usr/local/libexec/c64-harness/` holds root-owned copies of the
macOS scripts and sudoers names those (#541), run them from there instead
(`sudo -n /usr/local/libexec/c64-harness/setup-bridge-feth-macos.sh`, no
arguments); the harness's own probe and live tests pick that copy
automatically (`bridge_platform.resolve_bridge_helper`). The hardened
cleanup there leaves `/tmp` alone; `ViceProcess.stop()` removes its own rc file.

1. **Setup** (once per session, as root):

   ```bash
   sudo scripts/setup-bridge-feth-macos.sh     # macOS
   sudo scripts/setup-bridge-tap.sh            # Linux (ran on 26.04 arm64, 2026-12-27)
   ```

2. **Acquire VICE instances** via the `bridge_vice_pair` pytest fixture
   in `tests/conftest.py`, or the equivalent `ViceProcess`-based pattern
   for non-pytest code (§ "Launching two VICE instances on the bridge").
   See `tests/test_bridge_ping.py` for fixture usage.

3. **Run your code**. The fixture handles CS8900a init, MAC programming,
   and clean VICE shutdown on context exit.

4. **Teardown** (after the last session completes, as root):

   ```bash
   sudo scripts/teardown-bridge-feth-macos.sh    # macOS
   sudo scripts/teardown-bridge-tap.sh           # Linux
   ```

   The `feth` pair may be shared with other rigs on this bench (c64-https's
   rig runs dnsmasq on `feth1`), so tearing it down pulls it from under
   them — check before you do.

5. **Recovery** (only if a session died uncleanly, leaving residue):

   ```bash
   sudo scripts/cleanup-bridge-feth-macos.sh     # macOS
   sudo scripts/cleanup-bridge-networking.sh     # Linux
   ```

### Rules for VICE lifecycle

- **Never `pkill x64sc`.** It kills every VICE on the host including
  unrelated instances. Use `scripts/cleanup_vice_ports.py` instead,
  which is scoped to port ranges and verifies each target's process name
  before sending any signal.
- **The Python harness owns VICE lifecycle in the happy path.** Let
  `ViceProcess.__exit__` / `ViceInstanceManager.release()` stop VICE
  cleanly. The cleanup script is only for the "my session crashed"
  case.
- **Setup and teardown are symmetric.** On macOS the scope is `bridge10`
  + `/tmp/vice_eth_*.rc` (stale temporary vicerc files from older launches;
  `ViceProcess` now writes its own under `$TMPDIR` and deletes it in `stop()`); no pf state is involved. On Linux it is the
  `br-c64` bridge, the `tap-c64-0` / `tap-c64-1` TAP devices, their
  iptables FORWARD rules, and `/tmp/vice_eth_*.rc`; `/proc/sys/net/ipv4/ip_forward`
  is never touched.
- **Interface names are canonical per platform** — `bridge10` /
  `feth{0,1}` (macOS) or `br-c64` / `tap-c64-{0,1}` (Linux). The fixtures
  read them from `tests/bridge_platform.py`; the setup, teardown and
  cleanup scripts hardcode the same names, so a rename means changing that
  module and all six scripts in lockstep.
- **Port ranges for harness VICE instances**: `6511-6531`
  (`HarnessConfig.vice_port_range_start/end`) and `6560-6580` (the
  `bridge_vice_pair` fixture's `PortAllocator`).

### Recovery helper

Both platforms ship a standalone sudo cleanup script
(`scripts/cleanup-bridge-feth-macos.sh`, `scripts/cleanup-bridge-networking.sh`)
that calls `scripts/cleanup_vice_ports.py --range 6511:6531,6560:6580`
for the scoped VICE-kill step, then removes interfaces and stale
stale `/tmp/vice_eth_*.rc` files. Where the temp directory is not `/tmp` (as on macOS) the root scripts do not touch the harness's own rc files; on Linux with `TMPDIR` unset they remove `/tmp/vice_eth_*.rc` for every owner. `ViceProcess` writes them with `tempfile.mkstemp` under the user's `$TMPDIR` (a per-user `/var/folders/.../T/` on macOS), and root must not delete by path in a directory the user owns. `ViceProcess.stop()` removes its own file. A launcher killed without `stop()` leaves it (the watchdog in `backends/vice_watchdog.py` only signals x64sc and does not remove it); run `~/.local/share/c64-test-harness/venv/bin/python scripts/cleanup_vice_ports.py --sweep-rc-files` as yourself (never with sudo; it refuses root, exit 4) to remove such leftovers. The sweep, `sweep_stale_vice_rc_files` in `backends/vice_lifecycle.py`, removes only regular files owned by you that are at least 60 s old, works relative to one open directory descriptor, keeps any file a running process names on its command line, and deletes nothing if the process listing fails or is empty. The `vice_eth_` prefix is shared by anything using this harness under the same user, so the sweep removes any such file you own that is older than 60 s and not named by a running process.

`scripts/cleanup_vice_ports.py` is the port-range-scoped VICE killer:

```bash
python3 scripts/cleanup_vice_ports.py --range 6511:6531,6560:6580
python3 scripts/cleanup_vice_ports.py --range 6511:6531 --dry-run
python3 scripts/cleanup_vice_ports.py --help   # also --comm, --grace-seconds, --quiet
```

Run bare, it scans only `HarnessConfig`'s range (`6511:6531`); pass
`6560:6580` explicitly to cover bridge-fixture VICEs. It resolves
listeners to PIDs (`lsof -nP -iTCP:<port> -sTCP:LISTEN -t` on macOS,
`/proc/net/tcp` on Linux), verifies the process name is `x64sc`
(`ps -p <pid> -o ucomm=` on macOS, `/proc/<pid>/comm` on Linux), then
SIGTERMs, waits `--grace-seconds` (default 2), and SIGKILLs survivors.
Unrelated VICE instances outside the ranges are not touched. Exit codes:
`0` clean, `1` a process still alive after SIGKILL, `2` argument error,
`3` listener(s) found but no process name could be read for any of them
(insufficient privileges — re-run with `sudo`). An elevated macOS
ethernet VICE is root-owned, so an unprivileged `lsof` may not see its
socket at all; the sudo wrapper scripts avoid that. On Linux, exit 3 is
typically `x64sc` file capabilities (`cap_net_admin,cap_net_raw=ep`)
making `/proc/<pid>/comm` unreadable.

The scoping is verified live by
`tests/test_cleanup_vice_ports_macos_live.py` and, on Linux,
`tests/test_cleanup_vice_ports_live.py::TestBridgeCleanupScoping::test_scoped_cleanup_preserves_out_of_range_vice`
(both opt in with `BRIDGE_CLEANUP_LIVE=1`).

## macOS (feth + BSD bridge)

```
   host (10.0.65.1 on bridge10 -- not a member link, holds the address only)

      feth0 <----- peer -----> feth1        (the L2 link)
        |                        |
      VICE A                   VICE B       (pcap on fethN; root for stock VICE)
```

Lifecycle — call the scripts; do not inline the `ifconfig` steps in agent
code:

```bash
sudo ./scripts/setup-bridge-feth-macos.sh       # create feth0/feth1 (peered, up) + bridge10 with 10.0.65.1/24
sudo ./scripts/teardown-bridge-feth-macos.sh    # symmetric teardown
sudo ./scripts/cleanup-bridge-feth-macos.sh     # emergency recovery (scoped VICE kill)
```

The setup script is idempotent and refuses to run on anything but Darwin.
Internally it runs, roughly:

```bash
ifconfig feth0 create
ifconfig feth1 create
ifconfig feth0 peer feth1
ifconfig feth0 up && ifconfig feth1 up
ifconfig bridge10 create
ifconfig bridge10 deletem feth0; ifconfig bridge10 deletem feth1   # only if a prior run added them
ifconfig bridge10 inet 10.0.65.1 netmask 255.255.255.0 up
```

Prerequisites:

* `x64sc` — **the Homebrew bottle is the right binary** for rawnet support; no
  separately built VICE is needed for that. It reports `HAVE_RAWNET yes` / `HAVE_PCAP yes`
  (`HAVE_TUNTAP no`) to `x64sc -features` and links libpcap.
  `resolve_vice_executable()` probes that (cached per binary) and raises
  `ViceEthernetBinaryError` for a binary without rawnet or without the
  requested driver. Leave `$VICE_ETHERNET_BIN` unset; it is an override,
  not a requirement.
* Root privileges for the setup/teardown `ifconfig` calls.
* For VICE itself, one of two routes. **The patched build** from
  `scripts/build-vice-eth.sh` (Homebrew's vice plus
  `vice/rawnet-bpf-permissions.patch`; see docs/development.md § "VICE
  ethernet without root") enables pcap when this user can open a
  `/dev/bpf*` node read-write, so it runs as you, and the harness prefers
  it. **Stock VICE** registers its pcap driver only when
  `archdep_rawnet_capability()` holds — `geteuid() == 0` on macOS — so an
  unelevated ethernet launch has no driver at all and SIGSEGVs on reset;
  it needs a NOPASSWD sudoers rule naming the exact x64sc path
  (`/opt/homebrew/bin/x64sc` — the literal path, not its Cellar symlink
  target). Being *permitted* to sudo is not enough: a launch that stops at
  a password prompt is a failed launch. The harness refuses a launch that
  has neither rather than crashing; see trap 2 below.
* `/dev/bpf*` permissions are **not** a prerequisite for stock VICE —
  running as root is what makes its capture work. They **are** the
  prerequisite for the patched build, and for the harness's own
  unelevated host-side capture (`c64_test_harness.capture`, the TX/RX
  tests) — see "Host-side capture" below.

Notes:

* The macOS setup configures no host firewall and no pf/NAT state, so
  teardown has none to reverse. The C64s' segment is the feth pair
  alone; nothing is routed off it.
* We deliberately use `bridge10` rather than `bridge0`. `bridge0` is a
  pre-existing system bridge on macOS (Thunderbolt / Internet Sharing)
  that may already have system interfaces as members; attaching `feth`
  peers or assigning our IP to it would pollute it.
* VICE attachment: `ViceConfig(ethernet=True, ethernet_driver="pcap",
  ethernet_interface="feth0")` (or `feth1`) — `ViceProcess` writes the
  `ETHERNET_DRIVER` / `ETHERNET_INTERFACE` resources into an `-addconfig`
  vicerc and also passes `-ethernetiodriver` / `-ethernetioif`. The
  fixtures read the values from `tests/bridge_platform.py`.
* `probe_vice_pcap_ok()` in `tests/bridge_platform.py` launches one
  throwaway VICE per pytest process to decide whether the pcap tests can
  run; `MACOS_PCAP_ENABLED=1` / `MACOS_PCAP_DISABLED=1` skip the probe.

### Host-side capture on macOS (issue #158)

`tests/test_ethernet.py`'s TX and RX tests check that a frame the C64
transmits actually reaches the wire, and inject a frame for it to
receive. `c64_test_harness.capture` provides that on both platforms.

`open_capture(iface)` returns the platform's `PacketCapture`
(`recv(timeout, match=...)`, `send(frame)`): `BpfCapture` on macOS,
`AfPacketCapture` on Linux. `BpfCapture` opens the lowest `/dev/bpfN` this
process may, then sets `BIOCIMMEDIATE`, `BIOCSHDRCMPLT` (injected source
MACs are left alone), `BIOCSSEESENT`, `BIOCSETIF`, checks `BIOCGDLT`, and
sets `BIOCPROMISC`; reads are runs of `bpf_hdr` records split by
`parse_bpf_records()` (pinned by hand-built headers in
`tests/test_capture.py`). It needs **no elevation** — only a node the
process can open.

What the bench looked like (measured 2026-09-01, uid 501):

* `/dev/bpf0-3` are `crw----rw-` — a manual `chmod o+rw`; there is no
  ChmodBPF LaunchDaemon and no `access_bpf` group, so **the mode does not
  survive a reboot**. Higher nodes are root-only, and macOS creates
  further nodes on demand *only for root*.
* A root VICE takes the lowest two free nodes per instance (one bound to
  the requested `feth`, one to another host interface — `netstat -B`,
  re-verified 2026-08-30), and every dnsmasq DHCP rig on the bench holds
  one node permanently. `netstat -B` lists every holder; its Command
  column reads `.<pid>` for some holders — a naming quirk, not a stale
  pid.
* Full unelevated sequence verified: open `/dev/bpf1`, `BIOCGBLEN`=4096,
  `BIOCSETIF feth0`, `BIOCGDLT`=1 (EN10MB), `BIOCPROMISC`.

When nothing can be opened, `open_capture` raises `CaptureUnavailable`
whose message carries the operator remedy verbatim. When a capture is
open, a silent wire is a **failure**: `run_tx_scenario` raises when no
frame with the test ethertype (`0x88B5`; other frames on the interface
are discarded, so stray traffic can neither fail nor pass the test)
arrives, and `run_rx_scenario` raises on a failed host send or a C64 poll
timeout. `tests/test_ethernet_capture_wiring.py` proves both with fakes.

Remedy after a reboot or when the pool is short: install Wireshark's
ChmodBPF, which makes every node group-writable at boot (docs/development.md
step 7), or, with no installation and no sudoers change, the one-shot form:

```bash
sudo chmod o+rw /dev/bpf*
```

The one-shot form has an ordering catch after a reboot: devfs exposes only
`bpf0-3` until a root process opens more, and macOS creates `bpf4+` on
demand *for root only*. A `chmod` run before that widens nothing beyond the
nodes that exist, so either launch VICE (and the rigs) first and `chmod`
afterwards, or accept that only the nodes they did not take are open to the
harness. With two dnsmasq rigs up, `bpf0-3` alone cannot serve a root
(stock) VICE plus the harness capture.

The tests open the capture *after* the module's VICE fixture has taken
its nodes, so the one `open_capture()` call reflects the pool this
process really has. The exception is classified by
`capture_failure_disposition(exc, iface=..., vice_live=...)` in
`tests/ethernet_scenarios.py`: **skip** only on genuine absence (no
nodes, no `CAP_NET_RAW`, no backend); **fail**, remedy in the message,
when the path exists but is broken — all writable nodes `EBUSY` while
VICE is live (pool eaten), `BIOCSETIF` failing on the interface the
platform helper just found, a non-ethernet DLT, a Linux bind failure, an
unclassified errno — **and** every node root-only while a root VICE is up
(`vice_live=True`): that was this bench's state after every reboot before
ChmodBPF, and with an elevated ethernet VICE already running it is a
misconfigured bench, not a missing capability. No `tcpdump` NOPASSWD rule exists or is
needed.

**Direction assumption and the peer knob.** A frame VICE injects on
`feth0` is *outgoing* there and *incoming* on `feth1`; a frame the host
writes to `feth0`'s BPF emerges from `feth1`. By default the harness
binds capture and send to VICE's interface and relies on `BIOCSSEESENT`
(TX) and the driver's write-path tap (RX). If that assumption is wrong
the failure message says so without a re-run: it ends with `netstat -B`
counters for the interface, and VICE's own descriptor reads
**`Written=1`** while nothing was captured — the chip put the frame on
the interface, the capture was on the wrong side. **`Written=0`** means
the frame died inside the emulated CS8900a (chip fault; check the
routine's RxCTL/LineCTL enable, `cs8900a_enable_inline_code`). Pivot to
the peer without a code change:

```bash
C64_ETH_CAPTURE_IFACE=feth1 pytest tests/test_ethernet.py   # capture + send on the peer
C64_ETH_SEND_IFACE=feth1    pytest tests/test_ethernet.py   # send on the peer only
```

(`C64_ETH_SEND_IFACE` follows `C64_ETH_CAPTURE_IFACE` unless set
separately; a named interface that is not present is refused; a second
interface costs a second BPF node.) The knob is
`resolve_capture_ifaces()` in `tests/ethernet_scenarios.py`.

### The harness's bridge address range

The setup scripts put the host at `10.0.65.1` (`BRIDGE_ADDR`) and the
ethernet tests answer on `.2` and `.3`. The tests read those three
addresses from `tests/bridge_platform.py` (`BRIDGE_HOST_IP`,
`BRIDGE_IP_A`, `BRIDGE_IP_B`), and `C64_BRIDGE_SUBNET=10.77.1` (three
octets) moves them when the harness has to coexist with a rig that
already owns `10.0.65/24`. The setup scripts hardcode `10.0.65.1`, so
that override moves the tests, not the host address.

**Consumer rigs built on this bridge must stay clear of `.1`-`.3`** and
take `.100` upward. This is not hypothetical: c64-https's
`rig-up-macos.sh` calls the harness setup script, then moves the host
address to `feth1` while keeping `.1`, and runs a dnsmasq DHCP pool of
`.2-.10` — exactly the addresses the two-VICE tests use. Nothing detects
that clash; the bridge tests simply fail or behave oddly while the
consumer rig is up.

### macOS test-author traps (live tests only)

`tests/test_cleanup_vice_ports_macos_live.py` is the canonical working
reference for any new live test that drives the macOS bridge; traps 1-3
were surfaced landing it, trap 4 while debugging RR-Net (2026-09-16).
The host-side BPF pool (previous section) is the other macOS-only
failure a test author meets.

**1. NOPASSWD is scoped to the exact program path, not `bash <script>`.**
The project's sudoers grant NOPASSWD for the cleanup/setup/teardown
script paths directly. A test helper that does
`subprocess.run(["sudo", "-n", "bash", script_path])` asks sudo to run
`bash` (a different program from the matcher's POV) and fails with
"password required". Always invoke scripts directly via their shebang:

```python
def _run_sudo_script(script_path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sudo", "-n", str(script_path)],   # NOT ["sudo", "-n", "bash", ...]
        check=True, capture_output=True, text=True,
    )
```

The Linux reference (`tests/test_cleanup_vice_ports_live.py`) uses the
`bash` wrapper, which only works under a permissive sudoers; do not copy
that helper onto macOS.

**2. `ViceConfig.ethernet=True` needs root on macOS with stock VICE, and
`/dev/bpf*` has nothing to do with it.** (The patched build from
`scripts/build-vice-eth.sh` is the exception: it adds a `/dev/bpf*` check
and runs as you. What follows is stock VICE.)
Stock VICE admits an ethernet driver only when `archdep_rawnet_capability()`
holds. That function is, in full: `geteuid() == 0`, plus a Linux-only
`CAP_NET_RAW` branch (VICE `src/arch/shared/archdep_rawnet_capability.c`).
It never inspects `/dev/bpf*`. The result gates *driver selection* in
`rawnetarch.c` (`set_ethernet_driver()` and `rawnet_arch_resources_init()`),
so an unelevated macOS VICE leaves `rawnet_arch_driver` NULL and
dereferences it in `rawnet_arch_pre_reset()` — **SIGSEGV with no log
output at all**. It does not degrade to "no traffic"; it dies. Verified
live: with `/dev/bpf0` at `crw----rw-` and uid 501, `-ethernetiodriver
pcap` is still rejected. (Upstream bug record:
[vice_upstream_bugs.md](vice_upstream_bugs.md).)

So every macOS pcap ethernet launch of a stock binary elevates, and the
harness refuses to launch one it cannot elevate: `plan_vice_launch()` (in
`c64_test_harness.backends.vice_elevation`) parses the `NOPASSWD:` rules
out of plain `sudo -n -l` (`sudo_can_run` → `parse_sudo_listing`; a
per-command `sudo -n -l -- <x64sc>` probe exits 0 for anything a
`(ALL) ALL` user may run and proves nothing) and, when no rule names the
exact binary, raises `ViceElevationRequiredError` carrying the exact
command to run and a NOPASSWD line naming that exact binary path — never
`bash`-wrapped, since sudoers matches sudo's first non-flag argument.
`VICE_ETHERNET_ALLOW_UNELEVATED=1` downgrades the refusal to a warning for
a host that grants the capability some way the harness cannot see (Linux
file capabilities, say). Linux's `tuntap` driver is selected without
consulting the capability, so the Linux bridge suite needs no elevation.

When elevation fires, `ViceProcess` wraps the launch in `sudo -n x64sc …`,
so `ViceProcess.pid` is the **sudo wrapper's** PID (`ps -o ucomm=` says
`sudo`, which breaks an `_is_x64sc(pid)` check). Check
`ViceProcess.is_sudo_child` and call `ViceProcess.resolve_vice_pid()` for
the real x64sc PID (it equals `pid` for a plain launch and returns `None`
when the child cannot be found). Non-ethernet VICEs are never
sudo-wrapped.

**3. macOS `ps -o ucomm=` preserves the comm name on zombies. Use `stat=`.**
A SIGKILL'd-not-yet-reaped process retains its `ucomm` value, so a
liveness helper that does `os.kill(pid, 0)` and then treats `comm == ""`
as a zombie signal will silently report dead processes as alive. The
right zombie indicator is the BSD STAT field — leading `Z` means zombie:

```python
def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    out = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat="],
        capture_output=True, text=True, check=False,
    )
    if out.returncode != 0:
        return False
    stat = out.stdout.strip()
    return bool(stat) and stat[0] != "Z"
```

Pair this with `Popen.poll()` calls in the test body to actually reap
zombies whose parent is pytest. Without poll, the kernel keeps the PID
alive until pytest exits; with poll, the next `os.kill(pid, 0)` raises
`ProcessLookupError` cleanly. The Linux `_pid_alive` reads
`/proc/<pid>/status State:` for the same purpose.

**4. `ifconfig` reports a REDACTED MAC under a Homebrew-python parent.**
On macOS 27.0 (build 26A428) a process launched from Homebrew's Python —
and every process it spawns, so `subprocess.run(["ifconfig", iface])` too —
reads the interface's `ether` line as `02:00:00:00:00:00`, and
`uuid.getnode()` returns `020000000000` likewise. Apple's
`/usr/bin/python3` and a plain shell see the real address. It is the
*interpreter*, not the venv and not this package: `-S` and `-E -S` still
redact, no `.pth` or `sitecustomize` is involved, and the value is
identical before and after importing the harness. The cause is **not**
established: `/sbin/ifconfig` is the same binary in every arm, so the
redaction is inherited from the responsible parent, and the real rule may
be broader than "Homebrew". **`networksetup -getmacaddress <iface>` is not
redacted**; `host_mac()` / `host_addr()` in `tests/bridge_platform.py`
read it first, fall back to `ifconfig` only for interfaces `networksetup`
does not know (`feth*`, `bridge10`), and skip rather than return the
placeholder (`REDACTED_MAC`) or all zeros (issue #444).

The failure it caused (2026-09-16): the ping builders were given the
placeholder as `dst_mac`, the Mac never saw a frame addressed to itself
and so never replied — every exchange missed with `RxMISS` **0**, which
reads exactly like a dead link or an absent cartridge. A wire capture
showed the ARP handshake completing and the echo request leaving for the
placeholder. Rule: **`RxMISS` 0 rules out the #222 queue-overflow
mechanism; it does not establish that the frame never arrived** —
`bridge_ping.py` records frames injected 200 ms early that were already
buffered with `RxMISS` still 0. On a miss with `RxMISS` 0, check
addressing, link and chip init, in that order. `RxMISS` +1 is the
queue-overflow case of issue #222.

### Issue #144 is refuted: the Homebrew bottle captures fine

#144 recorded that *as root*, VICE answers the binary monitor while
attaching no BPF device — i.e. that the Homebrew build's ethernet was
silently non-functional. **That is false.** Measured 2026-08-30, elevated,
cart active, with the interface and driver supplied only through the
`-addconfig` rc:

```
wrapper=4636  x64sc=4637  owner=root  monitor=up
  ETHERNET_DRIVER      = 'pcap'
  ETHERNET_INTERFACE   = 'feth0'
  ETHERNETCART_ACTIVE  = 1
netstat -B:
  bpf1  ap1    p---IO------  x64sc.4637
  bpf2  feth0  p---IO------  x64sc.4637
```

Two BPF descriptors, one bound to the requested interface, in
promiscuous mode.

The claim came from the harness's own instrument: `probe_vice_pcap_ok()`
read the attach with `lsof -nP -p <pid>` run **unelevated**, and an
unprivileged `lsof` returns *zero lines* for a root-owned process, so every
elevated launch looked unattached. The instrument is now `netstat -B`
(`bpf_attached_interfaces()` in `tests/bridge_platform.py`), which reports
device, bound interface and owning command, needs no privilege, and reads
root-owned processes; `lsof` is the wrong tool for this at any privilege
level. Regression test: `tests/test_bpf_attach_detection.py`, which
launches a real elevated VICE and asserts the attach is seen.

The same run (macOS, elevated, `pcap` on `feth0`, 2026-08-30) showed that
the vicerc alone configures ethernet completely. The equivalent Linux
`tuntap` launch fails (Ubuntu 26.04 arm64, 2026-12-27: VICE activates the
cartridge before the rc has named the interface). `ViceProcess` writes the real resource names
(`ETHERNET_INTERFACE`, `ETHERNET_DRIVER`) and still passes the
`-ethernetioif` / `-ethernetiodriver` flags alongside; the earlier
`EthernetIOIF` / `EthernetIODriver` keys are not VICE resources in any
casing and only ever worked because the flags carried the same settings.
Pinned by `tests/test_vice_ethernet_rc.py`.

## Linux (TAP + Linux bridge)

**The last passing run on Linux was 2026-04-10** (the two-VICE demo, 10/10
normal and warp). On 2026-12-27, in an Ubuntu 26.04 arm64 VM,
`setup-bridge-tap.sh` ran and created the bridge and both TAPs, but
**`ViceConfig(ethernet=True)` aborted x64sc at launch** (other releases not
tried; cause and results in [development.md](development.md#ubuntu-2604-lts-scriptssetup-dev-envsh)).
`teardown-bridge-tap.sh`, `cleanup-bridge-networking.sh` and
`scripts/bridge_ping_demo.py` were not run there; all three changed after
2026-04-10. The interfaces do not survive a reboot: re-run the setup script.

Prerequisites:

* `x64sc` (VICE 3.10) built with `tuntap` support (`x64sc -features`
  shows `HAVE_TUNTAP yes`)
* Root privileges to create TAP devices and configure the bridge
  (only required for setup/teardown — VICE itself runs unprivileged)
* `ip` (iproute2) and `iptables`

```bash
sudo ./scripts/setup-bridge-tap.sh          # br-c64 (10.0.65.1/24, STP off) + tap-c64-0/1 + FORWARD ACCEPT rules
sudo ./scripts/teardown-bridge-tap.sh       # symmetric teardown
sudo ./scripts/cleanup-bridge-networking.sh # emergency recovery
```

Host capture of the C64 traffic: `sudo tcpdump -nne -i br-c64`. The
harness's own capture is an `AF_PACKET` socket (`AfPacketCapture`, needs
`CAP_NET_RAW`). `scripts/bridge_ping_demo.py` and
`scripts/verify_vice_ethernet.py` hardcode the Linux `tap-c64-*` /
`tuntap` names and do not run on macOS.

## Launching two VICE instances on the bridge

The simplest way is to use the `bridge_vice_pair` pytest fixture
defined in `tests/conftest.py`:

```python
def test_my_bridge_thing(bridge_vice_pair):
    transport_a, transport_b = bridge_vice_pair
    # both VICE instances are at READY, CS8900a initialised, MACs set
```

The fixture handles port allocation, VICE process lifecycle (via
`start_vice_or_skip`, which turns a mid-launch `ViceElevationRequiredError`
into the elevation skip/fail), BASIC READY synchronization, CS8900a
initialization (RxCTL + LineCTL), unique MAC programming (`BRIDGE_MAC_A`
`02:C6:40:00:00:01`, `BRIDGE_MAC_B` `…:02`), and a teardown that attempts
every step independently.

To launch manually (the platform values come from
`tests/bridge_platform.py`; importing it and `tests/conftest.py` needs
`tests/` on `sys.path`, as under pytest):

```python
from bridge_platform import ETHERNET_DRIVER, IFACE_A, IFACE_B
from c64_test_harness.backends.vice_lifecycle import ViceConfig, ViceProcess
from c64_test_harness.backends.vice_manager import PortAllocator
from c64_test_harness.ethernet import set_cs8900a_mac
from conftest import _bridge_init_cs8900a, _bridge_wait_ready, connect_binary_transport

allocator = PortAllocator(port_range_start=6560, port_range_end=6580)
port_a = allocator.allocate()
port_b = allocator.allocate()

# Keep warp=False: ip65's DHCP flow has been observed to misbehave in
# warp mode, and normal speed is fast enough for ethernet tests.
config_a = ViceConfig(
    port=port_a, warp=False, sound=False,
    ethernet=True, ethernet_mode="rrnet",
    ethernet_interface=IFACE_A,        # "feth0" on macOS, "tap-c64-0" on Linux
    ethernet_driver=ETHERNET_DRIVER,   # "pcap" on macOS, "tuntap" on Linux
)
config_b = ViceConfig(
    port=port_b, warp=False, sound=False,
    ethernet=True, ethernet_mode="rrnet",
    ethernet_interface=IFACE_B,
    ethernet_driver=ETHERNET_DRIVER,
)

vice_a = ViceProcess(config_a)   # on macOS start() uses a usable patched build, else elevates
vice_b = ViceProcess(config_b)   # stock VICE via sudo -n, or raises ViceElevationRequiredError
vice_a.start()
vice_b.start()
transport_a = connect_binary_transport(port_a, proc=vice_a)
transport_b = connect_binary_transport(port_b, proc=vice_b)

_bridge_wait_ready(transport_a)
_bridge_wait_ready(transport_b)
# RxCTL = CS8900A_RXCTL_VALUE, LineCTL |= 0x00C0 (code at $C000, scratch $C1E0)
_bridge_init_cs8900a(transport_a, 0xC1E0, 0xC000)
_bridge_init_cs8900a(transport_b, 0xC1E0, 0xC000)

set_cs8900a_mac(transport_a, bytes.fromhex("02C640000001"))
set_cs8900a_mac(transport_b, bytes.fromhex("02C640000002"))

# ... use the transports ...

transport_a.close(); transport_b.close()
vice_a.stop(); vice_b.stop()
allocator.release(port_a)
allocator.release(port_b)
```

## MAC address assignment

Each VICE instance gets a unique MAC programmed at runtime via the
CS8900a Individual Address (IA) registers (`set_cs8900a_mac`).  The
locally-administered prefix `02:c6:40:00:00:xx` is used by convention.

VICE 3.10 has no command-line flag for setting the CS8900a MAC; the
chip starts with a default MAC and you MUST program the IA registers
through the binary monitor before exchanging frames.

## CS8900a register layout (RR-Net mode)

When VICE is launched with `ethernet_mode="rrnet"`, the CS8900a is
mapped at base `$DE00` with the RR-Net register layout that matches
the physical RR-Net cartridge and the ip65 `cs8900a.s` driver:

| Address       | Register   | Purpose                                       |
|---------------|------------|-----------------------------------------------|
| `$DE00/$DE01` | ISQ        | Interrupt status queue; **bit 0 of `$DE01` = RR clockport enable** |
| `$DE02/$DE03` | PPPtr      | PacketPage pointer                            |
| `$DE04/$DE05` | PPData     | PacketPage data                               |
| `$DE08/$DE09` | RTDATA     | RX/TX data FIFO                               |
| `$DE0C/$DE0D` | TxCMD      | TX command register                           |
| `$DE0E/$DE0F` | TxLength   | TX frame length                               |

**Critical:** before any other CS8900a access, you must set the RR
clockport enable bit (read `$DE01`, OR with `$01`, write back).
Without this, the chip silently drops every register read and write,
and the failure mode looks like "TX frames never reach the wire" or
"PPPtr/PPData don't return sensible values".  All code builders in
`c64_test_harness.bridge_ping` prepend this snippet automatically;
`set_cs8900a_mac()` in `c64_test_harness.ethernet` also does a
read-modify-write on `$DE01` before the first PP access.

Programming model:

* **TX**: write `TxCMD = CS8900A_TXCMD_VALUE` (`0x00C9`: transmit-after-full-frame
  `0x00C0` plus the register number `0x09` in the read-only low 6 bits, as
  ip65 writes it), `TxLength = N`, then read BusST (PP `0x0138` bit 8) for
  `Rdy4TxNOW` -- up to `CS8900A_TX_SKIP_TRIES` reads with a SkipNow of a
  queued RX frame after each clear one (#487), then a bounded poll (#236)
  -- then write N bytes to RTDATA.  See § "TX builder hazards".
* **RX**: poll the high byte of RxEvent (PP `0x0124`) masked with
  `CS8900A_RXEVENT_MASK` (`0x0D` = RxOK | IndividualAdr | Broadcast, ip65's mask;
  the old `AND #$01` missed frames the chip signalled without RxOK), then read 2
  bytes RxStatus + 2 bytes RxLength + N bytes frame data from RTDATA.
  **Read the two header words high-half-first** -- see "Real silicon"
  below; low-half-first works under VICE and desynchronises a real chip.
* **MAC**: write 3 words to IA registers (PP `0x0158` -- `0x015D`).
* **RxCTL** (PP `0x0104`): set to `CS8900A_RXCTL_VALUE` (`0x0D85`, PromiscuousA
  set -- accepts every frame on the segment; use `CS8900A_RXCTL_VALUE_IP65`
  (`0x0D05`) for broadcast + IA-matching unicast only).  See
  `cs8900a_rxctl_code()` in `c64_test_harness.bridge_ping`.
* **LineCTL** (PP `0x0112`): set bits 6 and 7 (`SerRxON` and
  `SerTxON`) to enable RX and TX.

## Real silicon diverges from VICE in three ways

All three were found bringing an external RR-Net cartridge up on a U64E
expansion port; all three are invisible to the two-VICE bridge suite,
because VICE is more forgiving than the chip.

"Three" counts the silicon-vs-VICE *divergences* only. The two ip65
alignments at the end of this section are not divergences (neither caused
a measured fault), the operational steps for a cartridge on real hardware
— `Cartridge Preference`, `run_prg_via_sys`, RX release, ARP-first, RX
drain — are in § "Driving a cartridge on the U64" below, and the TX-side
hazards are in § "TX builder hazards and what now guards them".

**1. RxCTL's low 6 bits are read-only** (issue #207).  On a real CS8900a
every control/status register reports its own register number in the low
6 bits -- measured reset values say so throughout: RxCTL `0x0005`,
LineCTL `0x0013`, SelfCTL `0x0015`, BusCTL `0x0017`, BusST `0x0018`.  The
harness's old `0x00D8` reads back as **`0x00C5`** (bits 3-4 replaced by
the register number).  The read-back is the tell, not the cause: the
cause is that `0x00D8` never contained `RxOKA` (`0x0100`) at all, and
without `RxOKA` the receiver accepts nothing.  It appeared to work under
VICE because `cs8900.c`'s acceptance filter never consults `RxOKA` -- it
accepts on the address filter alone.  `CS8900A_RXCTL_VALUE` is now `0x0D85`
(PromiscuousA | RxOKA | IndividualA | BroadcastA + register number);
`CS8900A_RXCTL_VALUE_IP65` (`0x0D05`) is the same without promiscuous,
which is what ip65 programs and what you want on a busy segment.

**2. RTDATA half ordering is not free choice** (issue #210).  The two
header words (RxStatus, RxLength) must be read **high half (`$DE09`)
first**; the data body is then read low half first.  That is ip65's
`cs8900a.s` ordering.  Reading `$DE08` before `$DE09` for the header
desynchronises the FIFO by one byte: `RxLength` comes back garbage and
every data word arrives byte-swapped, so every offset-based check fails
against a frame that is perfectly correct on the wire.  VICE's `cs8900.c`
implements the datasheet order as well (`:817-828`, citing §4.10.9) but
advances its RX pointer on the *low* read, so a low-first header still
left the body aligned there -- the four discarded header bytes were wrong
even under VICE, and nothing checked them.  Real silicon advances
differently and the body desynchronises.  `tests/test_cs8900a_frame_reader.py`
pins the ordering as a unit test precisely because no VICE test can fail
on it.

**3. Host-side access never reaches a hardware cartridge -- but it does
reach VICE's emulated one.**  On the U64, `transport.write_memory(0xDE02,
...)` and `read_memory(0xDE00, ...)` go through the machine's REST/DMA
path, which does not present the access on the expansion port: the bytes
a read returns are not meaningful and not reproducible (one session read
a constant `0A` x16; another read values that changed between
back-to-back reads and a write that did not round-trip -- U64E 3.15
development build, `Cartridge Preference = Auto`, no PRG, at READY, cartridge
fitted and linked; n=4 reads, n=1 write, with a control write to RAM at
`$0340` round-tripping normally; c64-wireguard project measurement).
Under VICE the same host path goes through bank `default`, which is the
6510's current memory map (`c64mem.c:1422-1427` -> `mem_store` ->
`c64io_de00_store`), so it **does** reach the emulated CS8900a:
`set_cs8900a_mac(02:c6:40:00:00:77)` reads back on the 6510 as exactly
that (measured, VICE 3.10, n=1), and `ViceInstanceManager` relies on it
to assign per-instance MACs.  So `ethernet.set_cs8900a_mac()` is
**useless on hardware**, not "VICE-only by design": on a real cartridge
the MAC must be written by a 6502 routine --
`cs8900a_set_mac_inline_code(mac)` (no RTS; prepend
`cs8900a_enable_inline_code()`, which does the clockport enable) or the
callable `cs8900a_set_mac_code(mac)`, both in
`c64_test_harness.bridge_ping`.  Same advice on both platforms for
opposite reasons; a reader who learns only one will draw the wrong
conclusion on the other.  `CS8900A_RXCTL_VALUE` keeps PromiscuousA only
to preserve the behaviour existing bridge tests and downstream consumers
were written against -- IA filtering does work under VICE, and
`CS8900A_RXCTL_VALUE_IP65` (`0x0D05`) is the value to reach for.

**Two more alignments with ip65** landed in the same change and are not
silicon-vs-VICE failures -- neither caused a measured fault:
`CS8900A_TXCMD_VALUE` is `0x00C9` (the register number in the low 6 bits,
not a bare `0x00C0`), and the RxEvent poll masks `CS8900A_RXEVENT_MASK` =
`0x0D` (RxOK | IndividualAdr | Broadcast) instead of RxOK alone.

### Driving a cartridge on the U64

Hardware-only facts for driving an external RR-Net cartridge on the U64
(issues #209, #211, #217, #218, #219, #222). The live modules cited below
all need `RRNET_LIVE=1`, `U64_HOST` and `U64_ALLOW_MUTATE=1` (they write
`Cartridge Preference` and restore it to the device's default); the
cartridge sits on a point-to-point 10BASE-T link to the host NIC `en4`
(`RRNET_IFACE`, default `en4`).

* The cartridge is invisible unless `C64 and Cartridge Settings` ->
  **`Cartridge Preference` = `External`**.  On the default `Auto` the
  cartridge does not answer the identity read, which looks exactly like
  an empty expansion port.  The item is memory-only like every config
  PUT and does **not** revert by itself: it survives `machine:reboot`
  (a C64-level reset via `C64::start_cartridge`, firmware RAM config
  untouched; measured 3/3, 2026-09-05) and only a firmware boot reloads
  flash.  The earlier "reverts to Auto" reading was neighbouring lanes'
  own restores.  A `Cartridge Preference` PUT leaves a
  running 6510 alone (marker and jiffy clock intact 6/6, #217), so the
  re-PUT in `run_prg_via_sys` is safe with `reset=False` too.  `Bus Operation Mode` is irrelevant.  **Raw `$DE00`
  bytes are not a presence test from either side.**  A host-side
  `read_memory` of the I/O window returns bytes that do not depend on the
  cartridge and are not reproducible -- three observers reported three
  different patterns for the same physical cartridge under the same
  stated conditions (item 3 above).  A 6510 read is no better as a raw
  byte pattern: zeros were seen with `Preference = Auto` and with no
  cartridge, but a deselected cartridge after `client.run_prg()` gave
  `fb fb`, `06 fb`, `7c 00`, `ff ff` and `06 60` at PP `$0000` across
  runs (#217), and a working one shows the CS8900a's registers (`FF FF`
  at `$DE00/$DE01`, then PPPtr/PPData residue; measured 2026-09-04) --
  so neither "zeros" nor "non-zero" means anything.  The only valid test is the one
  ip65's `eth_init` performs (`drivers/cs8900a.s:133-137`): clockport
  enable, `PPPtr = $0000`, `PPData == $630E`, executed **on the 6510**.
* **Do not start the program with `client.run_prg()`** -- the firmware's
  runner load path deselects the external cartridge.  Isolated in #217
  (U64E, n=3 per arm, interleaved, re-PUT + reset before every arm):
  `run_prg` and `load_prg` alone both leave the cartridge absent; the
  REST `reset()` alone and host DMA writes (REST or SocketDMA) followed
  by a typed `SYS` leave it present; after a `run_prg` the deselection
  is **sticky across every `reset()`** and only a re-PUT of `Cartridge
  Preference` (same value, no reset needed) reselects it.  A deselected
  cartridge does not read as zeros reliably -- PP `$0000` came back
  `fb fb`, `06 fb`, `7c 00`, `ff ff` -- only `!= $630E` means anything.
  Use `run_prg_via_sys(target, prg)`, which writes the PRG into RAM,
  types `SYS`, and on a U64 whose preference reads `External` re-PUTs
  it first (`reselect_cartridge=False` opts out).  Stock ip65 `ping.prg`
  reports `INIT DRIVER: FAILED` under `run_prg` and pings normally under
  `run_prg_via_sys`.  Live matrix:
  `tests/test_run_prg_cartridge_visibility_live.py`.
* **A complete RX read releases the frame without SkipNow, but the next
  header appears only after RxEvent's high byte is read** (#219, U64E,
  n=3 per variant, two host-queued frames): after reading all RxLength
  bytes, an immediate RTDATA read gives `$0000`; reading `$DE05`
  (RxEvent high, PP `$0124`) first presents frame 2 -- zero poll
  iterations, no skip.  A partial read does not advance: RTDATA keeps
  delivering the rest of the same frame until SkipNow.  Delays of
  100 µs-10 ms, PP `$0000` reads, PPTR writes, the RxEvent *low* byte,
  `$DE00/01`, and PP `$0400` do not present it; only the high-byte read
  does -- exactly ip65's poll sequence; reading the ISQ (PP `$0120`)
  does not present it either (3/3).  The chip holds up to **three**
  100-byte frames and keeps the **newest** (8 queued -> frames 6, 7, 8
  delivered, RxMISS 5; n=2 per depth).  "Three" is a ceiling for
  100-byte frames injected 50 ms apart, not a property of the chip: at
  4 queued one trial kept two, so the effective depth depends on where
  the injection cadence lands in the chip's overwrite bookkeeping, and
  the receive buffer is far larger than three such frames in bytes --
  what is measured is event/frame bookkeeping, not RAM.  The live test
  admits k in {2, 3} at 8 queued by design.  An earlier "buffers two, third
  dropped" reading was a leftover half-read frame behind a blind
  SkipNow drain, retracted on #219.  `_emit_read_frame` keeps its skip
  because its fixed 60-byte body read is a partial read.  Live:
  `tests/test_cs8900a_fifo_live.py`.
* **Resolve before the first exchange with a host: pass the ARP frame,
  or use a responder with `my_mac=`, which answers ARP (issue #218).**
  macOS holds every reply while it has no *complete* neighbour entry for
  the C64 (its own ARP request goes unanswered and the entry sits
  `incomplete`; entry absent 0/8, entry present 8/8 -- #218 paired
  rounds; the "stale entry behind revalidation" case is inferred, not
  measured, because the `arp -S` control needs root) -- so a routine
  that only pinged got 0/8 with the requests visibly leaving the wire and
  the replies still sitting on the host, and 6/6 once an ARP request
  preceded the ping (issue #212, closed invalid: it was never a chip
  fault).  ip65 is immune because `icmp_ping` ARPs first and
  `arp_process` answers requests.  The harness does the same, opt-in:
  - **Pinging:** `build_arp_request_frame(src_mac, src_ip, target_ip)`
    (60 bytes, RFC 826 at ip65's `ap_*` offsets) into RAM, then
    `build_ping_and_wait_code(..., arp_frame_buf=ADDR)` /
    `build_ping_and_wait_tod_code(..., arp_frame_buf=ADDR)` transmit it
    before the echo request in the same run and drain the ARP reply as a
    non-matching frame.  `run_ping_and_wait` (VICE-only) does this by
    default (`arp=True`), deriving the request from the echo frame's own
    MAC/IPs.
  - **Responding:** `build_icmp_responder_code` /
    `build_icmp_responder_tod_code` /
    `build_read_and_respond_echo_request_code` with `my_mac=` answer an
    ARP request for `my_ip` from the received frame in place and go back
    to waiting for the echo (`run_icmp_responder(my_mac=...)`; the
    consume routine reports `RESULT_ARP_REPLY_SENT = 0x03`).  Without
    `my_mac` -- and without `arp_frame_buf` -- a builder emits no ARP
    code.  Sizes at 0e56950 (after #487), plain / with ARP: consume
    429 / 738 B, responder 481 / 783 B, TOD responder 605 / 907 B,
    ping-and-wait 336 / 472 B, TOD ping-and-wait 460 / 596 B.  Neither
    responder fits the 480-byte `$C000-$C1DF` span below the bridge
    fixture's `$C1E0` scratch any more.
  - `parse_arp(frame) -> ArpPacket | None` reads either direction back
    from a buffer or a capture.

  The ARP behaviour is proven by `tests/test_cs8900a_arp.py` (default
  suite; runs the emitted 6502 on `tests/cs8900a_sim.py`) and by the
  two-VICE `tests/test_bridge_arp.py`.  The 0/8 -> 6/6 figure above was
  taken with a hand-built ARP frame and `build_tx_code`, not with these
  builders; on silicon `arp_frame_buf` is driven by
  `tests/test_first_exchange_live.py` (with `build_ping_and_wait_tod_code`),
  and no dated result of that pass is recorded here.  Pinning a static
  neighbour entry on the host remains a valid workaround for code that
  cannot change.
* **Drain the chip's RX queue before the first exchange (issue #222):**
  ``build_ping_and_wait_code`` / ``build_ping_and_wait_tod_code`` (and,
  since #303, ``build_tx_code``) take ``drain_first=True``, which SkipNows
  every frame already queued (at most ``DRAIN_RX_MAX_FRAMES`` = 8) before
  the first transmit; ``drain_status_addr=`` records the remaining budget.  Frames
  that arrive while nobody reads sit in the CS8900a's queue, and an
  exchange started on top of them loses its reply: the chip counts it in
  RxMISS ("no receive buffer") and never presents it.  Measured on the
  U64E + RR-Net (2026-09-05, arms interleaved, n=6 each, LineST read on
  the 6510 microseconds before each TX, host link watched at 100 ms): the
  first ping after a fresh reset + chip init + 5 s idle matched 3/6, the
  same preceded by the drain 6/6, ~1 s after init 6/6, in a steady
  session 12/12; all 7 misses had LinkOK set, both frames on the wire,
  no ``en4`` link transition and RxMISS +1, and every miss started with
  frames queued while every match started with an empty queue.  The
  stale frames on this bench are the host's own DHCP DISCOVER broadcasts
  from ``en4`` (342 bytes, ~every 10 s; RxCTL ``$0D05`` accepts
  broadcast), and the REST ``reset()`` does not reset the chip
  (RxCTL/LineCTL/IA survive it), so a "fresh session" inherits the old
  queue.  With three such frames injected, no drain misses 3/3 (RxMISS
  1 each) and the drain matches 3/3; an empty queue matches 3/3 without
  it.  A second ping 1 s after a miss matched 7/7, so one retry also
  covers it.  The promiscuous-mode / link-bounce candidate from the #218
  review is out (no link transition in 30 trials, LinkOK at every TX).
  Live: ``tests/test_first_exchange_live.py``; the
  simulator models blind SkipNow releasing a queued frame
  (``tests/test_cs8900a_drain.py``).

## Capture-only sample (host tcpdump)

Once the bridge is up and two VICE instances are running on it, you
can observe their traffic on the host:

```bash
sudo tcpdump -nne -i feth0     # macOS: capture on a feth peer, not bridge10 (it has no members)
sudo tcpdump -nne -i br-c64    # Linux (last run 2026-04-10)
```

This is useful for debugging your test cases and for verifying that
frames you expect to be sent are actually leaving the chip.

## Timeouts: host-side wall clock

Bridge networking polling loops use a **host-side wall-clock pattern**
(see `src/c64_test_harness/poll_until.py`).  The 6502 side runs only a
small bounded "peek batch" routine -- a fixed number of CS8900a RxEvent
poll iterations -- and immediately RTSes whether or not a frame arrived.
Python owns the wall-clock deadline via `time.monotonic` and decides
whether to call the peek again.

Why not let the 6502 own the timeout in the test harness?  Earlier
versions used a 3-level inner counter (`DEC $F0/$F1/$F2`) to bound the
poll to "about 5 seconds".  That budget is denominated in 6502 cycles,
so it evaporates in microseconds under VICE warp mode -- the C64 gives
up before any TAP frame can arrive.  For **shippable applications**
that do not run under warp, 6502-owned timeouts are appropriate and
supported via CIA1 TOD (see "Test harness vs shippable application"
below); warp-mode test runs must use the host-driven pattern
described here.

The host-side pattern works in **both** normal and warp modes (verified
10/10 each via `scripts/bridge_ping_demo.py [--warp]` on Linux, 2026-04-10;
the demo hardcodes the Linux interfaces).  UCI networking is separate --
see [uci_networking.md](uci_networking.md); it does not go through
`poll_until_ready`.

### High-level entry points

* `bridge_ping.run_ping_and_wait(transport, ...)` -- transmit an echo
  request and poll for a matching reply.  Owns the wall-clock budget
  and re-polls on mismatched frames (e.g. host IPv6 multicast).
* `bridge_ping.run_icmp_responder(transport, ...)` -- wait for an
  echo request addressed to ``my_ip``, swap IPs/MACs, patch the ICMP
  checksum, and TX the reply -- all inside a single JSR after the
  Python-side poll reports a frame is waiting.
* `poll_until.poll_until_ready(transport, code_addr, result_addr, ...)` --
  the underlying generic primitive.  Backend-agnostic; any peek
  routine that follows the contract in its docstring works.

### Lower-level building blocks

* `bridge_ping.build_rx_peek_code(load_addr, result_addr, *, batch_size=500)`
  -- bounded CS8900a RxEvent peek (returns 0x01 ready / 0xFF batch
  exhausted).  Uses ZP `$F0/$F1` only (`$F2` is freed).
* `bridge_ping.build_read_and_match_echo_reply_code(...)` -- one-shot
  drain + ICMP echo-reply matcher (returns 0x01 match / 0x02 mismatch).
* `bridge_ping.build_read_and_respond_echo_request_code(...)` --
  one-shot drain + transform + TX reply (returns 0x01 done / 0x02 mismatch).

The older single-JSR builders `build_icmp_responder_code` /
`build_ping_and_wait_code` / `build_rx_echo_reply_code` still poll with
an in-6502 3-level iteration counter (`_emit_poll_rx`, `$F0-$F2`, ~4-5 s
at 1 MHz), so their timeout evaporates under warp exactly as described
above; under warp use `run_ping_and_wait` / `run_icmp_responder`, which
are built from the peek and one-shot routines.  For **shippable
applications** (real C64, Ultimate 64, VICE normal mode) use the
`*_tod_code` variants in the "Test harness vs shippable application"
section below.

## Known limitations

### TX builder hazards and what now guards them (issues #234, #235, #236, #238)

These hazards — the four in the heading plus the #303 starvation, the
#487 skip-and-retry, the #404 page copy and the #438 odd-length opt-in
below — are hardware-only: an emulated CS8900a asserts `Rdy4TxNOW` at
once and resets instantly, so **no VICE test can fail on any of them**.
The guards are structural byte pins (`tests/test_cs8900a_register_pins.py`)
and runs on the simulated chip (`tests/test_cs8900a_tx_bound.py`,
`tests/test_cs8900a_tx_drain.py`, `tests/test_cs8900a_tx_skip_retry.py`,
`tests/test_cs8900a_drain_status_guard.py`). All are reached through
`_emit_tx_frame` in `bridge_ping.py`, the single TX sequence every builder
emits (nine call sites).

Result bytes the TX builders can now store:

| Byte | Meaning |
|---|---|
| `0x01` | the routine's goal reached — for a transmit, `Rdy4TxNOW` asserted and the frame was copied into RTDATA; **not** proof of delivery |
| `0x02` | frame consumed, no match (consume routines) |
| `0x03` | `RESULT_ARP_REPLY_SENT` |
| `0x04` | `RESULT_TX_NOT_READY` — `Rdy4TxNOW` did not assert within `CS8900A_TX_READY_MAX_POLLS`; nothing copied |
| `0x05` | `RESULT_RESET_TIMEOUT` — `build_cs8900a_reset_code` only |
| `0xFF` | RX timeout |

- **The `Rdy4TxNOW` poll is bounded**
  ([#236](https://github.com/JC-000/c64-test-harness/issues/236)). It was
  a `BEQ` to itself: a chip that never asserted hung the 6510 with no
  diagnosis. Every TX site now gives up after
  `CS8900A_TX_READY_MAX_POLLS` = 65,536 polls (13 cycles each, ~0.85 s
  at 1 MHz; a whole `0x04` run measured about 1.02 s at 1 MHz and 0.15 s
  at 48 MHz before #487's skip phase, #303 below) and stores `0x04`. The
  orchestrators `run_ping_and_wait` / `run_icmp_responder` return it. The
  poll counts in `X:Y`, so X is clobbered by every transmit.
- **`0x01` is a completion flag, not a delivery flag**
  ([#235](https://github.com/JC-000/c64-test-harness/issues/235)).
  Nothing reads `TxEvent` or `TxBidErr` after the copy. Measured: a
  throughput sweep reported **3072 successes while the host NIC's packet
  counter did not move** — though that run also fed invalid lengths
  (#238), so it does not by itself show the chip dropping valid frames.
  Confirm delivery out of band — a host-side counter or capture — never
  from this byte. `build_tx_code`'s docstring now says so.
- **`frame_len` must be 2..1514 and, by default, even; violations raise
  at emit time** ([#238](https://github.com/JC-000/c64-test-harness/issues/238),
  [#404](https://github.com/JC-000/c64-test-harness/issues/404)).
  The copy loop copies two bytes a pass. Measured on hardware against the
  old 8-bit-Y loop, 8 frames per length, delivery classified by host NIC
  counter deltas: an **odd** length puts exactly one frame on the wire and
  then hangs the 6510 unrecoverably, and even lengths 258–512 were each a
  silent no-op that still stored `0x01` (longer ones fail by the same
  mechanism, not by measurement). `build_tx_code`,
  `build_ping_and_wait_code` and `build_ping_and_wait_tod_code`
  (`tx_frame_len`, `arp_frame_len`) raise `ValueError` for anything above
  `CS8900A_TX_MAX_FRAME_LEN` = 1514 (an Ethernet frame without CRC) and for
  odd lengths — always for the ping builders, and for `build_tx_code`
  unless it is passed `allow_odd_frame_len=True` (next item). The other
  route for an odd frame is to pad it by one byte (the IP total-length
  field governs the datagram). Since #404 a frame above 256 bytes is copied in whole pages
  (`X` counts pages, `INC $FC` advances the pointer, as ip65's `send`
  does) and then the even remainder; up to 256 the copy loop is the one
  #238 measured. `build_tx_code` is 159 bytes up to 256, 164 at a whole
  number of pages and 180 otherwise (`drain_first=True` adds 40) — past
  the 128-byte PUT threshold, so zero `/Temp` attachments through
  `transport.write_memory` (#294) but not through a direct
  `client.write_mem`.
  **Measured on silicon** (U64E fw 3.15 `bce4535e`, external RR-Net,
  2026-09-15, at 1 MHz (Turbo Control Off); not tried at 48 MHz;
  ip65 `pingstatic` control passed first, `$630E` identity; conditions,
  all 40 trial rows and the driver script in
  [#404's evidence comment](https://github.com/JC-000/c64-test-harness/issues/404#issuecomment-5688922093)):
  `build_tx_code` frames of 256/258/512/1514 bytes plus a
  no-transmit null arm, interleaved in 8 rounds with a rotated order, one
  UDP frame to en4's MAC per trial. Delivery was counted by `netstat -I
  en4 -b` deltas, not by the result byte: 256 **8/8**, 258 **7/8**, 512
  **8/8**, 1514 **8/8**, null 0/8. Every delivered trial's Ibytes delta
  equals the frame length exactly. The one 258 miss stored
  `RESULT_TX_NOT_READY` (`0x04`, nothing copied — the #236 bound, not the
  copy loop), and the next trial sent normally without a reset. Its cause
  is not established: 1 of 32 transmits, preceded by a delivered 256
  frame (so not a busy-after-large-frame effect), and nothing
  length-specific is shown at n=8. Cartridge
  Preference was set `External` inside the lock and read back `Auto`
  afterwards.
- **An odd length can be copied ip65's way, behind an opt-in**
  ([#438](https://github.com/JC-000/c64-test-harness/issues/438)).
  `build_tx_code(..., allow_odd_frame_len=True)` writes TxLength = the true
  odd length and rounds the copy count up to a whole word, so one pad byte
  read from `frame_buf + frame_len` fills the last word — what ip65's `send`
  does via `adjustcnt` (`drivers/cs8900a.s:449`, `:523-531`; source-read).
  That byte is whatever RAM follows the frame buffer, and it is written into
  the chip's TX buffer; the chip keeps it off the wire (measured, below).
  The emitted loop then always compares `Y` against an even count, which is
  the #238 hang removed at its mechanism, and that much is checkable without
  a chip: `tests/test_cs8900a_tx_bound.py` runs nine odd lengths on the
  simulated chip and pins TxLength, every copied byte, the single pad byte,
  and `ceil(n/2)` words exactly. **Measured on silicon** (U64E fw 3.15
  `bce4535e`, external RR-Net point-to-point to en4, 1 MHz, 2026-09-23;
  ip65 `pingstatic` control passed 3/3 earlier the same day, recorded on
  #438; [#438's evidence
  comment](https://github.com/JC-000/c64-test-harness/issues/438#issuecomment-5798081221)): odd lengths 61, 101, 255, 257, 511 and 1513,
  paired and interleaved with even controls (62, 100, 254, 258, 512, 1514)
  and a control that sends the odd frame as `frame_len + 1`, with a marker
  byte at `frame_buf + frame_len`. Each frame was checked by host BPF
  capture on en4 and `netstat -I en4 -b` deltas. 54 of 60 odd transmits
  arrived with capture length and `Ibytes` delta equal to the true
  length, a byte-exact body and no marker (the other 6 stored `0x04`,
  below); 55 of 60 even controls likewise; the `frame_len + 1` control put the marker on the wire 48/48,
  so the instrument sees a leaked pad byte. No FIFO desync on the frame
  after an odd one. The `0x04` results over the 4 sessions (6 odd, 5
  even, 5 padded) hit every arm alike and are attributed to RX-buffer
  starvation (#303), not the odd path; one padded transmit stored `0x01`
  and arrived as nothing (cause not established). The default stays the
  refusal by owner decision on #438. For an even length the flag changes
  nothing — the emitted bytes are identical, pinned per length.
- **The chip can be reset: `build_cs8900a_reset_code`**
  ([#234](https://github.com/JC-000/c64-test-harness/issues/234)).
  Measured: `Rdy4TxNOW` dead across 65,536 polls while every register the
  harness exposes read healthy (`$630E` identity, `RxCTL $0D85`,
  `LineST $1294` LinkOK, `SelfST $00D6` INITD, `BusST $0018`), surviving a
  C64 reset, `reset(scope="machine")`, and re-running bring-up; an explicit
  SelfCTL (`$0114`) bit-6 RESET plus re-init cleared it. The builder writes
  SelfCTL low byte `$40`, reads SelfCTL until bit 6 clears (at most
  `CS8900A_RESET_MAX_POLLS`, else `0x05` with nothing programmed), then
  programs RxCTL, the Individual Address (with `mac=`) and LineCTL in ip65's
  order. **The readiness probe is a transmit afterwards**: a register read
  cannot tell a starved chip from a healthy one, but `build_tx_code` answers
  `0x04` instead of hanging.
- **Unread RX frames starve the TX buffer** (#303, measured on the U64E
  fw 3.15 `bce4535e`, external RR-Net to en4, 2026-09-23;
  [evidence](https://github.com/JC-000/c64-test-harness/issues/303#issuecomment-5798261175)).
  RxCTL accepts broadcast, so frames the host puts on the link sit unread
  in the chip's shared buffer, and while they do `Rdy4TxNOW` does not
  assert. That state has every property #234 reports, but that #234 *was*
  it is inferred, not measured — #234's session was not reproduced.
  Paired n=6 at 1 MHz, TX 1514 B bid: three injected host frames gave
  `0x04` 5/6, none 0/6; the unprovoked `0x04`s in the #438 run (16 of
  174) are attributed to this cause, not shown to be it. Once starved it
  persisted under the pre-#487 TX path: every retry stayed `0x04` (16/16)
  until the queue was drained or the chip reset. `build_cs8900a_reset_code` cleared 10/10 starved chips
  (5 at 1 MHz, 5 at 48 MHz) and the next two transmits reached en4 20/20;
  the no-reset control stayed `0x04` 10/10. A standalone SkipNow drain
  (`_emit_drain_rx`) freed the next transmit 4/4, with one failure on the
  transmit after that. `build_tx_code(..., drain_first=True)` packages
  that drain before the bid (as on the ping builders since #222). On a chip confirmed starved (two
  plain transmits both `0x04`) it transmitted byte-exact to en4 6/6
  against 0/6 without it, paired and interleaved (1 MHz, 1514 B, head
  4f4781d, 2026-09-23, fw `bce4535e`;
  [evidence](https://github.com/JC-000/c64-test-harness/issues/303#issuecomment-5799700978)).
  A `0x04` run costs about 1.02 s of `run_subroutine` wall time at 1 MHz
  (a bare `RTS` 0.11 s) and about 0.15 s at 48 MHz (measured before #487's
  skip phase, which adds eight BusST reads in front).
- **Every TX site SkipNows received frames when `Rdy4TxNOW` is clear**
  ([#487](https://github.com/JC-000/c64-test-harness/issues/487)): up to
  `CS8900A_TX_SKIP_TRIES` = 8 reads of `Rdy4TxNOW`, each clear one
  followed by SkipNow when RxEvent shows a queued frame, then the #236
  bounded poll unchanged. Modelled on ip65's `send`
  (`drivers/cs8900a.s:452-467`, source-read), which is not the same: it
  skips unconditionally on a clear read and fails after the 8; the
  harness gates the skip on RxEvent, like its #222 drain, and keeps the
  bounded poll after. So a builder without `drain_first` transmits
  through a chip starved by up to 8 unread frames; deeper queues still
  need the drain. It costs 60 bytes per TX site (`build_tx_code` 159-180,
  the ping and responder builders 336-907), and the skipped frames are
  discarded, so a routine that must read a frame queued behind its own
  transmit loses it on a starved chip, as ip65 does. **Measured on
  silicon** (U64E fw `bce4535e`, external RR-Net to en4, #495 head
  8263182, 1 MHz, 1514 B, 2026-09-23;
  [evidence](https://github.com/JC-000/c64-test-harness/issues/487#issuecomment-5806809683)): on a chip confirmed
  starved (3 injected host frames, then two pre-#487 transmits both
  `0x04`), plain `build_tx_code` without `drain_first` transmitted
  byte-exact 7/7 and the ungated ip65 form 7/7, against 1/6 for the
  pre-#487 code, interleaved over 2 sessions; the RxEvent gate made no
  difference at this n. Caveat: 5 of 27 trials self-cleared between the
  two confirming probes and were not counted, and one confirmed-starved
  control still sent, so starvation held less reliably than in #303. `drain_status_addr` (on
  the three builders that take `drain_first`) is refused with
  `ValueError` when it lands on `result_addr`, a transmitted frame or the
  routine's own bytes.
- **ip65 does not actually wait for RESET to clear** (read from source).
  Its loop (`drivers/cs8900a.s:321-328`) is
  `jsr packetpp_a1 / ldy ppdata / and #$40 / bne`: it loads SelfCTL into
  Y but tests A, which `packetpp_a1` leaves at `$14`, so it exits on the
  first pass. On silicon that costs nothing: bit 6 reads clear on the
  first poll after the RESET write (0 polls, 5/5, U64E, 1 MHz, #303) while
  the reset does take effect (RxCTL `$0005` and LineCTL `$0013`, their
  reset values, read afterwards), so the harness's wait is zero too.

### Warp mode and ip65 DHCP

This caveat applies only to **ip65-driven** ethernet tests (DHCP, full
TCP/IP).  ip65's DHCP state machine has been observed to misbehave in
warp mode independently of the poll-budget issue described above.  The
host-driven bridge ping orchestrators work fine in warp mode --
the demo opts in via `--warp`.

### ip65's shipped config is not zero

ip65 ships `cfg_ip` pre-initialised to **192.168.1.64**, `cfg_netmask` to
255.255.255.0, `cfg_gateway` to 192.168.1.1 and `cfg_mac` to
`00:80:10:00:51:00` (`ip65/ip65/config.s:17-22`; only `cfg_dns` is zero).
A DHCP check written as "`cfg_ip` is non-zero" therefore passes with the
cable unplugged, and a "`cfg_mac` is non-zero" check proves nothing about
whether `eth_init` ran -- the driver programs the chip's IA from its own
table (`drivers/cs8900a.s:338-349`), and `ip65_init` copies that into
`cfg_mac` afterwards.  Assert the lease for what it must be: an unpinned
lease must fall **inside the configured DHCP pool**; a `dhcp-host`
reservation must **equal the reservation exactly** (reservations normally
sit outside the pool by design, so "inside the pool" is the wrong test for
them).  In both branches reject the shipped default **by name**, with a
message distinct from the zero case, because they mean opposite things:
`192.168.1.64` = the DHCP code never ran; `0.0.0.0` = it ran and cleared
the address.  (Found by the c64-wireguard project's red-green review.)

### Frame minimum size

The CS8900a expects ethernet frames to be at least 60 bytes (minimum
data, before the 4-byte FCS that the chip auto-appends).  Smaller
payloads must be padded.  The `build_echo_request_frame` helper in
`c64_test_harness.bridge_ping` does this automatically.

## Test harness vs shippable application

The bridge networking helpers in this project come in **two flavours**
that solve different problems:

### 1. Test-orchestration path (host-driven)

Used by `tests/test_bridge_ping.py` and `scripts/bridge_ping_demo.py`.
The Python test harness owns the wall clock: it pauses the 6502
between iterations via the VICE binary monitor, checks host-side
monotonic time, and decides when to time out.  This pattern works
under **VICE normal mode** and **VICE warp mode** (for fast automated
test runs).  It is **VICE-only**: every orchestrator on it
(`run_ping_and_wait`, `run_icmp_responder`, `poll_until_ready`) calls
`jsr()`, which needs the binary monitor's register and checkpoint
commands; `Ultimate64Transport` has no `jsr` (issue #209).  On the U64 use
the `*_tod_code` builders below, started with `run_subroutine`.

Relevant helpers: `run_ping_and_wait`, `run_icmp_responder` and the
routines they assemble (`build_rx_peek_code`,
`build_read_and_match_echo_reply_code`,
`build_read_and_respond_echo_request_code`, `build_tx_code`) in
`c64_test_harness.bridge_ping`. The single-JSR `build_ping_and_wait_code`
/ `build_icmp_responder_code` / `build_rx_echo_reply_code` are also
host-started but carry an in-6502 iteration-counter timeout, so they are
normal-mode only (§ "Lower-level building blocks").

**This path is not shippable.**  A real C64 networking application
running on bare iron or a standalone Ultimate 64 Elite has no Python
driving a binary-monitor socket on the other side, so the 6502 code
cannot rely on the host to enforce timeouts.

### 2. Shippable-application path (6502-driven TOD)

Used by the lower-level code builders in
`c64_test_harness.tod_timer`.  The 6502 owns its own deadlines by
reading **CIA1 Time-of-Day** and comparing against a pre-computed
"tenths-since-start-of-poll" value.  This is pure 6502 code; it runs
standalone on:

* Real Commodore 64 hardware (TOD at wall-clock rate).
* Real Ultimate 64 Elite, at any turbo speed from 1 to 48 MHz (TOD
  is flat 1.0x across the full turbo range -- verified empirically).
* VICE 3.10 normal mode (TOD at ~1.0x wall).

It does **not** work under VICE warp mode, where CIA1 TOD is virtual-
CPU clocked and accelerates with the CPU (~31x wall on VICE 3.10);
the 6502 timeout would expire ~31x too fast.  Shippable applications
do not run under warp anyway; only automated tests do, and those use
the test-orchestration path above.

The TOD poll core lives in `src/c64_test_harness/tod_timer.py` and
exposes three code builders:

* `build_tod_start_code(load_addr)` -- start CIA1 TOD at 00:00:00.0.
* `build_tod_read_tenths_code(load_addr, result_addr)` -- read TOD
  and store elapsed tenths since start as an LE16 value.
* `build_poll_with_tod_deadline_code(load_addr, peek_check_snippet,
  result_addr, deadline_tenths)` -- generic poll loop that inlines a
  user-supplied 6502 "ready?" snippet and bails out when the TOD
  deadline elapses.  `peek_check_snippet` is raw 6502 bytes that must
  leave `Z=0` when the device is ready -- for CS8900a RxEvent this
  is `LDA $DE05 / AND #$0D` (`CS8900A_RXEVENT_MASK`); any other device's
  status test fits the same slot.

Zero-page footprint: `$F0`-`$F5`.  Deadline cap: **599 tenths
(59.9 s)** -- for longer waits, loop in the caller.

### Which pattern should I use?

| Scenario                                        | Use |
| ----------------------------------------------- | --- |
| Pytest test on VICE normal mode                 | Either (test path is simpler) |
| Pytest test on VICE warp mode                   | Test path (host-driven) |
| Pytest test on Ultimate 64                      | **Shippable path** (TOD builders via `run_subroutine`; `jsr` is VICE-only) |
| Validate a 6502 ping routine end-to-end         | Either |
| Ship a `.prg` on disk to a real C64 user        | **Shippable path** (TOD) |
| Run on a standalone U64E with no host           | **Shippable path** (TOD) |
| Run on VICE warp to burn CI budget              | Test path (host-driven) |

The two paths are **additive** -- neither replaces the other.  The
higher-level `build_*_tod_code` variants in `bridge_ping.py` wrap the
TOD poll core for common ICMP scenarios:

* `build_ping_and_wait_tod_code` -- pure-6502 ping-and-wait that
  TXes an echo request, polls RX with a TOD deadline, reads the
  reply, and verifies identifier/sequence.
* `build_icmp_responder_tod_code` -- pure-6502 responder that polls
  RX with a TOD deadline, receives one ICMP echo request for a
  given IP, transforms it into an echo reply in place, and TXes it.
* `build_rx_echo_reply_tod_code` -- pure-6502 echo reply receiver
  that polls RX with a TOD deadline and drains frames into a
  buffer until one matches the expected identifier/sequence.

All three are counterparts of `build_ping_and_wait_code` /
`build_icmp_responder_code` / `build_rx_echo_reply_code` and take the
same arguments plus `deadline_tenths` (1..599, default 50), except that
`build_rx_echo_reply_tod_code` names its match fields `expect_id` /
`expect_seq` where `build_rx_echo_reply_code` has `identifier` /
`sequence`.  See `tests/test_bridge_ping_tod.py` for a full two-VICE
bridge round trip using these variants on VICE normal mode, plus a live
Ultimate 64 TOD primitive test at 1 / 8 / 24 / 48 MHz turbo speeds
(gated by `U64_HOST` and `U64_ALLOW_MUTATE`, since it changes CPU speed).

## See also

* `tests/test_ethernet_bridge.py` -- raw L2 broadcast frame exchange
  (works fully end-to-end, both directions)
* `tests/test_bridge_ping.py` -- IP-layer ICMP exchange via the bridge
* `src/c64_test_harness/bridge_ping.py` -- helpers for building
  ICMP echo frames and 6502 RX/TX routines for RR-Net mode
  (register offsets match ip65's `cs8900a.s`)
* `src/c64_test_harness/tod_timer.py` -- CIA1 TOD-based 6502 timeout
  helpers for the shippable-application path (see "Test harness vs
  shippable application" above)
* `tests/test_tod_timer.py` -- unit tests for the TOD code builders
* `tests/test_bridge_ping_tod.py` -- live TOD-based bridge ping round
  trip on VICE normal mode (shippable-application path) plus live
  U64 TOD primitive test across turbo speeds
* `scripts/setup-bridge-feth-macos.sh` /
  `scripts/teardown-bridge-feth-macos.sh` /
  `scripts/cleanup-bridge-feth-macos.sh` (macOS)
* `scripts/setup-bridge-tap.sh` (Linux; ran on 26.04 arm64, 2026-12-27) /
  `scripts/teardown-bridge-tap.sh` /
  `scripts/cleanup-bridge-networking.sh` (Linux; last run 2026-04-10, changed since)
* `tests/bridge_platform.py` — cross-platform constants
  (`ETHERNET_DRIVER`, `IFACE_A`, `IFACE_B`, `BRIDGE_NAME`, `SETUP_HINT`,
  `BRIDGE_HOST_IP`, `BRIDGE_IP_A`, `BRIDGE_IP_B`) and the macOS helpers
  `probe_vice_pcap_ok()`, `bpf_attached_interfaces()`, `host_mac()`
* `tests/test_bridge_ping.py::TestBridgeIcmpRoundTrip` -- full
  round-trip test where B's 6502 responder swaps IPs/MACs and TXes
  an ICMP echo reply in the same JSR that consumed the request
* `scripts/bridge_ping_demo.py` (Linux only: it hardcodes `tap-c64-*` /
  `tuntap`; last run 2026-04-10, changed since) -- visible two-VICE demo: launches
  both instances side by side (not minimized) and runs the ICMP
  round-trip in a loop with live per-screen status (ping counter +
  latest result, green/red). Run with
  `PYTHONPATH=src python3 scripts/bridge_ping_demo.py` (Ctrl+C to
  stop, or `--count N` to limit iterations).  Add `--warp` to verify
  the host-side wall-clock pattern under VICE warp mode.
