"""The REU as a file on an Ultimate's storage, and back (issue #607).

:func:`reu_save_to_file` has the firmware write the REU to a file and fetches
it; :func:`reu_load_from_file` puts a file on the device and has the firmware
read it into the REU. Both drive the UCI control target's ``SAVE_REU`` /
``LOAD_REU`` (:func:`~c64_test_harness.uci_network.uci_reu_save`,
:func:`~c64_test_harness.uci_network.uci_reu_load`) and move the file with
the ``storage_*`` helpers.

Everything here is built from the firmware source (GideonZ/1541ultimate
upstream master 9709c50b2: ``control_target.cc:349-382``,
``reu_preloader.cc:82-179``, ``c64.cc:167-171``, ``config.cc:862-874``,
``pattern.cc:276``) and tested against a model of that reading.

**Run on:** an Ultimate 64 Elite running unmodified upstream GideonZ/1541ultimate master 9709c50b2 (it reports 3.15a), 2026-11-30, n=2 runs
of ``tests/test_uci_reu_file_live.py``, 3 passed and none skipped each time.
With a 128 KB REU, a save came back equal to the staging-window extract and
to the patterns stashed in the REU, a 128 KB load read back equal through
the extract, and a disabled REU answered status ``84``. The firmware opened
the path as the caller gave it (case-insensitive resolution of the volume
name was not tested). Later (issue #607 comments, 2026-12-18/19) on an
Ultimate 64 Elite and on C64 Ultimate hardware over WiFi, both 3.15a
development builds based on upstream master: the live module again (3 passed
each), and a sweep of every REU size from 128 KB to 16 MB, save and load,
with times (see :func:`reu_file_timeout`). **Not run or not measured:**
firmware as released (v3.15 / v3.15a as shipped) or the ``u64ii`` branch; a
non-zero ``REU Preload Offset``; a hidden file found by ``MLST`` on a device;
the 8.3-alias reading; the ``.bu`` rename with an existing target (the pair
refuses that case); the timeout and interrupt paths; a password-protected
device.

:func:`extract_reu_via_file` builds the REU extract on the pair, and
``extract_reu_contents`` / ``Snapshot`` use it by default on Ultimate
hardware for a REU of at least :data:`REU_FILE_AUTO_MIN_BYTES` (512 KB; the
default is by measured speed, below it staging is faster), falling back to the
staging window when a prerequisite does not hold.

What the source says, and what follows from it here:

* **The command carries no path, offset or length.** The firmware opens the
  path in the ``REU Preload Image`` item of ``C64 and Cartridge Settings``.
  So each call writes that item (a bodyless config PUT, read back) and
  writes the value it read at entry back afterwards, whatever happened in
  between. The change is in memory only; nothing is saved to flash.
* **That item holds 31 characters** (``c64.cc:170``); a longer value is cut
  to 31 with a ``*`` in the last place. A path over
  :data:`REU_IMAGE_PATH_MAX` characters is refused before anything is sent.
* **The transfer starts at** ``REU Preload Offset`` **and runs to** ``REU
  Size``. Both calls refuse unless the offset reads ``0 KB``, so the file is
  the whole REU from its first byte. They do not write that item.
* **The REU must be enabled** (``RAM Expansion Unit`` = ``Enabled``; the
  firmware answers ``84`` otherwise). Refused here from the config read,
  before the image item is written. Nothing here enables the REU or the
  Command Interface: :func:`~c64_test_harness.backends.ultimate64_helpers.set_reu`
  and :func:`~c64_test_harness.uci_network.enable_uci` are the caller's.
* **A save first deletes** ``<name>.bu`` **and renames an existing target to
  it.** :func:`reu_save_to_file` refuses when the target or that ``.bu``
  name (:func:`reu_backup_path`) exists, so that it does not delete or
  rename a file it did not create. Each name is asked for with ``MLST``, as
  ``storage_put_file`` does: a directory listing would not do, because it
  leaves out hidden files and the firmware's delete and rename do not
  (``filemanager.cc:587-588``, ``file_system.cc:97-112`` at 9709c50b2).
  ``MLST`` matches a name without regard to ASCII case. The name must have
  an extension other than ``.bu``, which keeps the backup name a different
  file in the same directory, and must not contain ``~``.
  **Residual:** a name that is the 8.3 short-name alias of another file.
  ``MLST`` does not find a file through its alias, and neither do the
  firmware's delete and rename, which resolve long names the same way
  (``filemanager.cc`` ``delete_file_impl`` / ``rename_impl`` ->
  ``walk_path``, ``file_system.cc:106-108``), so the other file is neither
  deleted nor renamed. Only the create reaches FatFs by name, and it is
  opened with ``FA_CREATE_NEW`` (``reu_preloader.cc:161``), for which
  FatFs answers "exists": the save fails with status ``85``. At worst, on
  a FatFs that ignored that flag, the other file would be overwritten.
  Source-read, not measured. The ``~`` refusal is extra caution on top
  (FatFs numbers its aliases ``~N``). A file another party creates between
  the check and the command is not seen either.
* **The firmware creates no directory**, and neither do these: the
  directory must exist. The path is the caller's; there is no default.
* **A load reads what the file holds.** A file shorter than the REU leaves
  the rest of the REU as it was; :func:`reu_load_from_file` refuses data
  longer than the REU (the firmware would cut it off silently) and checks
  that the count the firmware reports is the length it put.
* ``REU Preload`` **is not read.** It is a separate item (default
  ``Disabled``). When it was ``Enabled`` at power-on and its volume had not
  appeared yet, the firmware's preload task loads whatever ``REU Preload
  Image`` names at the moment that volume is mounted
  (``reu_preloader.cc:20-29``, ``:57-74``); a mount inside one of these
  calls would load the call's file.

Rules: the ``storage_*`` rules (``DeviceLock`` held, never ``/Temp`` or
``/Flash``, FTP File Service already enabled) and the rules of
:func:`~c64_test_harness.uci_network.uci_control_command` (Command Interface
enabled, BASIC prompt, no disk or tape I/O in progress). ``/Temp`` cost on
leak-prone firmware: zero. The routine goes through ``transport.write_memory``
(query-string PUTs), the config reads and writes carry no body, and the file
moves over FTP, which writes straight to the named volume.
"""
from __future__ import annotations

