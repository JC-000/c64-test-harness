"""Tests for the Ultimate persistent-storage helpers (FTP put/delete).

Functional: the helpers run against a fake FTP server that behaves like
the firmware's ``ftpd.cc`` (SIZE answers 550 for a missing path, MKD 550
for an existing one). Safety: the ``DeviceLock`` gate and the ``/Temp`` /
``/Flash`` refusals are checked before any connection is made.
"""

from __future__ import annotations

import ftplib
import hashlib
import io
from unittest.mock import patch

import pytest

from c64_test_harness.backends import ultimate64_storage as st
from c64_test_harness.backends.ultimate64_client import Ultimate64Error

from lock_shell_fake import FORGED_IDS, FORGED_KW, fake_lock_shell, forge


class _FakeFTPServer:
    """Filesystem state shared by every fake connection in one test."""

    def __init__(self, dirs=("/", "/SD", "/USB1", "/Temp", "/Flash")):
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = set(dirs)
        self.connects = 0
        self.connect_error: Exception | None = None
        self.corrupt_reads = False
        self.log: list[str] = []
        #: listed at the root but CWD fails (an empty media slot)
        self.empty_slots: set[str] = set()
        #: MLST of a missing path: 501 at 1.1.0, 550 at the 3.15 dev build (ftpd.cc)
        self.mlst_missing = "501 Syntax error in parameters or arguments."
        #: RNFR/RNTO answers success but leaves the file where it was
        self.rename_noop = False


_MOUNTABLE = (".d64", ".d71", ".d81", ".dnp", ".t64", ".iso", ".fat")


class _FakeFTP:
    server: _FakeFTPServer

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def connect(self, host, port, timeout=10.0):
        self.server.connects += 1
        if self.server.connect_error is not None:
            raise self.server.connect_error
        self.server.log.append(f"connect {host}:{port}")

    def login(self, user, password):
        self.server.log.append("login")

    def cwd(self, path):
        self.server.log.append(f"CWD {path}")
        # ftpd.cc vfs_chdir opens a mountable image (find_mount_point), so
        # CWD into a .d64 succeeds on the firmware (U64E 3.15 dev build, 2026-10-08).
        if path in self.server.dirs or (
            path in self.server.files and path.lower().endswith(_MOUNTABLE)
        ):
            return "250 OK"
        raise ftplib.error_perm("550 Requested action not taken.")

    def sendcmd(self, cmd):
        self.server.log.append(cmd)
        verb, _, arg = cmd.partition(" ")
        if verb == "MLST":
            # ftpd.cc cmd_mlst: vfs_stat without mounting; 501 when missing.
            # vfs_stat enters a mountable image on the way to a deeper path
            # (find_pathentry -> find_mount_point): record that it happened.
            for f in self.server.files:
                if arg.startswith(f + "/"):
                    self.server.log.append(f"MOUNTED {f}")
            if arg in self.server.dirs:
                kind = "dir"
            elif arg in self.server.files:
                kind = "file"
            else:
                raise ftplib.error_perm(self.server.mlst_missing)
            name = arg.rsplit("/", 1)[-1]
            return f"250- Listing {name}\r\ntype={kind};modify=19800101000000; {name}\r\n250 End"
        raise AssertionError(f"unexpected sendcmd {cmd!r}")

    def quit(self):
        return "221 Bye"

    def close(self):
        return None

    def nlst(self, path="/"):
        self.server.log.append(f"NLST {path}")
        assert path == "/"
        listed = {d[1:] for d in self.server.dirs if d.count("/") == 1 and d != "/"}
        return sorted(listed | self.server.empty_slots)

    def voidcmd(self, cmd):
        self.server.log.append(cmd)
        return "200 OK"

    def size(self, path):
        self.server.log.append(f"SIZE {path}")
        if path in self.server.files:
            return len(self.server.files[path])
        if path in self.server.dirs:
            return 0
        raise ftplib.error_perm("550 Requested action not taken.")

    def mkd(self, path):
        self.server.log.append(f"MKD {path}")
        parent = path.rsplit("/", 1)[0] or "/"
        if path in self.server.dirs or parent not in self.server.dirs:
            # ftpd.cc cmd_mkd answers 553 (1.1.0 and the 3.15 dev build)
            raise ftplib.error_perm("553 Requested action not taken.")
        self.server.dirs.add(path)
        return path

    def storbinary(self, cmd, fp, blocksize=8192):
        path = cmd.split(" ", 1)[1]
        self.server.log.append(f"STOR {path}")
        parent = path.rsplit("/", 1)[0] or "/"
        if parent not in self.server.dirs:
            raise ftplib.error_perm("550 Requested action not taken.")
        self.server.files[path] = fp.read()
        return "226 Transfer complete"

    def retrbinary(self, cmd, callback, blocksize=8192):
        path = cmd.split(" ", 1)[1]
        self.server.log.append(f"RETR {path}")
        if path not in self.server.files:
            raise ftplib.error_perm("550 Requested action not taken.")
        data = self.server.files[path]
        if self.server.corrupt_reads:
            data = data[:-1] + bytes([data[-1] ^ 0xFF])
        callback(data)
        return "226 Transfer complete"

    def mlsd(self, path="", facts=()):
        self.server.log.append(f"MLSD {path}")
        if path not in self.server.dirs:
            raise ftplib.error_temp("451 Requested action aborted")
        prefix = path.rstrip("/") + "/"
        # FileManager::get_directory skips names starting with '.' (and
        # AM_HID entries) at 1.1.0 and the 3.15 dev build, so MLSD never shows them.
        for d in sorted(self.server.dirs):
            name = d[len(prefix):]
            if d.startswith(prefix) and "/" not in name and d != path and not name.startswith("."):
                yield name, {"type": "dir", "size": "0"}
        for f, data in sorted(self.server.files.items()):
            name = f[len(prefix):]
            if f.startswith(prefix) and "/" not in name and not name.startswith("."):
                yield name, {"type": "file", "size": str(len(data))}

    def rmd(self, path):
        self.server.log.append(f"RMD {path}")
        prefix = path + "/"
        if path not in self.server.dirs or any(
            x.startswith(prefix) for x in list(self.server.dirs) + list(self.server.files)
        ):
            raise ftplib.error_perm("550 Requested action not taken.")
        self.server.dirs.discard(path)
        return "250 OK"

    def rename(self, src, dst):
        self.server.log.append(f"RNFR {src}")
        self.server.log.append(f"RNTO {dst}")
        if src not in self.server.files:
            raise ftplib.error_perm("550 Requested action not taken.")
        if not self.server.rename_noop:
            self.server.files[dst] = self.server.files.pop(src)
        return "250 OK"

    def delete(self, path):
        self.server.log.append(f"DELE {path}")
        if path not in self.server.files:
            raise ftplib.error_perm("550 Requested action not taken.")
        del self.server.files[path]
        return "250 OK"


@pytest.fixture
def server():
    srv = _FakeFTPServer()
    fake = type("_BoundFakeFTP", (_FakeFTP,), {"server": srv})
    with patch.object(st, "FTP", fake), patch.object(st, "lock_held_for", lambda host: True):
        yield srv


DATA = bytes(range(256)) * 3521  # 901,376 B, ADF-sized


def test_put_creates_parents_writes_and_verifies(server):
    result = st.storage_put_file("dev", "/SD/amiga64/wb.adf", DATA)
    assert server.files["/SD/amiga64/wb.adf"] == DATA
    assert "/SD/amiga64" in server.dirs
    assert "TYPE I" in server.log
    assert result.path == "/SD/amiga64/wb.adf"
    assert result.size == len(DATA)
    assert result.sha256 == hashlib.sha256(DATA).hexdigest()
    assert result.verified is True
    assert result.replaced is False
    assert "RETR /SD/amiga64/wb.adf" in server.log


def test_put_accepts_a_local_path(server, tmp_path):
    src = tmp_path / "wb.adf"
    src.write_bytes(DATA)
    st.storage_put_file("dev", "/USB1/amiga64/wb.adf", src)
    assert server.files["/USB1/amiga64/wb.adf"] == DATA


