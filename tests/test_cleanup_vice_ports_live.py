"""Live scoping test for scripts/cleanup-bridge-networking.sh.

Empirically validates that the port-range-scoped cleanup pipeline only
touches VICE processes bound to the harness port ranges
(``6511:6531,6560:6580``) and leaves an out-of-range "sentinel" VICE
alone.  This is the real-world counterpart to the mocked unit tests in
``tests/test_cleanup_vice_ports.py``.

Opt in with ``BRIDGE_CLEANUP_LIVE=1``.  Requires ``x64sc`` on PATH and
passwordless ``sudo -n`` access (the test drives the setup/teardown
bridge scripts).  The test brings the bridge up itself (via
``scripts/setup-bridge-tap.sh``) rather than relying on it being
pre-created, because the whole point is to observe a clean setup ->
cleanup -> torn-down-state cycle.

Shared bench (#554).  The cleanup script signals every ``x64sc`` listening
in the harness port ranges, signals every ``dnsmasq`` whose command line
names the test interfaces, and removes ``br-c64``/``tap-c64-0``/``tap-c64-1``
and their FORWARD rules, whoever owns them.  So every script this test runs
goes through ``bridge_cleanup_guard.SharedBenchGuard``, exactly as in the
macOS twin: setup only when none of the interfaces exists, no such
``dnsmasq`` is alive and nothing listens in the port ranges (else the test
skips, having run nothing); the cleanup under test only after a re-check
finds no such ``dnsmasq`` and no in-range listener other than the bridge
VICEs this test started, and does find those (else the test fails and
leaves everything in place); and the ``finally`` kills its own VICEs by
handle and runs the *teardown* script only if setup started and an
interface remains.  It never runs the cleanup script.

What the guard does not cover:

* Both the cleanup and the teardown script sweep ``vice_eth_*.rc`` in
  ``/tmp`` and the user temp directory for every owner (``ViceProcess``
  writes its rc file under ``$TMPDIR``).  A file that a running process
  names on its command line is kept, but another lane that has written one
  and whose ``x64sc`` has not started yet loses its ethernet configuration,
  and the guard cannot see that lane because it is not listening yet.  The teardown script otherwise
  removes the interfaces and FORWARD rules and signals no process.
* Race: a check and the script run it guards are two steps.  The window
  runs from shortly before the re-check (a foreign ``x64sc`` launched but
  not listening yet is invisible) until the script's own scan reaches that
  port; a foreign ``x64sc`` or ``dnsmasq`` that appears inside it is still
  signalled.
* With ``hidepid`` on ``/proc``, another user's ``dnsmasq`` is invisible to
  the guard but not to the root script.
* The guard's Linux probes have not been run on a Linux host yet; they are
  exercised on fakes only.
"""
from __future__ import annotations

import glob
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bridge_cleanup_guard import (
    LINUX_INTERFACES,
    BenchProbes,
    SharedBenchGuard,
    SharedBenchInUse,
    linux_probes,
    port_ranges_from_script,
)
from live_fixture_teardown import attempt_steps, raise_teardown_failures

from c64_test_harness.backends.vice_lifecycle import ViceConfig, ViceProcess
from c64_test_harness.config import HarnessConfig
from c64_test_harness.backends.vice_manager import PortAllocator


REPO_ROOT = Path(__file__).resolve().parent.parent
CLEANUP_SCRIPT = REPO_ROOT / "scripts" / "cleanup-bridge-networking.sh"
SETUP_SCRIPT = REPO_ROOT / "scripts" / "setup-bridge-tap.sh"
TEARDOWN_SCRIPT = REPO_ROOT / "scripts" / "teardown-bridge-tap.sh"


def _bench_probes() -> BenchProbes:
    """The shared-bench readings (#554); replaced by fakes offline."""
    return linux_probes()


