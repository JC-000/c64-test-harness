"""``extract_reu_contents`` by the REU-as-a-file path (#607), offline.

Functional: the extract runs over the firmware model of
``test_uci_reu_file`` (the real ``Ultimate64Transport`` and client, the 6510
+ UCI model executing the uploaded routine, the model's files, config and
REU), with the ``storage_*`` calls acting on that model. What is checked is
what the owner decided on 2026-12-19: on an Ultimate transport the
automatic method uses the file path when every prerequisite holds and the
staging window otherwise (saying which prerequisite failed); an explicit
``method="file"`` that cannot be met raises and never falls back; the
device configuration, the files and the directories are the same after as
before; and the default timeout scales with the REU size with a margin over
the measured times.

Also here: a REC transfer that crosses a 512 KB line is refused (measured on
both bench devices, #607: the part past the line lands 512 KB lower).

No device, no VICE.
"""
from __future__ import annotations

import logging
import warnings

import pytest

import c64_test_harness.snapshot as snap
import c64_test_harness.uci_reu_file as rfmod
from c64_test_harness.backends.ultimate64_client import Ultimate64Error
from c64_test_harness.backends.ultimate64_storage import StorageEntry
from c64_test_harness.memory_policy import MemoryPolicy, MemoryRegion, UnknownPolicy
from c64_test_harness.transport import TimeoutError as HarnessTimeout
from c64_test_harness.uci_network import UCIReuError, build_reu_save
from c64_test_harness.uci_reu_file import (
    REUFileUnavailableError,
    reu_file_timeout,
    reu_load_from_file,
    reu_save_to_file,
)
from test_uci_reu_file import (  # noqa: F401 - fixtures
    CAT, DIR, IMAGE, SIZES, _ReuDevice, _pattern, _rig, rf,
)
from test_uci_control_target import held, sleeps  # noqa: F401 - fixtures

WORK = "/usb1/c64h-reu"

# Worst UCI command time measured per size on either bench device (seconds,
# issue #607 comments, 2026-12-18/19: save direction, larger than load).
WORST_UCI = {
    128 * 1024: 1.3, 256 * 1024: 1.6, 512 * 1024: 2.4, 1 << 20: 4.2,
    2 << 20: 7.4, 4 << 20: 14.3, 8 << 20: 32.4, 16 << 20: 53.2,
}


def _prompt(dev, row: int = 3) -> None:
    """BASIC direct mode with ``READY.`` on the line above the cursor."""
    dev.mem[0x3A] = 0x00          # as after a reset: not $FF (measured)
    dev.mem[0x288] = 0x04
    dev.mem[0xD6] = row
    dev.mem[0x400:0x400 + 1000] = bytes([0x20]) * 1000
    ready = bytes([18, 5, 1, 4, 25, 46])
    dev.mem[0x400 + 40 * (row - 1):0x400 + 40 * (row - 1) + 6] = ready


def _with_jiffy(dev):
    """Make the model's jiffy clock ($A0-$A2) advance on every read of it
    while ``dev.ticking`` is true, as the KERNAL IRQ does on a running machine."""
    cls = type(dev)

    class Ticking(cls):
        def __call__(self, method, path, **kw):
            if (path == "/v1/machine:readmem" and kw.get("query")
                    and int(kw["query"]["address"], 16) == 0xA0 and self.ticking):
                self.mem[0xA2] = (self.mem[0xA2] + 6) & 0xFF
            return super().__call__(method, path, **kw)

    dev.__class__ = Ticking
    dev.ticking = True


class _NotAnUltimate:
    """Anything that is not an Ultimate64Transport."""
    halts_cpu_on_access = True


@pytest.fixture
def fx(rf, monkeypatch, caplog):
    """The rig plus a volume, a mkdir/rmdir and a staging sentinel."""
    caplog.set_level(logging.INFO)
    state = {"volumes": ["USB1"], "mkdir_fails": False, "staging_calls": [],
             "mkdirs": [], "rmdirs": [], "mkdir_fail_paths": set()}

    def volumes(host, **kw):
        v = state["volumes"]
        if isinstance(v, Exception):
            raise v
        return list(v)

    def mkdir(host, path, *, exist_ok=True, **kw):
        if state["mkdir_fails"] or path in state["mkdir_fail_paths"]:
            raise Ultimate64Error("MKD 553 (model)")
        state["mkdirs"].append(path)
        if path.casefold() in rf.model["dev"].dirs:
            return False
        rf.model["dev"].dirs.add(path.casefold())
        return True

    def rmdir(host, path, *, missing_ok=False, **kw):
        state["rmdirs"].append(path)
        dev = rf.model["dev"]
        if any(f.startswith(path.casefold() + "/") for f in dev.files):
            raise Ultimate64Error("RMD refused: not empty (model)")
        dev.dirs.discard(path.casefold())
        return True

    monkeypatch.setattr(rf, "storage_writable_volumes", volumes)
    monkeypatch.setattr(rf, "storage_mkdir", mkdir)
    monkeypatch.setattr(rf, "storage_rmdir", rmdir)

    def list_dir(host, path, **kw):
        dev = rf.model["dev"]
        prefix = path.casefold() + "/"
        return [StorageEntry(f[len(prefix):], "file", len(b))
                for f, b in sorted(dev.files.items())
                if f.startswith(prefix) and "/" not in f[len(prefix):]]

    monkeypatch.setattr(rf, "storage_list_dir", list_dir, raising=False)

    def staging(transport, size_bytes, **kw):
        state["staging_calls"].append((size_bytes, kw))
        return b"STAGING"

    monkeypatch.setattr(snap, "_extract_via_staging", staging)

    def make(**kw):
        kw.setdefault("size", "512 KB")      # auto takes the file path from 512 KB
        dev, transport = _rig(rf, **kw)
        dev.dirs.add("/usb1")
        _with_jiffy(dev)
        _prompt(dev)
        state["dev"] = dev
        return dev, transport

    state["make"] = make
    return state


