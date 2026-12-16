"""Shared-bench guard for the live bridge-cleanup tests (#554).

``cleanup-bridge-feth-macos.sh`` and ``cleanup-bridge-networking.sh`` are
emergency cleanups: they signal every ``x64sc`` listening in the harness
port ranges whoever started it, and remove the bridge and its two member
interfaces whoever created them (the Linux one also signals ``dnsmasq``
processes whose command line names those interfaces).  The live tests
(``test_cleanup_vice_ports_macos_live.py``, ``test_cleanup_vice_ports_live.py``)
run the setup script and then that cleanup, so on a bench shared with other
lanes they could kill another lane's VICE and pull the interfaces out from
under another rig.

This module is the gate those tests go through.  The scripts are unchanged.

* :meth:`SharedBenchGuard.setup` runs the setup script only when nobody
  else is using the resources: none of the interfaces exists, no rig process
  is alive, and nothing the cleanup could signal listens in the port ranges
  (macOS: any ``x64sc``; Linux: any listener at all).  Otherwise it raises
  :class:`SharedBenchInUse` (the test skips) and nothing was run.
* :meth:`SharedBenchGuard.cleanup` and :meth:`SharedBenchGuard.teardown`
  look again immediately before each script run and raise
  :class:`ForeignActivityError` instead of running it when a rig process or
  a listener this test did not start has appeared.  A refusal latches: no
  later script run goes through, so everything is left in place.  Neither
  runs anything when setup never started, and ``teardown`` runs nothing
  when none of the interfaces exists any more.

"Ours" is decided by listening port plus PID, never by process name: a
listener in the ranges is foreign unless this test registered it with
:meth:`SharedBenchGuard.own_listener`.  A listener whose PID can be read is
ours only by that PID; one whose PID cannot be read (Linux, a process whose
``/proc/<pid>/fd`` is closed to us) is ours only on a port this test
started a VICE on; a process whose ports cannot be read (macOS, another
user's ``x64sc``) is ours only by PID.  A probe that fails counts as a
blocker (fail closed).

The listener reading has two positive controls, because a reader that
silently returns nothing would make every foreign VICE look idle: the macOS
probe first confirms it can see a throwaway listener of this process on an
OS-assigned ephemeral port, and the cleanup re-check requires every VICE
this test registered to appear in the reading (on its port, or by PID where
ports cannot be read).  If either fails the script is not run.  With stock
VICE the bridge VICEs are root children whose ports ``lsof`` cannot read, so
there the only proof that ``lsof`` works is the self-listener check, which
shows it can read this process, not another one; the patched build, which
runs as this user, gets the cross-process proof.  The range reading has a
control of the same kind, in two parts: setup and every re-check refuse
unless the ranges read from the script cover the ranges the caller requires
(the live tests require ``HarnessConfig``'s VICE port range, where other
lanes' VICEs run), and the cleanup re-check refuses unless every port this
test started a VICE on lies inside them.  A range the script scans that is
neither of those would still be missed by a reading that is too narrow.

Residuals, which this cannot close from the test side:

* Race.  A check and the script run it guards are separate steps.  The
  window runs from shortly before the re-check (a foreign ``x64sc`` that
  has been launched but is not listening yet is invisible to it; VICE takes
  seconds to start) until the cleanup script's own scan reaches that port
  (the scan is some forty sequential ``lsof``/``ps`` calls).  A foreign
  ``x64sc`` that starts listening in the ranges inside that window is still
  signalled.  A rig that comes up in it, or that adopts the interfaces
  without leaving a pid file, still loses them.  The re-check shortens the
  window from the whole test to those few seconds; it does not remove it.
* ``/tmp/vice_eth_*.rc``.  The repo copies of both teardown scripts and of
  both cleanup scripts ``rm -f /tmp/vice_eth_*.rc`` for every owner, and no
  probe here looks at those files.  ``ViceProcess`` writes its rc file under
  ``$TMPDIR`` (``/tmp`` when unset, as on a typical Linux box), so another lane that has written one but whose
  ``x64sc`` has not read it yet loses its ethernet configuration.  On macOS
  the harness writes them under ``$TMPDIR``, and the hardened copies some
  benches install under ``/usr/local/libexec`` dropped the ``rm``.
* Linux ``hidepid``.  ``_linux_processes`` skips ``/proc`` entries it
  cannot read, so with ``hidepid`` another user's ``dnsmasq`` is invisible
  here but not to the root script.

Everything takes injectable probes (:class:`BenchProbes`), so the logic is
tested on fakes in ``test_bridge_cleanup_guard.py``.  The macOS probes were
read on one macOS host; the Linux probes are source-written and unmeasured.

Why the macOS listener probe is ``ps`` plus ``lsof -p`` and not ``netstat``:
under the Homebrew Python this suite runs on, ``netstat -anv -p tcp``
printed no rows at all (exit 0) while the same command from the login shell
listed every listener (macOS 27, measured 2026-11-28, cause not
established).  ``ps`` is not affected and reads every user's processes, so
the candidates are the processes the cleanup script itself would accept
(``ucomm`` equal to ``x64sc``, zombies excluded by ``stat``); ``lsof -p``
then reads the listening ports of those that run as this user, and one that
runs as another user (which ``lsof`` cannot read) is reported with no port.
"""
from __future__ import annotations