import logging
import secrets
import time
import warnings

from .backends.ultimate64 import Ultimate64Transport
from .backends.ultimate64_client import Ultimate64Error
from .backends.ultimate64_helpers import CAT_CART, _unwrap
from .backends.ultimate64_schema import _REU_SIZE_BYTES
from .backends.ultimate64_storage import (
    DEFAULT_STORAGE_FTP_TIMEOUT,
    _check_path,
    _kind,
    _resolve_volume,
    _session,
    _walk,
    storage_delete_file,
    storage_get_file,
    storage_list_dir,
    storage_mkdir,
    storage_put_file,
    storage_rmdir,
    storage_writable_volumes,
)
from .backends.ultimate64_temp_gc import DEFAULT_FTP_PORT
from .memory_policy import MemoryPolicyError
from .transport import C64Transport
from .uci_network import (
    REU_FILE_TIMEOUT,
    _CODE_ADDR,
    _ERROR_ADDR,
    _SENTINEL_ADDR,
    build_reu_save,
    UCILockError,
    UCIError,
    UCIReuReply,
    _require_device_lock,
    uci_reu_load,
    uci_reu_save,
)

__all__ = [
    "REU_EXTRACT_DIR",
    "REU_IMAGE_ITEM",
    "REU_IMAGE_PATH_MAX",
    "REU_OFFSET_ITEM",
    "REUFileUnavailableError",
    "Ultimate64ReuFileError",
    "extract_reu_via_file",
    "reu_backup_path",
    "reu_file_timeout",
    "reu_load_from_file",
    "reu_save_to_file",
]

_log = logging.getLogger(__name__)

#: The config item whose value is the path ``LOAD_REU`` / ``SAVE_REU`` use.
REU_IMAGE_ITEM = "REU Preload Image"
#: The config item that offsets the transfer into the REU.
REU_OFFSET_ITEM = "REU Preload Offset"
#: The longest path ``REU Preload Image`` holds (``c64.cc:170`` at 9709c50b2).
REU_IMAGE_PATH_MAX = 31

_ITEM_REU_ENABLED = "RAM Expansion Unit"
_ITEM_REU_SIZE = "REU Size"
_OFFSET_ZERO = "0 KB"


class Ultimate64ReuFileError(Ultimate64Error):
    """An REU file transfer was refused from the device's configuration, or
    its result did not add up (a byte count, a file length, a restore)."""


class REUFileUnavailableError(Ultimate64ReuFileError):
    """The REU-as-a-file extract cannot run because a prerequisite does not
    hold. Raised before anything is written to the device (the one write
    that can come first is the work directory's creation, and a failure of
    that is reported the same way, with nothing left behind).

    :ivar prerequisite: a short name: ``"transport"``, ``"lock"``,
        ``"command-interface"``, ``"reu-enabled"``, ``"reu-offset"``,
        ``"reu-size"``, ``"reu-image"``, ``"cartridge-preference"``,
        ``"memory-policy"``, ``"machine-running"``, ``"basic-prompt"``,
        ``"ftp"``, ``"volume"`` or ``"file-name"``.
    """

    def __init__(self, prerequisite: str, detail: str) -> None:
        self.prerequisite = prerequisite
        super().__init__(f"REU file extract unavailable ({prerequisite}): {detail}")


#: Seconds per MiB of REU, and the constant, in :func:`reu_file_timeout`.
_TIMEOUT_PER_MIB = 10.0
_TIMEOUT_BASE = 60.0


def reu_file_timeout(size_bytes: int) -> float:
    """The default seconds :func:`reu_save_to_file` and
    :func:`reu_load_from_file` wait for the firmware's command at this REU
    size: ``max(120, 60 + 10 * MiB)``, so 120 s up to 6 MB and 220 s at 16 MB.

    **What it bounds:** the UCI command (``SAVE_REU`` / ``LOAD_REU``) only,
    which is what the *timeout* argument has always been. The FTP transfer
    of the file is not under it: each FTP operation has its own socket
    timeout (:data:`DEFAULT_STORAGE_FTP_TIMEOUT`, per read or write, not for
    the whole transfer).

    **Data** (issue #607, seconds for the command alone, worst repetition
    over both bench devices, a 3.15a development build based on upstream
    master: an Ultimate 64 Elite, n=3 per size, 2026-12-18, and C64
    Ultimate hardware over WiFi, n=2 per size, 2026-12-19; n is the number
    of repetitions the worst is taken over): a
    save is the slower direction and takes 1.3 (128 KB), 1.6, 2.4, 4.2 (1 MB),
    7.4, 14.3, 32.4 (8 MB), 53.2 (16 MB, the C64 Ultimate; the Elite's worst
    was 48.6); a load takes at most 19.4 (16 MB). The formula is 4.1x the
    worst at 16 MB, 4.3x at 8 MB, and the 120 s floor is at least 2x
    everywhere below. The save times on the Elite varied 2.5x between
    repetitions at the same size, which is why the margin is wide.
    """
    return max(REU_FILE_TIMEOUT, _TIMEOUT_BASE + _TIMEOUT_PER_MIB * size_bytes / (1 << 20))