def _snapshot_of(dev):
    return (dict(dev.config), dict(dev.files), set(dev.dirs))


def _reasons(caplog):
    return " ".join(r.getMessage() for r in caplog.records)


# --------------------------------------------------------------------------- #
# Automatic picks the file path when every prerequisite holds                 #
# --------------------------------------------------------------------------- #

def test_auto_uses_the_file_path_and_returns_the_staging_shape(sleeps, held, fx, caplog):
    dev, transport = fx["make"]()
    before = _snapshot_of(dev)
    window = bytes(dev.mem[0x0800:0x8800])

    out = snap.extract_reu_contents(transport, SIZES["512 KB"])

    assert type(out) is bytes and out == bytes(dev.reu) and len(out) == SIZES["512 KB"]
    assert fx["staging_calls"] == []
    assert [c[:2] for c in dev.commands] == [bytes([0x04, 0x09])]   # one SAVE_REU
    assert bytes(dev.mem[0x0800:0x8800]) == window        # staging window untouched
    assert _snapshot_of(dev) == before                    # config, files, dirs
    assert "file path" in _reasons(caplog)


def test_the_file_path_does_not_warn_about_the_staging_window(sleeps, held, fx, monkeypatch):
    dev, transport = fx["make"]()
    warned = []
    monkeypatch.setattr(snap, "_warn_if_layout_overlaps_staging_window",
                        lambda t: warned.append(t))
    snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert warned == []


def test_explicit_staging_never_touches_the_device(sleeps, held, fx):
    dev, transport = fx["make"]()
    out = snap.extract_reu_contents(transport, SIZES["512 KB"], method="staging")
    assert out == b"STAGING" and dev.calls == [] and dev.commands == []


def test_a_transport_that_is_not_an_ultimate_uses_staging_unchanged(fx, caplog):
    t = _NotAnUltimate()
    out = snap.extract_reu_contents(t, 4096)
    assert out == b"STAGING" and fx["staging_calls"][0][0] == 4096
    with pytest.raises(REUFileUnavailableError) as info:
        snap.extract_reu_contents(t, 4096, method="file")
    assert info.value.prerequisite == "transport"


def test_an_unknown_method_is_refused(fx):
    with pytest.raises(ValueError, match="method"):
        snap.extract_reu_contents(_NotAnUltimate(), 4096, method="usb")


# --------------------------------------------------------------------------- #
# One test per prerequisite: auto falls back and says why, explicit raises    #
# --------------------------------------------------------------------------- #

def _no_lock(fx, dev, transport, held):
    held.release()

def _ci_off(fx, dev, transport, held):
    dev.config["Command Interface"] = "Disabled"

def _reu_off(fx, dev, transport, held):
    dev.config["RAM Expansion Unit"] = "Disabled"

def _offset(fx, dev, transport, held):
    dev.config["REU Preload Offset"] = "128 KB"

def _size_differs(fx, dev, transport, held):
    dev.config["REU Size"] = "256 KB"

def _external(fx, dev, transport, held):
    dev.config["Cartridge Preference"] = "External"

def _not_at_prompt(fx, dev, transport, held):
    dev.mem[0xD6] = 30              # a cursor row no screen has, with READY. still on row 2

def _no_ready(fx, dev, transport, held):
    dev.mem[0x400:0x400 + 40] = bytes([0x20]) * 40
    dev.mem[0x400 + 80:0x400 + 86] = bytes([1, 2, 3, 4, 5, 6])

def _blank_screen(fx, dev, transport, held):
    dev.mem[0x400:0x400 + 1000] = bytes([0x20]) * 1000     # cleared screen, cursor on row 3

def _page_at_the_top(fx, dev, transport, held):
    dev.mem[0x288] = 0xFF           # a 1000-byte screen read from $FF00 would cross $FFFF

def _image_not_a_string(fx, dev, transport, held):
    dev.config[IMAGE] = None

def _policy_reserves_scratch(fx, dev, transport, held):
    transport.memory_policy = MemoryPolicy().with_reserved(MemoryRegion.parse("$C000-$C3FF"))