import os
import re
import socket
import subprocess
from dataclasses import dataclass
from typing import Callable, Iterable, Sequence

#: Where bridge rigs on a shared macOS bench leave their pid files.
RIG_PID_DIR = "/var/run/c64-harness"

MACOS_INTERFACES = ("feth0", "feth1", "bridge10")
LINUX_INTERFACES = ("tap-c64-0", "tap-c64-1", "br-c64")
#: What cleanup-bridge-networking.sh greps a dnsmasq command line for.
LINUX_DNSMASQ_NEEDLES = ("tap-c64-", "br-c64")

PortRanges = Sequence[tuple[int, int]]


class SharedBenchInUse(Exception):
    """Someone else is using the resources; setup was not run."""


class ForeignActivityError(AssertionError):
    """Foreign activity appeared after setup; the script was not run."""


@dataclass(frozen=True)
class Listener:
    """A TCP listener the cleanup script might signal.

    ``pid`` is ``None`` when the owner could not be read, ``port`` is
    ``None`` when the process's ports could not be read; never both.
    """

    port: int | None
    pid: int | None


@dataclass(frozen=True)
class BenchProbes:
    """The three readings the guard needs; each may raise."""

    #: Names of the host's network interfaces.
    interfaces: Callable[[], Iterable[str]]
    #: The TCP listeners the cleanup script might signal, any owner.
    listeners: Callable[[], Iterable[Listener]]
    #: One description per live rig process (empty when there is none).
    rig_holders: Callable[[], Iterable[str]]


# --------------------------------------------------------------------------- #
# Pure logic                                                                  #
# --------------------------------------------------------------------------- #

_RANGES_LINE = re.compile(r'^HARNESS_PORT_RANGES="([^"]*)"\s*$', re.MULTILINE)
_FOR_LINE = re.compile(r"^\s*for\s+\w+\s+in\b.*$", re.MULTILINE)
_SEQ_CALL = re.compile(r"\bseq\s+(\d+)\s+(\d+)\b")


def port_ranges_from_script(text: str) -> list[tuple[int, int]]:
    """The port ranges a cleanup script scans, read from its own source.

    Read from the copy about to be run rather than from a literal here, so
    the guard covers what that copy would signal.  Two spellings are
    understood and their union is returned: the repo scripts'
    ``HARNESS_PORT_RANGES="LO:HI,..."`` assignment, and ``seq LO HI`` calls
    on a ``for <var> in`` line (the repo scripts' fallback loop, and the
    only form in the hardened copies installed under
    ``/usr/local/libexec``).  Raises ``ValueError`` when neither is found
    or one is malformed.

    This is a reading of shell source, so it can still be too narrow for a
    copy that spells part of its port loop some other way.  The guard
    therefore checks the reading against the two ranges it knows the
    script must scan: the caller's *required_ranges* (the live tests pass
    ``HarnessConfig``'s VICE port range) at setup and at every re-check,
    and this test's own VICE ports at the cleanup re-check.  What is left:
    a range the script scans that is neither of those is still missed.
    """
    ranges: list[tuple[int, int]] = []

    def add(lo: int, hi: int, source: str) -> None:
        if not 0 < lo <= hi <= 65535:
            raise ValueError(f"port range {source!r} out of order or out of bounds")
        if (lo, hi) not in ranges:
            ranges.append((lo, hi))

    match = _RANGES_LINE.search(text)
    if match is not None:
        for chunk in match.group(1).split(","):
            lo_s, sep, hi_s = chunk.strip().partition(":")
            if not sep or not lo_s.isdigit() or not hi_s.isdigit():
                raise ValueError(f"malformed port range {chunk!r}")
            add(int(lo_s), int(hi_s), chunk)
    for line in _FOR_LINE.finditer(text):
        for seq in _SEQ_CALL.finditer(line.group(0)):
            add(int(seq.group(1)), int(seq.group(2)), seq.group(0))
    if not ranges:
        raise ValueError(
            'the script names no port ranges (no HARNESS_PORT_RANGES="..." '
            "assignment and no `for <var> in ... seq LO HI`)"
        )
    return ranges


