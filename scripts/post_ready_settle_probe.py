#!/usr/bin/env python3
"""Does anything rewrite ``$0801/$0802`` after the new ``READY.`` following a reset? (#664)

``run_prg_via_sys`` waits ``_U64_POST_READY_SETTLE`` (2 s since #664, 6 s
before) after the post-reset ``READY.`` before it trusts a PRG head written at
``$0801``, because an early measurement saw ``$0801/$0802`` zeroed once,
2-5 s after the banner.  The reset wait has since been fixed (#633): it now
returns only once the new screen is up, which may be the real reason for that
observation.  This probe measures
whether the settle is needed at all.

Per trial (the same boot wait ``run_prg_via_sys`` uses):

1. plant the ``$FE`` sentinel, call ``reset()`` (time zero);
2. wait for the RAM test to clear the sentinel with the jiffy clock running,
   then for ``READY.`` on screen;
3. read ``$0801/$0802``, write the marker ``$A5 $5A`` there;
4. poll both bytes for ``--watch`` seconds (default 8) as fast as the
   transport answers, recording every change.

Reported per trial: seconds from the reset call to ``READY.``, to the marker
write, and to the LAST change seen after the write (``-`` when none).  A
rewrite to the same value would not show; the marker differs from 0 and from
anything BASIC stores there, so a zeroing or a restore would.

Hardware notes.  On an Ultimate every memory read stops the 6510 briefly
(issue #573, upstream GideonZ/1541ultimate#1120).  That hazard is about IEC
I/O, and none is involved here: the machine sits at the BASIC prompt, no drive
is accessed.  The polls therefore cannot cause a short LOAD.  The only writes
are the marker at ``$0801/$0802`` and the sentinel at ``$00FE``; no config is
touched.  The script resets the machine, so it holds the DeviceLock
(``hold_device_lock``) for the whole run.

Usage::

    U64_DEVICE_LOCK_TIMEOUT=3600 python3 scripts/post_ready_settle_probe.py \\
        --host <device> [--trials 10] [--watch 8]

Exit status: 0 if no change was seen in any trial, 1 if any trial saw one,
2 no host named, 3 lock not taken.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _u64_host import hold_device_lock, require_u64_host  # noqa: E402

from c64_test_harness.backends.ultimate64 import Ultimate64Transport  # noqa: E402
from c64_test_harness.backends.ultimate64_client import Ultimate64Client  # noqa: E402
from c64_test_harness.execute import (  # noqa: E402
    _JIFFY_ADDR,
    _RESET_SENTINEL_ADDR,
    _RESET_SENTINEL_VALUE,
    _RESET_WATCH_LEN,
    _reset_has_booted,
)
from c64_test_harness.memory import wait_for_memory  # noqa: E402
from c64_test_harness.screen import wait_for_text  # noqa: E402

MARKER = bytes([0xA5, 0x5A])
ADDR = 0x0801


def one_trial(transport, watch: float, boot_timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + boot_timeout
    transport.write_memory(
        _RESET_SENTINEL_ADDR, bytes([_RESET_SENTINEL_VALUE]),
        override="post_ready_settle_probe reset sentinel",
    )
    t0 = time.monotonic()
    transport.reset()
    if wait_for_memory(
        transport, _JIFFY_ADDR, _reset_has_booted,
        length=_RESET_WATCH_LEN, timeout=boot_timeout, poll_interval=0.05,
    ) is None:
        raise RuntimeError("reset did not complete")
    if wait_for_text(
        transport, "READY.", timeout=max(deadline - time.monotonic(), 0.3),
        poll_interval=0.3, verbose=False,
    ) is None:
        raise RuntimeError("no READY.")
    t_ready = time.monotonic()
    before = bytes(transport.read_memory(ADDR, 2))
    transport.write_memory(
        ADDR, MARKER, override="post_ready_settle_probe marker",
    )
    t_marked = time.monotonic()
    changes = []   # (seconds after reset call, bytes)
    last = MARKER
    polls = 0
    while time.monotonic() - t_marked < watch:
        cur = bytes(transport.read_memory(ADDR, 2))
        polls += 1
        if cur != last:
            changes.append((time.monotonic() - t0, cur))
            last = cur
    return {
        "ready": t_ready - t0, "marked": t_marked - t0, "before": before,
        "changes": changes, "polls": polls, "final": last,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--host")
    ap.add_argument("--trials", type=int, default=10)
    ap.add_argument("--watch", type=float, default=8.0)
    ap.add_argument("--password", default=None)
    args = ap.parse_args()
    host = require_u64_host(args.host, argv0=sys.argv[0])
    bad = 0
    with hold_device_lock(host):
        client = Ultimate64Client(host=host, password=args.password, timeout=30.0)
        transport = Ultimate64Transport(host=host, password=args.password, client=client)
        info = client.get_info()
        print(f"product={info.get('product')} firmware={info.get('firmware_version')}")
        print("trial  ready(s)  marked(s)  before  polls  last_change(s)  final")
        for i in range(1, args.trials + 1):
            r = one_trial(transport, args.watch)
            last = f"{r['changes'][-1][0]:.2f}" if r["changes"] else "-"
            if r["changes"]:
                bad += 1
            print(f"{i:5d}  {r['ready']:8.2f}  {r['marked']:9.2f}  "
                  f"{r['before'].hex():6s}  {r['polls']:5d}  {last:>14s}  "
                  f"{r['final'].hex()}")
            for t, b in r["changes"]:
                print(f"       change at {t:.2f}s after reset -> {b.hex()}")
    print(f"trials with a change after READY.: {bad} of {args.trials}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