def reu_backup_path(path: str) -> str:
    """The file a ``SAVE_REU`` to *path* deletes and then renames an existing
    *path* to: *path* cut at its last ``.``, plus ``.bu``
    (``reu_preloader.cc:147-157``, ``pattern.cc:276`` at 9709c50b2).

    :raises ValueError: the file name has no ``.``: the firmware would cut at
        a ``.`` in a directory name, or append, and these helpers refuse
        such a path.
    """
    if not isinstance(path, str) or "." not in path.rpartition("/")[2]:
        raise ValueError(
            f"{path!r}: the file name has no extension, so it has no backup name "
            "these helpers use")
    return path[:path.rindex(".")] + ".bu"


def _check_image_path(path: str) -> list[str]:
    """Refuse a path these calls cannot use; return its components."""
    parts = _check_path(path, write=True)
    if len(parts) < 3:
        raise ValueError(
            f"{path!r}: name a file inside a directory below the volume "
            "(/<volume>/<directory>/<name>.<ext>); a volume root is refused")
    if not path.isascii():
        raise ValueError(f"{path!r}: the path must be ASCII")
    if len(path) > REU_IMAGE_PATH_MAX:
        raise ValueError(
            f"{path!r} is {len(path)} characters; the {REU_IMAGE_ITEM!r} config "
            f"item holds {REU_IMAGE_PATH_MAX}, and the firmware would cut it short")
    stem, dot, ext = parts[-1].rpartition(".")
    if not dot or not stem or not ext:
        raise ValueError(
            f"{path!r}: the file name needs an extension (name.ext); the firmware "
            "derives the backup name of a save by cutting the path at its last '.'")
    if "~" in parts[-1]:
        raise ValueError(
            f"{path!r}: a '~' in the file name is refused; it could be the 8.3 "
            "short-name alias of another file, which the existence check would "
            "not find (by source the save would then fail with status 85)")
    if ext.casefold() == "bu":
        raise ValueError(
            f"{path!r}: the extension .bu is the backup name a save deletes and "
            "renames to; choose another")
    return parts


def _preflight(transport: C64Transport, operation: str, path: str):
    """Lock, path and configuration checks; nothing is written.

    Returns ``(client, reu_size_bytes, image_value_at_entry)``.
    """
    _require_device_lock(transport, operation)
    assert isinstance(transport, Ultimate64Transport)
    _check_image_path(path)
    client = transport.client
    items = _unwrap(client.get_config_category(CAT_CART), CAT_CART)
    enabled = items.get(_ITEM_REU_ENABLED)
    if enabled != "Enabled":
        raise Ultimate64ReuFileError(
            f"{operation}: {_ITEM_REU_ENABLED!r} reads {enabled!r}, not 'Enabled'; "
            "the firmware would answer 84,REU NOT ENABLED. Enable it first "
            "(set_reu); nothing was written")
    offset = items.get(REU_OFFSET_ITEM)
    if offset != _OFFSET_ZERO:
        raise Ultimate64ReuFileError(
            f"{operation}: {REU_OFFSET_ITEM!r} reads {offset!r}, not {_OFFSET_ZERO!r}; "
            "the firmware transfers from that offset, so the file would not be the "
            "REU from its first byte. Nothing was written")
    size = _REU_SIZE_BYTES.get(str(items.get(_ITEM_REU_SIZE)))
    if size is None:
        raise Ultimate64ReuFileError(
            f"{operation}: {_ITEM_REU_SIZE!r} reads {items.get(_ITEM_REU_SIZE)!r}, "
            "which is not a size this harness knows; nothing was written")
    prior = items.get(REU_IMAGE_ITEM)
    if not isinstance(prior, str):
        raise Ultimate64ReuFileError(
            f"{operation}: {REU_IMAGE_ITEM!r} reads {prior!r}; without its value at "
            "entry it could not be put back, so nothing was written")
    return client, size, prior


def _kinds_on_device(host: str, operation: str, directory: str,
                     leaves: list[str]) -> list[str | None]:
    """What each of *leaves* in *directory* is on the device: ``"file"``,
    ``"dir"`` or ``None`` (absent), asked with ``MLST`` per name.

    ``MLST`` finds an entry the way the firmware's own delete and rename do
    (hidden files included), which a directory listing does not.

    :raises FileNotFoundError: *directory* does not exist.
    :raises NotADirectoryError: it, or an ancestor, is a file.
    """
    with _session(host, operation, DEFAULT_FTP_PORT, DEFAULT_STORAGE_FTP_TIMEOUT) as ftp:
        resolved = _resolve_volume(ftp, host, directory[1:].split("/"))
        kind = _walk(ftp, resolved)
        if kind is None:
            raise FileNotFoundError(f"{resolved} does not exist on {host}")
        if kind == "file":
            raise NotADirectoryError(f"{resolved} on {host} is a file")
        return [_kind(ftp, f"{resolved}/{leaf}") for leaf in leaves]


def _note(exc: BaseException, text: str) -> None:
    """Log *text* at WARNING and, where the interpreter has ``add_note``
    (3.11), attach it to *exc*, which is about to propagate."""
    _log.warning("%s", text)
    if hasattr(exc, "add_note"):
        exc.add_note(text)


