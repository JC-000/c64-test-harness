"""Tests for ViceInstanceManager — mocked VICE, no emulator required."""

from __future__ import annotations

from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from c64_test_harness.backends.vice_manager import (
    PortAllocator,
    ViceInstance,
    ViceInstanceManager,
)
from c64_test_harness.backends.vice_binary import ViceJoyportNotAttachedError
from c64_test_harness.backends.vice_lifecycle import ViceConfig


@pytest.fixture
def _mock_vice():
    """Patch ViceProcess and BinaryViceTransport so no real VICE is needed."""
    with (
        patch("c64_test_harness.backends.vice_manager.ViceProcess") as MockProc,
        patch("c64_test_harness.backends.vice_manager.BinaryViceTransport") as MockTrans,
    ):
        MockProc.return_value.stop = MagicMock()
        MockProc.return_value.pid = 12345
        MockProc.return_value.is_sudo_child = False
        MockProc.return_value.resolve_vice_pid = MagicMock(return_value=12345)
        # Simulate process still running (poll returns None)
        mock_popen = MagicMock()
        mock_popen.poll.return_value = None
        MockProc.return_value._proc = mock_popen
        # get_listener_pid returns None by default (skip PID verification)
        MockProc.get_listener_pid = MagicMock(return_value=None)
        MockTrans.return_value.close = MagicMock()
        yield MockProc, MockTrans


