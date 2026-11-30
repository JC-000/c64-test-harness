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

**Run on one device:** an Ultimate 64 Elite running unmodified upstream GideonZ/1541ultimate master 9709c50b2 (it reports 3.15a), 2026-11-30, n=2 runs
of ``tests/test_uci_reu_file_live.py``, 3 passed and none skipped each time.
With a 128 KB REU, a save came back equal to the staging-window extract and
to the patterns stashed in the REU, a 128 KB load read back equal through
the extract, and a disabled REU answered status ``84``. The firmware opened
the path as the caller gave it (case-insensitive resolution of the volume
name was not tested). **Not run or not
measured:** a C64 Ultimate; firmware as released (v3.15 / v3.15a as shipped) or the ``u64ii`` branch; an REU size other than 128 KB (so no 16 MB time, and the 120 s default timeout is still a guess); a non-zero ``REU Preload Offset``; a hidden file found by ``MLST`` on a device; the 8.3-alias reading; the ``.bu`` rename with an existing target (the pair refuses that case); the timeout and interrupt paths; a password-protected device.

``extract_reu_contents`` and ``Snapshot`` do not use it; it is the planned
alternative to the staging-window extract once it has run on both device
generations.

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
    storage_put_file,
)
from .backends.ultimate64_temp_gc import DEFAULT_FTP_PORT
from .transport import C64Transport
from .uci_network import (
    REU_FILE_TIMEOUT,
    UCIError,
    UCIReuReply,
    _require_device_lock,
    uci_reu_load,
    uci_reu_save,
)

__all__ = [
    "REU_IMAGE_ITEM",
    "REU_IMAGE_PATH_MAX",
    "REU_OFFSET_ITEM",
    "Ultimate64ReuFileError",
    "reu_backup_path",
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
    timeout: float = REU_FILE_TIMEOUT,
    turbo_safe: bool = False,
    keep_file: bool = False,
) -> bytes:
    """Have the firmware save the whole REU to *path*, and return the bytes.

    *path* is ``/<volume>/<directory>/<name>.<ext>`` on the device, at most
    :data:`REU_IMAGE_PATH_MAX` characters; the directory must exist and must
    hold neither *path* nor :func:`reu_backup_path` of it (each asked for by
    name, so a hidden file counts). The file is
    fetched with ``storage_get_file`` and then deleted, unless *keep_file*.
    The returned length is the configured ``REU Size``.

    See the module docstring for what is refused and why. After a
    ``TimeoutError`` the firmware may still be writing the file (a save is
    never cut short): it is neither fetched nor deleted.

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
    op = f"reu_save_to_file({path!r})"
    client, size, prior = _preflight(transport, op, path)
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
    reply = _run_with_image(
        client, path, prior, lambda: uci_reu_save(transport, timeout=timeout,
                                                  turbo_safe=turbo_safe))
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
    timeout: float = REU_FILE_TIMEOUT,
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
