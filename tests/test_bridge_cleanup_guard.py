"""The shared-bench guard of the live bridge-cleanup tests, on fakes (#554).

Two layers, neither of which touches the host: no script is run, no process
is started or signalled, no interface is read.

* ``bridge_cleanup_guard`` itself: the precondition and re-check logic, the
  ownership rule, and the parsers behind the real probes.
* The two live test bodies (``test_cleanup_vice_ports_macos_live.py`` and
  ``test_cleanup_vice_ports_live.py``), each executed in a private copy of
  its module against a fake bench: a recording ``_run_sudo_script``, fake
  VICE processes, and probes that read the fake.  This is what shows that
  the tests are wired to the guard -- which script runs, and when none does.
"""
from __future__ import annotations

import importlib.util
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import bridge_cleanup_guard as guard_mod
from bridge_cleanup_guard import (
    BenchProbes,
    ForeignActivityError,
    Listener,
    SharedBenchGuard,
    SharedBenchInUse,
    bench_blockers,
    dnsmasq_holders,
    foreign_listeners,
    parse_lsof_listen_ports,
    parse_proc_net_tcp,
    parse_ps_processes,
    pid_file_holders,
    port_ranges_from_script,
    ps_stat_is_live,
    x64sc_listeners,
)

TESTS_DIR = Path(__file__).parent
REPO_ROOT = TESTS_DIR.parent
RANGES = [(6511, 6531), (6560, 6580)]
IFACES = ("feth0", "feth1", "bridge10")


# --------------------------------------------------------------------------- #
# Guard logic                                                                 #
# --------------------------------------------------------------------------- #


class Bench:
    """A fake bench the probes read."""

    def __init__(self):
        self.interfaces: set[str] = {"lo0", "en0"}
        self.listeners: list[Listener] = []
        self.holders: list[str] = []
        self.fail: set[str] = set()

    def probes(self) -> BenchProbes:
        def reading(name, value):
            def probe():
                if name in self.fail:
                    raise OSError(f"{name} probe broke")
                return list(value())
            return probe

        return BenchProbes(
            interfaces=reading("interfaces", lambda: self.interfaces),
            listeners=reading("listeners", lambda: self.listeners),
            rig_holders=reading("rig_holders", lambda: self.holders),
        )


def _guard(bench: Bench) -> SharedBenchGuard:
    return SharedBenchGuard(bench.probes(), interfaces=IFACES, port_ranges=RANGES)


def _recorder():
    calls: list[str] = []
    return calls, (lambda name: (lambda: calls.append(name)))


def test_setup_runs_on_a_free_bench():
    bench = Bench()
    # Out-of-range listeners and unrelated interfaces are nobody's business.
    bench.listeners = [Listener(22, 1), Listener(6510, 50), Listener(6532, None), Listener(7031, 9)]
    calls, run = _recorder()
    g = _guard(bench)
    g.setup(run("setup"))
    assert calls == ["setup"] and g.setup_started


@pytest.mark.parametrize("iface", IFACES)
def test_setup_refused_when_an_interface_exists(iface):
    bench = Bench()
    bench.interfaces.add(iface)
    calls, run = _recorder()
    g = _guard(bench)
    with pytest.raises(SharedBenchInUse, match=iface):
        g.setup(run("setup"))
    assert calls == [] and not g.setup_started


def test_setup_refused_when_a_rig_process_is_alive():
    bench = Bench()
    bench.holders = ["/var/run/x/dnsmasq.pid names live process 4242"]
    calls, run = _recorder()
    with pytest.raises(SharedBenchInUse, match="4242"):
        _guard(bench).setup(run("setup"))
    assert calls == []


@pytest.mark.parametrize("port", [6511, 6531, 6560, 6580])
@pytest.mark.parametrize("pid", [777, None])
def test_setup_refused_when_anything_listens_in_the_ranges(port, pid):
    bench = Bench()
    bench.listeners = [Listener(port, pid)]
    calls, run = _recorder()
    with pytest.raises(SharedBenchInUse, match=f"port {port}"):
        _guard(bench).setup(run("setup"))
    assert calls == []


def test_setup_refused_for_another_users_x64sc_whose_ports_cannot_be_read():
    bench = Bench()
    bench.listeners = [Listener(None, 888)]
    calls, run = _recorder()
    with pytest.raises(SharedBenchInUse, match="PID 888"):
        _guard(bench).setup(run("setup"))
    assert calls == []


@pytest.mark.parametrize("broken", ["interfaces", "listeners", "rig_holders"])
def test_a_failed_probe_refuses_setup(broken):
    bench = Bench()
    bench.fail.add(broken)
    calls, run = _recorder()
    with pytest.raises(SharedBenchInUse, match="could not"):
        _guard(bench).setup(run("setup"))
    assert calls == []


def test_nothing_runs_when_setup_never_started():
    bench = Bench()
    bench.interfaces.update(IFACES)  # someone else's
    calls, run = _recorder()
    g = _guard(bench)
    with pytest.raises(SharedBenchInUse):
        g.setup(run("setup"))
    assert g.cleanup(run("cleanup")) is False
    assert g.teardown(run("teardown")) is False
    assert calls == []


def _started(bench: Bench) -> SharedBenchGuard:
    g = _guard(bench)
    g.setup(lambda: bench.interfaces.update(IFACES))
    return g


