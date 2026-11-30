"""UCI control-target LOAD_REU / SAVE_REU and the REU-as-a-file pair (#607), offline.

Functional: ``uci_reu_load`` / ``uci_reu_save`` run over a real
``Ultimate64Transport`` and ``Ultimate64Client`` whose ``_request`` is the
recorder from ``test_uci_control_target``; the uploaded routine is executed by
the 6502 + UCI model, in front of a model of what the firmware does with the
two commands, written from GideonZ/1541ultimate upstream master 9709c50b2
(``control_target.cc:349-382``, ``reu_preloader.cc:82-179``,
``pattern.cc:276``, ``config.cc:862-874``): the path comes from the ``REU
Preload Image`` config item, the transfer runs from ``REU Preload Offset`` to
``REU Size``, a save deletes ``<name>.bu`` and renames an existing target to
it, and a command shorter than five bytes is refused. ``old_firmware=True``
leaves out the reply-buffer clear at ``control_target.cc:358``.

``reu_save_to_file`` / ``reu_load_from_file`` run against the same model with
the four ``storage_*`` calls they make replaced by ones that act on the
model's files.

Safety: the ``DeviceLock`` is required before anything is sent; ``/Temp`` and
``/Flash`` are refused; a save never deletes or renames a file that was
already there; the config item is put back; nothing is POSTed.

No device, no VICE. The host is a documentation address; nothing is sent.
"""
from __future__ import annotations

import json
import struct
from urllib.parse import unquote

import pytest

from c64_test_harness import uci_network as u
from c64_test_harness.backends.ultimate64_client import Ultimate64Error
from c64_test_harness.backends.ultimate64_storage import StorageEntry
from c64_test_harness.transport import TimeoutError as HarnessTimeout
from test_uci_control_target import _Device, _u64, held, sleeps  # noqa: F401 - fixtures

CAT = "C64 and Cartridge Settings"
IMAGE = "REU Preload Image"
ENTRY_IMAGE = "/Usb0/preload.reu"
SIZES = {"128 KB": 0x20000, "256 KB": 0x40000, "512 KB": 0x80000}
OFFSETS = {"0 KB": 0, "128 KB": 0x20000, "256 KB": 0x40000}
DIR = "/USB1/h607"
PATH = DIR + "/a.reu"            # 16 characters
BACKUP = DIR + "/a.bu"


def _pattern(n: int, seed: int = 1) -> bytes:
    return bytes((i * 31 + (i >> 8) * 7 + seed) & 0xFF for i in range(n))


class _ReuCommands:
    """``_Device.extra``: commands ``$08``/``$09`` answered by the model."""

    def __init__(self, device: "_ReuDevice") -> None:
        self.device = device

    def __contains__(self, cmd: int) -> bool:
        return cmd in (0x08, 0x09)

    def __getitem__(self, cmd: int) -> tuple[bytes, bytes]:
        return self.device.reu_command(self.device.commands[-1])


