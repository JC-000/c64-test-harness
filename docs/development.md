# Development environment

This page is the detailed source of truth for setting up a `c64-test-harness` dev environment. The README's "Getting started" summarises it.

Two platforms are covered:

- **macOS (Homebrew)** is the primary, current path: the project's dev machine runs it.
- **Ubuntu 26.04 LTS** is secondary and the Linux target (#512); its installer passed on a 26.04 arm64 VM on 2026-12-27 but the pytest suite did not, and x86_64 is not run ([details](#ubuntu-2604-lts-scriptssetup-dev-envsh)). 25.04 and 25.10 (both past end of life) are refused without `--force`. The 25.10 record: its one-shot `scripts/setup-dev-env.sh` installer **passed end to end on 2026-09-28** in a fresh Ubuntu 25.10 aarch64 VM (lima, cloud image `ubuntu-25.10-server-cloudimg-arm64` 20260703, no host mounts, port forwarding off): `verify-dev-env.sh` READY (18 ok, 0 missing), and `--smoke` passed.

`scripts/verify-dev-env.sh` is the read-only diagnostic for both.

Both platforms use the same canonical venv, **outside the repo**, at `~/.local/share/c64-test-harness/venv`. Do not create a venv inside the repo or a worktree. That venv is for developing this repo; other repos and lanes on this bench use a separate venv of their own (harness `master` from GitHub).

The package has no runtime dependencies. The extras are `dev` (`pytest`) and `notify` (`watchdog`, for filesystem-event wakeups in `DeviceLock`). VICE 3.10 is needed only for the emulator backend. The package imports and drives Ultimate hardware without `x64sc`/`c1541` installed. `verify-dev-env.sh` still treats VICE as critical, so a hardware-only machine reports NOT READY.

## macOS (Homebrew)

The dev machine is Apple Silicon (arm64) on macOS 27.0 (build 26A428). Checked on 2026-09-28:

- Homebrew `vice` 3.10 at `/opt/homebrew/bin/x64sc` and `/opt/homebrew/bin/c1541`, where `x64sc -features` reports `HAVE_RAWNET yes` / `HAVE_PCAP yes`;
- the venv built on Homebrew `python@3.13` (3.13.13).

Bridge networking uses the BSD bridge driver plus `feth` peer interfaces; see `docs/bridge_networking.md` and `tests/bridge_platform.py` for the cross-platform dispatch module. VICE attaches to `feth` through its `pcap` driver rather than `tuntap`, because macOS has no `/dev/net/tun`.

The setup is manual and short:

1. **Install Homebrew** if you don't have it yet: <https://brew.sh>. Never run `brew` as root.

2. **Install VICE 3.10 and Homebrew's Python.** The `vice` bottle ships `x64sc` and `c1541` with ethernet support already compiled in, so no source build is needed. Python is not pinned: take the unversioned `python` formula, whatever release it is (3.15.0 on 2026-10-21, when master passed its suite in a separate venv built on it with `[dev,notify]`; this repo's own dev venv was still on 3.13 then), and fix forward when it moves:

   ```bash
   brew install vice python
   ```

3. **Create the harness venv** at the canonical path, and install the package editable with the `dev` extra. Name the interpreter explicitly: `/usr/bin/python3` from the Xcode command-line tools is 3.9, below the package's `requires-python >= 3.10`. The venv does not need `--system-site-packages`: nothing the harness or its tests import comes from Homebrew's site-packages.

   ```bash
   /opt/homebrew/bin/python3 -m venv ~/.local/share/c64-test-harness/venv
   ~/.local/share/c64-test-harness/venv/bin/pip install -e '.[dev]'
   ```

   Run tests with `~/.local/share/c64-test-harness/venv/bin/pytest`, or `source` the venv's `bin/activate` first. The editable install points at the checkout it was made from. A worktree needs `PYTHONPATH=<worktree>/src` to test its own code. The version `c64_test_harness.__version__` reports comes from the installed metadata, and is refreshed only by re-running `pip install -e .`.