def test_put_refuses_to_overwrite_by_default(server):
    server.dirs.add("/SD/amiga64")
    server.files["/SD/amiga64/wb.adf"] = b"old"
    with pytest.raises(FileExistsError):
        st.storage_put_file("dev", "/SD/amiga64/wb.adf", DATA)
    assert server.files["/SD/amiga64/wb.adf"] == b"old"
    assert not any(e.startswith("STOR") for e in server.log)


def test_put_overwrite_replaces(server):
    server.dirs.add("/SD/amiga64")
    server.files["/SD/amiga64/wb.adf"] = b"old"
    result = st.storage_put_file("dev", "/SD/amiga64/wb.adf", DATA, overwrite=True)
    assert server.files["/SD/amiga64/wb.adf"] == DATA
    assert result.replaced is True


def test_put_refuses_a_directory_target(server):
    server.dirs.add("/SD/amiga64")
    with pytest.raises(IsADirectoryError):
        st.storage_put_file("dev", "/SD/amiga64", DATA, overwrite=True)


def test_put_verify_mismatch_raises(server):
    server.corrupt_reads = True
    with pytest.raises(st.Ultimate64StorageError, match="read back"):
        st.storage_put_file("dev", "/SD/x.bin", DATA)


def test_put_verify_false_skips_the_read_back(server):
    server.corrupt_reads = True
    result = st.storage_put_file("dev", "/SD/x.bin", DATA, verify=False)
    assert result.verified is False
    assert not any(e.startswith("RETR") for e in server.log)
    # the size check still runs
    assert "SIZE /SD/x.bin" in server.log


def test_put_size_mismatch_raises_even_without_verify(server):
    real_stor = _FakeFTP.storbinary

    def short_stor(self, cmd, fp, blocksize=8192):
        r = real_stor(self, cmd, fp, blocksize)
        path = cmd.split(" ", 1)[1]
        self.server.files[path] = self.server.files[path][:-10]
        return r

    with patch.object(_FakeFTP, "storbinary", short_stor):
        with pytest.raises(st.Ultimate64StorageError, match="size"):
            st.storage_put_file("dev", "/SD/x.bin", DATA, verify=False)


def test_delete_removes_the_file(server):
    server.files["/SD/x.bin"] = b"x"
    st.storage_delete_file("dev", "/SD/x.bin")
    assert "/SD/x.bin" not in server.files


def test_delete_missing_raises_unless_missing_ok(server):
    with pytest.raises(FileNotFoundError):
        st.storage_delete_file("dev", "/SD/nope.bin")
    assert st.storage_delete_file("dev", "/SD/nope.bin", missing_ok=True) is False


def test_delete_refuses_a_directory(server):
    server.dirs.add("/SD/amiga64")
    with pytest.raises(IsADirectoryError):
        st.storage_delete_file("dev", "/SD/amiga64")
    assert "/SD/amiga64" in server.dirs


# ---------------------------------------------------------------- safety gates
@pytest.mark.parametrize(
    "path",
    [
        "/Temp/x.bin",
        "/temp/x.bin",
        "/TEMP",
        "/Flash/x.bin",
        "/flash/roms/x.rom",
        "/SD/../Temp/x.bin",
        "/SD/./x.bin",
        "SD/x.bin",
        "/SD//x.bin",
        "/SD/x.bin/",
        "/",
        "",
        "/SD/a\nb",
        "/SD",
        # the firmware's Path::cd treats '\\' as a separator and resolves '..'
        "/USB1/..\\Temp\\x",
        "/USB1/a\\..\\..\\Flash\\x",
        "/USB1\\..\\Temp/x",
        "/SD/a\\b",
        # 1.1.0's cmd_mlst sprintfs the name into the format argument of
        # send_msg (fixed upstream in #713, in the 3.15 dev build, not in 1.1.0)
        "/SD/100%s.d64",
        "/SD/a%n",
        "/SD/%",
        # stay clear of 1.1.0's 200-byte MLST buffer (63-char LFN + size)
        "/SD/" + "x" * 61,
    ],
)
def test_write_refused_paths_never_connect(server, path):
    with pytest.raises(ValueError):
        st.storage_put_file("dev", path, b"x")
    with pytest.raises(ValueError):
        st.storage_delete_file("dev", path)
    with pytest.raises(ValueError):
        st.storage_mkdir("dev", path)
    assert server.connects == 0


def test_unlocked_process_is_refused_before_connecting():
    srv = _FakeFTPServer()
    fake = type("_BoundFakeFTP", (_FakeFTP,), {"server": srv})
    with patch.object(st, "FTP", fake), patch.object(st, "lock_held_for", lambda host: False):
        with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
            st.storage_put_file("dev", "/SD/x.bin", b"x")
        with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
            st.storage_delete_file("dev", "/SD/x.bin")
    assert srv.connects == 0


def test_lock_gate_is_keyed_on_the_host():
    seen = []
    srv = _FakeFTPServer()
    fake = type("_BoundFakeFTP", (_FakeFTP,), {"server": srv})

    def held(host):
        seen.append(host)
        return host == "10.0.0.1"

    with patch.object(st, "FTP", fake), patch.object(st, "lock_held_for", held):
        st.storage_put_file("10.0.0.1", "/SD/x.bin", b"x")
        with pytest.raises(st.Ultimate64StorageError):
            st.storage_put_file("10.0.0.2", "/SD/x.bin", b"x")
    assert seen == ["10.0.0.1", "10.0.0.2"]


def test_ftp_refused_is_a_storage_error_naming_the_remedy(server):
    server.connect_error = ConnectionRefusedError(61, "Connection refused")
    with pytest.raises(st.Ultimate64StorageError, match="FTP File Service"):
        st.storage_put_file("dev", "/SD/x.bin", b"x")


def test_storage_error_is_an_ultimate64_error():
    assert issubclass(st.Ultimate64StorageError, Ultimate64Error)


def test_put_rejects_non_bytes_data(server):
    with pytest.raises(TypeError):
        st.storage_put_file("dev", "/SD/x.bin", "text")  # type: ignore[arg-type]


# ---------------------------------------------------------------- volumes, get, mkdir
def test_volumes_lists_the_root(server):
    assert st.storage_volumes("dev") == ["Flash", "SD", "Temp", "USB1"]


def test_missing_volume_is_a_typed_error_listing_what_exists(server):
    server.dirs.discard("/USB1")
    with pytest.raises(st.Ultimate64StorageVolumeError) as ei:
        st.storage_mkdir("dev", "/USB1/trust")
    assert ei.value.available == ["Flash", "SD", "Temp"]
    assert "/SD" in str(ei.value)
    assert not any(e.startswith("MKD") for e in server.log)
    for call in (
        lambda: st.storage_put_file("dev", "/USB1/x.bin", b"x"),
        lambda: st.storage_get_file("dev", "/USB1/x.bin"),
        lambda: st.storage_delete_file("dev", "/USB1/x.bin", missing_ok=True),
    ):
        with pytest.raises(st.Ultimate64StorageVolumeError):
            call()
    assert not any(e.startswith(("STOR", "RETR", "DELE")) for e in server.log)


def test_volume_error_is_a_storage_error():
    assert issubclass(st.Ultimate64StorageVolumeError, st.Ultimate64StorageError)


def test_volume_name_is_matched_case_insensitively_and_device_spelling_used(server):
    result = st.storage_put_file("dev", "/usb1/amiga64/wb.adf", b"abc")
    assert result.path == "/USB1/amiga64/wb.adf"
    assert server.files["/USB1/amiga64/wb.adf"] == b"abc"


def test_get_reads_back_and_may_read_any_volume(server):
    server.files["/Flash/config.cfg"] = b"cfg"
    server.files["/SD/x.bin"] = b"payload"
    assert st.storage_get_file("dev", "/SD/x.bin") == b"payload"
    assert st.storage_get_file("dev", "/Flash/config.cfg") == b"cfg"


def test_get_missing_and_directory(server):
    with pytest.raises(FileNotFoundError):
        st.storage_get_file("dev", "/SD/nope")
    server.dirs.add("/SD/d")
    with pytest.raises(IsADirectoryError):
        st.storage_get_file("dev", "/SD/d")


