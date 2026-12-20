"""Live test for the REU-as-a-file pair and UCI LOAD_REU / SAVE_REU (issue #607).

**Run on** an Ultimate 64 Elite running unmodified upstream GideonZ/1541ultimate master 9709c50b2 (it reports 3.15a), 2026-11-30, n=2 runs under the
``DeviceLock``, 3 passed and none skipped each time (about 15 s for the
whole module); later on an Ultimate 64 Elite (2026-12-18) and on C64 Ultimate
hardware over WiFi (2026-12-19), both 3.15a development builds based on
upstream master, 3 passed on each (16.5 s, 26.0 s), plus per-size sweeps
from 128 KB to 16 MB with times (issue #607 comments: the command alone up to
53.2 s at 16 MB, the whole helper call up to 145.9 s on the C64 Ultimate
over WiFi, mostly FTP). The directory listed the same before and after, and
the teardown wrote the config items it owns back to the defaults the device
reported. **Not run or not measured:** firmware as released (v3.15 / v3.15a
as shipped) or the ``u64ii`` branch; a non-zero ``REU Preload Offset``; a
hidden file found by ``MLST`` on a device; the 8.3-alias reading; the ``.bu``
rename with an existing target (the pair refuses that case); the timeout
and interrupt paths; a password-protected device; the extract by file above
the sizes the last test here uses (a manual run at 16 MB is in the PR for
#607); a real 1750/1764 REC (the 512 KB line behaviour is measured on the
two devices only).
Written from the firmware source (GideonZ/1541ultimate upstream master
9709c50b2) and from the offline model in ``tests/test_uci_reu_file.py``: on
another device or build, read its failures as findings about that reading,
not as regressions.

What it does, with a 128 KB REU and the Command Interface enabled for the
run, in the one existing directory the operator names in
``UCI_REU_FILE_DIR`` (never ``/Temp``, never ``/Flash``, never a volume
root):

1. stashes two 256-byte patterns into the REU through the REC registers (at
   its first and last 256 bytes), has the firmware save the REU to a file
   (``reu_save_to_file``), and compares the fetched file with those patterns
   and with the staging-window extract (``extract_reu_contents``) of the
   whole REU;
2. puts a different 128 KB image on the device, has the firmware load it
   (``reu_load_from_file``) and compares the staging-window extract with it;
3. disables the REU and checks that ``uci_reu_load`` raises the ``84``
   status, and that the control target still answers afterwards;
4. (last test) at 128 KB and 512 KB, stashes patterns, extracts the REU with
   ``method="staging"`` and with the default (``auto``), checks that ``auto``
   logged the file path, that both are equal and hold the patterns, and that
   the ``C64 and Cartridge Settings`` category and the top-level listing of
   the first writable volume are the same before and after. This is the one
   test where the harness itself creates a directory on the device:
   ``/<volume>/c64h-reu`` (removed again when it was missing).

Env gates (any unset -> skips cleanly):

* ``UCI_REU_FILE_LIVE=1``  -- master switch for this module.
* ``U64_HOST``             -- the device.
* ``U64_ALLOW_MUTATE=1``   -- every test here changes device configuration.
* ``UCI_REU_FILE_DIR``     -- an existing directory on the device, below a
  volume (``/<volume>/<directory>``), chosen by the operator for this run.
  There is no default. It must be short: the firmware's ``REU Preload
  Image`` item holds 31 characters and this module's file names take 12 of
  them with the ``/``, so the directory may be 19 characters at most. The
  module creates two files there, ``s<6 hex>.reu`` and ``l<6 hex>.reu``,
  under names made up per run; it refuses to start if either, or the
  ``.bu`` name a save would rename to, is already there. Teardown deletes
  whichever of its own files are still listed, so the listing of the
  directory is the same before and after; compare it. Nothing else in the
  directory is read, changed or deleted, and the directory is not created.

Configuration it writes, all in ``C64 and Cartridge Settings``, all in
memory only (never saved to flash): ``RAM Expansion Unit`` and ``REU Size``
(``set_reu``), ``Command Interface`` (``enable_uci``), and ``REU Preload
Image`` (by the helpers under test, which put back the value they read).
Teardown writes each of those four back to the default the device reports
for it, one bodyless PUT per item. ``REU Preload Offset`` must already read
``0 KB`` (its default); it is not written.

It resets the C64 at the start and at the end, and writes RAM: 256 bytes at
``$0800`` twice (written back afterwards) and the staging-window extract's
own stash and restore of ``$0800-$87FF``. FTP File Service must already be
enabled; nothing here enables it. ``/Temp`` on leak-prone firmware: this
module's own RAM writes and UCI routines go through the transport (chunked
query-string PUTs), its config writes are bodyless PUTs, and its files move
over FTP straight to the named volume, so it adds no attachment of its own;
what the manager itself spends is covered by the harness's ``/Temp``
hygiene under the ``DeviceLock`` it holds.

Do not run it while a disk or tape operation is in progress on the device
(#573: every host memory access stops the 6510 for a moment).
"""
from __future__ import annotations

