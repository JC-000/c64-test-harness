"""``power_cycle_via_menu`` (#639) against the fake Remote Menu; no device, no real waits.

The REST side is a scripted stand-in for the client (``host``, ``timeout``,
``get_info``) driven by a fake clock; the telnet side is
``remote_menu_fake.FakeUltimate``.
"""
from __future__ import annotations

import functools
import time

import pytest

from c64_test_harness.backends import ultimate64_remote_menu as rm
from c64_test_harness.backends.device_lock import DeviceLock
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64AuthError,
    Ultimate64TimeoutError,
)
from remote_menu_fake import FakeUltimate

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


def test_usable_as_a_zero_argument_restart_step(make, held):
    fake, rest, cycle = make()
    step = functools.partial(cycle)
    assert step().unique_id == UID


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
