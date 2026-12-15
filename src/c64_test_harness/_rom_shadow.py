"""Address ranges a host read-back cannot confirm (ROM and I/O window).

Shared by ``execute.run_prg_via_sys`` (issue #532) and the SocketDMA write
verify (issue #649).  Pure; no I/O.
"""

from __future__ import annotations

#: Address ranges where the host's read-back sees ROM, not the RAM it wrote,
#: in the default memory map (``$01`` = ``$37``, the state at ``READY.``).  A
#: write there still lands in the RAM underneath, but a read cannot confirm it
#: (issue #532).  ``(first, last, name)``, inclusive.
_ROM_SHADOWED_RANGES = (
    (0xA000, 0xBFFF, "BASIC ROM"),
    (0xE000, 0xFFFF, "KERNAL ROM"),
)

#: The I/O window: at the default map a host write here reaches chip
#: registers (VIC/SID/CIA/colour RAM), not RAM, so a PRG body there is refused.
_IO_WINDOW = (0xD000, 0xDFFF)


def _rom_shadow_plan(load_addr: int, length: int):
    """Split a body at *load_addr* into ROM-shadowed spans.

    Returns ``(io_overlap, skipped)``.  *io_overlap* is the ``(first, last)``
    overlap with the I/O window or ``None``; *skipped* lists
    ``(first, last, name)`` for each ROM-shadowed range the body touches,
    clipped to the body.  Pure: no I/O.
    """
    if length <= 0:
        return None, []
    lo, hi = load_addr, min(load_addr + length - 1, 0xFFFF)
    io = None
    if lo <= _IO_WINDOW[1] and hi >= _IO_WINDOW[0]:
        io = (max(lo, _IO_WINDOW[0]), min(hi, _IO_WINDOW[1]))
    skipped = [
        (max(lo, a), min(hi, b), name)
        for a, b, name in _ROM_SHADOWED_RANGES
        if lo <= b and hi >= a
    ]
    return io, skipped


def _readable_tail_span(addr: int, length: int, max_len: int = 16):
    """Return ``(offset, n)`` of the last bytes of a write that read back as RAM.

    The span is ``[addr, addr+length)``.  Bytes under BASIC/KERNAL ROM or in
    the I/O window are excluded; the result is the last contiguous readable
    run, at most *max_len* bytes, as an offset into the written data.
    ``None`` when no byte of the span is readable.  Pure.
    """
    if length <= 0:
        return None
    lo, hi = addr, min(addr + length - 1, 0xFFFF)
    blocked = sorted(
        [(a, b) for a, b, _ in _ROM_SHADOWED_RANGES] + [_IO_WINDOW]
    )
    end = hi
    for a, b in reversed(blocked):
        if a <= end <= b:
            end = a - 1
    if end < lo:
        return None
    start = end
    while start > lo and end - start + 1 < max_len:
        start -= 1
    # stop at a blocked range below
    for a, b in blocked:
        if b < end and b >= start:
            start = b + 1
    return start - lo, end - start + 1