def test_cleanup_runs_with_only_our_own_listeners():
    bench = Bench()
    g = _started(bench)
    # 100: PID readable.  6561: PID unreadable, on a port we started a VICE
    # on.  102: ours by PID though its ports cannot be read (root, via sudo).
    bench.listeners = [
        Listener(6560, 100), Listener(6561, None), Listener(None, 102), Listener(7031, 99),
    ]
    g.own_listener(6560, 100)
    g.own_listener(6561, 101)
    g.own_listener(6562, 102)
    calls, run = _recorder()
    assert g.cleanup(run("cleanup")) is True
    assert calls == ["cleanup"]


@pytest.mark.parametrize(
    "reading",
    [
        [],                                        # the port reader went blind
        [Listener(6561, 101)],                     # one of ours is missing
        [Listener(6560, 100), Listener(6599, 101)],  # ours, but not on its port
    ],
)
def test_cleanup_refused_when_our_own_vice_is_missing_from_the_reading(reading):
    # Our own VICEs are the positive control of the listener probe: a
    # reading that cannot see them cannot be trusted to see anybody else's.
    bench = Bench()
    g = _started(bench)
    g.own_listener(6560, 100)
    g.own_listener(6561, 101)
    bench.listeners = reading
    calls, run = _recorder()
    with pytest.raises(ForeignActivityError, match="cannot be trusted"):
        g.cleanup(run("cleanup"))
    assert calls == []


# A copy that spells its port loop in a way the reader does not know, and
# has an unrelated ``seq`` in a ``for`` loop: the reading is too narrow.
_NARROW_READING = """\
#!/bin/bash
for attempt in $(seq 1 3); do :; done
for port in {6511..6531} {6560..6580}; do
\tkill_listener "$port"
done
"""


def test_cleanup_refused_when_our_own_port_is_outside_the_ranges_read():
    # The test's premise is that the cleanup signals its bridge VICEs, so
    # their ports must lie in the ranges read from the script.  If they do
    # not, the reading is wrong, and a foreign VICE in the real ranges
    # would go unseen.
    ranges = port_ranges_from_script(_NARROW_READING)
    assert ranges == [(1, 3)]
    bench = Bench()
    g = SharedBenchGuard(bench.probes(), interfaces=IFACES, port_ranges=ranges)
    g.setup(lambda: bench.interfaces.update(IFACES))
    g.own_listener(6560, 100)
    bench.listeners = [Listener(6560, 100), Listener(6511, 555)]   # 555 is foreign
    calls, run = _recorder()
    with pytest.raises(ForeignActivityError, match="outside the port ranges"):
        g.cleanup(run("cleanup"))
    assert calls == []


def test_cleanup_refused_when_any_of_our_ports_is_outside_the_ranges_read():
    # Every registered port is checked, not only the first.
    bench = Bench()
    g = SharedBenchGuard(bench.probes(), interfaces=IFACES, port_ranges=[(6560, 6580)])
    g.setup(lambda: bench.interfaces.update(IFACES))
    g.own_listener(6560, 100)
    g.own_listener(6600, 101)
    bench.listeners = [Listener(6560, 100), Listener(6600, 101)]
    calls, run = _recorder()
    with pytest.raises(ForeignActivityError, match="port 6600 is outside"):
        g.cleanup(run("cleanup"))
    assert calls == []
    assert len(g.refused) == 1    # 6560 is in range and is not reported


# A copy whose reading covers the bridge range, where this test's own VICEs
# run, but misses the range other lanes' VICEs run in.
_MISSES_THE_VICE_RANGE = """\
#!/bin/bash
for port in {6511..6531}; do kill_listener "$port"; done
for port in $(seq 6560 6580); do kill_listener "$port"; done
"""
_VICE_RANGE = [(6511, 6531)]


def _guard_requiring(bench, ranges, required=_VICE_RANGE):
    return SharedBenchGuard(
        bench.probes(), interfaces=IFACES, port_ranges=ranges, required_ranges=required
    )


def test_setup_refused_when_the_ranges_read_do_not_cover_a_required_range():
    ranges = port_ranges_from_script(_MISSES_THE_VICE_RANGE)
    assert ranges == [(6560, 6580)]
    bench = Bench()
    bench.listeners = [Listener(6511, 555)]     # foreign, outside the reading
    calls, run = _recorder()
    g = _guard_requiring(bench, ranges)
    with pytest.raises(SharedBenchInUse, match="do not cover 6511-6531"):
        g.setup(run("setup"))
    assert calls == [] and not g.setup_started


@pytest.mark.parametrize(
    "ranges",
    [[(6512, 6531), (6560, 6580)], [(6511, 6530)], [(6511, 6520), (6522, 6531)]],
)
def test_a_required_range_must_be_covered_port_for_port(ranges):
    calls, run = _recorder()
    with pytest.raises(SharedBenchInUse, match="do not cover"):
        _guard_requiring(Bench(), ranges).setup(run("setup"))
    assert calls == []


@pytest.mark.parametrize(
    "ranges", [RANGES, [(6000, 7000)], [(6511, 6520), (6521, 6531)]]
)
def test_a_covered_required_range_does_not_block(ranges):
    calls, run = _recorder()
    _guard_requiring(Bench(), ranges).setup(run("setup"))
    assert calls == ["setup"]