def test_get_requires_the_lock():
    srv = _FakeFTPServer()
    fake = type("_BoundFakeFTP", (_FakeFTP,), {"server": srv})
    with patch.object(st, "FTP", fake), patch.object(st, "lock_held_for", lambda host: False):
        with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
            st.storage_get_file("dev", "/SD/x.bin")
        with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
            st.storage_volumes("dev")
        with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
            st.storage_mkdir("dev", "/SD/d")
    assert srv.connects == 0


def test_mkdir_creates_parents_and_honours_exist_ok(server):
    assert st.storage_mkdir("dev", "/SD/a/b/c") is True
    assert {"/SD/a", "/SD/a/b", "/SD/a/b/c"} <= server.dirs
    assert st.storage_mkdir("dev", "/SD/a/b/c") is False
    with pytest.raises(FileExistsError):
        st.storage_mkdir("dev", "/SD/a/b/c", exist_ok=False)


def test_mkdir_refuses_when_a_file_is_in_the_way(server):
    server.files["/SD/a"] = b"file"
    with pytest.raises(NotADirectoryError):
        st.storage_mkdir("dev", "/SD/a/b")
    with pytest.raises(NotADirectoryError):
        st.storage_put_file("dev", "/SD/a/b.bin", b"x")
    with pytest.raises(FileExistsError):
        st.storage_mkdir("dev", "/SD/a")
    assert "/SD/a/b" not in server.dirs


def test_transfer_error_becomes_a_storage_error(server):
    def boom(self, cmd, fp, blocksize=8192):
        raise ftplib.error_temp("451 Requested action aborted")

    with patch.object(_FakeFTP, "storbinary", boom):
        with pytest.raises(st.Ultimate64StorageError, match="451"):
            st.storage_put_file("dev", "/SD/x.bin", b"x")


def test_an_empty_media_slot_is_not_a_usable_volume(server):
    """C64U fw 1.1.0, 2026-10-08: /SD listed at the root, but CWD /SD 550, MKD 553."""
    server.dirs.discard("/SD")
    server.empty_slots.add("SD")
    assert st.storage_volumes("dev") == ["Flash", "Temp", "USB1"]
    with pytest.raises(st.Ultimate64StorageVolumeError, match="no medium") as ei:
        st.storage_put_file("dev", "/SD/amiga64/wb.adf", b"x")
    assert ei.value.available == ["Flash", "Temp", "USB1"]
    assert not any(e.startswith(("MKD", "STOR")) for e in server.log)


# ---------------------------------------------------------------- review round 1 (#526)
def test_backslash_is_refused_for_reads_too(server):
    with pytest.raises(ValueError, match="backslash"):
        st.storage_get_file("dev", "/USB1/..\\Flash\\config.cfg")
    assert server.connects == 0


def test_a_mountable_image_is_a_file_not_a_directory(server):
    """CWD into a .d64 succeeds on the firmware; MLST says type=file."""
    image = b"\x00" * 174848
    st.storage_put_file("dev", "/SD/disks/game.d64", image)
    assert st.storage_get_file("dev", "/SD/disks/game.d64") == image
    again = st.storage_put_file("dev", "/SD/disks/game.d64", b"\x01" * 174848, overwrite=True)
    assert again.replaced
    assert st.storage_delete_file("dev", "/SD/disks/game.d64") is True
    assert "/SD/disks/game.d64" not in server.files


def test_a_mountable_image_is_never_used_as_a_parent(server):
    server.dirs.add("/SD/disks")
    server.files["/SD/disks/game.d64"] = b"\x00" * 174848
    for call in (
        lambda: st.storage_put_file("dev", "/SD/disks/game.d64/inner.prg", b"x"),
        lambda: st.storage_mkdir("dev", "/SD/disks/game.d64/sub"),
        lambda: st.storage_get_file("dev", "/SD/disks/game.d64/inner.prg"),
        lambda: st.storage_delete_file("dev", "/SD/disks/game.d64/inner.prg", missing_ok=True),
    ):
        with pytest.raises(NotADirectoryError):
            call()
    assert not any(e.startswith(("STOR", "MKD", "RETR", "DELE")) for e in server.log)
    # classification is top-down: nothing is ever stat'ed through the image,
    # which would mount it (and on 1.1.0 leave a stale mount after a DELE)
    assert not any(e.startswith("MOUNTED") for e in server.log), server.log


def test_a_failed_new_upload_is_removed_so_a_retry_succeeds(server):
    real = _FakeFTP.storbinary

    def partial(self, cmd, fp, blocksize=8192):
        path = cmd.split(" ", 1)[1]
        self.server.log.append(f"STOR {path}")
        self.server.files[path] = fp.read()[:1024]
        raise TimeoutError("timed out")

    with patch.object(_FakeFTP, "storbinary", partial):
        with pytest.raises(st.Ultimate64StorageError, match="removed"):
            st.storage_put_file("dev", "/SD/wb.adf", DATA)
    assert "/SD/wb.adf" not in server.files
    with patch.object(_FakeFTP, "storbinary", real):
        assert st.storage_put_file("dev", "/SD/wb.adf", DATA).verified


def test_a_failed_new_upload_with_a_bad_read_back_is_removed(server):
    server.corrupt_reads = True
    with pytest.raises(st.Ultimate64StorageError, match="removed"):
        st.storage_put_file("dev", "/SD/x.bin", DATA)
    assert "/SD/x.bin" not in server.files


def test_a_failed_overwrite_says_the_old_file_is_gone(server):
    server.files["/SD/x.bin"] = b"old"

    def partial(self, cmd, fp, blocksize=8192):
        path = cmd.split(" ", 1)[1]
        self.server.files[path] = fp.read()[:10]
        raise TimeoutError("timed out")

    with patch.object(_FakeFTP, "storbinary", partial):
        with pytest.raises(st.Ultimate64StorageError, match="overwrite=True"):
            st.storage_put_file("dev", "/SD/x.bin", DATA, overwrite=True)


def test_an_empty_payload_is_refused_before_connecting(server):
    """The 3.15 dev build creates nothing for a zero-byte STOR (measured on the U64E)."""
    with pytest.raises(ValueError, match="empty"):
        st.storage_put_file("dev", "/SD/x.bin", b"")
    assert server.connects == 0


def test_a_non_550_size_error_is_not_read_as_missing(server):
    def size(self, path):
        raise ftplib.error_perm("530 Not logged in.")

    with patch.object(_FakeFTP, "size", size):
        with pytest.raises(st.Ultimate64StorageError, match="530"):
            st.storage_put_file("dev", "/SD/x.bin", b"x")


def test_a_non_501_mlst_error_is_not_read_as_missing(server):
    real = _FakeFTP.sendcmd

    def sendcmd(self, cmd):
        if cmd.startswith("MLST"):
            raise ftplib.error_perm("530 Not logged in.")
        return real(self, cmd)

    server.files["/SD/x.bin"] = b"x"
    with patch.object(_FakeFTP, "sendcmd", sendcmd):
        for call in (
            lambda: st.storage_put_file("dev", "/SD/y.bin", b"x"),
            lambda: st.storage_delete_file("dev", "/SD/x.bin", missing_ok=True),
            lambda: st.storage_get_file("dev", "/SD/x.bin"),
            lambda: st.storage_mkdir("dev", "/SD/d"),
        ):
            with pytest.raises(st.Ultimate64StorageError, match="530"):
                call()
    assert not any(e.startswith(("STOR", "DELE", "MKD", "RETR")) for e in server.log)


def test_session_is_closed_and_uses_timeout_and_credentials(server, monkeypatch):
    seen = {}
    monkeypatch.setenv("U64_TEMP_GC_FTP_USER", "alice")
    monkeypatch.setenv("U64_TEMP_GC_FTP_PASSWORD", "secret")

    def connect(self, host, port, timeout=None):
        seen["connect"] = (host, port, timeout)

    def login(self, user, password):
        seen["login"] = (user, password)

    def quit(self):
        seen["quit"] = True

    with patch.object(_FakeFTP, "connect", connect), patch.object(
        _FakeFTP, "login", login
    ), patch.object(_FakeFTP, "quit", quit):
        st.storage_volumes("dev", port=2121, timeout=7.5)
    assert seen == {"connect": ("dev", 2121, 7.5), "login": ("alice", "secret"), "quit": True}