def _in_ranges(port: int, ranges: PortRanges) -> bool:
    return any(lo <= port <= hi for lo, hi in ranges)


def uncovered_ranges(required: PortRanges, ranges: PortRanges) -> list[tuple[int, int]]:
    """The *required* ranges that *ranges* do not cover port for port."""
    return [
        (lo, hi)
        for lo, hi in required
        if not all(_in_ranges(port, ranges) for port in range(lo, hi + 1))
    ]


def foreign_listeners(
    listeners: Iterable[Listener],
    ranges: PortRanges,
    owned: Iterable[tuple[int, int]] = (),
) -> list[Listener]:
    """Listeners in *ranges* that this test did not start.

    *owned* is ``(port, pid)`` per VICE this test started.  A readable PID
    decides on its own; with no PID, only a port we started a VICE on is
    ours.  A process whose ports could not be read counts as in range.
    """
    owned = list(owned)
    owned_pids = {pid for _port, pid in owned}
    owned_ports = {port for port, _pid in owned}
    foreign: list[Listener] = []
    for entry in listeners:
        if entry.port is not None and not _in_ranges(entry.port, ranges):
            continue
        if entry.pid is not None:
            ours = entry.pid in owned_pids
        else:
            ours = entry.port in owned_ports
        if not ours:
            foreign.append(entry)
    return foreign


def unseen_owned(
    listeners: Iterable[Listener], owned: Iterable[tuple[int, int]]
) -> list[tuple[int, int]]:
    """The ``(port, pid)`` of this test's VICEs that the reading does not show.

    A VICE of ours counts as seen on its own port with its own PID, on its
    port with no PID (Linux, PID unreadable), or by PID with no port
    (macOS, a root child behind sudo).  Anything else means the reading
    cannot be trusted to show anybody else's VICE either.
    """
    seen = set()
    for entry in listeners:
        seen.add((entry.port, entry.pid))
    return [
        (port, pid)
        for port, pid in sorted(owned)
        if not {(port, pid), (port, None), (None, pid)} & seen
    ]


def pid_file_holders(
    entries: Iterable[tuple[str, str | None]], pid_alive: Callable[[int], bool]
) -> list[str]:
    """Descriptions of the pid files that name a live process.

    *entries* is ``(path, content)`` per pid file, ``content`` ``None`` when
    the file exists but could not be read.  An unreadable file, or one whose
    content is not a PID, counts as a holder: it cannot be shown to be stale.
    """
    holders: list[str] = []
    for path, content in entries:
        if content is None:
            holders.append(f"{path} exists but could not be read")
            continue
        text = content.strip()
        if not text.isdigit() or int(text) <= 0:
            holders.append(f"{path} exists but does not hold a PID ({text[:20]!r})")
            continue
        if pid_alive(int(text)):
            holders.append(f"{path} names live process {int(text)}")
    return holders


