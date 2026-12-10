"""#557: reading the alias map never runs a caller's normaliser under its lock.

``configured_spellings(uid, normalize_device_host)`` used to hang forever
on the first read of the map in a process: the map was parsed while holding
a non-reentrant lock, the parser called the caller's normaliser, and
``normalize_device_host`` folds aliases, which reads the map.  Pinned here:

* a folding normaliser on the first read returns, and yields the same map
  as the spelling-only one;
* no normaliser runs with the cache lock held;
* threads racing the first read all get the one published map;
* a read that fails does not leave its thread blind to the map.

The folding-normaliser cases run in a child process with a watchdog: a
regression there is a hang with a lock held, which must not take the suite
(or the next test's cache reset) down with it.

No device, no real alias file: every map is a tmp file with made-up ids.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

import c64_test_harness
from c64_test_harness.backends import device_aliases as da
from c64_test_harness.backends import device_lock as dl
from c64_test_harness.backends.device_aliases import DeviceAliasConfigError

ETH, WIFI, OTHER = "192.0.2.81", "192.0.2.83", "198.51.100.7"
UID, UID2 = "abc123", "def456"
BENCH = f'[devices.{UID}]\nhosts = ["{ETH}", "{WIFI}"]\n'

#: How long a scripted thread may take.  Nothing here waits this long
#: unless it has failed; it only bounds a regression.
BOUND = 30.0

#: Seconds before a child that has hung dumps its stacks and exits.
CHILD_WATCHDOG = 60


@pytest.fixture
def aliases(tmp_path, monkeypatch):
    """Write an alias file and point the harness (and children) at it."""
    path = tmp_path / "devices.toml"
    monkeypatch.setenv("C64_DEVICE_ALIASES_FILE", str(path))
    monkeypatch.delenv("C64_DEVICE_ALIASES", raising=False)

    def write(text: str) -> Path:
        path.write_text(text)
        da._reset_alias_cache()
        return path

    return write


def _child(body: str) -> dict:
    """Run *body* in a fresh interpreter; return the JSON it prints last.

    A hang ends in the child's own watchdog (stacks on stderr, non-zero
    exit), so the failure is bounded and says where it stuck.
    """
    script = (
        "import faulthandler, json\n"
        f"faulthandler.dump_traceback_later({CHILD_WATCHDOG}, exit=True)\n"
        "from c64_test_harness.backends import device_aliases as da\n"
        "from c64_test_harness.backends import device_lock as dl\n"
        + textwrap.dedent(body)
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(c64_test_harness.__file__).resolve().parents[1])
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env, capture_output=True, text=True, timeout=CHILD_WATCHDOG * 3,
    )
    assert proc.returncode == 0, (
        f"child exited {proc.returncode} (a watchdog exit is a hang):\n"
        f"{proc.stderr[-3000:]}"
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


# --------------------------------------------------------------------------- #
# A folding normaliser on the first read                                      #
# --------------------------------------------------------------------------- #

def test_configured_spellings_with_the_folding_normaliser_returns_on_first_read(aliases):
    aliases(BENCH)
    out = _child(f"""
        got = da.configured_spellings({UID!r}, dl.normalize_device_host)
        print(json.dumps({{
            "spellings": got,
            "folds": dl.normalize_device_host({ETH!r}),
            "unlisted": dl.normalize_device_host({OTHER!r}),
        }}))
    """)
    assert out["spellings"] == sorted([ETH, WIFI])
    # The first read was published, and it is the real map: folding works.
    assert out["folds"] == f"uid-{UID}"
    assert out["unlisted"] == OTHER


@pytest.mark.parametrize("call, expected", [
    (f"da.configured_unique_id({WIFI!r}, dl.normalize_device_host)", UID),
    (f"da.fold_alias({WIFI!r}, dl.normalize_device_host)", f"uid-{UID}"),
])
def test_every_public_reader_accepts_the_folding_normaliser_first(aliases, call, expected):
    aliases(BENCH)
    assert _child(f"print(json.dumps({{'got': {call}}}))")["got"] == expected


def test_the_folding_normaliser_reads_the_same_map_as_the_spelling_one(aliases, monkeypatch):
    # One address listed twice under its device, in two spellings, plus an
    # environment group: a lookup from inside the read that saw the
    # entries read so far would fold the repeat to a uid- key and refuse it.
    aliases(
        f'[devices.{UID}]\nhosts = ["{ETH}", "http://{ETH}/", "{WIFI}:80", "U64E.LAN."]\n'
        f'[devices.{UID2}]\nhosts = ["{OTHER}:8080"]\n'
    )
    monkeypatch.setenv("C64_DEVICE_ALIASES", f"{UID2}={ETH}:8081,{ETH}:8081")
    out = _child("""
        folding = dict(da._alias_map(dl.normalize_device_host))
        da._reset_alias_cache()
        spelling = dict(da._alias_map(dl._normalize_spelling))
        print(json.dumps({"folding": folding, "spelling": spelling}))
    """)
    assert out["folding"] == out["spelling"] == {
        ETH: UID, WIFI: UID, "u64e.lan": UID,
        f"{OTHER}:8080": UID2, f"{ETH}:8081": UID2,
    }


def test_a_normaliser_that_folds_through_itself_reads_the_map(aliases):
    # normalize_device_host folds with the spelling-only normaliser inside;
    # this one hands *itself* back in, so every lookup it makes re-enters
    # with a normaliser that would re-enter again.
    aliases(BENCH)
    out = _child(f"""
        calls = []
        def folding(host):
            calls.append(host)
            return da.fold_alias(dl._normalize_spelling(host), folding)
        print(json.dumps({{
            "spellings": da.configured_spellings({UID!r}, folding),
            "calls": list(calls),
            "folds": folding("HTTP://{WIFI}/"),
        }}))
    """)
    assert out["spellings"] == sorted([ETH, WIFI])
    assert out["calls"] == [ETH, WIFI]      # each listed host read once
    assert out["folds"] == f"uid-{UID}"


def test_a_broken_map_is_still_refused_through_the_folding_normaliser(aliases):
    aliases(f'[devices.{UID}]\nhosts = ["{ETH}"]\n[devices.{UID2}]\nhosts = ["{ETH}"]\n')
    out = _child(f"""
        try:
            da.configured_spellings({UID!r}, dl.normalize_device_host)
        except da.DeviceAliasConfigError as exc:
            print(json.dumps({{"refused": str(exc)}}))
        else:
            print(json.dumps({{"refused": None}}))
    """)
    assert out["refused"] and "two devices" in out["refused"]


# --------------------------------------------------------------------------- #
# The lock covers publication only                                            #
# --------------------------------------------------------------------------- #

def test_no_normaliser_runs_with_the_cache_lock_held(aliases, monkeypatch):
    aliases(BENCH)
    monkeypatch.setenv("C64_DEVICE_ALIASES", f"{UID2}={OTHER}")
    seen: list[bool] = []

    def watching(host: str) -> str:
        seen.append(da._cache_lock.locked())
        return dl._normalize_spelling(host)

    assert da.configured_spellings(UID, watching) == sorted([ETH, WIFI])
    assert len(seen) == 3          # two file hosts and one environment host
    assert seen == [False, False, False]


def test_threads_racing_the_first_read_all_get_the_one_published_map(aliases):
    aliases(BENCH)
    # Both readers must be inside the parse at once before either goes on.
    together = threading.Barrier(2, timeout=BOUND)
    met = threading.local()
    results: dict[str, object] = {}

    def meeting(host: str) -> str:
        if not getattr(met, "done", False):
            met.done = True
            together.wait()
        return dl._normalize_spelling(host)

    def read(name: str) -> None:
        try:
            results[name] = da._alias_map(meeting)
        except BaseException as exc:  # noqa: BLE001 - reported by the assert
            results[name] = exc

    threads = [threading.Thread(target=read, args=(n,), daemon=True) for n in "ab"]
    for t in threads:
        t.start()
    for t in threads:
        t.join(BOUND * 2)
    assert not any(t.is_alive() for t in threads)
    assert results["a"] == {ETH: UID, WIFI: UID}, results
    assert results["a"] is results["b"]
    # The frozen sources are the same for every normaliser; the map object is
    # per normaliser (#602), so a different one is equal, not identical.
    assert da._alias_map(dl._normalize_spelling) == results["a"]


def _hold_first_parse(monkeypatch, name: str, *, after: bool = False):
    """Make the first call of ``da.<name>`` on a non-main thread wait for ``go``.

    With *after*, the call runs first and the wait follows it: the thread
    holds what it read, as a reader overtaken by another one would.
    """
    inside, go = threading.Event(), threading.Event()
    real = getattr(da, name)
    main = threading.get_ident()

    def held(*args):
        if threading.get_ident() != main and not inside.is_set():
            if after:
                got = real(*args)
                inside.set()
                assert go.wait(BOUND)
                return got
            inside.set()
            assert go.wait(BOUND)
        return real(*args)

    monkeypatch.setattr(da, name, held)
    return inside, go


def test_a_racing_read_that_fails_after_publication_returns_the_published_map(
    aliases, monkeypatch
):
    aliases(BENCH)
    # Held inside the file parse: the environment is read after it returns.
    inside, go = _hold_first_parse(monkeypatch, "_parse_file")
    result: list[object] = []

    def late() -> None:
        try:
            result.append(da._alias_map(dl._normalize_spelling))
        except BaseException as exc:  # noqa: BLE001 - reported by the assert
            result.append(exc)

    t = threading.Thread(target=late, daemon=True)
    t.start()
    try:
        assert inside.wait(BOUND)
        published = da._alias_map(_upper_key)
        # The late reader is inside its parse; what it parses next is broken.
        monkeypatch.setenv("C64_DEVICE_ALIASES", "not-a-group")
    finally:
        go.set()
        t.join(BOUND * 2)
    assert not t.is_alive()
    assert published == {ETH: UID, WIFI: UID}
    assert result == [{ETH: UID, WIFI: UID}], result


def _upper_key(h: str) -> str:
    return h.strip().lower()


def test_racing_first_readers_all_end_up_on_the_first_published_sources(aliases, monkeypatch):
    path = aliases(BENCH)
    inside, go = _hold_first_parse(monkeypatch, "_parse_file", after=True)
    result: list[object] = []

    def late() -> None:
        try:
            result.append(da._alias_map(dl._normalize_spelling))
        except BaseException as exc:  # noqa: BLE001 - reported by the assert
            result.append(exc)

    t = threading.Thread(target=late, daemon=True)
    t.start()
    try:
        assert inside.wait(BOUND)  # it has read BENCH and is holding it
        path.write_text(f'[devices.{UID2}]\nhosts = ["{OTHER}"]\n')
        first = da._alias_map(_upper_key)  # the main thread publishes the new file
    finally:
        go.set()
        t.join(BOUND * 2)
    assert not t.is_alive()
    assert first == {OTHER: UID2}
    # The overtaken reader must not replace the frozen sources with its own.
    assert result == [{OTHER: UID2}], result
    assert da._alias_map(dl._normalize_spelling) == {OTHER: UID2}


def test_a_read_forgotten_while_inside_its_parse_is_not_published(aliases, monkeypatch):
    path = aliases(BENCH)
    inside, go = _hold_first_parse(monkeypatch, "_parse_file")
    result: list[object] = []

    def reader() -> None:
        try:
            result.append(da._alias_map(dl._normalize_spelling))
        except BaseException as exc:  # noqa: BLE001 - reported by the assert
            result.append(exc)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        assert inside.wait(BOUND)
        path.write_text(f'[devices.{UID2}]\nhosts = ["{OTHER}"]\n')
        da._reset_alias_cache()
    finally:
        go.set()
        t.join(BOUND * 2)
    assert not t.is_alive()
    assert result == [{OTHER: UID2}]
    assert da._alias_map(dl._normalize_spelling) == {OTHER: UID2}


def test_a_read_under_way_when_the_map_is_forgotten_is_not_published(aliases):
    path = aliases(BENCH)
    inside, go = threading.Event(), threading.Event()
    result: list[object] = []

    def held_up(host: str) -> str:
        if not inside.is_set():
            inside.set()
            assert go.wait(BOUND)
        return dl._normalize_spelling(host)

    def reader() -> None:
        try:
            result.append(da._alias_map(held_up))
        except BaseException as exc:  # noqa: BLE001 - reported by the assert
            result.append(exc)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        assert inside.wait(BOUND)
        path.write_text(f'[devices.{UID2}]\nhosts = ["{OTHER}"]\n')
        da._reset_alias_cache()
    finally:
        go.set()
        t.join(BOUND * 2)
    assert not t.is_alive()
    assert result == [{OTHER: UID2}]
    assert da._alias_map(dl._normalize_spelling) == {OTHER: UID2}


def test_a_failed_read_does_not_leave_its_thread_without_a_map(aliases):
    path = aliases(f'[devices.{UID}]\nhosts = []\n')
    with pytest.raises(DeviceAliasConfigError):
        dl.normalize_device_host(ETH)
    with pytest.raises(DeviceAliasConfigError):     # not cached, not blinded
        dl.normalize_device_host(ETH)
    path.write_text(BENCH)
    assert dl.normalize_device_host(ETH) == f"uid-{UID}"