# ---------------------------------------------------------------- review round 2 (#526)
@pytest.mark.parametrize(
    "missing",
    ["501 Syntax error in parameters or arguments.", "550 File not found."],
    ids=["1.1.0-501", "3a1ff9ff-550"],
)
def test_mlst_missing_codes_of_both_firmwares(server, missing):
    server.mlst_missing = missing
    with pytest.raises(FileNotFoundError):
        st.storage_get_file("dev", "/SD/nope.bin")
    assert st.storage_delete_file("dev", "/SD/nope.bin", missing_ok=True) is False
    assert st.storage_put_file("dev", "/SD/new/x.bin", b"x").verified
    assert st.storage_mkdir("dev", "/SD/other/d") is True


def test_type_fact_is_read_from_the_fact_line_not_the_name(server):
    """A file named like a fact must not be read as a directory."""
    server.files["/SD/atype=dir.bin"] = b"payload"
    assert st.storage_get_file("dev", "/SD/atype=dir.bin") == b"payload"
    assert st.storage_delete_file("dev", "/SD/atype=dir.bin") is True


# ---------------------------------------------------------------- review round 3 (#526)
@pytest.mark.parametrize("path", ["/SD/100%s.d64", "/SD/a%n", "/SD/" + "x" * 61])
def test_reads_refuse_percent_and_long_names_before_connecting(server, path):
    """get MLSTs its path, so it reaches 1.1.0's format-string sink too."""
    with pytest.raises(ValueError):
        st.storage_get_file("dev", path)
    assert server.connects == 0


def test_an_image_directly_under_the_volume_is_never_stated_through(server):
    server.files["/SD/game.d64"] = b"\x00" * 174848
    for call in (
        lambda: st.storage_put_file("dev", "/SD/game.d64/inner.prg", b"x"),
        lambda: st.storage_mkdir("dev", "/SD/game.d64/sub"),
        lambda: st.storage_get_file("dev", "/SD/game.d64/inner.prg"),
        lambda: st.storage_delete_file("dev", "/SD/game.d64/inner.prg", missing_ok=True),
        lambda: st.storage_list_dir("dev", "/SD/game.d64/sub"),
        lambda: st.storage_rmdir("dev", "/SD/game.d64/sub", missing_ok=True),
    ):
        with pytest.raises(NotADirectoryError):
            call()
    assert not any(e.startswith("MOUNTED") for e in server.log), server.log


# ---------------------------------------------------------------- list_dir / rmdir / writable volumes
def test_writable_volumes_drop_temp_and_flash_whatever_their_case(server):
    """storage_volumes spells them 'Flash'/'Temp'; WRITE_REFUSED_VOLUMES is casefolded."""
    assert st.storage_writable_volumes("dev") == ["SD", "USB1"]
    server.dirs.discard("/SD")
    server.empty_slots.add("SD")
    assert st.storage_writable_volumes("dev") == ["USB1"]


def test_list_dir_returns_entries_with_kind_and_size(server):
    server.dirs.update({"/SD/t", "/SD/t/sub"})
    server.files["/SD/t/a.bin"] = b"abc"
    server.files["/SD/t/game.d64"] = b"\x00" * 10
    server.files["/SD/t/sub/deep.bin"] = b"x"
    entries = st.storage_list_dir("dev", "/SD/t")
    assert entries == [
        st.StorageEntry("a.bin", "file", 3),
        st.StorageEntry("game.d64", "file", 10),
        st.StorageEntry("sub", "dir", 0),
    ]
    assert not any(e.startswith("MOUNTED") for e in server.log)


def test_list_dir_of_a_volume_root(server):
    server.files["/USB1/x.bin"] = b"x"
    assert [e.name for e in st.storage_list_dir("dev", "/usb1")] == ["x.bin"]


def test_list_dir_refuses_files_missing_paths_and_bad_paths(server):
    server.files["/SD/x.d64"] = b"\x00"
    with pytest.raises(NotADirectoryError):
        st.storage_list_dir("dev", "/SD/x.d64")
    assert not any(e.startswith("MLSD") for e in server.log)
    with pytest.raises(FileNotFoundError):
        st.storage_list_dir("dev", "/SD/nope")
    for bad in ("/SD/..\\Temp", "/SD/a%s", "SD", "/", ""):
        with pytest.raises(ValueError):
            st.storage_list_dir("dev", bad)


def test_list_dir_may_read_any_volume_but_needs_the_lock(server):
    server.dirs.add("/Flash/roms")
    assert st.storage_list_dir("dev", "/Flash") == [st.StorageEntry("roms", "dir", 0)]
    with patch.object(st, "lock_held_for", lambda host: False):
        with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
            st.storage_list_dir("dev", "/SD")


def test_rmdir_removes_an_empty_directory(server):
    server.dirs.update({"/SD/c64https-test"})
    assert st.storage_rmdir("dev", "/SD/c64https-test") is True
    assert "/SD/c64https-test" not in server.dirs
    with pytest.raises(FileNotFoundError):
        st.storage_rmdir("dev", "/SD/c64https-test")
    assert st.storage_rmdir("dev", "/SD/c64https-test", missing_ok=True) is False


def test_rmdir_refuses_a_non_empty_directory_before_sending_rmd(server):
    server.dirs.add("/SD/d")
    server.files["/SD/d/zz.bin"] = b"x"
    server.files["/SD/d/keep.bin"] = b"x"
    with pytest.raises(st.Ultimate64StorageNotEmptyError) as ei:
        st.storage_rmdir("dev", "/sd/d")
    assert ei.value.entries == ["keep.bin", "zz.bin"]
    assert "/SD/d" in server.dirs
    assert not any(e.startswith("RMD") for e in server.log)


def test_rmdir_refuses_files_volume_roots_and_refused_volumes(server):
    server.files["/SD/x.bin"] = b"x"
    with pytest.raises(NotADirectoryError):
        st.storage_rmdir("dev", "/SD/x.bin")
    for bad in ("/SD", "/Temp/cache", "/Flash/roms", "/SD/a\\..\\..\\Temp", "/SD/a%n"):
        with pytest.raises(ValueError):
            st.storage_rmdir("dev", bad)
    assert not any(e.startswith("RMD") for e in server.log)


def test_not_empty_error_is_a_storage_error():
    assert issubclass(st.Ultimate64StorageNotEmptyError, st.Ultimate64StorageError)


# ---------------------------------------------------------------- #527 review round 1
def test_rmdir_of_a_dir_holding_only_hidden_entries_is_a_typed_not_empty(server):
    """MLSD omits '.'-names, so the pre-check passes; RMD's 550 must still be typed."""
    server.dirs.add("/SD/d")
    server.files["/SD/d/.DS_Store"] = b"x"
    assert st.storage_list_dir("dev", "/SD/d") == []
    with pytest.raises(st.Ultimate64StorageNotEmptyError, match="hidden") as ei:
        st.storage_rmdir("dev", "/SD/d")
    assert ei.value.entries == []
    assert "/SD/d" in server.dirs


def test_rmdir_lowercase_volume_uses_device_spelling(server):
    server.dirs.add("/SD/e")
    assert st.storage_rmdir("dev", "/sd/e") is True
    assert "RMD /SD/e" in server.log


@pytest.mark.parametrize("path", ["/SD/.keep", "/SD/.hidden/x.bin", "/SD/a/._x"])
def test_writes_refuse_dot_names_the_listing_cannot_show(server, path):
    with pytest.raises(ValueError, match="'.'"):
        st.storage_put_file("dev", path, b"x")
    with pytest.raises(ValueError):
        st.storage_mkdir("dev", path)
    assert server.connects == 0


def test_session_speaks_the_firmware_code_page(server):
    """FF_CODE_PAGE 437, FF_LFN_UNICODE 0: names are CP437 bytes on the wire."""
    seen = {}
    real = _FakeFTP.mlsd

    def mlsd(self, path="", facts=()):
        seen["encoding"] = getattr(self, "encoding", None)
        return real(self, path, facts)

    with patch.object(_FakeFTP, "mlsd", mlsd):
        st.storage_list_dir("dev", "/SD")
    assert seen["encoding"] == "cp437"


def test_a_decode_error_inside_a_session_is_a_storage_error(server):
    def mlsd(self, path="", facts=()):
        raise UnicodeDecodeError("utf-8", b"\x9a", 0, 1, "invalid start byte")

    with patch.object(_FakeFTP, "mlsd", mlsd):
        with pytest.raises(st.Ultimate64StorageError, match="UnicodeDecodeError"):
            st.storage_list_dir("dev", "/SD")


