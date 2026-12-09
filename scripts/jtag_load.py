#!/usr/bin/env python3
"""Volatile application loads on the C64 Ultimate over its P5 JTAG header, and its software power cycle.

Nothing here writes the device's flash. A JTAG load reprograms the FPGA from a .bit and places a raw application
image (``ultimate.bin``, linked at 0x30000) in DRAM; the bootloader in the new bitstream finds the magic at 0xFFF8
and jumps to it. The flashed firmware comes back on the next power cycle. Between two loads no power cycle is
needed: every load starts with JPROGRAM.

Design: docs/design/jtag_recovery.md (branch design/flashing-and-jtag). Adapter: an ESP32 running esp-jtag; its
kit's ``host/esp_recover.py`` is imported, not copied, from ``$ESP_JTAG_DIR``. The telnet power cycle uses the
1541ultimate e2e telnet driver from ``$C64U_TESTS_DIR`` (a checkout's ``tests/`` folder). Neither has a default.

Library use (a test script looping over N images)::

    from jtag_load import jtag_load, power_cycle
    for img in images:
        rec = jtag_load(C64U_HOST, img.bit, img.bin, bit_sha256=img.bit_sha, app_sha256=img.bin_sha,
                        expect_git_hash=img.hash, record_path="runs/loads.jsonl")
        run_tests(...)
    power_cycle(C64U_HOST, expect_git_hash=FLASHED_HASH)   # back to the flashed image

Each call takes the device's DeviceLock (``allow_nested=True``, so a caller may hold it across the loop) and then
the adapter's own lock. Safety gates, in order: device bound to an adapter (in the local bench.toml; see the
comment above device_table); file SHA-256 equal to the caller's (files are copied first and the copies are hashed
and loaded); the .bit's IDCODE is an XC7A50T; the device (if it
answers) is the bound unique_id and a C64U-class product; the live IDCODE equals the .bit's (checked before the FPGA
is touched); user ID 0xDEAD1541 after the load; then /v1/info must come back with the bound unique_id and, when
given, the expected git hash.

CLI::

    jtag_load.py idcode     HOST                  IDCODE only (pins driven, nothing written)
    jtag_load.py probe      HOST                  IDCODE + user-block ID of the RUNNING bitstream, no load
    jtag_load.py load       HOST --bit F --bin F --bit-sha256 H --bin-sha256 H [--expect-hash G] [--dry-run]
    jtag_load.py power-cycle HOST [--expect-hash G] [--dry-run]
    jtag_load.py extract    APP OUT               DRAM image from a one-record ultimate.app; prints its SHA-256
    jtag_load.py scan-u64e  HOST                  U64E (Cyclone V) chain: IDCODEs, IR length, SLD hub; read-only
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# C64_HARNESS_SRC: run against another harness tree (e.g. a lane's branch with extra client features); default = ours.
sys.path.insert(0, os.environ.get("C64_HARNESS_SRC") or str(HERE.parent / "src"))

from c64_test_harness.backends.device_lock import (  # noqa: E402
    DeviceLock, held_by_this_process_in_any_dir, normalize_device_host, resolve_lock_timeout)

sys.path.insert(0, str(HERE))
from _u64_host import (  # noqa: E402
    DeviceLockNotHeldError, LockShellClaimError, bound_device_id, lock_shell_holds, require_device_lock)
from _bench_bindings import BenchBindingError, bench_table  # noqa: E402



def _env_dir(var: str, what: str) -> Path:
    """The directory named by the environment variable *var*; refused when unset or not a directory."""
    value = os.environ.get(var)
    if not value:
        raise JtagLoadError("setup", f"{var} is not set: point it at {what}")
    path = Path(value).expanduser()
    if not path.is_dir():
        raise JtagLoadError("setup", f"{var}={value} is not a directory: point it at {what}")
    return path

# One kit, wired to one device. The binding is local configuration, never in this public repo (the unique_id is
# serial-derived): the device's table in bench.toml (scripts/_bench_bindings.py), keyed by the /v1/info unique_id
# that the alias map (devices.toml) folds the host to (the DeviceLock key is uid-<lowercase>):
#
#     [devices.<unique_id>]
#     jtag_adapter_location = "<USB location>"    # pyserial list_ports .location of the esp-jtag adapter
#     jtag_adapter_baud = 921600
#     jtag_scan_only = true                       # only for a device the kit may scan (scan-u64e) but never load
#
# A table with both jtag_adapter_* keys and no jtag_scan_only = true binds the device for loads and the power cycle;
# a table with jtag_scan_only = true and both keys enables only the read-only chain scan. Anything else is refused.
# The adapter is selected by its USB LOCATION, never by the /dev name: CP2102 bridges all report serial "0001", and
# macOS swaps /dev/cu.usbserial-N names between two CP2102s on replug (2026-11-08: the B&K 880 LCR meter's CP2102
# and this adapter swapped names). JTAG_USB_LOCATION overrides the table's location; JTAG_PORT, if set, must name the
# same port as the location or the run is refused. The adapter lock is keyed by the location.
# The esp-jtag handshake (_open) and the IDCODE pre-gate (0362c093) stay as the second and third checks.


def device_table(uid: str) -> dict:
    """The device's bindings from bench.toml ({} if it has no table there); a missing or broken file is a
    JtagLoadError("binding")."""
    try:
        return bench_table(uid)
    except BenchBindingError as e:
        raise JtagLoadError("binding", str(e)) from None


def adapter_binding(uid: str, *, scan: bool = False) -> dict:
    """{"location", "lock", "baud"} of the adapter bound to *uid* in bench.toml, for a load (default) or for the
    chain scan (scan=True); refuse (JtagLoadError "binding") when the table does not bind it for that use."""
    t = device_table(uid)
    use = "chain scan" if scan else "JTAG load"
    if (t.get("jtag_scan_only") is True) != scan:
        raise JtagLoadError("binding", f"device {uid} is not enabled for the {use} (bench.toml: jtag_scan_only = "
                            f"{'true is required' if scan else 'true forbids a load'})")
    if "jtag_adapter_location" not in t or "jtag_adapter_baud" not in t:
        raise JtagLoadError("binding", f"no JTAG adapter is bound to device {uid} for the {use} (bench.toml needs "
                            "jtag_adapter_location and jtag_adapter_baud in its table)")
    location = os.environ.get("JTAG_USB_LOCATION") or t["jtag_adapter_location"]
    return {"location": location, "lock": "jtag-adapter-usb-" + location, "baud": str(t["jtag_adapter_baud"])}


DUP_SERIAL_WARNED = False   # set when resolve_port raised the duplicate-CP210x warning (recorded per load)
DARK_MESSAGE = "FPGA programmed, no application loaded: device dark, re-run jtag_load"


def is_link_error(esp, e: BaseException) -> bool:
    """True for the esp-jtag adapter link/transport error (sequence desync, timeout, bad CRC), never for our gates."""
    cls = getattr(esp, "LinkError", None)
    return isinstance(cls, type) and isinstance(e, cls)


def require_pyserial() -> None:
    """Refuse (JtagLoadError "adapter") unless pyserial imports. Needs no device and no lock: callers that will go
    on to find the adapter by USB location run it first, so a missing module is found before any lock (#591)."""
    try:
        from serial.tools import list_ports  # noqa: F401
    except ImportError as e:
        raise JtagLoadError("adapter", f"pyserial is needed to find the JTAG adapter by USB location ({e})") from None


def resolve_port(location: str, comports=None) -> str:
    """The one /dev/cu.* serial port at USB `location`; refuse (JtagLoadError) on none, several, or a JTAG_PORT that
    names a different port."""
    if comports is None:
        require_pyserial()
        from serial.tools import list_ports
        comports = list_ports.comports()
    comports = list(comports)
    same_serial = {p.device for p in comports if getattr(p, "vid", None) == 0x10C4
                   and getattr(p, "serial_number", None) == "0001" and str(p.device).startswith("/dev/cu.")}
    if len(same_serial) > 1:   # CP2102 clones share serial "0001" (ours reads lock 0x02, not reprogrammable, 11-09)
        global DUP_SERIAL_WARNED
        DUP_SERIAL_WARNED = True
        print(f"jtag_load WARNING: {len(same_serial)} CP210x ports report serial 0001 ({sorted(same_serial)}); "
              f"selecting by USB location {location} only", file=sys.stderr)
    hits = sorted({p.device for p in comports if p.location == location and str(p.device).startswith("/dev/cu.")})
    if len(hits) != 1:
        raise JtagLoadError("adapter", f"{len(hits)} serial ports at USB location {location}: {hits}; refusing "
                            "(set JTAG_USB_LOCATION after checking which port is the esp-jtag adapter)")
    env = os.environ.get("JTAG_PORT")
    if env and env != hits[0]:
        raise JtagLoadError("adapter", f"JTAG_PORT={env}, but the adapter at USB location {location} is {hits[0]}; "
                            "refusing (the names swap on replug)")
    return hits[0]


def adapter_for(uid: str, comports=None) -> dict:
    """adapter_binding(uid) with "port" resolved from its USB location."""
    a = adapter_binding(uid)
    a["port"] = resolve_port(a["location"], comports)
    return a
PRODUCTS = ("C64 Ultimate", "Ultimate 64-II")   # U64 == 2 builds; the dev app reports "Ultimate 64-II"
XC7A50T = 0x0362C093
EXPECT_USERID = 0xDEAD1541


class JtagLoadError(RuntimeError):
    def __init__(self, stage: str, message: str):
        super().__init__(f"[{stage}] {message}")
        self.stage = stage


def _log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def esp_module():
    """Import esp_recover from the esp-jtag kit ($ESP_JTAG_DIR)."""
    host_dir = _env_dir("ESP_JTAG_DIR", "the esp-jtag kit (the folder that holds host/esp_recover.py)") / "host"
    if str(host_dir) not in sys.path:
        sys.path.insert(0, str(host_dir))
    return importlib.import_module("esp_recover")


def bound_uid(host: str) -> str:
    """The unique_id the host's lock key names, if an adapter is bound to it; else refuse."""
    uid = bound_device_id(host, normalize=normalize_device_host)
    if uid is None:
        raise JtagLoadError("binding", f"{host} is not in devices.toml, so it has no unique_id to bind an adapter to")
    adapter_binding(uid)                    # refuses a device whose bench.toml table binds no adapter for loads
    return uid


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pin_files(bit: Path, app: Path, bit_sha256: str, app_sha256: str, workdir: Path) -> tuple[Path, Path]:
    """Copy both files into workdir, hash the COPIES, refuse unless they equal the caller's hashes."""
    out = []
    for src, want, name in ((Path(bit), bit_sha256, "fpga.bit"), (Path(app), app_sha256, "ultimate.bin")):
        if not want or len(want) != 64:
            raise JtagLoadError("hash", f"no SHA-256 given for {src}; every load is pinned")
        dst = Path(workdir) / name
        shutil.copyfile(src, dst)
        got = sha256(dst)
        if got != want.lower():
            raise JtagLoadError("hash", f"{src}: SHA-256 {got} is not the pinned {want.lower()}")
        out.append(dst)
    return out[0], out[1]


def payload_from_app(app: Path, out: Path) -> str:
    """Write the DRAM image of a single-record ``ultimate.app`` (hex2bin records {load, length, start}) to out.

    This is byte for byte what the flash bootloader copies, which ``ultimate.bin`` (objcopy) is not quite: objcopy
    fills alignment gaps with 0x00 where hex2bin writes 0xFF. Refuses anything but one record loaded at 0x30000.
    Returns the SHA-256 of out.
    """
    import struct
    data = Path(app).read_bytes()
    load, length, start = struct.unpack("<3I", data[:12])
    if load != 0x30000 or start != 0x30000 or len(data) != 12 + length:
        raise JtagLoadError("app", f"{app}: not one record at 0x30000 (load {load:#x}, start {start:#x}, "
                            f"length {length:#x}, file {len(data) - 12:#x} after the header)")
    Path(out).write_bytes(data[12:])
    return sha256(Path(out))


def _client(host: str, timeout: float = 5.0):
    require_device_lock(host, normalize=normalize_device_host)   # every caller holds jl._Locked or a lock shell
    from c64_test_harness.backends.ultimate64_client import Ultimate64Client
    return Ultimate64Client(host, password=os.environ.get("U64_PASS"), timeout=timeout)


def try_info(host: str, client_factory=_client) -> dict | None:
    try:
        return client_factory(host).get_info()
    except (DeviceLockNotHeldError, LockShellClaimError):
        raise                               # a refusal is not "the device does not answer"
    except Exception:
        return None


def check_identity(info: dict, uid: str, products=PRODUCTS) -> None:
    if str(info.get("unique_id", "")).upper() != uid:
        raise JtagLoadError("identity", f"device answers with unique_id {info.get('unique_id')!r}, bound is {uid}")
    if info.get("product") not in products:
        raise JtagLoadError("identity", f"product {info.get('product')!r} is not one of {list(products)}")


def check_git_hash(expect_git_hash) -> str:
    h = str(expect_git_hash or "").lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", h):
        raise JtagLoadError("hash", f"expected git hash {expect_git_hash!r}: give at least 7 hex digits")
    return h


def hash_matches(reported, expect: str) -> bool:
    """/v1/info reports `git rev-parse --short HEAD` (9 digits here); match on the common prefix."""
    r = str(reported or "").lower()
    n = min(len(r), len(expect))
    return n >= 7 and r[:n] == expect[:n]


def wait_info(host: str, uid: str, expect_git_hash: str | None, timeout: float, client_factory=_client,
              sleep=None, clock=None, products=PRODUCTS) -> dict:
    """Poll /v1/info until it answers with the bound unique_id (and the expected hash, if given).

    The "network" error on timeout carries ``last_info``: None when nothing answered during the wait, else the last
    answer (the bound device, on another hash), so a caller can tell a silent board from a running one."""
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    expect = check_git_hash(expect_git_hash) if expect_git_hash is not None else None
    end = clock() + timeout
    last = None
    while clock() < end:
        info = try_info(host, client_factory)
        if info is not None:
            last = info
            check_identity(info, uid, products)
            if expect is None or hash_matches(info.get("git_commit_hash"), expect):
                return info
        sleep(2.0)
    err = JtagLoadError("network", f"no /v1/info with the expected identity within {timeout:.0f} s; last {last!r}")
    err.last_info = last
    raise err


def _open(esp, adapter: dict, tck: int = 1_000_000, timeout_ms: int = 10_000):
    ns = argparse.Namespace(port=adapter["port"], baud=adapter.get("baud", "auto"), tck=tck, timeout_ms=timeout_ms)
    link = esp.open_link(ns)
    try:
        ident = str(getattr(link, "info", {}).get("ident", ""))
        if not ident.startswith("esp-jtag"):
            raise JtagLoadError("adapter", f"{adapter['port']} answers as {ident!r}, not esp-jtag")
        return link, esp.open_jtag(link, ns)
    except BaseException:
        link.ser.close()
        raise


class _Locked:
    """DeviceLock(host) then the adapter lock; released in reverse order."""

    def __init__(self, host: str, adapter: dict, lock_timeout: float, lock_factory=DeviceLock):
        self.dev = lock_factory(host, allow_nested=True)
        self.ad = lock_factory(adapter["lock"]) if adapter else None
        self.host, self.timeout = host, lock_timeout

    def __enter__(self):
        # This process's own hold is joined (allow_nested) whatever the environment says: a lock shell that calls
        # in-process has exported its own PID, which is no ancestor. Else a lock shell (C64U_LOCK_PID, an
        # ancestor) may hold the DeviceLock, and nothing is taken here.
        if not held_by_this_process_in_any_dir(self.host) and _held_by_lock_shell(self.host):
            self.dev = None
        elif not self.dev.acquire(timeout=self.timeout):
            raise JtagLoadError("lock", f"DeviceLock({self.host}) not acquired within {self.timeout:.0f} s")
        if self.ad is not None and not self.ad.acquire(timeout=resolve_lock_timeout(None, default=30.0)):
            if self.dev is not None:
                self.dev.release()
            raise JtagLoadError("lock", "the JTAG adapter is in use by another process")
        return self

    def __exit__(self, *exc):
        if self.ad is not None:
            self.ad.release()
        if self.dev is not None:
            self.dev.release()
        return False


def _held_by_lock_shell(host: str) -> bool:
    """True when C64U_LOCK_PID is set for this host and that process, an ancestor of this one, holds its
    DeviceLock (docs/device_locking.md, "Lock shells").

    The check is _u64_host.lock_shell_holds, shared with require_device_lock; a stale claim stays a
    JtagLoadError("lock") here."""
    try:
        return lock_shell_holds(host, normalize=normalize_device_host)
    except LockShellClaimError as e:
        raise JtagLoadError("lock", str(e)) from None


TDI_PATTERN = [1, 0, 1, 1, 0, 0, 1, 0, 1, 1, 1, 0, 0, 0, 1, 0, 0, 1]


def bypass_ok(jtag) -> bool:
    """TDI -> TDO through the 1-bit BYPASS register: the pattern must come back one clock late.

    IDCODE needs only TCK/TMS/TDO, so it passes with TDI (P5 pin 9) loose; a user-block read then reads garbage and
    would be misread as "this bitstream has no user block". Nothing but BYPASS is selected; no user logic is touched.
    """
    jtag.reset()
    jtag.write_ir(0x3F, 6)                  # BYPASS on the 7-series (IR all ones)
    jtag.change_state("shift_dr")
    out = jtag.shift_register(TDI_PATTERN + [0])
    jtag.go_idle()
    jtag.reset()
    return list(out[1:]) == TDI_PATTERN


def read_ids(host: str, *, user_block: bool = False, lock_timeout: float = 600, esp=None,
             lock_factory=DeviceLock, log=_log) -> dict:
    """IDCODE (and, with user_block, the user-block ID of the RUNNING bitstream). No load, no memory write.

    The user-block read writes the block's own 5-bit instruction register (selects the ID register) and shifts 32
    bits out of it; it does not reset the CPU or touch DRAM. It is what settles whether a bitstream carries the
    JTAG user block (IR 5/6 memory writes) before any load is attempted with it.
    """
    esp = esp or esp_module()
    adapter = adapter_for(bound_uid(host))
    with _Locked(host, adapter, lock_timeout, lock_factory):
        link, jtag = _open(esp, adapter)
        try:
            rec = esp.Recover(jtag, log=log)
            jtag.reset()
            idcode = rec.read_id()
            jtag.sync()
            out = {"idcode": f"{idcode:08x}", "xilinx": (idcode & 0xFFF) == 0x093}
            if out["xilinx"]:
                out["tdi_ok"] = bypass_ok(jtag)
                jtag.sync()
            if user_block and out.get("tdi_ok"):
                out["user_id"] = f"{rec.user_read_id():08x}"
                jtag.sync()
        finally:
            jtag.close()
            link.ser.close()
    return out


# ---- U64E (Altera Cyclone V) chain scan: read-only, no load, no SVF ----------------------------------------------
# The scan is enabled for a device whose bench.toml table sets jtag_scan_only = true (never loaded with this kit).
ALTERA_USER1, ALTERA_USER0, ALTERA_IR_LEN = 0x00E, 0x00C, 10


def ir_length(jtag, flood: int = 64) -> int:
    """Total IR length of the chain: flood Shift-IR with ones, then a single zero; count until it reaches TDO.

    The zero is followed by ones again, so what Update-IR latches is all ones = BYPASS on every device: no
    instruction other than BYPASS is ever selected (on Cyclone V a stray 0x001 would be PULSE_NCONFIG).
    """
    jtag.reset()
    jtag.change_state("shift_ir")
    bits = [1] * flood + [0] + [1] * flood
    out = jtag.shift_register(bits)
    jtag.go_idle()
    jtag.reset()
    for k in range(flood, len(out)):
        if out[k] == 0:
            return k - flood
    return -1


def idcodes(jtag, n: int = 4) -> list:
    """The DR after Test-Logic-Reset is IDCODE (32 bits, LSB 1) or BYPASS (1 bit, 0) per device."""
    jtag.reset()
    v = jtag.read_dr(32 * n)
    jtag.reset()
    out, i = [], 0
    while i < 32 * n:
        if (v >> i) & 1:
            code = (v >> i) & 0xFFFFFFFF
            if code == 0xFFFFFFFF:
                break
            out.append(code)
            i += 32
        else:
            i += 1
    return out


def sld_hub_info(jtag) -> dict:
    """Altera SLD hub enumeration (as Quartus/jtagconfig and OpenOCD's or1k vjtag code do): IR USER1 with a zero
    virtual IR (hub address 0, HUB_INFO), then IR USER0 and eight 4-bit DR reads per 32-bit word, LSB nibble first:
    the hub word, then one word per node. Read-only on the user logic. Single-device chain assumed (checked first)."""
    def word():
        w = 0
        for i in range(8):
            w |= (jtag.read_dr(4) & 0xF) << (4 * i)
        return w
    jtag.reset()
    jtag.write_ir(ALTERA_USER1, ALTERA_IR_LEN)
    jtag.write_dr(0, 64)
    jtag.write_ir(ALTERA_USER0, ALTERA_IR_LEN)
    hub = word()
    info = {"hub_raw": f"{hub:08x}", "vir_width": hub & 0xFF, "manufacturer": f"{(hub >> 8) & 0x7FF:03x}",
            "nodes": (hub >> 19) & 0xFF, "hub_version": (hub >> 27) & 0x1F, "node_list": []}
    if info["manufacturer"] == "06e" and 0 < info["nodes"] <= 16:
        for _ in range(info["nodes"]):
            n = word()
            info["node_list"].append({"raw": f"{n:08x}", "instance": n & 0xFF, "manufacturer": f"{(n >> 8) & 0x7FF:03x}",
                                      "node_id": (n >> 19) & 0xFF, "version": (n >> 27) & 0x1F})
    jtag.reset()
    jtag.write_ir(0x3FF, ALTERA_IR_LEN)    # leave BYPASS selected
    jtag.reset()
    return info


def scan_u64e(host: str, *, lock_timeout: float = 600, esp=None, lock_factory=DeviceLock, client_factory=_client,
              log=_log) -> dict:
    """Read-only chain scan of the U64E FPGA over the ESP32 adapter: IDCODEs, IR length, SLD hub and nodes."""
    esp = esp or esp_module()
    uid = bound_device_id(host, normalize=normalize_device_host)
    if uid is None:
        raise JtagLoadError("binding", f"{host} is not in devices.toml, so the chain scan is not enabled for it")
    adapter = adapter_binding(uid, scan=True)
    adapter["port"] = resolve_port(adapter["location"])
    with _Locked(host, adapter, lock_timeout, lock_factory):
        info = try_info(host, client_factory)      # never drive pins into an unpowered FPGA (back-feed)
        if not info or str(info.get("unique_id", "")).upper() != uid:
            raise JtagLoadError("power", f"{host} does not answer as {uid}: is the U64E on? Pins not driven.")
        link, jtag = _open(esp, adapter)
        try:
            out = {"idcodes": [f"{c:08x}" for c in idcodes(jtag)], "ir_length": ir_length(jtag)}
            altera = [c for c in out["idcodes"] if c.endswith("0dd")]
            out["altera"] = bool(altera)
            if len(out["idcodes"]) == 1 and altera and out["ir_length"] == ALTERA_IR_LEN:
                out["sld_hub"] = sld_hub_info(jtag)
            jtag.sync()
        finally:
            jtag.close()
            link.ser.close()
    log(f"U64E chain scan: {out}")
    return out


def jtag_load(host: str, bit, app, *, bit_sha256: str, app_sha256: str, expect_git_hash: str,
              lock_timeout: float = 600, net_timeout: float = 180, record_path=None, dry_run: bool = False,
              esp=None, lock_factory=DeviceLock, client_factory=_client, log=_log, cold: bool | None = None) -> dict:
    """Load bit + app into the bound C64U over JTAG; return a record of what was loaded and what came back.

    cold (DEFAULT, standing rule 2026-11-08): the CPU is held in reset from right after the FPGA load until the app
    and the boot magic are written, so the flashed app never runs first. The old "warm" path (Recover.run: the CPU
    runs the flashed app for 1 s, then reset/upload/unreset) left stale neorv32 I-cache lines that the new image then
    executed (C64U boot panics that were loader artifacts). Warm only with cold=False or JTAG_LOAD_WARM=1."""
    if cold is None:
        cold = os.environ.get("JTAG_LOAD_WARM") != "1"
    esp = esp or esp_module()
    uid = bound_uid(host)
    global DUP_SERIAL_WARNED
    DUP_SERIAL_WARNED = False
    adapter = adapter_for(uid)
    expect_git_hash = check_git_hash(expect_git_hash)
    rec = {"t0": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": host, "uid": uid, "adapter": adapter["port"],
           "bit": str(bit), "bin": str(app), "bit_sha256": bit_sha256.lower(), "bin_sha256": app_sha256.lower(),
           "expect_git_hash": expect_git_hash, "dry_run": dry_run, "cold": cold,
           "dup_cp210x_serial_warning": DUP_SERIAL_WARNED, "link_errors": [], "retries": 0}
    try:
        with tempfile.TemporaryDirectory(prefix="jtag_load-") as td:
            pbit, papp = pin_files(Path(bit), Path(app), bit_sha256, app_sha256, Path(td))
            want_id = esp.bit_idcode(str(pbit))
            rec["bit_idcode"] = f"{want_id:08x}"
            if not esp.idcode_matches(want_id, XC7A50T):
                raise JtagLoadError("bit", f"the .bit is for IDCODE {want_id:08x}, not the C64U's XC7A50T")
            if not Path(adapter["port"]).exists():
                raise JtagLoadError("adapter", f"{adapter['port']} is not present")
            if dry_run:
                rec["result"] = "dry-run ok"
                return rec
            with _Locked(host, adapter, lock_timeout, lock_factory):
                pre = try_info(host, client_factory)
                rec["pre_info"] = pre
                if pre is not None:
                    check_identity(pre, uid)
                log(f"JTAG load {Path(bit).name} + {Path(app).name} into {uid} ({host})")
                t0 = time.monotonic()
                state = {"programmed": False}

                def attempt():
                    """One whole load from JPROGRAM; reopens the adapter link each time."""
                    state["programmed"] = False
                    link, jtag = _open(esp, adapter)
                    try:
                        loader = esp.Recover(jtag, log=log)

                        def idcode_ok(idcode):          # before the FPGA is touched
                            rec["idcode"] = f"{idcode:08x}"
                            if not esp.idcode_matches(idcode, want_id):
                                raise JtagLoadError("idcode", f"live IDCODE {idcode:08x} is not the .bit's {want_id:08x}"
                                                    " (P5 unwired or the C64U off?); nothing was loaded")
                            if not bypass_ok(jtag):
                                raise JtagLoadError("tdi", "TDI->TDO through BYPASS failed (P5 pin 9 loose?); "
                                                    "nothing was loaded")
                            if not cold:
                                state["programmed"] = True    # run() programs right after this gate
                        if cold:                        # Recover.run without the 1 s warm run of the flashed app
                            jtag.reset()
                            idcode_ok(loader.read_id())
                            state["programmed"] = True
                            loader.load_fpga(str(pbit))
                            loader.user_set_outputs(0x80)                  # CPU in reset before it fetches anything
                            loader.user_upload(str(papp), 0x30000)
                            loader.user_write_memory(0xFFF8, struct.pack("<LL", 0x30000, 0x1571BABE))
                            loader.user_set_outputs(0x00)                  # unreset to the boot loader
                            loader.user_read_id()
                        else:
                            log("WARM load (JTAG_LOAD_WARM / cold=False): the flashed app runs 1 s first; stale I-cache risk")
                            loader.run(str(pbit), str(papp), idcode_ok=idcode_ok)
                        jtag.link.drain()
                        rec["tck_cycles"] = getattr(jtag, "clock_count", None)
                        return loader
                    finally:
                        jtag.close()
                        link.ser.close()

                for n in (0, 1):
                    try:
                        loader = attempt()
                        break
                    except Exception as e:
                        if not state["programmed"]:
                            raise              # nothing was touched: gates and early failures stay as they were
                        link_err = is_link_error(esp, e)
                        if link_err:
                            rec["link_errors"].append({"attempt": n + 1, "error": f"{type(e).__name__}: {e}"})
                        if link_err and n == 0:
                            rec["retries"] = 1
                            log(f"LinkError after programming started ({e}); retrying the whole load once from JPROGRAM")
                            continue
                        rec["dark"] = DARK_MESSAGE
                        print(DARK_MESSAGE, file=sys.stderr, flush=True)
                        raise
                rec["load_s"] = round(time.monotonic() - t0, 1)
                rec["user_id"] = f"{loader.user_id:08x}" if loader.user_id is not None else None
                if loader.user_id != EXPECT_USERID:
                    raise JtagLoadError("userid", f"user ID {rec['user_id']} after the load, expected "
                                        f"{EXPECT_USERID:08x}: the image did not come up. Power cycle the C64U.")
                info = wait_info(host, uid, expect_git_hash, net_timeout, client_factory)
                rec["info"] = info
                rec["up_s"] = round(time.monotonic() - t0, 1)
                rec["result"] = "ok"
                log(f"up: {info.get('git_commit_hash')} {info.get('product')} after {rec['up_s']} s")
                return rec
    except Exception as e:
        rec["result"] = "error"
        rec["error"] = str(e)
        raise
    finally:
        if record_path:
            with open(record_path, "a") as f:
                f.write(json.dumps(rec, default=str) + "\n")


def power_cycle(host: str, *, expect_git_hash: str | None = None, lock_timeout: float = 600,
                down_timeout: float = 60, up_timeout: float = 240, dry_run: bool = False,
                lock_factory=DeviceLock, client_factory=_client, browser_factory=None,
                sleep=None, clock=None, log=_log) -> dict:
    """C64U regulator power cycle from the telnet menu: C64 Machine > Power Cycle (U64 == 2 only).

    rehearse_power_cycle() walks the same path and leaves without ENTER.

    Firmware path: c64_subsys.cc MENU_C64_POWERCYCLE -> wifi_machine_reboot() -> u64ctrl cmd_reboot (regulators
    off, 2 s, on). The FPGA reconfigures from flash, so this is also the way back from a JTAG-loaded image.
    """
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    uid = bound_uid(host)
    rec = {"t0": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": host, "uid": uid, "action": "power_cycle"}
    if browser_factory is None:
        browser_factory = _telnet_browser
    if dry_run:                     # no device I/O: binding checked above; the telnet driver must import
        if browser_factory is _telnet_browser:
            _telnet_imports()
        rec["result"] = "dry-run ok"
        return rec
    with _Locked(host, {}, lock_timeout, lock_factory):
        pre = client_factory(host).get_info()
        check_identity(pre, uid)
        rec["pre_info"] = pre
        b = browser_factory(host)
        log(f"telnet menu: C64 Machine > Power Cycle on {uid}")
        activate_task_item(b, "C64 Machine", "Power Cycle")
        # Proof of the cycle: the hash changes to the flashed one (a JTAG image never survives a power cycle). Only
        # when the hash before already equals the expected one is a REST drop needed, and one missed poll is
        # enough, since the action itself was confirmed on screen. The REST gap of a C64U cycle is ~12 s.
        same = expect_git_hash is None or hash_matches(pre.get("git_commit_hash"), check_git_hash(expect_git_hash))
        if same:
            end = clock() + down_timeout
            while try_info(host, client_factory) is not None:
                if clock() > end:
                    raise JtagLoadError("power", f"REST still answers {down_timeout:.0f} s after Power Cycle")
                sleep(0.5)
        rec["info"] = wait_info(host, uid, expect_git_hash, up_timeout, client_factory, sleep, clock)
        rec["result"] = "ok"
        return rec


def _label(x: str) -> str:
    return x.split("||", 1)[0].strip()


# Message popups with only an Ok button that a fresh boot can leave for the first UI session (UserInterface::
# postMessage). "SID changed. Please review settings" comes from u64_config.cc whenever the SID store is stale, e.g. after a
# config reset or on the first boot of a JTAG/RAM-loaded app; over telnet it hides the menus until answered. Only
# these are answered: a question popup (Yes/No, "Save changes to Flash?") is never touched.
KNOWN_MESSAGE_POPUPS = ("SID changed", "Please review settings")


def clear_message_popups(b, attempts: int = 3, log=None) -> int:
    """Answer known Ok-only message popups with 'o' (UIPopup's Ok hotkey). Returns how many were answered."""
    n = 0
    for _ in range(attempts):
        try:
            scr = b.screen()
        except Exception:
            return n
        if not any(m in scr for m in KNOWN_MESSAGE_POPUPS) or ("Yes" in scr and "No" in scr):
            return n
        if log:
            log("telnet: answering a message popup with Ok: " + next(m for m in KNOWN_MESSAGE_POPUPS if m in scr))
        b.press_popup_button("o")
        n += 1
    return n


def activate_task_item(b, category: str, item: str, rehearse: bool = False) -> None:
    """Task menu > category > item, with the item's highlight READ BACK before ENTER.

    The upstream choose_overlay_item quick-seeks by first letter, and in "C64 Machine" that lands on "Power OFF"
    first; it does not verify the highlight over telnet. Here the category is chosen with it (a wrong category only
    opens another submenu, which then lacks the item), and the item is reached with select_framed_entry, which walks
    one row at a time and reads the highlighted text back. After the final ENTER only the socket is closed: the
    browser's own close() navigates home with 1 s timeouts per key, which outlasts the REST drop being watched for.
    On any refusal before ENTER the menus are escaped and the browser closed normally.
    """
    done = False
    try:
        clear_message_popups(b)
        cats = b.open_task_menu()
        if not cats:                    # a popup posted while we looked, or a lost key: answer it and retry once
            b.press("ESC")
            clear_message_popups(b)
            cats = b.open_task_menu()
        if category not in [_label(c) for c in cats]:
            raise JtagLoadError("menu", f"task menu has no {category!r}: {cats}")
        before = b.rows()
        b.choose_overlay_item(cats, category)
        items = b.wait_for_overlay(before)
        if item not in [_label(i) for i in items]:
            raise JtagLoadError("menu", f"{category!r} has no {item!r}: {items}")
        _frame, text = b.select_framed_entry(item)
        if _label(text.split("  ")[0]) != item:
            raise JtagLoadError("menu", f"highlight reads {text!r}, not {item!r}")
        if rehearse:                # navigation proven; leave without activating (the finally ESCapes)
            return
        b.press("ENTER")
        done = True
    finally:
        if done:
            try:
                b.backend.close()
            except Exception:
                pass
        else:
            for _ in range(3):
                try:
                    b.press("ESC")
                except Exception:
                    break
            try:
                b.close()
            except Exception:
                pass


def rehearse_power_cycle(host: str, *, lock_timeout: float = 600, lock_factory=DeviceLock, client_factory=_client,
                         browser_factory=None) -> None:
    """Navigate to the highlighted C64 Machine > Power Cycle and ESCape: proves the menu path, presses no ENTER on it."""
    uid = bound_uid(host)
    with _Locked(host, {}, lock_timeout, lock_factory):
        check_identity(client_factory(host).get_info(), uid)
        activate_task_item((browser_factory or _telnet_browser)(host), "C64 Machine", "Power Cycle", rehearse=True)


def _telnet_imports():
    tests = _env_dir("C64U_TESTS_DIR", "the tests/ folder of a 1541ultimate checkout (it holds e2e/lib)")
    for p in (tests, tests / "e2e" / "lib"):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    from backend import MODE_TELNET
    from ui_backend import make_browser
    return MODE_TELNET, make_browser


def _telnet_browser(host: str):
    """The upstream e2e telnet UI driver (tests/e2e/lib), used only under our DeviceLock."""
    require_device_lock(host, normalize=normalize_device_host)   # a UI session on the shared device's menu
    mode, make_browser = _telnet_imports()
    return make_browser(mode, host, telnet_width=60)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("idcode", "probe", "load", "power-cycle", "scan-u64e"):
        p = sub.add_parser(name)
        p.add_argument("host")
        p.add_argument("--lock-timeout", type=float, default=600)
        if name in ("load", "power-cycle"):
            p.add_argument("--expect-hash", required=(name == "load"), default=None,
                           help="git_commit_hash /v1/info must report afterwards (7+ hex digits)")
            p.add_argument("--dry-run", action="store_true", help="all checks that need no device I/O")
            p.add_argument("--record", default=None, help="append a JSON line per action here")
        if name == "load":
            p.add_argument("--bit", required=True)
            p.add_argument("--bin", required=True)
            p.add_argument("--bit-sha256", required=True)
            p.add_argument("--bin-sha256", required=True)
            p.add_argument("--net-timeout", type=float, default=180)
    ex = sub.add_parser("extract")
    ex.add_argument("app")
    ex.add_argument("out")
    a = ap.parse_args(argv)
    if a.cmd == "extract":
        print(payload_from_app(Path(a.app), Path(a.out)))
        return 0
    try:
        if a.cmd == "scan-u64e":
            out = scan_u64e(a.host, lock_timeout=a.lock_timeout)
        elif a.cmd in ("idcode", "probe"):
            out = read_ids(a.host, user_block=a.cmd == "probe", lock_timeout=a.lock_timeout)
        elif a.cmd == "load":
            out = jtag_load(a.host, a.bit, a.bin, bit_sha256=a.bit_sha256, app_sha256=a.bin_sha256,
                            expect_git_hash=a.expect_hash, lock_timeout=a.lock_timeout, net_timeout=a.net_timeout,
                            record_path=a.record, dry_run=a.dry_run)
        else:
            out = power_cycle(a.host, expect_git_hash=a.expect_hash, lock_timeout=a.lock_timeout, dry_run=a.dry_run)
            if a.record:
                with open(a.record, "a") as f:
                    f.write(json.dumps(out, default=str) + "\n")
    except Exception as e:          # JtagLoadError, LinkError, upstream Failure, OSError...
        print(f"FAIL {type(e).__name__}: {e}", file=sys.stderr)
        if getattr(a, "record", None) and a.cmd == "power-cycle":
            with open(a.record, "a") as f:
                f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "action": "power_cycle",
                                    "host": a.host, "result": "error", "error": f"{type(e).__name__}: {e}"}) + "\n")
        return 2
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