def _policy_reserves_keyboard_buffer(fx, dev, transport, held):
    transport.memory_policy = MemoryPolicy().with_reserved(MemoryRegion.parse("$0277-$0280"))

def _policy_denies_unknown(fx, dev, transport, held):
    transport.memory_policy = MemoryPolicy(unknown=UnknownPolicy.DENY)

def _paused(fx, dev, transport, held):
    dev.ticking = False             # the jiffy clock does not move: paused, or IRQs masked

def _ftp_down(fx, dev, transport, held):
    fx["volumes"] = Ultimate64Error("FTP connect refused (model)")

def _no_volume(fx, dev, transport, held):
    fx["volumes"] = []

def _volume_too_long(fx, dev, transport, held):
    fx["volumes"] = ["AVERYLONGVOLUMENAME"]

def _workdir_is_a_file(fx, dev, transport, held):
    dev.files[WORK] = b"x"

def _mkdir_fails(fx, dev, transport, held):
    fx["mkdir_fails"] = True

def _target_exists(fx, dev, transport, held):
    rfmod._unique_name = lambda: "fixed000"
    dev.dirs.add(WORK)
    dev.files[WORK + "/fixed000.reu"] = b"x"

def _backup_exists(fx, dev, transport, held):
    rfmod._unique_name = lambda: "fixed000"
    dev.dirs.add(WORK)
    dev.files[WORK + "/fixed000.bu"] = b"x"


PREREQ = [
    (_no_lock, "lock"), (_ci_off, "command-interface"), (_reu_off, "reu-enabled"),
    (_offset, "reu-offset"), (_size_differs, "reu-size"),
    (_external, "cartridge-preference"), (_not_at_prompt, "basic-prompt"),
    (_no_ready, "basic-prompt"), (_blank_screen, "basic-prompt"),
    (_page_at_the_top, "basic-prompt"), (_image_not_a_string, "reu-image"),
    (_policy_reserves_scratch, "memory-policy"),
    (_policy_reserves_keyboard_buffer, "memory-policy"),
    (_policy_denies_unknown, "memory-policy"),
    (_paused, "machine-running"),
    (_ftp_down, "ftp"), (_no_volume, "volume"),
    (_volume_too_long, "volume"), (_workdir_is_a_file, "volume"),
    (_mkdir_fails, "volume"), (_target_exists, "file-name"),
    (_backup_exists, "file-name"),
]
IDS = [f.__name__.lstrip("_") for f, _ in PREREQ]
# auto enables a Disabled Command Interface itself (#678); every other row falls back.
PREREQ_AUTO = [(f, slug) for f, slug in PREREQ if f is not _ci_off]
IDS_AUTO = [f.__name__.lstrip("_") for f, _ in PREREQ_AUTO]


@pytest.fixture(autouse=True)
def _restore_unique_name():
    saved = rfmod._unique_name
    yield
    rfmod._unique_name = saved


@pytest.mark.parametrize("breaker,slug", PREREQ_AUTO, ids=IDS_AUTO)
def test_auto_falls_back_to_staging_naming_the_prerequisite(
        sleeps, held, fx, caplog, breaker, slug):
    dev, transport = fx["make"]()
    breaker(fx, dev, transport, held)
    before = _snapshot_of(dev)
    puts, commands = len(dev.config_puts), len(dev.commands)

    out = snap.extract_reu_contents(transport, SIZES["512 KB"])

    assert out == b"STAGING" and len(fx["staging_calls"]) == 1
    assert len(dev.config_puts) == puts and len(dev.commands) == commands
    assert _snapshot_of(dev) == before                    # nothing written
    assert slug in _reasons(caplog) and "staging" in _reasons(caplog)


@pytest.mark.parametrize("breaker,slug", PREREQ, ids=IDS)
def test_explicit_file_raises_instead_of_falling_back(
        sleeps, held, fx, breaker, slug):
    dev, transport = fx["make"]()
    breaker(fx, dev, transport, held)
    before = _snapshot_of(dev)
    with pytest.raises(REUFileUnavailableError) as info:
        snap.extract_reu_contents(transport, SIZES["512 KB"], method="file")
    assert info.value.prerequisite == slug
    assert fx["staging_calls"] == [] and dev.commands == []
    assert dev.config_puts == [] and _snapshot_of(dev) == before


# --------------------------------------------------------------------------- #
# Cleanup and restore                                                         #
# --------------------------------------------------------------------------- #