def test_the_guard_s_recheck_requires_the_required_ranges_by_itself():
    # Not reachable through setup(), which refuses first; the re-check must
    # not depend on that.
    bench = Bench()
    g = _guard_requiring(bench, [(6560, 6580)])
    g.setup_started = True
    bench.interfaces.update(IFACES)
    calls, run = _recorder()
    with pytest.raises(ForeignActivityError, match="do not cover 6511-6531"):
        g.cleanup(run("cleanup"))
    with pytest.raises(ForeignActivityError, match="do not cover 6511-6531"):
        g.teardown(run("teardown"))
    assert calls == []


def test_the_recheck_also_requires_the_required_ranges():
    bench = Bench()
    reasons = bench_blockers(
        bench.probes(), interfaces=IFACES, port_ranges=[(6560, 6580)],
        required_ranges=_VICE_RANGE, check_interfaces=False, expect_owned=True,
    )
    assert len(reasons) == 1 and "do not cover 6511-6531" in reasons[0]


def test_teardown_does_not_expect_our_stopped_vices_to_listen():
    bench = Bench()
    g = _started(bench)
    g.own_listener(6560, 100)   # stopped by handle before the teardown
    calls, run = _recorder()
    assert g.teardown(run("teardown")) is True
    assert calls == ["teardown"]


@pytest.mark.parametrize(
    "foreign, named",
    [
        (Listener(6511, 555), "port 6511"),
        (Listener(6570, None), "port 6570"),      # unreadable PID, not our port
        (Listener(6560, 555), "port 6560"),       # our port, somebody else's PID
        (Listener(None, 555), "PID 555"),         # another user's x64sc
    ],
)
def test_cleanup_refused_when_a_foreign_listener_appeared(foreign, named):
    bench = Bench()
    g = _started(bench)
    g.own_listener(6560, 100)
    bench.listeners = [foreign] if foreign.port == 6560 else [Listener(6560, 100), foreign]
    calls, run = _recorder()
    with pytest.raises(ForeignActivityError, match=named):
        g.cleanup(run("cleanup"))
    assert calls == []


def test_cleanup_refused_when_a_rig_process_appeared():
    bench = Bench()
    g = _started(bench)
    bench.holders = ["pid file names live process 4242"]
    calls, run = _recorder()
    with pytest.raises(ForeignActivityError, match="4242"):
        g.cleanup(run("cleanup"))
    assert calls == []


@pytest.mark.parametrize("broken", ["listeners", "rig_holders"])
def test_a_failed_probe_refuses_cleanup(broken):
    bench = Bench()
    g = _started(bench)
    bench.fail.add(broken)
    calls, run = _recorder()
    with pytest.raises(ForeignActivityError, match="could not"):
        g.cleanup(run("cleanup"))
    assert calls == []


def test_a_refusal_latches_for_every_later_script():
    bench = Bench()
    g = _started(bench)
    bench.listeners = [Listener(6511, 555)]
    calls, run = _recorder()
    with pytest.raises(ForeignActivityError):
        g.cleanup(run("cleanup"))
    bench.listeners = []  # the foreign process went away again
    with pytest.raises(ForeignActivityError, match="port 6511"):
        g.teardown(run("teardown"))
    with pytest.raises(ForeignActivityError):
        g.cleanup(run("cleanup"))
    assert calls == []


def test_teardown_runs_only_while_our_interfaces_remain():
    bench = Bench()
    g = _started(bench)
    calls, run = _recorder()
    assert g.teardown(run("teardown")) is True
    bench.interfaces -= set(IFACES)
    assert g.teardown(run("teardown-again")) is False
    assert calls == ["teardown"]


def test_teardown_is_rechecked_too():
    bench = Bench()
    g = _started(bench)
    bench.listeners = [Listener(6562, 31337)]
    calls, run = _recorder()
    with pytest.raises(ForeignActivityError):
        g.teardown(run("teardown"))
    assert calls == []


def test_the_recheck_does_not_count_our_interfaces_against_us():
    bench = Bench()
    bench.interfaces.update(IFACES)
    assert bench_blockers(
        bench.probes(), interfaces=IFACES, port_ranges=RANGES, check_interfaces=False
    ) == []
    assert len(bench_blockers(
        bench.probes(), interfaces=IFACES, port_ranges=RANGES, check_interfaces=True
    )) == 1


def test_foreign_listeners_is_port_and_pid():
    listeners = [
        Listener(6511, 1), Listener(6512, 2), Listener(6513, None), Listener(9000, 3),
        Listener(6514, None), Listener(None, 4), Listener(None, 1),
        Listener(6515, 7),   # a port we started a VICE on, somebody else's PID
    ]
    owned = [(6511, 1), (6514, 5), (6515, 6)]
    assert foreign_listeners(listeners, RANGES, owned=owned) == [
        Listener(6512, 2), Listener(6513, None), Listener(None, 4), Listener(6515, 7),
    ]


# --------------------------------------------------------------------------- #
# Parsers behind the real probes                                              #
# --------------------------------------------------------------------------- #

_PS = """\
    1     0 Ss   launchd
  501   501 S    x64sc
  502   501 Z    x64sc
  503     0 S    x64sc
  504   501 S+   Two Words
  505   501 S    x64
"""


def test_x64sc_listeners_from_a_process_table():
    rows = parse_ps_processes(_PS)
    assert rows[0] == (1, 0, "Ss", "launchd") and rows[4][3] == "Two Words"
    asked: list[int] = []

    def ports_of(pid):
        asked.append(pid)
        return [6511, 6512]

    assert x64sc_listeners(rows, my_uid=501, ports_of=ports_of) == [
        Listener(6511, 501), Listener(6512, 501),   # ours to read: its ports
        Listener(None, 503),                        # root's: ports unreadable
    ]
    assert asked == [501]  # not the zombie, not root's, not other names