class _ReuDevice(_Device):
    """``_Device`` plus the config store, the storage and the REU."""

    def __init__(self, *, size: str = "128 KB", old_firmware: bool = False, **kw) -> None:
        super().__init__(**kw)
        self.extra = _ReuCommands(self)  # type: ignore[assignment]
        self.config = {
            "RAM Expansion Unit": "Enabled",
            "REU Size": size,
            "REU Preload": "Disabled",
            IMAGE: ENTRY_IMAGE,
            "REU Preload Offset": "0 KB",
            "Command Interface": "Enabled",
        }
        self.reu = bytearray(_pattern(SIZES[size]))
        self.dirs = {DIR.casefold()}
        self.files: dict[str, bytes] = {}          # casefolded path -> bytes
        self.spelling: dict[str, str] = {}         # casefolded path -> as listed
        self.old_firmware = old_firmware
        self.buffer_text = b""                     # what the last command left
        self.image_at_command: list[str] = []
        self.config_puts: list[tuple[str, str]] = []
        self.fail_put_number: int | None = None    # 1-based PUT to refuse
        self.save_limit: int | None = None         # a write that stops short

    # -- REST: config ------------------------------------------------------
    def __call__(self, method, path, *, body=None, content_type=None, query=None, **kw):
        if path.startswith("/v1/configs/"):
            self.calls.append((method, path))
            names = [unquote(p) for p in path[len("/v1/configs/"):].split("/")]
            assert names[0] == CAT
            if method == "GET" and len(names) == 1:
                return 200, json.dumps({CAT: dict(self.config), "errors": []}).encode()
            if method == "GET":
                return 200, json.dumps({CAT: {names[1]: {
                    "current": self.config[names[1]], "default": ENTRY_IMAGE}},
                    "errors": []}).encode()
            assert method == "PUT" and body is None
            self.config_puts.append((names[1], query["value"]))
            if self.fail_put_number == len(self.config_puts):
                raise Ultimate64Error("HTTP 400 (model): PUT refused")
            value = str(query["value"])
            if names[1] == IMAGE and len(value) > 31:      # ConfigItem::setString
                value = value[:30] + "*"
            self.config[names[1]] = value
            return 200, b'{"errors": []}'
        return super().__call__(method, path, body=body, content_type=content_type,
                                query=query, **kw)

    # -- firmware: control target $08 / $09 --------------------------------
    def reu_command(self, raw: bytes) -> tuple[bytes, bytes]:
        if len(raw) < 5:
            return b"", b"81,INVALID PARAMS"
        self.image_at_command.append(self.config[IMAGE])
        text = self.buffer_text if self.old_firmware else b""
        ret, said = (self._load if raw[1] == 0x08 else self._save)()
        if said is not None:
            text = said.upper().encode()
        self.buffer_text = text
        status = {-1: b"85,REU FILE CANNOT BE OPENED", -2: b"84,REU NOT ENABLED",
                  -3: b"86,REU OFFSET > SIZE. NOT SAVED"}.get(ret, b"00,OK")
        data = struct.pack("<i", ret) + text
        return data, status

    def _geometry(self) -> tuple[str, int, int]:
        return (self.config[IMAGE], OFFSETS[self.config["REU Preload Offset"]],
                SIZES[self.config["REU Size"]])

    def _load(self) -> tuple[int, str | None]:
        if self.config["RAM Expansion Unit"] == "Disabled":
            return -2, None
        path, offset, size = self._geometry()
        if path.casefold() not in self.files:
            return -1, f"REU Load: Failed to open {path}: FILE NOT FOUND"
        if offset >= size:
            return 0, f"REU Load: Offset {offset} >= REU size {size}, skipping"
        chunk = self.files[path.casefold()][:size - offset]
        self.reu[offset:offset + len(chunk)] = chunk
        return len(chunk), f"REU Load: Loaded {len(chunk)} bytes to ${offset:6x} from {path}"

    def _save(self) -> tuple[int, str | None]:
        if self.config["RAM Expansion Unit"] == "Disabled":
            return -2, None
        path, offset, size = self._geometry()
        if offset >= size:
            return -3, f"REU Save: Offset {offset} >= REU size {size}, skipping"
        backup = (path[:path.rindex(".")] + ".bu").casefold()
        self.files.pop(backup, None)
        if path.casefold() in self.files:
            self.files[backup] = self.files.pop(path.casefold())
        if path.rpartition("/")[0].casefold() not in self.dirs:
            return -1, f"REU Save: Failed to open {path}: DIRECTORY NOT FOUND"
        chunk = bytes(self.reu[offset:size])[:self.save_limit]
        self.files[path.casefold()] = chunk
        return len(chunk), f"REU Save: Saved {len(chunk)} bytes from ${offset:6x} to {path}"

    def config_put_count(self) -> int:
        return len(self.config_puts)