import logging
import os
import time
import uuid

import pytest

import c64_test_harness
from c64_test_harness import create_manager
from c64_test_harness.backends.ultimate64_helpers import CAT_CART, set_reu
from c64_test_harness.backends.ultimate64_storage import (
    _check_path,
    storage_delete_file,
    storage_list_dir,
    storage_writable_volumes,
)
from c64_test_harness.screen import wait_for_text
from c64_test_harness.snapshot import (
    _REC_CMD_C64_TO_REU,
    _REU_STAGING_BASE,
    _rec_transfer,
    extract_reu_contents,
)
from c64_test_harness.uci_network import (
    CTRL_CMD_IDENTIFY,
    UCIReuError,
    enable_uci,
    uci_control_command,
    uci_reu_load,
)
from c64_test_harness.uci_reu_file import (
    REU_IMAGE_ITEM,
    REU_IMAGE_PATH_MAX,
    reu_backup_path,
    reu_load_from_file,
    reu_save_to_file,
)
from live_fixture_teardown import (
    attempt_steps,
    raise_teardown_failures,
    read_restore_defaults,
    restore_default_steps,
)

_LIVE = os.environ.get("UCI_REU_FILE_LIVE")
_HOST = os.environ.get("U64_HOST")
_ALLOW_MUTATE = os.environ.get("U64_ALLOW_MUTATE")
_PARENT = (os.environ.get("UCI_REU_FILE_DIR") or "").strip()

pytestmark = [
    pytest.mark.skipif(not _LIVE, reason="UCI_REU_FILE_LIVE not set"),
    pytest.mark.skipif(not _HOST, reason="U64_HOST not set"),
    pytest.mark.skipif(not _ALLOW_MUTATE, reason=(
        "U64_ALLOW_MUTATE not set: every test here enables the REU and the "
        "Command Interface and writes the REU Preload Image item")),
    pytest.mark.skipif(not _PARENT, reason=(
        "UCI_REU_FILE_DIR not set: name the existing device directory this module "
        "may create its two files in (there is no default)")),
]

_REU_SIZE = "128 KB"
_REU_BYTES = 128 * 1024
_OWNED_ITEMS = ["RAM Expansion Unit", "REU Size", "Command Interface", REU_IMAGE_ITEM]
#: Seconds for one 128 KB save or load. Generous on purpose: the whole module
#: took about 15 s on an Ultimate 64 Elite (n=2); no time per transfer was taken.
_TRANSFER_TIMEOUT = 60.0


def _pattern(n: int, seed: int) -> bytes:
    return bytes((i * 29 + (i >> 8) * 11 + seed) & 0xFF for i in range(n))


def _work_dir() -> str:
    """``UCI_REU_FILE_DIR``, refused unless it is a directory below a volume
    that the storage helpers may write to, short enough for the config item."""
    parent = _PARENT.rstrip("/")
    try:
        parts = _check_path(f"{parent}/s000000.reu", write=True)
    except ValueError as exc:
        pytest.fail(f"UCI_REU_FILE_DIR={_PARENT!r} is not a directory this module may "
                    f"write in: {exc}")
    if len(parts) < 3:
        pytest.fail(f"UCI_REU_FILE_DIR={_PARENT!r} is a volume root; name a directory "
                    "below one, so that nothing is created at the top of a volume")
    if len(f"{parent}/s000000.reu") > REU_IMAGE_PATH_MAX:
        pytest.fail(f"UCI_REU_FILE_DIR={_PARENT!r} is too long: with this module's "
                    f"12-character file names the path must fit the "
                    f"{REU_IMAGE_PATH_MAX} characters of {REU_IMAGE_ITEM!r}")
    return parent


def _ready(transport, timeout: float = 25.0) -> None:
    transport.reset()
    if wait_for_text(transport, "READY.", timeout=timeout, poll_interval=0.3,
                     verbose=False) is None:
        pytest.fail(f"machine did not reach READY. within {timeout}s")
    time.sleep(5.0)   # the U64 rewrites $0801 a few seconds after the banner