class TestViceInstanceManager:
    def test_acquire_starts_process(self, _mock_vice):
        MockProc, MockTrans = _mock_vice
        mgr = ViceInstanceManager(port_range_start=18000, port_range_end=18005)
        inst = mgr.acquire()
        assert inst.port == 18000
        assert inst.managed is True
        MockProc.return_value.start.assert_called_once()
        # Binary transport should be connected
        MockTrans.assert_called()
        assert mgr.active_count == 1
        mgr.release(inst)
        assert mgr.active_count == 0

    def test_multiple_acquire(self, _mock_vice):
        mgr = ViceInstanceManager(port_range_start=18100, port_range_end=18105)
        i1 = mgr.acquire()
        i2 = mgr.acquire()
        assert i1.port != i2.port
        assert mgr.active_count == 2
        mgr.shutdown()
        assert mgr.active_count == 0

    def test_shutdown_stops_all(self, _mock_vice):
        MockProc, MockTrans = _mock_vice
        mgr = ViceInstanceManager(port_range_start=18200, port_range_end=18205)
        mgr.acquire()
        mgr.acquire()
        mgr.shutdown()
        assert mgr.active_count == 0

    def test_context_manager(self, _mock_vice):
        with ViceInstanceManager(port_range_start=18300, port_range_end=18305) as mgr:
            inst = mgr.acquire()
            assert mgr.active_count == 1
        # __exit__ calls shutdown
        assert mgr.active_count == 0

    def test_instance_context_manager(self, _mock_vice):
        mgr = ViceInstanceManager(port_range_start=18400, port_range_end=18405)
        with mgr.instance() as inst:
            assert inst.port == 18400
            assert mgr.active_count == 1
        assert mgr.active_count == 0

    def test_reuse_existing_adopts_listener(self, _mock_vice):
        MockProc, MockTrans = _mock_vice
        with patch.object(PortAllocator, "is_port_in_use", return_value=True):
            mgr = ViceInstanceManager(
                port_range_start=18500, port_range_end=18505,
                reuse_existing=True,
            )
            inst = mgr.acquire()
            assert inst.managed is False
            assert inst.process is None
            MockProc.return_value.start.assert_not_called()
        mgr.shutdown()

    def test_failed_binary_connect_releases_port(self, _mock_vice):
        MockProc, MockTrans = _mock_vice
        # Binary transport always fails to connect
        MockTrans.side_effect = ConnectionError("refused")
        # Process exits immediately to break retry loop
        MockProc.return_value._proc.poll.return_value = 1
        mgr = ViceInstanceManager(port_range_start=18600, port_range_end=18605)
        with pytest.raises(RuntimeError, match="exited during"):
            mgr.acquire()
        assert mgr.active_count == 0
        assert len(mgr._allocator.allocated_ports) == 0

    def test_acquire_retries_on_failure(self, _mock_vice):
        MockProc, MockTrans = _mock_vice
        # First attempt: process exits; second: succeeds
        call_count = [0]
        original_poll = MockProc.return_value._proc.poll

        def poll_side_effect():
            call_count[0] += 1
            # First call for first acquire attempt - process exits
            if call_count[0] <= 2:
                return 1  # exited
            return None  # running

        MockProc.return_value._proc.poll.side_effect = poll_side_effect
        mgr = ViceInstanceManager(
            port_range_start=18700, port_range_end=18710, max_retries=3,
        )
        inst = mgr.acquire()
        assert inst.port in range(18700, 18710)
        mgr.release(inst)

    def test_acquire_exhausts_retries(self, _mock_vice):
        MockProc, MockTrans = _mock_vice
        # Process always exits immediately
        MockProc.return_value._proc.poll.return_value = 1
        MockTrans.side_effect = ConnectionError("refused")
        mgr = ViceInstanceManager(
            port_range_start=18800, port_range_end=18810, max_retries=2,
        )
        with pytest.raises(RuntimeError):
            mgr.acquire()
        assert mgr.active_count == 0

    def test_pid_mismatch_raises(self, _mock_vice):
        MockProc, _ = _mock_vice
        MockProc.return_value.pid = 1234
        with patch(
            "c64_test_harness.backends.vice_manager.ViceProcess.get_listener_pid",
            return_value=5678,
        ):
            mgr = ViceInstanceManager(
                port_range_start=18900, port_range_end=18910, max_retries=1,
            )
            with pytest.raises(RuntimeError, match="PID mismatch"):
                mgr.acquire()

    def test_failed_start_with_text_monitor_releases_both_ports(self, _mock_vice):
        """A failing VICE start must return the text-monitor port too.

        Mirror of test_failed_binary_connect_releases_port: with
        enable_text_monitor=True, TWO ports are allocated per attempt;
        the text-monitor port is allocated inside _start_or_adopt so
        acquire()'s failure path alone cannot release it.
        """
        MockProc, MockTrans = _mock_vice
        MockTrans.side_effect = ConnectionError("refused")
        MockProc.return_value._proc.poll.return_value = 1
        mgr = ViceInstanceManager(
            port_range_start=19300, port_range_end=19310,
            enable_text_monitor=True,
        )
        with pytest.raises(RuntimeError, match="exited during"):
            mgr.acquire()
        assert mgr.active_count == 0
        assert len(mgr._allocator.allocated_ports) == 0

    def test_sudo_child_listener_pid_accepts_resolved_child(self, _mock_vice):
        """Sudo-wrapped launch: the listener is the x64sc child, not the
        sudo wrapper — the PID check must accept the resolved child."""
        MockProc, _ = _mock_vice
        MockProc.return_value.pid = 5000  # sudo wrapper
        MockProc.return_value.is_sudo_child = True
        MockProc.return_value.resolve_vice_pid = MagicMock(return_value=5001)
        MockProc.get_listener_pid = MagicMock(return_value=5001)
        mgr = ViceInstanceManager(
            port_range_start=19320, port_range_end=19325, max_retries=1,
        )
        inst = mgr.acquire()  # must not raise "PID mismatch"
        assert inst.port == 19320
        mgr.release(inst)

    def test_sudo_child_listener_pid_accepts_wrapper(self, _mock_vice):
        """Sudo-wrapped launch: the wrapper PID itself is also accepted."""
        MockProc, _ = _mock_vice
        MockProc.return_value.pid = 5000
        MockProc.return_value.is_sudo_child = True
        MockProc.return_value.resolve_vice_pid = MagicMock(return_value=None)
        MockProc.get_listener_pid = MagicMock(return_value=5000)
        mgr = ViceInstanceManager(
            port_range_start=19330, port_range_end=19335, max_retries=1,
        )
        inst = mgr.acquire()
        mgr.release(inst)

    def test_sudo_child_pid_mismatch_still_raises(self, _mock_vice):
        """A listener that is neither the wrapper nor the resolved x64sc
        child is still a PID mismatch."""
        MockProc, _ = _mock_vice
        MockProc.return_value.pid = 5000
        MockProc.return_value.is_sudo_child = True
        MockProc.return_value.resolve_vice_pid = MagicMock(return_value=5001)
        MockProc.get_listener_pid = MagicMock(return_value=6000)
        mgr = ViceInstanceManager(
            port_range_start=19340, port_range_end=19345, max_retries=1,
        )
        with pytest.raises(RuntimeError, match="PID mismatch"):
            mgr.acquire()

    def test_sudo_child_no_listener_pid_warns(self, _mock_vice, caplog):
        """listener_pid=None for a sudo'd instance logs a WARNING instead
        of silently skipping verification."""
        import logging

        MockProc, _ = _mock_vice
        MockProc.return_value.pid = 5000
        MockProc.return_value.is_sudo_child = True
        MockProc.get_listener_pid = MagicMock(return_value=None)
        mgr = ViceInstanceManager(
            port_range_start=19350, port_range_end=19355, max_retries=1,
        )
        with caplog.at_level(
            logging.WARNING, logger="c64_test_harness.backends.vice_manager",
        ):
            inst = mgr.acquire()
        mgr.release(inst)
        assert any(
            "skipping PID verification" in rec.getMessage() for rec in caplog.records
        )

    def test_non_sudo_no_listener_pid_does_not_warn(self, _mock_vice, caplog):
        """The warning is scoped to sudo-wrapped launches only."""
        import logging

        MockProc, _ = _mock_vice
        MockProc.get_listener_pid = MagicMock(return_value=None)
        mgr = ViceInstanceManager(
            port_range_start=19360, port_range_end=19365, max_retries=1,
        )
        with caplog.at_level(
            logging.WARNING, logger="c64_test_harness.backends.vice_manager",
        ):
            inst = mgr.acquire()
        mgr.release(inst)
        assert not any(
            "skipping PID verification" in rec.getMessage() for rec in caplog.records
        )

    def test_instance_holds_port_lock(self, _mock_vice):
        mgr = ViceInstanceManager(port_range_start=19000, port_range_end=19010)
        inst = mgr.acquire()
        assert inst._port_lock is not None
        assert inst._port_lock.held
        mgr.release(inst)

    def test_instance_stop_releases_port_lock(self, _mock_vice):
        mgr = ViceInstanceManager(port_range_start=19100, port_range_end=19110)
        inst = mgr.acquire()
        lock = inst._port_lock
        assert lock is not None
        inst.stop()
        assert not lock.held