@pytest.fixture
def rf(monkeypatch):
    """The module under test, its ``storage_*`` calls acting on the model."""
    import c64_test_harness.uci_reu_file as module

    state: dict = {"dev": None, "calls": []}

    def dev() -> _ReuDevice:
        return state["dev"]

    def list_dir(host, path):
        state["calls"].append(("list", path))
        if path.casefold() not in dev().dirs:
            raise FileNotFoundError(path)
        prefix = path.casefold() + "/"
        return [StorageEntry(dev().spelling.get(k, k)[len(prefix):], "file", len(v))
                for k, v in sorted(dev().files.items()) if k.startswith(prefix)]

    def get_file(host, path):
        state["calls"].append(("get", path))
        return dev().files[path.casefold()]

    def put_file(host, path, data):
        state["calls"].append(("put", path))
        if path.casefold() in dev().files:
            raise FileExistsError(path)
        dev().files[path.casefold()] = bytes(data)

    def delete_file(host, path):
        state["calls"].append(("delete", path))
        del dev().files[path.casefold()]

    monkeypatch.setattr(module, "storage_list_dir", list_dir)
    monkeypatch.setattr(module, "storage_get_file", get_file)
    monkeypatch.setattr(module, "storage_put_file", put_file)
    monkeypatch.setattr(module, "storage_delete_file", delete_file)
    module.model = state                                       # type: ignore[attr-defined]
    yield module
    del module.model                                           # type: ignore[attr-defined]


def _rig(rf, **kw):
    dev = _ReuDevice(**kw)
    rf.model["dev"] = dev
    return dev, _u64(dev)


PATHS = pytest.mark.parametrize("turbo", [False, True], ids=["plain", "turbo"])


# --------------------------------------------------------------------------- #
# The two commands                                                            #
# --------------------------------------------------------------------------- #

@PATHS
def test_save_sends_target_4_command_9_and_writes_the_reu_to_the_configured_file(
        sleeps, held, turbo):
    dev = _ReuDevice()
    dev.config[IMAGE] = PATH
    reply = u.uci_reu_save(_u64(dev), turbo_safe=turbo)
    assert dev.commands == [bytes([0x04, 0x09, 0, 0, 0])]
    assert dev.files[PATH.casefold()] == bytes(dev.reu)
    assert reply == u.UCIReuReply(
        0x09, "00,OK", 0x20000,
        "REU SAVE: SAVED 131072 BYTES FROM $     0 TO /USB1/H607/A.REU")
    assert dev.sent("POST") == 0
    fence = bytes(u._build_fence())
    assert (fence in bytes(dev.mem[0xC000:0xC200])) is turbo


@PATHS
def test_load_sends_command_8_and_reads_the_file_into_the_reu(sleeps, held, turbo):
    dev = _ReuDevice()
    dev.config[IMAGE] = PATH
    image = _pattern(0x20000, seed=99)
    dev.files[PATH.casefold()] = image
    reply = u.uci_reu_load(_u64(dev), turbo_safe=turbo)
    assert dev.commands == [bytes([0x04, 0x08, 0, 0, 0])]
    assert bytes(dev.reu) == image
    assert (reply.command, reply.status, reply.transferred) == (0x08, "00,OK", 0x20000)
    assert dev.sent("POST") == 0
    fence = bytes(u._build_fence())
    assert (fence in bytes(dev.mem[0xC000:0xC200])) is turbo


def test_the_builders_are_the_routines_the_wrappers_upload(sleeps, held):
    dev = _ReuDevice()
    dev.config[IMAGE] = PATH
    u.uci_reu_save(_u64(dev))
    code = u.build_reu_save()
    assert bytes(dev.mem[0xC000:0xC000 + len(code)]) == code
    assert u.build_reu_load() != code
    # The fenced routines end below the reply area at $C200.
    assert max(len(u.build_reu_load(turbo_safe=True)),
               len(u.build_reu_save(turbo_safe=True))) <= 0x200


def test_a_short_file_loads_what_it_holds_and_reports_that_count(sleeps, held):
    dev = _ReuDevice()
    dev.config[IMAGE] = PATH
    before = bytes(dev.reu)
    dev.files[PATH.casefold()] = b"\xa5" * 1000
    reply = u.uci_reu_load(_u64(dev))
    assert reply.transferred == 1000
    assert bytes(dev.reu) == b"\xa5" * 1000 + before[1000:]


def test_reu_disabled_raises_84_and_drops_text_left_by_an_earlier_command(sleeps, held):
    dev = _ReuDevice(old_firmware=True)
    dev.config[IMAGE] = PATH
    t = _u64(dev)
    u.uci_reu_save(t)                              # leaves its text in the buffer
    dev.config["RAM Expansion Unit"] = "Disabled"
    with pytest.raises(u.UCIReuError) as info:
        u.uci_reu_save(t)
    err = info.value
    assert (err.command, err.status, err.status_code, err.result, err.message) == (
        0x09, "84,REU NOT ENABLED", 84, -2, "")
    assert isinstance(err, u.UCIError)


