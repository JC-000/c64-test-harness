"""``power_cycle_via_menu`` (#639) against the fake Remote Menu; no device, no real waits.

The REST side is a scripted stand-in for the client (``host``, ``timeout``,
``get_info``) driven by a fake clock, or for the grade tests a real
``Ultimate64Client`` whose ``get_info`` is that script; the telnet side is
``remote_menu_fake.FakeUltimate``.
"""
from __future__ import annotations

import dataclasses
import gc
import time
import urllib.error
import urllib.parse
import weakref
from unittest.mock import patch

import pytest

from c64_test_harness.backends import device_lock as dl
from c64_test_harness.backends import ultimate64_helpers as helpers
from c64_test_harness.backends import ultimate64_remote_menu as rm
from c64_test_harness.backends import ultimate64_temp_gc as gc_mod
from c64_test_harness.backends.device_lock import DeviceLock
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64AuthError,
    Ultimate64Client,
    Ultimate64TimeoutError,
)
from c64_test_harness.backends.ultimate64_temp_gc import TempGCResult
from c64_test_harness.backends.ultimate64_time import (
    TimeZoneDeviceChangedError,
    save_time_zone_to_flash,
)
from remote_menu_fake import FakeUltimate
from test_device_time_zone import _FakeDevice, _resp

FAST = rm.RemoteMenuTiming(
    connect_timeout=1.0, first_byte_timeout=0.5, idle_gap=0.03, max_drain=2.0,
    poll_interval=0.01, first_probe_delay=0.01)

UID = "AABBCC"

#: 3.15a, U64 == 2: the category holds Power OFF directly above Power Cycle.
MACHINE = ["Reset C64", "Reboot C64", "Reboot (Clr Mem)", "Power OFF", "Power Cycle",
           "Save REU Memory"]
#: The U64 Elite's: no Power Cycle item.
ELITE = [a for a in MACHINE if a != "Power Cycle"]

UP_ = "up"
DOWN_ = "down"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Rest:
    """``get_info`` follows *script*, one step per call; the last step repeats.

    A step is ``"up"`` (answers with *uid*), ``"down"`` (times out), a dict
    (answers with it) or an exception instance (raised).
    """

    def __init__(self, script, *, uid: str = UID, clock: Clock) -> None:
        self.host = "127.0.0.1"
        self.timeout = 10.0
        self.script = list(script)
        self.uid = uid
        self.clock = clock
        self.calls = 0
        self.timeouts: list[float] = []

    def regrade_after_power_cycle(self, info, **kw) -> None:
        pass

    def get_info(self) -> dict:
        step = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        self.timeouts.append(self.timeout)
        if step == DOWN_:
            self.clock.sleep(self.timeout)
            raise Ultimate64TimeoutError("timed out")
        if step == UP_:
            return {"unique_id": self.uid}
        if isinstance(step, BaseException):
            raise step
        return step


#: before the cycle, still up once, gone, back
CYCLE = [UP_, UP_, DOWN_, DOWN_, DOWN_, UP_]


