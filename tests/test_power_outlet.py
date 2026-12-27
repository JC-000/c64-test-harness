"""Device-free tests of scripts/power_outlet.py: switched-outlet cold power cycle (mock plug, mock REST, mock lock)."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts"))
import jtag_load as jl  # noqa: E402
import power_outlet as po  # noqa: E402


class Plug:
    def __init__(self, ev, stuck=None):
        self.ev, self.on, self.stuck, self.was_off = ev, True, stuck, False

    def set(self, on):
        self.ev.append(("outlet", "ON" if on else "OFF"))
        if self.stuck is None:
            self.on = on
            self.was_off = self.was_off or not on

    def is_on(self):
        return self.on if self.stuck is None else self.stuck


class Lock:
    def __init__(self, ev, name, allow_nested=False):
        self.ev = ev

    def acquire(self, timeout=None):
        self.ev.append(("acquire",))
        return True

    def release(self):
        self.ev.append(("release",))


class Client:
    """REST answers from a script; poweroff() is recorded. The plug state gates REST: off plug => no answer."""

    def __init__(self, ev, plug, before, after):
        self.ev, self.plug, self.before, self.after = ev, plug, before, after
        self.cycled = False

    def __call__(self, host, timeout=5.0):
        return self

    def get_info(self):
        self.cycled = self.plug.was_off
        if not self.plug.on:
            raise ConnectionError
        if any(e == ("poweroff",) for e in self.ev) and not self.cycled:
            raise ConnectionError               # machine off after the graceful poweroff
        return self.after if self.cycled else self.before

    def poweroff(self, confirm_irrecoverable=False):
        assert confirm_irrecoverable
        self.ev.append(("poweroff",))


def info(h, uid="ABC123", product="Ultimate 64-II"):
    return {"unique_id": uid, "product": product, "git_commit_hash": h}


STAYS_OFF = "until its power button is pressed"      # the U64-line notice before the cut, and its outcome after

BIND = {"outlet": "http://plug", "outlet_kind": "shelly-gen2"}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(jl, "normalize_device_host", lambda h: {"c64u": "uid-abc123", "u64e": "uid-def456"}.get(h, h))
    return []


def cycle(ev, plug, client, host="c64u", **kw):
    sleeps = []
    args = dict(binding=BIND, outlet_factory=lambda b: plug, lock_factory=lambda n, allow_nested=False: Lock(ev, n),
                client_factory=client, sleep=lambda s: sleeps.append(s), log=lambda m: None)
    args.update(kw)
    rec = po.outlet_cycle(host, **args)
    return rec, sleeps


def u64e(h):
    return info(h, uid="DEF456", product="Ultimate 64 Elite")


def test_u64e_sequence_graceful_off_wait_on_back(env):
    ev = env
    plug = Plug(ev)
    rec, sleeps = cycle(ev, plug, Client(ev, plug, u64e("0123abcd0"), u64e("0123abcd0")), host="u64e",
                        expect_git_hash="0123abcd0")
    assert rec["result"] == "ok"
    assert [e for e in ev if e[0] != "get_info"] == [("acquire",), ("poweroff",), ("outlet", "OFF"), ("outlet", "ON"),
                                                     ("release",)]
    # lane scripts read these keys: "graceful" is the resolved decision, as before; the request is under "requested"
    assert rec["graceful"] is True and rec["c64u_poweroff"] is False
    assert rec["requested"] == {"graceful": None, "c64u_poweroff": False}
    assert 10.0 in sleeps and plug.on


def _notices(ev):
    """A log sink that records, in the event order, each message carrying the U64-line stay-off notice."""
    return lambda m: ev.append(("notice",)) if STAYS_OFF in m else None


@pytest.mark.parametrize("product", ["Ultimate 64", "Ultimate 64 Elite"])
@pytest.mark.parametrize("graceful", [None, False])
def test_a_u64_line_cycle_says_before_the_cut_that_the_board_will_stay_off(env, product, graceful):
    """With or without the poweroff, a U64-line board is expected to stay off after the cycle. The run says so
    before anything is sent or switched, repeats it once power is back (when the button is needed), and flags it
    in the record, also when the board does answer again (someone pressed the button)."""
    ev = env
    plug = Plug(ev)
    i = info("0123abcd0", uid="DEF456", product=product)
    rec, _ = cycle(ev, plug, Client(ev, plug, i, i), host="u64e", graceful=graceful, log=_notices(ev))
    sent = [("poweroff",)] if graceful is None else []
    assert ev == [("acquire",), ("notice",)] + sent + [("outlet", "OFF"), ("outlet", "ON"), ("notice",), ("release",)]
    assert rec["result"] == "ok" and rec["expect_off_until_button"] is True and plug.on


@pytest.mark.parametrize("product, kw", [("Ultimate 64-II", {}), ("Ultimate 64-II", {"c64u_poweroff": True}),
                                         ("C64 Ultimate", {}), ("C64 Ultimate (MK1)", {}), ("Ultimate 99", {})])
def test_the_stay_off_notice_is_the_u64_lines_only(env, product, kw):
    """Nothing is claimed about a product the statement does not cover: no notice, and the record says False."""
    ev = env
    plug = Plug(ev)
    i = info("0123abcd0", product=product)
    rec, _ = cycle(ev, plug, Client(ev, plug, i, i), log=_notices(ev), **kw)
    assert ("notice",) not in ev and ("outlet", "OFF") in ev
    assert rec["result"] == "ok" and rec["expect_off_until_button"] is False


@pytest.mark.parametrize("graceful", [None, False])
def test_a_u64_line_board_that_stays_off_is_its_own_outcome_with_the_record(env, graceful):
    """Nothing answers after power is back: for the U64 line that is the expected end of a cycle, not an unexplained
    failure. It is still raised (a caller must not take the board for up), as its own OutletError subclass that
    carries the record with a distinct result, the decision made and the outlet back on."""
    ev = env
    plug = Plug(ev)
    with pytest.raises(po.OutletStaysOffError) as e:
        cycle(ev, plug, Client(ev, plug, u64e("0123abcd0"), None), host="u64e", graceful=graceful, up_timeout=0)
    assert isinstance(e.value, po.OutletError)
    rec = e.value.record
    assert rec["result"] == po.RESULT_STAYS_OFF != "ok" and "info" not in rec
    assert rec["expect_off_until_button"] is True and rec["poweroff"] is (graceful is None)
    assert rec["product"] == "Ultimate 64 Elite" and rec["uid"] == "DEF456"
    assert plug.on and ev[-1] == ("release",)


@pytest.mark.parametrize("host, before, after, kw", [
    ("c64u", info("0123abcd0"), None, {}),                                    # C64U: its power-on mode decides
    ("c64u", info("0123abcd0"), None, {"c64u_poweroff": True}),
    ("c64u", info("0123abcd0", product="C64 Ultimate (MK1)"), None, {}),      # nothing known either way
    ("u64e", u64e("0123abcd0"), info("0123abcd0", uid="FED789", product="Ultimate 64 Elite"), {}),  # wrong board
], ids=["c64u", "c64u-after-poweroff", "mk1", "u64e-wrong-board-answers"])
def test_only_a_silent_u64_line_board_gets_the_stay_off_outcome(env, host, before, after, kw):
    ev = env
    plug = Plug(ev)
    with pytest.raises(po.OutletError) as e:
        cycle(ev, plug, Client(ev, plug, before, after), host=host, up_timeout=0 if after is None else 5, **kw)
    assert not isinstance(e.value, po.OutletStaysOffError) and plug.on


def _fake_time():
    """sleep and clock for a wait that has to run out: the clock moves only when the code under test sleeps."""
    t = [0.0]
    return {"sleep": lambda s: t.__setitem__(0, t[0] + s), "clock": lambda: t[0]}


@pytest.mark.parametrize("host, before, kw, absent", [
    ("u64e", u64e("0123abcd0"), {}, "power button"),
    ("u64e", u64e("0123abcd0"), {"graceful": False}, "power button"),
    ("c64u", info("0123abcd0"), {}, "power-on mode"),
    ("c64u", info("0123abcd0"), {"c64u_poweroff": True}, "power-on mode"),
], ids=["u64e", "u64e-no-poweroff", "c64u", "c64u-after-poweroff"])
def test_a_board_that_answers_with_another_hash_is_up_and_is_not_told_to_be_powered_on(env, host, before, kw, absent):
    """--expect-hash after the cycle, and the bound board answers on another build for the whole wait: it is ON.
    That is a failed cycle naming both hashes, never the stay-off outcome, and nothing in it sends the operator to
    the power button (which would switch a running U64 off) or to the power-on mode."""
    ev = env
    plug = Plug(ev)
    after = dict(before, git_commit_hash="0123456789")
    with pytest.raises(po.OutletError) as e:
        cycle(ev, plug, Client(ev, plug, before, after), host=host, expect_git_hash="0123abcd0", up_timeout=10,
              **_fake_time(), **kw)
    msg = str(e.value)
    assert not isinstance(e.value, po.OutletStaysOffError)
    assert "0123456789" in msg and "0123abcd0" in msg
    assert absent not in msg and "powers up by itself" not in msg, msg
    assert plug.on and ev[-1] == ("release",)


def test_a_u64e_that_did_not_answer_before_the_cycle_is_not_called_a_u64e(env):
    """REST down before the cut: the product was never read, so the stay-off outcome is not claimed for it."""
    ev = env
    plug = Plug(ev)
    with pytest.raises(po.OutletError) as e:
        cycle(ev, plug, Down(ev, plug, None, None), host="u64e", up_timeout=0, log=_notices(ev))
    assert not isinstance(e.value, po.OutletStaysOffError) and ("notice",) not in ev and plug.on


def test_cli_reports_the_stay_off_outcome_with_its_record_and_its_own_exit_code(monkeypatch, capsys):
    """Exit 3, not 0 (the board is not up) and not 2 (nothing went wrong); the record still reaches stdout."""
    rec = {"result": po.RESULT_STAYS_OFF, "uid": "DEF456", "expect_off_until_button": True}

    def stays_off(host, **kw):
        raise po.OutletStaysOffError("nothing answered", rec)

    monkeypatch.setattr(po, "outlet_cycle", stays_off)
    assert po.main(["cycle", "u64e"]) == 3
    out = capsys.readouterr()
    assert json.loads(out.out) == rec and "nothing answered" in out.err

    def failed(host, **kw):
        raise po.OutletError("outlet does not read back OFF")

    monkeypatch.setattr(po, "outlet_cycle", failed)
    assert po.main(["cycle", "u64e"]) == 2
    assert capsys.readouterr().out == ""


def test_c64u_is_never_powered_off_by_default(env):
    """No poweroff on the C64U by default (it stores last-state OFF). The outlet is just cut and restored."""
    ev = env
    plug = Plug(ev)
    rec, _ = cycle(ev, plug, Client(ev, plug, info("0123abcd0"), info("0123abcd0")))
    assert [e for e in ev if e[0] != "get_info"] == [("acquire",), ("outlet", "OFF"), ("outlet", "ON"), ("release",)]
    assert rec["result"] == "ok" and rec["poweroff"] is False
    assert rec["graceful"] is False and rec["c64u_poweroff"] is False


def test_c64u_poweroff_needs_its_own_flag(env):
    ev = env
    plug = Plug(ev)
    with pytest.raises(po.OutletError):                 # graceful=True alone is refused, before switching
        cycle(ev, plug, Client(ev, plug, info("0123abcd0"), info("0123abcd0")), graceful=True)
    assert ev == [("acquire",), ("release",)]
    ev.clear()
    rec, _ = cycle(ev, plug, Client(ev, plug, info("0123abcd0"), info("0123abcd0")), c64u_poweroff=True)
    assert ("poweroff",) in ev and rec["poweroff"] is True
    assert rec["graceful"] is True and rec["c64u_poweroff"] is True


def test_the_c64u_flag_is_refused_on_another_device(env):
    ev = env
    plug = Plug(ev)
    with pytest.raises(po.OutletError):
        cycle(ev, plug, Client(ev, plug, u64e("x"), u64e("x")), host="u64e", c64u_poweroff=True)
    assert ev == [("acquire",), ("release",)]


# -- the poweroff decision is the /v1/info product, read under the lock, never a device id ------------------------

U64_LINE = ["Ultimate 64", "Ultimate 64 Elite"]
C64U_CLASS = ["C64 Ultimate", "Ultimate 64-II"]
OTHER = ["C64 Ultimate (MK1)", "Ultimate 99", None, ["C64 Ultimate"]]   # None: no product field; a list: malformed
POWEROFF, CUT, REFUSE = "poweroff", "cut", "refuse"
POLICY = (
    [(p, None, False, POWEROFF) for p in U64_LINE]
    + [(p, True, False, POWEROFF) for p in U64_LINE]
    + [(p, False, False, CUT) for p in U64_LINE]
    + [(p, g, True, REFUSE) for p in U64_LINE for g in (None, True)]
    + [(p, None, False, CUT) for p in C64U_CLASS]
    + [(p, False, False, CUT) for p in C64U_CLASS]
    + [(p, True, False, REFUSE) for p in C64U_CLASS]
    + [(p, g, True, POWEROFF) for p in C64U_CLASS for g in (None, True)]
    + [(p, None, False, CUT) for p in OTHER]
    + [(p, False, False, CUT) for p in OTHER]
    + [(p, True, False, REFUSE) for p in OTHER]
    + [(p, g, True, REFUSE) for p in OTHER for g in (None, True)]
)


def _info(h, product):
    i = info(h, product=product)
    if product is None:
        del i["product"]
    return i


@pytest.mark.parametrize("product, graceful, c64u_poweroff, want", POLICY)
def test_the_poweroff_decision_follows_the_product(env, product, graceful, c64u_poweroff, want):
    """The same unique_id under every product: only the product decides, and a refusal comes before any switching."""
    ev = env
    plug = Plug(ev)
    client = Client(ev, plug, _info("0123abcd0", product), _info("0123abcd0", product))
    if want == REFUSE:
        with pytest.raises(po.OutletError):
            cycle(ev, plug, client, graceful=graceful, c64u_poweroff=c64u_poweroff)
        assert ev == [("acquire",), ("release",)] and plug.on and not plug.was_off
        return
    head = [("acquire",), ("poweroff",)] if want == POWEROFF else [("acquire",)]
    if not isinstance(product, str):
        # cut, but nothing vouches for the board that answers afterwards: no product (or a malformed one) is not
        # accepted after the cycle just because it was reported before it
        with pytest.raises(po.OutletError):
            cycle(ev, plug, client, graceful=graceful, c64u_poweroff=c64u_poweroff)
        assert ev == head + [("outlet", "OFF"), ("outlet", "ON"), ("release",)] and plug.on
        return
    rec, _ = cycle(ev, plug, client, graceful=graceful, c64u_poweroff=c64u_poweroff)
    assert ev == head + [("outlet", "OFF"), ("outlet", "ON"), ("release",)]
    assert rec["result"] == "ok" and rec["poweroff"] is (want == POWEROFF) and plug.on
    assert rec["graceful"] is (want == POWEROFF)
    assert rec["c64u_poweroff"] is (want == POWEROFF and product in C64U_CLASS)
    assert rec["requested"] == {"graceful": graceful, "c64u_poweroff": c64u_poweroff}


@pytest.mark.parametrize("before", ["C64 Ultimate", "C64 Ultimate (MK1)"])
def test_a_different_product_after_the_cycle_is_an_identity_failure(env, before):
    """The bound unique_id answers after the cycle as a product that is neither known nor the one it reported before."""
    ev = env
    plug = Plug(ev)
    with pytest.raises(po.OutletError):
        cycle(ev, plug, Client(ev, plug, _info("0123abcd0", before), _info("0123abcd0", "Ultimate 99")))
    assert ev == [("acquire",), ("outlet", "OFF"), ("outlet", "ON"), ("release",)] and plug.on


class Down(Client):
    """REST does not answer before the cycle (a wedged or dead app); it answers after it."""

    def get_info(self):
        self.cycled = self.plug.was_off
        if not self.plug.on or not self.cycled:
            raise ConnectionError
        return self.after


@pytest.mark.parametrize("graceful, c64u_poweroff, want", [
    (None, False, CUT), (False, False, CUT), (True, False, REFUSE), (None, True, REFUSE), (True, True, REFUSE),
])
def test_rest_down_cuts_by_default_and_refuses_an_explicit_poweroff(env, graceful, c64u_poweroff, want):
    """With REST down nothing can be sent and the product is unknown: an explicit poweroff request cannot be honoured."""
    ev = env
    plug = Plug(ev)
    client = Down(ev, plug, None, info("0123abcd0"))
    if want == REFUSE:
        with pytest.raises(po.OutletError):
            cycle(ev, plug, client, graceful=graceful, c64u_poweroff=c64u_poweroff)
        assert ev == [("acquire",), ("release",)] and plug.on and not plug.was_off
        return
    rec, _ = cycle(ev, plug, client, graceful=graceful, c64u_poweroff=c64u_poweroff)
    assert ev == [("acquire",), ("outlet", "OFF"), ("outlet", "ON"), ("release",)]
    assert rec["result"] == "ok" and rec["poweroff"] is False
    assert rec["graceful"] is False and rec["c64u_poweroff"] is False


@pytest.mark.parametrize("argv, want", [
    (["cycle", "c64u"], {"graceful": None, "c64u_poweroff": False}),
    (["cycle", "c64u", "--no-graceful"], {"graceful": False, "c64u_poweroff": False}),
    (["cycle", "c64u", "--c64u-poweroff"], {"graceful": None, "c64u_poweroff": True}),
])
def test_cli_passes_the_c64u_flag_only_when_given(monkeypatch, argv, want):
    got = {}
    monkeypatch.setattr(po, "outlet_cycle", lambda host, **kw: got.update(kw) or {"result": "ok"})
    assert po.main(argv) == 0
    assert {k: got[k] for k in want} == want


def test_off_time_minimum(env):
    with pytest.raises(po.OutletError):
        cycle(env, Plug(env), None, off_s=3)
    assert env == []


def test_outlet_stuck_on_is_an_error_and_never_left_off(env):
    ev = env
    plug = Plug(ev, stuck=True)
    with pytest.raises(po.OutletError):
        cycle(ev, plug, Client(ev, plug, info("0123abcd0"), info("0123abcd0")))
    assert ev[-2] == ("outlet", "ON") and ev[-1] == ("release",)


def test_dead_app_still_gets_cut(env):
    ev = env
    plug = Plug(ev)
    rec, _ = cycle(ev, plug, Down(ev, plug, None, u64e("0123abcd0")), host="u64e")   # a U64E would get a poweroff
    assert ("poweroff",) not in ev and ("outlet", "OFF") in ev and rec["result"] == "ok"


C64U_HINT, POWEROFF_CLAUSE, GENERIC_HINT = "power-on mode", "last-state OFF", "powers up by itself"
HINTS = (C64U_HINT, POWEROFF_CLAUSE, GENERIC_HINT, STAYS_OFF)


@pytest.mark.parametrize("host,before,stage,kw,want", [
    ("c64u", info("0123abcd0"), "network", {}, [C64U_HINT]),
    ("c64u", info("0123abcd0"), "network", {"c64u_poweroff": True}, [C64U_HINT, POWEROFF_CLAUSE]),
    ("c64u", info("0123abcd0"), "identity", {}, []),
    ("c64u", info("0123abcd0", product="C64 Ultimate (MK1)"), "network", {}, [GENERIC_HINT]),
    ("u64e", u64e("0123abcd0"), "network", {}, [STAYS_OFF]),
    ("u64e", u64e("0123abcd0"), "network", {"graceful": False}, [STAYS_OFF]),
    ("u64e", u64e("0123abcd0"), "identity", {}, []),
], ids=["c64u-network", "c64u-network-after-poweroff", "c64u-identity", "mk1-network", "u64e-network",
        "u64e-network-no-poweroff", "u64e-identity"])
def test_the_power_up_hint_follows_only_a_device_that_did_not_come_back(env, host, before, stage, kw, want):
    """A board that never answered again gets the AC power-up hint for its product (the C64U's power-on mode, and
    the stored last-state OFF after a poweroff; the U64 line's button, with or without a poweroff; otherwise the
    generic one); a wrong board answering gets none."""
    ev = env
    plug = Plug(ev)
    after = None if stage == "network" else info("0123abcd0", uid="FED789", product=before["product"])
    with pytest.raises(po.OutletError) as e:
        cycle(ev, plug, Client(ev, plug, before, after), host=host, up_timeout=0 if stage == "network" else 5, **kw)
    msg = str(e.value)
    assert f"[{stage}]" in msg
    assert [h for h in HINTS if h in msg] == want, msg
    assert plug.on and ev[-1] == ("release",)


def test_wrong_device_behind_the_plug_refuses_before_cutting(env):
    ev = env
    plug = Plug(ev)
    with pytest.raises(po.OutletError):
        cycle(ev, plug, Client(ev, plug, info("x", uid="DEF456"), None))
    assert ("outlet", "OFF") not in ev


def test_dry_run_reads_the_plug_only(env):
    ev = env
    rec, _ = cycle(ev, Plug(ev), None, dry_run=True, graceful=True)
    assert rec["result"] == "dry-run ok" and rec["outlet_on"] is True and ev == []
    # the request is recorded, but not as the decision: that needs /v1/info, which a dry run never reads
    assert rec["requested"] == {"graceful": True, "c64u_poweroff": False}
    assert rec["graceful"] is None and rec["c64u_poweroff"] is None


BENCH_TOML = ('[devices.abc123]\noutlet = "http://192.0.2.200"\noutlet_kind = "tasmota"\n'
              '[devices.def456]\nram_run = true\n'
              '[devices.0a0b0c]\noutlet = "http://192.0.2.201"\noutlet_kind = "shelly-gen1"\n')


def test_binding_from_bench_toml(tmp_path):
    p = tmp_path / "bench.toml"
    p.write_text(BENCH_TOML)
    assert po.outlet_binding("ABC123", p) == {"outlet": "http://192.0.2.200", "outlet_kind": "tasmota"}
    # a table without the outlet keys; no table at all; a plug kind this script has no driver for
    for uid in ("DEF456", "FED789", "0A0B0C"):
        with pytest.raises(po.OutletError, match="no outlet bound"):
            po.outlet_binding(uid, p)


def test_the_cycle_reads_its_binding_from_the_bench_file(env, tmp_path, monkeypatch):
    p = tmp_path / "bench.toml"
    p.write_text(BENCH_TOML)
    monkeypatch.setenv("C64_BENCH_BINDINGS_FILE", str(p))
    seen = []
    rec, _ = cycle(env, Plug(env), None, binding=None, dry_run=True, outlet_factory=lambda b: seen.append(b) or Plug(env))
    assert rec["outlet"] == "http://192.0.2.200" and seen == [{"outlet": "http://192.0.2.200", "outlet_kind": "tasmota"}]
    with pytest.raises(po.OutletError, match="no outlet bound"):
        cycle(env, Plug(env), None, host="u64e", binding=None, dry_run=True)


@pytest.mark.parametrize("text,reason", [
    (None, "does not exist"),
    ('[devices.abc123]\noutlet = 5\noutlet_kind = "tasmota"\n', "outlet must be"),
    ('[devices.abc123]\nhosts = ["192.0.2.26"]\noutlet = "http://p"\noutlet_kind = "tasmota"\n', "unknown key"),
], ids=["missing", "wrong-type", "unknown-key"])
def test_a_missing_or_broken_bench_file_refuses_the_cycle(env, tmp_path, monkeypatch, text, reason):
    p = tmp_path / "bench.toml"
    if text is not None:
        p.write_text(text)
    monkeypatch.setenv("C64_BENCH_BINDINGS_FILE", str(p))
    with pytest.raises(po.OutletError, match=reason) as e:
        cycle(env, Plug(env), None, binding=None, dry_run=True)
    assert str(p) in str(e.value) and env == []


def test_drivers_build_the_documented_urls():
    urls = []
    s = po.ShellyGen2("http://p/", fetch=lambda u: urls.append(u) or {"output": False})
    s.set(False)
    assert s.is_on() is False
    t = po.Tasmota("http://q", fetch=lambda u: urls.append(u) or {"POWER": "ON"})
    t.set(True)
    assert t.is_on() is True
    assert urls == ["http://p/rpc/Switch.Set?id=0&on=false", "http://p/rpc/Switch.GetStatus?id=0",
                    "http://q/cm?cmnd=Power%20On", "http://q/cm?cmnd=Power"]


# -- switching needs the device's lock; reading the plug does not ----------------------------------------------

HOST = "192.0.2.1"      # TEST-NET-1; urlopen is replaced, so nothing is sent anywhere


@pytest.fixture
def wire(monkeypatch):
    """Record every plug URL the real classes would open."""
    import io
    urls = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(url, timeout=None):
        urls.append(url)
        return Resp(b'{"output": true, "POWER": "ON"}')
    monkeypatch.setattr(po.urllib.request, "urlopen", urlopen)
    monkeypatch.delenv("C64U_LOCK_PID", raising=False)
    return urls


def test_switching_refuses_without_the_lock(wire):
    for plug in (po.ShellyGen2("http://p", host=HOST), po.Tasmota("http://q", host=HOST), po.ShellyGen2("http://p")):
        with pytest.raises(jl.DeviceLockNotHeldError):
            plug.set(False)
    assert wire == []


def test_switching_under_the_lock(wire, tmp_path):
    from c64_test_harness.backends.device_lock import DeviceLock as RealLock
    lock = RealLock(HOST, lock_dir=tmp_path / "locks", heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    try:
        po.ShellyGen2("http://p", host=HOST).set(False)
        po.Tasmota("http://q", host=HOST).set(True)
    finally:
        lock.release()
    assert wire == ["http://p/rpc/Switch.Set?id=0&on=false", "http://q/cm?cmnd=Power%20On"]


def test_status_and_dry_run_read_the_plug_and_never_reach_the_switch(wire, monkeypatch, capsys):
    def no_switch(*a, **k):
        raise AssertionError("the read path reached _switch")
    monkeypatch.setattr(po, "_switch", no_switch)
    monkeypatch.setattr(po, "outlet_binding", lambda uid, path=None: dict(BIND))
    monkeypatch.setattr(jl, "normalize_device_host", lambda h: "uid-abc123")
    assert po.main(["status", "c64u"]) == 0
    rec = po.outlet_cycle("c64u", binding=dict(BIND), dry_run=True, log=lambda m: None)
    assert rec["outlet_on"] is True and rec["result"] == "dry-run ok"
    assert wire == ["http://plug/rpc/Switch.GetStatus?id=0"] * 2


@pytest.mark.parametrize("url", [
    po.ShellyGen2("http://p").switch_url(True), po.ShellyGen2("http://p").switch_url(False),
    po.Tasmota("http://q").switch_url(True), po.Tasmota("http://q").switch_url(False),
    "http://q/cm?cmnd=Power%20Toggle", "http://q/cm?cmnd=Power&cmnd=Power%20Off", "http://q/cm?cmnd=Backlog%20Power%20Off",
    "http://p/rpc/Switch.Toggle?id=0", "http://p/rpc/Switch.GetStatus?id=0&on=false", "http://p/",
])
def test_the_read_path_refuses_anything_but_a_status_url(wire, url):
    """_read_plug runs without the lock, and a Shelly Gen2 Switch.Set is a plain GET: it must not send one."""
    with pytest.raises(po.OutletError):
        po._read_plug(url, 1.0)
    assert wire == []


@pytest.mark.parametrize("url", ["http://p/rpc/Switch.GetStatus?id=0", "http://q/cm?cmnd=Power"])
def test_the_read_path_reads_a_status_url(wire, url):
    po._read_plug(url, 1.0)
    assert wire == [url]


def test_no_graceful_and_the_c64u_poweroff_flag_contradict_and_are_refused(env, monkeypatch):
    """--no-graceful says "never power off", --c64u-poweroff says "power off": neither wins, the run is refused."""
    ev = env
    plug = Plug(ev)
    with pytest.raises(po.OutletError):
        cycle(ev, plug, Client(ev, plug, info("0123abcd0"), info("0123abcd0")), graceful=False, c64u_poweroff=True)
    assert ev == []
    called = []
    monkeypatch.setattr(po, "outlet_cycle", lambda host, **kw: called.append(kw) or {"result": "ok"})
    with pytest.raises(SystemExit) as e:
        po.main(["cycle", "c64u", "--no-graceful", "--c64u-poweroff"])
    assert e.value.code == 2 and called == []


# -- the bench file's `product` key: stands in for /v1/info only when the board does not answer (#621) -------------

class Silent(Client):
    """REST answers neither before nor after the cycle."""

    def get_info(self):
        raise ConnectionError


@pytest.mark.parametrize("product", U64_LINE)
def test_a_silent_board_the_bench_file_names_as_u64_line_is_off_awaiting_the_button(env, product):
    ev = env
    plug = Plug(ev)
    said = []

    def log(m):
        said.append(m)
        if STAYS_OFF in m:
            ev.append(("notice",))

    with pytest.raises(po.OutletStaysOffError) as e:
        cycle(ev, plug, Silent(ev, plug, None, None), host="u64e", up_timeout=0, log=log,
              binding=dict(BIND, product=product))
    assert ev == [("acquire",), ("notice",), ("outlet", "OFF"), ("outlet", "ON"), ("notice",), ("release",)]
    rec = e.value.record
    assert rec["result"] == po.RESULT_STAYS_OFF and rec["expect_off_until_button"] is True and plug.on
    assert rec["product"] is None and rec["bound_product"] == product and rec["poweroff"] is False
    assert any("bench bindings" in m and repr(product) in m for m in said), said


@pytest.mark.parametrize("product, want", [(p, [C64U_HINT]) for p in C64U_CLASS]
                         + [("C64 Ultimate (MK1)", [GENERIC_HINT])])
def test_a_silent_board_of_another_bound_product_gets_that_products_hint(env, product, want):
    ev = env
    plug = Plug(ev)
    with pytest.raises(po.OutletError) as e:
        cycle(ev, plug, Silent(ev, plug, None, None), up_timeout=0, binding=dict(BIND, product=product))
    msg = str(e.value)
    assert not isinstance(e.value, po.OutletStaysOffError)
    assert [h for h in HINTS if h in msg] == want, msg
    assert "could not be read" not in msg and "bench bindings" in msg and repr(product) in msg


@pytest.mark.parametrize("product", U64_LINE + C64U_CLASS)
@pytest.mark.parametrize("kw", [{"graceful": True}, {"c64u_poweroff": True}])
def test_the_bound_product_never_authorises_a_poweroff_of_a_silent_board(env, product, kw):
    ev = env
    plug = Plug(ev)
    with pytest.raises(po.OutletError):
        cycle(ev, plug, Silent(ev, plug, None, None), binding=dict(BIND, product=product), up_timeout=0, **kw)
    assert ev == [("acquire",), ("release",)] and plug.on


def _disagreements(said):
    return [m for m in said if "disagrees" in m]


@pytest.mark.parametrize("live, bound, stays_off, powered_off", [
    ("Ultimate 64 Elite", "C64 Ultimate", True, True),
    ("Ultimate 64-II", "Ultimate 64 Elite", False, False),
])
def test_a_live_answer_wins_over_the_bound_product_and_the_disagreement_is_said(env, live, bound, stays_off,
                                                                                 powered_off):
    ev = env
    plug = Plug(ev)
    said = []
    i = info("0123abcd0", product=live)
    rec, _ = cycle(ev, plug, Client(ev, plug, i, i), log=said.append, binding=dict(BIND, product=bound))
    assert rec["product"] == live and rec["bound_product"] == bound
    assert rec["expect_off_until_button"] is stays_off and rec["poweroff"] is powered_off
    [m] = _disagreements(said)
    assert repr(live) in m and repr(bound) in m


@pytest.mark.parametrize("live, bound", [(None, "Ultimate 64 Elite"), ("Ultimate 99", "Ultimate 64")])
def test_an_answering_board_with_an_unusable_product_is_not_given_the_bound_one(env, live, bound):
    """It answered, so the key is not consulted: no stay-off outcome, even when nothing answers afterwards."""
    ev = env
    plug = Plug(ev)
    said = []
    with pytest.raises(po.OutletError) as e:
        cycle(ev, plug, Client(ev, plug, _info("0123abcd0", live), None), up_timeout=0, log=said.append,
              binding=dict(BIND, product=bound))
    assert not isinstance(e.value, po.OutletStaysOffError)
    assert [h for h in HINTS if h in str(e.value)] == [GENERIC_HINT]
    assert "did not answer before the cut" not in str(e.value)
    assert len(_disagreements(said)) == 1


@pytest.mark.parametrize("bound", ["Ultimate 64-II", None])
def test_no_disagreement_is_said_when_the_key_matches_or_is_absent(env, bound):
    ev = env
    plug = Plug(ev)
    said = []
    i = info("0123abcd0")
    b = dict(BIND) if bound is None else dict(BIND, product=bound)
    rec, _ = cycle(ev, plug, Client(ev, plug, i, i), log=said.append, binding=b)
    assert rec["bound_product"] == bound and _disagreements(said) == []


def test_an_answer_after_the_cycle_wins_over_the_bound_product(env):
    """Silent before, answers after as another product: the live one is what the record's expectation follows."""
    ev = env
    plug = Plug(ev)
    said = []
    rec, _ = cycle(ev, plug, Down(ev, plug, None, info("0123abcd0")), log=said.append,
                   binding=dict(BIND, product="Ultimate 64 Elite"))
    assert rec["result"] == "ok" and rec["expect_off_until_button"] is False
    [m] = _disagreements(said)
    assert "'Ultimate 64-II'" in m and "'Ultimate 64 Elite'" in m