def test_load_of_a_missing_file_raises_85_with_the_firmwares_text(sleeps, held):
    dev = _ReuDevice()
    dev.config[IMAGE] = PATH
    before = bytes(dev.reu)
    with pytest.raises(u.UCIReuError) as info:
        u.uci_reu_load(_u64(dev))
    err = info.value
    assert (err.command, err.status_code, err.result) == (0x08, 85, -1)
    assert err.message == "REU LOAD: FAILED TO OPEN /USB1/H607/A.REU: FILE NOT FOUND"
    assert bytes(dev.reu) == before


def test_save_with_the_offset_at_the_size_raises_86(sleeps, held):
    dev = _ReuDevice()
    dev.config[IMAGE] = PATH
    dev.config["REU Preload Offset"] = "128 KB"
    with pytest.raises(u.UCIReuError) as info:
        u.uci_reu_save(_u64(dev))
    assert (info.value.status_code, info.value.result) == (86, -3)
    assert dev.files == {}


def test_load_with_the_offset_at_the_size_is_ok_with_a_count_of_zero(sleeps, held):
    dev = _ReuDevice()
    dev.config[IMAGE] = PATH
    dev.config["REU Preload Offset"] = "128 KB"
    dev.files[PATH.casefold()] = b"x" * 10
    reply = u.uci_reu_load(_u64(dev))
    assert reply.status == "00,OK" and reply.transferred == 0


def test_an_ok_status_without_a_result_word_is_an_error_not_a_count(sleeps, held):
    dev = _ReuDevice()
    dev.config[IMAGE] = PATH
    # Three reply bytes are not a 32-bit result.
    dev.reu_command = lambda raw: (b"\x01\x02\x03", b"00,OK")  # type: ignore[method-assign]
    with pytest.raises(u.UCIReuError) as info:
        u.uci_reu_save(_u64(dev))
    assert info.value.result is None and info.value.status == "00,OK"


def test_a_failure_status_raises_whatever_the_result_word_says(sleeps, held):
    dev = _ReuDevice()
    dev.config[IMAGE] = PATH
    dev.reu_command = lambda raw: (  # type: ignore[method-assign]
        struct.pack("<i", 5) + b"X", b"21,UNKNOWN COMMAND")
    with pytest.raises(u.UCIReuError) as info:
        u.uci_reu_load(_u64(dev))
    assert (info.value.status_code, info.value.result, info.value.message) == (21, 5, "X")


@pytest.mark.parametrize("call", ["uci_reu_load", "uci_reu_save"])
def test_without_the_device_lock_nothing_is_sent(sleeps, call):
    dev = _ReuDevice()
    with pytest.raises(u.UCILockError):
        getattr(u, call)(_u64(dev))
    assert dev.calls == [] and dev.commands == []


def test_the_firmware_model_keeps_an_existing_target_as_bu(sleeps, held):
    # What reu_save_to_file's refusals protect: the old .bu is gone, the old
    # target has its name.
    dev = _ReuDevice()
    dev.config[IMAGE] = PATH
    dev.files[PATH.casefold()] = b"old target"
    dev.files[BACKUP.casefold()] = b"old backup"
    u.uci_reu_save(_u64(dev))
    assert dev.files[BACKUP.casefold()] == b"old target"
    assert dev.files[PATH.casefold()] == bytes(dev.reu)


# --------------------------------------------------------------------------- #
# reu_save_to_file                                                            #
# --------------------------------------------------------------------------- #

@PATHS
def test_save_to_file_returns_the_reu_restores_the_item_and_deletes_the_file(
        sleeps, held, rf, turbo):
    dev, t = _rig(rf)
    data = rf.reu_save_to_file(t, PATH, turbo_safe=turbo)
    assert data == bytes(dev.reu) and len(data) == 0x20000
    assert dev.image_at_command == [PATH]
    assert dev.config[IMAGE] == ENTRY_IMAGE
    assert dev.config_puts == [(IMAGE, PATH), (IMAGE, ENTRY_IMAGE)]
    assert dev.files == {}
    assert dev.sent("POST") == 0
    fence = bytes(u._build_fence())
    assert (fence in bytes(dev.mem[0xC000:0xC200])) is turbo