def _run_with_image(client, path: str, prior: str, command):
    """Point ``REU Preload Image`` at *path*, run *command*, put *prior* back.

    The value is put back whatever *command* did. A failed put-back raises
    :class:`Ultimate64ReuFileError`, unless *command* is already raising:
    then it is logged at WARNING, noted on that exception where the
    interpreter allows, and that exception propagates.
    """
    try:
        client.set_config_item(CAT_CART, REU_IMAGE_ITEM, path, verify=True)
        result = command()
    except BaseException as exc:
        try:
            client.set_config_item(CAT_CART, REU_IMAGE_ITEM, prior)
        except Exception as restore_exc:  # noqa: BLE001 - reported, not swallowed
            _note(exc, f"{REU_IMAGE_ITEM!r} was NOT put back to {prior!r}: "
                       f"{restore_exc!r}")
        raise
    try:
        client.set_config_item(CAT_CART, REU_IMAGE_ITEM, prior)
    except Exception as restore_exc:
        raise Ultimate64ReuFileError(
            f"the transfer finished, but {REU_IMAGE_ITEM!r} was not put back to "
            f"{prior!r} (it reads {path!r}): {restore_exc!r}") from restore_exc
    return result


def reu_save_to_file(
    transport: C64Transport,
    path: str,
    *,
    timeout: float | None = None,
    turbo_safe: bool = False,
    keep_file: bool = False,
) -> bytes:
    """Have the firmware save the whole REU to *path*, and return the bytes.

    *path* is ``/<volume>/<directory>/<name>.<ext>`` on the device, at most
    :data:`REU_IMAGE_PATH_MAX` characters; the directory must exist and must
    hold neither *path* nor :func:`reu_backup_path` of it (each asked for by
    name, so a hidden file counts). The file is
    fetched with ``storage_get_file`` and then deleted, unless *keep_file*.
    The returned length is the configured ``REU Size``. *timeout* bounds the
    firmware's command; the default is :func:`reu_file_timeout` of the REU
    size (it does not cover the FTP fetch, see there).

    See the module docstring for what is refused and why. When the command
    was started and did not answer (a ``TimeoutError``, an interrupt, a REST
    error while polling) the firmware may still be writing the file (a save
    is never cut short): it is neither fetched nor deleted.

    :raises ValueError: *path* is not usable; nothing was sent.
    :raises UCILockError: no ``DeviceLock``, or not an Ultimate transport.
    :raises Ultimate64ReuFileError: the REU is not enabled, the preload
        offset is not ``0 KB``, a byte count or the file length is not the
        REU size, or the config item could not be put back.
    :raises FileExistsError: *path* or its ``.bu`` name exists (as a file
        or a directory).
    :raises FileNotFoundError: the directory does not exist.
    :raises UCIReuError: the firmware reported a failure.
    """
    return _save_to_file(transport, path, timeout=timeout, turbo_safe=turbo_safe,
                         keep_file=keep_file, progress=None)


class _SaveProgress:
    """What :func:`_save_to_file` tells its caller about the command, so the
    caller can tell "the firmware is done" from "it may still be writing".

    :ivar started: the routine was about to be (or had been) typed in.
    :ivar answered: it returned: with a reply, or with a failure the routine
        itself reported (a :class:`UCIError`: the error flag was read after
        the routine ran, or the command was refused before it ran).
    """

    started = False
    answered = False


def _save_to_file(transport, path, *, timeout, turbo_safe, keep_file, progress):
    op = f"reu_save_to_file({path!r})"
    client, size, prior = _preflight(transport, op, path)
    if timeout is None:
        timeout = reu_file_timeout(size)
    host = client.host
    parent = path.rpartition("/")[0]
    backup = reu_backup_path(path)
    names = (path, backup)
    kinds = _kinds_on_device(host, op, parent, [n.rpartition("/")[2] for n in names])
    for taken, kind in zip(names, kinds):
        if kind is not None:
            raise FileExistsError(
                f"{op}: {taken} already exists on {host}. A save deletes {backup} "
                f"and renames an existing {path} to it, so neither may be there; "
                "nothing was written")

    def command() -> UCIReuReply:
        if progress is not None:
            progress.started = True
        try:
            reply = uci_reu_save(transport, timeout=timeout, turbo_safe=turbo_safe)
        except UCIError:
            if progress is not None:
                progress.answered = True
            raise
        if progress is not None:
            progress.answered = True
        return reply

    reply = _run_with_image(client, path, prior, command)
    if reply.transferred != size:
        raise Ultimate64ReuFileError(
            f"{op}: the firmware reports {reply.transferred} bytes saved, the REU is "
            f"{size} ({reply.message!r}); {path} was left on {host}")
    data = storage_get_file(host, path)
    if len(data) != size:
        raise Ultimate64ReuFileError(
            f"{op}: {path} read back {len(data)} bytes, the REU is {size}; "
            f"the file was left on {host}")
    if not keep_file:
        storage_delete_file(host, path)
    return data


