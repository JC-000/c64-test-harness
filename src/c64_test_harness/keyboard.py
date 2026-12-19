"""Keyboard input helpers — send text to a C64 via the transport.

Converts Unicode text to PETSCII and calls ``transport.inject_keys()``
in batches (fixing vicemon.py bug #4: slow per-character TCP).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .encoding.petscii import char_to_petscii

if TYPE_CHECKING:
    from .transport import C64Transport

#: Maximum keys per batch (C64 keyboard buffer is 10 bytes)
KEYBUF_MAX = 10

#: PETSCII SHIFT+RETURN.  The screen editor answers it with a move to the
#: start of the next line *without* entering the line it leaves, so text
#: already on the cursor line is neither executed nor merged into what is
#: typed next (#658).
SHIFT_RETURN = 0x8D


def send_text(transport: C64Transport, text: str) -> None:
    """Convert *text* to PETSCII and inject in batches of up to 10 keys.

    Each batch goes through ``transport.inject_keys()``.  Draining is
    the backend's job, not latency's:

    * On VICE the Keyboard Feed command queues the keys in the
      emulator's own feed buffer and -- like every binary-monitor
      command -- leaves the 6510 halted.  The KERNAL sees the keys only
      once something resumes the machine (a screen waiter,
      :func:`~.memory.wait_for_memory`, or ``transport.resume()``); a
      ``time.sleep`` after this call drains nothing (issue #514).
    * On the Ultimate 64 ``inject_keys`` waits for the KERNAL buffer to
      drain before each batch; the machine is not left halted (each
      access stops the 6510 briefly in the firmware, #573).
    """
    _inject(transport, [char_to_petscii(ch) for ch in text])


def _inject(transport: C64Transport, codes: list[int]) -> None:
    for i in range(0, len(codes), KEYBUF_MAX):
        batch = codes[i : i + KEYBUF_MAX]
        transport.inject_keys(batch)


def type_command(transport: C64Transport, command: str) -> None:
    """Type *command* at the BASIC prompt, on the next line.

    Every harness start that types into BASIC (``SYS``, ``LOAD``) goes
    through this.  Typed keys are appended to whatever already sits on the
    cursor line, so one stray character left by an earlier step turned
    ``SYS49152`` into ``XSYS49152``: BASIC answered ``?SYNTAX  ERROR`` and
    the routine never ran (#658).  A leading SHIFT+RETURN
    (:data:`SHIFT_RETURN`) leaves that line without executing it (a plain
    RETURN would run ``NEW``, or edit the program on a numbered line) and
    also clears quote and insert mode, so a stray ``"`` cannot turn the
    command into literal characters.  It does not clear the row it lands
    on: text already on that row beyond the command's length is still read
    on RETURN.  On a clean line it costs one blank row and no memory
    read.  *command* includes its own RETURN.  See
    :func:`send_text` for what the backends do with the keys.
    """
    _inject(transport, [SHIFT_RETURN] + [char_to_petscii(ch) for ch in command])


def send_key(transport: C64Transport, char_or_code: str | int) -> None:
    """Send a single key.  Accepts a character or raw PETSCII code.

    On VICE the key reaches the program only after a resume; see
    :func:`send_text`.
    """
    if isinstance(char_or_code, int):
        code = char_or_code
    else:
        code = char_to_petscii(char_or_code)
    transport.inject_keys([code])