def test_save_to_file_keeps_the_file_when_asked(sleeps, held, rf):
    dev, t = _rig(rf)
    data = rf.reu_save_to_file(t, PATH, keep_file=True)
    assert dev.files == {PATH.casefold(): data}


@pytest.mark.parametrize("existing", [PATH, BACKUP, DIR + "/A.REU", DIR + "/A.BU"])
def test_save_to_file_refuses_when_the_target_or_its_backup_name_exists(
        sleeps, held, rf, existing):
    dev, t = _rig(rf)
    dev.files[existing.casefold()] = b"someone else's"
    dev.spelling[existing.casefold()] = existing   # listed in its own case
    with pytest.raises(FileExistsError):
        rf.reu_save_to_file(t, PATH)
    assert dev.files == {existing.casefold(): b"someone else's"}
    assert dev.commands == [] and dev.config_puts == []


@pytest.mark.parametrize("existing", [PATH, BACKUP])
def test_save_to_file_compares_its_own_path_without_regard_to_case(
        sleeps, held, rf, existing):
    dev, t = _rig(rf)
    dev.files[existing.casefold()] = b"someone else's"
    with pytest.raises(FileExistsError):
        rf.reu_save_to_file(t, DIR + "/A.REU")
    assert dev.commands == [] and dev.config_puts == []


def test_save_to_file_refuses_a_missing_directory_before_any_write(sleeps, held, rf):
    dev, t = _rig(rf)
    dev.dirs.clear()
    with pytest.raises(FileNotFoundError):
        rf.reu_save_to_file(t, PATH)
    assert dev.commands == [] and dev.config_puts == []


@pytest.mark.parametrize("path", [
    "/Temp/h607/a.reu",                 # the RAM disk
    "/Flash/h607/a.reu",                # the firmware's own volume
    "/USB1/a.reu",                      # a volume root
    "/USB1/h607/a",                     # no extension: backup name undefined
    "/USB1/h607/a.bu",                  # the backup name itself
    "/USB1/h607/a.BU",
    "/USB1/h607/" + "n" * 17 + ".reu",  # 32 characters: one over the item
    "/USB1/h607/ä.reu",
])
@pytest.mark.parametrize("call", ["save", "load"])
def test_an_unusable_path_is_refused_before_anything_is_sent(sleeps, held, rf, path, call):
    dev, t = _rig(rf)
    with pytest.raises(ValueError):
        if call == "save":
            rf.reu_save_to_file(t, path)
        else:
            rf.reu_load_from_file(t, path, b"\x01")
    assert dev.calls == [] and rf.model["calls"] == []


def test_a_31_character_path_is_accepted_and_reaches_the_firmware_whole(sleeps, held, rf):
    dev, t = _rig(rf)
    path = DIR + "/" + "n" * 16 + ".reu"
    assert len(path) == rf.REU_IMAGE_PATH_MAX == 31
    rf.reu_save_to_file(t, path)
    assert dev.image_at_command == [path]


@pytest.mark.parametrize("item,value", [
    ("RAM Expansion Unit", "Disabled"),
    ("RAM Expansion Unit", "GeoRAM Mode"),
    ("REU Preload Offset", "128 KB"),
    ("REU Size", "3 MB"),
])
@pytest.mark.parametrize("call", ["save", "load"])
def test_a_configuration_the_transfer_cannot_use_is_refused_before_any_write(
        sleeps, held, rf, item, value, call):
    dev, t = _rig(rf)
    dev.config[item] = value
    with pytest.raises(rf.Ultimate64ReuFileError):
        if call == "save":
            rf.reu_save_to_file(t, PATH)
        else:
            rf.reu_load_from_file(t, PATH, b"\x01")
    assert dev.commands == [] and dev.config_puts == [] and rf.model["calls"] == []
    assert dev.sent("PUT") == 0


