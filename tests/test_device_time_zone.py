"""Time zone helpers and the guarded flash save (#631), against a faked device.

:class:`_FakeDevice` keeps a RAM image and a flash image of the config
stores behind the config routes, an ``/v1/info`` route, and a recorder of
every request. ``restart()`` is what a power-on does: RAM := flash. No
device traffic; the host is ``h``.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
from datetime import datetime
from unittest.mock import patch

import pytest

from c64_test_harness.backends import ultimate64_temp_gc as gc_mod
from c64_test_harness.backends import ultimate64_time as T
from c64_test_harness.backends.ultimate64_client import Ultimate64Client
from c64_test_harness.backends.ultimate64_time import (
    RECOMMENDED_UTC_TIME_ZONE,
    TIME_ZONE_CATEGORY as NET,
    TIME_ZONE_ITEM as TZ,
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


def _initial() -> dict:
    return {
        NET: {
            TZ: {"values": ZONES, "default": "Western Europe", "current": "Western Europe"},
            "FTP File Service": {"values": EN_DIS, "default": "Enabled", "current": "Enabled"},
            "Network Password": {"default": "", "current": ""},
        },
        "Drive A Settings": {
            "Drive": {"values": EN_DIS, "default": "Enabled", "current": "Enabled"},
        },
    }


class _FakeDevice:
    def __init__(self, *, flash_overrides=None, reject_tz_put=False, no_return=False,
                 save_written=None, save_noop=False) -> None:
        self.items = _initial()
        self.flash = {c: {i: m["current"] for i, m in it.items()} for c, it in self.items.items()}
        for (c, i), v in (flash_overrides or {}).items():
            self.flash[c][i] = v
        self._reload()
        self.dirty: set[str] = set()
        self.reject_tz_put = reject_tz_put
        self.no_return = no_return
        self.down = False
        self.save_written = save_written
        self.save_noop = save_noop
        self.requests: list[tuple] = []
        self.events: list[str] = []

    def _reload(self) -> None:
        for c, it in self.items.items():
            for i, m in it.items():
                m["current"] = self.flash[c][i]

    def restart(self) -> None:
        self.events.append("restart")
        self._reload()
        self.dirty.clear()
        self.down = self.no_return

    def ram(self) -> dict:
        return {c: {i: m["current"] for i, m in it.items()} for c, it in self.items.items()}

    def writes(self) -> list:
        return [(m, p) for m, p, _d in self.requests if m != "GET"]

    def __call__(self, req, timeout=None):
        split = urllib.parse.urlsplit(req.get_full_url())
        path = urllib.parse.unquote(split.path)
        query = urllib.parse.parse_qs(split.query, keep_blank_values=True)
        method = req.get_method()
        self.requests.append((method, path, req.data))
        self.events.append(f"{method} {path}")
        assert req.data is None, "a body-carrying request was sent"
        if self.down:
            raise urllib.error.URLError("down")
        if path == "/v1/info":
            return _resp({"product": "fake", "errors": []})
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
            written = [cat] if cat in self.dirty else []
            if written and not self.save_noop:
                self.flash[cat] = {i: m["current"] for i, m in self.items[cat].items()}
            self.dirty.discard(cat)
            if self.save_written is not None:
                written = list(self.save_written)
            return _resp({"written": written, "errors": []})
        cat, item = parts[3], parts[4]
        if self.reject_tz_put and item == TZ:
            raise urllib.error.HTTPError(req.full_url, 400, "Bad", {}, None)
        value = query["value"][0]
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


@pytest.fixture
def unlocked(monkeypatch):
    monkeypatch.setattr(gc_mod, "lock_held_for", lambda host: False)


def _config_requests(dev) -> list:
    """Requests other than the client constructor's own /v1/info capability probe."""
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


def test_context_manager_restores_on_exception_and_does_not_mask():
    dev = _FakeDevice()

    def body():
        with patch("urllib.request.urlopen", dev):
            c = Ultimate64Client("h")
            with time_zone(c, RECOMMENDED_UTC_TIME_ZONE):
                assert dev.ram()[NET][TZ] == "Iceland"
                raise RuntimeError("body")

    with pytest.raises(RuntimeError, match="body"):
        body()
    assert dev.ram()[NET][TZ] == "Western Europe"


def test_context_manager_restore_failure_does_not_mask_body_exception():
    dev = _FakeDevice()
    with patch("urllib.request.urlopen", dev):
        c = Ultimate64Client("h")
        with pytest.raises(RuntimeError, match="body"):
            with time_zone(c, "Iceland"):
                dev.reject_tz_put = True  # the restore will fail
                raise RuntimeError("body")


def test_context_manager_restore_failure_is_raised_without_body_exception():
    dev = _FakeDevice()
    with patch("urllib.request.urlopen", dev):
        c = Ultimate64Client("h")
        with pytest.raises(Exception):
            with time_zone(c, "Iceland"):
                dev.reject_tz_put = True


def test_uci_get_device_time_parses_and_needs_lock(monkeypatch):
    from c64_test_harness import uci_network as u

    seen = {}

    def fake_run(transport, cmd, code, timeout):
        seen["cmd"], seen["code"] = cmd, code
        return u.UCIControlReply(cmd, "00,OK", b"2026/12/11 12:34:56")

    monkeypatch.setattr(u, "_run_control_routine", fake_run)
    monkeypatch.setattr(u, "_require_device_lock", lambda t, op: None)
    assert T.uci_get_device_time(object()) == datetime(2026, 12, 11, 12, 34, 56)
    assert seen["cmd"] == 0x26

    def refuse(t, op):
        raise u.UCILockError("no lock")

    monkeypatch.setattr(u, "_require_device_lock", refuse)
    with pytest.raises(u.UCILockError):
        T.uci_get_device_time(object())