class TestViceInstance:
    def test_stop_closes_transport_and_process(self):
        proc = MagicMock()
        transport = MagicMock()
        inst = ViceInstance(port=9999, process=proc, transport=transport, managed=True)
        inst.stop()
        transport.close.assert_called_once()
        proc.stop.assert_called_once()

    def test_stop_unmanaged_skips_process(self):
        transport = MagicMock()
        inst = ViceInstance(port=9999, process=None, transport=transport, managed=False)
        inst.stop()
        transport.close.assert_called_once()

    def test_stop_releases_port_lock(self):
        from c64_test_harness.backends.port_lock import PortLock
        transport = MagicMock()
        lock = MagicMock(spec=PortLock)
        inst = ViceInstance(
            port=9999, process=MagicMock(), transport=transport,
            managed=True, _port_lock=lock,
        )
        inst.stop()
        lock.release.assert_called_once()


class TestPortReservationHandover:
    """The OS-level port reservation must be released before VICE starts.

    ``PortAllocator.take_socket`` holds the port bound so nothing else can
    steal it between allocation and launch.  That bind has to be dropped
    *before* ``proc.start()``, or VICE cannot bind the port it was told to
    use and the instance never comes up.

    A mutation run found both ``if reservation is not None`` guards
    unguarded: inverting either left all 21 tests in this module green.
    Asserting only that ``close()`` was called would be weaker than the
    real requirement, so these pin the **ordering** -- which is the part
    that actually makes the handover work.
    """

    @staticmethod
    def _order_tracking_allocator(mgr, order: list[str]):
        """Make the manager's allocator record when it releases a socket."""
        real_take_socket = mgr._allocator.take_socket

        def tracking(port):
            sock = real_take_socket(port)
            if sock is None:
                return None
            wrapper = MagicMock()
            wrapper.close.side_effect = lambda: (
                order.append(f"release:{port}"), sock.close()
            )[0]
            return wrapper

        mgr._allocator.take_socket = tracking

    def test_the_binary_port_reservation_is_released_before_launch(
        self, _mock_vice
    ):
        MockProc, _ = _mock_vice
        mgr = ViceInstanceManager(port_range_start=18400, port_range_end=18405)
        order: list[str] = []
        self._order_tracking_allocator(mgr, order)
        MockProc.return_value.start.side_effect = lambda: order.append("start")

        inst = mgr.acquire()
        try:
            assert "start" in order, "VICE was never started"
            assert f"release:{inst.port}" in order, (
                "the port reservation was never released, so VICE could not "
                "have bound its own monitor port"
            )
            assert order.index(f"release:{inst.port}") < order.index("start"), (
                f"reservation released after launch: {order}"
            )
        finally:
            mgr.release(inst)

    def test_the_text_monitor_reservation_is_released_before_launch(
        self, _mock_vice
    ):
        """The text-monitor port takes the same path and needs the same
        handover; it has its own guard, and its own mutation survived."""
        MockProc, _ = _mock_vice
        mgr = ViceInstanceManager(
            port_range_start=18500, port_range_end=18510,
            enable_text_monitor=True,
        )
        order: list[str] = []
        self._order_tracking_allocator(mgr, order)
        MockProc.return_value.start.side_effect = lambda: order.append("start")

        inst = mgr.acquire()
        try:
            text_port = inst.text_monitor_port
            assert text_port, "no text monitor port was allocated"
            assert f"release:{text_port}" in order, (
                "the text-monitor reservation was never released"
            )
            assert order.index(f"release:{text_port}") < order.index("start"), (
                f"text reservation released after launch: {order}"
            )
        finally:
            mgr.release(inst)