@pytest.mark.parametrize("call", ["save", "load"])
def test_the_pair_needs_the_device_lock_before_anything_is_read(sleeps, rf, call):
    dev, t = _rig(rf)
    with pytest.raises(u.UCILockError):
        if call == "save":
            rf.reu_save_to_file(t, PATH)
        else:
            rf.reu_load_from_file(t, PATH, b"\x01")
    assert dev.calls == [] and rf.model["calls"] == []


def test_save_to_file_puts_the_item_back_when_the_firmware_fails(sleeps, held, rf):
    dev, t = _rig(rf)
    real_save = dev._save
    dev._save = lambda: (dev.dirs.clear(), real_save())[1]  # the directory goes away
    with pytest.raises(u.UCIReuError) as info:
        rf.reu_save_to_file(t, PATH)
    assert info.value.status_code == 85
    assert dev.config[IMAGE] == ENTRY_IMAGE
    assert ("get", PATH) not in rf.model["calls"]


def test_save_to_file_rejects_a_count_that_is_not_the_reu_size_and_leaves_the_file(
        sleeps, held, rf):
    dev, t = _rig(rf)
    dev.save_limit = 0x1000
    with pytest.raises(rf.Ultimate64ReuFileError, match="reports 4096 bytes saved"):
        rf.reu_save_to_file(t, PATH)
    assert ("get", PATH) not in rf.model["calls"]
    assert len(dev.files[PATH.casefold()]) == 0x1000
    assert dev.config[IMAGE] == ENTRY_IMAGE


def test_save_to_file_rejects_a_fetched_file_of_another_length(sleeps, held, rf, monkeypatch):
    dev, t = _rig(rf)
    monkeypatch.setattr(rf, "storage_get_file", lambda host, path: b"short")
    with pytest.raises(rf.Ultimate64ReuFileError, match="read back 5 bytes"):
        rf.reu_save_to_file(t, PATH)
    assert PATH.casefold() in dev.files            # not deleted


def test_a_value_the_item_did_not_take_stops_before_the_command(sleeps, held, rf):
    dev, t = _rig(rf)
    real = dev.__call__

    def lossy(method, path, **kw):
        out = real(method, path, **kw)
        if method == "PUT" and path.startswith("/v1/configs/") and dev.config[IMAGE] == PATH:
            dev.config[IMAGE] = PATH[:-1] + "*"
        return out

    t.client._request = lossy
    with pytest.raises(Ultimate64Error):
        rf.reu_save_to_file(t, PATH)
    assert dev.commands == []
    assert dev.config[IMAGE] == ENTRY_IMAGE


def test_a_failed_put_back_after_a_good_transfer_is_raised(sleeps, held, rf):
    dev, t = _rig(rf)
    dev.fail_put_number = 2
    with pytest.raises(rf.Ultimate64ReuFileError, match="not put back"):
        rf.reu_save_to_file(t, PATH)
    assert dev.config[IMAGE] == PATH


def test_a_failed_put_back_does_not_replace_the_firmwares_error(sleeps, held, rf):
    dev, t = _rig(rf)
    dev.fail_put_number = 2
    dev.config["REU Size"] = "128 KB"
    real_save = dev._save
    dev._save = lambda: (dev.dirs.clear(), real_save())[1]
    with pytest.raises(u.UCIReuError):
        rf.reu_save_to_file(t, PATH)
    assert dev.config_put_count() == 2             # the put-back was attempted


def test_save_to_file_after_a_timeout_neither_fetches_nor_deletes(
        held, rf, monkeypatch):
    monkeypatch.setattr(u, "_TIMEOUT_RESET_SETTLE", 0.0)
    monkeypatch.setattr(u, "_POLL_INTERVAL", 0.01)
    dev, t = _rig(rf, runs=False)
    with pytest.raises(HarnessTimeout):
        rf.reu_save_to_file(t, PATH, timeout=0.2)
    assert rf.model["calls"] == [("list", DIR)]
    assert dev.config[IMAGE] == ENTRY_IMAGE
    assert ("PUT", "/v1/machine:reset") in dev.calls


# --------------------------------------------------------------------------- #
# reu_load_from_file                                                          #
# --------------------------------------------------------------------------- #