def _required_port_ranges() -> list[tuple[int, int]]:
    """Ranges the cleanup script must be seen to scan, whatever it reads as.

    The package's VICE port range is where other lanes' VICEs run; a
    reading of the script that misses it would hide them from the guard.
    """
    cfg = HarnessConfig()
    return [(cfg.vice_port_range_start, cfg.vice_port_range_end)]


SENTINEL_PORT = 7031  # outside every harness range (6511-6531, 6560-6580)


pytestmark = [
    pytest.mark.skipif(
        sys.platform != "linux",
        reason=(
            "Uses /proc, /sys/class/net, ip link, and iptables to snapshot host "
            "network state -- Linux-only."
        ),
    ),
    pytest.mark.skipif(
        os.environ.get("BRIDGE_CLEANUP_LIVE") != "1",
        reason="live bridge cleanup test -- opt in with BRIDGE_CLEANUP_LIVE=1",
    ),
    pytest.mark.vice_live,
    # NOPASSWD sudo for setup-bridge-tap.sh / teardown-bridge-tap.sh /
    # cleanup-bridge-networking.sh -- this test drives them directly via
    # _run_sudo_script().
    pytest.mark.elevation("bridge_scripts"),
]


# ---------------------------------------------------------------------------
# Helpers (live-test-local, intentionally not in conftest)
# ---------------------------------------------------------------------------


def _run_sudo_script(script_path: Path, *, timeout: float = 30.0) -> subprocess.CompletedProcess:
    """Run a repo bash script via ``sudo -n``.  Raises on non-zero exit."""
    cmd = ["sudo", "-n", "bash", str(script_path)]
    return subprocess.run(
        cmd, check=True, capture_output=True, text=True, timeout=timeout
    )