def test_a_non_550_rmd_refusal_stays_an_untyped_storage_error(server):
    server.dirs.add("/SD/d")

    def rmd(self, path):
        raise ftplib.error_perm("530 Not logged in.")

    with patch.object(_FakeFTP, "rmd", rmd):
        with pytest.raises(st.Ultimate64StorageError, match="530") as ei:
            st.storage_rmdir("dev", "/SD/d")
    assert not isinstance(ei.value, st.Ultimate64StorageNotEmptyError)


# ------------------------------------------------- ROM images in /Flash/roms
# Owner decision 2026-10-20: the harness may write ROM images (stock, or
# alternatives such as JiffyDOS) to the firmware's ROM directory, and nowhere
# else in /Flash. Sizes and signatures are the firmware's own (c64.cc
# list_kernals/list_basics/list_chars, c1541.cc list_roms, filetype_bin.cc).

KERNAL = b"\x85\x56\x20\x0f" + bytes(range(256)) * 31 + bytes(252)
BASIC = b"\x94\xe3\x7b\xe3" + b"CBMBASIC" + bytes(8192 - 12)
CHARS = b"\x3c\x66\x6e\x6e" + bytes(4092)
DRIVE16 = bytes(range(256)) * 64
DRIVE32 = bytes(range(256)) * 128
ROMS = {"kernal": KERNAL, "basic": BASIC, "chars": CHARS, "drive": DRIVE16}


def _rom_writes(server):
    """Every path the session created, wrote or deleted."""
    return [
        line.split(" ", 1)[1] for line in server.log
        if line.split(" ", 1)[0] in ("STOR", "MKD", "DELE", "RMD")
    ]


@pytest.mark.parametrize("kind", sorted(ROMS))
def test_put_rom_writes_into_the_rom_directory_and_verifies(server, kind):
    server.dirs.add("/Flash/roms")
    result = st.storage_put_rom("dev", kind, "alt.bin", ROMS[kind])
    assert server.files["/Flash/roms/alt.bin"] == ROMS[kind]
    assert result.path == "/Flash/roms/alt.bin"
    assert result.verified is True
    assert result.replaced is False
    assert result.sha256 == hashlib.sha256(ROMS[kind]).hexdigest()
    assert "RETR /Flash/roms/alt.bin" in server.log
    assert _rom_writes(server) == ["/Flash/roms/alt.bin"]


def test_put_rom_creates_the_rom_directory_after_a_reformat(server):
    st.storage_put_rom("dev", "kernal", "kernal.bin", KERNAL)
    assert "/Flash/roms" in server.dirs
    assert server.files["/Flash/roms/kernal.bin"] == KERNAL
    assert _rom_writes(server) == ["/Flash/roms", "/Flash/roms/kernal.bin"]


def test_put_rom_accepts_both_drive_rom_sizes(server):
    server.dirs.add("/Flash/roms")
    st.storage_put_rom("dev", "drive", "jiffy1541.rom", DRIVE16)
    st.storage_put_rom("dev", "drive", "jiffy1571.rom", DRIVE32)
    assert len(server.files["/Flash/roms/jiffy1541.rom"]) == 16384
    assert len(server.files["/Flash/roms/jiffy1571.rom"]) == 32768


@pytest.mark.parametrize(
    "kind, size",
    [
        ("kernal", 8191), ("kernal", 8193), ("kernal", 4096), ("kernal", 16384),
        ("basic", 4096), ("basic", 8193),
        ("chars", 8192), ("chars", 4095), ("chars", 2048),
        ("drive", 8192), ("drive", 16383), ("drive", 24576), ("drive", 49152), ("drive", 65536),
    ],
)
def test_put_rom_refuses_a_size_the_firmware_would_not_load(server, kind, size):
    data = (ROMS[kind] * 8)[:size]
    with pytest.raises(ValueError, match=str(size)):
        st.storage_put_rom("dev", kind, "x.bin", data)
    assert server.connects == 0


def test_put_rom_refuses_an_unknown_kind_before_connecting(server):
    for kind in ("KERNAL", "char", "sounds", "", "cart"):
        with pytest.raises(ValueError, match="kind"):
            st.storage_put_rom("dev", kind, "x.bin", KERNAL)
    assert server.connects == 0


@pytest.mark.parametrize(
    "kind, data",
    [
        ("kernal", b"\x00" + KERNAL[1:]),
        ("kernal", KERNAL[:3] + b"\x0e" + KERNAL[4:]),
        ("basic", BASIC[:4] + b"CBMBASIX" + BASIC[12:]),
        ("basic", BASIC[:5] + b"x" + BASIC[6:]),
        ("chars", b"\x3d" + CHARS[1:]),
        ("chars", CHARS[:3] + b"\x00" + CHARS[4:]),
        # a BASIC ROM offered as a KERNAL and the reverse: same size, wrong kind
        ("kernal", BASIC),
        ("basic", KERNAL),
    ],
)
def test_put_rom_refuses_an_unrecognised_image_unless_told(server, kind, data):
    server.dirs.add("/Flash/roms")
    with pytest.raises(ValueError, match="check_signature=False"):
        st.storage_put_rom("dev", kind, "x.bin", data)
    assert server.connects == 0
    st.storage_put_rom("dev", kind, "x.bin", data, check_signature=False)
    assert server.files["/Flash/roms/x.bin"] == data


def test_put_rom_drive_images_carry_no_signature_check(server):
    server.dirs.add("/Flash/roms")
    st.storage_put_rom("dev", "drive", "any.rom", b"\xff" * 16384)
    assert server.files["/Flash/roms/any.rom"] == b"\xff" * 16384


@pytest.mark.parametrize(
    "name",
    [
        "", ".", "..", "../config", "sub/x.bin", "/x.bin", "x.bin/", ".hidden.bin",
        "a\\..\\..\\config", "100%s.bin", "a\nb.bin", "a\x7f.bin",
        # a config string longer than its item's max is truncated with '*'
        # (config.cc setString), so it could never be selected
        "k" * 27 + ".bin",
    ],
)
def test_put_rom_refuses_bad_names_before_connecting(server, name):
    with pytest.raises(ValueError):
        st.storage_put_rom("dev", "kernal", name, KERNAL)
    assert server.connects == 0


def test_put_rom_name_length_follows_the_config_item_of_its_kind(server):
    """C64 ROM items hold 30 characters (c64.cc:84-86), drive ROM items 32."""
    server.dirs.add("/Flash/roms")
    st.storage_put_rom("dev", "kernal", "k" * 26 + ".bin", KERNAL)
    st.storage_put_rom("dev", "drive", "d" * 28 + ".rom", DRIVE16)
    with pytest.raises(ValueError, match="32"):
        st.storage_put_rom("dev", "drive", "d" * 29 + ".rom", DRIVE16)
    for kind in ("basic", "chars"):
        with pytest.raises(ValueError, match="30"):
            st.storage_put_rom("dev", kind, "c" * 27 + ".bin", ROMS[kind])


def test_put_rom_requires_the_lock_before_connecting():
    srv = _FakeFTPServer()
    fake = type("_BoundFakeFTP", (_FakeFTP,), {"server": srv})
    with patch.object(st, "FTP", fake), patch.object(st, "lock_held_for", lambda host: False):
        with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
            st.storage_put_rom("dev", "kernal", "kernal.bin", KERNAL)
    assert srv.connects == 0
    assert srv.files == {}


