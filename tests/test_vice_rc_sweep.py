"""``sweep_stale_vice_rc_files`` (#636): user-side removal of rc files that a
launcher killed before ``stop()`` left behind.  Every test works in
``tmp_path`` only; the real temp directory is never touched.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from c64_test_harness.backends.vice_lifecycle import sweep_stale_vice_rc_files

PS = "/sbin/launchd\n/usr/bin/other thing\n"  # a non-empty listing, names nothing


def _old(path: Path, age: float = 3600.0) -> Path:
    path.write_text("x")
    t = time.time() - age
    os.utime(path, (t, t))
    return path


def _sweep(tmp_path: Path, **kw):
    # Guard: never let a test sweep anything outside its own tmp_path.
    d = kw.pop("directory", tmp_path)
    assert os.path.realpath(d).startswith(os.path.realpath(tmp_path))
    kw.setdefault("process_args", PS)
    return sweep_stale_vice_rc_files(d, **kw)


def test_removes_old_regular_owned_file_only(tmp_path):
    old = _old(tmp_path / "vice_eth_abc.rc")
    wrong_name = _old(tmp_path / "vice_eth_abc.txt")
    other = _old(tmp_path / "x_vice_eth_abc.rc")
    adir = tmp_path / "vice_eth_dir.rc"
    adir.mkdir()
    target = _old(tmp_path / "target")
    link = tmp_path / "vice_eth_link.rc"
    link.symlink_to(target)
    removed = _sweep(tmp_path, min_age=0.0)
    assert removed == [str(old)]
    assert not old.exists()
    assert wrong_name.exists() and other.exists() and adir.is_dir()
    assert link.is_symlink() and target.exists()


def test_young_file_is_kept(tmp_path):
    young = _old(tmp_path / "vice_eth_young.rc", age=1.0)
    assert _sweep(tmp_path) == []
    assert young.exists()
    assert _sweep(tmp_path, min_age=0.0) == [str(young)]


def test_file_owned_by_someone_else_is_kept(tmp_path, monkeypatch):
    f = _old(tmp_path / "vice_eth_other.rc")
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)
    assert _sweep(tmp_path) == []
    assert f.exists()


def test_refuses_as_root(tmp_path, monkeypatch):
    f = _old(tmp_path / "vice_eth_root.rc")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(PermissionError):
        _sweep(tmp_path)
    assert f.exists()


@pytest.mark.parametrize("listing", ["", "   \n"])
def test_empty_process_listing_deletes_nothing(tmp_path, listing):
    f = _old(tmp_path / "vice_eth_failclosed.rc")
    assert _sweep(tmp_path, process_args=listing) == []
    assert f.exists()


def test_failed_ps_deletes_nothing(tmp_path, monkeypatch):
    f = _old(tmp_path / "vice_eth_psfail.rc")

    def boom(*a, **k):
        raise OSError("no ps")

    monkeypatch.setattr(subprocess, "run", boom)
    assert sweep_stale_vice_rc_files(tmp_path) == []
    assert f.exists()


def test_swapped_directory_symlink_is_not_followed(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    victim = _old(real / "vice_eth_victim.rc")
    link = tmp_path / "T"
    link.symlink_to(real)
    with pytest.raises(OSError):
        _sweep(tmp_path, directory=link)
    assert victim.exists()


def test_file_named_by_a_running_process_is_kept(tmp_path):
    live = _old(tmp_path / "vice_eth_live.rc")
    stale = _old(tmp_path / "vice_eth_stale.rc")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)",
         "x64sc", "-addconfig", str(live)]
    )
    try:
        for _ in range(100):
            shown = subprocess.run(
                ["ps", "-p", str(proc.pid), "-o", "args="],
                capture_output=True, text=True,
            ).stdout
            if str(live) in shown:
                break
            time.sleep(0.05)
        removed = sweep_stale_vice_rc_files(tmp_path)  # real ps listing
    finally:
        proc.kill()
        proc.wait()
    assert live.exists()
    assert removed == [str(stale)]


def test_in_use_match_is_exact_not_a_prefix(tmp_path):
    f = _old(tmp_path / "vice_eth_ab.rc")
    listing = f"x64sc -addconfig {f}.bak\n"
    assert _sweep(tmp_path, process_args=listing) == [str(f)]


def test_trailing_slash_directory_matches_listing(tmp_path):
    f = _old(tmp_path / "vice_eth_slash.rc")
    listing = f"x64sc -addconfig {f}\n"
    assert _sweep(tmp_path, directory=str(tmp_path) + "/", process_args=listing) == []
    assert f.exists()
    got = _sweep(tmp_path, directory=str(tmp_path) + "/")  # not listed: removed
    assert got == [str(f)]


def test_in_use_match_ignores_how_the_directory_is_spelled(tmp_path, monkeypatch):
    sub = tmp_path / "sub"
    sub.mkdir()
    f = _old(tmp_path / "vice_eth_spell.rc")
    listing = f"x64sc -addconfig {f}\n"
    monkeypatch.chdir(tmp_path)
    for spelling in ("sub/..", "./", str(sub) + "/.."):
        assert _sweep(tmp_path, directory=spelling, process_args=listing) == []
        assert f.exists()


def test_default_directory_is_resolved_but_explicit_one_is_strict(tmp_path, monkeypatch):
    import tempfile

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "T"
    link.symlink_to(real)
    f = _old(real / "vice_eth_default.rc")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(link))
    got = sweep_stale_vice_rc_files(process_args=PS)
    assert got == [str(f)]
    g = _old(real / "vice_eth_strict.rc")
    with pytest.raises(OSError):
        sweep_stale_vice_rc_files(link, process_args=PS)
    assert g.exists()
