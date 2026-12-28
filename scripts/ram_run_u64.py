#!/usr/bin/env python3
"""Run an Ultimate 64 (Elite) application from RAM, without writing flash: the "Run Update" path.

The image is a RAM-run ``.u64`` (built by a RAM-run build tool, ``tools/make_ramrun.py``, which is not published: it wraps the app's
``ultimate.app`` plus ``ramrun_stub.S``). "Run Update" on a ``.u64`` (``filetype_u2p.cc`` load_format_0) copies each
record to its load address and jumps; the stub silences the running app's DMA, copies the app to 0x0 and starts it.
Nothing is written to flash. The flashed app comes back only with a power cycle (the U64E has no software one).

The device must be bound: ``ram_run = true`` in its table of the local bench.toml (_bench_bindings.py), checked
before anything else. Next, before any lock, client or upload: the file must be a RAM-run image (check_ramrun_image).
"Run Update" on a plain update.u64 flashes the device; on 2026-11-13 a plain image passed here by mistake flashed a
U64E.

The DeviceLock may already be held by the caller (#582). A driver that holds it in this process and calls
``ram_run()`` joins that hold (``allow_nested``) and leaves it held. Under a lock shell (``C64U_LOCK_PID``, an
ancestor that is the lockfile's holder; docs/device_locking.md, "Lock shells") no lock is taken, and the FTP storage
helpers and the Remote Menu driver accept the same verified shell. A claim that does not hold (another holder, not an
ancestor) is refused first, before the identity read and the upload. A shell bound to another device covers nothing
here: ram_run then takes this device's lock itself.

Steps, all under the device's DeviceLock: identity check (bound unique_id, product "Ultimate 64 Elite"); pinned
SHA-256 of the image; FTP put to a USB volume through the harness storage helpers (they refuse /Temp); telnet menu
through the harness's Remote Menu driver (ultimate64_remote_menu.py): browse to the exact path, context menu, "Run
Update", one ENTER; the proof that the firmware restarted into the image (below); the file is deleted again.

The restart proof. A device that reports another git hash before the load is proven by the hash change: /v1/info must
then report the expected one, and no config item is read or written. A device that already reports the expected hash
(several images built from one commit), or none, is proven by a RAM-only config marker (#570): one config item
(MARKER_CATEGORY / MARKER_ITEM, a margin of the virtual printer) is set to another value before the Run Update and
never saved. A restarted firmware reads its config from flash again, so the item then reads its flash value (proof
"marker"); an item still reading the marker means NOT RESTARTED, an error. The item must be at its flash value before
the script touches it: REST cannot read flash without loading it over RAM, so the compiled default stands in for it
(the bench keeps factory defaults in flash), and an item that differs from its default refuses the load before any
write, as does a device without the item. So this proof needs the default in flash: a non-default margin saved there is
not supported. A run that ends without the proof puts the item back and says so, in up to PUT_BACK_TRIES tries, writing
only after /v1/info has named the bound device; a device that does not answer cannot be written, and reads its flash
value after its next restart.

    ram_run_u64.py run HOST IMAGE --sha256 H --expect-hash G [--volume USB1] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import jtag_load as jl  # noqa: E402

PRODUCTS = ("Ultimate 64 Elite", "Ultimate 64")

# The restart marker (#570). An integer item of the virtual printer: it only shapes printed pages, the printer is off
# by default, and every recorded device generation lists its category. The marker is one BELOW the flash value: a
# larger top margin can make the firmware shrink "Page height" too (IecPrinter::effectuate_settings), which putting
# the margin back would not undo.
MARKER_CATEGORY = "Printer Settings"
MARKER_ITEM = "Page top margin (default is 5)"
PUT_BACK_TRIES = 3


def bound_u64(host: str) -> str:
    """The unique_id of *host* if its bench.toml table (_bench_bindings.py) enables this path: ``ram_run = true``,
    set only for a device this was reviewed for (the id is serial-derived, so the binding is local config). Else
    refuse, as for a missing or broken bench.toml."""
    uid = jl.bound_device_id(host, normalize=jl.normalize_device_host)
    if uid is None or jl.device_table(uid).get("ram_run") is not True:
        raise jl.JtagLoadError("binding", f"{host} is not a device this RAM-run path is enabled for "
                               "(its bench.toml table needs ram_run = true)")
    return uid


# tools/make_ramrun.py (a RAM-run build tool, not published): the stub at __updater_start, the app staged 0x1000
# above it, and "RAMR" as the first word of the stub's ramrun_params block (ramrun_stub.S:68-73), which make_ramrun.py
# finds with rfind and fills with source, destination, length, entry.
RAMRUN_STUB_ADDR = 0x03000000
RAMRUN_STAGE_ADDR = 0x03001000
RAMRUN_MAGIC = 0x524D4152


def check_ramrun_image(data: bytes) -> None:
    """Refuse anything but a RAM-run file: "Run Update" on a plain update.u64 FLASHES the device.

    The records are parsed by the harness's own format-0 reader (``inspect_update_image``, ultimate64_firmware_flash.py),
    which also enforces the loader's rules: complete records, word-aligned lengths between records, and after the last
    one only its hex2bin padding (0-3 bytes). On top of that, exactly what make_ramrun.py writes: two records, the
    application at the staging address with start 0, then the stub at its own address with start = that address; the
    stub's ramrun_params block ("RAMR" magic, then source, destination, length, entry) names the staged record.
    """
    from c64_test_harness.backends.ultimate64_firmware_flash import inspect_update_image
    try:
        recs = inspect_update_image(data).records
    except ValueError as e:
        raise jl.JtagLoadError("image", f"not a RAM-run file: {e}") from None
    shape = [(hex(load), length, hex(start)) for load, length, start in recs]
    if (len(recs) != 2 or recs[0][0] != RAMRUN_STAGE_ADDR or recs[0][2] != 0
            or recs[1][0] != RAMRUN_STUB_ADDR or recs[1][2] != RAMRUN_STUB_ADDR):
        raise jl.JtagLoadError("image", f"not a RAM-run file (expected the app at {RAMRUN_STAGE_ADDR:#x} with start 0, "
                               f"then the stub at {RAMRUN_STUB_ADDR:#x} starting there; got {shape}): a plain update "
                               "image would flash")
    off = 12 + recs[0][1] + 12
    payload = data[off:off + recs[1][1]]
    pos = payload.rfind(struct.pack("<I", RAMRUN_MAGIC))
    if pos < 0 or pos + 20 > len(payload):
        raise jl.JtagLoadError("image", "not a RAM-run file: the stub record has no RAMR parameter block")
    source, _dest, length, entry = struct.unpack_from("<IIII", payload, pos + 4)
    if source != recs[0][0] or length != recs[0][1] or not entry:
        raise jl.JtagLoadError("image", f"not a RAM-run file: the stub's parameters (source {source:#x}, length "
                               f"{length}, entry {entry:#x}) do not describe the staged record {shape[0]}")


def _menu(host: str):
    from c64_test_harness.backends.ultimate64_remote_menu import Ultimate64RemoteMenu
    return Ultimate64RemoteMenu(host)


def run_update_ramrun(menu, path: str, data: bytes, log=jl._log) -> tuple[str, ...]:
    """Choose "Run Update" on the RAM-run image at *path*: one ENTER, no wait for anything after it.

    The driver's own ``run_update`` is for flashing: it requires ``confirm_device_powers_off`` and then waits for the
    application to stop answering telnet, which a RAM image that boots straight back need not show. This takes the
    driver's steps up to the ENTER instead (a session at the root, the exact path paged to with a check that every
    key moved the cursor, the context menu, the highlight read back onto "Run Update") and leaves the proof of a
    restart to the caller's REST checks. *data* is what was uploaded to *path*; it is checked here as well as at
    ram_run's entry, so this skip of the power-off wait can never be reached with a plain update image.
    Returns the context menu's labels. Driver refusals before the ENTER are raised as ``JtagLoadError("menu")``.
    """
    check_ramrun_image(data)
    # Uses the driver's private _open, _navigate, _open_menu, _highlight and _Session.send/drain/close (no public API).
    from c64_test_harness.backends.ultimate64_remote_menu import Ultimate64RemoteMenuError
    try:
        sess = menu._open("Run Update (RAM-run)")
    except Ultimate64RemoteMenuError as e:
        raise jl.JtagLoadError("menu", f"{type(e).__name__}: {e}") from e
    try:
        try:
            menu._navigate(sess, path)
            menu._open_menu(sess, path)
            box = menu._highlight(sess, "Run Update", path)
        except Ultimate64RemoteMenuError as e:
            raise jl.JtagLoadError("menu", f"{type(e).__name__}: {e}") from e
        log(f"telnet menu: Run Update on {path}")
        sess.send("ENTER")          # once; never resent, and a menu is never closed with a key
        try:                        # read what the ENTER drew before closing, as the upstream browser's press did
            sess.drain(expect=True)
        except Exception:           # the application may be gone already; the REST checks decide
            pass
        return box.labels
    finally:
        sess.close()


def hash_known(reported) -> bool:
    """Whether /v1/info reported a git hash at all (7+ hex digits)."""
    return re.fullmatch(r"[0-9a-fA-F]{7,40}", str(reported or "").strip()) is not None


def marker_values(client) -> tuple[int, int]:
    """(flash value, marker value) of the marker item; one bodyless GET. Refuses (``JtagLoadError("marker")``) a
    device that lacks the item, and an item that differs from its flash value (its default, see the module doc)."""
    try:
        item = client.get_config_item(MARKER_CATEGORY, MARKER_ITEM)
        current, default = (int(item[k]) for k in ("current", "default"))
    except Exception as e:
        raise jl.JtagLoadError("marker", f"cannot read the marker item {MARKER_CATEGORY!r} / {MARKER_ITEM!r} "
                               f"({type(e).__name__}: {e}). A load onto a device already reporting this git hash, or "
                               "none, is proven by that item; nothing was written or uploaded") from e
    if current != default:
        raise jl.JtagLoadError("marker", f"{MARKER_CATEGORY!r} / {MARKER_ITEM!r} reads {current}, not its default "
                               f"{default}, so it cannot serve as the restart marker: this proof needs the default in "
                               "RAM and in flash. If the change is unsaved, set the item to its default or reload flash; "
                               "a non-default margin saved to flash is not supported. Nothing was written or uploaded")
    return current, current - 1        # the default is 5 and the minimum 0


def _read_marker(host: str, client_factory) -> int | None:
    """The marker item's value, or None when it cannot be read (a device that is restarting)."""
    try:
        return int(client_factory(host).get_config_item(MARKER_CATEGORY, MARKER_ITEM)["current"])
    except Exception:
        return None