def test_lsof_listen_ports():
    text = "p501\nf5\nn127.0.0.1:6511\nf6\nn*:6560\nf7\nn[::1]:6511\n"
    assert parse_lsof_listen_ports(text) == [6511, 6560]
    assert parse_lsof_listen_ports("") == []
    with pytest.raises(ValueError):
        parse_lsof_listen_ports("nsomething-else\n")


_darwin = pytest.mark.skipif(sys.platform != "darwin", reason="the macOS probes: ps and lsof")
_not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root reads through chmod 000")


def _ps_text(*rows):
    return "".join(f"{pid} {uid} {stat} {comm}\n" for pid, uid, stat, comm in rows)


def test_macos_listeners_reads_ports_through_the_injected_readers():
    me, uid = os.getpid(), os.getuid()
    text = _ps_text((me, uid, "S", "python"), (700, uid, "S", "x64sc"), (701, uid + 1, "S", "x64sc"))
    got = guard_mod.macos_listeners(
        read_ps=lambda: text, ports_of=lambda pid: [6511],
        sees_own_listener=lambda ports_of: True,
    )
    assert got == [Listener(6511, 700), Listener(None, 701)]


def test_macos_listeners_refuse_a_port_reader_that_cannot_see_our_own_listener():
    # A blind port reader makes every foreign x64sc of this user look idle.
    # The probe must notice, by failing to see a listener of its own.
    me, uid = os.getpid(), os.getuid()
    text = _ps_text((me, uid, "S", "python"), (700, uid, "S", "x64sc"))
    with pytest.raises(RuntimeError, match="own listener"):
        guard_mod.macos_listeners(read_ps=lambda: text, ports_of=lambda pid: [])


@pytest.mark.parametrize("text", ["", "1 0 Ss launchd\n"])
def test_macos_listeners_refuse_a_process_table_without_this_process(text):
    with pytest.raises(RuntimeError, match="process table"):
        guard_mod.macos_listeners(
            read_ps=lambda: text, ports_of=lambda pid: [],
            sees_own_listener=lambda ports_of: True,
        )


def test_sees_own_listener_asks_about_this_process_and_an_ephemeral_port():
    asked: list[int] = []

    def blind(pid):
        asked.append(pid)
        return []

    assert guard_mod.sees_own_listener(blind) is False
    assert asked == [os.getpid()]
    # Ports it did not open prove nothing.
    assert guard_mod.sees_own_listener(lambda pid: [6511, 6560]) is False


@_darwin
def test_lsof_probe_reads_this_process_s_own_listener():
    assert guard_mod.sees_own_listener(guard_mod._lsof_listen_ports) is True
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", 0))   # an ephemeral port, outside every range
        server.listen(1)
        port = server.getsockname()[1]
        assert port in guard_mod._lsof_listen_ports(os.getpid())
    finally:
        server.close()
    assert port not in guard_mod._lsof_listen_ports(os.getpid())


@_darwin
def test_real_macos_probes_run_and_see_this_process():
    probes = guard_mod.macos_probes()
    # The listener reading is the checked one, and it runs here: its
    # self-listener and process-table controls pass or it raises.
    assert probes.listeners is guard_mod.macos_listeners
    assert isinstance(probes.listeners(), list)
    assert "lo0" in probes.interfaces()
    assert guard_mod._macos_pid_alive(os.getpid())
    assert not guard_mod._macos_pid_alive(2 ** 22 + 12345)


def test_macos_probes_report_a_live_pid_file(tmp_path):
    (tmp_path / "dnsmasq.pid").write_text("4242\n")
    (tmp_path / "old.pid").write_text("17\n")
    probes = guard_mod.macos_probes(pid_dir=str(tmp_path), pid_alive=lambda pid: pid == 4242)
    holders = list(probes.rig_holders())
    assert len(holders) == 1 and "4242" in holders[0]


def test_macos_probes_with_no_pid_directory_report_no_rig(tmp_path):
    probes = guard_mod.macos_probes(pid_dir=str(tmp_path / "absent"), pid_alive=lambda pid: True)
    assert list(probes.rig_holders()) == []


@_not_root
def test_an_unreadable_pid_file_counts_as_a_rig(tmp_path):
    locked = tmp_path / "dnsmasq.pid"
    locked.write_text("4242\n")
    locked.chmod(0)
    try:
        probes = guard_mod.macos_probes(pid_dir=str(tmp_path), pid_alive=lambda pid: False)
        holders = list(probes.rig_holders())
    finally:
        locked.chmod(0o600)
    assert len(holders) == 1 and "could not be read" in holders[0]


@_not_root
def test_an_unlistable_pid_directory_is_a_probe_failure_not_no_rig(tmp_path):
    pid_dir = tmp_path / "c64-harness"
    pid_dir.mkdir()
    (pid_dir / "dnsmasq.pid").write_text("4242\n")
    pid_dir.chmod(0)
    try:
        probes = guard_mod.macos_probes(pid_dir=str(pid_dir), pid_alive=lambda pid: True)
        with pytest.raises(OSError):
            list(probes.rig_holders())
        bench = BenchProbes(
            interfaces=lambda: [], listeners=lambda: [], rig_holders=probes.rig_holders
        )
        reasons = bench_blockers(
            bench, interfaces=IFACES, port_ranges=RANGES, check_interfaces=True
        )
    finally:
        pid_dir.chmod(0o700)
    assert len(reasons) == 1 and "could not establish" in reasons[0]