def bench_blockers(
    probes: BenchProbes,
    *,
    interfaces: Sequence[str],
    port_ranges: PortRanges,
    owned: Iterable[tuple[int, int]] = (),
    required_ranges: PortRanges = (),
    check_interfaces: bool,
    expect_owned: bool = False,
) -> list[str]:
    """Why a script must not run now; empty when nothing stands in the way.

    *check_interfaces* is true before setup (an existing interface is
    someone else's) and false afterwards (they exist because we made them).
    *expect_owned* is true when this test's VICEs are running: each must
    then appear in the listener reading, or the reading is not trusted.
    *required_ranges* are ranges the cleanup script is known to scan
    whatever its source reads as: *port_ranges* must cover them.
    """
    reasons: list[str] = []
    for lo, hi in uncovered_ranges(required_ranges, port_ranges):
        reasons.append(
            f"the port ranges read from the cleanup script ({list(port_ranges)}) "
            f"do not cover {lo}-{hi}, where other lanes' VICEs run, so that "
            "reading cannot be trusted"
        )
    if check_interfaces:
        try:
            present = set(probes.interfaces())
        except Exception as exc:  # noqa: BLE001 -- fail closed
            reasons.append(f"could not list network interfaces: {exc!r}")
        else:
            existing = [name for name in interfaces if name in present]
            if existing:
                reasons.append(
                    "interface(s) already exist: " + ", ".join(existing)
                )
    try:
        holders = list(probes.rig_holders())
    except Exception as exc:  # noqa: BLE001 -- fail closed
        reasons.append(f"could not establish whether a rig process is alive: {exc!r}")
    else:
        reasons.extend(f"rig process: {holder}" for holder in holders)
    owned = list(owned)
    if expect_owned:
        # The cleanup is expected to signal our VICEs, so their ports must
        # be in the ranges read from it; if not, that reading is wrong and
        # a foreign VICE in the real ranges would go unseen.
        for port, pid in sorted(owned):
            if not _in_ranges(port, port_ranges):
                reasons.append(
                    f"this test's own VICE port {port} is outside the port ranges "
                    f"read from the cleanup script ({list(port_ranges)}), so that "
                    "reading cannot be trusted"
                )
    try:
        reading = list(probes.listeners())
        foreign = foreign_listeners(reading, port_ranges, owned)
    except Exception as exc:  # noqa: BLE001 -- fail closed
        reasons.append(f"could not list TCP listeners: {exc!r}")
    else:
        if expect_owned:
            for port, pid in unseen_owned(reading, owned):
                reasons.append(
                    f"this test's own VICE (port {port}, PID {pid}) is missing from "
                    "the listener reading, so the reading cannot be trusted to show "
                    "anybody else's"
                )
        for entry in foreign:
            if entry.port is None:
                reasons.append(
                    f"x64sc PID {entry.pid} was not started by this test and its "
                    "ports cannot be read (another user's process)"
                )
                continue
            who = f"PID {entry.pid}" if entry.pid is not None else "an unreadable PID"
            reasons.append(
                f"port {entry.port} has a listener this test did not start ({who})"
            )
    return reasons


class SharedBenchGuard:
    """Gate every setup, cleanup and teardown script run (see module docstring)."""

    def __init__(
        self,
        probes: BenchProbes,
        *,
        interfaces: Sequence[str],
        port_ranges: PortRanges,
        required_ranges: PortRanges = (),
    ) -> None:
        self._probes = probes
        self._interfaces = tuple(interfaces)
        self._port_ranges = tuple(port_ranges)
        self._required_ranges = tuple(required_ranges)
        self._owned: set[tuple[int, int]] = set()
        self.setup_started = False
        #: The reasons of the first refusal, once one has happened.
        self.refused: list[str] | None = None

    def own_listener(self, port: int, pid: int) -> None:
        """Register a VICE this test started: its monitor port and its PID."""
        self._owned.add((port, pid))

    def setup(self, run: Callable[[], object]) -> None:
        """Run *run* (the setup script) unless someone else is on the bench."""
        reasons = bench_blockers(
            self._probes,
            interfaces=self._interfaces,
            port_ranges=self._port_ranges,
            required_ranges=self._required_ranges,
            check_interfaces=True,
        )
        if reasons:
            raise SharedBenchInUse(
                "the bench is in use, so the bridge was not set up: "
                + "; ".join(reasons)
            )
        # Set before the script runs: a setup that fails halfway has still
        # created things this test must take down.
        self.setup_started = True
        run()

    def _recheck(self, what: str, *, expect_owned: bool) -> None:
        if self.refused is None:
            reasons = bench_blockers(
                self._probes,
                interfaces=self._interfaces,
                port_ranges=self._port_ranges,
                owned=self._owned,
                required_ranges=self._required_ranges,
                check_interfaces=False,
                expect_owned=expect_owned,
            )
            if not reasons:
                return
            self.refused = reasons
        raise ForeignActivityError(
            f"{what} was NOT run and the bridge was left in place, because "
            "the bench could not be shown to be free of other users: "
            + "; ".join(self.refused)
        )

    def cleanup(self, run: Callable[[], object]) -> bool:
        """Run *run* (the cleanup script) after a re-check.

        Returns ``False`` without running anything when setup never started.
        """
        if not self.setup_started:
            return False
        # Our VICEs are running now: they must show up in the reading.
        self._recheck("the cleanup script", expect_owned=True)
        run()
        return True

    def teardown(self, run: Callable[[], object]) -> bool:
        """Run *run* (the teardown script) if this test's interfaces remain.

        Returns ``False`` without running anything when setup never started
        or none of the interfaces exists any more.
        """
        if not self.setup_started:
            return False
        if self.refused is None:
            present = set(self._probes.interfaces())
            if not any(name in present for name in self._interfaces):
                return False
        # Our VICEs were stopped by handle before this: not expected.
        self._recheck("the teardown script", expect_owned=False)
        run()
        return True