def wait_marker_cleared(host: str, uid: str, expect_git_hash: str, flash: int, marker: int, timeout: float,
                        client_factory, sleep, clock) -> dict:
    """Poll until the marker item reads its flash value again (the firmware restarted) and /v1/info reports the
    expected hash; return that /v1/info. The old application keeps answering, marker and all, while it reads the
    file, so only the timeout can say NOT RESTARTED, and only when the last poll still read the marker. *flash* is the
    item's default: a device whose flash held another value would read that after a restart and be reported here as not
    restarted or not proven, never as restarted."""
    end = clock() + timeout
    info = value = None
    while clock() < end:
        info, value = jl.try_info(host, client_factory), None
        if info is not None:
            jl.check_identity(info, uid, PRODUCTS)
            value = _read_marker(host, client_factory)
            if value == flash and jl.hash_matches(info.get("git_commit_hash"), expect_git_hash):
                return info
        sleep(2.0)
    if value == marker:
        raise jl.JtagLoadError("restart", f"NOT RESTARTED: {MARKER_ITEM!r} still reads the marker {marker} after "
                               f"{timeout:.0f} s (this takes flash to hold the default {flash}; a flash holding "
                               f"{marker} would read the same after a restart)")
    if value == flash:
        raise jl.JtagLoadError("network", f"the firmware restarted but reports git hash "
                               f"{info.get('git_commit_hash')!r}, not {expect_git_hash}")
    if value is not None:
        raise jl.JtagLoadError("restart", f"{MARKER_ITEM!r} reads {value}, neither the marker {marker} nor the default "
                               f"{flash}: a restart is not proven (a flash holding another margin would read so)")
    raise jl.JtagLoadError("network", f"the marker item could not be read within {timeout:.0f} s: a restart is not "
                           "proven")


