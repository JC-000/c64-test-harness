"""The REU as a file on an Ultimate's storage, and back (issue #607).

:func:`reu_save_to_file` has the firmware write the REU to a file and fetches
it; :func:`reu_load_from_file` puts a file on the device and has the firmware
read it into the REU. Both drive the UCI control target's ``SAVE_REU`` /
``LOAD_REU`` (:func:`~c64_test_harness.uci_network.uci_reu_save`,
:func:`~c64_test_harness.uci_network.uci_reu_load`) and move the file with
the ``storage_*`` helpers.

**Not run on a device.** Everything here is built from the firmware source
(GideonZ/1541ultimate upstream master 9709c50b2: ``control_target.cc:349-382``,
``reu_preloader.cc:82-179``, ``c64.cc:167-171``, ``config.cc:862-874``,
``pattern.cc:276``) and tested against a model of that reading.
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
  name (:func:`reu_backup_path`) is already in the directory, so it never
  deletes or renames a file it did not create. The name must have an
  extension other than ``.bu``, which keeps the backup name a different
  file in the same directory.
* **The firmware creates no directory**, and neither do these: the
  directory must exist. The path is the caller's; there is no default.
* **A load reads what the file holds.** A file shorter than the REU leaves
  the rest of the REU as it was; :func:`reu_load_from_file` refuses data
  longer than the REU (the firmware would cut it off silently) and checks
  that the count the firmware reports is the length it put.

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
    _check_path,
    storage_delete_file,
    storage_get_file,
    storage_list_dir,
    storage_put_file,
)
from .transport import C64Transport, TimeoutError as _HarnessTimeout
from .uci_network import (
    REU_FILE_TIMEOUT,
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
    (``reu_preloader.cc:147-157``, ``pattern.cc:276`` at 9709c50b2)."""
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


def _run_with_image(client, path: str, prior: str, command):
    """Point ``REU Preload Image`` at *path*, run *command*, put *prior* back.

    The value is put back whatever *command* did. A failed put-back raises
    :class:`Ultimate64ReuFileError`, unless *command* is already raising:
    then it is logged at WARNING and that exception propagates.
    """
    try:
        client.set_config_item(CAT_CART, REU_IMAGE_ITEM, path, verify=True)
        result = command()
    except BaseException as exc:
        try:
            client.set_config_item(CAT_CART, REU_IMAGE_ITEM, prior)
        except Exception as restore_exc:  # noqa: BLE001 - reported, not swallowed
            _log.warning(
                "%s was NOT put back to %r after %r: %r",
                REU_IMAGE_ITEM, prior, exc, restore_exc)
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
    hold neither *path* nor :func:`reu_backup_path` of it. The file is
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
    :raises FileExistsError: *path* or its ``.bu`` name is in the directory.
    :raises FileNotFoundError: the directory does not exist.
    :raises UCIReuError: the firmware reported a failure.
    """
    op = f"reu_save_to_file({path!r})"
    client, size, prior = _preflight(transport, op, path)
    host = client.host
    parent = path.rpartition("/")[0]
    backup = reu_backup_path(path)
    present = {e.name.casefold() for e in storage_list_dir(host, parent)}
    for taken in (path, backup):
        if taken.rpartition("/")[2].casefold() in present:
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
    also when the load failed. After a ``TimeoutError`` the firmware may
    still be reading it, so it is left in place.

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
    try:
        reply = _run_with_image(
            client, path, prior, lambda: uci_reu_load(transport, timeout=timeout,
                                                      turbo_safe=turbo_safe))
        if reply.transferred != len(payload):
            raise Ultimate64ReuFileError(
                f"{op}: the firmware reports {reply.transferred} bytes loaded of "
                f"{len(payload)} ({reply.message!r})")
    except _HarnessTimeout:
        _log.warning(
            "%s timed out; %s was left on %s (the firmware may still be reading it)",
            op, path, host)
        raise
    except BaseException as exc:
        if not keep_file:
            try:
                storage_delete_file(host, path)
            except Exception as delete_exc:  # noqa: BLE001 - logged; exc propagates
                _log.warning(
                    "%s was NOT deleted from %s after %r: %r", path, host, exc, delete_exc)
        raise
    if not keep_file:
        storage_delete_file(host, path)
    return reply