# ------------------------------------------------------------- guarded save
def test_save_refused_without_lock_before_any_request(unlocked):
    dev = _FakeDevice()
    with pytest.raises(TimeZoneSaveRefusedError):
        _save(dev)
    assert _config_requests(dev) == [] and "restart" not in dev.events


def test_save_refused_without_restart_callable_before_any_request(locked):
    dev = _FakeDevice()
    with pytest.raises(TimeZoneSaveRefusedError):
        _save(dev, restart_from_flash=None)
    assert _config_requests(dev) == []


def test_save_validates_zone_before_restart_or_write(locked):
    dev = _FakeDevice()
    with pytest.raises(ValueError):
        _save(dev, zone="UTC")
    assert "restart" not in dev.events and dev.writes() == []


def test_save_refused_when_device_does_not_come_back(locked):
    dev = _FakeDevice(no_return=True)
    with pytest.raises(TimeZoneSaveError):
        _save(dev)
    assert dev.writes() == []


def test_save_order_and_no_body_anywhere(locked):
    dev = _FakeDevice()
    r = _save(dev)
    ev = dev.events
    tz_put = f"PUT /v1/configs/{NET}/{TZ}"
    save = f"PUT /v1/configs/{NET}:save_to_flash"
    i_r1 = ev.index("restart")
    i_set = ev.index(tz_put)
    i_save = ev.index(save)
    i_r2 = len(ev) - 1 - ev[::-1].index("restart")
    assert i_r1 < i_set < i_save < i_r2
    assert ev.count("restart") == 2
    # Between the restart and the save only the allowed bodyless verbs occur.
    for e in ev[i_r1 + 1:i_save]:
        assert e.startswith("GET ") or e == tz_put, e
    assert all(d is None for _m, _p, d in dev.requests)
    # Only the one category is ever saved; no global verb.
    assert [p for m, p in dev.writes() if ":" in p] == [save[4:]]
    assert r.saved and r.verified and r.previous == "Western Europe" and r.new == "Iceland"
    assert dev.flash[NET][TZ] == "Iceland"
    # After the last restart the zone is read back.
    assert ev[-1] == f"GET /v1/configs/{NET}/{TZ}"


def test_ram_drift_before_the_call_is_not_persisted(locked):
    dev = _FakeDevice()
    dev.items[NET]["FTP File Service"]["current"] = "Disabled"  # RAM-only drift
    before = json.loads(json.dumps(dev.flash))
    _save(dev)
    after = dev.flash
    changed = {(c, i) for c in after for i in after[c] if after[c][i] != before[c][i]}
    assert changed == {(NET, TZ)}


def test_report_lists_items_differing_from_default_and_masks_password(locked):
    dev = _FakeDevice(flash_overrides={(NET, "FTP File Service"): "Disabled",
                                       (NET, "Network Password"): "hunter2"})
    r = _save(dev)
    assert r.differing_from_default["FTP File Service"] == ("Disabled", "Enabled")
    assert "Network Password" in r.differing_from_default
    assert "hunter2" not in repr(r)


def test_dry_run_saves_nothing_and_restores_zone(locked):
    dev = _FakeDevice()
    r = _save(dev, dry_run=True)
    assert r.dry_run and not r.saved and not r.verified
    assert not any(p.endswith(":save_to_flash") for _m, p in dev.writes())
    assert dev.ram()[NET][TZ] == "Western Europe"
    assert dev.flash[NET][TZ] == "Western Europe"
    assert dev.events.count("restart") == 1


def test_readback_mismatch_raises(locked):
    dev = _FakeDevice(save_noop=True)  # answers written=[NET], flash keeps the old zone
    with pytest.raises(TimeZoneSaveVerifyError) as e:
        _save(dev)
    assert e.value.actual == "Western Europe" and e.value.expected == "Iceland"


def test_save_answering_other_category_is_an_error(locked):
    dev = _FakeDevice(save_written=["Drive A Settings"])
    with pytest.raises(TimeZoneSaveError):
        _save(dev)


def test_failed_set_puts_zone_back_and_refuses(locked):
    dev = _FakeDevice(reject_tz_put=True)
    with pytest.raises(TimeZoneSaveRefusedError):
        _save(dev)
    assert not any(p.endswith(":save_to_flash") for _m, p in dev.writes())


def test_already_set_zone_saves_nothing(locked):
    dev = _FakeDevice(flash_overrides={(NET, TZ): "Iceland"})
    r = _save(dev)
    assert not r.saved and r.verified
    assert dev.writes() == []


def test_sequence_cannot_reach_a_body_carrying_client_verb():
    class Spy:
        def write_mem(self, *a):  # pragma: no cover - must not be reachable
            raise AssertionError

        def get_info(self):
            return {}

    p = T._BodylessVerbs(Spy())  # type: ignore[arg-type]
    assert p.get_info() == {}
    for name in ("write_mem", "run_prg", "mount_disk", "set_config_items_batch",
                 "load_config_from_flash", "reset", "reboot"):
        with pytest.raises(AttributeError):
            getattr(p, name)
