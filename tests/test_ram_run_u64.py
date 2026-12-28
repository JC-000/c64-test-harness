"""Device-free tests of scripts/ram_run_u64.py: the gates around a U64E RAM-run ("Run Update" on a RAM image).

The telnet menu is tests/remote_menu_fake.py on 127.0.0.1, driven by the harness's Remote Menu driver; REST, FTP
and the lock are stand-ins that record calls. Nothing here talks to a device.
"""
import hashlib
import json
import os
import struct
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts"))
import jtag_load as jl  # noqa: E402
import ram_run_u64 as rr  # noqa: E402
from c64_test_harness.backends.device_lock import DeviceLock, held_by_this_process_in_any_dir  # noqa: E402
from c64_test_harness.backends.ultimate64_client import (  # noqa: E402
    Ultimate64Client, Ultimate64ConfigVerifyError)
from c64_test_harness.backends.ultimate64_remote_menu import (  # noqa: E402
    RemoteMenuTiming, Ultimate64RemoteMenu)
from lock_shell_fake import FORGED_IDS, FORGED_KW, fake_lock_shell, forge  # noqa: E402
from remote_menu_fake import Entry, FakeUltimate  # noqa: E402

FAST = RemoteMenuTiming(connect_timeout=2.0, first_byte_timeout=0.5, idle_gap=0.03, max_drain=5.0,
                        poll_interval=0.05, first_probe_delay=0.05)
MENU_KEYS = {"UP", "DOWN", "RIGHT", "LEFT", "PAGEUP", "PAGEDOWN", "ENTER", "o"}


class Lock:
    def __init__(self, ev, name, allow_nested=False):
        self.ev, self.name = ev, name

    def acquire(self, timeout=None):
        self.ev.append(("acquire",))
        return True

    def release(self):
        self.ev.append(("release",))


class Client:
    def __init__(self, ev, script):
        self.ev, self.script = ev, list(script)

    def __call__(self, host, timeout=5.0):
        return self

    def get_info(self):
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if item is None:
            raise ConnectionError
        return item


class Storage:
    """FTP put/delete, recorded; with a fake menu, the upload appears in its listing (as *kind*, unless not listed)."""

    def __init__(self, ev, fake=None, listed=True, kind=None):
        self.ev, self.fake, self.listed, self.kind = ev, fake, listed, kind

    def storage_put_file(self, host, path, data, overwrite=False):
        self.ev.append(("put", path, hashlib.sha256(data).hexdigest()))
        if self.fake is not None and self.listed:
            d, name = path.rsplit("/", 1)
            kind = self.kind or name.rsplit(".", 1)[1].upper()
            self.fake.tree.setdefault(d + "/", []).append(Entry(name, kind, "1272K"))

    def storage_delete_file(self, host, path, missing_ok=False):
        self.ev.append(("delete", path))
        if self.fake is not None:
            d, name = path.rsplit("/", 1)
            self.fake.tree[d + "/"] = [e for e in self.fake.tree.get(d + "/", []) if e.name != name]


def info(h="9e8d7c6b5", uid="ABC123", product="Ultimate 64 Elite"):
    return {"unique_id": uid, "product": product, "git_commit_hash": h}


APP, STUB, MAGIC = 0x3001000, 0x3000000, 0x524D4152


def rec(load, payload, start):
    return struct.pack("<III", load, len(payload), start) + payload


def stub(app_len, magic=MAGIC, stage=APP):
    """A stub as tools/make_ramrun.py leaves it: code, then ramrun_params filled in."""
    return b"\x13" * 40 + struct.pack("<IIIII", magic, stage, 0x0, app_len, 0x20)


def ramrun_image(app=b"\xa5" * 64):
    """What make_ramrun.py writes: the app at the staging address with start 0, then the stub, start = stub."""
    return rec(APP, app, 0) + rec(STUB, stub(len(app)), STUB)


# /USB1 as the failing runs' logged screens drew it (2026-11-13, twice, and 2026-11-10): directories first, then
# the files. Upstream select_entry's default bound
# (max_steps=30, 21 visible rows) scans three screens and stops with the cursor at index 60, so the logged screen
# shows indexes 40-60; 40 directories therefore come before "mp33r10". About 100 entries, as the failure notes say.
LOGGED_DIRS = ["mp33r10", "mp33r8", "MP33r9", "N", "O", "P", "p1052", "printer", "printer-eb02e9", "Q", "R",
               "S", "SIDs etc", "T", "tlsbench", "U", "uaf", "ultimate_3.10", "ultimate_3.10a", "ultimate_3.14a",
               "V", "W", "Wheels_64_1999_CHS", "Wheels_64_1999_CHS working", "Wheels_64_1999_Click_Here_Software",
               "Wheels_64_1999_Click_working", "X", "x14", "x23", "x38", "x5"]
USB1_LONG = ([Entry(f"dir{i:02d}", "DIR") for i in range(40)] + [Entry(n, "DIR") for n in LOGGED_DIRS]
             + [Entry(f"y{i:02d}", "DIR") for i in range(20)]
             + [Entry("rr71b913.u64", "U64", "1272K"), Entry("update_m3.u64", "U64", "5609K")])