def test_linux_listeners_refuse_a_missing_proc_net_tcp():
    with pytest.raises(RuntimeError, match="/proc/net/tcp"):
        guard_mod.linux_listeners(
            read_tcp=lambda: None, read_tcp6=lambda: None, pid_of=lambda port: None
        )


def test_linux_probes_use_the_checked_listener_reading():
    assert guard_mod.linux_probes().listeners is guard_mod.linux_listeners


def test_linux_probes_report_a_dnsmasq_on_the_test_interfaces():
    probes = guard_mod.linux_probes(
        read_processes=lambda: [(10, "dnsmasq", "dnsmasq --interface=br-c64 ")]
    )
    holders = list(probes.rig_holders())
    assert len(holders) == 1 and "10" in holders[0]


def test_linux_listeners_merge_tcp6_and_look_up_each_pid():
    head = "  sl  local_address rem_address   st\n"
    v4 = head + "   0: 0100007F:196F 00000000:0000 0A\n"
    v6 = head + "   0: 00000000000000000000000000000001:19B4 0:0000 0A\n"
    got = guard_mod.linux_listeners(
        read_tcp=lambda: v4, read_tcp6=lambda: v6, pid_of={6511: 321}.get
    )
    assert got == [Listener(6511, 321), Listener(6580, None)]
    assert guard_mod.linux_listeners(
        read_tcp=lambda: v4, read_tcp6=lambda: None, pid_of=lambda port: None
    ) == [Listener(6511, None)]


def test_proc_net_tcp_listening_ports():
    text = (
        "  sl  local_address rem_address   st tx_queue rx_queue\n"
        "   0: 0100007F:196F 00000000:0000 0A 00000000:00000000\n"
        "   1: 0100007F:19A0 0100007F:C350 01 00000000:00000000\n"
        "   2: 00000000000000000000000000000000:19B4 00000000000000000000000000000000:0000 0A 0:0\n"
    )
    assert parse_proc_net_tcp(text) == [6511, 6580]


@pytest.mark.parametrize(
    "returncode, stdout, live",
    [(0, "S+\n", True), (0, "Ss\n", True), (0, "Z+\n", False), (0, "Z\n", False),
     (1, "", False), (0, "  \n", False)],
)
def test_ps_stat_zombie_is_not_live(returncode, stdout, live):
    assert ps_stat_is_live(returncode, stdout) is live


def test_pid_file_holders():
    alive = {4242}
    entries = [
        ("/run/a.pid", "4242\n"),     # live
        ("/run/b.pid", "17\n"),       # stale
        ("/run/c.pid", None),         # unreadable -> cannot be shown stale
        ("/run/d.pid", "banana"),     # not a PID -> cannot be shown stale
        ("/run/e.pid", ""),
    ]
    holders = pid_file_holders(entries, lambda pid: pid in alive)
    assert [h.split()[0] for h in holders] == [
        "/run/a.pid", "/run/c.pid", "/run/d.pid", "/run/e.pid",
    ]
    assert pid_file_holders([], lambda pid: True) == []


def test_read_pid_files_reads_a_directory(tmp_path):
    (tmp_path / "dnsmasq.pid").write_text("4242\n")
    (tmp_path / "notes.txt").write_text("ignored")
    assert guard_mod._read_pid_files(str(tmp_path)) == [
        (str(tmp_path / "dnsmasq.pid"), "4242\n")
    ]
    assert guard_mod._read_pid_files(str(tmp_path / "absent")) == []


def test_dnsmasq_holders_match_what_the_linux_cleanup_signals():
    processes = [
        (10, "dnsmasq", "dnsmasq --interface=tap-c64-0 "),
        (11, "dnsmasq", "dnsmasq --interface=br-c64 "),
        (12, "dnsmasq", "dnsmasq --interface=eth0 "),
        (13, "x64sc", "x64sc -ethernetioif tap-c64-0 "),
    ]
    holders = dnsmasq_holders(processes, guard_mod.LINUX_DNSMASQ_NEEDLES)
    assert [h.split()[2] for h in holders] == ["10", "11"]


@pytest.mark.parametrize(
    "script", ["cleanup-bridge-feth-macos.sh", "cleanup-bridge-networking.sh"]
)
def test_port_ranges_come_from_the_cleanup_script(script):
    text = (REPO_ROOT / "scripts" / script).read_text()
    assert port_ranges_from_script(text) == RANGES


_INSTALLED_FORM = """\
#!/bin/bash
# Kills x64sc listeners on the harness ports, then removes the interfaces.
targets=""
for port in $(/usr/bin/seq 6511 6531) $(/usr/bin/seq 6560 6580); do
\tpid="$("$LSOF" -nP -iTCP:"$port" -sTCP:LISTEN -t 2>/dev/null | /usr/bin/head -n 1 || true)"
done
"""


def test_port_ranges_come_from_a_script_that_only_has_the_seq_form():
    assert port_ranges_from_script(_INSTALLED_FORM) == RANGES


def test_port_ranges_come_from_a_script_that_only_has_the_assignment():
    text = 'HARNESS_PORT_RANGES="6511:6531,6560:6580"\npython3 helper.py --range "$HARNESS_PORT_RANGES"\n'
    assert port_ranges_from_script(text) == RANGES