def reu_load_from_file(
    transport: C64Transport,
    path: str,
    data: bytes | bytearray,
    *,
    timeout: float | None = None,
    turbo_safe: bool = False,
    keep_file: bool = False,
) -> UCIReuReply:
    """Put *data* at *path* on the device and have the firmware load it into
    the REU from its first byte.

    *path* is as for :func:`reu_save_to_file`; it must not exist
    (``storage_put_file`` without overwrite, read back and compared). *data*
    is 1 byte to the configured ``REU Size``; shorter data leaves the rest
    of the REU as it was. The file is deleted afterwards unless *keep_file*,
    also when the firmware answered with a failure or the command was never
    started. When the command was started and no answer came back (a
    ``TimeoutError``, an interrupt, a REST error while polling) the firmware
    may still be reading the file, so it is left in place.

    :returns: the firmware's reply; ``transferred == len(data)``.
    :raises ValueError: *path* or *data* is not usable; nothing was sent.
    :raises Ultimate64ReuFileError: the REU is not enabled, the preload
        offset is not ``0 KB``, *data* is longer than the REU, the firmware
        loaded another number of bytes, or the config item could not be put
        back.
    :raises FileExistsError: *path* exists.
    :raises UCIReuError: the firmware reported a failure.
    """
    op = f"reu_load_from_file({path!r})"
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError(f"{op}: data must be bytes, not {type(data).__name__}")
    payload = bytes(data)
    if not payload:
        raise ValueError(f"{op}: data is empty; there is nothing to load")
    client, size, prior = _preflight(transport, op, path)
    if timeout is None:
        timeout = reu_file_timeout(size)
    host = client.host
    if len(payload) > size:
        raise Ultimate64ReuFileError(
            f"{op}: data is {len(payload)} bytes and the REU is {size}; the firmware "
            "would load the first part and say nothing. Nothing was written")
    storage_put_file(host, path, payload)
    started = False

    def command() -> UCIReuReply:
        nonlocal started
        started = True
        return uci_reu_load(transport, timeout=timeout, turbo_safe=turbo_safe)

    try:
        reply = _run_with_image(client, path, prior, command)
        if reply.transferred != len(payload):
            raise Ultimate64ReuFileError(
                f"{op}: the firmware reports {reply.transferred} bytes loaded of "
                f"{len(payload)} ({reply.message!r})")
    except BaseException as exc:
        # A UCIError means the routine returned (or was refused before it
        # ran); our own error means the firmware answered with a count.
        answered = isinstance(exc, (UCIError, Ultimate64ReuFileError))
        if started and not answered:
            _note(exc, f"{path} was left on {host}: the command was started and did "
                       "not answer, so the firmware may still be reading the file")
        elif not keep_file:
            try:
                storage_delete_file(host, path)
            except Exception as delete_exc:  # noqa: BLE001 - noted; exc propagates
                _note(exc, f"{path} was NOT deleted from {host}: {delete_exc!r}")
        raise
    if not keep_file:
        storage_delete_file(host, path)
    return reply


# --------------------------------------------------------------------------- #
# The extract: the whole REU through a file (issue #607)                       #
# --------------------------------------------------------------------------- #

#: The smallest REU size (bytes) for which ``extract_reu_contents(method="auto")``
#: picks the file path; below it ``auto`` stages, because staging is faster
#: there. Measured (``extract_reu_contents`` file vs staging, same REU
#: content, n=3 per cell, 2026-12-19, 3.15a development builds based on
#: upstream master): 128 KB, staging faster on both devices (file 1.70-2.05 s
#: vs 1.21-1.22 s on an Ultimate 64 Elite; 2.06-2.48 s vs 1.24-1.27 s on
#: C64 Ultimate hardware, wired); 512 KB, file faster on the Elite (2.46-3.49 s
#: vs 4.19-4.23 s) and by about 5% on C64 Ultimate hardware (3.97-4.22 s vs
#: 4.38 s), a margin that is not separated from an order effect: every run
#: timed the file first and staging second. 256 KB was not measured, so it
#: stages. A second run (#678, alternating the order of the two methods, n=3 per cell, from
#: Command Interface Disabled; the figures are from the final head of #678, 2026-12-22)
#: gave 256 KB: file 2.2-2.4 s vs staging 2.2 s (Elite), 3.0-3.1 s vs 2.4 s
#: (C64 Ultimate), so no gain below 512 KB; 512 KB: file 2.5-3.1 s vs 4.2-4.3 s
#: (Elite), 4.28-4.38 s vs 4.35-4.48 s (C64 Ultimate; file first in rounds 0 and 2:
#: 4.38 vs 4.40, 4.32 vs 4.48; staging first in round 1: 4.28 vs 4.35), a margin
#: of 0-4% that n=3 does not separate from noise or order; 1 MB: file 3.6-4.9 s vs
#: 8.1-8.7 s (Elite), 6.7-7.0 s vs 8.6-8.8 s (C64 Ultimate). Above 1 MB the file path was measured
#: at 16 MB only (n=1 per device: 42.8 s Elite, 84.2 s C64
#: Ultimate); staging was not measured above 1 MB. An explicit
#: ``method="file"`` ignores this.
REU_FILE_AUTO_MIN_BYTES = 512 * 1024

#: The directory the extract works in, directly below the chosen volume. Short
#: on purpose: ``/<volume>/c64h-reu/<8 hex>.reu`` is 27 characters on a
#: four-character volume and the config item holds 31.
REU_EXTRACT_DIR = "c64h-reu"

_ITEM_CARTRIDGE_PREFERENCE = "Cartridge Preference"
_ITEM_COMMAND_INTERFACE = "Command Interface"
_ZP_CURSOR_ROW = 0xD6
_SCREEN_PAGE = 0x0288         # high byte of the screen RAM address
_READY = bytes([18, 5, 1, 4, 25, 46])      # "READY." in screen codes
_SPACE = 0x20


def _unique_name() -> str:
    """A per-call file stem: 8 hex digits."""
    return secrets.token_hex(4)


def _unavailable(prerequisite: str, detail: str) -> REUFileUnavailableError:
    return REUFileUnavailableError(prerequisite, detail)


_ZP_JIFFY = 0xA0              # 3-byte jiffy clock, advanced by the KERNAL IRQ
_JIFFY_GAP = 0.1              # seconds between the two jiffy reads (6 ticks)


