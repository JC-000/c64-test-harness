"""Cross-backend C64 snapshot — Phase A + the Phase-B REU layer.

Round-trips **64 KB RAM + CPU port** between VICE and Ultimate 64, using
VICE's native ``.vsf`` format as the on-disk wire, plus an optional
**REU contents** layer carried in the sidecar bundle (see
:meth:`Snapshot.to_bundle`).

The snapshot remains seed-only: a restored snapshot loads the RAM image
but does NOT resume at the exact PC/cycle.  CPU register, VIC-II, SID,
CIA, drive, and cartridge state are still out of scope and will follow
in later phases (see ``docs/snapshot_interop.md``).

I/O window ($D000-$DFFF) restore exclusion
------------------------------------------

Neither backend banks out I/O for host memory access: the VICE binary
monitor uses the CPU view (memspace 0, bank 0) and U64 ``writemem`` is
real bus DMA.  Two consequences:

* **Extract** reads *I/O-view* bytes for ``$D000-$DFFF`` (live VIC-II /
  SID / CIA / REC register reads and color RAM), not the RAM under I/O.
  The full 64 KB is still captured for fidelity of everything else.
* **Restore skips ``$D000-$DFFF``** — with the sole exception of color
  RAM ``$D800-$DBFF``, which through the CPU view *is* the real (only)
  color RAM and whose writes are side-effect-free.  Blind byte-writes
  into live registers are wrong (register state is a planned later
  phase, see above) and actively dangerous: the bulk ascending write
  used to land ``ram[$DF01]`` in the REC command register while
  ``$DF02-$DF0A`` still held pre-restore values, firing a spurious REU
  DMA with stale address/length registers that clobbered
  just-restored RAM.

So the RAM round-trip guarantee is ``$0000-$CFFF``, ``$D800-$DBFF``
(color RAM, low nibbles on real hardware), and ``$E000-$FFFF`` — not
the full 64 KB.

REU layer (Phase B)
-------------------

* **Capture** — :func:`extract_reu_contents` stages REU banks through a
  32 KB window at ``$0800-$87FF``: the window's RAM is stashed, an
  REU→C64 transfer is programmed through the REC registers at
  ``$DF00-$DF0A`` per 32 KB bank, the window is read back, and the
  original RAM is restored.  Works through the plain ``C64Transport``
  read/write surface (no REST readback for REU memory exists on either
  U64 generation — the upstream request, GideonZ/1541ultimate#697, is
  still open; its thread moved from the originally proposed
  ``GET /v1/machine:reumem`` verb to ``readmem`` with ``space=reu``).
* **Restore** — ``restore_snapshot`` routes REU contents through the
  Ultimate 64 transport's managed SocketDMA client
  (:meth:`Ultimate64Transport.socket_dma_reu_write`, REUWRITE opcode
  ``0xFF07``, ~3 s / 16 MB).  There is **no REST fallback**: if the
  device's "Ultimate DMA Service" is unavailable the restore raises,
  it never silently skips.  VICE-side REU restore is not implemented —
  restoring a snapshot with REU contents onto a transport without the
  SocketDMA path raises :class:`SnapshotRestoreError`.

Design notes
------------

* ``Snapshot`` is a frozen dataclass holding the minimum useful state:
  64 KB RAM, the two CPU port bytes ($00 direction, $01 data), and the
  EXROM/GAME cartridge-control lines (defaulted to ``1`` — no cart).

* :func:`extract_snapshot` reads state out of any
  :class:`~c64_test_harness.transport.C64Transport`-conforming backend
  by issuing read_memory calls — the same code path for VICE and U64.
  This is simpler and more uniform than parsing a VICE-emitted ``.vsf``
  on the VICE side.

* :func:`restore_snapshot` writes RAM (minus the I/O window, see above)
  and CPU port back through ``write_memory``.  Because the natural path
  of near-64 KB writes will collide with most
  :class:`~c64_test_harness.MemoryPolicy` reserved regions, a single
  WARNING is logged at the start of the restore and each underlying
  ``write_memory`` call carries ``override="snapshot-restore"``.

* :meth:`Snapshot.to_vsf` emits a complete VICE ``.vsf`` by taking a
  bundled reference template (captured from VICE 3.10 at the BASIC READY
  prompt) and overwriting the ``C64MEM`` module body with this
  snapshot's RAM + CPU port.  All other modules (MAINCPU, CIA1, CIA2,
  SID, VIC-II, GLUE, drives, joyports, ...) are preserved verbatim from
  the template.  This is required because empirically VICE 3.10 refuses
  to load a snapshot missing any of its expected ~30 modules — see the
  spike notes in commit history.

* :meth:`Snapshot.from_vsf` parses any well-formed ``.vsf`` by scanning
  for the ``C64MEM`` module and extracting the prefix bytes and RAM.
  Other modules are skipped via their length field.

VSF byte layout (relevant subset, all multi-byte fields little-endian)
----------------------------------------------------------------------

File header (58 bytes for VICE 3.5+):

* 0x00, 19 bytes: ``b"VICE Snapshot File\\x1A"``
* 0x13, 1 byte: format major (``2``)
* 0x14, 1 byte: format minor (``0``)
* 0x15, 16 bytes: machine name zero-padded (``"C64SC"`` for x64sc)
* 0x25, 13 bytes: ``b"VICE Version\\x1A"``
* 0x32, 4 bytes: release version (major, minor, micro, 0)
* 0x36, 4 bytes: SVN revision (u32)

Module header (22 bytes):

* 16 bytes: module name zero-padded
* 1 byte:  VMAJOR
* 1 byte:  VMINOR
* 4 bytes: total module size including this header (u32)

``C64MEM`` module body (VMINOR=1, the layout VICE 3.10 requires):

* 1 byte:  CPU port data register ($01)
* 1 byte:  CPU port direction register ($00)
* 1 byte:  EXROM line (1 = high / not asserted = no cart)
* 1 byte:  GAME line   (1 = high / not asserted = no cart)
* 65536 bytes: RAM image
* 15 bytes: VICE-internal CPU-port delayed-bit state (zero is accepted)

→ body = 65555 bytes, module = 65577 bytes.
"""

from __future__ import annotations

import json
import logging
import struct
import time
import warnings
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from .memory import _access_halts_cpu

if TYPE_CHECKING:
    from .transport import C64Transport

__all__ = [
    "Snapshot",
    "REUExtractUnstableError",
    "SnapshotFormatError",
    "SnapshotRestoreError",
    "extract_reu_contents",
    "extract_snapshot",
    "restore_snapshot",
]

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# VSF format constants
# ---------------------------------------------------------------------------

_VSF_MAGIC = b"VICE Snapshot File\x1A"
assert len(_VSF_MAGIC) == 19
_VSF_VERSION_TAG = b"VICE Version\x1A"
assert len(_VSF_VERSION_TAG) == 13