def test_a_seq_call_outside_a_for_loop_is_not_a_port_range():
    text = "sleep $(seq 1 3)\nfor port in {6511..6531}; do :; done\n"
    with pytest.raises(ValueError):
        port_ranges_from_script(text)


def test_port_ranges_are_the_union_of_both_forms():
    text = 'HARNESS_PORT_RANGES="6511:6531"\nfor p in $(seq 6511 6531) $(seq 7000 7010); do :; done\n'
    assert port_ranges_from_script(text) == [(6511, 6531), (7000, 7010)]


@pytest.mark.parametrize(
    "text",
    ["echo hello\n", 'HARNESS_PORT_RANGES=""\n', "for p in $(seq 6531 6511); do :; done\n", 'HARNESS_PORT_RANGES="6511"\n',
     'HARNESS_PORT_RANGES="6531:6511"\n', 'HARNESS_PORT_RANGES="a:b"\n'],
)
def test_unreadable_port_ranges_are_refused(text):
    with pytest.raises(ValueError):
        port_ranges_from_script(text)


# --------------------------------------------------------------------------- #
# The live test bodies, against a fake bench                                  #
# --------------------------------------------------------------------------- #

_LIVE = {
    "macos": SimpleNamespace(
        filename="test_cleanup_vice_ports_macos_live.py",
        cls="TestBridgeCleanupScopingMacos",
        interfaces=("feth0", "feth1", "bridge10"),
        setup="setup-bridge-feth-macos.sh",
        cleanup="cleanup-bridge-feth-macos.sh",
        teardown="teardown-bridge-feth-macos.sh",
    ),
    "linux": SimpleNamespace(
        filename="test_cleanup_vice_ports_live.py",
        cls="TestBridgeCleanupScoping",
        interfaces=("tap-c64-0", "tap-c64-1", "br-c64"),
        setup="setup-bridge-tap.sh",
        cleanup="cleanup-bridge-networking.sh",
        teardown="teardown-bridge-tap.sh",
    ),
}


class World:
    """The fake host a live test body runs against."""

    def __init__(self, spec, tmp_path):
        self.spec = spec
        self.tmp_path = tmp_path
        self.interfaces: set[str] = {"lo0", "en0"}
        self.listeners: dict[int, int | None] = {}   # port -> pid
        self.alive: set[int] = set()
        self.holders: list[str] = []
        self.scripts: list[str] = []
        self.vices: list = []
        self.next_pid = 1000
        self.on_vice_start = lambda vice: None
        self.setup_fails_halfway = False
        self.root_pids: set[int] = set()
        self.sudo_ethernet = False      # stock VICE: ethernet launches via sudo
        self.sudo_children: dict[int, int] = {}   # wrapper pid -> x64sc pid

    # -- what the scripts would do ------------------------------------------
    def run_script(self, path, *, timeout=30.0):
        name = Path(path).name
        self.scripts.append(name)
        if name == self.spec.setup:
            if self.setup_fails_halfway:
                self.interfaces.add(self.spec.interfaces[0])
                raise AssertionError("setup script exited 1")
            self.interfaces.update(self.spec.interfaces)
        elif name == self.spec.cleanup:
            # Signals every listener in the ranges, whoever owns it.
            for port, pid in list(self.listeners.items()):
                if any(lo <= port <= hi for lo, hi in RANGES):
                    del self.listeners[port]
                    self.alive.discard(pid)
            self.interfaces -= set(self.spec.interfaces)
        elif name == self.spec.teardown:
            self.interfaces -= set(self.spec.interfaces)
        else:  # pragma: no cover
            raise AssertionError(f"unexpected script {name}")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def probes(self) -> BenchProbes:
        def listeners():
            # A root-owned process shows its PID but not its ports.
            return [
                Listener(None if pid in self.root_pids else port, pid)
                for port, pid in self.listeners.items()
            ]

        return BenchProbes(
            interfaces=lambda: list(self.interfaces),
            listeners=listeners,
            rig_holders=lambda: list(self.holders),
        )

    def kill(self, pid):
        self.alive.discard(pid)
        for port, owner in list(self.listeners.items()):
            if owner == pid:
                del self.listeners[port]


def _fake_vice_class(world: World):
    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def poll(self):
            return None if self.pid in world.alive else 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            world.kill(self.pid)

    class FakeVice:
        def __init__(self, config):
            self.config = config
            self.pid = None
            self._proc = None
            self._tmp_vicerc = None
            self.stopped = False
            self.is_sudo_child = world.sudo_ethernet and getattr(config, "ethernet", False)
            self._listener_pid = None

        def start(self):
            world.on_vice_start(self)
            world.next_pid += 1
            self.pid = world.next_pid
            self._listener_pid = self.pid
            if self.is_sudo_child:
                # ``pid`` is the sudo wrapper; the root x64sc is its child.
                self._listener_pid = self.pid + 10000
                world.sudo_children[self.pid] = self._listener_pid
                world.root_pids.add(self._listener_pid)
            self._proc = FakeProc(self._listener_pid)
            world.alive.add(self._listener_pid)
            world.listeners[self.config.port] = self._listener_pid
            rc = world.tmp_path / f"vice_{self.pid}.rc"
            rc.write_text("")
            self._tmp_vicerc = str(rc)
            world.vices.append(self)

        def stop(self):
            self.stopped = True
            if self._listener_pid is not None:
                world.kill(self._listener_pid)
            if self._tmp_vicerc:
                Path(self._tmp_vicerc).unlink(missing_ok=True)

    return FakeVice