class _Files:
    """The two files this module may create, and the names it must not find."""

    def __init__(self, directory: str) -> None:
        tag = uuid.uuid4().hex[:6]
        self.directory = directory
        self.save_path = f"{directory}/s{tag}.reu"
        self.load_path = f"{directory}/l{tag}.reu"
        #: Set once the directory was seen to hold none of this run's names:
        #: only then is a file under one of them this run's to delete.
        self.clear_at_start = False

    def _names(self) -> set[str]:
        return {e.name.casefold() for e in storage_list_dir(_HOST, self.directory)}

    def require_clear(self) -> None:
        present = self._names()
        for path in (self.save_path, self.load_path,
                     reu_backup_path(self.save_path), reu_backup_path(self.load_path)):
            if path.rpartition("/")[2].casefold() in present:
                pytest.fail(f"{path} already exists on {_HOST}; this module creates and "
                            "deletes only files that were not there")
        self.clear_at_start = True

    def delete_created(self) -> None:
        if not self.clear_at_start:
            return          # nothing was created; whatever is there is not ours
        present = self._names()
        left = []
        for path in (self.save_path, self.load_path):
            if path.rpartition("/")[2].casefold() in present:
                storage_delete_file(_HOST, path)
        for path in (reu_backup_path(self.save_path), reu_backup_path(self.load_path)):
            if path.rpartition("/")[2].casefold() in present:
                left.append(path)
        if left:
            raise RuntimeError(
                f"{left} appeared on {_HOST} during the run and were NOT deleted: a "
                "save renames an existing target to that name, and none existed at "
                "the start, so this module does not know whose they are")


@pytest.fixture(scope="module")
def rig():
    """A locked device with a 128 KB REU and the Command Interface enabled.

    ``create_manager`` holds the ``DeviceLock``; the autouse guard holds it
    too (``allow_nested``). Teardown runs on every path out, each step on
    its own: delete the files this module created, write the four config
    items it owns back to their reported defaults, reset the C64. What
    could not be done is raised, by name, after the lock is released.
    """
    assert _HOST is not None
    directory = _work_dir()
    files = _Files(directory)
    failures: list = []
    with create_manager(backend="u64", u64_hosts=_HOST, lock_timeout=600.0) as mgr:
        with mgr.instance() as tgt:
            transport = tgt.transport
            client = transport.client
            plan = None
            try:
                files.require_clear()
                plan = read_restore_defaults(client, {CAT_CART: _OWNED_ITEMS})
                set_reu(client, True, size=_REU_SIZE)
                enable_uci(client)
                _ready(transport)
                yield transport, client, files
            finally:
                failures = attempt_steps([
                    ("delete created files", files.delete_created),
                    *(restore_default_steps(client, plan) if plan is not None else []),
                    ("reset C64", transport.reset),
                ])
    raise_teardown_failures("REU file rig teardown", failures)


def _stash(transport, reu_offset: int, data: bytes) -> None:
    """C64 -> REU through the REC registers, from ``$0800``, then put the
    C64 bytes back. The same registers the staging-window extract drives."""
    saved = transport.read_memory(_REU_STAGING_BASE, len(data))
    try:
        transport.write_memory(_REU_STAGING_BASE, data)
        _rec_transfer(transport, reu_offset=reu_offset, length=len(data),
                      command=_REC_CMD_C64_TO_REU)
        time.sleep(0.1)
    finally:
        transport.write_memory(_REU_STAGING_BASE, saved)


def test_save_to_file_returns_the_reu(rig):
    transport, client, files = rig
    head, tail = _pattern(256, seed=3), _pattern(256, seed=141)
    _stash(transport, 0, head)
    _stash(transport, _REU_BYTES - 256, tail)
    entry_image = client.get_config_item(CAT_CART, REU_IMAGE_ITEM)["current"]

    data = reu_save_to_file(transport, files.save_path, timeout=_TRANSFER_TIMEOUT)

    assert len(data) == _REU_BYTES
    # First the two read paths against each other: that is about the save.
    extracted = extract_reu_contents(transport, _REU_BYTES, method="staging")
    assert extracted == data, (
        "the saved file and the staging-window extract disagree; first difference at "
        f"{next(i for i in range(_REU_BYTES) if extracted[i] != data[i]):#x}")
    # Then the patterns: with the two read paths agreed, a mismatch here is the
    # REC stash (command $90; it has run on one Ultimate 64 Elite, through this
    # module only), not the save.
    assert data[:256] == head, (
        "the REU does not start with the stashed pattern, in the file and in the "
        "extract alike: the C64->REU stash at offset 0 did not take")
    assert data[-256:] == tail, (
        "the REU does not end with the stashed pattern, in the file and in the "
        "extract alike: the C64->REU stash at the top did not take")
    assert client.get_config_item(CAT_CART, REU_IMAGE_ITEM)["current"] == entry_image
    names = {e.name.casefold() for e in storage_list_dir(_HOST, files.directory)}
    assert files.save_path.rpartition("/")[2].casefold() not in names
    assert reu_backup_path(files.save_path).rpartition("/")[2].casefold() not in names


