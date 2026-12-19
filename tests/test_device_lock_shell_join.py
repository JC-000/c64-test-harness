"""A ``DeviceLock(allow_nested=True)`` joins a verified lock shell's hold instead of queueing behind it (#661).

Safety tests for ``DeviceLock``: a live module run as a child of a process that holds the device's lock
must not queue behind its own parent, a claim that does not verify must still queue (and say so), a joined
hold must never release, unlink or rewrite what the shell owns, it must be re-verified at every lock
question, the flash and persistence gates must refuse it, and joiners must take turns. The cross-process
tests use real processes and a temporary lock directory; nothing here reaches a device.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from unittest.mock import MagicMock

from lock_shell_fake import SHELL_PID, fake_lock_shell

from c64_test_harness.backends import device_aliases
from c64_test_harness.backends import device_lock as dl
from c64_test_harness.backends.device_lock import (
    DeviceLock,
    device_lock_path,
    register_release_callback,
)

HOST = "192.0.2.64"

_CHILD = textwrap.dedent(
    """
    import json, sys
    from c64_test_harness.backends.device_lock import DeviceLock
    lock = DeviceLock(sys.argv[1], allow_nested=True)
    got = lock.acquire(timeout=float(sys.argv[2]), progress_window=None)
    held = DeviceLock.held_by_this_process(sys.argv[1])
    lock.release()
    print(json.dumps({"got": got, "held": held,
                      "held_after": DeviceLock.held_by_this_process(sys.argv[1])}))
    """
)

_HOLDER = textwrap.dedent(
    """
    import sys, time
    from c64_test_harness.backends.device_lock import DeviceLock
    lock = DeviceLock(sys.argv[1], heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    print("held", flush=True)
    time.sleep(60)
    """
)


@pytest.fixture
def lockdir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("C64U_LOCK_PID", raising=False)
    monkeypatch.delenv("C64U_LOCK_HOST", raising=False)
    dl._reset_advisory_state()
    yield tmp_path
    dl._reset_advisory_state()


def _env(**extra):
    env = dict(os.environ)
    env.update({k: v for k, v in extra.items() if v is not None})
    for k, v in extra.items():
        if v is None:
            env.pop(k, None)
    src = os.path.join(os.path.dirname(dl.__file__), "..", "..")
    env["PYTHONPATH"] = os.path.abspath(src)
    return env


def _run_child(host, timeout, **env):
    out = subprocess.run(
        [sys.executable, "-c", _CHILD, host, str(timeout)],
        capture_output=True, text=True, env=_env(**env), timeout=60,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def _flock_is_held(path) -> bool:
    fd = os.open(str(path), os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


@pytest.fixture
def shell(lockdir):
    """This process is the lock shell: it holds the flock for HOST."""
    lock = DeviceLock(HOST, heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    yield lock
    lock.release()


@pytest.fixture
def foreign_holder(lockdir):
    """A different process holds HOST's lock (not an ancestor of anything here)."""
    p = subprocess.Popen([sys.executable, "-c", _HOLDER, HOST], stdout=subprocess.PIPE, text=True, env=_env())
    assert p.stdout.readline().strip() == "held"
    yield p
    p.kill()
    p.wait()


def test_child_of_holder_joins_without_queueing_and_leaves_the_lock_alone(shell):
    path = device_lock_path(HOST)
    before = path.read_bytes()
    mtime = path.stat().st_mtime_ns
    t0 = time.monotonic()
    res = _run_child(HOST, 30, C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST=HOST)
    assert time.monotonic() - t0 < 20
    assert res == {"got": True, "held": True, "held_after": False}
    # The child's release did not unlock, rewrite or touch the shell's lockfile.
    assert _flock_is_held(path)
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == mtime


def test_alias_folded_host_spelling_joins(lockdir, monkeypatch):
    monkeypatch.setenv("C64_DEVICE_ALIASES", "abc123=192.0.2.64,192.0.2.66")
    device_aliases._reset_alias_cache()
    try:
        shell = DeviceLock("192.0.2.64", heartbeat_interval=None)
        assert shell.acquire(timeout=5)
        try:
            res = _run_child("192.0.2.66", 30, C64_DEVICE_ALIASES="abc123=192.0.2.64,192.0.2.66",
                             C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST="192.0.2.66")
            assert res["got"] is True and res["held"] is True
        finally:
            shell.release()
    finally:
        device_aliases._reset_alias_cache()


def test_env_naming_a_non_ancestor_holder_still_queues(foreign_holder):
    res = _run_child(HOST, 1.5, C64U_LOCK_PID=str(foreign_holder.pid), C64U_LOCK_HOST=HOST)
    assert res["got"] is False and res["held"] is False


def test_ancestor_that_is_not_the_holder_still_queues(foreign_holder):
    # This process is the child's parent and is named, but the lockfile's holder is another process.
    res = _run_child(HOST, 1.5, C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST=HOST)
    assert res["got"] is False and res["held"] is False


def test_dead_pid_still_queues(shell):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    res = _run_child(HOST, 1.5, C64U_LOCK_PID=str(dead.pid), C64U_LOCK_HOST=HOST)
    assert res["got"] is False


def test_shell_bound_to_another_device_covers_nothing(shell):
    res = _run_child(HOST, 1.5, C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST="192.0.2.99")
    assert res["got"] is False


def test_no_env_still_queues(shell):
    res = _run_child(HOST, 1.5, C64U_LOCK_PID=None)
    assert res["got"] is False


def test_without_allow_nested_never_joins(lockdir, monkeypatch):
    fake_lock_shell(monkeypatch, HOST)
    # No flock is really held, so this takes the real flock: the point is it did not register a shell join.
    lock = DeviceLock(HOST, heartbeat_interval=None)
    try:
        assert lock.acquire(timeout=0.3) is True
        assert dl._SHELL_JOINS == {}
    finally:
        lock.release()


def test_custom_lock_dir_never_joins(lockdir, tmp_path, monkeypatch):
    fake_lock_shell(monkeypatch, HOST)
    other = tmp_path / "elsewhere"
    other.mkdir()
    lock = DeviceLock(HOST, lock_dir=other, allow_nested=True, heartbeat_interval=None)
    assert lock._join_lock_shell(1.0) is False


class _Drain:
    def __init__(self):
        self.calls = []

    def drain(self, reason=""):
        self.calls.append(reason)


def _joined(monkeypatch):
    fake_lock_shell(monkeypatch, HOST)
    lock = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    assert lock.acquire(timeout=0.5) is True
    assert lock._shell_joined
    return lock


def test_joined_hold_is_seen_as_held_and_release_drains_once(lockdir, monkeypatch):
    d = _Drain()
    register_release_callback(HOST, d, "drain")
    lock = _joined(monkeypatch)
    assert lock.held and DeviceLock.held_by_this_process(HOST)
    # A second joiner in this process nests on the first and does not drain.
    inner = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    assert inner.acquire(timeout=0.5)
    inner.release()
    assert d.calls == []
    lock.release()
    assert len(d.calls) == 1
    assert not DeviceLock.held_by_this_process(HOST) and not lock.held
    assert dl._SHELL_JOINS == {} and dl._SHELL_JOIN_FDS == {}
    assert not device_lock_path(HOST).exists()  # never created or unlinked a lockfile


def test_release_skips_the_drain_when_the_shell_no_longer_holds_it(lockdir, monkeypatch, caplog):
    d = _Drain()
    register_release_callback(HOST, d, "drain")
    lock = _joined(monkeypatch)
    fake_lock_shell(monkeypatch, HOST, holder=None)  # the shell let go meanwhile
    with caplog.at_level("WARNING", logger="c64_test_harness.backends.device_lock"):
        lock.release()
    assert d.calls == []
    assert any("no longer holds" in r.message for r in caplog.records)
    assert not DeviceLock.held_by_this_process(HOST)


def test_forged_claim_in_process_is_not_joined(lockdir, monkeypatch):
    fake_lock_shell(monkeypatch, HOST, ancestors=(100, 200))
    lock = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    assert lock._join_lock_shell(1.0) is False
    assert not DeviceLock.held_by_this_process(HOST)


def test_unexpected_error_while_verifying_means_no_join_and_queue(lockdir, monkeypatch):
    monkeypatch.setenv("C64U_LOCK_PID", str(SHELL_PID))
    monkeypatch.setattr(dl, "lock_shell_holds", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    lock = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    assert lock._join_lock_shell(1.0) is False
    assert dl._SHELL_JOINS == {} and not DeviceLock.held_by_this_process(HOST)


def test_unverifiable_claim_is_warned_once_naming_why_and_queues(lockdir, monkeypatch, caplog):
    fake_lock_shell(monkeypatch, HOST, ancestors=(100, 200))
    lock = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    with caplog.at_level("WARNING", logger="c64_test_harness.backends.device_lock"):
        assert lock._join_lock_shell(1.0) is False
        assert lock._join_lock_shell(1.0) is False
    msgs = [r.message for r in caplog.records if "does not verify" in r.message]
    assert len(msgs) == 1 and "not an ancestor" in msgs[0]


def test_two_threads_releasing_still_drain_exactly_once(lockdir, monkeypatch):
    import threading

    d = _Drain()
    register_release_callback(HOST, d, "drain")
    a = _joined(monkeypatch)
    b = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    assert b.acquire(timeout=0.5)
    gate = threading.Barrier(2)

    def rel(lock):
        gate.wait()
        lock.release()

    ts = [threading.Thread(target=rel, args=(x,)) for x in (a, b)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert len(d.calls) == 1


# ---- A: a joined hold is re-verified at every lock question ------------------------------------------

_JOINED_CHILD = textwrap.dedent(
    """
    import json, sys
    from c64_test_harness.backends.device_lock import DeviceLock
    from c64_test_harness.backends.ultimate64_temp_gc import lock_held_for, lock_owned_for, lock_shell_refusal
    host = sys.argv[1]
    lock = DeviceLock(host, allow_nested=True)
    assert lock.acquire(timeout=20, progress_window=None)
    def ask():
        return {"held": lock_held_for(host), "owned": lock_owned_for(host),
                "dl": DeviceLock.held_by_this_process(host), "refusal": lock_shell_refusal(host)}
    print(json.dumps({"first": ask()}), flush=True)
    sys.stdin.readline()
    print(json.dumps({"second": ask()}), flush=True)
    lock.release()
    """
)


def _spawn_joiner(host=HOST, **env):
    return subprocess.Popen([sys.executable, "-c", _JOINED_CHILD, host], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True,
                            env=_env(C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST=host, **env))


def test_joined_child_is_refused_at_the_next_question_after_the_shell_lets_go(shell, lockdir):
    child = _spawn_joiner()
    try:
        first = json.loads(child.stdout.readline())["first"]
        assert first["held"] is True and first["dl"] is True and first["refusal"] is None
        assert first["owned"] is False  # a join is never an owned flock
        shell.release()  # the shell lets go ...
        other = subprocess.Popen([sys.executable, "-c", _HOLDER, HOST], stdout=subprocess.PIPE, text=True, env=_env())
        try:
            assert other.stdout.readline().strip() == "held"  # ... and a third process takes the device
            child.stdin.write("go\n")
            child.stdin.flush()
            second = json.loads(child.stdout.readline())["second"]
        finally:
            other.kill()
            other.wait()
        assert second["held"] is False and second["dl"] is False
        assert second["refusal"] is not None and "does not hold the DeviceLock" in second["refusal"]
    finally:
        child.kill()
        child.wait()


def test_real_flock_hold_wins_over_a_join_entry(lockdir, monkeypatch):
    key = str(device_lock_path(HOST))
    monkeypatch.setitem(dl._SHELL_JOINS, key, 1)  # a join entry whose claim would not verify
    lock = DeviceLock(HOST, heartbeat_interval=None)
    assert lock.acquire(timeout=1)
    try:
        assert DeviceLock.held_by_this_process(HOST) and dl.held_by_this_process_in_any_dir(HOST)
        assert dl.owned_by_this_process_in_any_dir(HOST)
    finally:
        lock.release()


# ---- B: flash and persistence gates need a flock this process owns -------------------------------------


def test_every_flash_and_persistence_gate_refuses_a_joined_hold(lockdir, monkeypatch):
    from c64_test_harness.backends.ultimate64_client import Ultimate64Client
    from c64_test_harness.backends.ultimate64_firmware_flash import (
        FirmwareFlashRefusedError, flash_firmware)
    from c64_test_harness.backends.ultimate64_flash import FlashSaveRefusedError, save_config_item_to_flash
    from c64_test_harness.backends.ultimate64_time import TimeZoneSaveRefusedError, save_time_zone_to_flash

    lock = _joined(monkeypatch)
    try:
        client = Ultimate64Client(HOST, warn_unlocked=False)
        assert client._temp_lock_held() is True and client._own_lock_held() is False
        with pytest.raises(FlashSaveRefusedError, match="joined from a lock shell"):
            save_config_item_to_flash(client, "Cat", "Item", "v")
        with pytest.raises(TimeZoneSaveRefusedError, match="joined from a lock shell"):
            save_time_zone_to_flash(client, "Iceland", restart_from_flash=lambda: None)
        with pytest.raises(FirmwareFlashRefusedError, match="joined from a lock shell"):
            flash_firmware(HOST, MagicMock(), reformat_flash_disk=False, dry_run=True)
    finally:
        lock.release()


def test_flash_gates_accept_a_lock_this_process_owns(lockdir):
    from c64_test_harness.backends.ultimate64_client import Ultimate64Client

    lock = DeviceLock(HOST, heartbeat_interval=None)
    assert lock.acquire(timeout=1)
    try:
        assert Ultimate64Client(HOST, warn_unlocked=False)._own_lock_held() is True
    finally:
        lock.release()


# ---- C: joiners take turns -------------------------------------------------------------------------------

_TURN_CHILD = textwrap.dedent(
    """
    import sys, time, os
    from c64_test_harness.backends.device_lock import DeviceLock
    host, mark = sys.argv[1], sys.argv[2]
    lock = DeviceLock(host, allow_nested=True)
    assert lock.acquire(timeout=40, progress_window=None)
    open(mark + ".in." + str(os.getpid()), "w").close()
    time.sleep(1.0)
    n_in = len([f for f in os.listdir(os.path.dirname(mark)) if ".in." in f])
    n_out = len([f for f in os.listdir(os.path.dirname(mark)) if ".out." in f])
    print(n_in - n_out, flush=True)   # how many held at once, counting me
    open(mark + ".out." + str(os.getpid()), "w").close()
    lock.release()
    """
)


def test_sibling_joiners_hold_one_at_a_time(shell, tmp_path):
    marks = tmp_path / "marks"
    marks.mkdir()
    kids = [subprocess.Popen([sys.executable, "-c", _TURN_CHILD, HOST, str(marks / "m")],
                             stdout=subprocess.PIPE, text=True,
                             env=_env(C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST=HOST))
            for _ in range(3)]
    try:
        outs = [int(k.communicate(timeout=90)[0].strip()) for k in kids]
    finally:
        for k in kids:
            if k.poll() is None:
                k.kill()
                k.wait()
    assert outs == [1, 1, 1], outs


def test_second_joiner_times_out_while_the_first_holds(shell):
    first = _spawn_joiner()
    try:
        assert "first" in json.loads(first.stdout.readline())
        res = _run_child(HOST, 1.5, C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST=HOST)
        assert res["got"] is False  # the shell's hold is real, but the first child has the turn
        first.stdin.write("go\n")
        first.stdin.flush()
        first.stdout.readline()
        first.wait(timeout=30)
        assert _run_child(HOST, 20, C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST=HOST)["got"] is True
    finally:
        first.kill()
        first.wait()


def test_the_shell_never_takes_the_join_flock(shell, lockdir):
    assert not Path(str(device_lock_path(HOST)) + ".join").exists()


def test_a_join_advances_the_acquire_epoch_like_a_handover(lockdir, monkeypatch):
    fake_lock_shell(monkeypatch, HOST)
    before = dl.acquire_epoch(HOST)
    a = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    assert a.acquire(timeout=0.5)
    assert dl.acquire_epoch(HOST) == before + 1
    b = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    assert b.acquire(timeout=0.5)
    assert dl.acquire_epoch(HOST) == before + 1  # a nested join is not a handover
    b.release()
    a.release()
    c = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    assert c.acquire(timeout=0.5)
    assert dl.acquire_epoch(HOST) == before + 2
    c.release()


def test_firmware_flash_recheck_during_a_flash_refuses_a_joined_hold(lockdir, monkeypatch):
    from c64_test_harness.backends import ultimate64_firmware_flash as ff

    class _Run:
        record = MagicMock(host=HOST)

        def fail(self, exc, msg):
            return exc(msg, self.record)

    lock = _joined(monkeypatch)
    try:
        with pytest.raises(ff.FirmwareFlashRefusedError, match="no longer held by this process"):
            ff._require_lock(_Run())
    finally:
        lock.release()
    own = DeviceLock(HOST, heartbeat_interval=None)
    assert own.acquire(timeout=1)
    try:
        ff._require_lock(_Run())
    finally:
        own.release()


def test_a_join_arriving_during_the_drain_waits_for_it(lockdir, monkeypatch):
    import threading

    draining, proceed = threading.Event(), threading.Event()

    class _Slow:
        def drain(self, reason=""):
            draining.set()
            assert proceed.wait(10)

    slow = _Slow()
    register_release_callback(HOST, slow, "drain")
    first = _joined(monkeypatch)
    rel = threading.Thread(target=first.release)
    rel.start()
    assert draining.wait(10)
    second = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    got = []
    j = threading.Thread(target=lambda: got.append(second.acquire(timeout=10)))
    j.start()
    j.join(0.7)
    assert j.is_alive() and not got  # waiting for the drain, not nested onto a dying join
    proceed.set()
    rel.join(10)
    j.join(10)
    assert got == [True] and second.held
    assert dl._SHELL_JOINS and list(dl._SHELL_JOINS.values()) == [1]
    second.release()
    assert dl._SHELL_JOINS == {}


# ---- R2: a timed-out wait for the join turn does not queue behind the shell ----------------------------

_DEFAULT_WINDOW_CHILD = textwrap.dedent(
    """
    import json, logging, sys, time
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    from c64_test_harness.backends.device_lock import DeviceLock
    lock = DeviceLock(sys.argv[1], allow_nested=True)
    t0 = time.monotonic()
    got = lock.acquire(timeout=float(sys.argv[2]))          # the DEFAULT progress_window
    print(json.dumps({"got": got, "joined": lock._shell_joined, "elapsed": time.monotonic() - t0}), flush=True)
    lock.release()
    """
)

# Joins, then runs a grandchild that tries to join too, and reports what the grandchild saw.
_PARENT_OF_GRANDCHILD = textwrap.dedent(
    """
    import subprocess, sys
    from c64_test_harness.backends.device_lock import DeviceLock
    host = sys.argv[1]
    lock = DeviceLock(host, allow_nested=True)
    assert lock.acquire(timeout=20, progress_window=None)
    out = subprocess.run([sys.executable, "-c", sys.argv[2], host, "1.5"], capture_output=True, text=True, timeout=60)
    print(out.stdout.strip().splitlines()[-1], flush=True)
    print(out.stderr, file=sys.stderr, flush=True)
    lock.release()
    """
)

_WARNING_TEXT = "timed out waiting for another process under the same lock shell"


@pytest.fixture
def heartbeating_shell(lockdir):
    """This process is a lock shell that heartbeats like a real one (default interval)."""
    lock = DeviceLock(HOST, heartbeat_interval=0.2)
    assert lock.acquire(timeout=5)
    yield lock
    lock.release()


def _child_json(proc, timeout):
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise AssertionError("child still waiting: it queued behind its own lock shell")
    return json.loads(out.strip().splitlines()[-1]), err


def test_a_joiner_whose_turn_wait_times_out_fails_fast_instead_of_queueing_behind_the_shell(heartbeating_shell):
    first = _spawn_joiner()  # sibling A: joined, holds the turn until told to go
    try:
        assert "first" in json.loads(first.stdout.readline())
        t0 = time.monotonic()
        b = subprocess.Popen([sys.executable, "-c", _DEFAULT_WINDOW_CHILD, HOST, "1.5"], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True,
                             env=_env(C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST=HOST))
        res, err = _child_json(b, 15)
        assert res["got"] is False and res["joined"] is False
        assert time.monotonic() - t0 < 10 and res["elapsed"] < 6, res
        assert _WARNING_TEXT in err and "not queueing behind the shell" in err
        assert _flock_is_held(device_lock_path(HOST))  # the shell is still holding throughout
    finally:
        first.kill()
        first.wait()


def test_a_grandchild_of_a_joined_child_fails_after_one_timeout_with_the_same_warning(heartbeating_shell):
    parent = subprocess.Popen([sys.executable, "-c", _PARENT_OF_GRANDCHILD, HOST, _DEFAULT_WINDOW_CHILD],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env=_env(C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST=HOST))
    res, err = _child_json(parent, 30)
    assert res["got"] is False and res["joined"] is False
    assert 1.0 < res["elapsed"] < 5.0, res  # one timeout (1.5 s), not two and not the shell's lifetime
    assert _WARNING_TEXT in err


_JOINER_THEN_REPORT = textwrap.dedent(
    """
    import json, sys, time
    from c64_test_harness.backends.device_lock import DeviceLock
    lock = DeviceLock(sys.argv[1], allow_nested=True)
    got = lock.acquire(timeout=float(sys.argv[2]), progress_window=None)
    print(json.dumps({"got": got, "joined": lock._shell_joined,
                      "held": DeviceLock.held_by_this_process(sys.argv[1])}), flush=True)
    lock.release()
    """
)


def test_a_joiner_waiting_for_its_turn_does_not_come_back_joined_when_the_shell_let_go(shell, lockdir):
    first = _spawn_joiner()  # A holds the turn on .join
    other = None
    try:
        assert "first" in json.loads(first.stdout.readline())
        b = subprocess.Popen([sys.executable, "-c", _JOINER_THEN_REPORT, HOST, "6"], stdout=subprocess.PIPE,
                             text=True, env=_env(C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST=HOST))
        time.sleep(1.5)  # B is now waiting for .join
        shell.release()  # the shell lets go ...
        other = subprocess.Popen([sys.executable, "-c", _HOLDER, HOST], stdout=subprocess.PIPE, text=True, env=_env())
        assert other.stdout.readline().strip() == "held"  # ... and a third process takes the device
        first.stdin.write("go\n")  # A gives up its turn; B gets .join and must re-check the claim
        first.stdin.flush()
        res, _ = _child_json(b, 30)
        assert res["joined"] is False and res["held"] is False
        assert res["got"] is False  # it queued behind the third process and ran out of time
    finally:
        first.kill()
        first.wait()
        if other is not None:
            other.kill()
            other.wait()


# ---- R2: an unreadable process table is reported as such ------------------------------------------------


def test_unreadable_ancestry_is_named_in_the_refusal_and_the_warning(lockdir, monkeypatch, caplog):
    from c64_test_harness.backends.ultimate64_temp_gc import lock_shell_refusal

    fake_lock_shell(monkeypatch, HOST, ancestors=None)
    why = lock_shell_refusal(HOST)
    assert why is not None and "could not be read" in why and "not an ancestor" not in why
    lock = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    with caplog.at_level("WARNING", logger="c64_test_harness.backends.device_lock"):
        assert lock._join_lock_shell(1.0) is False
    assert any("could not be read" in r.message for r in caplog.records)
    assert not DeviceLock.held_by_this_process(HOST)  # fail closed


def test_release_drain_skip_names_an_unreadable_process_table(lockdir, monkeypatch, caplog):
    d = _Drain()
    register_release_callback(HOST, d, "drain")
    lock = _joined(monkeypatch)
    fake_lock_shell(monkeypatch, HOST, ancestors=None)  # ps stops working before the release
    with caplog.at_level("WARNING", logger="c64_test_harness.backends.device_lock"):
        lock.release()
    assert d.calls == []
    skipped = [r.message for r in caplog.records if "drain was skipped" in r.message]
    assert skipped and "could not be read" in skipped[0] and "no longer holds" not in skipped[0]


def test_a_shell_bound_to_another_device_is_logged_at_info_not_warning(lockdir, monkeypatch, caplog):
    fake_lock_shell(monkeypatch, "192.0.2.99")
    lock = DeviceLock(HOST, allow_nested=True, heartbeat_interval=None)
    with caplog.at_level("INFO", logger="c64_test_harness.backends.device_lock"):
        assert lock._join_lock_shell(1.0) is False
    recs = [r for r in caplog.records if "does not verify" in r.message]
    assert recs and all(r.levelname == "INFO" for r in recs)


def test_join_waits_on_two_devices_do_not_block_each_other(lockdir, monkeypatch):
    a = dl._shell_join_mutex(str(device_lock_path(HOST)))
    b = dl._shell_join_mutex(str(device_lock_path("192.0.2.77")))
    assert a is not b and dl._shell_join_mutex(str(device_lock_path(HOST))) is a
    assert a.acquire(timeout=1)
    try:
        assert b.acquire(timeout=0.2)
        b.release()
    finally:
        a.release()


# ---- R2: enable_ftp_service accepts a fresh-verified join (RAM-only write) ------------------------------


def test_enable_ftp_service_accepts_a_joined_hold_and_refuses_once_the_shell_lets_go(lockdir, monkeypatch):
    from c64_test_harness.backends.ultimate64_client import Ultimate64Client, Ultimate64Error
    from c64_test_harness.backends.ultimate64_helpers import enable_ftp_service

    lock = _joined(monkeypatch)
    try:
        client = Ultimate64Client(HOST, warn_unlocked=False)
        client.get_config_value = lambda c, i: "Enabled"
        assert enable_ftp_service(client) is False  # held: the gate passed (and nothing to write)
        fake_lock_shell(monkeypatch, HOST, holder=None)  # the shell lets go
        with pytest.raises(Ultimate64Error, match="does not hold the device's DeviceLock"):
            enable_ftp_service(client)
    finally:
        lock.release()


_NO_PROGRESS_CHILD = _DEFAULT_WINDOW_CHILD.replace("lock.acquire(timeout=float(sys.argv[2]))", "lock.acquire(timeout=float(sys.argv[2]), progress_window=None)")


def test_a_timed_out_turn_with_a_claim_that_no_longer_verifies_queues_normally(shell, lockdir):
    first = _spawn_joiner()  # A holds the turn past B's timeout
    other = None
    try:
        assert "first" in json.loads(first.stdout.readline())
        b = subprocess.Popen([sys.executable, "-c", _NO_PROGRESS_CHILD, HOST, "3"], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True,
                             env=_env(C64U_LOCK_PID=str(os.getpid()), C64U_LOCK_HOST=HOST))
        time.sleep(1.0)  # B is waiting for .join
        shell.release()  # the shell lets go during the wait ...
        other = subprocess.Popen([sys.executable, "-c", _HOLDER, HOST], stdout=subprocess.PIPE, text=True, env=_env())
        assert other.stdout.readline().strip() == "held"  # ... and a third process holds the device
        res, err = _child_json(b, 30)
        assert res["got"] is False and res["joined"] is False
        assert "not queueing behind the shell" not in err  # the claim is gone: the normal queue, not the busy verdict
        assert res["elapsed"] > 4.5, res  # the fallback queue ran its own fresh timeout after the turn wait's
    finally:
        first.kill()
        first.wait()
        if other is not None:
            other.kill()
            other.wait()