@pytest.mark.parametrize(
    "stock, kind",
    [
        ("kernal.bin", "kernal"), ("basic.bin", "basic"), ("chars.bin", "chars"),
        ("1541.rom", "drive"), ("1571.rom", "drive"), ("1581.rom", "drive"),
        ("snds1541.bin", "drive"), ("snds1571.bin", "drive"), ("snds1581.bin", "drive"),
    ],
)
def test_put_rom_never_replaces_a_stock_file_without_replace_stock(server, stock, kind):
    server.dirs.add("/Flash/roms")
    server.files[f"/Flash/roms/{stock}"] = b"stock"
    for overwrite in (False, True):
        with pytest.raises(FileExistsError, match="replace_stock=True"):
            st.storage_put_rom("dev", kind, stock, ROMS[kind], overwrite=overwrite)
    # compared casefolded: FatFS names are case-insensitive
    with pytest.raises(FileExistsError, match="replace_stock=True"):
        st.storage_put_rom("dev", kind, stock.upper(), ROMS[kind], overwrite=True)
    assert server.files[f"/Flash/roms/{stock}"] == b"stock"
    assert _rom_writes(server) == []
    result = st.storage_put_rom(
        "dev", kind, stock.upper(), ROMS[kind], overwrite=True, replace_stock=True
    )
    # written under the device's spelling, not as a second directory entry
    assert result.path == f"/Flash/roms/{stock}"
    assert result.replaced is True
    assert server.files[f"/Flash/roms/{stock}"] == ROMS[kind]
    assert f"/Flash/roms/{stock.upper()}" not in server.files


def test_put_rom_stock_guard_reads_the_device_spelling_casefolded(server):
    """A stock file the device spells in capitals (a FAT 8.3 entry) is still stock."""
    server.dirs.add("/Flash/roms")
    server.files["/Flash/roms/KERNAL.BIN"] = b"stock"
    with pytest.raises(FileExistsError, match="replace_stock=True"):
        st.storage_put_rom("dev", "kernal", "kernal.bin", KERNAL, overwrite=True)
    assert server.files == {"/Flash/roms/KERNAL.BIN": b"stock"}


def test_put_rom_refuses_a_name_that_is_not_a_str(server):
    for name in (b"kernal.bin", None, 7):
        with pytest.raises(TypeError):
            st.storage_put_rom("dev", "kernal", name, KERNAL)
    assert server.connects == 0


def test_put_rom_writes_a_missing_stock_file_without_an_opt_in(server):
    """After a reformat kernal/basic/chars are absent: putting them back is the point."""
    server.dirs.add("/Flash/roms")
    for kind, name in (("kernal", "kernal.bin"), ("basic", "basic.bin"), ("chars", "chars.bin")):
        assert st.storage_put_rom("dev", kind, name, ROMS[kind]).replaced is False
    assert server.files["/Flash/roms/basic.bin"] == BASIC


def test_put_rom_overwrites_a_non_stock_file_only_with_overwrite(server):
    server.dirs.add("/Flash/roms")
    server.files["/Flash/roms/Jiffy.bin"] = b"old"
    with pytest.raises(FileExistsError, match="overwrite=True"):
        st.storage_put_rom("dev", "kernal", "jiffy.BIN", KERNAL)
    assert server.files["/Flash/roms/Jiffy.bin"] == b"old"
    result = st.storage_put_rom("dev", "kernal", "jiffy.BIN", KERNAL, overwrite=True)
    assert result.replaced is True
    assert result.path == "/Flash/roms/Jiffy.bin"
    assert server.files["/Flash/roms/Jiffy.bin"] == KERNAL


def test_put_rom_always_reads_back_and_removes_a_bad_new_file(server):
    server.dirs.add("/Flash/roms")
    server.corrupt_reads = True
    with pytest.raises(st.Ultimate64StorageError, match="removed"):
        st.storage_put_rom("dev", "kernal", "kernal.bin", KERNAL)
    assert "/Flash/roms/kernal.bin" not in server.files


def test_put_rom_refuses_a_directory_in_the_way(server):
    server.dirs.update({"/Flash/roms", "/Flash/roms/x.bin"})
    with pytest.raises(IsADirectoryError):
        st.storage_put_rom("dev", "kernal", "x.bin", KERNAL)


def test_put_rom_refuses_a_file_where_the_rom_directory_should_be(server):
    server.files["/Flash/roms"] = b"not a dir"
    with pytest.raises(NotADirectoryError):
        st.storage_put_rom("dev", "kernal", "x.bin", KERNAL)
    assert _rom_writes(server) == []


def test_put_rom_accepts_a_local_path(server, tmp_path):
    p = tmp_path / "jiffydos.bin"
    p.write_bytes(KERNAL)
    server.dirs.add("/Flash/roms")
    assert st.storage_put_rom("dev", "kernal", "jiffydos.bin", p).size == 8192
    with pytest.raises(TypeError):
        st.storage_put_rom("dev", "kernal", "jiffydos.bin", str(p))


def test_generic_writes_to_flash_stay_refused(server):
    """Only storage_put_rom reaches /Flash, and only /Flash/roms/<name>."""
    server.dirs.add("/Flash/roms")
    for path in ("/Flash/roms/x.bin", "/flash/ROMS/kernal.bin", "/Flash/config", "/Flash/roms"):
        with pytest.raises(ValueError):
            st.storage_put_file("dev", path, KERNAL, overwrite=True)
        with pytest.raises(ValueError):
            st.storage_delete_file("dev", path)
    assert server.connects == 0


@pytest.mark.parametrize(
    "path",
    ["/Flash/config", "/Flash/carts/x.bin", "/Flash/roms/sub/x.bin", "/Flash/roms",
     "/Temp/roms/x.bin", "/Temp/x.bin", "/Flash/html/roms"],
)
def test_the_rom_exemption_admits_only_flash_roms_name(path):
    with pytest.raises(ValueError):
        st._check_path(path, write=True, allow_rom_dir=True)
    assert st._check_path("/Flash/roms/x.bin", write=True, allow_rom_dir=True) == [
        "Flash", "roms", "x.bin"
    ]


# ------------------------------------- name spellings the firmware rewrites
# MLST, SIZE and DELE resolve each component with pattern_match, which is
# case-insensitive and honours '*' and '?' (file_system.cc:106, pattern.cc:78
# at 1.1.0). STOR reaches f_open(FA_CREATE_ALWAYS), and FatFS's create_name
# strips trailing spaces and dots (ff.c:2903). So "kernal.bin." stats as
# missing and then rewrites kernal.bin, and "k*" stats as kernal.bin.

WILDCARD_PATHS = ["/SD/*", "/SD/k*.bin", "/SD/a?.bin", "/SD/*/x.bin", "/SD/d?r/x.bin"]
TRAILING_PATHS = ["/SD/x.bin.", "/SD/x.bin ", "/SD/x.bin..", "/SD/dir./x.bin", "/SD/dir /x.bin"]


@pytest.mark.parametrize("path", WILDCARD_PATHS + TRAILING_PATHS)
def test_writes_refuse_names_the_firmware_would_rewrite(server, path):
    server.files["/SD/x.bin"] = b"old"
    with pytest.raises(ValueError):
        st.storage_put_file("dev", path, b"new", overwrite=True)
    with pytest.raises(ValueError):
        st.storage_delete_file("dev", path)
    with pytest.raises(ValueError):
        st.storage_mkdir("dev", path)
    with pytest.raises(ValueError):
        st.storage_rmdir("dev", path)
    assert server.connects == 0
    assert server.files == {"/SD/x.bin": b"old"}


@pytest.mark.parametrize("path", WILDCARD_PATHS)
def test_reads_refuse_wildcards_too(server, path):
    with pytest.raises(ValueError):
        st.storage_get_file("dev", path)
    with pytest.raises(ValueError):
        st.storage_list_dir("dev", path)
    assert server.connects == 0


def test_reads_still_accept_a_trailing_dot_or_space(server):
    """A read cannot rewrite anything; pattern_match compares the dot literally."""
    with pytest.raises(FileNotFoundError):
        st.storage_get_file("dev", "/SD/x.bin.")
    assert server.connects == 1


ROM_SPELLINGS = ["kernal.bin.", "kernal.bin ", "KERNAL.BI?", "k*", "*", "kernal.b?n", "1541.rom."]


@pytest.mark.parametrize("name", ROM_SPELLINGS)
def test_put_rom_refuses_spellings_that_reach_a_stock_file(server, name):
    server.dirs.add("/Flash/roms")
    server.files["/Flash/roms/kernal.bin"] = b"stock"
    server.files["/Flash/roms/1541.rom"] = b"stock"
    kind = "drive" if name.startswith("1541") else "kernal"
    for overwrite in (False, True):
        with pytest.raises(ValueError):
            st.storage_put_rom("dev", kind, name, ROMS[kind], overwrite=overwrite)
    assert server.connects == 0
    assert server.files["/Flash/roms/kernal.bin"] == b"stock"