class _FakeAllocator:
    def __init__(self, port_range_start, port_range_end):
        self._next = port_range_start

    def allocate(self):
        self._next += 1
        return self._next - 1

    def take_socket(self, port):
        return None

    def release(self, port):
        pass


class _ClosedPortSocket:
    def connect_ex(self, address):
        return 61  # refused: nothing on the sentinel port

    def close(self):
        pass


def _bind_live(name, tmp_path, monkeypatch):
    spec = _LIVE[name]
    path = TESTS_DIR / spec.filename
    mod_spec = importlib.util.spec_from_file_location(f"_guard_probe_{path.stem}", path)
    module = importlib.util.module_from_spec(mod_spec)
    monkeypatch.setitem(sys.modules, mod_spec.name, module)
    mod_spec.loader.exec_module(module)

    world = World(spec, tmp_path)
    monkeypatch.setattr(socket, "socket", lambda *a, **k: _ClosedPortSocket())
    module._run_sudo_script = world.run_script
    module._bench_probes = world.probes
    module._helper = lambda name: REPO_ROOT / "scripts" / name
    module.ViceProcess = _fake_vice_class(world)
    module.ViceConfig = lambda **kwargs: SimpleNamespace(**kwargs)
    module.PortAllocator = _FakeAllocator
    module.time = SimpleNamespace(sleep=lambda seconds: None)
    module.glob = SimpleNamespace(glob=lambda pattern: [])
    module._pid_alive = lambda pid: pid in world.alive
    module._is_x64sc = lambda pid: True
    module._interface_exists = lambda name: name in world.interfaces
    module._best_effort_kill = world.kill
    module._resolve_x64sc_child = lambda parent_pid, **kwargs: world.sudo_children.get(parent_pid)
    module._read_ip_forward = lambda: "0"
    module._snapshot_net_state = lambda: {
        "interfaces": frozenset(world.interfaces),
        "iptables_filter": "", "iptables_nat": "", "ip_forward": "0",
    }
    world.module = module
    body = getattr(module, spec.cls)().test_scoped_cleanup_preserves_out_of_range_vice
    return world, body


@pytest.fixture(params=sorted(_LIVE))
def live(request, tmp_path, monkeypatch):
    """A live module's test body bound to a fake bench: ``(world, body)``."""
    return _bind_live(request.param, tmp_path, monkeypatch)


@pytest.fixture
def live_macos(tmp_path, monkeypatch):
    """The macOS body only: the one that elevates and resolves installed copies."""
    return _bind_live("macos", tmp_path, monkeypatch)


def test_live_body_on_a_free_bench_runs_setup_then_cleanup_and_nothing_else(live):
    world, body = live
    world.listeners[7000] = 4  # out of range: not our concern, not signalled
    world.alive.add(4)
    body()
    assert world.scripts == [world.spec.setup, world.spec.cleanup]
    assert len(world.vices) == 3 and 4 in world.alive


def test_live_body_owns_the_root_x64sc_behind_a_sudo_wrapper(live_macos):
    # Stock VICE: the ethernet launches go through sudo, ViceProcess.pid is
    # the wrapper, and the listener is its root child whose ports cannot be
    # read.  The test must register the child, not the wrapper.
    world, body = live_macos
    world.sudo_ethernet = True
    body()
    assert world.scripts == [world.spec.setup, world.spec.cleanup]
    assert len(world.sudo_children) == 2


def test_live_body_reads_the_ranges_of_an_installed_form_cleanup_script(live_macos, tmp_path):
    # The copy sudo authorises may be a hardened one that spells its ports
    # as ``seq LO HI`` and has no HARNESS_PORT_RANGES line.
    world, body = live_macos
    installed = tmp_path / "libexec"
    installed.mkdir()
    for name in (world.spec.setup, world.spec.teardown):
        (installed / name).write_text("#!/bin/bash\n")
    (installed / world.spec.cleanup).write_text(_INSTALLED_FORM)
    world.module._helper = lambda name: installed / name
    try:
        body()
    except pytest.skip.Exception as skipped:   # a skip here is the defect
        pytest.fail(f"the body skipped on a free bench: {skipped}")
    assert world.scripts == [world.spec.setup, world.spec.cleanup]
    # ... and those ranges are what the guard watches.
    world.scripts.clear()
    world.listeners[6570] = 555
    world.alive.add(555)
    with pytest.raises(pytest.skip.Exception, match="port 6570"):
        body()
    assert world.scripts == []


def test_live_body_refuses_the_cleanup_when_the_ranges_read_miss_its_own_ports(
    live_macos, tmp_path
):
    world, body = live_macos
    for name in (world.spec.setup, world.spec.teardown):
        (tmp_path / name).write_text("#!/bin/bash\n")
    (tmp_path / world.spec.cleanup).write_text(_NARROW_READING)
    world.module._helper = lambda name: tmp_path / name
    world.listeners[6511] = 555     # foreign, invisible to a (1, 3) reading
    world.alive.add(555)
    # Stands in for a config whose VICE range the reading does cover, so
    # that the own-port control is the one under test here.
    world.module._required_port_ranges = lambda: []
    try:
        with pytest.raises(ForeignActivityError, match="outside the port ranges"):
            body()
    except pytest.skip.Exception as skipped:   # a skip here is a defect
        pytest.fail(f"the body skipped instead of refusing the cleanup: {skipped}")
    assert world.scripts == [world.spec.setup]
    assert 555 in world.alive