# The RAM-run binding is a key in the device's bench.toml table (fake ids; the real ones are local config).
BENCH_TOML = """\
[devices.abc123]
ram_run = true

[devices.def456]
outlet = "http://192.0.2.200"
outlet_kind = "tasmota"

[devices.fed789]
ram_run = false
"""
KEYS = {"u64e": "uid-abc123", "unkeyed": "uid-def456", "keyed-false": "uid-fed789", "untabled": "uid-0a0b0c"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    toml = tmp_path / "bench.toml"
    toml.write_text(BENCH_TOML)
    monkeypatch.setenv("C64_BENCH_BINDINGS_FILE", str(toml))
    monkeypatch.setattr(jl, "normalize_device_host", lambda h: KEYS.get(h, h))
    img = tmp_path / "r.u64"
    img.write_bytes(ramrun_image())
    return [], img, hashlib.sha256(img.read_bytes()).hexdigest()


@pytest.fixture
def menu(tmp_path):
    """make(tree=None, **knobs) -> (fake, menu_factory). Holds the DeviceLock the driver checks for 127.0.0.1,
    as jl._Locked does for the real host."""
    fakes = []
    lock = DeviceLock("127.0.0.1", lock_dir=tmp_path / "locks", heartbeat_interval=None)
    assert lock.acquire(timeout=5)

    def make(tree=None, **kw):
        fake = FakeUltimate(tree=tree if tree is not None else {"/USB1/": [Entry("Backups", "DIR")]}, **kw)
        host, port = fake.start()
        fakes.append(fake)
        return fake, lambda h: Ultimate64RemoteMenu(host, port=port, timing=FAST, connector=fake.connector)

    yield make
    lock.release()
    for f in fakes:
        for s in f.sessions:
            assert set(s.keys) <= MENU_KEYS, s.keys
        f.stop()


def ticks():
    """A clock that advances one second per reading, so a REST wait never runs in real time."""
    t = [0.0]
    return lambda: t.__setitem__(0, t[0] + 1) or t[0]


def no_menu(host):
    raise AssertionError("the telnet menu was reached")


def run(env, client_script, m=None, storage=None, **kw):
    ev, img, sha = env
    fake, factory = m if m is not None else (None, no_menu)
    args = dict(sha256=sha, expect_git_hash="9e8d7c6b5", lock_factory=lambda n, allow_nested=False: Lock(ev, n),
                client_factory=Client(ev, client_script), menu_factory=factory,
                storage=storage or Storage(ev, fake), sleep=lambda s: None, clock=ticks(), log=lambda m: None)
    args.update(kw)
    return rr.ram_run("u64e", img, **args)


def committing(fake):
    return [s for s in fake.sessions if s.commits]


def test_success_sequence(env, menu):
    ev, img, sha = env
    fake, factory = menu()
    rec = run(env, [info("a1b2c3d45"), info("a1b2c3d45"), None, info("9e8d7c6b5")], (fake, factory))
    assert rec["result"] == "ok" and rec["menu"][0] == "Run Update"
    assert [e[0] for e in ev] == ["acquire", "put", "delete", "release"]
    assert ev[1] == ("put", "/USB1/rr9e8d7c.u64", sha)
    assert fake.all_commits() == [("Run Update", "/USB1/")]
    (s,) = committing(fake)
    # Opening the context menu, then the one Run Update. Raw bytes: the fake logs no keys once the app has stopped.
    assert bytes(s.raw).count(b"\r") == 2


def test_pinned_hash_refuses_before_lock(env):
    ev = env[0]
    with pytest.raises(jl.JtagLoadError) as e:
        run(env, [info()], sha256="0" * 64)
    assert e.value.stage == "hash" and ev == []


def test_a_device_whose_table_sets_ram_run_is_bound(env):
    assert rr.bound_u64("u64e") == "ABC123"


@pytest.mark.parametrize("host", ["192.0.2.26", "unkeyed", "keyed-false", "untabled"])
def test_a_device_without_ram_run_is_refused_before_anything(env, host):
    """Not in the alias map, a table without the key, ram_run = false, and a uid- key with no table."""
    ev, img, sha = env
    with pytest.raises(jl.JtagLoadError) as e:
        rr.ram_run(host, img, sha256=sha, expect_git_hash="x", storage=Storage(ev),
                   lock_factory=lambda n, allow_nested=False: Lock(ev, n))
    assert e.value.stage == "binding" and ev == []


@pytest.mark.parametrize("text", [None, "[devices.abc123]\nram_run = 1\n", "[devices.abc123]\nram_run = true\nramrun = true\n"],
                         ids=["missing", "wrong-type", "unknown-key"])
def test_a_missing_or_broken_bench_file_refuses_before_anything(env, tmp_path, text):
    ev, img, sha = env
    p = tmp_path / "bench.toml"
    p.unlink()
    if text is not None:
        p.write_text(text)
    with pytest.raises(jl.JtagLoadError, match="bench.toml") as e:
        rr.ram_run("u64e", img, sha256=sha, expect_git_hash="x", storage=Storage(ev),
                   lock_factory=lambda n, allow_nested=False: Lock(ev, n))
    assert e.value.stage == "binding" and ev == []


def test_other_product_answering_refuses_before_upload(env):
    ev = env[0]
    with pytest.raises(jl.JtagLoadError):
        run(env, [info(product="Ultimate 64-II")])
    assert not any(e[0] == "put" for e in ev)


def test_no_run_update_entry_aborts_and_cleans_up(env, menu):
    ev = env[0]
    fake, factory = menu()
    with pytest.raises(jl.JtagLoadError) as e:
        run(env, [info("a1b2c3d45")], (fake, factory), storage=Storage(ev, fake, kind="PRG"))
    assert e.value.stage == "menu" and "Run Update" in str(e.value)
    assert ("delete", "/USB1/rr9e8d7c.u64") in ev and fake.all_commits() == []


def test_same_hash_after_restart_is_not_success(env, menu):
    t = [0.0]
    with pytest.raises(jl.JtagLoadError) as e:
        run(env, [info("a1b2c3d45"), None, info("a1b2c3d45")], menu(), up_timeout=10,
            clock=lambda: t.__setitem__(0, t[0] + 1) or t[0])
    assert e.value.stage == "network"


def test_never_runs_another_file(env, menu):
    """The upload is not in the listing (it did not land, or the listing is another folder's) while another lane's
    rr file is: an exact-name search refuses, where a prefix search would have offered the neighbour."""
    ev = env[0]
    fake, factory = menu({"/USB1/": [Entry("rr9e8d7e.u64", "U64", "1272K"), Entry("rr9e8d7c6.u64", "U64", "1K")]})
    with pytest.raises(jl.JtagLoadError) as e:
        run(env, [info("a1b2c3d45")], (fake, factory), storage=Storage(ev, fake, listed=False))
    assert e.value.stage == "menu" and "not in /USB1/" in str(e.value)
    assert fake.all_commits() == [] and ("delete", "/USB1/rr9e8d7c.u64") in ev


def test_never_runs_another_menu_entry(env, menu):
    """A highlight that does not move where the key says (UP and DOWN swapped) stops before any ENTER on it."""
    ev = env[0]
    fake, factory = menu(menu_initial=2, menu_keys_swapped=True)
    with pytest.raises(jl.JtagLoadError) as e:
        run(env, [info("a1b2c3d45")], (fake, factory))
    assert e.value.stage == "menu" and fake.all_commits() == [] and ("delete", "/USB1/rr9e8d7c.u64") in ev


def test_the_proof_waits_down_timeout_plus_up_timeout(env, menu):
    """The old app reads the file (down_timeout) before the new one boots (up_timeout): the expected hash first
    shows after more than up_timeout's worth of polls and within the sum, and the run passes."""
    script = [info("a1b2c3d45")] + [info("a1b2c3d45")] * 8 + [info("9e8d7c6b5")]
    rec = run(env, script, menu(), down_timeout=10, up_timeout=5)
    assert rec["result"] == "ok" and rec["info"]["git_commit_hash"] == "9e8d7c6b5"


def test_hash_change_proves_restart_without_seeing_the_drop(env, menu):
    rec = run(env, [info("a1b2c3d45"), info("9e8d7c6b5")], menu())
    assert rec["result"] == "ok" and rec["info"]["git_commit_hash"] == "9e8d7c6b5"


def lane_call(env, fake, factory, volume, client_script, **kw):
    """ram_run exactly as its callers call it: image path, sha256=,
    expect_git_hash=, volume= (and stem=); only the device stand-ins are injected."""
    ev, img, sha = env
    return rr.ram_run("u64e", img, sha256=sha, expect_git_hash="9e8d7c6b5", volume=volume, **kw,
                      lock_factory=lambda n, allow_nested=False: Lock(ev, n), client_factory=Client(ev, client_script),
                      menu_factory=factory, storage=Storage(ev, fake), sleep=lambda s: None, clock=ticks(),
                      log=lambda m: None)


def test_long_usb1_listing_from_the_failing_runs(env, menu):
    fake, factory = menu({"/USB1/": list(USB1_LONG)})
    rec = lane_call(env, fake, factory, "USB1", [info("a1b2c3d45"), info("9e8d7c6b5")])
    assert rec["result"] == "ok"
    assert fake.all_commits() == [("Run Update", "/USB1/")]
    (s,) = committing(fake)
    assert bytes(s.raw).count(b"\r") == 2 and "PAGEDOWN" in s.keys
    assert ("delete", "/USB1/rr9e8d7c.u64") in env[0]


def test_one_file_folder(env, menu):
    fake, factory = menu({"/USB1/": [Entry("rrone", "DIR")], "/USB1/rrone/": []})
    rec = lane_call(env, fake, factory, "USB1/rrone", [info("a1b2c3d45"), info("9e8d7c6b5")], stem="st1")
    assert rec["result"] == "ok"
    assert fake.all_commits() == [("Run Update", "/USB1/rrone/")]


def test_the_menu_path_itself_refuses_a_plain_image(menu):
    """run_update_ramrun skips the flash path's power-off wait, so it checks the image again before connecting."""
    fake, factory = menu({"/USB1/": [Entry("plain.u64", "U64", "1K")]})
    with pytest.raises(jl.JtagLoadError) as e:
        rr.run_update_ramrun(factory("127.0.0.1"), "/USB1/plain.u64", rec(STUB, b"\x5a" * 256, STUB),
                             log=lambda m: None)
    assert e.value.stage == "image" and fake.connect_attempts == 0


def test_a_missing_file_in_a_long_listing_stops_at_the_end_of_it(env, menu):
    """The upload did not land in the /USB1 of the failing runs: the search pages down once past the last screen,
    sees nothing move, and stops. Bounded in keys sent to a menu that other lanes share, not in wall time."""
    ev = env[0]
    fake, factory = menu({"/USB1/": list(USB1_LONG)})
    with pytest.raises(jl.JtagLoadError) as e:
        run(env, [info("a1b2c3d45")], (fake, factory), storage=Storage(ev, fake, listed=False))
    assert e.value.stage == "menu" and "RemoteMenuNotFoundError" in str(e.value) and "not in /USB1/" in str(e.value)
    (s,) = fake.sessions
    pages = -(-len(USB1_LONG) // (21 // 2))           # PAGEDOWN moves half the 21-row window (tree_browser.cc)
    # 2 DOWN + RIGHT to reach /USB1, one PAGEUP that finds the top, the pages, and one PAGEDOWN that moves nothing.
    assert s.keys.count("PAGEDOWN") <= pages + 1 and len(s.keys) <= 2 + 1 + 1 + pages + 1, s.keys
    assert fake.all_commits() == [] and ("delete", "/USB1/rr9e8d7c.u64") in ev


def test_a_key_that_moves_nothing_stops_the_search(env, menu):
    """The cursor is read back after every key: a DOWN that drew nothing is not resent, and nothing is run."""
    ev = env[0]
    root = [("USB1", "Ultra Fit", "Ready"), ("Temp", "RAM Disk", "Ready"), ("Flash", "Flash Disk", "Ready")]
    fake, factory = menu({"/USB1/": [Entry("Backups", "DIR")]}, root=root, dead_keys=("DOWN",))
    with pytest.raises(jl.JtagLoadError) as e:
        run(env, [info("a1b2c3d45")], (fake, factory))
    assert e.value.stage == "menu" and "no visible effect" in str(e.value)
    (s,) = fake.sessions
    assert s.keys.count("DOWN") == 1 and fake.all_commits() == [] and ("delete", "/USB1/rr9e8d7c.u64") in ev


def _with_image(env, data):
    ev, img, _ = env
    img.write_bytes(data)
    return ev, img, hashlib.sha256(data).hexdigest()


def test_plain_update_image_is_refused_before_lock_and_upload(env):
    """A plain update.u64 (one record, start = its load address) would FLASH the device on Run Update."""
    plain = rec(0x3000000, b"\x5a" * 256, 0x3000000)
    env = _with_image(env, plain)
    with pytest.raises(jl.JtagLoadError) as e:
        run(env, [info("a1b2c3d45"), info("9e8d7c6b5")])
    assert e.value.stage == "image"
    assert env[0] == []         # no lock, no client, no upload, no key


def _odd_stub(app_len):
    return stub(app_len) + b"\x01\x02\x03"          # a stub whose length is not a multiple of 4


@pytest.mark.parametrize("data", [
    ramrun_image(),
    rec(APP, b"\xa5" * 64, 0) + rec(STUB, _odd_stub(64), STUB),
    rec(APP, b"\xa5" * 64, 0) + rec(STUB, _odd_stub(64), STUB) + b"\x00",   # hex2bin's padding to 4
    rec(APP, b"\xa5" * 64, 0) + rec(STUB, b"RAMR" + stub(64), STUB),        # make_ramrun.py takes the LAST magic
], ids=["make_ramrun", "odd-stub", "odd-stub-padded", "magic-twice"])
def test_ramrun_images_pass(data):
    rr.check_ramrun_image(data)


A, S = b"\xa5" * 64, stub(64)


@pytest.mark.parametrize("data", [
    rec(APP, A, 0) + rec(STUB, S, STUB) + rec(STUB + 0x100, b"\x00" * 4, STUB),          # three records
    rec(STUB, S, STUB) + rec(APP, A, 0),                                                 # wrong order
    rec(APP, A, APP) + rec(STUB, S, STUB),                                               # app carries a start
    rec(APP + 0x1000, A, 0) + rec(STUB, stub(64, stage=APP + 0x1000), STUB),             # app not at staging addr
    rec(APP, A, 0) + rec(STUB + 0x10, S, STUB),                                          # stub not where it starts
    rec(APP, A, 0) + rec(STUB, S, STUB + 4),                                             # stub start elsewhere
    rec(APP, A, 0) + rec(STUB, stub(64, magic=0x52414D52), STUB),                        # no RAMR magic
    rec(APP, A, 0) + rec(STUB, b"\0" * 3 + struct.pack("<IIII", APP, 0, 64, 0x20), STUB),  # params, no magic
    rec(APP, A, 0) + rec(STUB, b"\x13" * 40 + struct.pack("<III", MAGIC, APP, 0), STUB),  # block cut short
    rec(APP, A, 0) + rec(STUB, stub(64, stage=STUB), STUB),                              # params: other source
    rec(APP, A, 0) + rec(STUB, stub(60), STUB),                                          # params: other length
    rec(APP, A, 0) + rec(STUB, S[:-4] + b"\x00" * 4, STUB),                              # params: entry 0
    rec(APP, A, 0) + rec(STUB, S, STUB)[:-1],                                            # truncated record
    rec(APP, A, 0) + rec(STUB, S, STUB) + b"\x00" * 5,                                   # partial header after
    rec(APP, A, 0) + rec(STUB, _odd_stub(64), STUB) + b"\x00" * 2,                       # more than its padding
    rec(APP, A + b"\x01", 0) + rec(STUB, stub(65), STUB),                                # unaligned app, loader misreads
    rec(STUB, A, STUB),                                                                  # plain image, one record
    b"",
], ids=["three", "order", "app-start", "app-load", "stub-load", "stub-start", "magic", "no-magic-params", "short-block", "param-source",
        "param-length", "param-entry", "truncated", "partial-header", "too-much-padding", "unaligned-app",
        "plain", "empty"])
def test_anything_else_is_refused(data):
    with pytest.raises(jl.JtagLoadError) as e:
        rr.check_ramrun_image(data)
    assert e.value.stage == "image"


def no_client(host, timeout=5.0):
    raise AssertionError("the device was asked for /v1/info")


@pytest.mark.parametrize("shell_host", [None, "u64e"])
def test_ram_run_runs_under_a_verified_lock_shell_and_takes_no_lock(env, menu, monkeypatch, shell_host):
    """#582: the shell (this process's parent, the lockfile's holder) is the hold. Nothing is acquired or released
    here, and the run goes through to the cleanup."""
    ev = env[0]
    fake_lock_shell(monkeypatch, shell_host)
    rec = run(env, [info("a1b2c3d45"), info("9e8d7c6b5")], menu())
    assert rec["result"] == "ok"
    assert [e[0] for e in ev] == ["put", "delete"]


@pytest.mark.parametrize("kw", FORGED_KW, ids=FORGED_IDS)
def test_a_lock_shell_claim_that_does_not_hold_is_refused_before_anything(env, monkeypatch, kw):
    """Not the holder, not an ancestor: refused at the lock step, before /v1/info, the upload and the menu."""
    ev = env[0]
    forge(monkeypatch, "u64e", kw)
    with pytest.raises(jl.JtagLoadError, match="does not hold the DeviceLock|not an ancestor|could not be read") as e:
        run(env, [info("a1b2c3d45")], client_factory=no_client)
    assert e.value.stage == "lock" and ev == []


def test_a_lock_shell_for_another_device_does_not_stop_ram_run(env, menu, monkeypatch):
    """The lockfile's holder is the shell for every device here, so only C64U_LOCK_HOST keeps its hold off this
    one: ram_run takes this device's lock itself."""
    fake_lock_shell(monkeypatch, "192.0.2.99")
    rec = run(env, [info("a1b2c3d45"), info("9e8d7c6b5")], menu())
    assert rec["result"] == "ok" and [e[0] for e in env[0]] == ["acquire", "put", "delete", "release"]


def test_a_lock_shell_for_another_device_does_not_cover_a_lock_that_cannot_be_taken(env, monkeypatch):
    ev = env[0]

    class Busy(Lock):
        def acquire(self, timeout=None):
            ev.append(("acquire",))
            return False

    fake_lock_shell(monkeypatch, "192.0.2.99")
    with pytest.raises(jl.JtagLoadError) as e:
        run(env, [info("a1b2c3d45")], client_factory=no_client,
            lock_factory=lambda n, allow_nested=False: Busy(ev, n))
    assert e.value.stage == "lock" and ev == [("acquire",)]


def test_ram_run_joins_a_lock_this_process_already_holds(env, menu, monkeypatch, tmp_path):
    """#582, the importable entry point: a driver that holds the DeviceLock (and, being a lock shell for its
    children, has exported its own PID) calls ram_run(). The hold is joined and is still held on return."""
    ev = env[0]

    def locks(name, allow_nested=False):
        return DeviceLock(name, lock_dir=tmp_path / "locks", allow_nested=allow_nested, heartbeat_interval=None)

    monkeypatch.setenv("C64U_LOCK_PID", str(os.getpid()))
    monkeypatch.setenv("C64U_LOCK_HOST", "u64e")
    outer_host, outer = "u64e", locks("u64e")
    assert outer.acquire(timeout=5)
    try:
        rec = run(env, [info("a1b2c3d45"), info("9e8d7c6b5")], menu(), lock_factory=locks, lock_timeout=5)
        assert rec["result"] == "ok" and [e[0] for e in ev] == ["put", "delete"]
        assert held_by_this_process_in_any_dir(outer_host)
    finally:
        outer.release()
    assert not held_by_this_process_in_any_dir(outer_host)


# -- same-hash loads, proven by the RAM-only config marker (#570) ---------------------------------------------

EXPECT = "9e8d7c6b5"
ITEM_PATH = "/v1/configs/Printer%20Settings/Page%20top%20margin%20%28default%20is%205%29"
SAME_HASH = ["9e8d7c6", EXPECT, EXPECT + "0123456789abcdef0123456789abcde"]      # prefix match, as /v1/info reports


class Device(Ultimate64Client):
    """The harness's own REST client over an in-memory device, so every request the script can cause is seen.
    It restarts after the telnet menu's Run Update: the config is read from flash again."""

    def __init__(self, fake, *, running=EXPECT, boots=EXPECT, flash=5, ram=None, restarts=True):
        super().__init__("u64e")
        self.fake, self.running, self.boots, self.flash = fake, running, boots, flash
        self.ram, self.restarts = flash if ram is None else ram, restarts
        self.requests, self.old_reads, self.down, self.booted = [], 2, 2, False
        self.lacks_item, self.lose_put_reply, self.after_boot, self.uid = False, False, None, "ABC123"
        self.dies, self.interrupt_after_run = False, False
        self.ignored_puts = set()       # values whose PUT is answered 200 and not applied
        self.info_fails, self.put_fails = 0, 0          # reads of /v1/info, PUTs, that fail from now on
        self.then = {}                  # knobs set once the lost reply has been raised: the put-back's trouble

    def factory(self, host, timeout=5.0):
        return self

    def puts(self):
        return [value for method, _, value in self.requests if method == "PUT"]

    def _ran(self):
        return self.fake is not None and bool(self.fake.all_commits())

    def _request(self, method, path, *, body=None, content_type=None, query=None):
        self.requests.append((method, path, (query or {}).get("value")))
        assert body is None
        if path == "/v1/info":
            if self.info_fails:
                self.info_fails -= 1
                raise ConnectionError("no identity")
            if self._ran() and not self.booted:
                if self.interrupt_after_run:
                    self.interrupt_after_run = False
                    raise KeyboardInterrupt
                if self.old_reads:                      # the old application is still reading the file
                    self.old_reads -= 1
                elif self.dies or (self.restarts and self.down):
                    self.down -= 1
                    raise ConnectionError("down")
                elif self.restarts:
                    self.booted, self.running, self.ram = True, self.boots, self.flash
                    if self.after_boot is not None:
                        self.after_boot(self)
            return 200, json.dumps(dict(info(self.running), unique_id=self.uid)).encode()
        assert path == ITEM_PATH, f"the script asked for {method} {path}"
        if self.dies and self._ran() and not self.old_reads:
            raise ConnectionError("down")
        if method == "GET":
            items = {} if self.lacks_item else {"Page top margin (default is 5)": {
                "current": self.ram, "min": 0, "max": 69, "format": "%d", "default": 5}}
            return 200, json.dumps({"Printer Settings": items, "errors": []}).encode()
        assert method == "PUT"
        if self.put_fails:
            self.put_fails -= 1
            raise ConnectionError("put failed")
        if query["value"] not in self.ignored_puts:
            self.ram = int(query["value"])
        if self.lose_put_reply:
            self.lose_put_reply = False
            self.__dict__.update(self.then)
            raise ConnectionError("reply lost")
        return 200, b'{"errors": []}'


def marked(env, menu, expect=EXPECT, storage_kind=None, up_timeout=30, **dev_kw):
    """(device, call) for a load through the real menu driver onto a Device."""
    fake, factory = menu()
    dev = Device(fake, **dev_kw)

    def call(**kw):
        return run(env, [info()], (fake, factory), storage=Storage(env[0], fake, kind=storage_kind),
                   client_factory=dev.factory, expect_git_hash=expect, up_timeout=up_timeout, down_timeout=10, **kw)
    return dev, call


@pytest.mark.parametrize("expect", SAME_HASH)
def test_a_same_hash_load_is_proven_by_the_marker(env, menu, expect):
    dev, call = marked(env, menu, expect)
    sent = []
    real = dev._request

    def spy(method, path, **kw):
        if method == "PUT":
            sent.append(([e[0] for e in env[0]], bool(dev.fake.all_commits())))
        return real(method, path, **kw)
    dev._request = spy
    out = call()
    assert (out["result"], out["restart_proof"]) == ("ok", "marker") and dev.booted
    assert dev.puts() == ["4"] and dev.ram == 5
    assert sent == [(["acquire", "put"], False)]        # under the lock, after the upload, before the Run Update
    assert [e[0] for e in env[0]] == ["acquire", "put", "delete", "release"]
    assert out["marker"] == {"category": "Printer Settings", "item": "Page top margin (default is 5)",
                             "flash_value": 5, "marker_value": 4}


def test_the_marker_still_set_is_not_restarted_and_is_put_back(env, menu):
    dev, call = marked(env, menu, restarts=False)
    with pytest.raises(jl.JtagLoadError, match="NOT RESTARTED") as e:
        call()
    assert e.value.stage == "restart" and "put back to 5" in str(e.value)
    assert dev.puts() == ["4", "5"] and dev.ram == 5
    assert ("delete", "/USB1/rr9e8d7c.u64") in env[0] and env[0][-1] == ("release",)


@pytest.mark.parametrize("ram", [4, 7, 0])
def test_a_marker_item_that_differs_from_flash_refuses_before_any_write(env, menu, ram):
    dev, call = marked(env, menu, ram=ram)
    with pytest.raises(jl.JtagLoadError, match=r"Page top margin \(default is 5\)") as e:
        call()
    assert e.value.stage == "marker" and f"reads {ram}" in str(e.value)
    assert dev.puts() == [] and dev.ram == ram
    assert [x[0] for x in env[0]] == ["acquire", "release"] and dev.fake.connect_attempts == 0


def test_a_device_without_the_marker_item_refuses_before_any_write(env, menu):
    dev, call = marked(env, menu)
    dev.lacks_item = True
    with pytest.raises(jl.JtagLoadError, match="cannot read the marker item") as e:
        call()
    assert e.value.stage == "marker" and "Printer Settings" in str(e.value)
    assert dev.puts() == [] and [x[0] for x in env[0]] == ["acquire", "release"]


def test_a_marker_write_that_is_answered_but_not_applied_proves_nothing(env, menu):
    """Unverified, the item would still read its flash value and the first poll would "prove" a restart."""
    dev, call = marked(env, menu, restarts=False)
    dev.ignored_puts = {"4"}
    with pytest.raises(Ultimate64ConfigVerifyError):
        call()
    assert dev.puts() == ["4"] and dev.ram == 5 and dev.fake.connect_attempts == 0


def test_a_put_back_that_is_answered_but_not_applied_is_not_reported_as_done(env, menu):
    dev, call = marked(env, menu, restarts=False)
    dev.ignored_puts = {"5"}
    with pytest.raises(jl.JtagLoadError, match="NOT put back") as e:
        call()
    assert e.value.stage == "restart" and dev.ram == 4


def lost_reply(env, menu, then):
    """A run that fails at the marker write (its reply is lost), with *then* breaking the put-back that follows."""
    dev, call = marked(env, menu)
    dev.lose_put_reply, dev.then = True, then
    return dev, call


def test_the_put_back_does_not_write_to_a_device_that_does_not_identify_itself(env, menu):
    dev, call = lost_reply(env, menu, {"info_fails": 10 ** 6})      # the config route answers, /v1/info does not
    with pytest.raises(Exception, match="reply lost") as e:
        call()
    assert e.value.ram_run_marker.startswith("NOT put back to 5: the device did not identify itself")
    assert dev.puts() == ["4"] and dev.ram == 4


@pytest.mark.parametrize("knob", ["info_fails", "put_fails"])
def test_the_put_back_is_tried_again(env, menu, knob):
    dev, call = lost_reply(env, menu, {knob: 2})
    pauses = []
    with pytest.raises(Exception, match="reply lost") as e:
        call(sleep=pauses.append)
    assert e.value.ram_run_marker == "put back to 5" and dev.ram == 5 and pauses == [2.0, 2.0]


@pytest.mark.parametrize("then,outcome", [
    ({"lose_put_reply": True}, "put back to 5"),        # applied, reply lost: the next try finds it done
    ({"info_fails": 1, "ram": 5}, "reads its flash value 5; nothing to put back"),      # this run wrote nothing back
], ids=["this-run-wrote-it", "it-did-not"])
def test_the_put_back_says_whether_this_run_wrote_the_value(env, menu, then, outcome):
    dev, call = lost_reply(env, menu, then)
    with pytest.raises(Exception, match="reply lost") as e:
        call()
    assert e.value.ram_run_marker == outcome and dev.ram == 5


def test_the_put_back_gives_up_after_three_tries(env, menu):
    dev, call = lost_reply(env, menu, {"put_fails": 3})
    with pytest.raises(Exception, match="reply lost") as e:
        call()
    assert "NOT put back" in e.value.ram_run_marker and dev.ram == 4 and dev.put_fails == 0


def test_the_marker_wait_covers_down_timeout_plus_up_timeout(env, menu):
    dev, call = marked(env, menu)       # up_timeout 30, down_timeout 10, the clock a second per reading
    dev.old_reads = 33
    assert call()["restart_proof"] == "marker"


def test_an_interrupt_still_logs_what_happened_to_the_marker(env, menu):
    """main() does not catch an interrupt, so the log line is its only report."""
    dev, call = marked(env, menu)
    dev.interrupt_after_run = True
    lines = []
    with pytest.raises(KeyboardInterrupt):
        call(log=lines.append)
    assert any("put back to 5" in line for line in lines)


def test_a_menu_failure_puts_the_marker_back(env, menu):
    dev, call = marked(env, menu, storage_kind="PRG")           # no Run Update entry on a .prg
    with pytest.raises(jl.JtagLoadError, match="put back to 5") as e:
        call()
    assert e.value.stage == "menu" and dev.puts() == ["4", "5"] and dev.ram == 5


def test_a_marker_write_whose_reply_is_lost_is_put_back(env, menu):
    dev, call = marked(env, menu)
    dev.lose_put_reply = True
    with pytest.raises(Exception, match="reply lost") as e:
        call()
    assert dev.puts() == ["4", "5"] and dev.ram == 5 and dev.fake.connect_attempts == 0
    assert "put back to 5" in e.value.ram_run_marker


def test_an_interrupt_puts_the_marker_back(env, menu):
    dev, call = marked(env, menu)
    dev.interrupt_after_run = True
    with pytest.raises(KeyboardInterrupt):
        call()
    assert dev.puts() == ["4", "5"] and dev.ram == 5


def test_a_device_that_does_not_come_back_is_not_called_not_restarted(env, menu):
    dev, call = marked(env, menu)
    dev.dies = True
    with pytest.raises(jl.JtagLoadError, match="NOT put back") as e:
        call()
    assert e.value.stage == "network" and "NOT RESTARTED" not in str(e.value)


def test_another_device_answering_is_not_written_to(env, menu):
    dev, call = marked(env, menu)
    dev.after_boot = lambda d: (setattr(d, "uid", "DEF456"), setattr(d, "ram", 4))
    with pytest.raises(jl.JtagLoadError) as e:
        call()
    assert e.value.stage == "identity" and dev.puts() == ["4"]


def test_a_value_this_run_did_not_write_proves_nothing_and_is_left(env, menu):
    dev, call = marked(env, menu)
    dev.after_boot = lambda d: setattr(d, "ram", 9)
    with pytest.raises(jl.JtagLoadError, match="neither") as e:
        call()
    assert e.value.stage == "restart" and dev.puts() == ["4"] and dev.ram == 9


def test_a_restart_into_another_hash_is_not_success(env, menu):
    dev, call = marked(env, menu, boots="a1b2c3d45")
    with pytest.raises(jl.JtagLoadError, match="restarted") as e:
        call()
    assert e.value.stage == "network" and "a1b2c3d45" in str(e.value) and dev.puts() == ["4"]


def test_an_unknown_hash_before_the_load_uses_the_marker(env, menu):
    dev, call = marked(env, menu, running="")
    assert call()["restart_proof"] == "marker" and dev.puts() == ["4"]


def test_a_hash_changing_load_writes_no_config(env, menu):
    """The hash proves that one, so a margin the user changed, or a device without the item, does not stop it."""
    dev, call = marked(env, menu, running="a1b2c3d45", ram=7)
    out = call()
    assert (out["result"], out["restart_proof"]) == ("ok", "hash-change") and "marker" not in out
    assert {path for _, path, _ in dev.requests} == {"/v1/info"} and dev.puts() == []


@pytest.mark.parametrize("knobs", [{}, {"restarts": False}, {"dies": True}, {"lose_put_reply": True},
                                   {"interrupt_after_run": True}, {"ram": 7}, {"lacks_item": True},
                                   {"running": "a1b2c3d45"}],
                         ids=["ok", "not-restarted", "dark", "lost-reply", "interrupt", "dirty", "no-item", "hash"])
def test_no_path_sends_anything_but_info_and_the_one_ram_item(env, menu, knobs):
    """No save to flash, no load from flash, no reset: through the harness's real client, on every way out."""
    dev, call = marked(env, menu)
    for k, v in knobs.items():
        setattr(dev, k, v)
    try:
        call()
    except (Exception, KeyboardInterrupt):
        pass
    assert dev.requests
    assert {(m, p) for m, p, _ in dev.requests} <= {("GET", "/v1/info"), ("GET", ITEM_PATH), ("PUT", ITEM_PATH)}


def test_the_cli_exits_2_and_records_what_happened_to_the_marker(env, tmp_path, monkeypatch, capsys):
    def boom(*a, **kw):
        e = RuntimeError("cut off")
        e.ram_run_marker = "put back to 5"
        raise e
    monkeypatch.setattr(rr, "ram_run", boom)
    record = tmp_path / "rec.jsonl"
    assert rr.main(["run", "u64e", "x.u64", "--sha256", "0", "--expect-hash", EXPECT, "--record", str(record)]) == 2
    assert json.loads(record.read_text())["marker"] == "put back to 5"
    assert "marker: put back to 5" in capsys.readouterr().err


# -- golden images: real files, when the environment names them (nothing binary is committed) ---------------

def _golden(var):
    path = os.environ.get(var)
    if not path or not os.path.isfile(path):
        pytest.skip(f"{var} does not name an image file on this machine")
    return path


def test_a_real_ramrun_image_passes_and_runs(env, menu, monkeypatch):
    """RAMRUN_GOLDEN_IMAGE: a .u64 written by 1541ultimate tools/make_ramrun.py."""
    import shutil
    ev, img, _ = env
    shutil.copyfile(_golden("RAMRUN_GOLDEN_IMAGE"), img)
    data = img.read_bytes()
    rr.check_ramrun_image(data)
    rec = run((ev, img, hashlib.sha256(data).hexdigest()), [info("a1b2c3d45"), info("9e8d7c6b5")], menu())
    assert rec["result"] == "ok" and ev[1][0] == "put"


def test_a_real_plain_update_image_is_refused_before_anything(env):
    """UPDATE_GOLDEN_IMAGE: a plain update.u64 from a firmware build, the kind that flashed a U64E when passed here."""
    ev, img, _ = env
    data = open(_golden("UPDATE_GOLDEN_IMAGE"), "rb").read()
    with pytest.raises(jl.JtagLoadError) as e:
        rr.check_ramrun_image(data)
    assert e.value.stage == "image"
    img.write_bytes(data)
    with pytest.raises(jl.JtagLoadError) as e:
        run((ev, img, hashlib.sha256(data).hexdigest()), [info("a1b2c3d45")])
    assert e.value.stage == "image" and ev == []