def _liveness_problem(transport: C64Transport) -> str | None:
    """Why the machine does not look like it is running, or ``None``: two
    reads of the jiffy clock (``$A0-$A2``) a tenth of a second apart.

    The clock does not advance on a machine the caller paused (memory reads
    still work while it is paused, so the screen alone cannot tell), or whose
    program has the IRQ masked. Either would let the typed ``SYS`` sit
    unread until the command times out and the machine is reset.

    **What this cannot detect:** a program that keeps the KERNAL IRQ running,
    whether BASIC or machine code, and has ``READY.`` above its cursor, and a
    program that is waiting at ``READY.`` for a key (the typed ``SYS`` is then
    read by that program). For those the typed line never runs the routine,
    and the wait ends in the timeout and the reset. BASIC's line-number
    bytes (``$39/$3A``) are no help: nothing clears ``$3A`` when a program
    ends, so it still holds the last line's high byte at ``READY.``.
    """
    first = bytes(transport.read_memory(_ZP_JIFFY, 3))
    time.sleep(_JIFFY_GAP)
    second = bytes(transport.read_memory(_ZP_JIFFY, 3))
    if first == second:
        return ("the jiffy clock ($A0-$A2) did not advance in "
                f"{_JIFFY_GAP} s: the machine is paused or its IRQ is masked")
    return None


def _policy_problem(transport: C64Transport) -> str | None:
    """Why the transport's :class:`MemoryPolicy` would refuse a write the
    UCI routine makes, or ``None``. Asked of the policy's own
    ``check_write`` (no override; an ``unknown_policy`` of ``warn`` is
    silenced here because the real write will say it)."""
    policy = getattr(transport, "memory_policy", None)
    if policy is None:
        return None
    spans = [(_CODE_ADDR, len(build_reu_save())), (_SENTINEL_ADDR, 1),
             (_ERROR_ADDR, 1), (0xDF1C, 1), (0x0277, 10), (0x00C6, 1)]
    for addr, length in spans:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                policy.check_write(addr, length)
        except MemoryPolicyError as exc:
            return f"the memory policy refuses the routine's write at ${addr:04X}: {exc}"
    return None


def _basic_prompt_problem(transport: C64Transport) -> str | None:
    """Why the machine does not look like it sits at a BASIC prompt, or
    ``None`` if it does.

    The UCI routine is typed in as a ``SYS`` (SHIFT+RETURN first, so text on
    the cursor line does not matter), so a running program would get
    keystrokes it did not ask for and the routine would never run. This is a
    best-effort look, **not proof**: the nearest non-blank screen line above
    the cursor must start with ``READY.``. A program that is running with
    ``READY.`` still above its cursor passes (BASIC's direct-mode flag,
    ``$3A``, is not usable: it reads ``$00`` after a reset until a first
    direct command, measured on an Ultimate 64 Elite, and still holds the
    last line's high byte after a program ends). It costs three small memory reads, each of which stops the 6510 for a
    moment (#573: not during IEC I/O).
    """
    page = transport.read_memory(_SCREEN_PAGE, 1)[0]
    row = transport.read_memory(_ZP_CURSOR_ROW, 1)[0]
    if not 1 <= row <= 24 or not 1 <= page <= 0xFC:
        return f"the cursor row ({row}) or screen page (${page:02X}) is not a prompt's"
    screen = bytes(transport.read_memory(page << 8, 1000))
    for r in range(row - 1, -1, -1):
        line = screen[r * 40:r * 40 + 40]
        if all(b == _SPACE for b in line):
            continue
        if line[:6] == _READY:
            return None
        return f"the nearest text above the cursor (row {r}) is not 'READY.'"
    return "no 'READY.' on the screen above the cursor"


_LEFTOVERS_LISTED = 3


def _warn_about_leftovers(host: str, workdir: str) -> None:
    """Log one WARNING if *workdir*, which an earlier call made, still holds
    ``*.reu`` files: the leavings of a save that was started and did not
    answer. They are never deleted here (the firmware may still be writing
    one). A listing that fails says nothing: this is a courtesy."""
    try:
        names = sorted(e.name for e in storage_list_dir(host, workdir)
                       if e.kind == "file" and e.name.lower().endswith(".reu"))
    except Exception:  # noqa: BLE001
        return
    if names:
        shown = ", ".join(names[:_LEFTOVERS_LISTED])
        more = f" and {len(names) - _LEFTOVERS_LISTED} more" if len(names) > _LEFTOVERS_LISTED else ""
        _log.warning("extract_reu_via_file: %s already holds %d *.reu file(s) this call "
                     "did not make (%s%s), probably left by an earlier save that was "
                     "interrupted or did not answer; they are not deleted here",
                     workdir, len(names), shown, more)


class _FilePlan:
    """What the checks found; nothing here has been written.

    :ivar enable_ci: the value ``Command Interface`` read (``"Disabled"``)
        when the caller allowed the extract to enable it for the save, else
        ``None``: the save must put that value back.
    """

    def __init__(self, client, size, volumes, enable_ci=None):
        self.client = client
        self.host = client.host
        self.size = size
        self.volumes = volumes
        self.enable_ci = enable_ci


