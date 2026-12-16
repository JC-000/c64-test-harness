"""The ``vice_eth_*.rc`` sweep inlined in the bridge scripts (#636).

``ViceProcess`` writes its ethernet rc file with ``tempfile.mkstemp`` under
the user's temp directory, which on macOS is not ``/tmp``.  The four scripts
(two teardown, two cleanup) carry the same ``vice-rc-sweep`` block; each
test runs that block, extracted from each script, in a plain ``bash`` against
a temporary directory.  No sudo, no network state, no script is run as a
whole.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
NAMES = [
    "teardown-bridge-feth-macos.sh",
    "teardown-bridge-tap.sh",
    "cleanup-bridge-feth-macos.sh",
    "cleanup-bridge-networking.sh",
]


def _block(name: str) -> str:
    text = (SCRIPTS / name).read_text()
    begin = text.index("# BEGIN vice-rc-sweep")
    end = text.index("# END vice-rc-sweep")
    return text[begin:end]


def _bash(name: str, body: str, env_extra: dict[str, str] | None = None):
    import os

    env = dict(os.environ)
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", "-c", _block(name) + "\n" + body],
        capture_output=True, text=True, env=env, timeout=30,
    )


@pytest.mark.parametrize("name", NAMES)
def test_sweep_removes_only_regular_matching_files(name, tmp_path):
    old = tmp_path / "vice_eth_abc123.rc"
    old.write_text("x")
    other = tmp_path / "vice_eth_abc123.txt"
    other.write_text("x")
    unrelated = tmp_path / "other_vice_eth_x.rc"
    unrelated.write_text("x")
    adir = tmp_path / "vice_eth_dir.rc"
    adir.mkdir()
    (adir / "inner").write_text("x")
    target = tmp_path / "target"
    target.write_text("x")
    link = tmp_path / "vice_eth_link.rc"
    link.symlink_to(target)

    r = _bash(name, f'sweep_vice_rc "{tmp_path}"')
    assert r.returncode == 0, r.stderr
    assert not old.exists()
    assert other.exists() and unrelated.exists()
    assert adir.is_dir() and (adir / "inner").exists()
    assert link.is_symlink() and target.exists()


@pytest.mark.parametrize("name", NAMES)
def test_sweep_keeps_file_a_running_process_names(name, tmp_path):
    live = tmp_path / "vice_eth_live.rc"
    live.write_text("x")
    stale = tmp_path / "vice_eth_stale.rc"
    stale.write_text("x")
    # A live x64sc carries "-addconfig <rc>" on its command line.
    proc = subprocess.Popen(["bash", "-c", "sleep 60; true", "x64sc", "-addconfig", str(live)])
    try:
        for _ in range(100):  # wait for the exec: ps shows the new args
            shown = subprocess.run(
                ["ps", "-p", str(proc.pid), "-o", "args="],
                capture_output=True, text=True,
            ).stdout
            if str(live) in shown:
                break
            time.sleep(0.05)
        r = _bash(name, f'sweep_vice_rc "{tmp_path}"')
    finally:
        proc.kill()
        proc.wait()
    assert r.returncode == 0, r.stderr
    assert live.exists()
    assert not stale.exists()


@pytest.mark.parametrize("name", NAMES)
def test_sweep_covers_the_users_tmpdir_and_survives_missing_dirs(name, tmp_path):
    user_tmp = tmp_path / "T"
    user_tmp.mkdir()
    old = user_tmp / "vice_eth_zzz.rc"
    old.write_text("x")
    r = _bash(
        name,
        f'sweep_vice_rc "{tmp_path}/does-not-exist" '
        '$(vice_rc_dirs | sort -u)',
        {"TMPDIR": str(user_tmp) + "/"},
    )
    assert r.returncode == 0, r.stderr
    assert not old.exists()


@pytest.mark.parametrize("name", NAMES)
def test_dirs_name_tmp_and_the_users_tmpdir(name, tmp_path):
    r = _bash(name, "vice_rc_dirs", {"TMPDIR": str(tmp_path) + "/"})
    assert r.returncode == 0, r.stderr
    dirs = r.stdout.split("\n")
    assert "/tmp" in dirs
    assert str(tmp_path) in dirs


def test_all_four_scripts_carry_the_same_block():
    blocks = {n: _block(n) for n in NAMES}
    assert len(set(blocks.values())) == 1, "inlined sweep blocks diverged"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