def test_an_answer_on_another_build_after_a_silent_start_still_reports_the_disagreement(env):
    ev = env
    plug = Plug(ev)
    said = []
    with pytest.raises(po.OutletError) as e:
        cycle(ev, plug, Down(ev, plug, None, info("0123456789")), log=said.append, expect_git_hash="0123abcd0",
              up_timeout=10, binding=dict(BIND, product="Ultimate 64 Elite"), **_fake_time())
    assert not isinstance(e.value, po.OutletStaysOffError) and len(_disagreements(said)) == 1


def test_a_silent_board_the_bench_file_names_as_mk1_is_accepted_when_it_answers(env):
    ev = env
    plug = Plug(ev)
    said = []
    rec, _ = cycle(ev, plug, Down(ev, plug, None, info("0123abcd0", product="C64 Ultimate (MK1)")), log=said.append,
                   binding=dict(BIND, product="C64 Ultimate (MK1)"))
    assert rec["result"] == "ok" and rec["info"]["product"] == "C64 Ultimate (MK1)"
    assert rec["expect_off_until_button"] is False and _disagreements(said) == []


def test_the_bound_product_does_not_excuse_another_unique_id(env):
    ev = env
    plug = Plug(ev)
    said = []
    after = info("0123abcd0", uid="DEF456", product="Ultimate 99")   # another board: its product says nothing
    with pytest.raises(po.OutletError, match=r"\[identity\].*unique_id"):
        cycle(ev, plug, Down(ev, plug, None, after), log=said.append,
              binding=dict(BIND, product="C64 Ultimate (MK1)"))
    assert _disagreements(said) == []