# --------------------------------------------------------------------------- #
# Parsers for the real probes                                                 #
# --------------------------------------------------------------------------- #

def parse_ps_processes(text: str) -> list[tuple[int, int, str, str]]:
    """``(pid, uid, stat, ucomm)`` rows of ``ps -axo pid=,uid=,stat=,ucomm=``."""
    rows: list[tuple[int, int, str, str]] = []
    for line in text.splitlines():
        fields = line.split(None, 3)
        if len(fields) < 4:
            continue
        rows.append((int(fields[0]), int(fields[1]), fields[2], fields[3].strip()))
    return rows


def parse_lsof_listen_ports(text: str) -> list[int]:
    """Ports from ``lsof -nP -a -p <pid> -iTCP -sTCP:LISTEN -Fn`` output."""
    ports: set[int] = set()
    for line in text.splitlines():
        if not line.startswith("n"):
            continue
        port_text = line.rpartition(":")[2]
        if not port_text.isdigit():
            raise ValueError(f"unreadable lsof name field: {line!r}")
        ports.add(int(port_text))
    return sorted(ports)


def x64sc_listeners(
    processes: Iterable[tuple[int, int, str, str]],
    *,
    my_uid: int,
    ports_of: Callable[[int], Iterable[int]],
    comm: str = "x64sc",
) -> list[Listener]:
    """What the macOS cleanup script could signal, from a process table.

    The script accepts a listener whose ``ucomm`` is *comm*, so those
    processes are the candidates; zombies (``stat`` starting ``Z``) hold no
    socket.  *ports_of* reads the listening ports of a process of this
    user; another user's process is reported with ``port=None``.
    """
    found: list[Listener] = []
    for pid, uid, stat, ucomm in processes:
        if ucomm != comm or stat.startswith("Z"):
            continue
        if uid != my_uid:
            found.append(Listener(None, pid))
            continue
        found.extend(Listener(port, pid) for port in ports_of(pid))
    return found


def parse_proc_net_tcp(text: str) -> list[int]:
    """Listening ports from Linux ``/proc/net/tcp`` or ``/proc/net/tcp6``."""
    ports: list[int] = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4 or parts[3] != "0A":  # 0A = LISTEN
            continue
        ports.append(int(parts[1].rpartition(":")[2], 16))
    return ports


def ps_stat_is_live(returncode: int, stdout: str) -> bool:
    """Whether ``ps -p <pid> -o stat=`` describes a running process.

    ``ucomm`` keeps its value on a zombie, so it cannot answer this; the
    state column can: a leading ``Z`` is dead but not yet reaped.
    """
    stat = stdout.strip()
    return returncode == 0 and bool(stat) and not stat.startswith("Z")


def dnsmasq_holders(
    processes: Iterable[tuple[int, str, str]], needles: Sequence[str]
) -> list[str]:
    """``dnsmasq`` processes whose command line contains one of *needles*.

    *processes* is ``(pid, comm, cmdline)``.  These are the processes the
    Linux cleanup script signals.
    """
    return [
        f"dnsmasq PID {pid} is bound to the test interfaces"
        for pid, comm, cmdline in processes
        if comm == "dnsmasq" and any(needle in cmdline for needle in needles)
    ]


# --------------------------------------------------------------------------- #
# Real probes (read-only)                                                     #
# --------------------------------------------------------------------------- #


def _macos_interfaces() -> list[str]:
    out = subprocess.run(
        ["ifconfig", "-l"], capture_output=True, text=True, timeout=10, check=True
    )
    return out.stdout.split()


def _lsof_listen_ports(pid: int) -> list[int]:
    out = subprocess.run(
        ["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"],
        capture_output=True, text=True, timeout=20, check=False,
    )
    # lsof exits 1 both when nothing matches and when the process is gone,
    # so an empty answer proves nothing by itself: see sees_own_listener.
    return parse_lsof_listen_ports(out.stdout)


def _ps_text() -> str:
    out = subprocess.run(
        ["ps", "-axo", "pid=,uid=,stat=,ucomm="],
        capture_output=True, text=True, timeout=20, check=True,
    )
    return out.stdout