def _check_extract(transport: C64Transport, size_bytes: int, *,
                   enable_command_interface: bool = False) -> _FilePlan:
    """Check every prerequisite of :func:`extract_reu_via_file` that can be
    checked by reading. Raises :class:`REUFileUnavailableError`; writes
    nothing. With *enable_command_interface* a ``Command Interface`` that
    reads ``Disabled`` is not a failure (the caller enables it for the save
    and restores it); any other value but ``Enabled`` still is."""
    if not isinstance(transport, Ultimate64Transport):
        raise _unavailable("transport", f"{type(transport).__name__} is not an "
                           "Ultimate64Transport; the file path exists only on Ultimate hardware")
    try:
        _require_device_lock(transport, "the REU file extract")
    except UCILockError as exc:
        raise _unavailable("lock", str(exc)) from None
    client = transport.client
    items = _unwrap(client.get_config_category(CAT_CART), CAT_CART)
    enable_ci = None
    ci = items.get(_ITEM_COMMAND_INTERFACE)
    if ci == "Disabled" and enable_command_interface:
        enable_ci = ci
    elif ci != "Enabled":
        raise _unavailable("command-interface", f"{_ITEM_COMMAND_INTERFACE!r} reads "
                           f"{ci!r}; it is the caller's to enable (or the extract is told "
                           "to, with enable_command_interface=True, when it reads 'Disabled')")
    if items.get(_ITEM_REU_ENABLED) != "Enabled":
        raise _unavailable("reu-enabled", f"{_ITEM_REU_ENABLED!r} reads "
                           f"{items.get(_ITEM_REU_ENABLED)!r}")
    if items.get(REU_OFFSET_ITEM) != _OFFSET_ZERO:
        raise _unavailable("reu-offset", f"{REU_OFFSET_ITEM!r} reads "
                           f"{items.get(REU_OFFSET_ITEM)!r}, not {_OFFSET_ZERO!r}")
    size = _REU_SIZE_BYTES.get(str(items.get(_ITEM_REU_SIZE)))
    if size != size_bytes:
        raise _unavailable("reu-size", f"{_ITEM_REU_SIZE!r} reads "
                           f"{items.get(_ITEM_REU_SIZE)!r} ({size} bytes); a file always holds "
                           f"the whole REU and {size_bytes} bytes were asked for")
    if not isinstance(items.get(REU_IMAGE_ITEM), str):
        raise _unavailable("reu-image", f"{REU_IMAGE_ITEM!r} reads {items.get(REU_IMAGE_ITEM)!r}; "
                           "it could not be put back")
    if items.get(_ITEM_CARTRIDGE_PREFERENCE) == "External":
        raise _unavailable("cartridge-preference", "'Cartridge Preference' is External, which "
                           "takes the Command Interface off the bus (#359)")
    problem = _policy_problem(transport)
    if problem is not None:
        raise _unavailable("memory-policy", problem)
    problem = _liveness_problem(transport)
    if problem is not None:
        raise _unavailable("machine-running", problem)
    problem = _basic_prompt_problem(transport)
    if problem is not None:
        raise _unavailable("basic-prompt", problem)
    try:
        volumes = storage_writable_volumes(client.host)
    except Exception as exc:  # noqa: BLE001 - any failure to list means FTP is not usable
        raise _unavailable("ftp", f"the device's FTP service did not answer ({exc!r}); "
                           "FTP File Service must already be enabled, nothing here enables it"
                           ) from None
    if not volumes:
        raise _unavailable("volume", "the device lists no writable volume")
    return _FilePlan(client, size, volumes, enable_ci)


def _with_command_interface(client, prior: str, command):
    """Set ``Command Interface`` to ``Enabled`` (bodyless PUT, read back),
    run *command*, put *prior* back (read back) whatever *command* did.

    A failed put-back raises :class:`Ultimate64ReuFileError`, unless
    *command* is already raising: then it is logged at WARNING, noted on
    that exception and that exception propagates (the contract of
    :func:`_run_with_image`). If the enabling itself fails nothing is run;
    the item is put back when the failed write may have changed it.
    """
    try:
        client.set_config_item(CAT_CART, _ITEM_COMMAND_INTERFACE, "Enabled", verify=True)
        result = command()
    except BaseException as exc:
        try:
            client.set_config_item(CAT_CART, _ITEM_COMMAND_INTERFACE, prior, verify=True)
        except Exception as restore_exc:  # noqa: BLE001 - reported, not swallowed
            _note(exc, f"{_ITEM_COMMAND_INTERFACE!r} was NOT put back to {prior!r}: "
                       f"{restore_exc!r}")
        raise
    try:
        client.set_config_item(CAT_CART, _ITEM_COMMAND_INTERFACE, prior, verify=True)
    except Exception as restore_exc:
        raise Ultimate64ReuFileError(
            f"the save finished, but {_ITEM_COMMAND_INTERFACE!r} was not put back to "
            f"{prior!r} (it reads 'Enabled'): {restore_exc!r}") from restore_exc
    return result


def _best_effort(what: str, call) -> None:
    try:
        call()
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the real outcome
        _log.warning("extract_reu_via_file: %s failed: %r", what, exc)


def _cleanup_after_save(host, op, workdir, path, stem, created) -> None:
    """Delete the work file and, if this call made it, the directory. Only
    for a save that is finished: it returned, or the firmware answered."""
    def drop_file():
        if _kinds_on_device(host, op, workdir, [f"{stem}.reu"])[0] == "file":
            storage_delete_file(host, path)
    _best_effort(f"deleting {path}", drop_file)
    if created:
        _best_effort(f"removing {workdir}",
                     lambda: storage_rmdir(host, workdir, missing_ok=True))