@pytest.mark.parametrize("live", ["C64 Ultimate (MK1)", "Ultimate 99"])
def test_a_refused_product_after_a_silent_start_still_reports_the_disagreement(env, live):
    ev = env
    plug = Plug(ev)
    said = []
    with pytest.raises(po.OutletError, match=r"\[identity\].*product"):
        cycle(ev, plug, Down(ev, plug, None, info("0123abcd0", product=live)), log=said.append,
              binding=dict(BIND, product="Ultimate 64 Elite"))
    [m] = _disagreements(said)
    assert repr(live) in m and repr("Ultimate 64 Elite") in m


@pytest.mark.parametrize("after_hash, after_product", [
    ("0123abcd0", "C64 Ultimate"),              # accepted
    ("0123abcd0", "Ultimate 99"),               # refused at identity
    ("0123456789", "C64 Ultimate"),             # another build
], ids=["accepted", "refused", "other-build"])
def test_a_product_that_changes_across_the_cycle_is_compared_with_the_key_again(env, after_hash, after_product):
    """The first answer matched the key; the one after the cycle does not."""
    ev = env
    plug = Plug(ev)
    said = []
    client = Client(ev, plug, info("0123abcd0"), info(after_hash, product=after_product))
    try:
        cycle(ev, plug, client, log=said.append, expect_git_hash="0123abcd0", up_timeout=10,
              binding=dict(BIND, product="Ultimate 64-II"), **_fake_time())
    except po.OutletError:
        pass
    [m] = _disagreements(said)
    assert repr(after_product) in m