@PATHS
def test_load_from_file_fills_the_reu_restores_the_item_and_deletes_the_file(
        sleeps, held, rf, turbo):
    dev, t = _rig(rf)
    image = _pattern(0x20000, seed=7)
    reply = rf.reu_load_from_file(t, PATH, image, turbo_safe=turbo)
    assert bytes(dev.reu) == image
    assert reply.transferred == 0x20000 and reply.command == 0x08
    assert dev.image_at_command == [PATH]
    assert dev.config_puts == [(IMAGE, PATH), (IMAGE, ENTRY_IMAGE)]
    assert dev.files == {}
    assert dev.sent("POST") == 0


def test_load_from_file_with_short_data_leaves_the_rest_of_the_reu(sleeps, held, rf):
    dev, t = _rig(rf)
    before = bytes(dev.reu)
    reply = rf.reu_load_from_file(t, PATH, bytearray(b"\x5a" * 300), keep_file=True)
    assert reply.transferred == 300
    assert bytes(dev.reu) == b"\x5a" * 300 + before[300:]
    assert dev.files == {PATH.casefold(): b"\x5a" * 300}


def test_load_from_file_refuses_data_longer_than_the_reu_before_any_write(sleeps, held, rf):
    dev, t = _rig(rf)
    with pytest.raises(rf.Ultimate64ReuFileError, match="131073"):
        rf.reu_load_from_file(t, PATH, bytes(0x20001))
    assert rf.model["calls"] == [] and dev.config_puts == [] and dev.commands == []


@pytest.mark.parametrize("data", [b"", "text", None])
def test_load_from_file_refuses_data_that_is_empty_or_not_bytes(sleeps, held, rf, data):
    dev, t = _rig(rf)
    with pytest.raises(ValueError):
        rf.reu_load_from_file(t, PATH, data)
    assert dev.calls == [] and rf.model["calls"] == []


def test_load_from_file_does_not_touch_an_existing_file(sleeps, held, rf):
    dev, t = _rig(rf)
    dev.files[PATH.casefold()] = b"someone else's"
    before = bytes(dev.reu)
    with pytest.raises(FileExistsError):
        rf.reu_load_from_file(t, PATH, b"\x01\x02")
    assert dev.files == {PATH.casefold(): b"someone else's"}
    assert bytes(dev.reu) == before and dev.commands == [] and dev.config_puts == []


def test_load_from_file_rejects_a_partial_load_and_cleans_up(sleeps, held, rf):
    dev, t = _rig(rf)
    real_load = dev._load

    def stopped():                                 # a load ended early: still 00,OK
        n, said = real_load()
        return n - 16, said

    dev._load = stopped
    with pytest.raises(rf.Ultimate64ReuFileError, match="284 bytes loaded of 300"):
        rf.reu_load_from_file(t, PATH, b"\x11" * 300)
    assert dev.files == {} and dev.config[IMAGE] == ENTRY_IMAGE


def test_load_from_file_deletes_its_file_when_the_firmware_fails(sleeps, held, rf):
    dev, t = _rig(rf)
    dev._load = lambda: (-1, "REU Load: Failed to open x: DISK ERROR")
    with pytest.raises(u.UCIReuError):
        rf.reu_load_from_file(t, PATH, b"\x11" * 300)
    assert dev.files == {} and dev.config[IMAGE] == ENTRY_IMAGE
    with pytest.raises(u.UCIReuError):
        rf.reu_load_from_file(t, PATH, b"\x11" * 300, keep_file=True)
    assert list(dev.files) == [PATH.casefold()]


def test_load_from_file_after_a_timeout_leaves_the_file_in_place(held, rf, monkeypatch):
    monkeypatch.setattr(u, "_TIMEOUT_RESET_SETTLE", 0.0)
    monkeypatch.setattr(u, "_POLL_INTERVAL", 0.01)
    dev, t = _rig(rf, runs=False)
    with pytest.raises(HarnessTimeout):
        rf.reu_load_from_file(t, PATH, b"\x11" * 300, timeout=0.2)
    assert dev.files == {PATH.casefold(): b"\x11" * 300}
    assert dev.config[IMAGE] == ENTRY_IMAGE


def test_reu_backup_path_cuts_at_the_last_dot(rf):
    assert rf.reu_backup_path("/USB1/d.x/a.b.reu") == "/USB1/d.x/a.b.bu"