def sees_own_listener(ports_of: Callable[[int], Iterable[int]]) -> bool:
    """Positive control: can *ports_of* see a listener this process opens?

    Opens a throwaway listener on a loopback port the OS assigns (port 0,
    so never one in the harness ranges by choice), asks *ports_of* about
    this process, and closes it.
    """
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        return server.getsockname()[1] in set(ports_of(os.getpid()))
    finally:
        server.close()


def macos_listeners(
    *,
    read_ps: Callable[[], str] = _ps_text,
    ports_of: Callable[[int], Iterable[int]] = _lsof_listen_ports,
    sees_own_listener: Callable[[Callable[[int], Iterable[int]]], bool] = sees_own_listener,
) -> list[Listener]:
    """The ``x64sc`` listeners on a macOS host; raises if a reader is blind."""
    if not sees_own_listener(ports_of):
        raise RuntimeError(
            "the port reader cannot see this process's own listener, so an "
            "empty answer about another process means nothing"
        )
    processes = parse_ps_processes(read_ps())
    if os.getpid() not in {pid for pid, _uid, _stat, _comm in processes}:
        raise RuntimeError("the process table does not list this process")
    return x64sc_listeners(processes, my_uid=os.getuid(), ports_of=ports_of)


def _macos_pid_alive(pid: int) -> bool:
    out = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat="],
        capture_output=True, text=True, timeout=10, check=False,
    )
    return ps_stat_is_live(out.returncode, out.stdout)


def _read_pid_files(directory: str) -> list[tuple[str, str | None]]:
    """``(path, content)`` per ``*.pid`` in *directory*; content ``None`` if unreadable.

    A missing directory is no pid files.  A directory that exists but
    cannot be listed raises: it cannot be shown to be empty.
    """
    try:
        names = sorted(entry.name for entry in os.scandir(directory))
    except FileNotFoundError:
        return []
    entries: list[tuple[str, str | None]] = []
    for name in names:
        if not name.endswith(".pid"):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path) as handle:
                entries.append((path, handle.read()))
        except FileNotFoundError:
            continue
        except OSError:
            entries.append((path, None))
    return entries


def macos_probes(
    *,
    pid_dir: str = RIG_PID_DIR,
    pid_alive: Callable[[int], bool] = _macos_pid_alive,
) -> BenchProbes:
    return BenchProbes(
        interfaces=_macos_interfaces,
        listeners=macos_listeners,
        rig_holders=lambda: pid_file_holders(_read_pid_files(pid_dir), pid_alive),
    )


def _read_text(path: str) -> str | None:
    try:
        with open(path) as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _pid_of_port(port: int) -> int | None:
    from c64_test_harness.backends.vice_lifecycle import ViceProcess

    # Walks /proc/*/fd, which shows only processes this user may inspect:
    # anybody else's listener comes back None, hence foreign.
    return ViceProcess.get_listener_pid(port)


def linux_listeners(
    *,
    read_tcp: Callable[[], str | None] = lambda: _read_text("/proc/net/tcp"),
    read_tcp6: Callable[[], str | None] = lambda: _read_text("/proc/net/tcp6"),
    pid_of: Callable[[int], int | None] = _pid_of_port,
) -> list[Listener]:
    """Every TCP listener on a Linux host, any owner, IPv4 and IPv6."""
    v4 = read_tcp()
    if v4 is None:
        raise RuntimeError("/proc/net/tcp is missing")
    ports = set(parse_proc_net_tcp(v4))
    v6 = read_tcp6()   # absent when IPv6 is disabled
    if v6 is not None:
        ports.update(parse_proc_net_tcp(v6))
    return [Listener(port, pid_of(port)) for port in sorted(ports)]


def _linux_processes() -> list[tuple[int, str, str]]:
    found: list[tuple[int, str, str]] = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/comm") as handle:
                comm = handle.read().strip()
            with open(f"/proc/{name}/cmdline", "rb") as handle:
                cmdline = handle.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        found.append((int(name), comm, cmdline))
    return found


def linux_probes(
    *,
    read_processes: Callable[[], Iterable[tuple[int, str, str]]] = _linux_processes,
) -> BenchProbes:
    return BenchProbes(
        interfaces=lambda: os.listdir("/sys/class/net"),
        listeners=linux_listeners,
        rig_holders=lambda: dnsmasq_holders(read_processes(), LINUX_DNSMASQ_NEEDLES),
    )