def extract_reu_via_file(
    transport: C64Transport,
    size_bytes: int,
    *,
    timeout: float | None = None,
    enable_command_interface: bool = False,
) -> bytes:
    """Read the whole REU by having the firmware save it to a file (#607).

    The fast path of ``extract_reu_contents`` on Ultimate hardware: it does
    not use the ``$0800-$87FF`` staging window (nothing there is stashed,
    restored or parked) and does not need the 6510 parked, because the
    firmware writes the file itself.

    **What it does to the C64 that the staging path did not:** the UCI
    routine is uploaded to ``$C000`` and its scratch ``$C000-$C3FF`` is
    overwritten and **not restored**; the keyboard buffer (``$0277``, count
    at ``$C6``) and the UCI registers (``$DF1C``) are written; and a ``SYS``
    line is typed, so it appears on the screen and the cursor moves. All of
    that is ``HARNESS_SCRATCH``. A program that is running is not stopped or
    preserved: use ``method="staging"`` for that case.

    **If the machine is not at a prompt** (the checks below are best
    effort), the typed ``SYS`` never runs, the call waits for its timeout
    (120 s or more) and the machine is then reset with
    ``reset(scope="cpu")``: whatever was running is gone.

    Every prerequisite is checked before anything is written (raising
    :class:`REUFileUnavailableError` with ``.prerequisite``): an
    ``Ultimate64Transport``; the ``DeviceLock``; ``Command Interface``
    enabled (by default never enabled here: a device acquired through a
    manager with the entry baseline on has it Disabled. With
    ``enable_command_interface=True`` a ``Disabled`` item is not a failure:
    it is set to ``Enabled`` in RAM by a bodyless PUT, read back, just
    before the save starts, and put back to the value read, read back, when
    the save is over, also when it raised or was interrupted; a failed
    put-back raises :class:`Ultimate64ReuFileError`, or is noted on the
    exception already propagating; ``extract_reu_contents(method="auto")``
    passes it unless ``C64TEST_REU_EXTRACT_STAGING`` is set, which makes it stage instead); the REU enabled, ``REU Preload Offset`` at
    ``0 KB`` and ``REU Size`` equal to *size_bytes*; ``Cartridge Preference``
    not ``External``; the transport's ``MemoryPolicy`` accepting the
    routine's writes (``"memory-policy"``, asked of the policy's own
    ``check_write``); the machine running (``"machine-running"``: the jiffy
    clock advances over 0.1 s, which a paused machine or one with its IRQ
    masked fails); a BASIC prompt (:func:`_basic_prompt_problem`, best
    effort: ``READY.`` above the cursor on the screen). **These cannot
    detect** a running program, BASIC or machine code, that keeps the KERNAL
    IRQ going with ``READY.`` above the cursor, or a program waiting for a
    key; each ends in the timeout and reset above. The checks
    are memory reads, which stop the 6510 for a moment (#573: not during IEC
    I/O); they never resume a paused machine (#189). Then FTP File Service
    answering (not enabled here) and a writable volume other than ``/Temp``
    and ``/Flash``. The work directory ``/<volume>/`` :data:`REU_EXTRACT_DIR`
    is created if missing and removed again only if this call created it and
    it is empty; the file name is unique per call and must not exist, nor its
    ``.bu`` name. A failure of the directory's creation is reported as
    ``"volume"``.

    The configuration is as it was afterwards (the helper puts ``REU Preload
    Image`` back, also on an interrupt, and ``Command Interface`` when
    *enable_command_interface* made the call enable it; nothing else is
    written). **The file
    and directory are removed only once the save is finished**: it returned,
    or the firmware answered with a failure (a :class:`UCIError`), or it was
    never started. When it was started and did not answer (a
    ``TimeoutError``, ``KeyboardInterrupt``, a REST or transport error while
    polling) the firmware may still be writing, so the file and the
    directory stay, the path is logged at WARNING and noted on the
    exception: the same contract as :func:`reu_load_from_file`. *timeout* is
    as for :func:`reu_save_to_file` (default :func:`reu_file_timeout`).

    :returns: ``bytes`` of length *size_bytes*, as the staging extract does.
    """
    plan = _check_extract(transport, size_bytes,
                          enable_command_interface=enable_command_interface)
    host = plan.host
    stem = _unique_name()
    last: REUFileUnavailableError | None = None
    for volume in plan.volumes:
        workdir = f"/{volume}/{REU_EXTRACT_DIR}"
        path = f"{workdir}/{stem}.reu"
        if len(path) > REU_IMAGE_PATH_MAX or not path.isascii():
            last = _unavailable("volume", f"{path!r} is over the {REU_IMAGE_PATH_MAX} "
                                f"characters of {REU_IMAGE_ITEM!r}")
            continue
        op = f"extract_reu_via_file({path!r})"
        try:
            (dir_kind,) = _kinds_on_device(host, op, f"/{volume}", [REU_EXTRACT_DIR])
        except Exception as exc:  # noqa: BLE001 - this volume cannot be used
            last = _unavailable("volume", f"{volume}: {exc!r}")
            continue
        if dir_kind == "file":
            last = _unavailable("volume", f"{workdir} exists and is a file")
            continue
        if dir_kind == "dir":
            try:
                taken = _kinds_on_device(host, op, workdir,
                                         [f"{stem}.reu", f"{stem}.bu"])
            except Exception as exc:  # noqa: BLE001
                last = _unavailable("volume", f"{workdir}: {exc!r}")
                continue
            if any(k is not None for k in taken):
                raise _unavailable("file-name", f"{path} or its .bu name already exists")
            _warn_about_leftovers(host, workdir)
        created = False
        if dir_kind is None:
            try:
                created = storage_mkdir(host, workdir)
            except Exception as exc:  # noqa: BLE001 - not writable: nothing was made
                last = _unavailable("volume", f"{volume}: could not create {workdir} ({exc!r})")
                continue
        progress = _SaveProgress()
        try:
            def save():
                return _save_to_file(transport, path, timeout=timeout, turbo_safe=False,
                                     keep_file=False, progress=progress)

            if plan.enable_ci is not None:
                data = _with_command_interface(plan.client, plan.enable_ci, save)
            else:
                data = save()
        except BaseException as exc:
            if progress.started and not progress.answered:
                # Timeout, interrupt, REST/transport error: the firmware may
                # still be writing, so the file and directory stay.
                _note(exc, f"extract_reu_via_file: {path} and {workdir} were left on "
                           f"{host}: the save was started and did not answer, so the "
                           "firmware may still be writing")
                raise
            _cleanup_after_save(host, op, workdir, path, stem, created)
            raise
        _cleanup_after_save(host, op, workdir, path, stem, created)
        return data
    assert last is not None
    raise last