# --------------------------------------------------------- storage_delete_rom
def test_delete_rom_removes_an_uploaded_rom_by_its_device_spelling(server):
    server.dirs.add("/Flash/roms")
    server.files["/Flash/roms/Jiffy.bin"] = KERNAL
    server.files["/Flash/roms/kernal.bin"] = b"stock"
    assert st.storage_delete_rom("dev", "jiffy.BIN") is True
    assert "/Flash/roms/Jiffy.bin" not in server.files
    assert server.files["/Flash/roms/kernal.bin"] == b"stock"
    assert _rom_writes(server) == ["/Flash/roms/Jiffy.bin"]


@pytest.mark.parametrize(
    "name", sorted(st.STOCK_ROM_NAMES) + ["KERNAL.BIN", "1541.Rom", "Snds1581.bin"]
)
def test_delete_rom_never_deletes_a_stock_file(server, name):
    server.dirs.add("/Flash/roms")
    server.files[f"/Flash/roms/{name.lower()}"] = b"stock"
    with pytest.raises(ValueError, match="stock"):
        st.storage_delete_rom("dev", name)
    assert server.connects == 0
    assert server.files[f"/Flash/roms/{name.lower()}"] == b"stock"


@pytest.mark.parametrize(
    "name",
    ROM_SPELLINGS + ["", ".", "..", "../config", "sub/x.bin", ".hidden", "a\\b", "a%n",
                     "a\nb", "x" * 61],
)
def test_delete_rom_refuses_bad_names_before_connecting(server, name):
    server.dirs.add("/Flash/roms")
    server.files["/Flash/roms/kernal.bin"] = b"stock"
    with pytest.raises(ValueError):
        st.storage_delete_rom("dev", name)
    assert server.connects == 0


def test_delete_rom_refuses_a_name_that_is_not_a_str(server):
    for name in (b"x.bin", None):
        with pytest.raises(TypeError):
            st.storage_delete_rom("dev", name)
    assert server.connects == 0


def test_delete_rom_requires_the_lock_before_connecting():
    srv = _FakeFTPServer()
    srv.dirs.add("/Flash/roms")
    srv.files["/Flash/roms/jiffy.bin"] = KERNAL
    fake = type("_BoundFakeFTP", (_FakeFTP,), {"server": srv})
    with patch.object(st, "FTP", fake), patch.object(st, "lock_held_for", lambda host: False):
        with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
            st.storage_delete_rom("dev", "jiffy.bin")
    assert srv.connects == 0
    assert "/Flash/roms/jiffy.bin" in srv.files


def test_delete_rom_matches_only_a_listed_name(server):
    """An entry the listing does not show (an 8.3 alias, say) is never DELE'd."""
    server.dirs.add("/Flash/roms")
    server.files["/Flash/roms/jiffydos_kernal.bin"] = KERNAL
    with pytest.raises(FileNotFoundError):
        st.storage_delete_rom("dev", "JIFFYD~1.BIN")
    assert st.storage_delete_rom("dev", "JIFFYD~1.BIN", missing_ok=True) is False
    assert "/Flash/roms/jiffydos_kernal.bin" in server.files
    assert _rom_writes(server) == []


def test_delete_rom_missing_directory_and_dir_entries(server):
    with pytest.raises(FileNotFoundError):
        st.storage_delete_rom("dev", "x.bin")
    assert st.storage_delete_rom("dev", "x.bin", missing_ok=True) is False
    server.dirs.update({"/Flash/roms", "/Flash/roms/sub"})
    with pytest.raises(IsADirectoryError):
        st.storage_delete_rom("dev", "SUB")
    assert "/Flash/roms/sub" in server.dirs
    assert _rom_writes(server) == []


# ------------------------------------------- ASCII-only case folding (FatFS)
def test_rom_names_fold_ascii_only(server):
    """The firmware's MLST matcher folds ASCII only (pattern.cc:78); str.casefold
    would make 'strasse.bin' match a listed 'STRAßE.BIN'."""
    server.dirs.add("/Flash/roms")
    server.files["/Flash/roms/STRAßE.BIN"] = b"other"
    st.storage_put_rom("dev", "kernal", "strasse.bin", KERNAL)
    assert server.files["/Flash/roms/strasse.bin"] == KERNAL
    assert server.files["/Flash/roms/STRAßE.BIN"] == b"other"
    assert st.storage_delete_rom("dev", "STRASSE.BIN") is True
    assert server.files == {"/Flash/roms/STRAßE.BIN": b"other"}
    with pytest.raises(FileNotFoundError):
        st.storage_delete_rom("dev", "strasse.bin")
    assert server.files == {"/Flash/roms/STRAßE.BIN": b"other"}


@pytest.mark.parametrize("name", ["jiffyä.bin", "JIFFYÄ.bin", "straße.bin", "é.rom", "a\u2044b.bin"])
def test_rom_names_must_be_ascii(server, name):
    """FatFS compares long names with ff_wtoupper (ff.c:1917) and short names
    through CP437 ExCvt (ff.c:2797), but MLST matches ASCII-only: a put of
    'jiffyä.bin' would stat as missing and then rewrite 'JIFFYÄ.bin'."""
    server.dirs.add("/Flash/roms")
    server.files["/Flash/roms/JIFFYÄ.bin"] = b"other"
    with pytest.raises(ValueError, match="ASCII"):
        st.storage_put_rom("dev", "kernal", name, KERNAL, overwrite=True)
    with pytest.raises(ValueError, match="ASCII"):
        st.storage_delete_rom("dev", name)
    assert server.connects == 0
    assert server.files == {"/Flash/roms/JIFFYÄ.bin": b"other"}


def test_delete_rom_checks_the_file_is_gone(server):
    server.dirs.add("/Flash/roms")
    server.files["/Flash/roms/jiffy.bin"] = KERNAL

    def delete(self, path):
        self.server.log.append(f"DELE {path}")
        return "250 OK"  # answered, but nothing removed

    # The caller's spelling differs from the device's, so a re-listing that
    # compared the caller's name exactly would miss the file left behind.
    with patch.object(_FakeFTP, "delete", delete):
        with pytest.raises(st.Ultimate64StorageError, match="still"):
            st.storage_delete_rom("dev", "JIFFY.BIN")


# ------------------------------------ a failed overwrite puts the old file back
OLD = bytes(range(256)) * 40


def _fail_first_stor(limit):
    real = _FakeFTP.storbinary
    calls = {"n": 0}

    def stor(self, cmd, fp, blocksize=8192):
        calls["n"] += 1
        if calls["n"] <= limit:
            path = cmd.split(" ", 1)[1]
            self.server.log.append(f"STOR {path}")
            self.server.files[path] = fp.read()[:10]  # "wb" truncated, then the link dropped
            raise TimeoutError("timed out")
        return real(self, cmd, fp, blocksize)

    return stor


def test_a_failed_overwrite_restores_the_previous_file(server):
    server.files["/SD/x.bin"] = OLD
    with patch.object(_FakeFTP, "storbinary", _fail_first_stor(1)):
        with pytest.raises(st.Ultimate64StorageError, match="previous file was put back") as ei:
            st.storage_put_file("dev", "/SD/x.bin", DATA, overwrite=True)
    assert server.files["/SD/x.bin"] == OLD
    assert "verified" in str(ei.value)
    log = [line for line in server.log if line.startswith(("RETR", "STOR"))]
    assert log[0] == "RETR /SD/x.bin"  # the original was read before the first STOR
    assert log.count("STOR /SD/x.bin") == 2


def test_a_failed_stock_rom_replacement_restores_the_stock_file(server):
    server.dirs.add("/Flash/roms")
    server.files["/Flash/roms/kernal.bin"] = OLD[:8192]
    with patch.object(_FakeFTP, "storbinary", _fail_first_stor(1)):
        with pytest.raises(st.Ultimate64StorageError, match="put back"):
            st.storage_put_rom(
                "dev", "kernal", "kernal.bin", KERNAL, overwrite=True, replace_stock=True
            )
    assert server.files["/Flash/roms/kernal.bin"] == OLD[:8192]