def put_marker_back(host: str, uid: str, flash: int, marker: int, client_factory, sleep) -> str:
    """Put the marker item back to its flash value after a run without proof; returns what happened, never raises
    for a device failure. Writes only after /v1/info has named the bound device, and only over the marker or an
    unreadable item. A try that fails is repeated, PUT_BACK_TRIES in all, each one identifying the device again."""
    status, wrote = "", False      # wrote: a PUT of the flash value went out, answered or not
    for attempt in range(PUT_BACK_TRIES):
        if attempt:
            sleep(2.0)
        try:
            info = jl.try_info(host, client_factory)
            if info is None:
                status = (f"NOT put back to {flash}: the device did not identify itself, so nothing was written to it; "
                          f"it may read the marker {marker} until the next restart")
                continue
            if str(info.get("unique_id", "")).upper() != uid:
                return "NOT put back: another device answers at this address, so nothing was written to it"
            now = _read_marker(host, client_factory)
            if now == flash:
                return f"put back to {flash}" if wrote else f"reads its flash value {flash}; nothing to put back"
            if now is not None and now != marker:
                return f"reads {now}, which this run did not write: left as it is"
            wrote = True
            client_factory(host).set_config_item(MARKER_CATEGORY, MARKER_ITEM, str(flash), verify=True)
            return f"put back to {flash}"
        except Exception as e:
            status = f"NOT put back to {flash} ({e!r}); it may read the marker {marker} until the next restart"
    return status


