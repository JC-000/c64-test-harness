"""Time zone helpers and the guarded flash save (#631), against a faked device.

:class:`_FakeDevice` keeps a RAM image and a flash image of the config
stores behind the config routes, an ``/v1/info`` route (with a
``unique_id``) and a recorder of every request. ``restart()`` is what a
power-on does: RAM := flash. A restart callable that does nothing models a
restart that never happened. No device traffic; the host is ``h``.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
from datetime import datetime
from unittest.mock import patch

import pytest

from c64_test_harness import uci_network as u
from c64_test_harness.backends import ultimate64_temp_gc as gc_mod
from c64_test_harness.backends import ultimate64_time as T
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Client,
    Ultimate64ConfigVerifyError,
)
from c64_test_harness.backends.ultimate64_remote_menu import PowerCycleIdentityError
from c64_test_harness.backends.ultimate64_time import (
    RECOMMENDED_UTC_TIME_ZONE,
    TIME_ZONE_CATEGORY as NET,
    TIME_ZONE_ITEM as TZ,
    TimeZoneDeviceChangedError,
    TimeZoneRestartNotObservedError,
    TimeZoneSaveError,
    TimeZoneSaveRefusedError,
    TimeZoneSaveVerifyError,
    get_time_zone,
    save_time_zone_to_flash,
    set_time_zone,
    time_zone,
)

ZONES = ["Hawaii", "Iceland", "UK", "Western Europe", "Japan"]
EN_DIS = ["Disabled", "Enabled"]
SAVE = f"/v1/configs/{NET}:save_to_flash"


def _resp(obj):
    class R:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def read(self):
            return json.dumps(obj).encode()

    return R()


def _initial(zones=None) -> dict:
    return {
        NET: {
            TZ: {"values": list(zones or ZONES), "default": "Western Europe", "current": "Western Europe"},
            "FTP File Service": {"values": EN_DIS, "default": "Enabled", "current": "Enabled"},
            "Network Password": {"default": "", "current": ""},
        },
        "Drive A Settings": {
            "Drive": {"values": EN_DIS, "default": "Enabled", "current": "Enabled"},
        },
    }


class _FakeDevice:
    """RAM and flash images behind the config routes.

    :param flash_overrides: ``{(cat, item): value}`` flash values; RAM is
        loaded from flash at construction.
    :param tz_rewrite: ``{requested: stored}`` -- a TimeZone PUT stores
        another value (verify fails).
    :param reject_put_values: TimeZone PUTs of these values answer HTTP 400.
    :param save_noop: the save answers ``written`` but writes no flash.
    :param save_raises: the save request fails at the connection level.
    :param save_written: override of the ``written`` list.
    :param down_from: from this restart number on the device never answers.
    :param uid_change_from: from this restart number on ``unique_id`` differs.
    :param auth_from: from this restart number on ``/v1/info`` answers 401.
    :param uid: the ``unique_id`` (``None``: info has none).
    """

    def __init__(self, *, flash_overrides=None, tz_rewrite=None, reject_put_values=(),
                 save_noop=False, save_raises=False, save_written=None, down_from=None,
                 uid_change_from=None, auth_from=None, uid="ID1", zones=None, info_500=0) -> None:
        self.items = _initial(zones)
        self.info_500 = info_500
        self.flash = {c: {i: m["current"] for i, m in it.items()}
                      for c, it in self.items.items()}
        for (c, i), v in (flash_overrides or {}).items():
            self.flash[c][i] = v
        self._reload()
        self.dirty: set[str] = set()
        self.tz_rewrite = tz_rewrite or {}
        self.reject_put_values = set(reject_put_values)
        self.save_noop, self.save_raises, self.save_written = save_noop, save_raises, save_written
        self.down_from, self.uid_change_from, self.auth_from = down_from, uid_change_from, auth_from
        self.uid = uid
        self.restarts = 0
        self.requests: list[tuple] = []
        self.events: list[str] = []
        self.tz_puts: list[tuple[int, str]] = []  # (event index, value requested)

    def _reload(self) -> None:
        for c, it in self.items.items():
            for i, m in it.items():
                m["current"] = self.flash[c][i]

    def restart(self) -> None:
        self.events.append("restart")
        self.restarts += 1
        self._reload()
        self.dirty.clear()

    def ram(self) -> dict:
        return {c: {i: m["current"] for i, m in it.items()} for c, it in self.items.items()}

    def writes(self) -> list:
        return [(m, p) for m, p, _d in self.requests if m != "GET"]

    def _down(self) -> bool:
        return self.down_from is not None and self.restarts >= self.down_from

    def __call__(self, req, timeout=None):
        split = urllib.parse.urlsplit(req.get_full_url())
        path = urllib.parse.unquote(split.path)
        query = urllib.parse.parse_qs(split.query, keep_blank_values=True)
        method = req.get_method()
        self.requests.append((method, path, req.data))
        self.events.append(f"{method} {path}")
        assert req.data is None, "a body-carrying request was sent"
        if path == "/v1/info":
            if self._down():
                raise urllib.error.URLError("down")
            if self.info_500 > 0 and self.restarts >= 1:
                self.info_500 -= 1
                raise urllib.error.HTTPError(req.full_url, 500, "Oops", {}, None)
            if self.auth_from is not None and self.restarts >= self.auth_from:
                raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)
            info = {"product": "fake", "errors": []}
            if self.uid is not None:
                changed = self.uid_change_from is not None and self.restarts >= self.uid_change_from
                info["unique_id"] = "OTHER" if changed else self.uid
            return _resp(info)
        if self._down():
            raise urllib.error.URLError("down")
        parts = path.split("/")
        assert parts[:3] == ["", "v1", "configs"], path
        if method == "GET":
            if len(parts) == 4:
                return _resp({parts[3]: {i: m["current"] for i, m in self.items[parts[3]].items()},
                              "errors": []})
            return _resp({parts[3]: {parts[4]: dict(self.items[parts[3]][parts[4]])},
                          "errors": []})
        if len(parts) == 4:
            cat, _, verb = parts[3].rpartition(":")
            assert verb == "save_to_flash", path
            if self.save_raises:
                raise urllib.error.URLError("save timed out")
            written = [cat] if cat in self.dirty else []
            if written and not self.save_noop:
                self.flash[cat] = {i: m["current"] for i, m in self.items[cat].items()}
            self.dirty.discard(cat)
            if self.save_written is not None:
                written = list(self.save_written)
            return _resp({"written": written, "errors": []})
        cat, item = parts[3], parts[4]
        value = query["value"][0]
        if item == TZ:
            self.tz_puts.append((len(self.events) - 1, value))
            if value in self.reject_put_values:
                raise urllib.error.HTTPError(req.full_url, 400, "Bad", {}, None)
            value = self.tz_rewrite.get(value, value)
        m = self.items[cat][item]
        if "values" in m:
            match = [v for v in m["values"] if v.lower() == value.lower()]
            assert match, f"firmware would reject {value!r}"
            value = match[0]
        m["current"] = value
        self.dirty.add(cat)
        return _resp({"errors": []})


@pytest.fixture
def locked(monkeypatch):
    monkeypatch.setattr(gc_mod, "lock_held_for", lambda host: True)
    monkeypatch.setattr(gc_mod, "lock_owned_for", lambda host: True)  # the gate needs an owned flock (#661)


@pytest.fixture
def unlocked(monkeypatch):
    monkeypatch.setattr(gc_mod, "lock_held_for", lambda host: False)
    monkeypatch.setattr(gc_mod, "lock_owned_for", lambda host: False)


def _config_requests(dev) -> list:
    """Requests other than /v1/info (the client constructor probes it)."""
    return [r for r in dev.requests if r[1] != "/v1/info"]


def _save(dev, zone="Iceland", **kw):
    kw.setdefault("restart_from_flash", dev.restart)
    kw.setdefault("poll_interval", 0)
    kw.setdefault("restart_timeout", 0.05)
    with patch("urllib.request.urlopen", dev):
        return save_time_zone_to_flash(Ultimate64Client("h"), zone, **kw)


def _client_call(dev, fn, *a, **k):
    with patch("urllib.request.urlopen", dev):
        return fn(Ultimate64Client("h"), *a, **k)


def _no_save_verb(dev) -> bool:
    return not any(p.endswith(":save_to_flash") for _m, p in dev.writes())


def _japan(**kw) -> _FakeDevice:
    """A device whose zone is neither the default nor the target."""
    return _FakeDevice(flash_overrides={(NET, TZ): "Japan"}, **kw)


# ------------------------------------------------------------- runtime
def test_get_time_zone():
    assert _client_call(_FakeDevice(), get_time_zone) == "Western Europe"


def test_set_time_zone_validates_before_any_write():
    dev = _FakeDevice()
    with pytest.raises(ValueError) as e:
        _client_call(dev, set_time_zone, "UTC")
    assert "Iceland" in str(e.value) and "Hawaii" in str(e.value)
    assert dev.writes() == []


def test_set_time_zone_sets_canonical_spelling():
    dev = _FakeDevice()
    assert _client_call(dev, set_time_zone, "iceland") == "Iceland"
    assert dev.ram()[NET][TZ] == "Iceland"


def test_set_time_zone_verifies_by_default_and_verify_false_skips():
    dev = _FakeDevice(tz_rewrite={"Iceland": "UK"})
    with pytest.raises(Ultimate64ConfigVerifyError):
        _client_call(dev, set_time_zone, "Iceland")
    _client_call(dev, set_time_zone, "Iceland", verify=False)  # no read-back, no raise


def test_context_manager_restores_a_non_default_zone_on_exception():
    dev = _japan()
    with patch("urllib.request.urlopen", dev):
        c = Ultimate64Client("h")
        with pytest.raises(RuntimeError, match="body"):
            with time_zone(c, RECOMMENDED_UTC_TIME_ZONE):
                assert dev.ram()[NET][TZ] == "Iceland"
                raise RuntimeError("body")
    assert dev.ram()[NET][TZ] == "Japan"  # what was found, not the default


def test_context_manager_restores_a_non_default_zone_on_normal_exit():
    dev = _japan()
    with patch("urllib.request.urlopen", dev):
        with time_zone(Ultimate64Client("h"), "Iceland"):
            pass
    assert dev.ram()[NET][TZ] == "Japan"


def test_context_manager_restore_failure_does_not_mask_body_exception():
    dev = _japan()
    with patch("urllib.request.urlopen", dev):
        c = Ultimate64Client("h")
        with pytest.raises(RuntimeError, match="body"):
            with time_zone(c, "Iceland"):
                dev.reject_put_values.add("Japan")  # the restore will fail
                raise RuntimeError("body")


def test_context_manager_restore_failure_is_raised_without_body_exception():
    dev = _japan()
    with patch("urllib.request.urlopen", dev):
        c = Ultimate64Client("h")
        with pytest.raises(Exception):
            with time_zone(c, "Iceland"):
                dev.reject_put_values.add("Japan")


def _uci(monkeypatch, data: bytes, status="00,OK"):
    built = {}
    real = u.build_uci_command

    def spy(**kw):
        built.update(kw)
        return real(**kw)

    monkeypatch.setattr(u, "build_uci_command", spy)
    monkeypatch.setattr(u, "_require_device_lock", lambda t, op: None)
    monkeypatch.setattr(
        u, "_run_control_routine",
        lambda transport, cmd, code, timeout: u.UCIControlReply(cmd, status, data))
    return built


def test_uci_get_device_time_builds_dos_get_time_with_no_params(monkeypatch):
    built = _uci(monkeypatch, b"2026/12/11 12:34:56\x00")
    assert T.uci_get_device_time(object()) == datetime(2026, 12, 11, 12, 34, 56)
    assert built["target"] == u.TARGET_DOS1 == 1
    assert built["cmd"] == 0x26
    assert bytes(built["params"]) == b""


def test_uci_get_device_time_refuses_without_lock(monkeypatch):
    _uci(monkeypatch, b"2026/12/11 12:34:56")

    def refuse(t, op):
        raise u.UCILockError("no lock")

    monkeypatch.setattr(u, "_require_device_lock", refuse)
    with pytest.raises(u.UCILockError):
        T.uci_get_device_time(object())


@pytest.mark.parametrize("data", [
    b"12026/12/11 12:34:56",      # an extra leading digit must not parse as a year
    b"2026/12/11 12:34:561",
    b"garbage",
    b"1980/00/00 00:00:00",       # an unset RTC
])
def test_uci_get_device_time_bad_reply_is_a_uci_error(monkeypatch, data):
    _uci(monkeypatch, data)
    with pytest.raises(u.UCIError):
        T.uci_get_device_time(object())


def test_uci_get_device_time_bad_status_is_a_uci_error(monkeypatch):
    _uci(monkeypatch, b"2026/12/11 12:34:56", status="84,NOPE")
    with pytest.raises(u.UCIError):
        T.uci_get_device_time(object())


# ------------------------------------------------------------- allowlist
def test_allowlist_is_exactly_the_bodyless_verbs_and_every_other_verb_is_refused():
    assert T._BodylessVerbs._ALLOWED == {
        "get_info", "get_config_item", "get_config_category",
        "set_config_item", "save_config_to_flash"}

    class Spy:
        def __getattr__(self, name):
            return lambda *a, **k: name

    p = T._BodylessVerbs(Spy())  # type: ignore[arg-type]
    public = [n for n in dir(Ultimate64Client)
              if not n.startswith("_") and callable(getattr(Ultimate64Client, n))]
    assert "write_mem" in public and "liveness_probe" in public
    for name in public:
        if name in T._BodylessVerbs._ALLOWED:
            assert getattr(p, name)() == name
        else:
            with pytest.raises(AttributeError):
                getattr(p, name)


# ------------------------------------------------------------- guarded save: refusals
def test_save_refused_without_lock_before_any_request(unlocked):
    dev = _FakeDevice()
    with pytest.raises(TimeZoneSaveRefusedError):
        _save(dev)
    assert _config_requests(dev) == [] and dev.restarts == 0


def test_save_refused_without_restart_callable_before_any_request(locked):
    dev = _FakeDevice()
    with pytest.raises(TimeZoneSaveRefusedError):
        _save(dev, restart_from_flash=None)
    assert _config_requests(dev) == []


def test_save_validates_zone_before_restart_or_write(locked):
    dev = _FakeDevice()
    with pytest.raises(ValueError):
        _save(dev, zone="UTC")
    assert dev.restarts == 0 and dev.writes() == []


def test_save_refused_without_unique_id_before_any_write(locked):
    dev = _FakeDevice(uid=None)
    with pytest.raises(TimeZoneSaveRefusedError):
        _save(dev)
    assert dev.writes() == [] and dev.restarts == 0


def test_save_refused_when_device_does_not_come_back(locked):
    dev = _FakeDevice(down_from=1)
    with pytest.raises(TimeZoneSaveError) as e:
        _save(dev)
    assert not e.value.save_issued and _no_save_verb(dev)
    assert "did not answer" in str(e.value)


def test_wait_auth_failure_names_the_password_not_silence(locked):
    dev = _FakeDevice(auth_from=1)
    with pytest.raises(TimeZoneSaveError) as e:
        _save(dev, restart_timeout=5.0)  # an auth refusal must not wait out the timeout
    assert "Password" in str(e.value) and "did not answer" not in str(e.value)
    assert _no_save_verb(dev)


def test_first_restart_raising_is_a_save_error_with_nothing_issued(locked):
    dev = _FakeDevice()

    def boom():
        raise RuntimeError("jtag gone")

    with pytest.raises(TimeZoneSaveError) as e:
        _save(dev, restart_from_flash=boom)
    assert not e.value.save_issued and isinstance(e.value.__cause__, RuntimeError)
    assert _no_save_verb(dev)


def test_first_restart_raising_puts_the_found_zone_back_and_says_so(locked):
    dev = _FakeDevice()

    def boom():
        raise RuntimeError("jtag gone")

    with pytest.raises(TimeZoneSaveError) as e:
        _save(dev, restart_from_flash=boom)
    assert dev.ram()[NET][TZ] == "Western Europe"  # marker 1 is not left behind
    assert "put back" in e.value.ram and "could not" not in e.value.ram


def test_first_restart_putback_failure_is_reported_truthfully(locked):
    dev = _FakeDevice(reject_put_values={"Western Europe"})

    def boom():
        raise RuntimeError("jtag gone")

    with pytest.raises(TimeZoneSaveError) as e:
        _save(dev, restart_from_flash=boom)
    assert "could not be put back" in e.value.ram


def test_marker_write_that_lands_but_fails_verify_puts_the_found_zone_back(locked):
    dev = _FakeDevice(tz_rewrite={"Hawaii": "UK"})  # Hawaii is the first marker
    with pytest.raises(TimeZoneSaveRefusedError) as e:
        _save(dev)
    assert dev.ram()[NET][TZ] == "Western Europe" and "put back" in e.value.ram
    assert dev.restarts == 0 and _no_save_verb(dev)


def test_non_auth_http_error_during_the_wait_keeps_waiting(locked):
    dev = _FakeDevice(info_500=3)
    r = _save(dev, restart_timeout=5.0)
    assert r.saved and r.verified


def test_too_few_zones_for_the_marker_protocol_refuses_before_any_write(locked):
    dev = _FakeDevice(zones=["Iceland"], flash_overrides={(NET, TZ): "Iceland"})
    with pytest.raises(TimeZoneSaveRefusedError):
        _save(dev)
    assert dev.writes() == [] and dev.restarts == 0


def test_save_refused_when_another_device_answers_after_the_first_restart(locked):
    dev = _FakeDevice(uid_change_from=1)
    with pytest.raises(TimeZoneDeviceChangedError) as e:
        _save(dev)
    assert not e.value.save_issued and "another device" in str(e.value)
    assert _no_save_verb(dev)
    # Nothing at all (no put-back either) is sent to the other device after the id read.
    last_info = max(i for i, ev in enumerate(dev.events) if ev == "GET /v1/info")
    assert last_info == len(dev.events) - 1


# ------------------------------------------------------------- guarded save: restart proof
@pytest.mark.parametrize("failing_restart", [1, 2], ids=["before-save", "after-save"])
def test_an_identity_error_from_the_restart_step_writes_nothing_more(locked, failing_restart):
    """The restart step found another device at the address (#639)."""
    dev = _FakeDevice()

    def restart():
        dev.restart()
        if dev.restarts == failing_restart:
            raise PowerCycleIdentityError("another unique_id", enter_sent=True)

    with pytest.raises(TimeZoneDeviceChangedError) as e:
        _save(dev, restart_from_flash=restart)
    assert e.value.save_issued is (failing_restart == 2)
    assert dev.events[-1] == "restart", "something was sent to the other device"


def test_noop_restart_is_refused_and_ram_drift_is_not_persisted(locked):
    dev = _FakeDevice()
    dev.items[NET]["FTP File Service"]["current"] = "Disabled"  # RAM-only drift
    flash_before = json.loads(json.dumps(dev.flash))
    with pytest.raises(TimeZoneRestartNotObservedError) as e:
        _save(dev, restart_from_flash=lambda: None)
    assert "did not reload configuration from flash" in str(e.value)
    assert "the zone read 'Hawaii'" in str(e.value) and "it read 'Iceland'" in str(e.value)
    assert not e.value.save_issued
    assert dev.flash == flash_before and _no_save_verb(dev)
    assert dev.ram()[NET][TZ] == "Western Europe"  # the zone found was put back


def test_restart_that_issues_but_does_not_reload_is_refused(locked):
    """The restart is started but the device keeps answering from its old state."""
    dev = _FakeDevice()
    issued = []
    with pytest.raises(TimeZoneRestartNotObservedError):
        _save(dev, restart_from_flash=lambda: issued.append(1))
    assert issued and _no_save_verb(dev)


def test_flash_holding_the_first_marker_is_resolved_by_a_second_marker(locked):
    dev = _FakeDevice(flash_overrides={(NET, TZ): "Hawaii"})  # Hawaii is the first marker
    dev.items[NET][TZ]["current"] = "Western Europe"          # RAM differs from flash
    r = _save(dev)
    assert r.previous == "Hawaii" and r.saved and r.verified
    assert dev.flash[NET][TZ] == "Iceland"
    assert dev.restarts == 3  # two to prove the first, one after the save


def test_correct_restart_persists_only_the_zone_and_discards_drift(locked):
    dev = _FakeDevice()
    dev.items[NET]["FTP File Service"]["current"] = "Disabled"
    before = json.loads(json.dumps(dev.flash))
    r = _save(dev)
    changed = {(c, i) for c in dev.flash for i in dev.flash[c] if dev.flash[c][i] != before[c][i]}
    assert changed == {(NET, TZ)}
    assert r.saved and r.verified and r.previous == "Western Europe" and r.new == "Iceland"


def test_second_restart_that_did_not_happen_is_an_error_stating_the_save_was_issued(locked):
    dev = _FakeDevice()
    calls = []

    def once_then_noop():
        calls.append(1)
        if len(calls) == 1:
            dev.restart()

    with pytest.raises(TimeZoneRestartNotObservedError) as e:
        _save(dev, restart_from_flash=once_then_noop)
    assert e.value.save_issued and "WAS sent" in str(e.value)
    assert dev.flash[NET][TZ] == "Iceland"  # the save did land
    assert dev.ram()[NET][TZ] == "Iceland" and "put back" in e.value.ram  # RAM matches flash


def test_order_and_no_body_anywhere(locked):
    dev = _FakeDevice()
    _save(dev)
    ev = dev.events
    new_put = next(i for i, v in dev.tz_puts if v == "Iceland")
    i_save = ev.index(f"PUT {SAVE}")
    restarts = [i for i, e in enumerate(ev) if e == "restart"]
    assert len(restarts) == 2
    assert restarts[0] < new_put < i_save < restarts[1]
    for e in ev[restarts[0] + 1:i_save]:
        assert e.startswith("GET ") or e.startswith("PUT /v1/configs/"), e
    assert all(d is None for _m, _p, d in dev.requests)
    assert [p for m, p in dev.writes() if ":" in p] == [SAVE]  # one category, no global verb
    assert ev[-1] == f"GET /v1/configs/{NET}/{TZ}"


def test_report_lists_only_differing_items_and_masks_the_password(locked):
    dev = _FakeDevice(flash_overrides={(NET, "FTP File Service"): "Disabled",
                                       (NET, "Network Password"): "hunter2"})
    r = _save(dev)
    assert set(r.differing_from_default) == {"FTP File Service", "Network Password"}
    assert r.differing_from_default["FTP File Service"] == ("Disabled", "Enabled")
    assert "hunter2" not in repr(r)


def test_dry_run_saves_nothing_and_restores_a_non_default_zone(locked):
    dev = _japan()
    r = _save(dev, dry_run=True)
    assert r.dry_run and not r.saved and not r.verified
    assert _no_save_verb(dev)
    assert dev.ram()[NET][TZ] == "Japan" and dev.flash[NET][TZ] == "Japan"
    assert dev.restarts == 1


def test_dry_run_putback_failure_says_ram_is_left_on_the_new_zone(locked):
    dev = _japan(reject_put_values={"Japan"})
    with pytest.raises(TimeZoneSaveError) as e:
        _save(dev, dry_run=True)
    assert not e.value.save_issued
    assert "RAM still holds 'Iceland'" in str(e.value) and "unsaved" in e.value.ram
    assert dev.ram()[NET][TZ] == "Iceland" and _no_save_verb(dev)


def test_failed_set_puts_the_previous_zone_back_and_refuses(locked):
    dev = _japan(tz_rewrite={"Iceland": "UK"})  # the PUT lands, the read-back differs
    with pytest.raises(TimeZoneSaveRefusedError):
        _save(dev)
    assert dev.ram()[NET][TZ] == "Japan" and _no_save_verb(dev)


def test_already_set_zone_saves_nothing(locked):
    dev = _FakeDevice(flash_overrides={(NET, TZ): "Iceland"})
    r = _save(dev)
    assert not r.saved and r.verified
    assert _no_save_verb(dev) and dev.flash[NET][TZ] == "Iceland"


# ------------------------------------------------------------- guarded save: after the save
def test_failed_save_request_says_flash_is_unknown_and_puts_ram_back(locked):
    dev = _japan(save_raises=True)
    with pytest.raises(TimeZoneSaveError) as e:
        _save(dev)
    assert e.value.save_issued and "WAS sent" in str(e.value) and "unknown" in e.value.flash
    assert e.value.__cause__ is not None
    assert dev.ram()[NET][TZ] == "Japan"


def test_save_answering_another_category_is_an_error_after_the_save(locked):
    dev = _FakeDevice(save_written=["Drive A Settings"])
    with pytest.raises(TimeZoneSaveError) as e:
        _save(dev)
    assert e.value.save_issued


def test_second_restart_raising_states_the_save_was_issued(locked):
    dev = _FakeDevice()
    calls = []

    def boom():
        calls.append(1)
        if len(calls) == 1:
            dev.restart()
        else:
            raise RuntimeError("jtag gone")

    with pytest.raises(TimeZoneSaveError) as e:
        _save(dev, restart_from_flash=boom)
    assert e.value.save_issued and "WAS sent" in str(e.value)
    assert "Iceland" in e.value.flash and isinstance(e.value.__cause__, RuntimeError)


def test_device_not_back_after_the_second_restart_states_the_save_was_issued(locked):
    dev = _FakeDevice(down_from=2)
    with pytest.raises(TimeZoneSaveError) as e:
        _save(dev)
    assert e.value.save_issued and "WAS sent" in str(e.value)
    assert "nothing happened" not in str(e.value)


def test_identity_change_after_the_second_restart_states_the_save_was_issued(locked):
    dev = _FakeDevice(uid_change_from=2)
    with pytest.raises(TimeZoneDeviceChangedError) as e:
        _save(dev)
    assert e.value.save_issued and "WAS sent" in str(e.value)


def test_readback_mismatch_raises_and_states_the_save_was_issued(locked):
    dev = _FakeDevice(save_noop=True)  # answers written=[NET], flash keeps the old zone
    with pytest.raises(TimeZoneSaveVerifyError) as e:
        _save(dev)
    assert e.value.actual == "Western Europe" and e.value.expected == "Iceland"
    assert e.value.save_issued