@pytest.fixture
def held(tmp_path):
    lock = DeviceLock("127.0.0.1", lock_dir=tmp_path / "locks", heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    yield lock
    lock.release()


@pytest.fixture
def make():
    fakes = []

    def _make(script=CYCLE, *, categories=None, **kw):
        fake = FakeUltimate(
            task_categories={"C64 Machine": MACHINE} if categories is None else categories,
            **kw)
        host, port = fake.start()
        fakes.append(fake)
        menu = rm.Ultimate64RemoteMenu(host, port=port, timing=FAST, connector=fake.connector)
        clock = Clock()
        rest = Rest(script, clock=clock)
        rest.port = port

        def cycle(**more):
            return rm.power_cycle_via_menu(
                rest, menu=menu, sleep=clock.sleep, clock=clock, **more)

        return fake, rest, cycle

    yield _make
    for f in fakes:
        f.stop()


def _sessions(fake) -> list:
    """The fake's sessions once each has read everything sent to it and ended."""
    deadline = time.monotonic() + 30
    while not all(s.ended for s in fake.sessions):
        assert time.monotonic() < deadline, "a fake session never ended"
        time.sleep(0.01)
    return fake.sessions


def _keys(fake) -> list[str]:
    return [k for s in _sessions(fake) for k in s.keys]


def _commits(fake) -> list[str]:
    return [c for s in _sessions(fake) for c, _ in s.commits]


@pytest.mark.parametrize("category,framed", [("C64 Machine", False), ("Power & Reset", True)])
def test_cycle_presses_power_cycle_once_and_returns_after_the_same_device_is_back(
        make, held, category, framed):
    fake, rest, cycle = make(categories={category: MACHINE}, framed=framed)
    res = cycle()
    assert _commits(fake) == [f"{category}/Power Cycle"]
    assert _keys(fake).count("ENTER") == 1
    assert (res.unique_id, res.category) == (UID, category)
    assert res.outage_seconds > 0
    assert rest.calls == len(CYCLE)
    assert rest.timeout == 10.0, "the client's timeout was not put back"
    assert max(rest.timeouts[1:]) < 10.0, "polls must not use the long timeout"


def test_without_the_lock_nothing_is_contacted(make):
    fake, rest, cycle = make()
    with pytest.raises(rm.RemoteMenuLockError, match="DeviceLock"):
        cycle()
    assert rest.calls == 0
    assert fake.connect_attempts == 0


def test_a_menu_for_another_host_is_refused_before_contact(make, held):
    fake, rest, cycle = make()
    rest.host = "192.0.2.1"
    with pytest.raises(ValueError, match="192.0.2.1"):
        cycle()
    assert rest.calls == 0
    assert fake.connect_attempts == 0


def test_no_unique_id_refuses_before_any_key(make, held):
    fake, rest, cycle = make([{"product": "x"}])
    with pytest.raises(rm.PowerCycleIdentityError) as e:
        cycle()
    assert not e.value.enter_sent
    assert fake.connect_attempts == 0


@pytest.mark.parametrize("categories", [{"C64 Machine": ELITE}, {}],
                         ids=["elite-shaped", "no-such-category"])
def test_a_menu_without_power_cycle_is_not_found_and_nothing_is_entered(
        make, held, categories):
    fake, rest, cycle = make(categories=categories)
    with pytest.raises(rm.PowerCycleItemNotFoundError, match="Power Cycle") as e:
        cycle()
    assert not e.value.enter_sent
    assert _commits(fake) == []
    assert "ENTER" not in _keys(fake)
    if not categories:
        assert "RIGHT" not in _keys(fake)
    assert all(s.closed_by_client for s in _sessions(fake))


@pytest.mark.parametrize("unreadable", ["Power OFF", "Power Cycle"])
def test_an_unreadable_highlight_refuses_without_enter(make, held, unreadable):
    fake, rest, cycle = make(unreadable_items=(unreadable,))
    with pytest.raises(rm.PowerCycleHighlightError) as e:
        cycle()
    assert not e.value.enter_sent
    assert _commits(fake) == []
    assert "ENTER" not in _keys(fake)


def test_a_highlight_reading_another_item_at_the_last_look_refuses(make, held, monkeypatch):
    """The walk claims it arrived while the screen still marks another item."""
    fake, rest, cycle = make()
    real = rm.Ultimate64RemoteMenu._highlight

    def lying(self, sess, label, what):
        if label == "Power Cycle":
            return self._view(sess).menu   # no key moved: "Reset C64" stays marked
        return real(self, sess, label, what)

    monkeypatch.setattr(rm.Ultimate64RemoteMenu, "_highlight", lying)
    with pytest.raises(rm.PowerCycleHighlightError, match="Reset C64"):
        cycle()
    assert _commits(fake) == []
    assert "ENTER" not in _keys(fake)


def test_a_failed_send_of_the_enter_says_it_may_have_gone(make, held, monkeypatch):
    fake, rest, cycle = make()
    real = rm._Session.send

    def breaking(self, key):
        if key == "ENTER":
            raise rm.RemoteMenuConnectError("sending ENTER failed")
        real(self, key)

    monkeypatch.setattr(rm._Session, "send", breaking)
    with pytest.raises(rm.RemoteMenuConnectError) as e:
        cycle()
    assert e.value.enter_sent
    assert rest.calls == 1


def test_rest_never_stopping_is_not_proven_and_enter_is_not_resent(make, held):
    fake, rest, cycle = make([UP_])
    with pytest.raises(rm.PowerCycleNotProvenError) as e:
        cycle()
    assert e.value.enter_sent
    assert _keys(fake).count("ENTER") == 1
    assert rest.timeout == 10.0


def test_one_lost_poll_does_not_prove_a_cycle(make, held):
    fake, rest, cycle = make([UP_, DOWN_, UP_])
    with pytest.raises(rm.PowerCycleNotProvenError):
        cycle()


def test_an_http_error_is_an_answer_not_an_outage(make, held):
    fake, rest, cycle = make([UP_, Ultimate64AuthError("403", status=403)])
    with pytest.raises(rm.PowerCycleNotProvenError):
        cycle()


def test_a_device_that_does_not_come_back_times_out(make, held):
    fake, rest, cycle = make([UP_, DOWN_])
    with pytest.raises(rm.PowerCycleNoReturnError) as e:
        cycle(timeout=30.0)
    assert e.value.enter_sent
    assert _keys(fake).count("ENTER") == 1
    assert rest.timeout == 10.0


@pytest.mark.parametrize("back", [{"unique_id": "FFFFFF"}, {"product": "x"}],
                         ids=["another-id", "no-id"])
def test_another_identity_after_the_cycle_is_refused(make, held, back):
    fake, rest, cycle = make([UP_, DOWN_, DOWN_, back])
    with pytest.raises(rm.PowerCycleIdentityError) as e:
        cycle()
    assert e.value.enter_sent


def test_the_allowlist_names_power_cycle_and_nothing_else():
    assert set(rm.POWER_CYCLE_ITEMS) == {
        ("C64 Machine", "Power Cycle"), ("Power & Reset", "Power Cycle")}


@pytest.mark.parametrize("category", ["C64 Machine", "Power & Reset"])
@pytest.mark.parametrize("item", ["Power OFF", "Power Cycle", "Reboot C64"])
def test_run_task_still_refuses_those_categories(make, held, category, item):
    fake, rest, cycle = make(categories={category: MACHINE})
    menu = rm.Ultimate64RemoteMenu("127.0.0.1", connector=fake.connector, timing=FAST)
    with pytest.raises(rm.RemoteMenuNotFoundError, match="TASK_CATEGORIES"):
        menu.run_task(category, item)
    assert fake.connect_attempts == 0


@pytest.mark.parametrize("names", [(), ("Power OFF",)])
def test_the_helper_never_enters_on_anything_but_power_cycle(make, held, names):
    """A category holding Power OFF and no exact "Power Cycle" is not used."""
    items = ["Reset C64", "Power OFF", "Power Cycle now", *names]
    fake, rest, cycle = make(categories={"C64 Machine": items})
    with pytest.raises(rm.PowerCycleItemNotFoundError):
        cycle()
    assert _commits(fake) == []
    assert "ENTER" not in _keys(fake)


def test_package_root_exports():
    import c64_test_harness as pkg

    for name in ("power_cycle_via_menu", "PowerCycleResult", "PowerCycleError",
                 "PowerCycleItemNotFoundError", "PowerCycleHighlightError",
                 "PowerCycleNotProvenError", "PowerCycleNoReturnError",
                 "PowerCycleIdentityError"):
        assert getattr(pkg, name) is getattr(rm, name)
        assert name in pkg.__all__


# ---------------------------------------------------------------- after the restart: the client's grade

V_SAFE = {"unique_id": UID, "firmware_version": "3.15a", "product": "Ultimate 64"}
V_LEAKY = {"unique_id": UID, "firmware_version": "1.1.0", "product": "C64 Ultimate"}


class ScriptedClient(Ultimate64Client):
    """A real client whose ``GET /v1/info`` follows a :class:`Rest` script."""

    def __init__(self, rest: Rest, **kw) -> None:
        self.rest = rest
        super().__init__("127.0.0.1", **kw)

    def get_info(self) -> dict:
        self.rest.timeout = self.timeout
        return self.rest.get_info()


def _scripted(make, script, **kw):
    """``(client, cycle)``: the first script step answers the construction probe."""
    fake, rest, _ = make(script)
    client = ScriptedClient(rest, **kw)
    menu = rm.Ultimate64RemoteMenu(
        "127.0.0.1", port=rest.port, timing=FAST, connector=fake.connector)

    def cycle(**more):
        return rm.power_cycle_via_menu(
            client, menu=menu, sleep=rest.clock.sleep, clock=rest.clock, **more)

    return client, cycle


def _cycle_script(before, after):
    return [before, before, before, DOWN_, DOWN_, after]


def _dirty_ledger(client):
    ledger = client._temp_ledger
    ledger.pending = 3
    ledger.armed_pending = True
    ledger.blocked = "FTP refused"
    ledger.ftp_enable_attempted = True
    ledger.swept_epoch = ledger.current_epoch()
    return ledger


@pytest.fixture
def no_ftp(monkeypatch):
    """The lock release drains armed clients; keep it off the network."""
    monkeypatch.setattr(gc_mod, "gc_temp_folder", lambda host, **kw: TempGCResult(host=host))
    monkeypatch.setattr(ScriptedClient, "gc_temp_folder",
                        lambda self, **kw: TempGCResult(host=self.host))


def test_a_cycle_onto_leak_prone_firmware_arms_the_client(make, held, no_ftp):
    client, cycle = _scripted(make, _cycle_script(V_SAFE, V_LEAKY))
    assert (client.temp_hygiene_armed, client.write_mem_query_threshold) == (False, 48)
    ledger = _dirty_ledger(client)
    client._own_temp_attachments = 3
    helpers._CPU_SPEED_PRESETS_CACHE[client] = (" 1",)
    helpers._SID_ADDRESS_CHOICES_CACHE[client] = ("Unmapped",)
    cycle()
    assert client.temp_hygiene_armed
    assert client.write_mem_query_threshold == 128
    assert client.cached_capabilities.firmware_version == "1.1.0"
    assert client not in helpers._CPU_SPEED_PRESETS_CACHE
    assert client not in helpers._SID_ADDRESS_CHOICES_CACHE
    # the device's ledger reads as a new process would see it
    assert (ledger.pending, ledger.blocked, ledger.ftp_enable_attempted) == (0, None, False)
    assert not ledger.armed_pending
    assert ledger.handover_sweep_due()
    assert client._own_pending_temp_attachments() == 0


def test_a_cycle_onto_post_safe_firmware_disarms_the_client(make, held, no_ftp):
    client, cycle = _scripted(make, _cycle_script(V_LEAKY, V_SAFE))
    assert (client.temp_hygiene_armed, client.write_mem_query_threshold) == (True, 128)
    cycle()
    assert (client.temp_hygiene_armed, client.write_mem_query_threshold) == (False, 48)


def test_a_cycle_keeps_a_threshold_pinned_by_the_caller(make, held, no_ftp):
    client, cycle = _scripted(
        make, _cycle_script(V_SAFE, V_LEAKY)[1:], write_mem_query_threshold=64)
    cycle()
    assert client.write_mem_query_threshold == 64
    assert client.temp_hygiene_armed


def test_a_low_poke_is_refused_again_on_the_new_grade(make, held, no_ftp):
    client, cycle = _scripted(make, _cycle_script(V_SAFE, V_LEAKY))
    client.WRITE_MEM_QUERY_THRESHOLD = 32
    assert client.write_mem_query_threshold == 32
    cycle()
    assert client.write_mem_query_threshold == 128


def test_a_low_poke_over_a_pinned_threshold_is_judged_again_too(make, held, no_ftp):
    client, cycle = _scripted(
        make, _cycle_script(V_SAFE, V_LEAKY), write_mem_query_threshold=64)
    assert client.capabilities.writemem_post_safe is True
    client.WRITE_MEM_QUERY_THRESHOLD = 32
    assert client.write_mem_query_threshold == 32
    cycle()
    assert client.write_mem_query_threshold == 128


@pytest.mark.parametrize("script,error", [
    ([V_SAFE, V_SAFE, V_SAFE], rm.PowerCycleNotProvenError),
    ([V_SAFE, V_SAFE, DOWN_], rm.PowerCycleNoReturnError),
    ([V_SAFE, V_SAFE, DOWN_, DOWN_, {"unique_id": "FFFFFF"}], rm.PowerCycleIdentityError),
    ([V_SAFE, V_SAFE, DOWN_, DOWN_, Ultimate64AuthError("403", status=403)],
     rm.PowerCycleAuthError),
], ids=["not-proven", "no-return", "other-device", "auth"])
def test_an_unconfirmed_restart_leaves_the_client_armed_until_it_is_graded(
        make, held, no_ftp, script, error):
    client, cycle = _scripted(make, script)
    ledger = client._temp_ledger
    ledger.pending = 2
    ledger.swept_epoch = ledger.current_epoch()
    with pytest.raises(error):
        cycle(timeout=30.0, outage_timeout=10.0)
    assert client.temp_hygiene_armed
    assert client._leak_prone_grade()
    assert client.write_mem_query_threshold == 128
    assert ledger.pending == 2, "nothing shows /Temp was emptied"
    assert ledger.handover_sweep_due()
    # the next upload asks the device before deciding; a grade merely read
    # through the property does not settle it
    client.rest.script = [V_SAFE]
    assert client.capabilities.writemem_post_safe is True
    assert client.temp_hygiene_armed
    assert client._leak_prone_grade()
    client._saw_successful_request = True
    client._maybe_reprobe_capabilities()
    assert not client.temp_hygiene_armed
    assert ledger.pending == 2


def test_an_unconfirmed_client_stays_armed_while_the_device_is_silent(make, held, no_ftp):
    client, cycle = _scripted(make, [V_SAFE, V_SAFE, DOWN_])
    with pytest.raises(rm.PowerCycleNoReturnError):
        cycle(timeout=30.0)
    client._maybe_reprobe_capabilities()
    assert client.temp_hygiene_armed


def test_a_refusal_before_the_enter_changes_nothing_on_the_client(make, held, no_ftp):
    fake, rest, _ = make([V_SAFE], categories={})
    client = ScriptedClient(rest)
    menu = rm.Ultimate64RemoteMenu(
        "127.0.0.1", port=rest.port, timing=FAST, connector=fake.connector)
    with pytest.raises(rm.PowerCycleItemNotFoundError):
        rm.power_cycle_via_menu(client, menu=menu)
    assert not client.temp_hygiene_armed
    assert client.write_mem_query_threshold == 48


# ---------------------------------------------------------------- what counts as an outage


@pytest.mark.parametrize("script", [
    [UP_, DOWN_, UP_, DOWN_, UP_],
    [UP_, DOWN_, Ultimate64AuthError("403", status=403), DOWN_, UP_],
], ids=["answer-between", "http-error-between"])
def test_two_lost_polls_must_be_in_a_row(make, held, script):
    fake, rest, cycle = make(script)
    with pytest.raises(rm.PowerCycleNotProvenError):
        cycle()


def test_a_socket_error_is_an_unanswered_poll(make, held):
    fake, rest, cycle = make([UP_, OSError("no route"), OSError("no route"),
                              OSError("still"), UP_])
    assert cycle().unique_id == UID


def test_outage_seconds_runs_from_the_first_unanswered_poll(make, held):
    fake, rest, cycle = make()
    # three unanswered 1.5 s polls, then one answered; 0.5 s before each but the first
    assert cycle().outage_seconds == pytest.approx(1.5 + 0.5 + 1.5 + 0.5 + 1.5 + 0.5)


def test_a_client_timeout_below_the_probe_timeout_is_kept(make, held):
    fake, rest, cycle = make()
    rest.timeout = 1.0
    cycle()
    assert set(rest.timeouts) == {1.0}


def test_the_session_stays_open_until_the_outage_is_seen(make, held, monkeypatch):
    fake, rest, cycle = make()
    closed_at = []
    real = rm._Session.close

    def closing(self):
        closed_at.append(rest.calls)
        real(self)

    monkeypatch.setattr(rm._Session, "close", closing)
    cycle()
    assert closed_at == [4]


@pytest.mark.parametrize("error", [401, 403])
def test_an_auth_failure_after_the_restart_stops_at_once_and_names_the_password(
        make, held, error):
    fake, rest, cycle = make(
        [UP_, DOWN_, DOWN_, Ultimate64AuthError(str(error), status=error)])
    with pytest.raises(rm.PowerCycleAuthError, match="Network Password") as e:
        cycle()
    assert e.value.enter_sent
    assert "answered" in str(e.value)
    assert rest.calls == 4, "it must not keep polling"


def test_no_return_mentions_another_address(make, held):
    fake, rest, cycle = make([UP_, DOWN_])
    with pytest.raises(rm.PowerCycleNoReturnError, match="another address"):
        cycle(timeout=30.0)


# ---------------------------------------------------------------- the last look and the menu checks


def test_a_late_redraw_moving_the_highlight_to_power_off_refuses(make, held, monkeypatch):
    """A redraw that arrives after the walk must be read before the ENTER."""
    fake, rest, _ = make()
    clock = Clock()
    rest.clock = clock
    menu = rm.Ultimate64RemoteMenu(
        "127.0.0.1", port=rest.port, connector=fake.connector,
        timing=dataclasses.replace(FAST, idle_gap=0.5))
    real = rm.Ultimate64RemoteMenu._highlight

    def then_move(self, sess, label, what):
        box = real(self, sess, label, what)
        if label == "Power Cycle":
            sess.send("UP")   # not drained: the redraw is still on its way
        return box

    monkeypatch.setattr(rm.Ultimate64RemoteMenu, "_highlight", then_move)
    with pytest.raises(rm.PowerCycleHighlightError, match="Power OFF"):
        rm.power_cycle_via_menu(rest, menu=menu, sleep=clock.sleep, clock=clock)
    assert _commits(fake) == []
    assert "ENTER" not in _keys(fake)


def test_a_popup_at_the_last_look_refuses(make, held, monkeypatch):
    fake, rest, cycle = make()
    real_view = rm.Ultimate64RemoteMenu._view
    real = rm.Ultimate64RemoteMenu._highlight
    arrived = []

    def mark(self, sess, label, what):
        box = real(self, sess, label, what)
        arrived.append(label == "Power Cycle")
        return box

    def view(self, sess):
        v = real_view(self, sess)
        return dataclasses.replace(v, popup=object()) if any(arrived) else v

    monkeypatch.setattr(rm.Ultimate64RemoteMenu, "_highlight", mark)
    monkeypatch.setattr(rm.Ultimate64RemoteMenu, "_view", view)
    with pytest.raises(rm.PowerCycleHighlightError):
        cycle()
    assert "ENTER" not in _keys(fake)


def test_both_categories_at_once_is_not_found(make, held):
    fake, rest, cycle = make(categories={"C64 Machine": MACHINE, "Power & Reset": MACHINE})
    with pytest.raises(rm.PowerCycleItemNotFoundError):
        cycle()
    assert "RIGHT" not in _keys(fake)


def test_two_power_cycle_items_are_not_found(make, held):
    fake, rest, cycle = make(categories={"C64 Machine": [*MACHINE, "Power Cycle"]})
    with pytest.raises(rm.PowerCycleItemNotFoundError):
        cycle()
    assert "ENTER" not in _keys(fake)


def test_a_category_that_opens_no_submenu_stops(make, held):
    fake, rest, cycle = make(task_right_ignored=True)
    with pytest.raises(rm.RemoteMenuNavigationError, match="opened no submenu"):
        cycle()
    assert "ENTER" not in _keys(fake)


# ---------------------------------------------------------------- dry run


def test_dry_run_reads_the_item_and_sends_no_enter(make, held):
    fake, rest, cycle = make()
    res = cycle(dry_run=True)
    assert (res.dry_run, res.category, res.unique_id) == (True, "C64 Machine", UID)
    assert res.outage_seconds == 0.0
    assert rest.calls == 1, "nothing to wait for"
    assert "ENTER" not in _keys(fake)
    assert _commits(fake) == []
    assert all(s.closed_by_client for s in _sessions(fake))


def test_a_real_cycle_is_not_a_dry_run(make, held):
    fake, rest, cycle = make()
    assert cycle().dry_run is False


@pytest.mark.parametrize("kw,error", [
    ({"categories": {"C64 Machine": ELITE}}, rm.PowerCycleItemNotFoundError),
    ({"categories": {}}, rm.PowerCycleItemNotFoundError),
    ({"unreadable_items": ("Power Cycle",)}, rm.PowerCycleHighlightError),
    ({"unreadable_items": ("Power OFF",)}, rm.PowerCycleHighlightError),
    ({"task_right_ignored": True}, rm.RemoteMenuNavigationError),
], ids=["no-item", "no-category", "unreadable-cycle", "unreadable-off", "no-submenu"])
def test_dry_run_refusals_send_no_enter_and_close(make, held, kw, error):
    fake, rest, cycle = make(**kw)
    with pytest.raises(error):
        cycle(dry_run=True)
    assert "ENTER" not in _keys(fake)
    assert all(s.closed_by_client for s in _sessions(fake))


def test_dry_run_leaves_the_client_grade_alone(make, held, no_ftp):
    client, cycle = _scripted(make, [V_SAFE])
    ledger = _dirty_ledger(client)
    cycle(dry_run=True)
    assert client.write_mem_query_threshold == 48
    assert (ledger.pending, ledger.blocked) == (3, "FTP refused")


def test_package_root_exports_the_auth_error():
    import c64_test_harness as pkg

    assert pkg.PowerCycleAuthError is rm.PowerCycleAuthError
    assert "PowerCycleAuthError" in pkg.__all__


# ---------------------------------------------------------------- drains while a restart is unconfirmed

#: A leak-prone device that is not the one that was cycled.
V_OTHER = {"unique_id": "FFFFFF", "firmware_version": "1.1.0", "product": "C64 Ultimate"}


@pytest.fixture
def ftp(monkeypatch):
    """Every ``/Temp`` sweep the real ``gc_temp_folder`` starts, as hosts."""
    connects: list[str] = []

    class RecordingFTP:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def connect(self, host, port, timeout=None):
            connects.append(host)

        def login(self, *a):
            pass

        def cwd(self, path):
            pass

        def nlst(self):
            return []

    monkeypatch.setattr(gc_mod, "FTP", RecordingFTP)
    return connects


@pytest.fixture
def default_held(tmp_path, monkeypatch):
    """The lock in the default lock dir, so ``close()`` sees it held."""
    # earlier tests' clients must not drain on this test's release
    monkeypatch.setattr(dl, "_RELEASE_CALLBACKS", {})
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    lock = DeviceLock("127.0.0.1", heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    yield lock
    if lock.held:
        lock.release()


def _leave(how, client, lock):
    if how == "close":
        client.close()
    else:
        lock.release()


def _failed_cycle(make, before, script, error, *, leaked):
    client, cycle = _scripted(make, script)
    assert client.cached_capabilities.firmware_version == before["firmware_version"]
    if leaked:
        client._count_temp_attachments(1, armed=True)
    with pytest.raises(error):
        cycle(timeout=30.0, outage_timeout=10.0)
    return client, cycle


_FAILURES = [
    (V_SAFE, _cycle_script(V_SAFE, V_OTHER), rm.PowerCycleIdentityError, V_OTHER),
    (V_LEAKY, [V_LEAKY], rm.PowerCycleNotProvenError, V_SAFE),
    (V_SAFE, [V_SAFE, V_SAFE, DOWN_], rm.PowerCycleNoReturnError, DOWN_),
]
_FAILURE_IDS = ["other-device", "not-proven-then-post-safe", "no-return"]


@pytest.mark.parametrize("how", ["close", "release"])
@pytest.mark.parametrize("leaked", [False, True], ids=["clean", "leaked"])
@pytest.mark.parametrize("before,script,error,answers", _FAILURES, ids=_FAILURE_IDS)
def test_an_unconfirmed_restart_is_not_swept_on_the_way_out(
        make, default_held, ftp, before, script, error, answers, leaked, how):
    client, _ = _failed_cycle(make, before, script, error, leaked=leaked)
    pending = client._temp_ledger.pending
    client.rest.script = [answers]
    asked = client.rest.calls
    _leave(how, client, default_held)
    assert ftp == []
    assert client.rest.calls > asked, "it must ask who is there first"
    assert client._temp_ledger.pending == pending


@pytest.mark.parametrize("leaked", [False, True], ids=["clean", "leaked"])
@pytest.mark.parametrize("other", [V_OTHER, dict(V_SAFE, unique_id="FFFFFF")],
                         ids=["leaky", "post-safe"])
def test_the_skipped_sweep_says_why(make, default_held, ftp, caplog, other, leaked):
    client, _ = _failed_cycle(
        make, V_SAFE, _cycle_script(V_SAFE, other), rm.PowerCycleIdentityError,
        leaked=leaked)
    client.close()
    assert ftp == []
    assert any(
        r.levelname == "WARNING" and "not sweeping" in r.getMessage()
        and "FFFFFF" in r.getMessage() for r in caplog.records)


def test_a_client_that_never_probed_still_knows_which_device_it_cycled(
        make, default_held, ftp):
    client, cycle = _scripted(make, [V_LEAKY], write_mem_query_threshold=64)
    with pytest.raises(rm.PowerCycleNotProvenError):
        cycle(outage_timeout=10.0)
    client.close()
    assert ftp == ["127.0.0.1"]


@pytest.mark.parametrize("how", ["close", "release"])
@pytest.mark.parametrize("leaked", [False, True], ids=["clean", "leaked"])
def test_the_same_device_still_arming_is_swept(make, default_held, ftp, leaked, how):
    client, _ = _failed_cycle(
        make, V_LEAKY, [V_LEAKY], rm.PowerCycleNotProvenError, leaked=leaked)
    _leave(how, client, default_held)
    assert ftp == ["127.0.0.1"]


@pytest.mark.parametrize("how", ["close", "release"])
def test_the_same_device_now_post_safe_is_not_swept(make, default_held, ftp, how):
    client, _ = _failed_cycle(
        make, V_LEAKY, [V_LEAKY], rm.PowerCycleNotProvenError, leaked=True)
    client.rest.script = [V_SAFE]
    _leave(how, client, default_held)
    assert ftp == []


def test_an_upload_probe_finding_it_post_safe_leaves_no_orphan_sweep(
        make, default_held, ftp):
    client, _ = _failed_cycle(
        make, V_LEAKY, [V_LEAKY], rm.PowerCycleNotProvenError, leaked=True)
    client.rest.script = [V_SAFE]
    client._saw_successful_request = True
    client._maybe_reprobe_capabilities()
    default_held.release()
    assert ftp == []


def test_an_upload_probe_reaching_another_device_does_not_license_the_drain(
        make, default_held, ftp):
    client, _ = _failed_cycle(
        make, V_SAFE, _cycle_script(V_SAFE, V_OTHER), rm.PowerCycleIdentityError,
        leaked=False)
    client._saw_successful_request = True
    client._maybe_reprobe_capabilities()
    client.close()
    default_held.release()
    assert ftp == []


def test_a_second_failed_cycle_keeps_the_first_identity(make, default_held, ftp):
    client, cycle = _failed_cycle(
        make, V_SAFE, _cycle_script(V_SAFE, V_OTHER), rm.PowerCycleIdentityError,
        leaked=False)
    client.rest.script = [V_OTHER]
    client.rest.calls = 0
    with pytest.raises(rm.PowerCycleNotProvenError):
        cycle(outage_timeout=10.0)
    client.close()
    default_held.release()
    assert ftp == []


def test_no_orphan_sweep_after_the_client_is_gone(make, default_held, ftp):
    client, cycle = _failed_cycle(
        make, V_LEAKY, [V_LEAKY], rm.PowerCycleNotProvenError, leaked=True)
    gone = weakref.ref(client)
    del client, cycle
    gc.collect()
    assert gone() is None
    default_held.release()
    assert ftp == []


def test_a_time_zone_save_that_meets_another_device_sends_it_only_identity_reads(
        make, tmp_path, monkeypatch, ftp):
    """The whole path: the save, the real power cycle as its restart, then the
    caller's close and lock release."""
    monkeypatch.setattr(dl, "_RELEASE_CALLBACKS", {})
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    fake, rest, _ = make()
    dev = _FakeDevice(uid=UID)
    clock = Clock()
    down = [2]
    to_the_other: list[tuple] = []
    other = [False]

    def urlopen(req, timeout=None):
        request = (req.get_method(), urllib.parse.urlsplit(req.get_full_url()).path)
        if other[0]:
            to_the_other.append(request)
        if request[1] != "/v1/info":
            return dev(req, timeout)
        if any(s.commits for s in fake.sessions) and not other[0]:
            if down[0]:
                down[0] -= 1
                raise urllib.error.URLError("down")
            dev.restart()
            other[0] = True
        return _resp({"unique_id": "FFFFFF" if other[0] else UID,
                      "firmware_version": "1.1.0", "errors": []})

    def sleep(seconds):
        time.sleep(0.01)  # let the fake read the ENTER
        clock.sleep(seconds)

    menu = rm.Ultimate64RemoteMenu(
        "h", port=rest.port, timing=FAST,
        connector=lambda address, timeout=None: fake.connector(
            ("127.0.0.1", rest.port), timeout))
    lock = DeviceLock("h", heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    try:
        with patch("urllib.request.urlopen", urlopen):
            client = Ultimate64Client("h")
            with pytest.raises(TimeZoneDeviceChangedError):
                save_time_zone_to_flash(
                    client, "Iceland", poll_interval=0, restart_timeout=0.05,
                    restart_from_flash=lambda: rm.power_cycle_via_menu(
                        client, menu=menu, sleep=sleep, clock=clock))
            to_the_other.clear()
            client.close()
            lock.release()
    finally:
        if lock.held:
            lock.release()
    assert ftp == []
    assert to_the_other, "close() and release must have asked who is there"
    assert set(to_the_other) == {("GET", "/v1/info")}
