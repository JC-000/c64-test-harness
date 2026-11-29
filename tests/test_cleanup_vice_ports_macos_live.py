"""Live scoping test for cleanup-bridge-feth-macos.sh.

macOS counterpart to ``tests/test_cleanup_vice_ports_live.py``.
Empirically validates that the port-range-scoped cleanup pipeline only
touches VICE processes bound to the harness port ranges
(``6511:6531,6560:6580``) and leaves an out-of-range "sentinel" VICE
alone -- the same load-bearing claim, but exercising the macOS
feth/bridge10 stack via ``ifconfig`` rather than the Linux sysfs/iproute2
stack.  The Linux variant is the authoritative reference for layout;
this file is a parallel, intentionally not a refactor.

Opt in with ``BRIDGE_CLEANUP_LIVE=1``.  Requires ``x64sc`` on PATH and
passwordless ``sudo -n`` for the setup and cleanup bridge scripts, which
the test drives: the root-owned copies in ``/usr/local/libexec/c64-harness``
when they are installed and authorised, else the canonical checkout's
(``bridge_platform.resolve_bridge_helper``, #541).  The ethernet VICE launches either as the user (the patched
build from ``scripts/build-vice-eth.sh``) or, with stock VICE, wrapped in
``sudo -n`` (``ViceConfig`` flips ``run_as_root=True``); the test resolves
the x64sc PID in both cases.

Shared bench (#554).  The cleanup script signals every ``x64sc`` listening
in the harness port ranges and removes ``feth0``/``feth1``/``bridge10``,
whoever owns them, so every script this test runs goes through
``bridge_cleanup_guard.SharedBenchGuard``:

  * setup runs only when none of the three interfaces exists, no pid file
    under ``/var/run/c64-harness`` names a live process (any ``*.pid``
    there, including a rig that is not on the feth pair), and no ``x64sc``
    listens in the port ranges or runs as another user, whose ports cannot
    be read; otherwise the test skips with the reason and has run nothing.
    The ranges are read from the cleanup script about to be run, in either
    spelling (``HARNESS_PORT_RANGES="..."`` or ``seq LO HI``), and the test
    also skips unless they cover ``HarnessConfig``'s VICE port range;
  * the cleanup under test runs only after a re-check finds no rig process
    and no such ``x64sc`` other than the bridge VICEs this test started
    (by PID), and does find those two (the positive control of the
    listener reading); otherwise the test fails and leaves everything in
    place;
  * the ``finally`` stops this test's own VICEs by handle and, only if
    setup started and one of the interfaces still exists, runs the
    *teardown* script after the same re-check.  It never runs the cleanup
    script.  The teardown script signals no process and removes the three
    interfaces; the repo copy also runs ``rm -f /tmp/vice_eth_*.rc`` for
    every owner (so does the repo cleanup), while the hardened copy under
    ``/usr/local/libexec`` does not.  The harness writes its own rc files
    under ``$TMPDIR`` on macOS, not ``/tmp``.

Residual race: a check and the script run it guards are two steps.  The
window runs from shortly before the re-check (a foreign ``x64sc`` already
launched but not listening yet is invisible to it) until the cleanup
script's own port-by-port scan reaches that port; a foreign ``x64sc`` that
starts listening in the ranges inside it is still signalled, and a rig that
comes up in it, or that adopts the feth pair without leaving a pid file,
still loses its interfaces.  Run this only when no other lane is about to
start VICE and no rig is being brought up.

With stock VICE the bridge VICEs are root children of ``sudo``; they are
registered by the resolved ``x64sc`` PID, never the wrapper's.

Probe shape vs. the Linux test:
  * /sys/class/net/<name>            -> ``ifconfig <name>`` returncode
  * /proc/<pid>/comm                 -> ``ps -p <pid> -o ucomm=``
                                        (we reuse ``_macos_comm_of``
                                         from ``scripts.cleanup_vice_ports``
                                         when importable)
  * /proc/<pid>/status zombie filter -> ``os.kill(pid, 0)`` plus a
                                        ``ViceProcess._proc.poll()``
                                        post-cleanup so the kernel
                                        reaps before we re-check
  * ip -o link                       -> ``ifconfig -l``
  * iptables snapshots               -> OMITTED (pf is not touched
                                        by the macOS scripts)
  * /proc/sys/net/ipv4/ip_forward    -> OMITTED (no sysctl is
                                        touched by the macOS scripts)
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from bridge_cleanup_guard import (
    BenchProbes,
    SharedBenchGuard,
    SharedBenchInUse,
    macos_probes,
    port_ranges_from_script,
)
from live_fixture_teardown import attempt_steps, raise_teardown_failures

from c64_test_harness.backends.vice_lifecycle import ViceConfig, ViceProcess
from c64_test_harness.config import HarnessConfig
from c64_test_harness.backends.vice_manager import PortAllocator

try:  # pragma: no cover - import shape varies with sys.path on CI
    from scripts.cleanup_vice_ports import _macos_comm_of as _imported_comm_of
except Exception:  # pragma: no cover
    _imported_comm_of = None


def _helper(name: str) -> Path:
    """The copy of bridge script *name* that sudo authorises (#541)."""
    import bridge_platform
    import conftest
    path, _ok = bridge_platform.resolve_bridge_helper(name, conftest._canonical_repo_root())
    assert path is not None, f"no copy of {name} found"
    return Path(path)

def _bench_probes() -> BenchProbes:
    """The shared-bench readings (#554); replaced by fakes offline."""
    return macos_probes()


def _required_port_ranges() -> list[tuple[int, int]]:
    """Ranges the cleanup script must be seen to scan, whatever it reads as.

    The package's VICE port range is where other lanes' VICEs run; a
    reading of the script that misses it would hide them from the guard.
    """
    cfg = HarnessConfig()
    return [(cfg.vice_port_range_start, cfg.vice_port_range_end)]


SENTINEL_PORT = 7031  # outside every harness range (6511-6531, 6560-6580)

BRIDGE_NAME = "bridge10"
FETH0 = "feth0"
FETH1 = "feth1"


pytestmark = [
    pytest.mark.skipif(
        sys.platform != "darwin",
        reason=(
            "Uses ifconfig, ifconfig -l, and ps -o ucomm= to snapshot host "
            "network/process state -- macOS-only.  The Linux counterpart "
            "lives in tests/test_cleanup_vice_ports_live.py and uses /proc, "
            "/sys/class/net, ip link, and iptables instead."
        ),
    ),
    pytest.mark.skipif(
        os.environ.get("BRIDGE_CLEANUP_LIVE") != "1",
        reason="live bridge cleanup test -- opt in with BRIDGE_CLEANUP_LIVE=1",
    ),
    pytest.mark.vice_live,
    # NOTE: we deliberately do NOT add a pcap-probe skipif here.  The
    # probe in tests/bridge_platform.py gates on a pre-existing feth
    # interface, but this test brings the bridge up itself in step 1.
    # Running the probe before setup would skip every clean-host run.
    # If pcap is genuinely broken, the test will fail loudly at the
    # bridge VICE spawn step, which is the right signal.
    #
    # NOPASSWD sudo for setup-bridge-feth-macos.sh /
    # teardown-bridge-feth-macos.sh / cleanup-bridge-feth-macos.sh (this
    # test drives them directly), and raw-network capability for x64sc
    # (the patched build, or a NOPASSWD rule for stock VICE -- see module
    # docstring).  Unlike the pcap probe above, both ARE static
    # prerequisites the bench either has or doesn't, so checking them
    # upfront costs nothing on a clean host.
    pytest.mark.elevation("bridge_scripts"),
    pytest.mark.elevation("vice_root"),
]


# ---------------------------------------------------------------------------
# Helpers (live-test-local, intentionally not in conftest)
# ---------------------------------------------------------------------------


def _run_sudo_script(script_path: Path, *, timeout: float = 30.0) -> subprocess.CompletedProcess:
    """Run a bridge script via ``sudo -n``.  Raises, with its output, on non-zero exit.

    Invokes the script directly (relying on its shebang) rather than
    wrapping it in ``bash``.  NOPASSWD sudoers entries are typically
    scoped to the exact program path, so ``sudo -n /path/script.sh``
    matches but ``sudo -n bash /path/script.sh`` does not -- the latter
    asks sudo to run ``bash``, which is a different program.
    """
    cmd = ["sudo", "-n", str(script_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        # The script's own report says which step failed.
        raise AssertionError(
            f"{' '.join(cmd)} exited {proc.returncode}\n"
            f"--- stdout\n{proc.stdout}--- stderr\n{proc.stderr}"
        )
    return proc


def _macos_comm_of(pid: int) -> str | None:
    """Short comm name of *pid* via ``ps -p <pid> -o ucomm=``.

    Prefers the helper exported by ``scripts/cleanup_vice_ports.py``
    (so test and production agree on parsing rules); falls back to an
    inline subprocess call if that import was unavailable at module
    load time (e.g. ``scripts`` not on ``sys.path``).
    """
    if _imported_comm_of is not None:
        try:
            return _imported_comm_of(pid)
        except Exception:
            pass
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "ucomm="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    name = out.stdout.strip()
    return name or None


def _pid_alive(pid: int) -> bool:
    """True iff *pid* refers to a running (non-zombie) process.

    Zombie handling: any ``ViceProcess`` we launched in this pytest has
    pytest as its parent, so after the cleanup script SIGKILLs it the
    kernel keeps the PID around as a zombie until we ``waitpid()`` it.
    macOS has no ``/proc/<pid>/status``; we use ``ps -p <pid> -o stat=``
    instead -- BSD-style ps reports the process state as e.g. ``S+``,
    ``R+``, or (for zombies) ``Z+``.  A leading ``Z`` means dead-but-
    not-reaped, which we treat as not alive.

    Note: ``ps -o ucomm=`` is NOT a zombie indicator on macOS -- the
    accounting name is preserved through the zombie state, so an
    earlier version of this helper that used ``comm == ''`` as a
    zombie signal silently reported zombies as alive.  ``stat=`` is
    the right field.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Different uid (e.g. we sudo'd VICE) -- the kernel still
        # answered, so the pid exists.  Fall through to the stat
        # check, which can read other-uid processes' state.
        pass
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        # Couldn't ask -- the kernel said the pid exists; trust that.
        return True
    if out.returncode != 0:
        # ps refused to report on this pid -- it's gone.
        return False
    stat = out.stdout.strip()
    if not stat:
        return False
    return stat[0] != "Z"


def _is_x64sc(pid: int) -> bool:
    return _macos_comm_of(pid) == "x64sc"


def _interface_exists(name: str) -> bool:
    return (
        subprocess.run(
            ["ifconfig", name],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _snapshot_net_state() -> dict:
    """Coarse snapshot for pre/post diff.  Only resources we control.

    We deliberately do NOT snapshot pf (the macOS cleanup script does
    not touch pf) or any sysctl (likewise untouched).  Capturing them
    just adds noise that varies with unrelated host activity.
    """
    out = subprocess.run(
        ["ifconfig", "-l"], capture_output=True, text=True, check=True
    )
    interfaces = frozenset(out.stdout.split())
    return {"interfaces": interfaces}


def _best_effort_kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        pass


def _resolve_x64sc_child(
    parent_pid: int, *, attempts: int = 6, delay: float = 0.5
) -> int | None:
    """Find an ``x64sc`` descendant of *parent_pid*.

    When ``ViceConfig.ethernet=True`` on macOS, ``ViceProcess`` flips
    ``run_as_root=True`` and wraps the launch in ``sudo -n``, so the
    Popen we record is the **sudo wrapper**.  Its ``pid`` returns
    ``"sudo"`` from ``ps -o ucomm=`` and would fail an ``_is_x64sc``
    sanity check.  Walk ``pgrep -P`` to find the x64sc child; sudo
    fork+execs the target so it should be a direct child, but we
    retry briefly to absorb spawn races (the caller already sleeps
    before calling us, but pgrep can still miss the child by a hair).
    """
    for _ in range(attempts):
        try:
            out = subprocess.run(
                ["pgrep", "-P", str(parent_pid), "x64sc"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        for line in out.stdout.splitlines():
            line = line.strip()
            if line.isdigit():
                return int(line)
        time.sleep(delay)
    return None


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


class TestBridgeCleanupScopingMacos:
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

        setup_script = _helper("setup-bridge-feth-macos.sh")
        cleanup_script = _helper("cleanup-bridge-feth-macos.sh")
        teardown_script = _helper("teardown-bridge-feth-macos.sh")

        # The ranges the cleanup would signal in, from the copy we would run.
        try:
            port_ranges = port_ranges_from_script(cleanup_script.read_text())
        except (OSError, ValueError) as exc:
            pytest.skip(
                f"cannot read the port ranges {cleanup_script} scans ({exc}), so "
                "cannot tell whose VICE it would signal"
            )
        guard = SharedBenchGuard(
            _bench_probes(),
            interfaces=(FETH0, FETH1, BRIDGE_NAME),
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
                guard.setup(lambda: _run_sudo_script(setup_script))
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
            #    (6560-6580) attached to the feth pair via VICE's
            #    pcap driver.  With stock VICE, ViceConfig auto-elevates
            #    this launch on macOS (run_as_root=True when
            #    ethernet=True), so the spawn goes through ``sudo -n``
            #    and ``ViceProcess.pid`` is the sudo wrapper: we resolve
            #    and record the actual ``x64sc`` child PID so the
            #    pre/post-cleanup ``_is_x64sc`` and ``_pid_alive``
            #    checks evaluate against the real VICE process.  The
            #    patched build runs as the user, unwrapped, and
            #    ``ViceProcess.pid`` is x64sc itself.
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
                    ethernet_interface=f"feth{iface_idx}",
                    ethernet_driver="pcap",
                )
                p = ViceProcess(cfg)
                p.start()
                bridge_procs.append(p)
                time.sleep(2.0)
                launched_pid = p.pid
                assert launched_pid is not None
                if p.is_sudo_child:
                    x64sc_pid = _resolve_x64sc_child(launched_pid)
                    assert x64sc_pid is not None, (
                        f"could not resolve x64sc child of sudo wrapper "
                        f"PID {launched_pid} (port {port})"
                    )
                else:
                    x64sc_pid = launched_pid
                    assert _is_x64sc(x64sc_pid), (
                        f"unwrapped launch PID {x64sc_pid} is not x64sc (port {port})"
                    )
                bridge_pids.append(x64sc_pid)
                guard.own_listener(port, x64sc_pid)

            # All three should be alive before cleanup.
            for pid in [sentinel_pid, *bridge_pids]:
                assert _pid_alive(pid), f"PID {pid} not alive pre-cleanup"
                assert _is_x64sc(pid), f"PID {pid} is not x64sc pre-cleanup"

            # 4. Run the real cleanup script.  This is the core action.
            rc_paths = [p._tmp_vicerc for p in bridge_procs]
            assert all(rc and os.path.exists(rc) for rc in rc_paths), rc_paths
            # Reap the bridge VICEs the moment the cleanup kills them, as
            # launchd does for the crashed run the cleanup exists for.  The
            # patched build is pytest's own child (stock VICE was sudo's), so
            # unreaped it would linger as a zombie that the helper's survivor
            # check may count as alive.  Never the sentinel: its survival is
            # the assertion.
            reapers = [
                threading.Thread(target=p._proc.wait, kwargs={"timeout": 60}, daemon=True)
                for p in bridge_procs
                if p._proc is not None
            ]

            def _run_cleanup() -> None:
                for t in reapers:
                    t.start()
                _run_sudo_script(cleanup_script, timeout=60.0)

            # Re-checked first: with a rig process or a listener we did not
            # start in the ranges, this raises and the script is not run.
            guard.cleanup(_run_cleanup)
            cleanup_ran = True
            for t in reapers:
                t.join(timeout=10)
            # Settle + reap.  The cleanup script SIGKILLed the bridge
            # VICEs, but since pytest is their parent, their PIDs stay
            # as zombies until we waitpid() them.  Calling Popen.poll()
            # reaps non-blocking; combined with the ``ps -o ucomm=``
            # empty-comm fallback in ``_pid_alive`` this gives a clean
            # dead-vs-alive signal on macOS.
            time.sleep(0.5)
            for bp_proc in bridge_procs:
                try:
                    if bp_proc._proc is not None:
                        bp_proc._proc.poll()
                except Exception:
                    pass
            # Reap the sentinel too: if it was killed by an in-range
            # mis-scoping (the failure mode this test is designed to
            # catch), it's now a zombie under pytest's parentage and
            # ``_pid_alive``'s ``os.kill(pid, 0)`` would still succeed.
            # Polling forces a non-blocking ``waitpid`` so the next
            # liveness check sees ``ProcessLookupError`` cleanly.
            try:
                if sentinel_vice is not None and sentinel_vice._proc is not None:
                    sentinel_vice._proc.poll()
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

            # 5c. Bridge network resources must be gone.  Only check the
            #     three interfaces the macOS scripts own; bridge0/en0/etc.
            #     are system interfaces and out of scope.
            assert not _interface_exists(BRIDGE_NAME), (
                f"{BRIDGE_NAME} still exists after cleanup"
            )
            assert not _interface_exists(FETH0), (
                f"{FETH0} still exists after cleanup"
            )
            assert not _interface_exists(FETH1), (
                f"{FETH1} still exists after cleanup"
            )

            # 5d. The harness removes its own vicerc files.  The root
            #     helpers no longer touch /tmp (and ViceProcess writes them
            #     under $TMPDIR, which on macOS is not /tmp): stop() on a
            #     process the cleanup killed must still delete its file.
            for p in bridge_procs:
                p.stop()
            leftover_rc = [rc for rc in rc_paths if os.path.exists(rc)]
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
            # dead from the cleanup; stop() also deletes their vicerc
            # files (a no-op for any 5d already stopped).
            for p in bridge_procs:
                try:
                    p.stop()
                except Exception:
                    pass

            # Take down what this test created: the teardown script (signals
            # no process; see the module docstring for what the repo copy
            # also deletes), only if setup started and an interface is still
            # there, and only after the guard's re-check.  Never the cleanup
            # script.
            teardown_failures = attempt_steps([
                (
                    "bridge teardown",
                    lambda: guard.teardown(
                        lambda: _run_sudo_script(teardown_script, timeout=60.0)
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