def test_live_body_skips_when_the_ranges_read_miss_the_config_vice_range(live, tmp_path):
    from c64_test_harness.config import HarnessConfig

    world, body = live
    cfg = HarnessConfig()
    for name in (world.spec.setup, world.spec.teardown):
        (tmp_path / name).write_text("#!/bin/bash\n")
    (tmp_path / world.spec.cleanup).write_text(_MISSES_THE_VICE_RANGE)
    world.module._helper = lambda name: tmp_path / name           # macOS
    world.module.CLEANUP_SCRIPT = tmp_path / world.spec.cleanup   # Linux
    world.listeners[cfg.vice_port_range_start] = 555    # another lane's VICE
    world.alive.add(555)
    expected = f"do not cover {cfg.vice_port_range_start}-{cfg.vice_port_range_end}"
    with pytest.raises(pytest.skip.Exception, match=expected):
        body()
    assert world.scripts == [] and world.vices == []
    assert 555 in world.alive


def test_live_bodies_require_the_config_vice_range(live):
    from c64_test_harness.config import HarnessConfig

    world, _body = live
    cfg = HarnessConfig()
    assert list(world.module._required_port_ranges()) == [
        (cfg.vice_port_range_start, cfg.vice_port_range_end)
    ]


def test_live_body_skips_when_the_cleanup_script_names_no_ports(live_macos, tmp_path):
    world, body = live_macos
    (tmp_path / world.spec.cleanup).write_text("#!/bin/bash\necho nothing\n")
    world.module._helper = lambda name: tmp_path / name
    with pytest.raises(pytest.skip.Exception, match="port ranges"):
        body()
    assert world.scripts == []


@pytest.mark.parametrize("which", [0, 1, 2])
def test_live_body_skips_before_setup_when_an_interface_exists(live, which):
    world, body = live
    world.interfaces.add(world.spec.interfaces[which])
    with pytest.raises(pytest.skip.Exception, match=world.spec.interfaces[which]):
        body()
    assert world.scripts == [] and world.vices == []
    assert world.spec.interfaces[which] in world.interfaces


def test_live_body_skips_before_setup_when_a_rig_process_is_alive(live):
    world, body = live
    world.holders = ["dnsmasq.pid names live process 4242"]
    with pytest.raises(pytest.skip.Exception, match="4242"):
        body()
    assert world.scripts == [] and world.vices == []


@pytest.mark.parametrize("port", [6511, 6570])
def test_live_body_skips_before_setup_when_a_foreign_vice_listens(live, port):
    world, body = live
    world.listeners[port] = 555
    world.alive.add(555)
    with pytest.raises(pytest.skip.Exception, match=f"port {port}"):
        body()
    assert world.scripts == [] and world.vices == []
    assert 555 in world.alive


def _appear_with_the_last_vice(world, appear):
    def hook(vice):
        if len(world.vices) == 2:  # the third and last VICE is starting
            appear()
    world.on_vice_start = hook


def test_live_body_leaves_a_foreign_vice_that_appeared_after_setup(live):
    world, body = live

    def appear():
        world.listeners[6520] = 555
        world.alive.add(555)

    _appear_with_the_last_vice(world, appear)
    with pytest.raises(ForeignActivityError, match="port 6520"):
        body()
    # Neither the cleanup nor the teardown ran; the bridge is still there
    # and so is the foreign process.  Our own VICEs were stopped by handle.
    assert world.scripts == [world.spec.setup]
    assert 555 in world.alive and world.listeners == {6520: 555}
    assert set(world.spec.interfaces) <= world.interfaces
    assert not any(v._listener_pid in world.alive for v in world.vices)


def test_live_body_leaves_a_rig_that_appeared_after_setup(live):
    world, body = live
    _appear_with_the_last_vice(
        world, lambda: world.holders.append("dnsmasq.pid names live process 4242")
    )
    with pytest.raises(ForeignActivityError, match="4242"):
        body()
    assert world.scripts == [world.spec.setup]
    assert set(world.spec.interfaces) <= world.interfaces


def test_live_body_that_fails_midway_tears_down_without_the_cleanup(live):
    world, body = live

    def hook(vice):
        if len(world.vices) == 1:
            raise RuntimeError("second VICE would not start")

    world.on_vice_start = hook
    with pytest.raises(RuntimeError, match="would not start"):
        body()
    assert world.scripts == [world.spec.setup, world.spec.teardown]
    assert not set(world.spec.interfaces) & world.interfaces


def test_live_body_tears_down_a_setup_that_failed_halfway(live):
    world, body = live
    world.setup_fails_halfway = True
    with pytest.raises(AssertionError, match="setup script exited 1"):
        body()
    assert world.scripts == [world.spec.setup, world.spec.teardown]
    assert not set(world.spec.interfaces) & world.interfaces


def test_live_body_midway_failure_with_foreign_activity_runs_no_script(live):
    world, body = live

    def hook(vice):
        if len(world.vices) == 1:
            world.listeners[6515] = 555
            world.alive.add(555)
            raise RuntimeError("second VICE would not start")

    world.on_vice_start = hook
    with pytest.raises(RuntimeError, match="would not start"):
        body()
    assert world.scripts == [world.spec.setup]
    assert 555 in world.alive and set(world.spec.interfaces) <= world.interfaces
