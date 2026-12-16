"""A ``DeviceLock(allow_nested=True)`` joins a verified lock shell's hold instead of queueing behind it (#661).

Safety tests for ``DeviceLock``: a live module run as a child of a process that holds the device's lock
must not queue behind its own parent, a claim that does not verify must still queue, and a joined hold
must never release, unlink or rewrite what the shell owns. The cross-process tests use real processes
and a temporary lock directory; nothing here reaches a device.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import textwrap
import time

import pytest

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
    assert DeviceLock(HOST, heartbeat_interval=None).acquire(timeout=0.3) is True  # the fake holder is not a flock
    # (no flock is really held, so this takes the real flock: the point is it did not register a shell join)
    assert dl._SHELL_JOINED_KEYS == set()


def test_custom_lock_dir_never_joins(lockdir, tmp_path, monkeypatch):
    fake_lock_shell(monkeypatch, HOST)
    other = tmp_path / "elsewhere"
    other.mkdir()
    lock = DeviceLock(HOST, lock_dir=other, allow_nested=True, heartbeat_interval=None)
    assert lock._join_lock_shell() is False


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
    assert dl._SHELL_JOINED_KEYS == set()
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
    assert lock._join_lock_shell() is False
    assert not DeviceLock.held_by_this_process(HOST)