class TestJoyportIoSimulation:
    """The manager forwards the per-port option and releases only the
    attached ports, then resumes (#558)."""

    @pytest.mark.parametrize("value,released", [
        (True, [1, 2]), ((2,), [2]), ((1,), [1]), ((1, 2), [1, 2]), (False, []),
    ])
    def test_forwarded_and_released_per_port(self, _mock_vice, value, released):
        MockProc, MockTrans = _mock_vice
        mgr = ViceInstanceManager(
            port_range_start=18300, port_range_end=18305,
            config=ViceConfig(joyport_io_simulation=value),
        )
        mgr.release(mgr.acquire())
        assert MockProc.call_args[0][0].joyport_io_simulation == ViceConfig(
            joyport_io_simulation=value).joyport_io_simulation
        tr = MockTrans.return_value
        assert [c.args for c in tr.inject_joystick.call_args_list] == [
            (p, 0) for p in released
        ]
        names = [c[0] for c in tr.method_calls if c[0] in ("inject_joystick", "resume")]
        if released:
            # every release first, then exactly one resume, last
            assert names == ["inject_joystick"] * len(released) + ["resume"]
        else:
            assert names == []

    def test_missing_device_is_not_retried(self, _mock_vice):
        MockProc, MockTrans = _mock_vice
        MockTrans.return_value.inject_joystick.side_effect = (
            ViceJoyportNotAttachedError("no device")
        )
        mgr = ViceInstanceManager(
            port_range_start=18310, port_range_end=18315, max_retries=3,
            config=ViceConfig(joyport_io_simulation=(2,)),
        )
        with pytest.raises(ViceJoyportNotAttachedError):
            mgr.acquire()
        assert MockProc.return_value.start.call_count == 1
        MockProc.return_value.stop.assert_called()