4. **Verify** with the read-only checker ([below](#quick-check-scriptsverify-dev-envsh)):

   ```bash
   ./scripts/verify-dev-env.sh --no-u64
   ```

   The bridge rows report as optional gaps until step 5 runs.

5. **Optional: the `c64-test` Claude Code skill** in every project. Run `./scripts/install-skill.sh` (see [below](#making-the-c64-test-claude-code-skill-available-globally)).

Steps 6-8 are needed only for the ethernet/bridge tests.

6. **Bridge networking.** `setup-bridge-feth-macos.sh` creates `bridge10` + `feth0`/`feth1`, the macOS-native counterpart to `br-c64` + `tap-c64-{0,1}`:

   ```bash
   sudo ./scripts/setup-bridge-feth-macos.sh
   ```

   Teardown:

   ```bash
   sudo ./scripts/teardown-bridge-feth-macos.sh
   ```

   Emergency recovery (scoped VICE kill + bridge/feth destroy; does not touch the system `bridge0`):

   ```bash
   sudo ./scripts/cleanup-bridge-feth-macos.sh
   ```

   On a machine shared with other networking rigs, the `feth` pair and the `10.0.65.0/24` host address can collide with theirs. See [docs/bridge_networking.md](bridge_networking.md) for the full lifecycle.

7. **BPF node permissions, for host-side packet capture and the patched VICE.** The harness's own capture (`c64_test_harness.capture`, and the tests marked `elevation("bpf_nodes")`) opens `/dev/bpf*` directly. It needs no sudo, but only while the nodes are readable and writable by you: other-rw, or group-rw for a group you are in. **Stock VICE is not affected by these permissions**: it runs as root (step 8), and its pcap gate is `geteuid()`, not the node mode (see Caveats). **The patched VICE from `build-vice-eth.sh` is**: it runs unelevated and enables pcap only when a `/dev/bpf*` node opens read-write for you, so ethernet VICE needs this step. Grant access with one of:

   - **One-shot:** `sudo chmod o+rw /dev/bpf*`. This resets on the next boot. It must cover more than `bpf0-3`: a root VICE takes the two lowest free nodes, and each dnsmasq DHCP rig on a shared bench holds one node permanently. Nodes above `bpf3` exist only once some root process has opened them, so re-run the `chmod` after that.
   - **Persistent:** install Wireshark's **ChmodBPF** (`brew install --cask wireshark-chmodbpf`). At boot its LaunchDaemon runs `chgrp access_bpf` and `chmod g+rw` on every node, which leaves the default `0600` nodes `root:access_bpf 0660`. Its installer already adds the installing user (and the `admin` group) to `access_bpf`; otherwise add yourself and log in again. The dev machine has used it since 2026-10-19, as the previous one did.

   `verify-dev-env.sh` checks every existing `/dev/bpf*` node and names each one you cannot read and write (#502). A node a root process creates later starts root-only unless ChmodBPF is installed, so with the `chmod` a green row holds only until then.

8. **Passwordless sudo for bridge lifecycle, and VICE ethernet without it.** On macOS the bridge lifecycle needs root and is driven non-interactively by the harness, so it needs NOPASSWD sudoers entries. VICE's ethernet does not need root if you build the patched VICE ([below](#vice-ethernet-without-root-the-patched-build)); with stock VICE it does:

   - **Bridge lifecycle.** Setup, teardown, and cleanup of `bridge10` + `feth0`/`feth1` all require root (`ifconfig create`, `addm`, `up`, `inet` assignment). The harness invokes these three scripts from tests. **Prefer root-owned copies** in `/usr/local/libexec/c64-harness/` (`root:wheel 0755`, hardened to take no arguments), named in sudoers with their digest and an empty argument list, as this bench does since 2026-10-20:

     ```
     YOURUSER ALL=(root) NOPASSWD: sha256:<hex> /usr/local/libexec/c64-harness/setup-bridge-feth-macos.sh "", \
                                   sha256:<hex> /usr/local/libexec/c64-harness/teardown-bridge-feth-macos.sh "", \
                                   sha256:<hex> /usr/local/libexec/c64-harness/cleanup-bridge-feth-macos.sh ""
     ```

     The harness looks there first, then at the canonical checkout's `scripts/`, and runs whichever copy a NOPASSWD rule covers (`bridge_platform.resolve_bridge_helper`; the `bridge_scripts` probe, the live cleanup test and `verify-dev-env.sh` all use it). `C64_BRIDGE_HELPER_DIR=<dir>` names the directory outright instead. The `sha256:` digest makes sudo refuse a copy that has changed, so re-install the rule whenever you update the copies. The hardened cleanup does not delete `/tmp/vice_eth_*.rc`: `ViceProcess.stop()` deletes its own rc file, which it writes under `$TMPDIR`.
   - **`x64sc` itself, with stock VICE only.** Stock VICE enables its `pcap` driver only as root (see "Caveats" below). For a stock binary `ViceProcess.start()` wraps the argv with `sudo -n`, so the ethernet tests need `/opt/homebrew/bin/x64sc` to run without a password prompt, and the launch is refused up front with `ViceElevationRequiredError` (carrying the exact sudoers line) otherwise. That binary is user-writable, so the rule is a route to root. **Prefer the patched build**, which needs no rule: with it, drop the `x64sc` line from the drop-in below.

   Install a sudoers drop-in so it doesn't conflict with the main `/etc/sudoers`:

   ```bash
   sudo visudo -f /etc/sudoers.d/c64-test-harness
   ```

   Without root-owned copies, paste the following, substituting your username for `YOURUSER` and your repo path for `/path/to/c64-test-harness`. The scripts must be named at the canonical checkout's path, because sudoers matches the literal path, so a worktree's copy is not covered.

   ```
   # c64-test-harness -- passwordless sudo for bridge networking lifecycle
   # and, with stock VICE only, for the VICE ethernet tests (stock VICE's pcap
   # driver needs root on macOS; the patched build from build-vice-eth.sh does not).
   # Scoped to four binaries by absolute path; does NOT grant general sudo.
   #
   # SECURITY NOTE: the three bridge scripts live under a user-writable repo
   # path, so anyone who can write there can effectively run commands as root
   # via sudo. /opt/homebrew/bin/x64sc is owned by the Homebrew-admin user
   # (the current login on a single-user Mac), so the login user can
   # effectively run x64sc as root. Both caveats are acceptable on a
   # single-user dev workstation; do NOT deploy this entry on a shared
   # or multi-user host.

   YOURUSER ALL=(root) NOPASSWD: /path/to/c64-test-harness/scripts/setup-bridge-feth-macos.sh, \
                                 /path/to/c64-test-harness/scripts/teardown-bridge-feth-macos.sh, \
                                 /path/to/c64-test-harness/scripts/cleanup-bridge-feth-macos.sh, \
                                 /opt/homebrew/bin/x64sc
   ```

   `visudo -f` syntax-checks the file before writing, so a typo won't lock you out. Invoke the scripts directly (`sudo -n ./scripts/…`), never as `sudo bash <script>`: NOPASSWD matches the program sudo runs, and `bash` is not in the list. `scripts/verify-dev-env.sh` parses the `NOPASSWD:` rules out of `sudo -n -l` and reports a `warn` row for each of the three bridge scripts (naming the copy it looked for) and, only when there is no patched build, `/opt/homebrew/bin/x64sc` that no rule names. A blanket `(ALL) ALL` does not count, because it still prompts.

**The one-shot installer on macOS.** `scripts/setup-dev-env.sh` has had a Darwin branch since 2026-04-19:

- stage 1 runs `brew update` and `brew install vice python`;
- stage 2 (the source build) is skipped;
- stage 3 builds the venv;
- stage 4 runs `setup-bridge-feth-macos.sh`;
- `--force` and `--sha256` are ignored.

Its stage 1 also installs Homebrew's unversioned `python`, and stage 3 builds the venv from Homebrew's `python3` (`$(brew --prefix)/bin/python3`, falling back to `/opt/homebrew/bin/python3` without `brew`; `BREW_PYTHON3` overrides it), without `--system-site-packages`, stopping if that interpreter is missing or older than 3.10. It does not do steps 7-8. The first recorded macOS run was on 2026-10-20 with `--no-system-packages --no-bridge --no-u64`, so stage 1 has still not run on macOS: stage 3 built the venv on 3.13.16 and installed the harness into it. Verify reported READY, but it checked the canonical venv rather than the new one; the installer now points verify at the venv it built. At `c89f9cf` the same run had taken `/usr/bin/python3` 3.9.6, failed the editable install (`requires a different Python: 3.9.6 not in '>=3.10'`), and still exited 0 (see [Bringing up a new machine](#bringing-up-a-new-machine)).

### VICE ethernet without root: the patched build

Stock VICE decides whether ethernet may work by `archdep_rawnet_capability()`, which on macOS is only `geteuid() == 0`. macOS grants packet capture by the permissions on `/dev/bpf*` instead (ChmodBPF makes them `root:access_bpf 0660`, step 7 above). `vice/rawnet-bpf-permissions.patch` adds that check: when this user can open a `/dev/bpf*` node read-write, the pcap driver is enabled without root. The patched binary reports it in `x64sc -features` as `RAWNET_BPF_PERMISSIONS yes`.

```bash
./scripts/build-vice-eth.sh          # build, or do nothing when current
./scripts/build-vice-eth.sh --check  # 0 current, 1 stale or diverged, 2 not built or not patched,
                                     # 3 built and patched, not comparable
```

**It follows the mainstream release by construction.** Each run regenerates a Homebrew formula from Homebrew's `vice` formula and adds the one patch, so it is the same upstream tarball, the same Homebrew backports, configure flags and dependencies. The formula is the file `brew info --json=v2 vice` names (`ruby_source_path` in homebrew-core at `tap_git_head`), fetched from GitHub and checked against the API's `ruby_source_checksum`, because in Homebrew's default API mode homebrew/core is not tapped and `brew cat vice` fails; `brew cat vice` is used only when the fetch is not possible and homebrew/core is tapped. A checksum mismatch stops the script. Its bottle block is dropped (a from-source build never reads it, and a bottle rebuild changes nothing else). It installs keg-only as `vice-eth` from a local tap (`c64-test-harness/local`), at `/opt/homebrew/opt/vice-eth/bin/x64sc`; it never replaces or shadows `vice`, and it needs no sudo. The one flag it adds is `--disable-usbsid`: the bottle is built where libusb is absent, so its configure leaves USBSID off, but on a Mac with an unrelated libusb keg configure finds the header, Homebrew hides it from pkg-config, and the build stops. `--check` reports a build as stale when Homebrew's `vice` formula or the patch has changed since it was built, as not comparable (exit 3) when the formula cannot be fetched and verified, and as diverged when its `-features` table differs from the stock bottle's in any row but `RAWNET_BPF_PERMISSIONS`. `verify-dev-env.sh` runs `--check` and hints the rebuild, so a `brew upgrade vice` shows up on the next verify. If a future `vice` formula changes shape (its class line, `def install` or the `./configure` call), the script refuses rather than guess.

**The harness detects which build it has.** For an ethernet launch on macOS, `resolve_vice_executable()` prefers the patched build when it can run as you (it reports `RAWNET_BPF_PERMISSIONS yes` and a `/dev/bpf*` node opens read-write) and neither `$VICE_ETHERNET_BIN`, `ethernet_executable` nor a non-default `executable` says otherwise; it logs the choice once, and warns when the `vice-eth` keg's version differs from Homebrew's `vice`. Otherwise it uses the configured binary, which needs root as before. When a stock binary's launch is refused, the message names the remedy that fits: build the patched VICE (none installed), fix BPF access (installed but no node opens), or drop the setting that chose stock (installed and usable). The `vice_root` elevation gate and `probe_vice_pcap_ok()` apply the same rule.

Measured 2026-10-20 on this bench (macOS 27.0.1, VICE 3.10, ChmodBPF, user in `access_bpf`), paired and alternating, n=3 per arm, an ethernet launch on `en0` through `ViceProcess` as uid 501: the patched build survived a hard reset with RAM read-write working and a BPF attach in `netstat -B`, 3/3; stock VICE forced unelevated (`VICE_ETHERNET_ALLOW_UNELEVATED=1`) died with SIGSEGV before its monitor answered, 3/3. On `lo0` both died the same way (cause not investigated), so do not use the loopback as a stand-in interface.

The patch is not upstream. A submission is being prepared; until VICE carries it, this build is the supported way to run VICE ethernet on macOS without root.

### Caveats

- The Homebrew `vice` formula already passes `--enable-ethernet`, so `-ethernetcart` / `-ethernetioif` / `-ethernetiodriver` are available and `verify-dev-env.sh` reports the VICE section green.
- On macOS 26 (Tahoe), the VICE 3.10 bottle prints a cosmetic `Error - failed to retrieve executable path, falling back to getcwd() + argv[0]` on every launch. `-help`, `-features`, and normal emulator launches proceed past it and work correctly, including `-binarymonitor`. The one case that does *not* recover is `x64sc --version`, which exits 1 after the error because VICE's init-order bug hits a NULL `argv[0]` reference before the path is stashed. `verify-dev-env.sh` works around this by falling back to `brew list --versions vice`, the Cellar path, and finally a `-features` probe. On macOS 27, 2026-09-28, the checker again took the Homebrew fallback, so `--version` still does not report there. It is recorded, unreported upstream, in [docs/vice_upstream_bugs.md](vice_upstream_bugs.md).
- On macOS, stock VICE's `pcap` ethernet driver requires **root**, and `/dev/bpf*` permissions are irrelevant to that (the patched build above is the exception). The gate is VICE's own: `archdep_rawnet_capability()` (`src/arch/shared/archdep_rawnet_capability.c`) returns `geteuid() == 0` on macOS — the `CAP_NET_RAW` branch is Linux-only — and `rawnetarch.c` admits the pcap driver only when it holds. Unelevated, `rawnet_arch_driver` is never assigned and stays NULL, and `cs8900_activate` derefs it. (An earlier version of this note blamed a root-only macOS 26 kernel attach check inside `pcap_open_live()`; VICE never gets that far. Verified live: `/dev/bpf0` at `crw----rw-`, uid 501, driver still refused.) The observed symptom is a SIGSEGV at `rawnet_arch_pre_reset+8` inside `cs8900_activate`:

  ```
  rawnet_arch_pre_reset + 8        <- NULL deref at offset 8
    cs8900_reset
    cs8900_activate
    cs8900io_activate
    cs8900io_enable
    set_ethernetcart_enabled
    resources_read_item_from_file  (when -addconfig is used)
    resources_load
    cmdline_parse
  ```

  Earlier investigations mistook this for an upstream VICE init-order bug, because the crash looks identical to a missing-driver init race. The actual cause is the privilege check — running the same `x64sc` invocation under `sudo -n` makes everything Just Work end-to-end (pcap attaches to `feth0`, binary monitor reachable, `ETHERNETCART_ACTIVE=1` holds).

  The harness works around this automatically:

  - `ViceConfig.run_as_root: bool | None = None` auto-detects: it elevates when `ethernet=True` and the configured driver is one VICE gates behind `archdep_rawnet_capability()` (pcap — i.e. every macOS launch) and the launch would not otherwise hold that capability. For stock VICE the gate is `geteuid() == 0` plus a Linux-only `CAP_NET_RAW` branch, and `/dev/bpf*` permissions are **not** consulted; for a binary reporting `RAWNET_BPF_PERMISSIONS yes` an openable `/dev/bpf*` node also counts, so no elevation happens. Linux's `tuntap` driver is ungated, so Linux needs no elevation.
  - When elevation is needed but `sudo -n` is not authorised for the exact binary, `ViceProcess.start()` raises `ViceElevationRequiredError` **before spawning anything**. What an operator should read and paste is the exception's printed message (`str(err)`, and what the elevation gate's session-end notice shows verbatim): it renders the elevated launch with any `-addconfig` temp-rc path replaced by a placeholder — that file is a per-launch temp file `ViceProcess` deletes the moment this refusal unwinds (`stop()`'s `_cleanup_tmp_vicerc()`, called from `start()` on any failure), so the raw path is already gone by the time the message is read — and names `.sudoers_entry` as the durable fix. `.command`/`.argv` carry the exact, real argv instead, for a caller that wants to re-run the launch **programmatically**, right now: they are only valid before that cleanup runs, so treat them as immediate-use-only, not something to log or hand an operator to paste later. Unelevated, VICE would SIGSEGV in `rawnet_arch_pre_reset()` with no log output. `run_as_root=False` on a launch that needs root is refused for the same reason; `VICE_ETHERNET_ALLOW_UNELEVATED=1` opts out.
  - `ethernet=True` also requires the resolved binary to be built with raw-network support, and `resolve_vice_executable()` **probes** rather than assumes: it runs `x64sc -features` (which prints the compile-time table and exits — no emulator) and reads `HAVE_RAWNET` / `HAVE_PCAP` / `HAVE_TUNTAP`, cached per binary path+mtime+size. It raises `ViceEthernetBinaryError` if the binary lacks rawnet, or if `ethernet_driver` names a driver the build does not carry (also a NULL-driver SIGSEGV). A binary that cannot be exec'd falls back to an image scan, which sees rawnet but not which drivers, and therefore never refuses a driver.
  - **The PATH binary is the normal case, except for ethernet on macOS once the patched build exists** (above). Homebrew's 3.10 bottle reports `HAVE_RAWNET yes` / `HAVE_PCAP yes` (`HAVE_TUNTAP no`) and links libpcap; nothing about ethernet work needs a separately-built VICE on macOS. `$VICE_ETHERNET_BIN` (or `ViceConfig(ethernet_executable=...)`, whose default reads it) remains as an **override** for a bench that must point elsewhere — leave it unset by default. There is no TOML key for it; `HarnessConfig` has no `vice_ethernet_executable` field and `_from_dict` drops unknown keys silently. (Issue #144's "Homebrew has no working ethernet" line was a misreading of the unelevated crash.)
  - `ViceProcess.start()` wraps the argv with `sudo -n` when `run_as_root` resolves true; `ViceProcess.stop()` sends SIGTERM to the sudo wrapper (sudo relays it to x64sc) and escalates to `sudo -n kill -9` only if that fails; the bench sudoers has no NOPASSWD rule for `kill`, so that escalation is refused, and a root x64sc that survives is logged at WARNING with its PID. When it resolves false, `ViceProcess.pid` is x64sc directly.
  - The NOPASSWD entry (when elevation does fire) must name the **exact** x64sc path being launched. The harness resolves a bare `x64sc` through `PATH` before handing it to sudo — sudoers matches the absolute command path, so a rule can only ever name one, and Linux sudoers commonly set a `secure_path` that omits Homebrew-style prefixes (stock macOS sets none: `sudo -n -l` lists no `secure_path` Default and `sudo -n x64sc -features` exits 0 there, so an earlier claim that the bare name "fails under sudo on macOS" was wrong) — but deliberately does **not** resolve symlinks: sudoers matches the literal command path, so authorise `/opt/homebrew/bin/x64sc`, not the `/opt/homebrew/Cellar/vice/3.10/bin/x64sc` it points at. `ViceElevationRequiredError.sudoers_entry` emits exactly that form.
  - `tests/bridge_platform.py:probe_vice_pcap_ok()` applies the same elevation rule, so the probe measures the configuration the tests will run under; when elevation is unobtainable it skips with an actionable reason rather than launching a VICE that would crash. It also requires the probed VICE to hold a real `/dev/bpf*` handle: reaching the binary monitor is **not** proof of capture, because a VICE whose rawnet driver never attached still emulates the CS8900 registers and would let the ethernet suite pass vacuously (issue #144).

  The `sudo -n` wrap (stock VICE only) is **non-interactive**: it requires a passwordless sudoers entry for `/opt/homebrew/bin/x64sc` on macOS dev hosts that do not build the patched VICE. See the "Passwordless sudo for bridge lifecycle" subsection above — the same sudoers drop-in that covers the three bridge scripts now also needs an `x64sc` entry. `scripts/verify-dev-env.sh` parses the `NOPASSWD:` rules out of `sudo -n -l` (the same way `vice_elevation.parse_sudo_listing` does) and reports a `warn` row if no rule names `/opt/homebrew/bin/x64sc` exactly and no patched build exists — a blanket `(ALL) ALL` does not count, because it still prompts. (It used to probe with `sudo -n -l <cmd>`, which exits 0 for anything a `(ALL) ALL` user may run at all, so it reported `ok` on hosts where every elevated launch prompted.)

  Escape hatches still work the same way: `MACOS_PCAP_DISABLED=1` force-skips the ethernet suite without running the probe, and `MACOS_PCAP_ENABLED=1` trusts the user and skips the probe. Reproduce the working launch interactively with `scripts/probe-vice-feth.sh`. It runs the PATH x64sc under `sudo -n` by default; for the patched build pass `--no-sudo --vice-bin /opt/homebrew/opt/vice-eth/bin/x64sc` (the script, unlike the harness, does not pick the patched build by itself).

  The silent NULL driver on pcap init failure is recorded, with its reproducer, in [docs/vice_upstream_bugs.md](vice_upstream_bugs.md). It has not been reported upstream.
- **feth peers MUST NOT also be bridge members.** `scripts/setup-bridge-feth-macos.sh` creates `feth0` + `feth1`, pairs them via `ifconfig feth0 peer feth1`, AND creates `bridge10` — but it deliberately leaves `feth0`/`feth1` OUT of the bridge (zero members on `bridge10`). Rationale: the `peer` relation is already a point-to-point L2 link (TX on `feth0` = RX on `feth1` and vice versa); adding them as bridge members creates a SECOND forwarding path between the same two nodes, which empirically broke B→A reply delivery (A→B first-hops stayed fine). `bridge10` still exists so the tests' `iface_present(BRIDGE_NAME)` precondition keeps passing and the host-side `10.0.65.1` address has a stable home; if any future test needs the host to participate at L2 it can `addm` a THIRD interface (e.g. a fresh feth pair or a vlan) but not the existing peered pair. The cleanup script `cleanup-bridge-feth-macos.sh` is a peers-only reconverge too — if a previous setup run happened to add the peers as members, the setup script now calls `deletem` idempotently to restore the intended topology.
- **libpcap over BPF self-delivers broadcasts on macOS.** `libpcap` sets `BIOCSSEESENT=1` whenever `pcap_set_promisc(1)` is on, which means the sender's own pcap handle receives its own outbound broadcast frames back as inbound. VICE's `pcap` driver feeds those back into the CS8900a RX FIFO, so after a TX phase the sender's CS8900a has its own just-sent frame queued for read. Any test that TX's then later RX's on the same transport (e.g. `test_bidirectional_exchange` in `tests/test_ethernet_bridge.py`) must drain the FIFO first or it will read the stale self-frame. `_drain_cs8900a_rx` in `tests/test_ethernet_bridge.py` is the 6502 helper that handles this; the `_build_rx_code(..., expected_src_mac=...)` src-MAC filter is the defence-in-depth layer. Unicast tests (e.g. the ICMP suite which addresses frames to the peer's MAC) are not affected because `run_ping_and_wait` drains and re-polls on a mismatched frame (`build_read_and_match_echo_reply_code` returns `0x02` for anything that is not the expected echo reply) -- not because of IA filtering: `CS8900A_RXCTL_VALUE` sets PromiscuousA, so the chip accepts every unicast frame, and the old `0x00D8` had PromiscuousA set too.
- **`multiprocessing` start method differs by platform.** macOS defaults to `spawn`, Linux defaults to `fork`. `spawn` re-imports the target module in the child and pickles the `Process(target=...)` callable, so any nested closure passed as `target` blows up with `AttributeError: Can't get local object`. Worker functions must live at module scope and receive everything they need via `args=`. Both `tests/test_port_lock.py` (three module-level `_child_*` helpers) and `scripts/stress_cross_process.py` (five `_*_worker` helpers) follow this pattern.

## Bringing up a new machine

The steps above build a harness. Moving to a new Mac takes more than that: some state lives outside git, other projects depend on this checkout, and the devices are shared. This is the order used on 2026-10-19 and 10-20 (Apple Silicon, macOS 27.0.1 build 26A434, Homebrew `vice` 3.10 and `python@3.13` 3.13.16), with what each step found.

1. **Clone, don't copy.** Re-clone from GitHub, run `gh auth status`, and confirm `git log -1` matches `origin/master`.

2. **Packages and venv.** Either follow steps 2-4 above, or run the installer without the root-only and device stages:

   ```bash
   ./scripts/setup-dev-env.sh --no-bridge --no-u64
   ```

   That exact command has not been run: both recorded macOS runs added `--no-system-packages`, so the macOS stage 1 (now `brew install vice python`) is unrun. On macOS the installer now builds the venv from Homebrew's `python3`, not the first `python3` on `PATH`. Before this, it took `/usr/bin/python3` (3.9) on a fresh Mac, `pip` refused the package, and the run still ended READY with exit 0: verify fell back to an existing canonical venv. Now a failed stage makes the installer exit 1, and a venv left behind on Python < 3.10 is refused with the `rm -rf` to run rather than reused. Add the `notify` extra if you want filesystem-event wakeups in `DeviceLock`: `pip install -e '.[dev,notify]'`.

3. **Carry over the state that is not in git.** Recreate each item, or copy it across; do not assume a migration tool brought it.

   - `~/.config/c64-test-harness/devices.toml`, the device alias map ([device_locking.md § Multi-interface devices](device_locking.md)). The 2026-10 migration archived it but did not restore it. A hand rebuild left out the U64E's WiFi address, so the original was then copied back from the archive. Copy the file across; rebuilding it from memory loses addresses. Without it, a device's ethernet and WiFi addresses become separate `DeviceLock`s and `/Temp` ledgers, and two lanes can drive one device at once. List every address of each device under its `unique_id` from `GET /v1/info`, and read that ID only while holding the device's lock:

     ```toml
     [devices.abc123]   # C64U (its unique_id): ethernet, WiFi, old address
     hosts = ["192.0.2.26", "192.0.2.158", "203.0.113.158"]
     [devices.def456]   # U64E (its unique_id): ethernet, WiFi (seen 2026-10-04)
     hosts = ["192.0.2.81", "192.0.2.83"]
     ```

   - `~/.config/c64-test-harness/bench.toml` (or `$C64_BENCH_BINDINGS_FILE`), the bench scripts' per-device bindings, kept in local config rather than in the repo because the id is serial-derived. It has the same `[devices.<unique_id>]` tables but no `hosts`, and it is a separate file because the alias map refuses every key except `hosts`, in every harness version that reads it. `ram_run = true` enables `scripts/ram_run_u64.py`. `jtag_adapter_location` and `jtag_adapter_baud` bind the esp-jtag kit for `scripts/jtag_load.py`; add `jtag_scan_only = true` for a device it may only scan. `jtag_blaster_ssh` and `jtag_blaster_cable` (optionally `jtag_blaster_ssh_port`, `jtag_blaster_ssh_identity`, `jtag_blaster_env`, `jtag_blaster_jtagd_start`) bind the USB-Blaster route of `scripts/blaster_load_u64.py`, a capability separate from the esp-jtag keys: `jtag_scan_only` does not refuse it and it does not lift `jtag_scan_only`. `outlet` and `outlet_kind` bind `scripts/power_outlet.py`; its optional `product` names the board's `/v1/info` product for when it does not answer (`docs/firmware_flashing.md`; a checkout from before the key refuses the whole file). The `volatile_baseline_*` keys name the image `scripts/volatile_load.py` restores (path, SHA-256, expected hash; a `.bit` and its SHA-256 for a C64 Ultimate). The scripts still map a host to its `unique_id` through `devices.toml` (`normalize_device_host`), so a `bench.toml` table alone binds nothing: the device's addresses must be listed in the alias map too. A script refuses a device without its keys, and refuses every device when the file is missing, holds an unknown key, or holds a value of the wrong type (`scripts/_bench_bindings.py`). `jtag_load.py extract` touches no device and does not read the file.

   - The `c64-test` skill symlink: `./scripts/install-skill.sh` (idempotent).

4. **BPF access, for host-side capture.** Prefer Wireshark's ChmodBPF (`brew install --cask wireshark-chmodbpf`) to the one-shot `chmod`. It survives reboots and leaves every node `root:access_bpf 0660`. Its installer adds you to `access_bpf`; if `id -Gn` does not list it, add yourself and log in again. `verify-dev-env.sh` accepts that state: a node passes when it is other-rw, or group-rw for a group you are in. The check used to require other-rw, so it reported all 256 nodes as a gap on a machine where capture worked.

5. **Elevation for the ethernet/bridge suite: decide, don't copy.** Step 8's sudoers drop-in gives NOPASSWD root to three scripts under a user-writable path and to `/opt/homebrew/bin/x64sc`, a user-writable prefix. Each of those is a path to root. The 2026-10 migration plan deliberately did not carry it over, and planned these instead:

   - root-owned copies of the bridge scripts in `/usr/local/libexec/c64-harness/`;
   - ChmodBPF;
   - a BPF-patched VICE that runs unprivileged.

   All three are supported. Run `./scripts/build-vice-eth.sh` ([VICE ethernet without root](#vice-ethernet-without-root-the-patched-build)) and VICE ethernet needs no sudo. Install the root-owned bridge copies with digest-pinned, argument-free rules (step 8, "Bridge lifecycle") and the harness uses them in preference to the repo's. Without any rule the bridge tests skip with an `ELEVATION REQUIRED` notice, and nothing else is affected. Known gap, measured once (2026-10-20): the hardened cleanup copy installed here counted a killed but unreaped x64sc (a zombie) as a survivor and exited 1. That happens only while the launcher is alive and not reaping; the patched VICE is the launcher's direct child, where stock VICE was sudo's. Its maintainer has fixed that, and the fix applies once the copy is reinstalled with its new digest. The live cleanup test reaps the bridge VICEs itself.

6. **Mind the editable installs of other projects.** Other projects install this checkout editable into their own venvs; on 2026-10-20 the 1541ultimate lane did. Every source change, and every branch switch in the main checkout, then reaches their next run at once. Point them at a venv with harness `master` from GitHub instead where you can. Keep the main checkout on `master` while they work, and do branch work in a worktree with `PYTHONPATH=<worktree>/src`.

7. **Exercise it offline.** Run `./scripts/verify-dev-env.sh --no-u64`, then `--smoke` (one headless VICE), then the full suite with no live gates set:

   ```bash
   ~/.local/share/c64-test-harness/venv/bin/pytest -q
   ```

   On 2026-10-20 at `c89f9cf`, with no live gates, no sudoers drop-in and no bridge, this run took 8 min 40 s: 7876 passed, 242 skipped, 2 xfailed, exit 0. Thirteen of the skips were the `ELEVATION REQUIRED` ones from step 5 (`bridge_iface` 8, `vice_root` 3, `bridge_scripts` 2). `verify-dev-env.sh --smoke` launched VICE, round-tripped 8 bytes and left no `x64sc` running.

8. **Exercise it on hardware under the `DeviceLock`.** The C64U and the U64E are shared. Every live run holds the `DeviceLock`: pytest takes it per test and scripts take it through `hold_device_lock`. Take the lock and run once you hold it; other users queue behind you, and `device_lock_holder(host)` shows who holds it now. On leak-prone firmware (a C64 Ultimate 1.x, any Ultimate-line firmware below 3.15) the `/Temp` hygiene contract in `docs/u64_recovery.md` applies. Route upload-heavy runs to a device on post-safe firmware (the U64E), where an upload leaves nothing in `/Temp` to sweep.

Two macOS facts that trip scripts written on Linux: stock macOS has no `timeout` command (Homebrew coreutils adds `timeout` and `gtimeout`), and pytest here has no `--timeout` option.

## Quick check: `scripts/verify-dev-env.sh`

```bash
./scripts/verify-dev-env.sh --no-u64
```

This is a **read-only diagnostic** unless you pass `--smoke`. By default it never starts an emulator session. The only VICE binaries it runs are `x64sc --version` and `--help` (retried as `x64sc -console --help` when a display-less GTK3 build prints no options, and `-features` as a macOS fallback), plus `c1541 --version`, and on macOS `-features` of the stock and patched x64sc through `build-vice-eth.sh --check`; each prints and exits. Besides those it runs read-only queries: `brew list --versions`, `brew info --json=v2 vice` and `brew --prefix` plus one HTTPS fetch of the `vice` formula from GitHub (the `--check`), `sudo -n -l`, `ifconfig`, `git`, `python3` (the import and version checks) and, for the optional probe, `curl`. It never runs pytest, never changes network state, and never writes outside the repo apart from a temp file it removes, so without `--smoke` it is safe to run while other agents hold VICE instances open. Besides that formula fetch, the one network access is the optional Ultimate probe, a `GET /v1/version`. It runs only when `U64_HOST` or `--u64-host` is set, and `--no-u64` skips it.

The Python checks use the first interpreter found in this order: `$VIRTUAL_ENV`, then the canonical venv, then `<repo>/.venv`, then the system `python3`. Each row names the interpreter it used.

### What it checks

| Section | Checks |
|---------|--------|
| Repo | Running inside a `c64-test-harness` checkout (critical); current git branch + short SHA |
| VICE | `x64sc` on `PATH`; VICE 3.10 version (on macOS `x64sc --version` exits early, so the version comes from `brew list --versions vice`, then the Cellar path, then a `-features` probe); `-ethernetcart` / `-ethernetioif` / `-ethernetiodriver` in `--help` (the key deployability gate: distro-packaged VICE usually lacks `--enable-ethernet`); `-binarymonitor` and `-remotemonitor` in `--help`; `c1541` on `PATH` |
| Python | `python3` ≥ 3.10, `c64_test_harness` importable, `pytest` available |
| Smoke (`--smoke` only) | Launches one headless VICE through the harness launcher (`scripts/vice_smoke.py`: `ViceProcess`/`ViceConfig`, `sound=False`, `minimize=True`), writes 8 bytes at `$033C` over the binary monitor, reads them back, and stops the process it started (critical when requested). It runs with this checkout's `src/` first on `PYTHONPATH`, and the ok row names the `c64_test_harness` file that ran |
| System tools (macOS) | `ifconfig`; every existing `/dev/bpf*` node rw for this user (other-rw, or group-rw for a group you are in, as ChmodBPF sets up), naming the ones that are not; a NOPASSWD rule for each of the three `*-bridge-feth-macos.sh` scripts; the patched VICE (`build-vice-eth.sh --check`: current, stale or diverged, not built, or built and patched but not comparable); and a NOPASSWD rule for `/opt/homebrew/bin/x64sc` only when there is no patched build |
| System tools (Linux) | `ip`, `iptables`, `/dev/net/tun`, passwordless sudo (informational). The install hints for `ip`/`iptables` name the package manager found from `/etc/os-release` `ID`/`ID_LIKE`: `apt-get`, `dnf`, `pacman`, or a generic line when it is not recognised |
| Bridge networking | macOS: `bridge10`, `feth0`, `feth1`. Linux: `br-c64`, `tap-c64-0`, `tap-c64-1` |
| Ultimate 64 (optional) | HTTP GET `/v1/version`, only as described above |

On the macOS dev machine (2026-09-28, bridge not set up, `--no-u64`) it reports `Summary: 13 ok, 3 missing, 1 skipped, 4 warn` / `Overall: READY (with optional gaps)`. The 3 missing rows are `bridge10`/`feth0`/`feth1`. The 4 warns are the three bridge-script NOPASSWD rows and `/dev/bpf*`, which names `bpf4` as root-only while `bpf0-3` are `0606`: the case the old `/dev/bpf0`-only check reported ok (#502). The README shows the full output.

### CLI

```
verify-dev-env.sh [--quiet] [--json] [--no-u64] [--u64-host HOST] [--smoke]
```

- `--quiet`: suppress section headers; print only failures plus the final summary
- `--json`: emit a single JSON object (uses `python3` for clean serialization)
- `--no-u64`: skip the Ultimate 64 probe even if `U64_HOST` is set
- `--u64-host HOST`: override `$U64_HOST`
- `--smoke`: also launch one headless VICE and round-trip a RAM write/read (see the Smoke row above). This is the one option that starts an emulator, so do not pass it on a host where another lane holds VICE. It picks a free port and stops only its own process.

### Exit codes

| Code | Meaning |
|------|---------|
| `0` | READY: all critical checks passed (optional gaps like a missing bridge or U64 are allowed) |
| `1` | NOT READY: at least one critical check failed (missing/wrong VICE build, broken Python harness, etc.) |
| `2` | Script error: bad argument, or running outside a repo |

The critical checks are:

- the repo check;
- VICE presence, version, ethernet and binary monitor;
- `c1541`;
- Python ≥ 3.10;
- the `c64_test_harness` import;
- the smoke round-trip, when `--smoke` is passed.

Everything else is reported but does not fail the overall check: bridge, U64, system tools, NOPASSWD, the text monitor and `pytest`.

## Ubuntu 26.04 LTS: `scripts/setup-dev-env.sh`

> **Run on 26.04 on 2026-12-27: the installer passed, the test suite did not** (#512 stays open). A lima VM on an Apple Silicon Mac, so **arm64 only: x86_64 is not run**. Image `ubuntu-26.04-server-cloudimg-arm64` release 20260927 (Ubuntu 26.04.1, Python 3.14.4), no host mounts, no display, master at `f2d2681`.
>
> - `--dry-run`: exit 1 (NOT READY, as the machine was still empty). The real install: exit 0, all 34 apt packages, the VICE 3.10 source build, the venv on the distro `python3`, the bridge/TAP setup; verify READY (18 ok, 0 missing, 1 skipped).
> - A second run: exit 0, READY; installed packages, `/usr/local`, the venv's files, the interfaces, iptables rules and the checkout unchanged (apt did mark `git`, `curl` and `ca-certificates` as manually installed).
> - `verify-dev-env.sh` and `verify-dev-env.sh --smoke`: READY.
> - Full pytest suite: 11057 passed, 35 failed, 55 errors, 347 skipped, 2 xfailed. The count includes one module that failed to collect.
>
> What the failures are:
>
> - **`ViceConfig(ethernet=True)` does not work on Linux** (11 errors; seen on 26.04 arm64, other releases not tried). The generated vicerc activates the cartridge before it names the interface and driver; VICE then fails on its default interface, and with the default `-console` launch x64sc aborts (`Gtk-ERROR ... without a display connection`), under Xvfb too. With the activation moved last (a trial edit, not shipped) the 11 become 6 passed and 5 skipped for lack of `CAP_NET_RAW`.
> - **Test defects on Linux or Python < 3.15** (47): the process-teardown tests copy `/bin/sleep`, a multicall binary on 26.04 (43, one of which also expects the macOS `lstart:` process stamp, and some of which need `ps -ww`); two script loaders skip `sys.modules` before running a `@dataclass` (3, the collection error among them); one ethernet-binary test assumes the `pcap` default driver (1).
> - **No display** (26): the tests that read `x64sc -help`, and one vicerc test, pass under `xvfb-run`.
> - **This VM** (2): no audio device, and lima lets ordinary users bind low ports.
> - **Not reproduced** (4): Remote Menu and tape tests that passed when their modules were rerun; the host Mac was heavily loaded during the suite run.
>
> **The bridge does not survive a reboot.** After the VM was restarted, `br-c64` and both TAPs were gone and `verify-dev-env.sh` said `READY (with optional gaps)` (15 ok, 3 missing). Re-running `sudo ./scripts/setup-bridge-tap.sh`, the script's printed remedy, restored 18 ok, 0 missing.
>
> Not covered: x86_64, Ubuntu Desktop or any run with a display during install, and any Ultimate hardware.
>
> **Earlier run, 2026-09-28 on 25.10: passed** (#500), in a fresh Ubuntu 25.10 aarch64 VM (lima, cloud image `ubuntu-25.10-server-cloudimg-arm64` 20260703, no host mounts, port forwarding off). The first run at `2654952` failed: VICE's `configure` stopped on missing flex, bison, dos2unix, xa65, libevdev and libcurl headers, and after those were added the headless GTK3 `x64sc --help` printed no options, so the probe reported "built without --enable-ethernet". With both fixed, a second fresh VM ran `--dry-run`, then the real install (`SETUP_EXIT=0`, verify READY, 18 ok, 0 missing, 1 skipped), then an idempotent re-run (every stage skipped, READY), then `verify-dev-env.sh --smoke` (READY, VICE launched, 8 bytes round-tripped, no `x64sc` left running). A server image is not Ubuntu Desktop: the desktop-only parts (a display for the GTK3 window) are not covered. The macOS branch's first recorded run is under [macOS (Homebrew)](#macos-homebrew).

On a clean Ubuntu 26.04 LTS machine, one command takes you from zero to "verify-dev-env.sh says READY":

```bash
./scripts/setup-dev-env.sh
```

Always preview first with `--dry-run`. It prints every action it would take without touching the system, then runs `verify-dev-env.sh` so you can see the current state:

```bash
./scripts/setup-dev-env.sh --dry-run
```

After a successful run, the harness lives in the canonical venv at `~/.local/share/c64-test-harness/venv`. The venv avoids the PEP 668 `externally-managed-environment` error that Ubuntu 23+ raises against system Python. Activate it with:

```bash
source ~/.local/share/c64-test-harness/venv/bin/activate
```

or invoke the venv python directly:

```bash
~/.local/share/c64-test-harness/venv/bin/python -m pytest tests/
```

### Stages

The installer runs six stages. Every stage is **idempotent** (safe to re-run) and **opt-out** via `--no-*` flags.

| # | Stage | What it does | Opt-out flag |
|---|-------|--------------|--------------|
| 1 | `system packages` | `sudo apt-get install` the build toolchain, the tools VICE's `configure` demands (flex, bison, dos2unix, xa65), the VICE build deps (SDL2, GTK3, GLEW, libpcap, libevdev, libcurl, pulse/alsa, flac/vorbis/mpg123/lame) and the harness tooling (python3, pip, venv, iproute2, iptables). If a bulk install fails, retries per package to report which names drifted. Skipped, with a message, on a `--force`d distro whose package manager is not `apt-get`. | `--no-system-packages` |
| 2 | `VICE 3.10 build` | Downloads the VICE 3.10 tarball from SourceForge into `~/.cache/c64-test-harness/build/`, extracts it, and runs `./configure --enable-ethernet --disable-html-docs --enable-gtk3ui`, `make -j$(nproc)`, `sudo make install`. Skips entirely if `x64sc --version` already reports VICE 3.10 and its help lists `-ethernetcart` (falling back to `x64sc -console --help` when a GTK3 build has no display). Optional `--sha256 HEX` pin. | `--no-vice` |
| 3 | `Python harness` | Creates the venv at `~/.local/share/c64-test-harness/venv` (with `--system-site-packages`, from `python3` if it is ≥ 3.10, else the newest `python3.1x` on `PATH`) and runs `pip install -e '.[dev]'` into it, so `pytest` is there. Skipped if the venv already exists, its `c64_test_harness` import resolves to this checkout and `pytest` imports. After success, prints the `source .../activate` command to run. | `--no-harness` |
| 4 | `bridge networking` | Runs `sudo ./scripts/setup-bridge-tap.sh` to create `br-c64` + `tap-c64-0` + `tap-c64-1`. Skipped if all three interfaces already exist. | `--no-bridge` |
| 5 | `Ultimate 64 probe` | Runs only if `U64_HOST` is set in env or `--u64-host HOST` is passed. `curl`s `/v1/version` and reports reachability; never a failure. | `--no-u64` |
| 6 | `verify-dev-env.sh` | Final sanity check. The installer's exit code mirrors it: `0` READY, `1` NOT READY, `3` verify-script broken. It is also `1` when any earlier stage logged a `[fail]`, the bridge stage included, even if verify says READY: verify can fall back to another venv. | (always runs) |

### CLI

```
setup-dev-env.sh [OPTIONS]

  --dry-run             Print actions without executing; still runs verify
  --force               Skip the Ubuntu 26.04 version check (ignored on macOS)
  --no-system-packages  Skip stage 1
  --no-vice             Skip stage 2 (no-op on macOS)
  --no-harness          Skip stage 3
  --no-bridge           Skip stage 4
  --no-u64              Skip stage 5
  --u64-host HOST       Probe this U64 host (overrides $U64_HOST)
  --build-dir DIR       VICE source cache dir (default ~/.cache/c64-test-harness/build)
  --sha256 HEX          Pin the VICE tarball checksum (Linux only)
  -h, --help            Print usage
```

Exit code `2` means an installer error: a bad argument, an OS mismatch without `--force`, or running outside the repo.

### Recovery

If a stage fails, re-run the installer. Each stage is idempotent, so it skips anything already done and picks up where it left off. That re-run is the repair mode: there is no separate `--repair`. If one stage is blocking progress on an unrelated concern, skip it with the matching `--no-*` flag. For example, if the VICE build is slow and you want to iterate on the harness, pass `--no-vice`.

If `verify-dev-env.sh` reports NOT READY at the end, its own output lists exactly which checks failed plus fix hints.

## Manual setup (other Linux distros)

`scripts/setup-dev-env.sh` targets Ubuntu 26.04 LTS specifically. On another Debian-family distro, `--force` bypasses the OS check and stage 1 still runs `apt-get` (package names may drift). On a distro whose package manager is `dnf` or `pacman`, `--force` runs every stage except stage 1, which it skips with a message: install the equivalents of the stage 1 list first. Or do it all by hand:

1. **Build VICE 3.10 from source with `--enable-ethernet`.** Distro packages generally omit the flag, so `verify-dev-env.sh` flags a packaged VICE as a critical failure. Install to `/usr/local/bin`.
2. **Install the Python harness in editable mode into the canonical venv.** From the repo root:

   ```bash
   python3 -m venv --system-site-packages ~/.local/share/c64-test-harness/venv
   ~/.local/share/c64-test-harness/venv/bin/pip install -e '.[dev]'
   ```

   On Ubuntu 23+ and other PEP 668 distros the venv is mandatory, because `pip install --user` against system Python is blocked.
3. **Set up bridge networking** (only needed for the multi-VICE ethernet tests): `sudo ./scripts/setup-bridge-tap.sh`. Teardown is `sudo ./scripts/teardown-bridge-tap.sh`, and emergency cleanup is `sudo ./scripts/cleanup-bridge-networking.sh`. Linux's `tuntap` driver needs no elevated VICE.
4. **Optional Ultimate 64:** set `U64_HOST=<device>` in the environment to enable hardware-backed live tests. Suites that change device config also require `U64_ALLOW_MUTATE=1`. That variable covers device config changes only; resets, RAM writes and stream start/stop run on `U64_HOST` alone (#333). With either variable unset, a config-writing suite skips cleanly.

Re-run `./scripts/verify-dev-env.sh` after each step to confirm progress.

## Live test gates: `C64_REQUIRE_VICE` / `C64_REQUIRE_ELEVATION`

Three env vars turn a silent skip into a hard failure so a missing prerequisite on CI or a fresh bench cannot pass a mocks-only run as green:

- **`C64_REQUIRE_VICE=1`** — declares that this invocation must exercise a real `x64sc`. Any `@pytest.mark.vice_live` test that would skip for lack of an emulator fails instead, and if the whole run ends without a single live VICE test actually executing (wrong `-k`, an `--ignore`, a stray future `skipif`), the session is failed and escalated to exit status 1 at `pytest_sessionfinish`. Leave it unset for ordinary development runs — the bare skip is the default, and the reason is visible under `-rs`.
- **`C64_REQUIRE_ELEVATION=1`** — the same idea for the elevated prerequisites host-side ethernet/bridge tests need: raw-network capability for the ethernet `x64sc`: the patched build with an openable `/dev/bpf*` node, or a NOPASSWD sudoers rule for the exact `x64sc` path (`elevation("vice_root")`), NOPASSWD rules for the bridge lifecycle scripts (`elevation("bridge_scripts")`), a usable `/dev/bpf*` node (`elevation("bpf_nodes")`, macOS only), or the bridge interface(s) being present and up (`elevation("bridge_iface")`). Tests carry `@pytest.mark.elevation(kind, **kwargs)`; each kind is probed at most once per session (cached) and, unset, a missing prerequisite is a bare skip whose reason **is** the remedy (the exact `sudo`/`visudo` line, or `sudo chmod o+rw /dev/bpf*`) — no `-rs` needed to see it, because `pytest_sessionfinish` always prints an `ELEVATION REQUIRED: N test(s) skipped` section listing every distinct kind, its count, and its remedy when anything was skipped for elevation. Set the var and a missing prerequisite fails at setup instead (same remedy text), and a green exit status is escalated 0 → 1 (never masking an already-worse INTERRUPTED=2 or INTERNAL_ERROR=3). A mid-fixture refusal — `ViceProcess.start()` raising `ViceElevationRequiredError` because a preflight probe was bypassed with `MACOS_PCAP_ENABLED=1` — is converted the same way by `start_vice_or_skip()`, so it shows up in the same notice.
- **`C64_REQUIRE_DEVICE_MAP=1`** — the same for the check that every IPv4 address in this machine's device alias map is denied as a hard-coded host: a machine with no map fails instead of skipping. A map that is refused, or lists nothing, fails either way; a map that lists only hostnames skips either way, since the check has no address to deny.

The first two are defined in `tests/conftest.py`; `C64_REQUIRE_DEVICE_MAP` is read by `tests/test_u64_runner_script_gates.py`.

Run `C64_REQUIRE_VICE` and `C64_REQUIRE_ELEVATION` together for a bench that is supposed to be fully wired (e.g. before trusting a "the ethernet suite is green" claim):

```bash
C64_REQUIRE_VICE=1 C64_REQUIRE_ELEVATION=1 ~/.local/share/c64-test-harness/venv/bin/pytest tests/test_ethernet.py tests/test_bpf_attach_detection.py -rs
```

### Live tests reconcile at entry; they do not rely on the last run's teardown

**A live test resets the device to a known baseline when it starts, and then
sets only what it needs.** It does not assume the previous run cleaned up after
itself. Restore-on-exit stays as a courtesy; it is not the guarantee.

The reason is that teardown is missing exactly when you need it. On 2026-09-10 a
live run against the bench U64E was SIGKILLed about 30 s in.
`tests/test_ultimate64_transport_live.py` then put the device back at 1 MHz
only in its fixture teardown, and a SIGKILL runs none of it. The device had been
flashed to defaults minutes earlier, so the residue was unambiguous — `U64 Specific Settings / CPU Speed`
read `' 8'` against a default of `' 1'` — and nothing in the harness noticed or
told anyone ([#276](https://github.com/JC-000/c64-test-harness/issues/276); the
measurement is a per-item `current`-vs-`default` comparison over 201 items on
the U64E, 2026-09-10, and the attribution to that window is strong but
circumstantial). An 8× device does not
fail a test. It produces plausible, wrong timing numbers for every later run on
a bench several projects share. That module now reconciles at entry through its
`speed_baseline` fixture.

`finally` covers exceptions and normal exit. It does not cover SIGKILL, a host
crash, or a worker reaped by a parallel launcher — which is the shape that
occurred. Entry is the only moment at which a process is present to notice the
leftovers and fix them.

**The mechanism is `apply_factory_baseline()`
(`src/c64_test_harness/backends/ultimate64_baseline.py`), never the raw
`configs:reset_to_default` route.** The naive form of this advice is dangerous
on this bench, and `BASELINE_NEVER_TOUCH` in that module records why, one reason
per refused store:

- **`SID Sockets Configuration`** — the reset **cuts socket power**.
  `ConfigStore::reset` sets `SID Socket 1/2=Disabled` and the store's
  `effectuate_settings` writes regulator bits 0 to the PLD SIDCTRL / I2C
  (`u64_config.cc:744-800`). Measured on the U64E with two 8580s, n=3,
  2026-09-05: all six items flip (`Enabled→Disabled`, `8580→None`,
  `22 nF→470 pF`), and because every item then equals its default, "the report
  reads clean, so the socketed SIDs are POWERED OFF with nothing to say so".
  Detection never re-runs over REST — only at boot or from the on-device menu.
- **`Ethernet Settings`** — the reset **drops the DHCP lease mid-request**.
  `ConfigStore::reset` is followed by `effectuate()`, and
  `NetworkInterface::effectuate_settings` on an initialised, link-up interface
  calls `dhcp_stop()` → `dhcp_release_and_stop`
  (`lwip/src/core/ipv4/dhcp.c:1325-1390`): DHCP_RELEASE goes out and
  `netif_set_addr(netif, IP4_ADDR_ANY4, ...)` zeroes the address the REST
  request arrived on. The guard that makes this a live no-op is
  6b5ffc21 (upstream #805, merged to test-merge 2026-08-27, now on GideonZ
  master and in the public v3.15 and v3.15a release tags). Every recorded U64E
  build carries it (builds A, B and C and `bce4535e`; see "Builds named in this
  repository's measurements" in `docs/u64_recovery.md`); the C64U's
  1.1.0 does not. The bench baseline builds are build C and a build
  from upstream `test-merge` `bce4535e` (public v3.15 + #884; reported since
  2026-09-15). Builds A and B are the builds behind #231's report and its re-run.
  On 1.1.0, `dhcp_stop()` runs unconditionally. So the no-op holds for the U64E
  only, and it must never be generalised to the C64U / 1.x line. On a statically addressed device the same path takes the
  `else` branch, which is why **tests must never configure a static address**.
- **`Network Settings`** — the reset blanks the Network Password and the syslog
  server, restores the hostname to the product default, and **re-enables** every
  service: Ultimate Ident/DMA, Telnet, FTP, Web and SNTP all default to
  `1 = Enabled` (`network_config.cc:15-36`). It turns them on, not off — a
  security-shaped change on a shared bench that silently undoes a deliberate
  service-off state.
- **`WiFi settings`** — device-loss risk, not a connectivity inconvenience. The
  C64 Ultimate's **reconnection after a power cycle is known unreliable**: the owner has seen it fail to rejoin, saved a
  working configuration to flash deliberately, and confirmed the rejoin only by
  standing at the device (owner testimony, 2026-09-11). A reset would discard
  that configuration in RAM and re-effectuate the stack the device is reached
  over; if it does not come back there is no remote remedy at all, only someone at
  the device.
- **`Clock Settings`** — the RTC: the reset shows neither drift nor mismatch
  while arming the next PUT to the category to write the 2015 defaults to the
  clock chip (`rtc.cc:350-409`).

The global route touches all five, which is why it is never sent, and a glob is
the global route by another name — the firmware's per-category route is a
pattern match. `apply_factory_baseline()` resets per category over
`BASELINE_CATEGORIES`, refuses every never-touch store and every glob with
`ValueError` before a single request goes out, asserts per item that the reset
took (`U64BaselineError` if it did not), logs pre-existing drift at INFO rather
than failing on it, and accepts `exempt=[(category, item)]` for
detection-derived values inside a covered store. Exempt items are listed under
`report.detection_derived` and are never compared or PUT. Which stores a device
lists, and how many items each has (device-read on the two Ultimate-line
records and the official 1.2.1 record, source-derived only on the C64U 1.1.0 record), is recorded per
hardware type in
`BASELINE_RECORDED_CATEGORY_SETS` in the same module — cite that table by name
rather than a figure copied out of it. Hold the device's `DeviceLock`
when calling it: `create_manager(backend="u64")` runs it for you inside the lock
before the transport is handed out; a bare client only gets the #194
unlocked-client notice, which is a notice, not a refusal. On a host where
`device_lock` will not import the two cases differ, and the difference is
deliberate: `create_manager(backend="u64", baseline_on_entry=True)` — or
`U64_BASELINE_ON_ENTRY=1` — is an explicit ask and is a **hard refusal**
(`RuntimeError`, "baseline_on_entry requires DeviceLock"), while a reset merely
*inherited* from the generation default **degrades to off with a WARNING** naming
the switch rather than turning a working configuration into a crash
(`backends/unified_manager.py`: the degrade in `UnifiedManager.__init__`, the
refusal in `_build_u64_manager`; pinned by
`tests/test_entry_baseline_default_on.py`
`TestDefaultDoesNotSilentlyArmWithoutTheLock`). **You do not have to ask for it.** Since #285 the manager
resolves the reset from the device's generation at `acquire()` — on for
Ultimate-line (3.x) firmware on any hardware, on for the C64 Ultimate's 1.x
firmware (since #533), off for an unreadable generation — so a lane on either
line gets a reconciled device without passing anything, and
`U64_BASELINE_ON_ENTRY` is the override in both directions
(`U64_BASELINE_ON_ENTRY=0` is the opt-out). The gate table's entry below spells out the
precedence.

The worked fixture, and the rest of the contract, are in the `c64-test` skill:
`.claude/skills/c64-test/PATTERNS.md` § "Known state on entry — reset, then set
only what you need".

### `U64_BASELINE_LIVE` / `FLASH_BASELINE_LIVE` — the factory-default baseline (issue #227)

Two opt-in U64 suites, both also gated on `U64_HOST` and `U64_ALLOW_MUTATE=1` (they write config) and both holding the `DeviceLock` for the module:

- **`U64_BASELINE_LIVE=1`** — `tests/test_entry_baseline_live.py`: drifts `Cartridge Preference` / `REU Size`, runs `apply_factory_baseline`, and asserts every covered item on the device reads `current == default`; checks the five never-touch stores (`Ethernet Settings`, `Network Settings`, WiFi, `SID Sockets Configuration`, `Clock Settings`) are byte-identical before/after — for the SID socket store that is the proof the sockets kept their detected state and power; checks the report names the drifted item; `dry_run`; and the `create_manager(backend="u64", baseline_on_entry=True)` path. Only the two items the module itself drifts (`Cartridge Preference`, `REU Size`) are put back at module end — a PUT re-effectuates the whole store it touches, so a "restore everything" sweep would be a second side-effect; the rest of the device is left at the factory baseline. Records `apply_seconds` (one category GET + one reset PUT + one item GET per item).
- **`FLASH_BASELINE_LIVE=1`** — `tests/test_flash_baseline_live.py`: the owner's flash-vs-default procedure. Per category the device lists **except every `BASELINE_NEVER_TOUCH` store** (the reload's `at_close_config` effectuates: with flash's `Socket=Disabled` it would power the SIDs off, and for the RTC it would write 2015 to the chip; the network stores would re-effectuate the stack the device is reached over): snapshot RAM → `load_config_from_flash(category)` → assert flash `current == default` for every item with a `default` → PUT the snapshot back → verify RAM restored exactly. **Fails, does not skip,** on a flash item that differs from its default, by name — somebody saved to flash, or the firmware was flashed without the format-and-reset option. Run it after every firmware flash and whenever a lane is suspected of saving. Neither suite ever calls `save_config_to_flash`, the global `configs:reset_to_default`, `reset`, `reboot` or `poweroff`, and neither ever PUTs a never-touch store.

The unit contract lives in `tests/test_entry_baseline.py` (mocked; no hardware).

### `WAV_CAPTURES_REFRESH` — refreshing the committed audio captures

The `U64_HOST`-gated capture suites (`tests/test_chromatic_capture_live.py`, `tests/test_multi_sid_parallel_live.py`) write their `.wav` + `.json` output to a per-run `tmp_path` directory by default, so an ordinary bench run never modifies the tracked reference under `tests/wav_captures/` (issue #220: a live run used to leave ten tracked files changed with no test failing, and the reference drifted with every run). Set `WAV_CAPTURES_REFRESH=1` to write into `tests/wav_captures/<suite>/` instead — a deliberate refresh to review and commit on purpose. The path decision is `tests/wav_capture_paths.py:capture_dir()`; `tests/test_wav_capture_paths.py` pins it without hardware. Each live module's `wav_dir` fixture records the directory it used as a testsuite property and prints it, so a scratch capture can be found afterwards (`-s`, or the junit XML).

### `U64_DEVICE_LOCK_TIMEOUT` — a budget, not a gate

`U64_DEVICE_LOCK_TIMEOUT` is a budget, not a gate: unlike every variable
in the tables around it, it never decides whether a test or a request
runs, only how long a device-lock acquire may wait (issue #233). Unset,
`DeviceLock.acquire()` waits 30 s and `create_manager()` / `UnifiedManager`
wait 60 s, exactly as before. Set, it replaces both wherever the caller did
not pass `timeout=` / `lock_timeout=`; an explicit argument always wins.
It is read at call time. A malformed, non-positive or non-finite value
raises `DeviceLockTimeoutConfigError` before any device is contacted, and
an empty value means unset, with a WARNING. A live, progressing holder
still extends the deadline indefinitely, so the budget bounds waits on
wedged or dead holders. Details and the progress reporting that goes with
it: [docs/device_locking.md](device_locking.md) § "The acquire budget".

`tests/conftest.py`'s `device_lock_guard`, the autouse lock around every
live test, reads `U64_DEVICE_LOCK_TIMEOUT` through the same resolver, with
its own 300 s default when the variable is unset. Before #301 it parsed the
value itself: a malformed value silently became 300 s, and `0`, `inf` or
`nan` reached the lock as an unchecked explicit timeout. Now a bad value
fails the live test up front.

### Which test modules count as driving a device

`tests/conftest.py` isolates ordinary unit tests from the machine's device
state. It hides the device alias map (`~/.config/c64-test-harness/devices.toml`
and `C64_DEVICE_ALIASES`, #519), so a unit test that names a bench address
locks and accounts under the raw address. It also resets the process-wide
`/Temp` ledgers around every test. A module that drives the operator's device
is spared both: it sees the real map, so its lock folds into the same
`uid-<unique_id>` key as every other lane on that device, and its ledger keeps
the device's count across tests (#522).

The test is `conftest.drives_a_device_file`: every `*_live.py` module, plus
any `test_*.py` that reads `U64_HOST` without supplying its own (an
import-time read always counts). That is the
same criterion the `U64_ALLOW_MUTATE` config-write scan uses
(`test_live_mutation_gate.drives_a_named_device`). Today that means the three
`test_blind_agent_*` modules, `test_bridge_ping_tod.py` and
`test_stress_smoke.py`. So the module's content decides, not its name:

- **A new module that drives the device** needs no special name. Reading
  `U64_HOST` is enough.
- **A mocked test that must stay isolated** sets `U64_HOST` to a host
  itself (`monkeypatch.setenv("U64_HOST", "fake-host")`) and reads it only
  inside functions. An empty value or a `delenv` supplies nothing, and a
  module-level read always counts. That also keeps it out of the mutation
  scan. A `*_live.py` module is always treated as driving a device, whatever
  it sets.

`tests/test_conftest_device_module_isolation.py` runs the real conftest over
generated modules to pin both sides, and fails if the mutation scan ever
selects a module the predicate does not spare. The live **lock** guard is
narrower: it still holds the `DeviceLock` only around `*_live.py` modules.
The other device modules lock themselves (`UnifiedManager(backend="u64")`, an
in-module `DeviceLock`, or the script they run).

### Hardware and network live gates (all opt-in, skip cleanly when unset)

Most gates below also need `U64_HOST` (or the test's own host knob), and
the `DeviceLock` is taken by the test. Three need no device at all:
`RRNET_UDP_LIVE` and `READ_BYTES_STRESS` drive VICE, and
`BRIDGE_CLEANUP_LIVE` mutates host network state. Gates marked *mutate*
also need `U64_ALLOW_MUTATE=1` because they write device config and restore
it. `U64_ALLOW_MUTATE=1` covers device config changes only (owner decision
2026-09-15, [#333](https://github.com/JC-000/c64-test-harness/issues/333)).
Resets, RAM writes and stream start/stop are allowed on `U64_HOST` alone; a
module that also skips them without the gate is stricter than the contract,
not wrong. For a live test's own config writes the convention has no
exceptions: `tests/test_live_mutation_gate.py` fails, without a device, on
any live module that writes device config and never skips on
`U64_ALLOW_MUTATE`
([#268](https://github.com/JC-000/c64-test-harness/issues/268)). Two
harness-driven config writes are not the tests' and are **not** gated on it:
the manager's generation-resolved entry baseline reset
([#285](https://github.com/JC-000/c64-test-harness/pull/285)) runs on either
line (`ultimate` and `cbm`) whenever a lane acquires the device through `create_manager`, whether or not
`U64_ALLOW_MUTATE` is set — opt out with `U64_BASELINE_ON_ENTRY=0`; and the
`/Temp` hygiene pass enables FTP File Service on a leak-prone device after a
failed pass (#263, owner-approved). A live test that calls
`enable_ftp_service` itself (#546) is a config write like any other and
needs the gate: the scan's vocabulary picks it up through `set_config_item`. That
includes the `U64_HOST`-only suites outside this table:
`test_chromatic_capture_live.py` and `test_uci_tcp_echo_live.py` as a whole,
and the config-writing tests of `test_u64_audio_capture_live.py`,
`test_u64_streams_live.py` and `test_ultimate64_transport_live.py`. The scan
is module-level and covers config writes, which is the whole contract:
resets, RAM writes and stream start/stop are outside it and not scanned.

| Gate | Test | Needs | What it pins |
|---|---|---|---|
| `U64_POWER_CYCLE_LIVE=1` (the real cycle also needs *mutate*) | `tests/test_power_cycle_via_menu_live.py` | "Telnet Remote Menu" enabled; a `U64 == 2` device (others skip) | `power_cycle_via_menu` (#639): the dry run presses nothing and reads the highlight back on "Power Cycle"; the real test **restarts the device** once and sees a RAM time-zone marker undone by the reload from flash. Both passed on a C64 Ultimate on a 3.15a development build ("C64 Machine" layout, REST outage 12.0 s, n=1); On the official 1.2.1 "Power & Reset" layout the dry run passed (2027-01-02, n=1, this test at 80ceee7); a real power cycle there is untested. |
| `U64_NOTICE_LIVE=1` | `tests/test_unlocked_notice_live.py` | run with `U64_HOST` unset; `U64_NOTICE_HOST` names the device and is required (no default, #275) | unlocked-client notice 0× on a locked lane, 1× bare, thread-scoped under `run_parallel` (#206) |
| `SID_ADDRESSING_LIVE=1` (*mutate*) | `tests/test_sid_addressing_isolation_live.py` | two SIDs fitted | distinct decode with mirroring off, aliasing with it on, read-back raises on mismatch (#204) |
| `AUDIO_RATE_LIVE=1` | `tests/test_audio_rate_lock_live.py` | NTSC, ≥ 60 s capture | `U64_NTSC_AUDIO_RATE_HZ` via the 64:3 identity; drop/reorder runs discarded (#205) |
| `RRNET_LIVE=1` (*mutate*: `Cartridge Preference`) | `tests/test_run_prg_cartridge_visibility_live.py`, `tests/test_cs8900a_fifo_live.py`, `tests/test_first_exchange_live.py` | RR-Net on the expansion port, cabled to `RRNET_IFACE` (default `en4`) | runner load path deselects the cartridge (#217), FIFO facts (#219), RX-queue drain before the first exchange (#222) |
| `SOCKETDMA_LIVE=1` (*mutate* for the REU-config-writing tests; the RAM-only barrier tests skip without the gate too, stricter than the contract) | `tests/test_socketdma_barrier_live.py`, `tests/test_socketdma_live.py` | "Ultimate DMA Service" enabled | idle-reconnect and the one-retry barrier (#223); `REUWRITE` byte fidelity. |
| `U64_BASELINE_LIVE=1` (*mutate*) | `tests/test_entry_baseline_live.py` | — | reset-on-entry: drift → per-category reset → every covered item at `default`; never-touch stores untouched (#227) |
| `FLASH_BASELINE_LIVE=1` (*mutate*) | `tests/test_flash_baseline_live.py` | — | flash equals the firmware default per category (never-touch and `Network Settings` not reloaded) (#227) |
| `TEMP_GC_LIVE=1` (*mutate*) | `tests/test_temp_gc_live.py` | FTP File Service enabled | `gc_temp_folder` against a real FTP server: leak `temp####` attachments via `run_prg`, trim to the keep-count, idempotent re-run (#153). **This one leaks on purpose** — read the `/Temp` clause before running it on a leak-prone device. The whole module (two tests) also needs `U64_ALLOW_MUTATE=1` (module `pytestmark`); set only the gate and it skips |
| `REU_READBACK_LIVE=1` (*mutate*) | `tests/test_reu_size_readback_live.py` | — | `REU Size` read-back is not stale: a differing value means a write, a flash reload or a boot in between (#168). Four of its five tests need `U64_ALLOW_MUTATE=1` (the `requires_mutate` mark); the quiet-read test runs without it |
| `TURBO_CONTRACT_LIVE=1` (*mutate*) | `tests/test_turbo_contract_live.py` | — | the CPU-Speed enum is a cross-generation superset; a generation-foreign speed raises locally off the probed presets |
| `UCI_UDP_LIVE=1` (*mutate*) | `tests/test_uci_udp_send_live.py`, `tests/test_uci_udp_send_large_live.py` | UCI enabled, `reset()` + 3 s settle | one `uci_socket_write` = one datagram, no firmware coalescing; the 892-byte write ceiling. Enables `Command Interface` and puts back the value it read first (#268) |
| `RRNET_UDP_LIVE=1` | `tests/test_rrnet_udp_send_live.py` | VICE + bridge (no U64) | VICE-side RR-Net UDP TX of a 256-byte frame (the largest the pre-#404 8-bit copy loop sent; `build_tx_code` now takes even lengths up to 1514, which the simulated chip pins and U64E silicon delivered, but this test does not cover frames above 256, #304), received by a host socket |
| `U64_DESTRUCTIVE=1` | `tests/test_ultimate64_transport_live.py` | — | **the one `reset(scope='machine')` test** — a C64-level reset, ~8 s to come back; it also needs `U64_ALLOW_MUTATE=1`, for the same CPU-speed writes. The `set_speed`/`get_speed` tests and the device-touching `reset(scope='cpu'\|'drive')` tests need `U64_ALLOW_MUTATE=1` for the CPU-speed writes of `speed_baseline`, not for the reset (#268, #333); the read-only tests run on `U64_HOST` alone |
| `TAPE_LIVE=1` | `tests/test_tape_live.py` | a device that offers tape capture and the TAP player (`docs/tape.md` § "Supported products"; the fixture skips when it offers neither, and fails, naming both causes, when it has a player but offers no capture); `TAPE_LIVE_DIR`: an existing device directory below a volume (never `/Temp`, `/Flash` or a volume root; no default, unset skips) in which the module creates one subdirectory of its own, deletes exactly what it created, and touches nothing else; "Telnet Remote Menu" and "FTP File Service" enabled (no config writes, so no `U64_ALLOW_MUTATE`); resets the C64 and leaves it reset, except that nothing is reset, written or read over REST while the device reads "recording" (checked over telnet first) | tape capture of the pulse stimulus (file size, TAP header, pulse lengths) and a `LOAD` from a played `.tap` (#584). No REST memory access between a capture's start and its Finish, or while a tape plays; the capture is started and finished on one Remote Menu session (GideonZ/1541ultimate#1166). Run on an Ultimate 64 Elite, 2026-11-30, n=2 (two separate runs): 5 passed each time, about 162 s each, no skips, on a work-in-progress firmware build carrying the fix from GideonZ/1541ultimate#1167, loaded into RAM; the `TAPE_LIVE_DIR` listing was identical before and after. Run, unchanged, on a C64 Ultimate, 2026-11-30, n=2 (two separate runs, under the `DeviceLock`, on its SD volume): 5 passed each time, about 145 s each, no skips, on the head of GideonZ/1541ultimate#1167, unmodified, loaded into RAM, nothing flashed (a development build, not released C64 Ultimate firmware); the `TAPE_LIVE_DIR` listing was the same before and after. Not run on any released firmware (the C64 Ultimate's 1.1.0 included), on any firmware without #1167, or on the C64 Ultimate's USB volume. See `docs/tape.md` § "Evidence grade" |
| `READ_BYTES_STRESS=1` | `tests/test_read_bytes_stress_live.py` | VICE | the issue #88 `read_bytes` corruption reproducer; iteration counts and the wall cap are themselves env knobs |
| `INPUT_ROUTE_LIVE=1` | `tests/test_input_route_live.py` | firmware with the input route (upstream GideonZ/1541ultimate#698) on Ultimate 64-class hardware; a build without the route, or hardware without the block, skips the module with a named reason | the input route `/v1/machine:input` (#605): press / release / `release_all` for every joystick input on both ports, compared in the route's state and on CIA1; taps accepted; `fire2` / `fire3` on the POT lines; a held key in the state; tapped keys typed at the BASIC prompt. No config write, so no `U64_ALLOW_MUTATE`; it reads `Joystick Swapper` and skips the port-specific tests when it reads anything but `Normal` (a failed read does not skip). It pauses and resumes the machine around each read-back, **resets the machine** once for the keyboard test, and its teardown releases every hold (or resets, if the release is refused). The POSTs are counted as `/Temp` attachments. Run on an Ultimate 64 Elite on upstream master 9709c50b2, 2026-11-30, n=2 runs, all passed and none skipped. Also run on C64 Ultimate hardware on a 3.15a development build (2026-12-16, 41 passed, 1 skipped, PR #662) |
| `INPUT_ROUTE_LIVE=1` | `tests/test_input_tap_observer_live.py` | the input route as above | the C64-side tap observer (`input_tap_observer`, #605): 24 joystick port-2 fire taps and 24 keyboard `a` taps, widths stamped on the C64 by a CIA2 timer pair with interrupts masked. **Resets the machine** (typed `SYS`), loads the observer in `$C000-$CFFF` clear of the harness scratch, no config write. Measured on an Ultimate 64 Elite on a 3.15a development build based on upstream master, 2026-12-15 (machine read NTSC, 1022727 Hz; resolution about +-19 cycles): 2 runs of n=24 each: joystick tap width 0.14 / 7.3 / 16.6 ms and 0.89 / 6.8 / 19.9 ms (min / median / max per run; uniform in 0-20 ms by source, one tick of a 20 ms timer, so the width depends on the timer phase); keyboard tap 39.82 / 39.97 / 40.05 ms and 39.87 / 39.97 / 40.05 ms (two 20 ms ticks, by source `REST_KEYBOARD_TAP_HOLD_QUEUE_TICKS`), with 80 ms between taps when sent 100 ms apart. The live module also passed on C64 Ultimate hardware (3.15a development build, 2026-12-16, 2 tests); its widths there are not recorded. |
| `MENU_HEAP_LIVE=1` | `tests/test_menu_screen_heap_live.py` | — | `get_heap_stats` figures are ordered (`0 < min_ever_free <= free <= total`); `get_menu_screen` is `None` with the menu closed, a 40 by 25 screen with text after `menu_button()`, and `None` again once closed (#606). Bodyless requests only (GETs and the `menu_button` PUT), so no `/Temp` cost and no `U64_ALLOW_MUTATE`. Both routes are in firmware v3.15, so on such a device the menu test **presses the menu button**; it skips unless `User Interface Settings` / `Interface Type` reads `Freeze` (a bodyless GET), when a menu screen is already on show, or when the build lacks the route. Presses go through `tests/menu_button_guard.py`: one per transition, only on a reading that shows the state to change, a close confirmed by a second reading. If a press's effect is never seen, the test and the teardown fail with "State unknown: the menu may be OPEN at the device" and send nothing more (likewise when a closed menu comes back by itself; the guard's 15 s and 1 s waits are unmeasured choices), so on a device it has not run on before, make the first run with someone able to reach it. Run on an Ultimate 64 Elite on upstream master 9709c50b2, 2026-11-30, n=2 runs, all passed and none skipped (`Interface Type` `Freeze`; not the `Overlay` type, a C64 Ultimate, a released firmware build or a build without the routes) |
| `UCI_REU_FILE_LIVE=1` (*mutate*) | `tests/test_uci_reu_file_live.py` | `UCI_REU_FILE_DIR`: an existing device directory below a volume, at most 19 characters, never `/Temp`, `/Flash` or a volume root, no default; FTP File Service already enabled; `REU Preload Offset` at `0 KB` | the REU to and from a file through the UCI control target's `SAVE_REU` / `LOAD_REU` (#607): `reu_save_to_file` against the staging-window extract and two stashed patterns, `reu_load_from_file` against the extract, and status `84` with the REU disabled. Enables a 128 KB REU and the Command Interface, writes `REU Preload Image`, and writes those four items back to the device's reported defaults; creates and deletes two files of its own in the directory; resets the C64 at start and end. On leak-prone firmware its own traffic adds no `/Temp` attachment (chunked query-string PUTs, bodyless config PUTs, FTP). Run on an Ultimate 64 Elite running upstream GideonZ/1541ultimate master 9709c50b2 unmodified (it reports 3.15a), 2026-11-30, n=2 runs, 3 passed and none skipped. Not run on a C64 Ultimate, a released firmware build, or another REU size. |
| `REU_EXTRACT_AUTO_LIVE=1` (*mutate*) | `tests/test_reu_extract_auto_live.py` | `U64_ALLOW_MUTATE=1`; optional `REU_EXTRACT_AUTO_LOG` (JSON lines of timings) and `REU_EXTRACT_AUTO_ROUNDS` (default 3); FTP File Service already enabled | `extract_reu_contents(method="auto")` from `Command Interface` Disabled (#678): per size (256 KB, 512 KB, 1 MB) rounds of the file path, staging and (from 512 KB) the `C64TEST_REU_EXTRACT_STAGING` opt-out, the first two alternating in order; bytes equal, Command Interface Disabled and the `C64 and Cartridge Settings` category and the volume's top-level listing as found after every arm. Writes `RAM Expansion Unit`, `REU Size`, `Command Interface`, `REU Preload Image` (memory only; written back to the reported defaults) and resets the C64. Run on an Ultimate 64 Elite and on C64 Ultimate hardware (3.15a development builds based on upstream master), 2026-12-22, 3 passed on each. |
| `ROMSHADOW_LIVE=1` | `tests/test_run_prg_via_sys_rom_shadow_live.py` | an Ultimate 64 on `U64_HOST`; no `U64_ALLOW_MUTATE` (no config write) | a PRG body under BASIC or KERNAL ROM arrives intact in the RAM beneath it, including one that starts at `$A000` with `reset=True` (#532, #633): the PRG's own 6510 code banks the ROM out and copies the RAM to a buffer the host reads. Resets the machine and writes RAM. Run on an Ultimate 64 Elite, 3.15a development build, 2026-12-14, unpaired (PR #628): failed once at an early head (the byte at `$A000`), passed 3 of 3 at the next, and on the final head passed 3 of 3 including the leg for a body starting at `$A000` with `reset=True` |
| `TIME_ZONE_LIVE=1` (*mutate*; `TIME_ZONE_UCI_LIVE=1` adds the UCI clock read) | `tests/test_time_zone_live.py` | — | the runtime time-zone helpers (#631): sets `Network Settings` / `TimeZone` to the recommended UTC+0 zone (another value when the device is already on it), reads it back and puts the previous value back; memory-only, never saves to flash (the flash save has no live test here). The UCI test enables `Command Interface` if it was off, resets the C64, reads the clock, and puts the item back. Run with the UCI test enabled, 2026-12-14, one run each, passed 2 of 2 on an Ultimate 64 Elite and on C64 Ultimate hardware (both 3.15a development builds, one firmware generation; PR #632); the UCI clock read had timed out once on the C64 Ultimate hardware at an early head, before the test enabled the Command Interface, reset to BASIC and settled; which of the two open causes it was is not established |
| `BASELINE_TABLE_LIVE=1` (`BASELINE_TABLE_LIVE_C64U=1` as well on a device that grades as the C64 Ultimate, `cbm`) | `tests/test_entry_baseline_table_live.py` | — | read-only: the device's firmware version, category list and per-category item counts against `BASELINE_RECORDED_CATEGORY_SETS` (#342), so a firmware flash shows up as a diff. Bodyless GETs only, so no `/Temp` cost and no `U64_ALLOW_MUTATE` |
| `STORAGE_LIVE=1` | `tests/test_ultimate64_storage_live.py` | FTP File Service already enabled | the `storage_*` helpers over FTP: write, read back, overwrite and delete one file under `c64-test-harness-live/` on the first usable removable volume (never `/Temp` or `/Flash`); also `storage_mkdir` / `storage_rmdir` on a subdirectory and a hidden-entry check over raw `ftplib` (credentials from `U64_TEMP_GC_FTP_USER` / `U64_TEMP_GC_FTP_PASSWORD` when set). No config write, reset or REST body, so no `U64_ALLOW_MUTATE` and no `/Temp` cost |
| `BRIDGE_CLEANUP_LIVE=1` | `tests/test_cleanup_vice_ports_live.py` (Linux), `tests/test_cleanup_vice_ports_macos_live.py` (macOS) | bridge **down** and nobody else on the bench, elevation | the paired reference for live tests that mutate host network state. It brings the bridge up itself, and skips when the bridge interfaces already exist, any pid file under `/var/run/c64-harness` names a live process (macOS; including rigs that are not on the feth pair), a `dnsmasq` is bound to the test interfaces (Linux), or a VICE it did not start listens in the harness port ranges; it fails, leaving everything in place, if one appears mid-run (#554, `tests/bridge_cleanup_guard.py`) |

**The entry reset is not a flag you turn on: it resolves per device
generation at `acquire()`**
([#285](https://github.com/JC-000/c64-test-harness/pull/285), closing
[#266](https://github.com/JC-000/c64-test-harness/issues/266)). With nothing
set, `create_manager(backend="u64")` asks the device what it is
(`DeviceCapabilities.generation`) and the answer is
`BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION` — on for Ultimate-line (3.x) firmware and for
the C64 Ultimate's 1.x firmware, off for an unreadable generation. `U64_BASELINE_ON_ENTRY=1`/`=0` (or TOML
`[u64] baseline_on_entry`; `C64TEST_U64_BASELINE_ON_ENTRY` wins when both are
set) overrides either way, and an explicit `baseline_on_entry=` beats both. Off
means no requests at all, and the resolved value plus what decided it is logged
at INFO on every acquire.

**What the default does on a C64 Ultimate** (changed by
[#533](https://github.com/JC-000/c64-test-harness/issues/533), owner decision
2026-12-09: both lines start a test from the same state). At lock acquire the
covered categories (`BASELINE_CATEGORIES`) are reset to the firmware's
defaults in RAM, the same as on the Ultimate line; the network, WiFi, SID
socket and clock stores are never touched (`BASELINE_NEVER_TOUCH`, enforced on
every call, the default list included). Every request is bodyless, so there is
no `/Temp` cost. The one measured run made 199 requests per acquire on official 1.2.1 (2026-12-18, #533); the duration was not measured, so a suite that acquires per test pays that on every test. It was off for the C64 Ultimate from #266 until then because
the device reached the bench over WiFi. Measured once (2026-12-18, n=1, an
official 1.2.1 image loaded volatile, over WiFi, the unmodified manager path
with the switch on, [#533](https://github.com/JC-000/c64-test-harness/issues/533)):
the reset ran once, 12 items off default before and none after, and the
network, WiFi, SID socket and clock stores were byte-identical. Not measured:
the flipped default itself on a device, a wired link, official 1.1.0. A
lane that needs the previous lane's state preserved sets
`U64_BASELINE_ON_ENTRY=0`. An `unknown` generation — an unreadable or
timed-out capability probe
([#262](https://github.com/JC-000/c64-test-harness/issues/262)) — resolves
**off**: a reset must never arm on a device the harness failed to identify,
and the C64U is exactly the device a slow probe mis-grades.
`HarnessConfig.u64_baseline_on_entry` stays `None`-by-default (tri-state,
"nobody asked") so that wiring the config through does not turn an inherited
default into an explicit request.

## Making the `c64-test` Claude Code skill available globally

The harness ships a Claude Code skill at `.claude/skills/c64-test/` that teaches agents how to use the Python package (see the files next to it — `SKILL.md`, `REFERENCE.md`, `PATTERNS.md`). By default the skill is only discovered when Claude Code starts inside the harness repo. Most users work across multiple C64 projects (e.g. `c64-https`, `c64-x25519`, `c64-ChaCha20-Poly1305`) and want the skill loaded in those sessions too.

The recommended install is a **user-scope symlink** pointing at the repo's copy, so the skill stays in version control in a single place but loads globally:

```bash
./scripts/install-skill.sh
```

The script is idempotent — re-running is a no-op. It creates `~/.claude/skills/c64-test` as a symlink to `<this-repo>/.claude/skills/c64-test`. Any update committed to the repo is visible to every Claude Code session on this machine the moment you pull the change.

To check without touching anything:

```bash
./scripts/install-skill.sh --dry-run
```

To remove:

```bash
./scripts/install-skill.sh --uninstall
```

The uninstaller only removes the symlink if it points at this repo's copy — it will refuse to touch a symlink someone else installed (e.g., pointing at a fork or a different checkout), and it will never touch a real file/directory.

### Why a symlink, not a copy

- **Single source of truth.** The three skill files are long; keeping N divergent copies around the filesystem is a maintenance trap.
- **Auto-update on pull.** You don't need to re-run the installer after a PR merges — the symlink resolves to whatever is on disk now.
- **Repo-side review.** Skill changes go through the harness repo's PR flow like any code change. Irrelevant projects (e.g., X68000 sessions) just don't invoke the skill because its `description` field controls when Claude fires it.

### Alternative approaches (not recommended)

- **Per-project symlink** into each C64 project's `.claude/skills/` — works, but N symlinks to maintain and each needs `.gitignore`ing since the target path is machine-specific.
- **Committed copy per project** — three copies drift instantly; hard pass.
- **Claude Code plugin + marketplace** — the "official" distribution model, but overkill for a single-user multi-repo setup. Consider if the skill grows beyond this repo's audience.

## Review standard: adversarial review and red/green, every change

This is the working method for every change to this repository, whether
one agent or a team makes it. It is a standard, not a suggestion; a PR
that skipped a step says so in its body.

1. **Red first.** Every new or changed test is shown failing against the
   code as it was (stash the source change, run, restore, quote the failing
   line in the PR). A test whose expected value equals the system default
   passes whether or not the code ran, so it is not a test until it has
   been red.
2. **Mutation-check the green.** Break the code under test on purpose at
   least once per fix (drop the guard, return the default, swap the order)
   and record which tests fail. A mutation that survives is either an
   equivalent mutant (say so) or a missing test (write it).

   Two traps make the instrument lie while you do this (#464):

   - **Stale bytecode.** CPython trusts a cached `.pyc` while the
     source's size and whole-second mtime are unchanged. A size-preserving
     mutation (`!=` to `==`) applied and reverted within one second, the
     normal pace of a scripted loop, runs the old code. Measured
     2026-09-16 (#464) on `u64_video_capture.py`, mutating
     `if frame_num != self._cur_frame_num:` to `==`, n=1 per arm:
     2 failed / 3 passed with `__pycache__` purged, 5 passed without.
     The error goes both ways: a false SURVIVED, or a reverted mutant
     that keeps failing on a clean tree.
   - **Index pollution.** `git checkout <sha> -- <file>` also stages that
     blob, so a later `git checkout -- src/` restores the polluted index
     and quietly re-runs the old code.

   The recipe: before every mutation run, purge the bytecode
   (`find src tests scripts -name __pycache__ -type d -prune -exec rm -rf {} +`)
   and run with `PYTHONDONTWRITEBYTECODE=1`. The purge is the half that
   matters: `PYTHONDONTWRITEBYTECODE` only stops new `.pyc` files being
   written, and an existing stale one is still read. Back up with `cp`
   into a directory namespaced to your lane, and restore from that. Read
   an old version with `git show "${sha}:${path}" > "${path}"`, which
   leaves the index alone. Quote and brace it: under zsh an unbraced
   `$P:scripts/…` or `$P:tests/…` is read as a `:s` or `:t` modifier, and
   a `git show` that fails still truncates the redirect target. Never
   revert with `git checkout <sha> --`. Mutating a scratch copy made with
   `git archive` avoids the index trap; the bytecode trap still needs the
   purge there.
3. **Adversarial review before merge.** A reviewer with a standing brief
   to assume the implementer is wrong reads the diff, the issue and the
   authority (firmware source, ip65, the datasheet), runs its own red tests
   and mutations, and returns ranked findings with a verdict: MERGE,
   FIX-THEN-MERGE, or BLOCK. That brief is checked in as a Claude Code
   subagent, `.claude/agents/adversarial-reviewer.md` — invoke it by name
   (`adversarial-reviewer`) rather than re-deriving the brief per session,
   and re-invoke the same agent for the round that re-verifies the fixes.
   It has no edit tools by design: the implementer applies the fixes. The implementer answers every finding; the
   reviewer re-verifies; only MERGE merges. Findings that are nits are
   still answered, in the PR body if not in code.
4. **Measurements carry their conditions.** n, arms, interleaving, device,
   firmware, date. Pair A/B trials on the shared bench (unpaired small-n
   runs have "confirmed" three wrong causes here). A claim stated without
   its scope is the defect class this repository has spent the most time
   removing; the reviewer's brief includes hunting for it.
5. **Follow-ups are issues, not memory.** The moment a gap is found that
   the change will not close, `gh issue create` it with the evidence grade
   stated, and link it from the PR.
6. **Validation is local and complete.** There is no CI. The PR body
   quotes the full-suite figure on the final head from the canonical
   checkout (`U64_HOST` unset, no foreign VICE at start), the bridge
   suites with a working ethernet VICE (the patched build, or root for stock VICE) where networking changed, and the live counts
   from the device with the `DeviceLock` held where hardware changed.
7. **Behaviour changes go in `CHANGELOG.md`, in the PR that makes them.**
   A changed default, return value or exception, a new refusal, a removed
   or renamed public name, a changed script exit code or a changed test
   gate gets an entry under "Unreleased" in the same PR: what changed, who
   is affected, what to do. A release moves that section under the new
   tag. Downstream projects pin tags, and the changelog is what they read
   when they move one (#552).

The mechanics — worktrees with `PYTHONPATH=<worktree>/src` and an import
proof, serialised VICE runs, the `DeviceLock`, closing issues with a
comment that names the test — are in the `c64-test` skill and in the
project's local brief.

### `/Temp` hygiene on leak-prone firmware

Every review also enforces the `/Temp` hygiene contract. Firmware that
predates GideonZ/1541ultimate#686 (C64 Ultimate 1.1.0; Ultimate-line
firmware below 3.15) never collects the managed `/Temp` attachments left by body-carrying REST calls. The
attachments fill `/Temp`, and a full `/Temp` crashes the device firmware,
taking REST and the UCI bridge down together; only a physical power-cycle
at the device recovers it. The harness grades the C64 Ultimate
official 1.2.1 and later post-safe (`_CBM_WRITEMEM_FIXED_FROM`, #622; one
behavioural run, see `docs/u64_recovery.md`), so a diff on a post-safe grade
still gets the question where its hygiene comes from: the firmware's cap of
10 managed files holds only while `Temp Auto Cleanup` is on and never covers
a file written to `/Temp` by path (so keep it on: #674, closed as not planned). No count of uploads before that crash is
known, and none is kept (#256), so the harness sweeps before every upload to a
leak-prone device and refuses the upload if that sweep fails (#511). So a change that adds, moves, or widens such a call
must show where its hygiene comes from and must not be reachable in an
unbounded loop, and a hygiene pass whose failure is swallowed is a
blocker rather than a nit. Reviewers do not contact a device themselves
unless their brief says so; live checks run under the `DeviceLock`, by
whoever holds it.

The contract is in force for a device until
`DeviceCapabilities.writemem_post_safe` reports `True` for it, and that
follows the version. For the C64 Ultimate it needs a version at or above
`_CBM_WRITEMEM_FIXED_FROM` (in
`src/c64_test_harness/backends/u64_capabilities.py`), which is `(1, 2, 1)`
since #622: a firmware bump to 1.2.1 or later regrades the device, and
anything below it stays leak-prone. A release above `_CBM_LAST_KNOWN_UNFIXED`
(1.1.0) and below the constant was never measured, so it stays leak-prone and
emits a `CbmFixConstantStaleWarning` (shown in pytest's warnings summary
even on a green run; exported from the package root so suites can
escalate it with `-W error::c64_test_harness.CbmFixConstantStaleWarning`)
and a WARNING log line, once per version per process (landed in #248). Were the
constant ever `None` again, every CBM release above 1.1.0 would emit it.
The contract itself is stated in `docs/u64_recovery.md` § "Harness-side
mitigation: FTP `/Temp` GC (issue #153)" and `docs/device_locking.md` §
"Taking and releasing the lock both matter to `/Temp`".