def test_a_disagreement_that_stands_across_the_cycle_is_said_once_when_the_build_differs(env):
    ev = env
    plug = Plug(ev)
    said = []
    with pytest.raises(po.OutletError):
        cycle(ev, plug, Client(ev, plug, info("0123abcd0"), info("0123456789")), log=said.append,
              expect_git_hash="0123abcd0", up_timeout=10, binding=dict(BIND, product="C64 Ultimate"), **_fake_time())
    assert len(_disagreements(said)) == 1


@pytest.mark.parametrize("extra, want", [('product = "Ultimate 64 Elite"\n', {"bound_product": "Ultimate 64 Elite"}),
                                         ("", {})], ids=["key", "no-key"])
def test_status_prints_the_key_as_bound_product_not_as_a_read_product(env, wire, tmp_path, monkeypatch, capsys,
                                                                      extra, want):
    p = tmp_path / "bench.toml"
    p.write_text('[devices.def456]\noutlet = "http://192.0.2.200"\noutlet_kind = "tasmota"\n' + extra)
    monkeypatch.setenv("C64_BENCH_BINDINGS_FILE", str(p))
    assert po.main(["status", "u64e"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"uid": "DEF456", "outlet": "http://192.0.2.200", "outlet_kind": "tasmota", "on": True, **want}


def test_the_product_key_is_read_from_the_bench_file(env, tmp_path, monkeypatch):
    p = tmp_path / "bench.toml"
    p.write_text('[devices.def456]\noutlet = "http://192.0.2.200"\noutlet_kind = "tasmota"\n'
                 'product = "Ultimate 64 Elite"\n')
    monkeypatch.setenv("C64_BENCH_BINDINGS_FILE", str(p))
    assert po.outlet_binding("DEF456")["product"] == "Ultimate 64 Elite"
    plug = Plug(env)
    with pytest.raises(po.OutletStaysOffError):
        cycle(env, plug, Silent(env, plug, None, None), host="u64e", binding=None, up_timeout=0,
              outlet_factory=lambda b: plug)


def test_a_bad_product_key_refuses_before_any_outlet_action(env, tmp_path, monkeypatch):
    p = tmp_path / "bench.toml"
    p.write_text('[devices.abc123]\noutlet = "http://192.0.2.200"\noutlet_kind = "tasmota"\nproduct = "u64e"\n')
    monkeypatch.setenv("C64_BENCH_BINDINGS_FILE", str(p))
    built = []
    with pytest.raises(po.OutletError, match="product must be"):
        cycle(env, Plug(env), None, binding=None, outlet_factory=lambda b: built.append(b) or Plug(env))
    assert built == [] and env == []