class TestConfigForwarding:
    """The manager hands each instance the caller's whole ``ViceConfig``
    except what it owns (#630)."""

    #: Fields the manager sets itself; everything else must arrive unchanged.
    MANAGER_OWNED = {"port", "text_monitor_port"}

    @staticmethod
    def _non_default_config() -> ViceConfig:
        import dataclasses
        base = ViceConfig()
        overrides = {}
        for f in dataclasses.fields(ViceConfig):
            v = getattr(base, f.name)
            if f.name in ("port", "text_monitor_port"):
                continue
            if f.name == "joyport_io_simulation":
                overrides[f.name] = (2,)
            elif f.name == "extra_args":
                overrides[f.name] = ["-x", "-y"]
            elif f.name == "env":
                overrides[f.name] = {"K": "V"}
            elif f.name == "disk_image":
                overrides[f.name] = object()
            elif f.name == "ethernet_mac":
                overrides[f.name] = b"\x02\x00\x00\x00\x00\x09"
            elif f.name == "run_as_root":
                overrides[f.name] = False
            elif isinstance(v, bool):
                overrides[f.name] = not v
            elif isinstance(v, int):
                overrides[f.name] = v + 7
            elif isinstance(v, str):
                overrides[f.name] = v + "x-" + f.name
            elif v is None:
                overrides[f.name] = 3 if "mode" in f.name or f.name in (
                    "seed", "soundvolume") else "p-" + f.name
        return dataclasses.replace(base, **overrides)

    def test_every_unowned_field_arrives_unchanged(self, _mock_vice):
        import dataclasses
        MockProc, _ = _mock_vice
        cfg = self._non_default_config()
        mgr = ViceInstanceManager(
            port_range_start=18400, port_range_end=18405, config=cfg,
        )
        mgr.release(mgr.acquire())
        got = MockProc.call_args[0][0]
        checked = []
        for f in dataclasses.fields(ViceConfig):
            if f.name in self.MANAGER_OWNED:
                continue
            assert getattr(got, f.name) == getattr(cfg, f.name), f.name
            # a planted value equal to the default would prove nothing
            assert getattr(cfg, f.name) != getattr(ViceConfig(), f.name), f.name
            checked.append(f.name)
        # the previously dropped ten are among them, with non-default values
        for name in ("load_user_config", "soundvolume", "event_snapshot_mode",
                     "event_snapshot_dir", "event_image_include", "seed",
                     "sound_record_driver", "sound_record_file",
                     "exit_screenshot", "run_as_root"):
            assert name in checked
            assert getattr(cfg, name) != getattr(ViceConfig(), name), name

    def test_manager_owned_fields_and_extra_args_copy(self, _mock_vice):
        MockProc, _ = _mock_vice
        cfg = ViceConfig(port=1111, text_monitor_port=2222, extra_args=["-a"])
        mgr = ViceInstanceManager(
            port_range_start=18410, port_range_end=18415, config=cfg,
        )
        mgr.release(mgr.acquire())
        got = MockProc.call_args[0][0]
        assert got.port == 18410
        assert got.text_monitor_port == 0
        assert got.extra_args == ["-a"] and got.extra_args is not cfg.extra_args
        assert cfg.port == 1111


class TestHeadlessSidConfigBase:
    """``headless_sid_config(base=)`` keeps every field of *base* except
    the sound ones it sets."""

    SOUND_OWNED = {"sound", "sounddev", "soundarg", "soundrate",
                   "soundoutput", "soundvolume"}

    def test_every_other_field_survives(self, tmp_path):
        import dataclasses
        from c64_test_harness.backends.vice_lifecycle import headless_sid_config
        base = TestConfigForwarding._non_default_config()
        got = headless_sid_config(tmp_path / "a.wav", base=base, silent=False)
        assert got.sounddev == "wav" and got.sound is True
        assert got.soundvolume is None
        assert got.extra_args == base.extra_args
        assert got.extra_args is not base.extra_args
        for f in dataclasses.fields(ViceConfig):
            if f.name in self.SOUND_OWNED:
                continue
            assert getattr(base, f.name) != getattr(ViceConfig(), f.name) or \
                f.name in ("port", "text_monitor_port"), f.name
            assert getattr(got, f.name) == getattr(base, f.name), f.name

    def test_silent_with_recording_fields_is_refused(self, tmp_path):
        from c64_test_harness.backends.vice_lifecycle import headless_sid_config
        base = ViceConfig(sound_record_driver="wav", sound_record_file="r.wav")
        with pytest.raises(ValueError, match="sound_record"):
            headless_sid_config(tmp_path / "a.wav", base=base)
        got = headless_sid_config(tmp_path / "a.wav", base=base, silent=False)
        assert (got.sound_record_driver, got.sound_record_file) == ("wav", "r.wav")
        assert headless_sid_config(tmp_path / "b.wav").soundvolume == 0