def test_load_from_file_fills_the_reu(rig):
    transport, client, files = rig
    image = _pattern(_REU_BYTES, seed=77)
    entry_image = client.get_config_item(CAT_CART, REU_IMAGE_ITEM)["current"]

    reply = reu_load_from_file(transport, files.load_path, image,
                               timeout=_TRANSFER_TIMEOUT)

    assert reply.transferred == _REU_BYTES, reply
    extracted = extract_reu_contents(transport, _REU_BYTES, method="staging")
    assert extracted == image, (
        "the REU does not hold the loaded file; first difference at "
        f"{next(i for i in range(_REU_BYTES) if extracted[i] != image[i]):#x}")
    assert client.get_config_item(CAT_CART, REU_IMAGE_ITEM)["current"] == entry_image
    names = {e.name.casefold() for e in storage_list_dir(_HOST, files.directory)}
    assert files.load_path.rpartition("/")[2].casefold() not in names


def test_reu_disabled_is_status_84_and_the_target_answers_afterwards(rig):
    transport, client, _files = rig
    set_reu(client, False)
    try:
        with pytest.raises(UCIReuError) as info:
            uci_reu_load(transport, timeout=_TRANSFER_TIMEOUT)
    finally:
        set_reu(client, True, size=_REU_SIZE)
    assert info.value.status_code == 84, info.value
    assert info.value.result == -2, info.value
    assert uci_control_command(transport, CTRL_CMD_IDENTIFY).ok


@pytest.fixture(scope="module", autouse=True)
def _record_head():
    """Which harness this run imported and from which commit (it goes in the log)."""
    import subprocess
    head = subprocess.run(
        ["git", "-C", os.path.dirname(c64_test_harness.__file__), "rev-parse", "HEAD"],
        capture_output=True, text=True).stdout.strip()
    print(f"\nHARNESS HEAD {head or 'unknown'} FILE {c64_test_harness.__file__}")


@pytest.mark.parametrize("size_label,size_bytes,auto_uses_file",
                         [("128 KB", 128 * 1024, False), ("512 KB", 512 * 1024, True)])
def test_extract_by_file_equals_extract_by_staging_and_auto_picks_by_size(
        rig, caplog, size_label, size_bytes, auto_uses_file):
    """Both methods on the same REU content give the same bytes; ``auto`` ran
    the file path at 512 KB and staged at 128 KB (below the threshold); the C64 and Cartridge config, the work volume's top-level
    listing are as found afterwards, and the file path left ``$0800-$87FF``
    (the staging window) as it was."""
    transport, client, _files = rig
    volume = storage_writable_volumes(_HOST)[0]
    set_reu(client, True, size=size_label)
    try:
        _ready(transport)
        marks = {0: _pattern(256, seed=5),
                 size_bytes // 2 - 4096: _pattern(256, seed=9),
                 size_bytes - 256: _pattern(256, seed=13)}
        for offset, data in marks.items():
            _stash(transport, offset, data)
        cfg_before = client.get_config_category(CAT_CART)
        listing_before = sorted(e.name for e in storage_list_dir(_HOST, f"/{volume}"))

        staged = extract_reu_contents(transport, size_bytes, method="staging")
        caplog.clear()
        caplog.set_level(logging.INFO)
        window_before = bytes(transport.read_memory(_REU_STAGING_BASE, 0x8000))
        started = time.monotonic()
        auto = extract_reu_contents(transport, size_bytes)
        took = time.monotonic() - started
        assert bytes(transport.read_memory(_REU_STAGING_BASE, 0x8000)) == window_before, (
            "the file path changed $0800-$87FF")

        wanted = "file path used" if auto_uses_file else "reu-size-below-threshold"
        assert any(wanted in r.getMessage() for r in caplog.records), (
            [r.getMessage() for r in caplog.records])
        if not auto_uses_file:
            # staged: the explicit file method must still agree with it
            assert extract_reu_contents(transport, size_bytes, method="file") == staged
        assert type(auto) is bytes and len(auto) == size_bytes
        assert auto == staged, (
            "the file path and the staging window disagree; first difference at "
            f"{next(i for i in range(size_bytes) if auto[i] != staged[i]):#x}")
        for offset, data in marks.items():
            assert auto[offset:offset + 256] == data
        assert client.get_config_category(CAT_CART) == cfg_before
        assert sorted(e.name for e in storage_list_dir(_HOST, f"/{volume}")) == listing_before
        logging.getLogger(__name__).info("file path extract at %s: %.2f s", size_label, took)
    finally:
        set_reu(client, True, size=_REU_SIZE)