def _pid_alive(pid: int) -> bool:
    """True iff *pid* refers to a running (non-zombie) process.

    Note: ``os.kill(pid, 0)`` alone is insufficient because it returns
    success for zombies -- and any ``ViceProcess`` we launched in this
    pytest has us as its parent, so after the cleanup script SIGKILLs
    it the kernel keeps the PID around as a zombie until we reap it.
    We must check ``/proc/<pid>/status`` for the state to distinguish
    "still running" from "dead but not reaped yet".
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("State:"):
                    state_char = line.split()[1]
                    # R, S, D, T = running/sleeping/disk-sleep/stopped
                    # Z = zombie, X = dead
                    return state_char not in ("Z", "X")
    except OSError:
        return False
    return True


def _is_x64sc(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip() == "x64sc"
    except OSError:
        return False


def _interface_exists(name: str) -> bool:
    return os.path.isdir(f"/sys/class/net/{name}")


def _read_ip_forward() -> str:
    with open("/proc/sys/net/ipv4/ip_forward") as f:
        return f.read().strip()


def _snapshot_net_state() -> dict:
    """Coarse snapshot for pre/post diff.  Only resources we control."""
    link = subprocess.run(
        ["ip", "-o", "link"], capture_output=True, text=True, check=True
    )
    interfaces = frozenset(
        line.split(":", 2)[1].strip().split("@")[0]
        for line in link.stdout.strip().splitlines()
        if ":" in line
    )
    filt = subprocess.run(
        ["sudo", "-n", "iptables", "-S"],
        capture_output=True, text=True, check=False,
    ).stdout
    nat = subprocess.run(
        ["sudo", "-n", "iptables", "-t", "nat", "-S"],
        capture_output=True, text=True, check=False,
    ).stdout
    return {
        "interfaces": interfaces,
        "iptables_filter": filt,
        "iptables_nat": nat,
        "ip_forward": _read_ip_forward(),
    }


def _best_effort_kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        pass


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


class TestBridgeCleanupScoping:
    def test_scoped_cleanup_preserves_out_of_range_vice(self):
        # Ensure the port we're about to use for the sentinel is free.
        import socket as _sock
        probe = _sock.socket()
        try:
            rc = probe.connect_ex(("127.0.0.1", SENTINEL_PORT))
        finally:
            probe.close()
        if rc == 0:
            pytest.skip(f"sentinel port {SENTINEL_PORT} already in use")

        pre_state = _snapshot_net_state()

        # The ranges the cleanup would signal in, from the script itself.
        try:
            port_ranges = port_ranges_from_script(CLEANUP_SCRIPT.read_text())
        except (OSError, ValueError) as exc:
            pytest.skip(
                f"cannot read the port ranges {CLEANUP_SCRIPT.name} scans ({exc}), "
                "so cannot tell whose VICE it would signal"
            )
        guard = SharedBenchGuard(
            _bench_probes(),
            interfaces=LINUX_INTERFACES,
            port_ranges=port_ranges,
            required_ranges=_required_port_ranges(),
        )

        sentinel_vice: ViceProcess | None = None
        sentinel_pid: int | None = None
        bridge_procs: list[ViceProcess] = []
        bridge_pids: list[int] = []
        cleanup_ran = False
        allocator: PortAllocator | None = None
        bridge_ports: list[int] = []
        teardown_failures: list[tuple[str, BaseException]] = []

        try:
            # 1. Bring the bridge up -- unless someone else is on the bench.
            try:
                guard.setup(lambda: _run_sudo_script(SETUP_SCRIPT))
            except SharedBenchInUse as busy:
                pytest.skip(str(busy))

            # 2. Sentinel VICE on an out-of-range port, no ethernet.
            sentinel_config = ViceConfig(
                port=SENTINEL_PORT,
                warp=False,
                sound=False,
                minimize=True,
            )
            sentinel_vice = ViceProcess(sentinel_config)
            sentinel_vice.start()
            time.sleep(2.0)
            sentinel_pid = sentinel_vice.pid
            assert sentinel_pid is not None, "sentinel has no pid"
            assert _pid_alive(sentinel_pid), "sentinel failed to start"
            assert _is_x64sc(sentinel_pid), (
                f"sentinel PID {sentinel_pid} comm is not x64sc"
            )

            # 3. Two bridge VICE instances on harness bridge ports
            #    (6560-6580) with RR-Net ethernet -- same pattern as the
            #    bridge_vice_pair fixture, but we skip all CS8900a/MAC
            #    init because this test is about process lifecycle, not
            #    frame exchange.
            allocator = PortAllocator(
                port_range_start=6560, port_range_end=6580
            )
            for iface_idx in (0, 1):
                port = allocator.allocate()
                res = allocator.take_socket(port)
                if res is not None:
                    res.close()
                bridge_ports.append(port)
                cfg = ViceConfig(
                    port=port,
                    warp=False,
                    sound=False,
                    minimize=True,
                    ethernet=True,
                    ethernet_mode="rrnet",
                    ethernet_interface=f"tap-c64-{iface_idx}",
                    ethernet_driver="tuntap",
                )
                p = ViceProcess(cfg)
                p.start()
                bridge_procs.append(p)
                time.sleep(2.0)
                bp = p.pid
                assert bp is not None
                bridge_pids.append(bp)
                guard.own_listener(port, bp)

            # All three should be alive before cleanup.
            for pid in [sentinel_pid, *bridge_pids]:
                assert _pid_alive(pid), f"PID {pid} not alive pre-cleanup"
                assert _is_x64sc(pid), f"PID {pid} is not x64sc pre-cleanup"

            # 4. Run the real cleanup script.  This is the core action.
            # Re-checked first: with a foreign dnsmasq or a listener we did
            # not start in the ranges, this raises and the script is not run.
            guard.cleanup(lambda: _run_sudo_script(CLEANUP_SCRIPT, timeout=60.0))
            cleanup_ran = True
            # Settle + reap.  The cleanup script SIGKILLed the bridge
            # VICEs, but since pytest is their parent, their PIDs stay
            # as zombies until we waitpid() them.  Calling Popen.poll()
            # reaps non-blocking and lets ``_pid_alive`` (which reads
            # /proc/<pid>/status) see the dead state cleanly.
            time.sleep(0.5)
            for bp in bridge_procs:
                try:
                    if bp._proc is not None:
                        bp._proc.poll()
                except Exception:
                    pass

            # 5a. Bridge VICE PIDs must be dead.
            for pid in bridge_pids:
                assert not _pid_alive(pid), (
                    f"bridge VICE PID {pid} still alive after cleanup -- "
                    "scoping or kill failed"
                )

            # 5b. Sentinel VICE PID must still be alive.  THE key proof.
            assert _pid_alive(sentinel_pid), (
                f"sentinel VICE PID {sentinel_pid} was killed by cleanup -- "
                "scoping FAILED; cleanup bled outside its intended range"
            )
            assert _is_x64sc(sentinel_pid), (
                f"sentinel PID {sentinel_pid} no longer looks like x64sc"
            )

            # 5c. Bridge network resources must be gone.
            assert not _interface_exists("br-c64"), (
                "br-c64 still exists after cleanup"
            )
            assert not _interface_exists("tap-c64-0"), (
                "tap-c64-0 still exists after cleanup"
            )
            assert not _interface_exists("tap-c64-1"), (
                "tap-c64-1 still exists after cleanup"
            )

            # 5d. ip_forward must be unchanged.
            post_ip_forward = _read_ip_forward()
            assert post_ip_forward == pre_state["ip_forward"], (
                f"ip_forward changed: was {pre_state['ip_forward']}, "
                f"now {post_ip_forward}"
            )

            # 5e. /tmp/vice_eth_*.rc must be gone.
            leftover_rc = glob.glob("/tmp/vice_eth_*.rc")
            assert not leftover_rc, f"stale vicerc files: {leftover_rc}"

        finally:
            # Kill the sentinel manually -- cleanup correctly left it
            # alive, but we don't want it lingering.
            if sentinel_pid is not None and _pid_alive(sentinel_pid):
                _best_effort_kill(sentinel_pid)
                # Reap via ViceProcess handle if we still own it.
                if sentinel_vice is not None and sentinel_vice._proc is not None:
                    try:
                        sentinel_vice._proc.wait(timeout=5)
                    except Exception:
                        pass

            # Release any bridge_procs -- processes should already be
            # dead from the cleanup, but close handles cleanly.
            for p in bridge_procs:
                try:
                    if p._proc is not None and p._proc.poll() is None:
                        p._proc.kill()
                        p._proc.wait(timeout=5)
                except Exception:
                    pass

            # Take down what this test created: the teardown script
            # (interfaces and FORWARD rules, signals no process; it also
            # sweeps vice_eth_*.rc, see the module docstring),
            # only if setup started and an interface is still there, and
            # only after the guard's re-check.  Never the cleanup script.
            teardown_failures = attempt_steps([
                (
                    "bridge teardown",
                    lambda: guard.teardown(
                        lambda: _run_sudo_script(TEARDOWN_SCRIPT, timeout=60.0)
                    ),
                ),
            ])

            # Release allocator ports (harmless if already freed).
            if allocator is not None:
                for port in bridge_ports:
                    try:
                        allocator.release(port)
                    except Exception:
                        pass

        raise_teardown_failures("bridge teardown", teardown_failures)
        assert cleanup_ran, "cleanup script never completed"

        # 6. Coarse diff: final state should match baseline.
        post_state = _snapshot_net_state()
        new_ifaces = post_state["interfaces"] - pre_state["interfaces"]
        gone_ifaces = pre_state["interfaces"] - post_state["interfaces"]
        assert not new_ifaces and not gone_ifaces, (
            f"interfaces diverged: new={new_ifaces} gone={gone_ifaces}"
        )
        assert post_state["iptables_filter"] == pre_state["iptables_filter"]
        assert post_state["iptables_nat"] == pre_state["iptables_nat"]
        assert post_state["ip_forward"] == pre_state["ip_forward"]
