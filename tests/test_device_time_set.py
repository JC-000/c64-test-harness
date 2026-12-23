"""uci_set_device_time against a faked RTC behind the UCI routine layer (#638)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from c64_test_harness import uci_network as u
from c64_test_harness.backends import ultimate64_time as T

WD = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


class FakeRtc:
    """Holds a wall time. ``skew`` is added on store (the DST defect: -1 h)."""

    def __init__(self, skew=timedelta(0), get_elapsed=1):
        self.skew = skew
        self.get_elapsed = get_elapsed
        self.now = datetime(1980, 1, 1)
        self.sets = []
        self.built = []
        self.locked_checks = 0

    def install(self, monkeypatch):
        real = u.build_uci_command

        def spy(**kw):
            self.built.append(kw)
            return real(**kw)

        monkeypatch.setattr(u, "build_uci_command", spy)

        def lock(t, op):
            self.locked_checks += 1

        monkeypatch.setattr(u, "_require_device_lock", lock)
        monkeypatch.setattr(u, "_run_control_routine", self._run)

    def _run(self, transport, cmd, code, timeout):
        kw = self.built[-1]
        if cmd == 0x27:
            p = kw["params"]
            assert len(p) == 6
            want = datetime(p[0] + 1900, p[1], p[2], p[3], p[4], p[5])
            self.sets.append(want)
            self.now = want + self.skew
            s = self.now
            data = f"{WD[(s.weekday() + 1) % 7]} {s:%Y/%m/%d %H:%M:%S}".encode()
            return u.UCIControlReply(cmd, "00,OK", data)
        assert cmd == 0x26
        self.now += timedelta(seconds=self.get_elapsed)
        return u.UCIControlReply(cmd, "00,OK", f"{self.now:%Y/%m/%d %H:%M:%S}".encode())


def _transport(zone="Iceland", sntp="Enabled", delay=0.0):
    class C:
        def __init__(self):
            self.calls = []
            self.called_at = None

        def get_config_item(self, cat, item):
            self.calls.append((cat, item))
            if item == "SNTP Enable":
                if sntp is None:
                    raise T.Ultimate64ProtocolError("no such item")
                return {"current": sntp, "values": ["Disabled", "Enabled"]}
            self.called_at = datetime.now(timezone.utc)
            if delay:
                import time
                time.sleep(delay)
            return {"current": zone, "values": [zone]}

    return SimpleNamespace(client=C())


UTC_NOON = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)


def test_sets_params_in_device_local_time_and_returns_measured_difference(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    t = _transport("Japan")  # UTC+9, no DST
    r = T.uci_set_device_time(t, UTC_NOON)
    assert rtc.built[0]["cmd"] == 0x27 and rtc.built[0]["target"] == u.TARGET_DOS1
    assert bytes(rtc.built[0]["params"]) == bytes([126, 12, 23, 21, 0, 0])
    assert r.requested == datetime(2026, 12, 23, 21, 0, 0)
    assert r.read_back == datetime(2026, 12, 23, 21, 0, 1)
    assert r.difference == timedelta(seconds=1) and r.zone == "Japan"
    assert r.reply_time == r.requested
    assert ("Network Settings", "TimeZone") in t.client.calls


def test_iceland_is_utc(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    T.uci_set_device_time(_transport("Iceland"), UTC_NOON)
    assert rtc.sets == [datetime(2026, 12, 23, 12, 0, 0)]


def test_explicit_tz_reads_no_zone(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    t = _transport("Iceland")
    r = T.uci_set_device_time(t, UTC_NOON, tz=ZoneInfo("Europe/Paris"))
    assert rtc.sets == [datetime(2026, 12, 23, 13, 0, 0)]
    assert ("Network Settings", "TimeZone") not in t.client.calls and r.zone is None


def test_dst_zone_summer_uses_summer_offset(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    T.uci_set_device_time(_transport("Western Europe"),
                          datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc))
    assert rtc.sets == [datetime(2026, 7, 1, 14, 0, 0)]


def test_default_is_now_utc(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    before = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    T.uci_set_device_time(_transport("Iceland"))
    assert 0 <= (rtc.sets[0] - before).total_seconds() < 5


def test_naive_datetime_refused_before_anything_is_sent(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    t = _transport()
    with pytest.raises(ValueError):
        T.uci_set_device_time(t, datetime(2026, 12, 23, 12, 0, 0))
    assert rtc.built == [] and t.client.calls == []


def test_unmapped_zone_needs_tz(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    with pytest.raises(ValueError, match="tz="):
        T.uci_set_device_time(_transport("Atlantis"), UTC_NOON)
    assert rtc.built == []


def test_year_out_of_rtc_range_refused(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    with pytest.raises(ValueError):
        T.uci_set_device_time(_transport(), datetime(2080, 1, 1, tzinfo=timezone.utc))
    assert rtc.built == []


def test_lock_refusal_sends_nothing(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)

    def refuse(t, op):
        raise u.UCILockError("no lock")

    monkeypatch.setattr(u, "_require_device_lock", refuse)
    t = _transport()
    with pytest.raises(u.UCILockError):
        T.uci_set_device_time(t, UTC_NOON)
    assert rtc.built == [] and t.client.calls == []


def test_dst_defect_one_hour_early_raises_offset_error(monkeypatch):
    rtc = FakeRtc(skew=timedelta(hours=-1))
    rtc.install(monkeypatch)
    with pytest.raises(T.DeviceTimeOffsetError) as ei:
        T.uci_set_device_time(_transport("Western Europe"), UTC_NOON)
    assert ei.value.difference == timedelta(hours=-1)
    assert isinstance(ei.value, T.DeviceTimeMismatchError)


def test_other_mismatch_is_plain_mismatch_not_offset(monkeypatch):
    rtc = FakeRtc(skew=timedelta(minutes=7))
    rtc.install(monkeypatch)
    with pytest.raises(T.DeviceTimeMismatchError) as ei:
        T.uci_set_device_time(_transport(), UTC_NOON)
    assert not isinstance(ei.value, T.DeviceTimeOffsetError)


def test_reply_ok_but_later_read_off_is_caught(monkeypatch):
    rtc = FakeRtc(get_elapsed=3600)  # reply fine, clock reads an hour on later
    rtc.install(monkeypatch)
    with pytest.raises(T.DeviceTimeOffsetError):
        T.uci_set_device_time(_transport(), UTC_NOON)


def test_clock_running_slow_between_set_and_read_is_within_tolerance(monkeypatch):
    rtc = FakeRtc(get_elapsed=10)
    rtc.install(monkeypatch)
    assert T.uci_set_device_time(_transport(), UTC_NOON).difference == timedelta(seconds=10)


def test_bad_status_and_bad_reply_are_uci_errors(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    monkeypatch.setattr(u, "_run_control_routine",
                        lambda t, c, code, to: u.UCIControlReply(c, "21,UNKNOWN COMMAND", b"06"))
    with pytest.raises(u.UCIError):
        T.uci_set_device_time(_transport(), UTC_NOON)
    monkeypatch.setattr(u, "_run_control_routine",
                        lambda t, c, code, to: u.UCIControlReply(c, "00,OK", b"garbage"))
    with pytest.raises(u.UCIError):
        T.uci_set_device_time(_transport(), UTC_NOON)


@pytest.mark.parametrize("data", [
    b"xx Wed 2026/12/23 12:00:00",      # junk before
    b"Wed 2026/12/23 12:00:00 xx",      # junk after
])
def test_reply_with_surrounding_junk_is_a_uci_error(monkeypatch, data):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    rtc.now = datetime(2026, 12, 23, 12, 0, 1)
    # Only the SET reply is junk; the later GET_TIME is well formed, so the
    # error can only come from the SET reply parse.
    monkeypatch.setattr(
        u, "_run_control_routine",
        lambda t, c, code, to: u.UCIControlReply(c, "00,OK", data) if c == 0x27
        else rtc._run(t, c, code, to))
    with pytest.raises(u.UCIError):
        T.uci_set_device_time(_transport(), UTC_NOON)


def test_reply_with_out_of_range_date_is_a_uci_error_not_a_value_error(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    monkeypatch.setattr(u, "_run_control_routine",
                        lambda t, c, code, to: u.UCIControlReply(
                            c, "00,OK", b"Wed 2026/13/23 12:00:00"))
    with pytest.raises(u.UCIError):
        T.uci_set_device_time(_transport(), UTC_NOON)


def test_every_listed_zone_maps_to_a_real_iana_zone():
    for name, iana in T._ZONE_IANA.items():
        ZoneInfo(iana)


def test_clock_behind_the_request_by_seconds_is_a_mismatch(monkeypatch):
    # The clock only runs forward after a set, so reading earlier than asked is
    # an error even when the magnitude is within the tolerance.
    rtc = FakeRtc(skew=timedelta(seconds=-1), get_elapsed=0)
    rtc.install(monkeypatch)
    with pytest.raises(T.DeviceTimeMismatchError):
        T.uci_set_device_time(_transport(), UTC_NOON)


def test_reply_beyond_reply_tolerance_is_caught_even_if_read_back_is_in_tolerance(monkeypatch):
    rtc = FakeRtc(skew=timedelta(seconds=5), get_elapsed=0)
    rtc.install(monkeypatch)
    with pytest.raises(T.DeviceTimeMismatchError, match="SET_TIME reply"):
        T.uci_set_device_time(_transport(), UTC_NOON)


def test_rtc_lower_year_bound_is_1980(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    with pytest.raises(ValueError):
        T.uci_set_device_time(
            _transport(), datetime(1979, 12, 31, 23, 59, 59, tzinfo=timezone.utc))
    assert rtc.built == []
    T.uci_set_device_time(_transport(), datetime(1980, 1, 1, tzinfo=timezone.utc))
    assert rtc.sets == [datetime(1980, 1, 1)]


def test_non_ok_status_with_a_well_formed_reply_is_an_error(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    good = rtc._run

    def run(t, c, code, to):  # only SET_TIME fails: the later GET_TIME is fine
        if c == 0x27:
            return u.UCIControlReply(c, "21,UNKNOWN COMMAND", b"Wed 2026/12/23 12:00:00")
        return good(t, c, code, to)

    monkeypatch.setattr(u, "_run_control_routine", run)
    with pytest.raises(u.UCIError, match="status"):
        T.uci_set_device_time(_transport(), UTC_NOON)


def test_error_of_about_an_hour_plus_minutes_is_a_plain_mismatch(monkeypatch):
    rtc = FakeRtc(skew=timedelta(seconds=3800))
    rtc.install(monkeypatch)
    with pytest.raises(T.DeviceTimeMismatchError) as ei:
        T.uci_set_device_time(_transport(), UTC_NOON)
    assert not isinstance(ei.value, T.DeviceTimeOffsetError)


def test_result_difference_is_read_back_minus_request_not_minus_reply(monkeypatch):
    rtc = FakeRtc(skew=timedelta(seconds=1), get_elapsed=1)
    rtc.install(monkeypatch)
    r = T.uci_set_device_time(_transport(), UTC_NOON)
    assert r.reply_time == r.requested + timedelta(seconds=1)
    assert r.difference == timedelta(seconds=2)


def test_default_time_is_sampled_after_the_zone_read(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    t = _transport(delay=2.2)
    T.uci_set_device_time(t)
    called = t.client.called_at.replace(tzinfo=None, microsecond=0)
    assert (rtc.sets[0] - called).total_seconds() >= 2


def test_sub_second_part_rounds_to_nearest_second(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    T.uci_set_device_time(_transport(), UTC_NOON.replace(microsecond=600000))
    T.uci_set_device_time(_transport(), UTC_NOON.replace(microsecond=400000))
    assert rtc.sets == [datetime(2026, 12, 23, 12, 0, 1), datetime(2026, 12, 23, 12, 0, 0)]


@pytest.mark.parametrize("raw,expected", [("Enabled", True), ("Disabled", False), (None, None)])
def test_result_reports_sntp_enable(monkeypatch, raw, expected):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    r = T.uci_set_device_time(_transport(sntp=raw), UTC_NOON)
    assert r.sntp_enabled is expected


def test_explicit_tz_still_reads_sntp(monkeypatch):
    rtc = FakeRtc()
    rtc.install(monkeypatch)
    t = _transport(sntp="Disabled")
    assert T.uci_set_device_time(t, UTC_NOON, tz=timezone.utc).sntp_enabled is False