_VSF_FORMAT_MAJOR = 2
_VSF_FORMAT_MINOR = 0
_VSF_MACHINE_NAME = b"C64SC"  # what x64sc writes; required for compatibility
_VSF_MACHINE_FIELD_LEN = 16
_VSF_RELEASE_DEFAULT = (3, 10, 0, 0)  # plausible VICE 3.x triple + reserved 0
_VSF_FILE_HEADER_LEN = 19 + 1 + 1 + 16 + 13 + 4 + 4  # = 58 bytes

_MODULE_NAME_LEN = 16
_MODULE_HEADER_LEN = _MODULE_NAME_LEN + 1 + 1 + 4  # = 22

_C64MEM_MODULE_NAME = b"C64MEM"
_C64MEM_VMAJOR = 0
_C64MEM_VMINOR = 1  # VICE 3.5+ layout — what 3.10 requires
_C64MEM_TRAILER_LEN = 15  # VICE-internal CPU-port delayed-bit state
_C64MEM_BODY_LEN = 4 + 65536 + _C64MEM_TRAILER_LEN  # = 65555

_TEMPLATE_PATH = Path(__file__).with_name("_vsf_template.vsf")

# ---------------------------------------------------------------------------
# REU layer constants
# ---------------------------------------------------------------------------

#: Staging window for REU extract: 32 KB at $0800-$87FF (see
#: docs/snapshot_interop.md "Memory-safety contracts").
_REU_EXTRACT_METHODS = ("auto", "file", "staging")
#: One REC transfer must not cross a 512 KB line of the REU: measured on an
#: Ultimate 64 Elite and on C64 Ultimate hardware (#607), the part past the
#: line lands 512 KB lower instead of in the next bank.
_REC_LINE = 512 * 1024
_REU_STAGING_BASE = 0x0800
_REU_STAGING_SIZE = 0x8000

#: Hard ceiling of the REU address space (24-bit → 16 MB).
_REU_MAX_BYTES = 16 * 1024 * 1024

#: REC (REU controller) register file at $DF00.
_REC_COMMAND = 0xDF01     # bit7 execute, bit4 FF00-decode disable, bits0-1 type
_REC_C64_BASE = 0xDF02    # $DF02/03 C64 addr LE, $DF04-06 REU addr LE (24-bit),
                          # $DF07/08 length LE, $DF09 IRQ mask, $DF0A addr ctrl
_REC_CMD_REU_TO_C64 = 0x91  # execute now, FF00 trigger disabled, REU→C64
_REC_CMD_C64_TO_REU = 0x90  # not used here: restore goes via SocketDMA REUWRITE (run on one U64 Elite by tests/test_uci_reu_file_live.py, 2026-11-30, n=2)

#: Override reason used for every staging-window / REC write.
_REU_STAGING_OVERRIDE = "reu-snapshot-staging"

#: Where the VICE extract parks the 6510 while the REC fills the staging
#: window: a ``JMP *`` in the cassette buffer, clear of $0800-$87FF.  The
#: prior three bytes are written back afterwards (HARNESS_SCRATCH entry
#: owned by ``snapshot.extract_reu_contents``, transient).
_REU_PARK_ADDR = 0x03C0
#: 6510 status-register interrupt-disable bit.
_FLAG_I = 0x04
#: REC command-register execute bit: set by the command write, cleared by
#: x64sc once the transfer has run (``reu_dma_start``).
_REC_CMD_EXECUTE = 0x80
#: Stale-trap listening window for the extract's one drain.  Longer than
#: the waiters' (``BinaryViceTransport.STALE_TRAP_WINDOW``): it is paid
#: once per extract, and a miss here costs the caller's next resume.
_DRAIN_WINDOW = 0.05
#: Wall-clock bound on one VICE bank transfer (32768 stolen cycles, ~1.67
#: PAL frames of emulated time; the bound only catches a machine that
#: never runs).
_REC_DONE_TIMEOUT = 5.0

# ---------------------------------------------------------------------------
# I/O window constants — see the module docstring's "I/O window" section
# ---------------------------------------------------------------------------

#: Live I/O register window skipped by restore (end exclusive).
_IO_WINDOW_START = 0xD000
_IO_WINDOW_END = 0xE000

#: Color RAM inside the I/O window (end exclusive) — real RAM through the
#: CPU view, side-effect-free to write, so restore keeps it.
_COLOR_RAM_START = 0xD800
_COLOR_RAM_END = 0xDC00

# ---------------------------------------------------------------------------
# Sidecar bundle file names
# ---------------------------------------------------------------------------

_BUNDLE_VSF_NAME = "snapshot.vsf"
_BUNDLE_MANIFEST_NAME = "manifest.json"
_BUNDLE_REU_NAME = "reu.bin"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SnapshotFormatError(ValueError):
    """The .vsf bytes are malformed or not a recognised snapshot."""


class SnapshotRestoreError(RuntimeError):
    """A snapshot layer cannot be restored onto this transport.

    Raised instead of silently skipping a layer — e.g. REU contents on a
    transport without the SocketDMA REUWRITE path.
    """


class REUExtractUnstableError(RuntimeError):
    """The staging window changed between two reads during an REU extract.

    Raised by :func:`extract_reu_contents` on a transport that does not
    halt the CPU on access (Ultimate hardware): the window is read twice
    per bank and the two reads differ, so a running program is writing inside ``$0800-$87FF`` and the
    capture would have been silently wrong.  The window has been restored
    to the bytes stashed BEFORE the extract before this is raised, so the
    program's own writes to the window during the extract are rewound
    (as on every extract).  ``bank`` is the 0-based 32 KB bank,
    ``reu_offset`` the bank's first REU offset, ``staging_addresses`` the
    first (up to eight) differing C64 addresses, ``reu_offsets`` the REU
    offsets they map to and ``total_differing`` how many bytes differ in
    all.
    """

    def __init__(
        self,
        bank: int,
        reu_offset: int,
        staging_addresses: list[int],
        reu_offsets: list[int],
        total_differing: int,
    ) -> None:
        self.bank = bank
        self.reu_offset = reu_offset
        self.staging_addresses = list(staging_addresses)
        self.reu_offsets = list(reu_offsets)
        self.total_differing = total_differing
        shown = ", ".join(
            f"${a:04X} (REU {o:#x})"
            for a, o in zip(self.staging_addresses, self.reu_offsets)
        )
        super().__init__(
            f"REU extract bank {bank}: the staging window changed between "
            f"two reads ({total_differing} byte(s) differ, first {shown}); a "
            f"program is writing inside ${_REU_STAGING_BASE:04X}-"
            f"${_REU_STAGING_BASE + _REU_STAGING_SIZE - 1:04X}. Bring the "
            "machine to an idle state (reset, wait for the new READY. "
            "prompt, then settle about 5 s as a conservative margin; a "
            "zeroing of $0801/$0802 inside the reset was seen, issue #216) "
            "before the extract, or pass check_stable=False to accept the "
            "risk."
        )