def ram_run(host: str, image, *, sha256: str, expect_git_hash: str, volume: str = "USB1", stem: str | None = None,
            lock_timeout: float = 600, down_timeout: float = 60, up_timeout: float = 180, dry_run: bool = False,
            lock_factory=jl.DeviceLock, client_factory=jl._client, menu_factory=_menu, storage=None,
            sleep=None, clock=None, log=jl._log) -> dict:
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    uid = bound_u64(host)
    data = Path(image).read_bytes()
    check_ramrun_image(data)
    got = jl.hashlib.sha256(data).hexdigest()
    if not sha256 or got != sha256.lower():
        raise jl.JtagLoadError("hash", f"{image}: SHA-256 {got} is not the pinned {sha256}")
    expect_git_hash = jl.check_git_hash(expect_git_hash)
    stem = stem or ("rr" + expect_git_hash[:6])
    if not stem.isalnum() or len(stem) > 8:
        raise jl.JtagLoadError("name", f"stem {stem!r}: use up to 8 letters/digits (an 8.3 name the listing shows whole)")
    remote = f"/{volume}/{stem}.u64"
    rec = {"t0": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": host, "uid": uid, "image": str(image),
           "sha256": got, "remote": remote, "expect_git_hash": expect_git_hash, "action": "ram_run"}
    if storage is None:
        from c64_test_harness.backends import ultimate64_storage as storage
    if dry_run:
        rec["result"] = "dry-run ok"
        return rec
    with jl._Locked(host, {}, lock_timeout, lock_factory):      # the lock, or a refused lock-shell claim, first
        pre = client_factory(host).get_info()
        jl.check_identity(pre, uid, PRODUCTS)
        rec["pre_info"] = pre
        # A hash that changes proves the restart; with the same or no hash before, the marker has to (#570).
        before = pre.get("git_commit_hash")
        by_marker = not hash_known(before) or jl.hash_matches(before, expect_git_hash)
        flash = marker = None
        if by_marker:
            flash, marker = marker_values(client_factory(host))     # refuses before the upload, the first write
            rec["marker"] = {"category": MARKER_CATEGORY, "item": MARKER_ITEM, "flash_value": flash,
                             "marker_value": marker}
        storage.storage_put_file(host, remote, data, overwrite=True)
        marking = False
        try:
            if by_marker:
                marking = True          # before the PUT: one whose reply is lost may still have been applied
                client_factory(host).set_config_item(MARKER_CATEGORY, MARKER_ITEM, str(marker), verify=True)
            rec["menu"] = list(run_update_ramrun(menu_factory(host), remote, data, log))
            # The wait covers the old app reading the file (down_timeout) and the new one booting (up_timeout).
            if by_marker:
                rec["info"] = wait_marker_cleared(host, uid, expect_git_hash, flash, marker,
                                                  down_timeout + up_timeout, client_factory, sleep, clock)
            else:
                rec["info"] = jl.wait_info(host, uid, expect_git_hash, down_timeout + up_timeout, client_factory,
                                           sleep, clock, PRODUCTS)
        except BaseException as e:      # an interrupt too: the marker does not stay behind
            if marking:
                status = put_marker_back(host, uid, flash, marker, client_factory, sleep)
                e.ram_run_marker = status
                if isinstance(e, jl.JtagLoadError):
                    e.args = (f"{e} [marker: {status}]",)
                log(f"restart marker {MARKER_ITEM!r}: {status}")
            raise
        finally:
            try:
                storage.storage_delete_file(host, remote, missing_ok=True)
            except Exception as e:          # a device that did not come back cannot be cleaned up; say so
                rec["cleanup_error"] = repr(e)
        rec["restart_proof"] = "marker" if by_marker else "hash-change"
        rec["result"] = "ok"
        return rec


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run")
    p.add_argument("host")
    p.add_argument("image")
    p.add_argument("--sha256", required=True)
    p.add_argument("--expect-hash", required=True)
    p.add_argument("--volume", default="USB1")
    p.add_argument("--stem", default=None)
    p.add_argument("--lock-timeout", type=float, default=600)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--record", default=None)
    a = ap.parse_args(argv)
    try:
        out = ram_run(a.host, a.image, sha256=a.sha256, expect_git_hash=a.expect_hash, volume=a.volume, stem=a.stem,
                      lock_timeout=a.lock_timeout, dry_run=a.dry_run)
    except Exception as e:          # JtagLoadError, upstream Failure, storage and socket errors
        print(f"FAIL {type(e).__name__}: {e}", file=sys.stderr)
        line = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "action": "ram_run", "host": a.host,
                "image": a.image, "result": "error", "error": f"{type(e).__name__}: {e}"}
        status = getattr(e, "ram_run_marker", None)
        if status:
            line["marker"] = status
            print(f"marker: {status}", file=sys.stderr)
        if a.record:
            with open(a.record, "a") as f:
                f.write(json.dumps(line) + "\n")
        return 2
    if a.record:
        with open(a.record, "a") as f:
            f.write(json.dumps(out, default=str) + "\n")
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
