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
    ]
    assert foreign_listeners(listeners, RANGES, owned=[(6511, 1), (6514, 5)]) == [
        Listener(6512, 2), Listener(6513, None), Listener(None, 4),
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


@pytest.mark.skipif(sys.platform != "darwin", reason="lsof -p probe is the macOS path")
def test_lsof_probe_reads_this_process_s_own_listener():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", 0))   # an ephemeral port, outside every range
        server.listen(1)
        port = server.getsockname()[1]
        assert port in guard_mod._lsof_listen_ports(os.getpid())
    finally:
        server.close()
    assert port not in guard_mod._lsof_listen_ports(os.getpid())


@pytest.mark.skipif(sys.platform != "darwin", reason="ps column layout is the macOS path")
def test_ps_probe_lists_this_process_and_pid_1():
    out = guard_mod.subprocess.run(
        ["ps", "-axo", "pid=,uid=,stat=,ucomm="], capture_output=True, text=True, check=True
    )
    rows = {pid: (uid, stat) for pid, uid, stat, _comm in parse_ps_processes(out.stdout)}
    assert rows[os.getpid()][0] == os.getuid()
    assert rows[1][0] == 0          # another user's process is listed too
    assert guard_mod._macos_pid_alive(os.getpid())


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


@pytest.mark.parametrize(
    "text",
    ["echo hello\n", 'HARNESS_PORT_RANGES=""\n', 'HARNESS_PORT_RANGES="6511"\n',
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
        return BenchProbes(
            interfaces=lambda: list(self.interfaces),
            listeners=lambda: [Listener(p, pid) for p, pid in self.listeners.items()],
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
        is_sudo_child = False

        def __init__(self, config):
            self.config = config
            self.pid = None
            self._proc = None
            self._tmp_vicerc = None
            self.stopped = False

        def start(self):
            world.on_vice_start(self)
            world.next_pid += 1
            self.pid = world.next_pid
            self._proc = FakeProc(self.pid)
            world.alive.add(self.pid)
            world.listeners[self.config.port] = self.pid
            rc = world.tmp_path / f"vice_{self.pid}.rc"
            rc.write_text("")
            self._tmp_vicerc = str(rc)
            world.vices.append(self)

        def stop(self):
            self.stopped = True
            if self.pid is not None:
                world.kill(self.pid)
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


@pytest.fixture(params=sorted(_LIVE))
def live(request, tmp_path, monkeypatch):
    """A live module's test body bound to a fake bench: ``(world, run)``."""
    spec = _LIVE[request.param]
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
    module._read_ip_forward = lambda: "0"
    module._snapshot_net_state = lambda: {
        "interfaces": frozenset(world.interfaces),
        "iptables_filter": "", "iptables_nat": "", "ip_forward": "0",
    }
    body = getattr(module, spec.cls)().test_scoped_cleanup_preserves_out_of_range_vice
    return world, body


def test_live_body_on_a_free_bench_runs_setup_then_cleanup_and_nothing_else(live):
    world, body = live
    world.listeners[7000] = 4  # out of range: not our concern, not signalled
    world.alive.add(4)
    body()
    assert world.scripts == [world.spec.setup, world.spec.cleanup]
    assert len(world.vices) == 3 and 4 in world.alive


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
    assert not any(v.pid in world.alive for v in world.vices)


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