def test_a_workdir_that_was_there_is_kept_and_its_other_files_untouched(sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.dirs.add(WORK)
    dev.files[WORK + "/other.dat"] = b"mine"
    snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert WORK in dev.dirs and dev.files == {WORK + "/other.dat": b"mine"}
    assert fx["rmdirs"] == []


def test_a_workdir_this_call_made_is_removed_again(sleeps, held, fx):
    dev, transport = fx["make"]()
    snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert fx["mkdirs"] == ["/USB1/c64h-reu"] and fx["rmdirs"] == ["/USB1/c64h-reu"]
    assert WORK not in dev.dirs


def test_a_failing_save_leaves_no_file_no_directory_and_the_config_as_found(
        sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.save_limit = 1000                                  # a write that stops short
    before = _snapshot_of(dev)
    with pytest.raises(Exception, match="1000"):
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert _snapshot_of(dev) == before
    assert fx["staging_calls"] == []                       # no silent fallback after the command


def _starts_a_save_then(fx, rf, monkeypatch, exc):
    """A uci_reu_save that has the firmware create the target file (the save
    is under way) and then fails with *exc*."""
    dev, transport = fx["make"]()

    def save(t, *, timeout, turbo_safe=False):
        dev.files[dev.config[IMAGE].casefold()] = b"partial"
        raise exc

    monkeypatch.setattr(rf, "uci_reu_save", save)
    return dev, transport


NO_ANSWER = [
    pytest.param(lambda: HarnessTimeout("no answer"), HarnessTimeout, id="timeout"),
    pytest.param(lambda: KeyboardInterrupt(), KeyboardInterrupt, id="interrupt"),
    pytest.param(lambda: SystemExit(2), SystemExit, id="system-exit"),
    pytest.param(lambda: Ultimate64Error("REST 500 (model)"), Ultimate64Error,
                 id="rest-error"),
]


@pytest.mark.parametrize("make_exc,kind", NO_ANSWER)
def test_a_save_that_did_not_answer_leaves_file_and_directory_and_restores_the_config(
        sleeps, held, fx, rf, monkeypatch, caplog, make_exc, kind):
    dev, transport = _starts_a_save_then(fx, rf, monkeypatch, make_exc())
    entry = dict(dev.config)
    with pytest.raises(kind) as info:
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    left = [p for p in dev.files]
    assert len(left) == 1 and left[0].startswith(WORK + "/")      # the firmware's file
    assert WORK in dev.dirs and fx["rmdirs"] == []
    assert dev.config == entry                                    # config put back
    assert left[0].split("/")[-1].removesuffix(".reu") in _reasons(caplog)  # path told
    if hasattr(info.value, "__notes__"):
        assert any("left on" in n for n in info.value.__notes__)


def test_a_failure_the_firmware_reported_is_a_finished_save_and_is_cleaned_up(
        sleeps, held, fx, rf, monkeypatch):
    dev, transport = _starts_a_save_then(
        fx, rf, monkeypatch,
        UCIReuError(0x09, "85,REU FILE CANNOT BE OPENED", 85, -1, ""))
    entry = dict(dev.config)
    with pytest.raises(UCIReuError):
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.files == {} and WORK not in dev.dirs and dev.config == entry


def test_an_interrupt_before_the_command_started_leaves_nothing(
        sleeps, held, fx, monkeypatch):
    dev, transport = fx["make"]()
    entry = dict(dev.config)
    dev.fail_put_number = 1                 # the config PUT that points at the file
    with pytest.raises(Ultimate64Error):
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.commands == [] and WORK not in dev.dirs and dev.config == entry


def test_each_call_uses_its_own_file_name(sleeps, held, fx):
    dev, transport = fx["make"]()
    snap.extract_reu_contents(transport, SIZES["512 KB"])
    snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert len(set(dev.image_at_command)) == 2
    assert all(p.startswith(WORK.replace("usb1", "USB1") + "/") and len(p) <= 31
               for p in dev.image_at_command)


# --------------------------------------------------------------------------- #
# Timeouts                                                                    #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("size,worst", sorted(WORST_UCI.items()))
def test_the_default_timeout_is_at_least_twice_the_worst_measured_command(size, worst):
    assert reu_file_timeout(size) >= 2 * worst


def test_the_default_timeout_keeps_small_sizes_and_grows_with_large_ones():
    assert reu_file_timeout(128 * 1024) == 120.0
    assert reu_file_timeout(1 << 20) == 120.0
    assert reu_file_timeout(16 << 20) > reu_file_timeout(8 << 20) > 120.0


class _Stop(Exception):
    pass


def test_the_helpers_default_to_the_scaled_timeout_and_an_explicit_one_wins(
        sleeps, held, rf, monkeypatch):
    seen = []

    def spy(transport, *, timeout, turbo_safe=False):
        seen.append(timeout)
        raise _Stop

    monkeypatch.setattr(rf, "uci_reu_save", spy)
    dev, transport = _rig(rf)
    dev.config["REU Size"] = "16 MB"          # the size alone decides the default
    for kw in ({}, {"timeout": 33.0}):
        with pytest.raises(_Stop):
            reu_save_to_file(transport, DIR + "/a.reu", **kw)
    assert seen == [reu_file_timeout(16 << 20), 33.0] and seen[0] > 200


def test_the_load_helper_scales_its_default_the_same_way(sleeps, held, rf, monkeypatch):
    seen = []

    def spy(transport, *, timeout, turbo_safe=False):
        seen.append(timeout)
        raise _Stop

    monkeypatch.setattr(rf, "uci_reu_load", spy)
    dev, transport = _rig(rf)
    dev.config["REU Size"] = "16 MB"
    with pytest.raises(_Stop):
        reu_load_from_file(transport, DIR + "/a.reu", _pattern(1000))
    assert seen == [reu_file_timeout(16 << 20)]


# --------------------------------------------------------------------------- #
# Capture and the REC line                                                    #
# --------------------------------------------------------------------------- #

def test_extract_snapshot_passes_the_method_through(monkeypatch):
    seen = {}

    class T:
        def read_memory(self, a, n):
            return bytes(n)

    monkeypatch.setattr(snap, "extract_reu_contents",
                        lambda t, n, **kw: seen.update(kw) or b"x" * n)
    snap.extract_snapshot(T(), include_reu=True, reu_size_bytes=16, reu_method="file")
    assert seen["method"] == "file"


class _Rec:
    def __init__(self):
        self.writes = []

    def write_memory(self, addr, data, override=None):
        self.writes.append((addr, bytes(data)))


@pytest.mark.parametrize("offset,length", [
    (0x7FF00, 0x200), (0x80000 - 1, 2), (0xFFF00, 0x200), (0x7C000, 0x10000),
])
def test_a_rec_transfer_across_a_512kb_line_is_refused(offset, length):
    t = _Rec()
    with pytest.raises(ValueError, match="512 KB"):
        snap._rec_transfer(t, reu_offset=offset, length=length,
                           command=snap._REC_CMD_REU_TO_C64)
    assert t.writes == []


@pytest.mark.parametrize("offset,length", [
    (0x7FE00, 0x200), (0x80000, 0x8000), (0, 0x8000), (0x78000, 0x8000),
])
def test_a_rec_transfer_that_stays_inside_a_512kb_block_is_programmed(offset, length):
    t = _Rec()
    snap._rec_transfer(t, reu_offset=offset, length=length,
                       command=snap._REC_CMD_REU_TO_C64)
    assert len(t.writes) == 2


# --------------------------------------------------------------------------- #
# Survivors of the first review                                               #
# --------------------------------------------------------------------------- #

def test_extract_reu_contents_forwards_file_timeout_to_the_command(
        sleeps, held, fx, rf, monkeypatch):
    seen = []

    def spy(transport, *, timeout, turbo_safe=False):
        seen.append(timeout)
        raise _Stop

    monkeypatch.setattr(rf, "uci_reu_save", spy)
    dev, transport = fx["make"]()
    with pytest.raises(_Stop):
        snap.extract_reu_contents(transport, SIZES["512 KB"], file_timeout=77.0)
    assert seen == [77.0]


def test_a_volume_that_cannot_make_the_directory_is_skipped_for_the_next(
        sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.dirs.add("/bad")
    fx["volumes"] = ["BAD", "USB1"]
    fx["mkdir_fail_paths"].add("/BAD/c64h-reu")
    out = snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert out == bytes(dev.reu) and fx["staging_calls"] == []
    assert dev.image_at_command[0].startswith("/USB1/")
    assert "/bad/c64h-reu" not in dev.dirs


def test_the_checks_leave_a_paused_machine_paused_and_say_so(
        sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.ticking = False
    before = len(dev.calls)
    out = snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert out == b"STAGING"
    new = [c for c in dev.calls[before:]]
    assert all(not path.startswith("/v1/machine:resume") for _, path in new)
    assert dev.commands == []


def test_a_warn_policy_does_not_warn_from_the_check(sleeps, held, fx):
    dev, transport = fx["make"]()
    transport.memory_policy = MemoryPolicy(unknown=UnknownPolicy.WARN)
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        from c64_test_harness.uci_reu_file import _policy_problem
        assert _policy_problem(transport) is None
    assert seen == []


@pytest.mark.parametrize("length", [0, -1, 65537, 1 << 17])
def test_a_rec_transfer_length_outside_1_to_65536_is_refused(length):
    t = _Rec()
    with pytest.raises(ValueError, match="65536"):
        snap._rec_transfer(t, reu_offset=0x78000, length=length,
                           command=snap._REC_CMD_REU_TO_C64)
    assert t.writes == []


def test_a_rec_transfer_writes_the_same_bytes_for_a_legal_length():
    t = _Rec()
    snap._rec_transfer(t, reu_offset=0x12345, length=0x8000,
                       command=snap._REC_CMD_REU_TO_C64)
    (a1, regs), (a2, cmd) = t.writes
    assert regs == bytes([0x00, 0x08, 0x45, 0x23, 0x01, 0x00, 0x80, 0x00, 0x00])
    assert cmd == bytes([snap._REC_CMD_REU_TO_C64])


def test_the_longest_rec_transfer_is_programmed_as_a_zero_length_register():
    t = _Rec()
    snap._rec_transfer(t, reu_offset=0, length=65536, command=snap._REC_CMD_REU_TO_C64)
    assert t.writes[0][1][5:7] == b"\x00\x00"


@pytest.mark.parametrize("line_hi", [0x00, 0xFF, 0x0A, 0x7F],
                         ids=["after-reset", "direct-mode", "after-line-2560",
                              "after-line-32512"])
def test_the_basic_line_flag_of_an_idle_prompt_does_not_stop_the_file_path(
        sleeps, held, fx, line_hi):
    dev, transport = fx["make"]()
    dev.mem[0x3A] = line_hi
    out = snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert out == bytes(dev.reu) and fx["staging_calls"] == []


# --------------------------------------------------------------------------- #
# The size threshold of ``auto`` (measured: staging is faster below 512 KB)    #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("label", ["128 KB", "256 KB"])
def test_auto_below_512kb_stages_and_touches_nothing_on_the_device(
        sleeps, held, fx, caplog, label):
    dev, transport = fx["make"](size=label)
    out = snap.extract_reu_contents(transport, SIZES[label])
    assert out == b"STAGING" and len(fx["staging_calls"]) == 1
    assert dev.calls == [] and dev.commands == [] and dev.config_puts == []
    assert fx["mkdirs"] == [] and fx["rmdirs"] == []
    assert "reu-size-below-threshold" in _reasons(caplog)


@pytest.mark.parametrize("label", ["512 KB", "16 MB"])
def test_auto_from_512kb_up_takes_the_file_path(sleeps, held, fx, caplog, label):
    dev, transport = fx["make"](size=label)
    out = snap.extract_reu_contents(transport, SIZES[label])
    assert out == bytes(dev.reu) and fx["staging_calls"] == []
    assert len(dev.commands) == 1 and "file path used" in _reasons(caplog)


@pytest.mark.parametrize("label", ["128 KB", "256 KB"])
def test_explicit_file_ignores_the_threshold(sleeps, held, fx, label):
    dev, transport = fx["make"](size=label)
    out = snap.extract_reu_contents(transport, SIZES[label], method="file")
    assert out == bytes(dev.reu) and fx["staging_calls"] == []
    assert len(dev.commands) == 1


# --------------------------------------------------------------------------- #
# Each of the routine's six write spans, refused alone by the memory policy   #
# --------------------------------------------------------------------------- #

POLICY_SPANS = [
    pytest.param("$C000-$C000", id="routine-code-first-byte"),
    pytest.param(f"${0xC000 + len(build_reu_save()) - 1:04X}-"
                 f"${0xC000 + len(build_reu_save()) - 1:04X}",
                 id="routine-code-last-byte"),
    pytest.param("$C3FE-$C3FE", id="sentinel"),
    pytest.param("$C3FF-$C3FF", id="error-flag"),
    pytest.param("$DF1C-$DF1C", id="uci-register"),
    pytest.param("$0280-$0280", id="keyboard-buffer-last-byte"),
    pytest.param("$00C6-$00C6", id="keyboard-count"),
]


@pytest.mark.parametrize("region", POLICY_SPANS)
def test_a_policy_refusing_any_one_write_span_makes_auto_stage_and_file_raise(
        sleeps, held, fx, caplog, region):
    dev, transport = fx["make"]()
    transport.memory_policy = MemoryPolicy().with_reserved(MemoryRegion.parse(region))
    out = snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert out == b"STAGING" and dev.commands == [] and dev.config_puts == []
    assert "memory-policy" in _reasons(caplog)
    with pytest.raises(REUFileUnavailableError) as info:
        snap.extract_reu_contents(transport, SIZES["512 KB"], method="file")
    assert info.value.prerequisite == "memory-policy" and dev.commands == []


# --------------------------------------------------------------------------- #
# Leftovers of an earlier interrupted save                                    #
# --------------------------------------------------------------------------- #

def test_reu_files_an_earlier_save_left_in_the_workdir_are_named_and_kept(
        sleeps, held, fx, caplog):
    dev, transport = fx["make"]()
    dev.dirs.add(WORK)
    names = ["aaaa0001.reu", "aaaa0002.reu", "aaaa0003.reu", "aaaa0004.reu"]
    for n in names:
        dev.files[WORK + "/" + n] = b"partial"
    dev.files[WORK + "/notes.txt"] = b"mine"
    out = snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert out == bytes(dev.reu)
    warned = [r.getMessage() for r in caplog.records
              if r.levelno == logging.WARNING and "already holds" in r.getMessage()]
    assert len(warned) == 1
    assert "4 *.reu" in warned[0] and "aaaa0001.reu" in warned[0]
    assert "aaaa0004.reu" not in warned[0] and "1 more" in warned[0]
    assert "notes.txt" not in warned[0]
    assert all(WORK + "/" + n in dev.files for n in names)       # kept
    assert dev.files[WORK + "/notes.txt"] == b"mine"


def test_a_workdir_with_no_leftover_reu_files_says_nothing(sleeps, held, fx, caplog):
    dev, transport = fx["make"]()
    dev.dirs.add(WORK)
    dev.files[WORK + "/notes.txt"] = b"mine"
    snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert "already holds" not in _reasons(caplog)


# --------------------------------------------------------------------------- #
# #678: auto enables a Disabled Command Interface for the save and puts it back #
# --------------------------------------------------------------------------- #

CI = "Command Interface"


def _ci_watch(rf, monkeypatch, dev):
    """Record the Command Interface value the firmware sees when the SAVE_REU
    routine is started."""
    seen = []
    real = rf.uci_reu_save

    def save(t, **kw):
        seen.append(dev.config[CI])
        return real(t, **kw)

    monkeypatch.setattr(rf, "uci_reu_save", save)
    return seen


def test_auto_enables_a_disabled_command_interface_for_the_save_and_puts_it_back(
        sleeps, held, fx, rf, monkeypatch):
    dev, transport = fx["make"]()
    dev.config[CI] = "Disabled"
    seen = _ci_watch(rf, monkeypatch, dev)
    before = _snapshot_of(dev)

    out = snap.extract_reu_contents(transport, SIZES["512 KB"])

    assert out == bytes(dev.reu) and fx["staging_calls"] == []
    assert seen == ["Enabled"]                       # on when the routine ran
    assert dev.config[CI] == "Disabled" and _snapshot_of(dev) == before
    ci_puts = [v for k, v in dev.config_puts if k == CI]
    assert ci_puts == ["Enabled", "Disabled"]        # one on, one back


def test_an_enabled_command_interface_is_not_written(sleeps, held, fx):
    dev, transport = fx["make"]()
    snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert [k for k, _ in dev.config_puts if k == CI] == []


ENV = "C64TEST_REU_EXTRACT_STAGING"


@pytest.mark.parametrize("ci", ["Disabled", "Enabled"])
def test_the_opt_out_makes_auto_stage_and_change_no_config_whatever_the_device_state(
        sleeps, held, fx, monkeypatch, caplog, ci):
    monkeypatch.setenv(ENV, "1")
    dev, transport = fx["make"]()
    dev.config[CI] = ci
    before = _snapshot_of(dev)
    out = snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert out == b"STAGING" and len(fx["staging_calls"]) == 1
    assert dev.config_puts == [] and dev.commands == [] and dev.files == {}
    assert _snapshot_of(dev) == before and dev.config[CI] == ci
    assert ENV in _reasons(caplog)


def test_the_opt_out_is_read_at_each_call(sleeps, held, fx, monkeypatch):
    dev, transport = fx["make"]()
    dev.config[CI] = "Disabled"
    monkeypatch.setenv(ENV, "1")
    assert snap.extract_reu_contents(transport, SIZES["512 KB"]) == b"STAGING"
    monkeypatch.delenv(ENV)
    assert snap.extract_reu_contents(transport, SIZES["512 KB"]) == bytes(dev.reu)
    monkeypatch.setenv(ENV, "0")
    assert snap.extract_reu_contents(transport, SIZES["512 KB"]) == bytes(dev.reu)


def test_the_opt_out_does_not_touch_an_explicit_file_request(sleeps, held, fx, monkeypatch):
    monkeypatch.setenv(ENV, "1")
    dev, transport = fx["make"]()
    out = snap.extract_reu_contents(transport, SIZES["512 KB"], method="file")
    assert out == bytes(dev.reu) and fx["staging_calls"] == []


def test_explicit_file_never_enables_the_command_interface(sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.config[CI] = "Disabled"
    with pytest.raises(REUFileUnavailableError) as info:
        snap.extract_reu_contents(transport, SIZES["512 KB"], method="file")
    assert info.value.prerequisite == "command-interface"
    assert dev.config_puts == [] and dev.config[CI] == "Disabled"


def test_a_command_interface_that_reads_neither_value_is_not_overwritten(
        sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.config[CI] = "Garbage"
    assert snap.extract_reu_contents(transport, SIZES["512 KB"]) == b"STAGING"
    assert dev.config_puts == [] and dev.config[CI] == "Garbage"


def test_an_ordinary_fallback_after_the_checks_never_enables_it(sleeps, held, fx):
    """A prerequisite that fails keeps auto from writing anything, the
    Command Interface included: the enable comes after every check."""
    dev, transport = fx["make"]()
    dev.config[CI] = "Disabled"
    dev.config["Cartridge Preference"] = "External"
    assert snap.extract_reu_contents(transport, SIZES["512 KB"]) == b"STAGING"
    assert dev.config_puts == [] and dev.config[CI] == "Disabled"


def test_a_failure_after_the_enable_raises_and_the_item_is_put_back(
        sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.config[CI] = "Disabled"
    dev.save_limit = 1000
    with pytest.raises(Exception, match="1000"):
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.config[CI] == "Disabled" and fx["staging_calls"] == []   # no fallback


@pytest.mark.parametrize("make_exc,kind", NO_ANSWER)
def test_a_save_that_did_not_answer_still_puts_the_command_interface_back(
        sleeps, held, fx, rf, monkeypatch, make_exc, kind):
    dev, transport = _starts_a_save_then(fx, rf, monkeypatch, make_exc())
    dev.config[CI] = "Disabled"
    with pytest.raises(kind):
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.config[CI] == "Disabled"


def test_a_failed_put_back_raises_when_the_save_succeeded(sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.config[CI] = "Disabled"
    dev.fail_put_number = 4          # PUTs: CI on, image, image back, CI back
    with pytest.raises(rfmod.Ultimate64ReuFileError, match="Command Interface"):
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.config[CI] == "Enabled"               # the failure is loud, not hidden
    assert fx["staging_calls"] == [] and dev.files == {}   # the save itself was cleaned up


def test_a_failed_enable_runs_no_command(sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.config[CI] = "Disabled"
    dev.fail_put_number = 1
    with pytest.raises(Ultimate64Error):
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.commands == [] and dev.config[CI] == "Disabled" and dev.files == {}


def test_a_put_back_the_firmware_did_not_keep_is_caught_by_the_read_back(
        sleeps, held, fx):
    """The restore is verified: a PUT that answers 200 and stores nothing
    (so the item still reads Enabled) fails the call."""
    dev, transport = fx["make"]()
    dev.config[CI] = "Disabled"
    cls = type(dev)

    class Stuck(cls):
        def __call__(self, method, path, **kw):
            q = kw.get("query") or {}
            if (method == "PUT" and "Command%20Interface" in path
                    and q.get("value") == "Disabled"):
                self.config_puts.append((CI, "Disabled"))
                return 200, b'{"errors": []}'
            return super().__call__(method, path, **kw)

    dev.__class__ = Stuck
    with pytest.raises(rfmod.Ultimate64ReuFileError, match="Command Interface"):
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.config[CI] == "Enabled"


def test_a_put_back_the_firmware_did_not_keep_after_a_failed_save_is_noted(
        sleeps, held, fx, rf, monkeypatch):
    """The failure path's restore is verified too: the save raises, the
    put-back PUT answers 200 and stores nothing, the original exception
    propagates and carries the note about the item left Enabled."""
    dev, transport = _starts_a_save_then(
        fx, rf, monkeypatch, HarnessTimeout("no answer"))
    dev.config[CI] = "Disabled"

    class Stuck(type(dev)):
        def __call__(self, method, path, **kw):
            q = kw.get("query") or {}
            if (method == "PUT" and "Command%20Interface" in path
                    and q.get("value") == "Disabled"):
                self.config_puts.append((CI, "Disabled"))
                return 200, b'{"errors": []}'
            return super().__call__(method, path, **kw)

    dev.__class__ = Stuck
    with pytest.raises(HarnessTimeout) as info:
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.config[CI] == "Enabled"
    assert any("NOT put back" in n for n in getattr(info.value, "__notes__", []))


def test_a_failed_put_back_does_not_mask_the_saves_own_exception(
        sleeps, held, fx, rf, monkeypatch):
    """The save raises AND the put-back fails: the save's exception type
    propagates and carries the note about the item left Enabled."""
    dev, transport = _starts_a_save_then(
        fx, rf, monkeypatch, HarnessTimeout("no answer"))
    dev.config[CI] = "Disabled"

    class NoPutBack(type(dev)):
        def __call__(self, method, path, **kw):
            q = kw.get("query") or {}
            if (method == "PUT" and "Command%20Interface" in path
                    and q.get("value") == "Disabled"):
                raise Ultimate64Error("HTTP 500 (model): put-back refused")
            return super().__call__(method, path, **kw)

    dev.__class__ = NoPutBack
    with pytest.raises(HarnessTimeout) as info:
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.config[CI] == "Enabled"
    assert any("NOT put back" in n for n in getattr(info.value, "__notes__", []))


def test_an_enable_that_was_stored_but_not_read_back_is_put_back_and_runs_no_command(
        sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.config[CI] = "Disabled"

    class LostReadBack(type(dev)):
        armed = False

        def __call__(self, method, path, **kw):
            q = kw.get("query") or {}
            if method == "PUT" and "Command%20Interface" in path \
                    and q.get("value") == "Enabled":
                self.armed = True
            elif method == "GET" and self.armed and "Command%20Interface" in path:
                self.armed = False                     # fail the read-back once
                raise Ultimate64Error("HTTP 500 (model): read-back lost")
            return super().__call__(method, path, **kw)

    dev.__class__ = LostReadBack
    with pytest.raises(Ultimate64Error, match="read-back lost"):
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.commands == [] and dev.config[CI] == "Disabled"
    assert [v for k, v in dev.config_puts if k == CI] == ["Enabled", "Disabled"]


def test_an_enable_the_firmware_did_not_keep_raises_before_any_command(
        sleeps, held, fx):
    dev, transport = fx["make"]()
    dev.config[CI] = "Disabled"

    class Ignores(type(dev)):
        def __call__(self, method, path, **kw):
            q = kw.get("query") or {}
            if method == "PUT" and "Command%20Interface" in path \
                    and q.get("value") == "Enabled":
                self.config_puts.append((CI, "Enabled"))
                return 200, b'{"errors": []}'          # answers, stores nothing
            return super().__call__(method, path, **kw)

    dev.__class__ = Ignores
    with pytest.raises(Exception):
        snap.extract_reu_contents(transport, SIZES["512 KB"])
    assert dev.commands == [] and dev.config[CI] == "Disabled"