# ---------------------------------------------------------------------------
# Snapshot dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """Minimum backend-agnostic C64 state — Phase A scope.

    Attributes
    ----------
    ram:
        Exactly 65536 bytes covering $0000-$FFFF as seen through the
        CPU view at capture time.  For ``$D000-$DFFF`` this means
        *I/O-view* bytes (live VIC-II/SID/CIA/REC register reads plus
        color RAM), NOT the RAM under I/O — neither backend banks out
        I/O for host reads.  ``restore_snapshot`` therefore skips that
        window except color RAM ``$D800-$DBFF`` (see the module
        docstring).
    cpu_port_data:
        CPU port data register ($01), one byte.
    cpu_port_dir:
        CPU port direction register ($00), one byte.
    exrom, game:
        Cartridge control lines from the C64MEM module.  Default to
        ``1`` (high / not asserted / no cart attached).
    reu_size_bytes, reu_contents:
        Optional REU layer.  ``reu_contents`` is the raw expansion-RAM
        dump (up to 16 MB); ``reu_size_bytes`` is the configured REU
        size and defaults to ``len(reu_contents)`` when contents are
        present.  ``None`` (the default) means "not captured" — the
        snapshot round-trips without the layer, and ``.vsf`` emission
        is unaffected (REU bytes travel in the sidecar bundle, not the
        ``.vsf``).
    """

    ram: bytes
    cpu_port_data: int
    cpu_port_dir: int
    exrom: int = 1
    game: int = 1
    reu_size_bytes: int | None = None
    reu_contents: bytes | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ram, (bytes, bytearray)):
            raise TypeError(f"ram must be bytes, not {type(self.ram).__name__}")
        if len(self.ram) != 65536:
            raise ValueError(
                f"ram must be exactly 65536 bytes, got {len(self.ram)}"
            )
        for name in ("cpu_port_data", "cpu_port_dir", "exrom", "game"):
            v = getattr(self, name)
            if not isinstance(v, int) or not 0 <= v <= 0xFF:
                raise ValueError(f"{name} must be a byte 0..255, got {v!r}")
        # Coerce ram to immutable bytes if a bytearray slipped in.
        if isinstance(self.ram, bytearray):
            object.__setattr__(self, "ram", bytes(self.ram))
        self._validate_reu_fields()

    def _validate_reu_fields(self) -> None:
        contents = self.reu_contents
        if contents is not None:
            if not isinstance(contents, (bytes, bytearray)):
                raise TypeError(
                    f"reu_contents must be bytes, not {type(contents).__name__}"
                )
            if isinstance(contents, bytearray):
                contents = bytes(contents)
                object.__setattr__(self, "reu_contents", contents)
            if not 0 < len(contents) <= _REU_MAX_BYTES:
                raise ValueError(
                    f"reu_contents must be 1..{_REU_MAX_BYTES} bytes, "
                    f"got {len(contents)}"
                )
            if self.reu_size_bytes is None:
                object.__setattr__(self, "reu_size_bytes", len(contents))
        size = self.reu_size_bytes
        if size is not None:
            if not isinstance(size, int) or isinstance(size, bool):
                raise ValueError(
                    f"reu_size_bytes must be an int, got {size!r}"
                )
            if not 0 < size <= _REU_MAX_BYTES:
                raise ValueError(
                    f"reu_size_bytes must be 1..{_REU_MAX_BYTES}, got {size}"
                )
            if contents is not None and len(contents) != size:
                raise ValueError(
                    f"reu_contents is {len(contents)} bytes but "
                    f"reu_size_bytes says {size}"
                )

    # ------------------------------------------------------------------
    # VSF codec
    # ------------------------------------------------------------------

    def to_vsf(self, *, template: bytes | None = None) -> bytes:
        """Serialise this snapshot to ``.vsf`` bytes consumable by VICE.

        The result wraps a bundled reference template (or *template*, if
        provided) whose ``C64MEM`` module is replaced with this
        snapshot's contents.  All other modules in the template are
        preserved verbatim — VICE 3.10 refuses snapshots that don't
        carry the full module set.
        """
        if template is None:
            template = _load_template()
        return _replace_c64mem(template, self._build_c64mem_body())

    @classmethod
    def from_vsf(cls, data: bytes) -> Snapshot:
        """Parse a ``.vsf`` and extract RAM + CPU port from ``C64MEM``.

        Other modules are skipped.  Raises :class:`SnapshotFormatError`
        if the file header is bad or the ``C64MEM`` module is missing
        or too short.
        """
        _validate_file_header(data)
        for name, vmajor, vminor, body_start, body_len in _iter_modules(data):
            if name == _C64MEM_MODULE_NAME:
                if body_len < 4 + 65536:
                    raise SnapshotFormatError(
                        f"C64MEM body too short: {body_len} bytes, "
                        f"need >= {4 + 65536}"
                    )
                body = data[body_start : body_start + body_len]
                return cls(
                    cpu_port_data=body[0],
                    cpu_port_dir=body[1],
                    exrom=body[2],
                    game=body[3],
                    ram=bytes(body[4 : 4 + 65536]),
                )
        raise SnapshotFormatError("no C64MEM module found in snapshot")

    # ------------------------------------------------------------------
    # Sidecar bundle codec
    # ------------------------------------------------------------------

    def to_bundle(self, path: "Path | str") -> Path:
        """Write this snapshot as a sidecar bundle directory at *path*.

        The bundle carries the ``.vsf`` plus the layers ``.vsf`` can't:

        * ``snapshot.vsf`` — the full in-band state (also valid alone).
        * ``manifest.json`` — which sidecar layers are present.
        * ``reu.bin`` — raw REU dump, written only when
          :attr:`reu_contents` is set (REU bytes are *not* embedded in
          the ``.vsf``).

        The directory is created if missing; existing bundle files are
        overwritten.  Returns the bundle path.
        """
        path = Path(path)
        path.mkdir(parents=True, exist_ok=True)
        (path / _BUNDLE_VSF_NAME).write_bytes(self.to_vsf())
        manifest: dict = {"format": 1, "reu": None}
        if self.reu_contents is not None:
            (path / _BUNDLE_REU_NAME).write_bytes(self.reu_contents)
            manifest["reu"] = {
                "file": _BUNDLE_REU_NAME,
                "size_bytes": self.reu_size_bytes,
            }
        (path / _BUNDLE_MANIFEST_NAME).write_text(
            json.dumps(manifest, indent=2) + "\n"
        )
        return path

    @classmethod
    def from_bundle(cls, path: "Path | str") -> Snapshot:
        """Load a snapshot from a sidecar bundle directory.

        Reads ``snapshot.vsf`` for the in-band layers and ``reu.bin``
        (when present) for the REU layer.  A manifest ``size_bytes``
        that disagrees with the actual ``reu.bin`` length raises
        :class:`SnapshotFormatError`.
        """
        path = Path(path)
        vsf_path = path / _BUNDLE_VSF_NAME
        if not vsf_path.is_file():
            raise SnapshotFormatError(
                f"bundle at {path} has no {_BUNDLE_VSF_NAME}"
            )
        snap = cls.from_vsf(vsf_path.read_bytes())

        manifest: dict = {}
        manifest_path = path / _BUNDLE_MANIFEST_NAME
        if manifest_path.is_file():
            try:
                loaded = json.loads(manifest_path.read_text())
            except ValueError as exc:
                raise SnapshotFormatError(
                    f"bundle manifest at {manifest_path} unreadable: {exc}"
                ) from exc
            if isinstance(loaded, dict):
                manifest = loaded

        reu_path = path / _BUNDLE_REU_NAME
        if reu_path.is_file():
            contents = reu_path.read_bytes()
            reu_meta = manifest.get("reu")
            declared = (
                reu_meta.get("size_bytes")
                if isinstance(reu_meta, dict)
                else None
            )
            if isinstance(declared, int) and declared != len(contents):
                raise SnapshotFormatError(
                    f"{_BUNDLE_REU_NAME} is {len(contents)} bytes but the "
                    f"manifest declares {declared}"
                )
            snap = replace(
                snap, reu_contents=contents, reu_size_bytes=len(contents)
            )
        return snap

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _build_c64mem_body(self) -> bytes:
        return (
            bytes([self.cpu_port_data, self.cpu_port_dir, self.exrom, self.game])
            + self.ram
            + b"\x00" * _C64MEM_TRAILER_LEN
        )


# ---------------------------------------------------------------------------
# Public functions
# ---------------------------------------------------------------------------


def extract_snapshot(
    transport: "C64Transport",
    *,
    include_reu: bool = False,
    reu_size_bytes: int | None = None,
    reu_settle: float = 0.05,
    reu_check_stable: bool = True,
    reu_method: str = "auto",
) -> Snapshot:
    """Read RAM + CPU port out of any ``C64Transport``-conforming backend.

    Reads ``$0000-$FFFF`` and the two CPU port registers and packages
    them into a :class:`Snapshot`.  On VICE the read halts the 6510 and
    leaves it halted, so the image is one consistent instant; the U64
    reads all 64 KiB in one ``readmem``, which the firmware serves with the
    6510 stopped for the whole copy (#573; by source, not timed), so do not
    take a snapshot during IEC I/O.  The backend's chunking handles any
    transport-level size limits.  The read goes through the CPU view,
    so the ``$D000-$DFFF`` slice of :attr:`Snapshot.ram` holds I/O-view
    bytes (register reads + color RAM), not RAM under I/O — see the
    module docstring; ``restore_snapshot`` skips that window apart from
    color RAM.

    With ``include_reu=True`` the REU contents are additionally captured
    via the 32 KB staging window (see :func:`extract_reu_contents` —
    slow: ~30 s / 16 MB at native speed on U64 hardware).  The REU size
    is taken from *reu_size_bytes*, or auto-detected from the device
    config when the transport exposes an Ultimate 64 ``client``.
    *reu_settle* is the per-bank settle delay forwarded to the staging
    extract; *reu_check_stable* is forwarded as its ``check_stable`` (on
    hardware the extract raises :class:`REUExtractUnstableError` when the
    staging window changes between two reads; ``False`` accepts the risk).
    *reu_method* is forwarded as ``method`` (``"auto"``, ``"file"`` or
    ``"staging"``); see :func:`extract_reu_contents`.
    """
    ram = transport.read_memory(0x0000, 65536)
    if len(ram) != 65536:
        raise RuntimeError(
            f"transport.read_memory(0x0000, 65536) returned {len(ram)} bytes"
        )
    reu_contents: bytes | None = None
    if include_reu:
        if reu_size_bytes is None:
            reu_size_bytes = _detect_reu_size(transport)
        reu_contents = extract_reu_contents(
            transport, reu_size_bytes, settle=reu_settle,
            check_stable=reu_check_stable, method=reu_method,
        )
    # CPU port registers are at $00 (direction) and $01 (data) — already
    # included in the RAM read, but we mirror them into the dedicated
    # fields so the Snapshot is self-describing.
    return Snapshot(
        ram=ram,
        cpu_port_data=ram[0x01],
        cpu_port_dir=ram[0x00],
        reu_size_bytes=reu_size_bytes if include_reu else None,
        reu_contents=reu_contents,
    )


def restore_snapshot(
    transport: "C64Transport",
    snap: Snapshot,
    *,
    override_memory_policy: bool = True,
    restore_reu: bool = True,
) -> None:
    """Write RAM and CPU port back through the transport.  On VICE the
    machine is left halted (binary monitor); resume to run the restored
    image.

    The RAM image is restored in three slices — ``$0000-$CFFF``, color
    RAM ``$D800-$DBFF``, and ``$E000-$FFFF``.  The rest of the I/O
    window ``$D000-$D7FF`` / ``$DC00-$DFFF`` is **skipped**: host
    writes land in live VIC/SID/CIA/REC registers (neither backend
    banks out I/O), and in particular a byte with bit7|bit4 set written
    to the REC command register ``$DF01`` would fire an immediate REU
    DMA with stale address/length registers, clobbering just-restored
    RAM.  Register-layer restore is a later phase (module docstring).
    Color RAM is kept because through the CPU view it *is* the real
    color RAM and its writes are side-effect-free.

    The writes will collide with most ``MemoryPolicy`` reserved
    regions; by default each underlying ``write_memory`` carries
    ``override="snapshot-restore"`` so the restore proceeds, and a
    single WARNING is logged at the start so the bulk override stays
    visible.  Pass ``override_memory_policy=False`` to force the writes
    through the policy unchanged — useful when you've engineered a
    policy that explicitly permits the snapshot's footprint.

    When the snapshot carries REU contents they are restored after the
    RAM image: the REU is enabled at the snapshot's size via the
    generation-aware ``set_reu`` helper (when the transport exposes an
    Ultimate 64 ``client``), then the contents go over the transport's
    managed SocketDMA ``REUWRITE`` path.  There is **no REST fallback**
    for REU memory — an unavailable SocketDMA service raises
    ``Ultimate64Error``, and a transport without the SocketDMA path at
    all (e.g. VICE) raises :class:`SnapshotRestoreError`.  Pass
    ``restore_reu=False`` to skip the REU layer explicitly (never
    skipped silently).
    """
    override: str | None = "snapshot-restore" if override_memory_policy else None
    policy = getattr(transport, "memory_policy", None)
    if override_memory_policy and policy is not None:
        try:
            reserved = getattr(policy, "reserved_regions", ())
            n = len(reserved)
        except Exception:
            n = 0
        if n:
            _log.warning(
                "Snapshot restore bypassing MemoryPolicy reserved regions: %d",
                n,
            )

    # Write the RAM image around the live I/O window (backend chunks as
    # needed).  $D000-$DFFF is never written wholesale: only color RAM
    # ($D800-$DBFF, real RAM through the CPU view, side-effect-free) is
    # restored — see the docstring above and the module docstring.
    transport.write_memory(
        0x0000, snap.ram[:_IO_WINDOW_START], override=override
    )
    transport.write_memory(
        _COLOR_RAM_START,
        snap.ram[_COLOR_RAM_START:_COLOR_RAM_END],
        override=override,
    )
    transport.write_memory(
        _IO_WINDOW_END, snap.ram[_IO_WINDOW_END:], override=override
    )
    # Then force the CPU port data/direction to the snapshot values.
    # (Already covered by the RAM write above, but explicit is safer in
    # case the backend treats those addresses specially.)
    transport.write_memory(0x0000, bytes([snap.cpu_port_dir]), override=override)
    transport.write_memory(0x0001, bytes([snap.cpu_port_data]), override=override)

    if snap.reu_contents is not None and restore_reu:
        _restore_reu(transport, snap)


# ---------------------------------------------------------------------------
# REU layer — staging-window extract + SocketDMA restore
# ---------------------------------------------------------------------------


def extract_reu_contents(
    transport: "C64Transport",
    size_bytes: int,
    *,
    settle: float = 0.05,
    pause: bool = False,
    check_stable: bool = True,
    method: str = "auto",
    file_timeout: float | None = None,
) -> bytes:
    """Read *size_bytes* of REU expansion memory.

    **Method (*method*).** ``"auto"`` (the default): on an Ultimate hardware
    transport and a REU of at least 512 KB
    (``uci_reu_file.REU_FILE_AUTO_MIN_BYTES``; below that ``auto`` stages
    without reading the device, because staging was measured faster at
    128 KB) use the file path (:func:`~c64_test_harness.uci_reu_file.extract_reu_via_file`:
    the firmware saves the REU to a file on the device's storage and the
    file is fetched) when its prerequisites hold, and otherwise the staging
    window below exactly as before, logging at INFO which one ran and, on a
    fallback, which prerequisite failed. ``"file"`` requires the file path
    and raises :class:`~c64_test_harness.uci_reu_file.REUFileUnavailableError`
    (``.prerequisite``) when one does not hold, at any size. ``"staging"`` always uses the
    staging window, which is the way to get the pre-0.16 behaviour. Any
    other transport (VICE, fakes) has no file path and always stages. The
    file path needs a BASIC prompt on a running machine, the Command
    Interface enabled (``auto`` enables a ``Disabled`` item in RAM just for
    the save and puts it back, read back; set the environment variable
    ``C64TEST_REU_EXTRACT_STAGING=1``, read at each call, to make ``auto``
    always stage, whatever the device's state, and change no config;
    ``method="file"`` never enables it and ignores the variable), FTP
    File Service enabled, a writable volume and a ``MemoryPolicy`` that
    accepts the routine's writes; it leaves the device configuration, files
    and directories as found, and does not use the staging window or park
    the CPU. **It does overwrite ``$C000-$C3FF`` (not restored), use the
    keyboard buffer and type a ``SYS`` line on the screen. If the machine
    is not at a prompt and the checks miss it, the call times out and the
    6510 is reset.** Timings and the checks' limits: docs/snapshot_interop.md.
    *file_timeout* bounds the
    firmware's command on that path (default scaled with the size). The rest
    of this docstring describes the staging window. *settle*, *pause* and
    *check_stable* only apply there.

    **Staging window.**

    Neither U64 generation exposes a REST endpoint for REU readback (the
    upstream request, GideonZ/1541ultimate#697, is still open; its thread
    moved from the originally proposed ``machine:reumem`` verb to
    ``readmem`` with ``space=reu``), so the extract stages each bank
    through C64 RAM:

    1. Stash the 32 KB staging window ``$0800-$87FF``.
    2. Per 32 KB bank: program an REU→C64 transfer through the REC
       registers (``$DF02-$DF0A`` then the command at ``$DF01``), resume
       the CPU on VICE (below), wait *settle* seconds for the DMA to
       land, and read the window back.
    3. Restore the original 32 KB.

    ``pause=True`` requests a CPU pause around the extract
    (``transport.client.pause()`` when available), but **must not be
    used on Ultimate hardware**: live-verified on C64U fw 1.1.0
    (2026-07-21), ``machine:pause`` freezes the whole machine clock
    including the REC's DMA engine, so the staged transfers never
    execute and the extract returns stale RAM. The default therefore
    runs unpaused — the capture is not atomic, so ensure the running
    program isn't actively mutating REU during the extract.

    VICE has the same property for a different reason (issue #514):
    x64sc's REC only pulls BA on the command write and performs the
    transfer from the CPU loop (``c64/cart/reu.c`` ``reu_dma``), which
    does not run while the binary monitor holds the machine.  So on a
    transport whose accesses halt the CPU the extract **resumes after
    each command write** and polls the REC command register until its
    execute bit clears -- the transfer runs synchronously once the CPU
    runs, but a single resume does not guarantee a cycle has run before
    the next command is serviced -- so *settle* is not slept there.
    Before this the VICE extract returned the staging window's own RAM
    -- and the transfer it had armed ran on the caller's next resume,
    *after* the write-back, overwriting the window with REU data.

    Resuming means the CPU runs between command and read, so on VICE
    the extract first **parks the 6510 outside the window**: it saves
    ``PC``/``FL``, writes ``JMP *`` at ``$03C0`` (the cassette buffer),
    sets ``PC`` there with ``I`` set so no IRQ handler runs either, and
    afterwards writes back those three bytes and the saved ``PC``/``FL``.
    A program executing inside ``$0800-$87FF`` therefore never runs REU
    data (a KIL-filled bank used to jam it) and carries on where it was
    halted.  An NMI is not masked by ``I``; a program whose NMI handler
    lives in the window is not protected.  A halting transport without
    ``read_registers``/``set_registers`` cannot be parked and is
    extracted unparked.  *pause* has no effect on VICE.  The machine is
    left halted on return, and the caller's next ``resume()`` runs it:
    each transfer stalls the CPU for ~1.67 PAL frames with a command
    waiting, which makes VICE queue a spare monitor trap, and the extract
    spends a confirmed resume on those while still parked (#516
    re-verify; before, the caller's first resume ran nothing, 8/8).

    All staging/REC writes carry ``override="reu-snapshot-staging"`` so
    a strict :class:`~c64_test_harness.MemoryPolicy` doesn't block them.
    The REC register file itself is clobbered (its state is not part of
    the snapshot).

    **Stability check (``check_stable``, default on).**  On a transport that
    does not halt the CPU on access (Ultimate hardware) a program that
    writes inside the window during the extract corrupts the capture
    without any error (measured on an Ultimate 64 Elite: a stub
    incrementing eight window bytes corrupted 10 of 10 extracts, 0 of 10 on
    an idle machine, #648).  So each bank is read twice and, if the two
    reads differ, :class:`REUExtractUnstableError` is raised after the
    window has been restored (to the bytes stashed before the extract: a
    running program's own writes to the window during the extract are
    rewound, as before).  A short second read is a ``RuntimeError`` like a
    short first read.  Reset first and let the machine idle: reset, wait for
    the new ``READY.``, then settle about 5 s as a conservative margin (#216
    saw ``$0801/$0802`` zeroed 2-5 s after a banner that could be the old
    prompt; #664).  On an
    Ultimate 64 Elite (a 3.15a development build based on upstream master)
    a run that wrote non-zero bytes right after the new ``READY.`` and
    sampled them for 10 s (n=10 resets) saw them zeroed at 2.33 s after the
    reset call when written before that instant (3 of 10) and unchanged
    otherwise, and six later writes (+0.5, +1.5, +3 s) never changed; an
    earlier n=13 sampling of ``$0800-$0810`` that pre-set the bytes before
    the reset could not have seen a write of the same value.  That says
    nothing about other firmware.  The
    check **cannot prove** the capture clean when the reads agree: a writer
    slower than the gap between the two reads, or one that writes the same
    value, slips through, and a write that lands between the DMA and the
    first read is invisible to it.  **Not protected:** a transport that halts the CPU
    on access (VICE; or a halting transport that cannot park): the CPU is
    stopped through both reads so the check could never fire, and the hazard
    there, writes while the CPU runs between the commands before the first
    read, is not detected (VICE parks the CPU, which covers it; other
    halting transports are unprotected).  Those make no second read.  ``check_stable=False`` skips
    the check; it costs one extra window read per bank.

    Cost: ~30 s / 16 MB at native speed on U64 hardware (turbo helps);
    on VICE ~1.67 PAL frames of emulated time per 32 KB bank (32768
    stolen cycles), spent parked.
    """
    if not isinstance(size_bytes, int) or isinstance(size_bytes, bool):
        raise ValueError(f"size_bytes must be an int, got {size_bytes!r}")
    if not 0 < size_bytes <= _REU_MAX_BYTES:
        raise ValueError(
            f"size_bytes must be 1..{_REU_MAX_BYTES}, got {size_bytes}"
        )
    if method not in _REU_EXTRACT_METHODS:
        raise ValueError(
            f"method must be one of {_REU_EXTRACT_METHODS}, got {method!r}"
        )

    from .uci_reu_file import REU_FILE_AUTO_MIN_BYTES

    if method == "auto" and size_bytes < REU_FILE_AUTO_MIN_BYTES:
        # Checked first: it reads nothing from the device and writes nothing.
        _log.info(
            "extract_reu_contents: staging window used; the file path is not "
            "tried below %d bytes (reu-size-below-threshold), staging is faster "
            "there", REU_FILE_AUTO_MIN_BYTES)
    elif method == "auto" and _reu_extract_forced_staging():
        _log.info(
            "extract_reu_contents: staging window used; %s is set, so auto "
            "never takes the file path and changes no device config",
            REU_EXTRACT_STAGING_ENV)
    elif method != "staging":
        from .uci_reu_file import (
            REUFileUnavailableError,
            extract_reu_via_file,
        )

        try:
            data = extract_reu_via_file(
                transport, size_bytes, timeout=file_timeout,
                enable_command_interface=(method == "auto"),
            )
        except REUFileUnavailableError as exc:
            if method == "file":
                raise
            _log.info(
                "extract_reu_contents: staging window used; the file path "
                "is unavailable (%s): %s", exc.prerequisite, exc,
            )
        else:
            _log.info("extract_reu_contents: file path used (%d bytes)", len(data))
            return data
    else:
        _log.info("extract_reu_contents: staging window used (requested)")
    return _extract_via_staging(
        transport, size_bytes, settle=settle, pause=pause,
        check_stable=check_stable,
    )


#: Set (``1``/``true``/``yes``/``on``), read at every call, to make
#: ``extract_reu_contents(method="auto")`` always stage: it never takes the
#: file path and so changes no device config (no ``Command Interface``,
#: no ``REU Preload Image``), whatever the device's state. ``method="file"``
#: is not affected.
REU_EXTRACT_STAGING_ENV = "C64TEST_REU_EXTRACT_STAGING"


def _reu_extract_forced_staging() -> bool:
    from .config import env_flag

    return bool(env_flag(REU_EXTRACT_STAGING_ENV))


def _extract_via_staging(
    transport: "C64Transport",
    size_bytes: int,
    *,
    settle: float,
    pause: bool,
    check_stable: bool,
) -> bytes:
    """The staging-window extract; see :func:`extract_reu_contents`."""
    halts = _access_halts_cpu(transport)
    if not (halts and _can_park(transport)):
        _warn_if_layout_overlaps_staging_window(transport)
    paused = _try_pause(transport) if pause else False
    try:
        saved = transport.read_memory(_REU_STAGING_BASE, _REU_STAGING_SIZE)
        unpark = _park_outside_staging_window(transport) if halts else None
        try:
            out = bytearray()
            for reu_offset in range(0, size_bytes, _REU_STAGING_SIZE):
                n = min(_REU_STAGING_SIZE, size_bytes - reu_offset)
                _rec_transfer(
                    transport,
                    reu_offset=reu_offset,
                    length=n,
                    command=_REC_CMD_REU_TO_C64,
                )
                if halts:
                    _run_rec_transfer(transport, reu_offset)
                elif settle > 0:
                    time.sleep(settle)
                bank = transport.read_memory(_REU_STAGING_BASE, n)
                if len(bank) != n:
                    raise RuntimeError(
                        f"staging window read returned {len(bank)} bytes, "
                        f"expected {n} (REU offset {reu_offset:#x})"
                    )
                if check_stable and not halts:
                    again = transport.read_memory(_REU_STAGING_BASE, n)
                    if len(again) != n:
                        raise RuntimeError(
                            f"staging window second read returned "
                            f"{len(again)} bytes, expected {n} "
                            f"(REU offset {reu_offset:#x})"
                        )
                    if bytes(again) != bytes(bank):
                        diff = [
                            i for i in range(min(len(again), n))
                            if again[i] != bank[i]
                        ]
                        raise REUExtractUnstableError(
                            reu_offset // _REU_STAGING_SIZE,
                            reu_offset,
                            [_REU_STAGING_BASE + i for i in diff[:8]],
                            [reu_offset + i for i in diff[:8]],
                            len(diff),
                        )
                out += bank
            if unpark is not None:
                _drain_stale_monitor_traps(transport)
            return bytes(out)
        finally:
            try:
                transport.write_memory(
                    _REU_STAGING_BASE, saved, override=_REU_STAGING_OVERRIDE
                )
            finally:
                if unpark is not None:
                    unpark()
    finally:
        if paused:
            transport.resume()


def _run_rec_transfer(transport: "C64Transport", reu_offset: int) -> None:
    """Resume a halted x64sc until the armed REC transfer has run.

    x64sc performs the transfer from the CPU loop, and the command write
    left the CPU halted.  One resume is not enough: measured, a read sent
    straight after it saw the previous bank in 2 of 4 banks -- the monitor
    can service the next command before the CPU has run a cycle.  So this
    polls the command register's execute bit (cleared by
    ``reu_dma_start``), resuming after every poll, until it clears.  Not
    the quiet resume: a resume that fails here must not yield stale data.
    """
    deadline = time.monotonic() + _REC_DONE_TIMEOUT
    while True:
        transport.resume()
        if not transport.read_memory(_REC_COMMAND, 1)[0] & _REC_CMD_EXECUTE:
            return
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"REC transfer at REU offset {reu_offset:#x} never ran: the "
                f"execute bit at ${_REC_COMMAND:04X} stayed set for "
                f"{_REC_DONE_TIMEOUT} s of resumes"
            )


def _drain_stale_monitor_traps(transport: "C64Transport") -> None:
    """Consume the spare monitor traps the transfers left, while parked.

    Each transfer stalls the CPU for ~1.67 PAL frames with the next
    command already on the socket, and VICE queues a monitor trap at every
    vsync that sees it; the spare one re-enters the monitor on the next
    EXIT.  Left alone, that EXIT is the caller's first ``resume()`` after
    the extract, and it ran nothing (#516 re-verify, 3/3 and 8/8).  So the
    extract resumes the parked CPU until an EXIT is not swallowed; the
    write-back that follows halts it again with one ordinary trap.
    """
    confirmed = getattr(transport, "_resume_confirmed", None)
    if callable(confirmed) and not confirmed(window=_DRAIN_WINDOW):
        _log.warning(
            "extract_reu_contents: the parked CPU kept stopping after "
            "resume(); the caller's next resume may not run the program"
        )


def _can_park(transport: "C64Transport") -> bool:
    return callable(getattr(transport, "read_registers", None)) and callable(
        getattr(transport, "set_registers", None)
    )


def _park_outside_staging_window(transport: "C64Transport"):
    """Park a halted 6510 on ``JMP *`` at :data:`_REU_PARK_ADDR`, IRQs off.

    Returns the callable that undoes it (park bytes, then ``PC``/``FL``),
    or ``None`` when the transport cannot report and set registers.  Only
    ``PC`` and ``FL`` are changed, so only they are put back: ``JMP *``
    touches no other register, and with ``I`` set no IRQ pushes a frame.
    """
    if not _can_park(transport):
        return None
    set_regs = transport.set_registers
    regs = transport.read_registers()
    if "PC" not in regs or "FL" not in regs:
        return None
    restore = {"PC": regs["PC"], "FL": regs["FL"]}
    prior = transport.read_memory(_REU_PARK_ADDR, 3)
    transport.write_memory(
        _REU_PARK_ADDR,
        bytes([0x4C, _REU_PARK_ADDR & 0xFF, _REU_PARK_ADDR >> 8]),
        override=_REU_STAGING_OVERRIDE,
    )
    try:
        set_regs({"PC": _REU_PARK_ADDR, "FL": regs["FL"] | _FLAG_I})
    except BaseException:
        # Not parked, so nothing will unpark: put the three bytes back now
        # rather than leave a JMP * in the cassette buffer.
        transport.write_memory(
            _REU_PARK_ADDR, prior, override=_REU_STAGING_OVERRIDE
        )
        raise

    def unpark() -> None:
        try:
            transport.write_memory(
                _REU_PARK_ADDR, prior, override=_REU_STAGING_OVERRIDE
            )
        finally:
            set_regs(restore)

    return unpark


def _warn_if_layout_overlaps_staging_window(transport: "C64Transport") -> None:
    """Warn when the transport's policy declares RAM inside the staging window.

    The window is filled by REC DMA, not by a host ``write_memory`` — the
    host only programs ``$DF01-$DF0A`` — so :class:`MemoryPolicy` never
    sees the clobber and cannot block it (issue #169 review).  The extract
    runs unpaused by default (and must on Ultimate hardware), so a program
    executing from ``$0801-$87FF`` runs REU data while the extract is in
    flight; writing the original bytes back afterwards does not undo
    PC/stack/side effects.  Say so up front.

    Called for every transport the extract cannot park: hardware, and a
    halting transport without ``read_registers``/``set_registers``.  It
    used to skip every VICE-shaped transport on the belief that the
    binary monitor holds the machine for the whole extract; it cannot,
    because x64sc performs the REC transfer only while the CPU runs, so
    the extract resumes after each command write (issue #514).  A
    parkable VICE transport is safe because the CPU is parked outside the
    window meanwhile (an NMI handler in the window is the residue, noted
    on :func:`extract_reu_contents`).
    """
    policy = getattr(transport, "memory_policy", None)
    overlaps = getattr(policy, "harness_scratch_overlaps", None)
    if overlaps is None:
        return
    window_end = _REU_STAGING_BASE + _REU_STAGING_SIZE
    hits = [
        reserved
        for reserved, scratch in overlaps(include_transient=True)
        if scratch.start == _REU_STAGING_BASE and scratch.end == window_end
    ]
    if not hits:
        return
    warnings.warn(
        f"extract_reu_contents: the REU staging window "
        f"${_REU_STAGING_BASE:04X}-${window_end - 1:04X} overlaps declared "
        f"region(s) {', '.join(str(r) for r in hits)}. The window is filled "
        f"by REC DMA (not a host write — MemoryPolicy cannot block it) while "
        f"the CPU keeps running; code executing from that span meanwhile "
        f"runs REU data, and writing the original bytes back afterwards does "
        f"not undo PC/stack/side effects. Stop the program, or keep it out of "
        f"the window, before extracting.",
        stacklevel=3,
    )


def _rec_transfer(
    transport: "C64Transport",
    *,
    reu_offset: int,
    length: int,
    command: int,
) -> None:
    """Program one REC transfer: address/length registers, then command.

    The command byte is written last — with bit 4 set (FF00 decode
    disabled) the transfer executes immediately on the command write.

    :raises ValueError: *length* is not 1..65536 (the length registers hold
        a 16-bit count and the REC reads 0 as 65536, so 0 would program a
        64 KB transfer and 65537 or more would be cut to its low 16 bits);
        or the range crosses a 512 KB line of the REU (the REC does not
        carry into the next bank there; the part past the line lands 512 KB
        lower, measured on both bench devices, #607; VICE 3.10 ``reu.c``,
        source read in review, increments only the low 19 bits of the REU
        address and latches the upper bank bits, so the guard applies on
        VICE too). Split the transfer at the line. Refused before anything
        is written.
    """
    if not 1 <= length <= 0x10000:
        raise ValueError(
            f"REC transfer length must be 1..65536, got {length}")
    if reu_offset // _REC_LINE != (reu_offset + length - 1) // _REC_LINE:
        raise ValueError(
            f"REC transfer of {length} bytes at REU offset {reu_offset:#x} crosses a "
            "512 KB line; the REC does not carry into the next bank there (the part "
            "past the line lands 512 KB lower). Split it at the line."
        )
    regs = bytes(
        [
            _REU_STAGING_BASE & 0xFF,          # $DF02 C64 base low
            (_REU_STAGING_BASE >> 8) & 0xFF,   # $DF03 C64 base high
            reu_offset & 0xFF,                 # $DF04 REU addr low
            (reu_offset >> 8) & 0xFF,          # $DF05 REU addr high
            (reu_offset >> 16) & 0xFF,         # $DF06 REU bank
            length & 0xFF,                     # $DF07 length low
            (length >> 8) & 0xFF,              # $DF08 length high
            0x00,                              # $DF09 IRQ mask: none
            0x00,                              # $DF0A addr control: both inc
        ]
    )
    transport.write_memory(_REC_C64_BASE, regs, override=_REU_STAGING_OVERRIDE)
    transport.write_memory(
        _REC_COMMAND, bytes([command]), override=_REU_STAGING_OVERRIDE
    )


def _try_pause(transport: "C64Transport") -> bool:
    """Pause the CPU when the backend offers a way to; report success.

    The ``C64Transport`` protocol has ``resume()`` but no ``pause()``;
    on the Ultimate 64 the pause lives on the REST client.
    """
    client = getattr(transport, "client", None)
    pause = getattr(client, "pause", None)
    if callable(pause):
        pause()
        return True
    return False


def _detect_reu_size(transport: "C64Transport") -> int:
    """Auto-detect the configured REU size from an Ultimate 64 transport."""
    client = getattr(transport, "client", None)
    if client is None:
        raise ValueError(
            "cannot auto-detect the REU size on this transport (no Ultimate "
            "64 client attached) — pass reu_size_bytes= explicitly"
        )
    from .backends.ultimate64_helpers import get_reu_config
    from .backends.ultimate64_schema import _REU_SIZE_BYTES

    enabled, size_str = get_reu_config(client)
    if not enabled:
        raise ValueError(
            "REU is disabled in the device configuration — enable it (e.g. "
            "set_reu(client, True, size=...)) or pass reu_size_bytes= "
            "explicitly"
        )
    size = _REU_SIZE_BYTES.get(size_str)
    if size is None:
        raise ValueError(
            f"device reports unknown REU Size {size_str!r} — pass "
            "reu_size_bytes= explicitly"
        )
    return size


def _restore_reu(transport: "C64Transport", snap: Snapshot) -> None:
    """Restore ``snap.reu_contents`` via the SocketDMA REUWRITE path."""
    assert snap.reu_contents is not None
    reu_writer = getattr(transport, "socket_dma_reu_write", None)
    if not callable(reu_writer):
        raise SnapshotRestoreError(
            "snapshot carries REU contents but this transport has no "
            "SocketDMA REUWRITE path (Ultimate64Transport."
            "socket_dma_reu_write). REU restore has no REST or VICE-monitor "
            "fallback — restore onto an Ultimate64Transport with the "
            "device's 'Ultimate DMA Service' enabled, or pass "
            "restore_reu=False to skip the REU layer explicitly."
        )
    client = getattr(transport, "client", None)
    if client is not None:
        # Generation-aware enable: neither the C64U nor the U64E on fw 3.15
        # has a "REU" Cartridge preset (only U64E 3.14 did) — set_reu
        # probes and writes only what the firmware accepts.
        from .backends.ultimate64_helpers import set_reu
        from .backends.ultimate64_schema import reu_size_enum

        set_reu(client, True, size=reu_size_enum(snap.reu_size_bytes))
    reu_writer(0, snap.reu_contents)


# ---------------------------------------------------------------------------
# VSF helpers (file-level)
# ---------------------------------------------------------------------------


def _load_template() -> bytes:
    try:
        return _TEMPLATE_PATH.read_bytes()
    except FileNotFoundError as exc:
        raise SnapshotFormatError(
            f"bundled .vsf template not found at {_TEMPLATE_PATH}; "
            "the c64-test-harness install is missing the snapshot fixture"
        ) from exc


def _validate_file_header(data: bytes) -> None:
    if len(data) < _VSF_FILE_HEADER_LEN:
        raise SnapshotFormatError(
            f".vsf shorter than file header: {len(data)} < {_VSF_FILE_HEADER_LEN}"
        )
    if data[:19] != _VSF_MAGIC:
        raise SnapshotFormatError(
            f".vsf magic mismatch: got {data[:19]!r}, want {_VSF_MAGIC!r}"
        )
    major = data[0x13]
    if major != _VSF_FORMAT_MAJOR:
        raise SnapshotFormatError(
            f".vsf format major {major} unsupported; expected {_VSF_FORMAT_MAJOR}"
        )
    # Minor is informational only; accept anything VICE accepts.
    if data[0x25 : 0x25 + len(_VSF_VERSION_TAG)] != _VSF_VERSION_TAG:
        raise SnapshotFormatError(
            ".vsf missing or malformed VICE Version sub-header"
        )


def _iter_modules(data: bytes):
    """Yield ``(name_bytes_stripped, vmajor, vminor, body_start, body_len)``
    for each module in *data*.  Stops cleanly on truncation.
    """
    offset = _VSF_FILE_HEADER_LEN
    n = len(data)
    while offset + _MODULE_HEADER_LEN <= n:
        name_field = data[offset : offset + _MODULE_NAME_LEN]
        name = name_field.rstrip(b"\x00")
        vmajor = data[offset + 16]
        vminor = data[offset + 17]
        mod_size = struct.unpack_from("<I", data, offset + 18)[0]
        if mod_size < _MODULE_HEADER_LEN or offset + mod_size > n:
            break
        body_start = offset + _MODULE_HEADER_LEN
        body_len = mod_size - _MODULE_HEADER_LEN
        yield name, vmajor, vminor, body_start, body_len
        offset += mod_size


def _replace_c64mem(template: bytes, new_body: bytes) -> bytes:
    """Return *template* with its ``C64MEM`` module body replaced.

    Preserves all other modules and the file header verbatim.
    """
    _validate_file_header(template)
    if len(new_body) != _C64MEM_BODY_LEN:
        raise ValueError(
            f"C64MEM body must be {_C64MEM_BODY_LEN} bytes, got {len(new_body)}"
        )
    for name, _vmaj, _vmin, body_start, body_len in _iter_modules(template):
        if name == _C64MEM_MODULE_NAME:
            # Rebuild the module header so VMAJOR/VMINOR/size match the
            # new body (in case the template uses a different VMINOR or
            # body size than what we emit).
            mod_size = _MODULE_HEADER_LEN + len(new_body)
            mod_header = (
                _C64MEM_MODULE_NAME
                + b"\x00" * (_MODULE_NAME_LEN - len(_C64MEM_MODULE_NAME))
                + bytes([_C64MEM_VMAJOR, _C64MEM_VMINOR])
                + struct.pack("<I", mod_size)
            )
            mod_start = body_start - _MODULE_HEADER_LEN
            mod_end = body_start + body_len
            return template[:mod_start] + mod_header + new_body + template[mod_end:]
    raise SnapshotFormatError("template has no C64MEM module to replace")


# ---------------------------------------------------------------------------
# Reserved for future helpers (no public surface).
# ---------------------------------------------------------------------------


def _build_file_header(
    *,
    minor: int = _VSF_FORMAT_MINOR,
    machine: bytes = _VSF_MACHINE_NAME,
    release: tuple[int, int, int, int] = _VSF_RELEASE_DEFAULT,
    svn: int = 0,
) -> bytes:
    """Build a standalone 58-byte VSF file header.

    Currently unused by :meth:`Snapshot.to_vsf` (which wraps a bundled
    template), but kept here as the canonical reference for the byte
    layout — invoked by tests and useful as Phase B/D scaffolding when
    we eventually emit snapshots from scratch.
    """
    if len(machine) > _VSF_MACHINE_FIELD_LEN:
        raise ValueError(f"machine name {machine!r} too long")
    field_machine = machine + b"\x00" * (_VSF_MACHINE_FIELD_LEN - len(machine))
    return (
        _VSF_MAGIC
        + bytes([_VSF_FORMAT_MAJOR, minor])
        + field_machine
        + _VSF_VERSION_TAG
        + bytes(release)
        + struct.pack("<I", svn)
    )