def test_an_overwrite_with_a_bad_read_back_restores_the_previous_file(server):
    server.files["/SD/x.bin"] = OLD
    real = _FakeFTP.retrbinary
    reads = {"n": 0}

    def retr(self, cmd, callback, blocksize=8192):
        reads["n"] += 1
        if reads["n"] == 2:  # 1 = backup of the original, 2 = verify of the new file
            return real(self, cmd, lambda b: callback(b[:-1] + bytes([b[-1] ^ 0xFF])), blocksize)
        return real(self, cmd, callback, blocksize)

    with patch.object(_FakeFTP, "retrbinary", retr):
        with pytest.raises(st.Ultimate64StorageError, match="put back"):
            st.storage_put_file("dev", "/SD/x.bin", DATA, overwrite=True)
    assert server.files["/SD/x.bin"] == OLD


def test_a_failed_restore_says_the_previous_file_is_lost(server):
    server.files["/SD/x.bin"] = OLD
    with patch.object(_FakeFTP, "storbinary", _fail_first_stor(2)):
        with pytest.raises(st.Ultimate64StorageError, match="previous file is gone") as ei:
            st.storage_put_file("dev", "/SD/x.bin", DATA, overwrite=True)
    assert "putting it back also failed" in str(ei.value)
    assert server.files["/SD/x.bin"] != OLD


def test_a_restore_that_reads_back_wrong_says_so(server):
    server.files["/SD/x.bin"] = OLD
    real = _FakeFTP.retrbinary
    reads = {"n": 0}

    def retr(self, cmd, callback, blocksize=8192):
        reads["n"] += 1
        if reads["n"] == 2:  # the restore's verify
            return real(self, cmd, lambda b: callback(b[:-1] + bytes([b[-1] ^ 0xFF])), blocksize)
        return real(self, cmd, callback, blocksize)

    with patch.object(_FakeFTP, "storbinary", _fail_first_stor(1)):
        with patch.object(_FakeFTP, "retrbinary", retr):
            with pytest.raises(st.Ultimate64StorageError, match="previous file is gone"):
                st.storage_put_file("dev", "/SD/x.bin", DATA, overwrite=True)


# -- storage_rename_file (RNFR/RNTO on one volume, verified) ----------------------------------------------------

def _renames(server):
    return [e for e in server.log if e.startswith(("RNFR", "RNTO"))]


def test_rename_moves_the_file_and_verifies(server):
    server.dirs.add("/SD/old")
    server.files["/SD/cu_1.ue2"] = b"img"
    st.storage_rename_file("dev", "/SD/cu_1.ue2", "/SD/old/cu_1.ue2")
    assert server.files == {"/SD/old/cu_1.ue2": b"img"}
    assert _renames(server) == ["RNFR /SD/cu_1.ue2", "RNTO /SD/old/cu_1.ue2"]


def test_rename_across_volumes_is_refused_before_connecting(server):
    server.files["/SD/a.bin"] = b"a"
    with pytest.raises(ValueError, match="across volumes"):
        st.storage_rename_file("dev", "/SD/a.bin", "/USB1/a.bin")
    assert server.connects == 0 and server.files == {"/SD/a.bin": b"a"}


def test_rename_onto_an_existing_file_is_refused(server):
    server.files["/SD/a.bin"] = b"a"
    server.files["/SD/b.bin"] = b"b"
    with pytest.raises(FileExistsError):
        st.storage_rename_file("dev", "/SD/a.bin", "/SD/b.bin")
    assert server.files == {"/SD/a.bin": b"a", "/SD/b.bin": b"b"} and _renames(server) == []


def test_rename_of_a_directory_is_refused(server):
    server.dirs.add("/SD/games")
    with pytest.raises(IsADirectoryError):
        st.storage_rename_file("dev", "/SD/games", "/SD/old-games")
    assert "/SD/games" in server.dirs and _renames(server) == []


def test_rename_of_a_missing_file_or_into_a_missing_folder_is_refused(server):
    with pytest.raises(FileNotFoundError):
        st.storage_rename_file("dev", "/SD/none.bin", "/SD/x.bin")
    server.files["/SD/a.bin"] = b"a"
    with pytest.raises(FileNotFoundError):
        st.storage_rename_file("dev", "/SD/a.bin", "/SD/nofolder/a.bin")
    assert _renames(server) == []


@pytest.mark.parametrize("src, dst", [
    ("/Temp/a.bin", "/Temp/b.bin"), ("/SD/a.bin", "/Temp/a.bin"), ("/Temp/a.bin", "/SD/a.bin"),
    ("/Flash/a.bin", "/Flash/b.bin"), ("/SD/a.bin", "/Flash/a.bin"), ("/Flash/roms/a.bin", "/SD/a.bin"),
    # the other write rules hold for each side on its own: a '.'-name, a trailing dot
    ("/SD/.a.bin", "/SD/b.bin"), ("/SD/a.bin", "/SD/.b.bin"), ("/SD/a.bin.", "/SD/b.bin"), ("/SD/a.bin", "/SD/b."),
])
def test_rename_against_the_write_rules_never_connects(server, src, dst):
    with pytest.raises(ValueError):
        st.storage_rename_file("dev", src, dst)
    assert server.connects == 0


def test_rename_that_did_not_take_is_an_error(server):
    server.files["/SD/a.bin"] = b"a"
    server.rename_noop = True
    with pytest.raises(st.Ultimate64StorageError, match="did not take"):
        st.storage_rename_file("dev", "/SD/a.bin", "/SD/b.bin")


def test_rename_that_copied_instead_of_moving_is_an_error(server):
    server.files["/SD/a.bin"] = b"a"
    real = _FakeFTP.rename

    def copy_only(self, src, dst):
        real(self, src, dst)
        self.server.files[src] = self.server.files[dst]
    with patch.object(_FakeFTP, "rename", copy_only):
        with pytest.raises(st.Ultimate64StorageError, match="did not take"):
            st.storage_rename_file("dev", "/SD/a.bin", "/SD/b.bin")


def test_rename_requires_the_lock():
    with patch.object(st, "lock_held_for", lambda host: False), patch.object(st, "FTP") as ftp:
        with pytest.raises(st.Ultimate64StorageError):
            st.storage_rename_file("dev", "/SD/a.bin", "/SD/b.bin")
    ftp.assert_not_called()


def test_rename_is_exported_at_the_package_root():
    import c64_test_harness
    assert c64_test_harness.storage_rename_file is st.storage_rename_file
    assert "storage_rename_file" in c64_test_harness.__all__ and "storage_rename_file" in st.__all__


# -- a lock shell's hold (#582): the gate asks this process's lock first, then a verified ancestor shell --------

@pytest.fixture
def shell_server():
    """The fake FTP server with the real lock gate: this process holds no DeviceLock for "dev"."""
    srv = _FakeFTPServer()
    fake = type("_BoundFakeFTP", (_FakeFTP,), {"server": srv})
    with patch.object(st, "FTP", fake):
        yield srv


def test_a_verified_lock_shell_opens_the_session(shell_server, monkeypatch):
    fake_lock_shell(monkeypatch, "dev")
    st.storage_put_file("dev", "/SD/x.bin", b"x")
    assert shell_server.files["/SD/x.bin"] == b"x"
    st.storage_delete_file("dev", "/SD/x.bin")
    assert "/SD/x.bin" not in shell_server.files


@pytest.mark.parametrize("kw", FORGED_KW, ids=FORGED_IDS)
def test_a_lock_shell_claim_that_does_not_hold_is_refused_before_connecting(shell_server, monkeypatch, kw):
    forge(monkeypatch, "dev", kw)
    with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
        st.storage_put_file("dev", "/SD/x.bin", b"x")
    with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
        st.storage_get_file("dev", "/SD/x.bin")
    assert shell_server.connects == 0 and shell_server.files == {}


def test_a_lock_shell_for_another_device_is_refused_before_connecting(shell_server, monkeypatch):
    """The fake names the shell as holder of every lockfile: only C64U_LOCK_HOST keeps it off this device."""
    fake_lock_shell(monkeypatch, "other-dev")
    with pytest.raises(st.Ultimate64StorageError, match="DeviceLock"):
        st.storage_put_file("dev", "/SD/x.bin", b"x")
    assert shell_server.connects == 0 and shell_server.files == {}
