# UCI Networking (Ultimate Command Interface)

The `uci_network` module drives the Ultimate firmware's host-visible Command
Interface at `$DF1C-$DF1F` to open TCP/UDP sockets from C64 code. The
firmware's lwIP stack handles TCP/IP internally; C64 code just pushes commands
and reads responses. The register interface is the same on both device
generations on this bench (U64E, C64 Ultimate); everything measured below was
measured on the U64E unless it says otherwise.

- High-level helpers: `uci_probe`, `uci_get_ip`, `uci_get_interface_count`,
  `uci_tcp_connect`, `uci_udp_connect`, `uci_socket_write`, `uci_socket_read`,
  `uci_socket_close`, `uci_tcp_listen_*`.
- Diagnostics: `uci_status_peek`, `uci_wedge_probe` — non-blocking reads of
  `$DF1C` that never enter the unbounded wait-idle spin. See
  [`docs/u64_recovery.md`](u64_recovery.md) § "Tier 3 — UCI STATE bit".
- Low-level 6502 builders: `build_uci_probe`, `build_uci_command`,
  `build_get_ip`, `build_tcp_connect`, `build_udp_connect`,
  `build_socket_read`, `build_socket_write`, `build_socket_close`,
  `build_uci_status_peek`.
- Config helpers (REST): `get_uci_enabled`, `enable_uci`, `disable_uci`.
- Control target (not networking; see "The control target" below):
  `uci_control_command`.

**Prerequisite:** UCI must be enabled in the device settings:
*C64 and Cartridge Settings → Command Interface → Enabled*.
`enable_uci(client)` flips that item over REST. The live suites follow it
with `client.reset()` and a 3 s settle before the first routine
(`tests/test_uci_udp_send_live.py`'s fixture), recorded as: without that, every routine
times out at the sentinel. **That requirement was not reproduced when it
was measured on the U64E** (#270: fw 3.15, `git_commit_hash` bce4535e,
2026-09-15, `DeviceLock` held, `Cartridge Preference` `Auto`, each trial
starting at `READY.` from `disable_uci` + `client.reset()` + 3 s; arms
interleaved ABCCBA twice, n=4 per arm): with the enable applied and no
reset, `$DF1D` read `$C9` at +0 (the first read after the PUT), and
`uci_probe`, run at +3 s with no reset, completed 4/4; with
`client.reset()` + 3 s, 4/4; with `reboot()` + 5 s, 4/4. So on that build
the identifier is live without `reset()`, as the source trace below
predicts. A routine at +0 was not run, so the 3 s settle is not retired. The reset in the live suites is harmless and
stays. The C64U was not measured, and on it this is still source-read.
Why the earlier runs timed out is not established (#422); the untested
candidates are `Cartridge Preference` External (#359, next sentence), the
C64 not sitting at `READY.` when the `SYS` is typed, and a different
firmware build. On an Ultimate transport every routine except `uci_probe` first reads the UCI identifier at `$DF1D` (one bodyless GET, zero `/Temp` cost) and raises `UCIInterfaceAbsentError` if it is not `$C9`, because with `Cartridge Preference` = External the slot stays off the bus after the reset while `Command Interface` still reads Enabled (#359: U64E, paired ABBAAB, identifier present and routine completing 3/3 with Auto, 0/3 with External). The original observation is recorded,
and **its cause is not explained by firmware source**. From
source, read at tag `1.1.0` (the C64U) and `7f6fcb51` (the
U64E's fork build before 2026-09-15; it now reports bce4535e), not measured:

- The item drives the FPGA register `CMD_IF_SLOT_ENABLE`, which
  `C64::set_emulation_flags()` sets to `!!cfg->get_value(CFG_CMD_ENABLE)`
  (`software/io/c64/c64.cc:326-327` at `1.1.0`; `:329-330` at `7f6fcb51`).
- A REST single-item config PUT reaches that function when the PUT
  closes, with no reset in between. The route's `set_item` calls
  `item->setValue(n)` (`software/api/route_configs.cc:63-85` at `1.1.0`).
  `setValue` is `value = v; return setChanged();` (`config.h:121`).
  `setChanged` calls `store->set_need_effectuate()` unless the item has a
  change hook (`config.cc:901-911`; `:902` at `7f6fcb51`). No hook is
  registered for `CFG_CMD_ENABLE` anywhere in the whole `software/` tree
  at either ref (whole-tree search from #309's review, re-checked here).
  The item appears only at its definition (`c64.cc:115`), the read in
  `set_emulation_flags` (`:326`; `:329` at `7f6fcb51`), a menu-group append
  (`:1580`; `:1863`) and its `#define` (`c64.h:222`; `:224`). The only
  direct `setChangeHook` call is inside `ConfigStore::set_change_hook`
  (`config.cc:493`; `:494`), which looks the id up in its own store; the
  id-looping hook calls in `software/u64/u64_config.cc` register mixer
  items in the Audio Mixer and Speaker Mixer stores. The route then calls
  `st->at_close_config()`
  (`route_configs.cc:244` at `1.1.0`, `:313` at `7f6fcb51`), which
  effectuates only `if (need_effectuate())` (`config.h:165-168`; `:201`
  at `7f6fcb51`). Because `setChanged` sets that flag on every set, even
  one that leaves the value unchanged, the gate is "the item was set",
  not "the item changed". The chain continues `effectuate()` →
  `C64::effectuate_settings()` → `set_emulation_flags()`
  (`c64.cc:267-277`). So by source the enable takes effect without a
  reset.
- #270 proposed a cause that is half the path: `machine:reboot` →
  `MENU_C64_REBOOT` → `C64::start_cartridge(NULL)` (`route_machine.cc:40`,
  `c64_subsys.cc:231-236`) zeroes `CMD_IF_SLOT_ENABLE` (`c64.cc:913`). But
  when no external cartridge holds the bus it then calls
  `set_cartridge(NULL)` (`c64.cc:923-924`), which calls
  `set_emulation_flags()` again (`c64.cc:992`) and restores the enable
  from config. Two cases leave it at 0 all the same:
  - **An external cartridge holds the bus.** `ConfigureU64SystemBus()`
    reports one (Cartridge Preference *Automatic* with a cart present, or
    *External*), so `set_cartridge` is skipped (`c64.cc:921-924`).
  - **The configured cartridge image prohibits UCI.** `set_cartridge(NULL)`
    loads the `.crt` named by `CFG_C64_CART_CRT` (`c64.cc:962-964`;
    `:1241-1243` at `7f6fcb51`) and restores the enable in
    `set_emulation_flags()`. It then zeroes the enable again if that
    definition's `prohibit` mask includes `CART_UCI`, `CART_UCI_DFFC` or
    `CART_UCI_DE1C` (`c64.cc:1062-1068`; `:1341-1346` at `7f6fcb51`).
    `CART_PROHIBIT_DFXX` includes `CART_UCI` (`c64.h:254`; `:256` at
    `7f6fcb51`). GeoRAM's `CART_PROHIBIT_ALL_BUT_REU` does not
    (`c64.h:256`; `:258`). Which `.crt` types carry such a mask is not
    traced here.

  The REU enable follows the same two cases; its prohibit check is
  `c64.cc:1056-1061` (`:1335-1339` at `7f6fcb51`).
  The Command Interface half of that account is measured on the U64E
  (bce4535e, Cartridge Preference Auto, #270): after `reboot()` + 5 s the
  identifier and `uci_probe` answered 4/4. The REU half, the External and
  `.crt` cases, and the C64U are unmeasured.

The `enable_uci` write is memory-only — it is a config PUT, so it survives
`machine:reboot` (a C64-level reset that leaves firmware RAM config alone)
but not a firmware power-on, and `enable_uci` never saves it to flash.

## The control target

The helpers above all address the network target (3). The firmware's control
target is target 4, and `uci_control_command(transport, cmd, params=b"")`
sends one command to it with the same routine and dispatch
(`build_uci_command(target=TARGET_CONTROL, ...)`, the `$C000-$C3FF` block,
no new scratch) and returns a `UCIControlReply(command, status, data)`: the
firmware's status string (`"00,OK"`, `"21,UNKNOWN COMMAND"`, or `""` when a
command sends none), the reply bytes, and `.status_code` / `.ok`. A status
other than `00` is returned, not raised. `UCIError` still means a protocol
fault, and a timeout still resets the 6510 (see the next section).

```python
from c64_test_harness import CTRL_CMD_IDENTIFY, DeviceLock, uci_control_command

with DeviceLock(host):
    reply = uci_control_command(transport, CTRL_CMD_IDENTIFY)   # target 4, command $01
    assert reply.ok and reply.data == b"CONTROL TARGET V1.1", reply
```

One command is named: `CTRL_CMD_IDENTIFY` (`$01`), which replies
`CONTROL TARGET V1.1`. The target number and the command number are read
from 1541ultimate upstream master `9709c50b2`
(`software/io/command_interface/control_target.cc:25`, `control_target.h:8`,
`control_target.cc:27` and `:123-126`).

Rules, checked before anything is sent:

- **The `DeviceLock`.** The process must hold the device's lock (or be the
  child of a verified lock shell) and the transport must be an
  `Ultimate64Transport`; otherwise `UCILockError` (a `UCIError`). The
  networking helpers do not check the lock themselves; this one does.
- **The Command Interface must be enabled.** Nothing here enables it; a slot
  that is off the bus raises `UCIInterfaceAbsentError` from the `$DF1D`
  pre-check.
- **Not while disk or tape I/O is in progress.** The routine is uploaded and
  polled with host memory writes and reads, each of which stops the 6510 for
  a moment (#573), and it is started by typing `SYS` at a BASIC prompt.
- **Only `CTRL_CMD_IDENTIFY` by default.** Any other command is a
  `ValueError` unless `allow_unlisted=True` (the bool itself; another truthy
  value is refused). The other control-target commands have effects on the
  machine and on the firmware that this harness has not established; with
  `allow_unlisted=True` they are the caller's responsibility.
- **Not a recorder command after a closed Remote Menu session.** On firmware
  without GideonZ/1541ultimate#1167, a control-target command that acts on the
  tape recorder must not follow a capture or a cancelled capture made over a
  Remote Menu session that has since closed (GideonZ/1541ultimate#1166).

A reply holds at most 255 bytes: the drain indexes one page. A reply that did
not fit raises `UCIError` after the command has run, instead of coming back
short or empty (`build_uci_command(..., count_reply_overflow=True)` makes the
routine count past the page; the default routine is unchanged). Cost on
leak-prone firmware: zero `/Temp` attachments, as for every routine that goes
through the transport.

It is tested offline (`tests/test_uci_control_target.py`): the uploaded
routine is executed by a 6502 and UCI model in front of a model of the control
target built from that source reading. On a device it has run once
(2026-11-29, n=1, an Ultimate 64 Elite, firmware 3.15a, core 1.50, running a
work-in-progress firmware build loaded into RAM; driven by a bench runner, not
by the pytest module): `CTRL_CMD_IDENTIFY` returned status `00,OK` and data
`CONTROL TARGET V1.1`; one other control-target command, sent with
`allow_unlisted=True`, returned `00,OK` with empty data; the device answered
afterwards.

## How the 6502 routine is dispatched

The host (`_execute_uci_routine` in `uci_network.py`) first refuses, with
`ValueError` and before any write, a routine that overlaps its own output
spans, the sentinel or the error flag; on an Ultimate transport it then
checks the `$DF1D` identifier (above). It clears the sentinel and error
bytes, writes `CTL_ABORT` to `$DF1C` and sleeps 0.1 s to drain stale UCI
state, writes the generated 6502 routine at `code_addr` (default `$C000`),
then injects the string `SYS<code_addr>\r` into the keyboard buffer at
`$0277` and sets the keyboard fill count at `$00C6` to the command length.
That injection is why `code_addr` is constrained: the `SYS<addr>\r` string
must fit the 10-byte KERNAL buffer, and a longer one raises `ValueError`
before the `SYS` is typed — but after the routine has been written. BASIC's
command-line processor reads the buffer on its next cycle as if the user
typed the `SYS` command and RETURN, which JSRs into the routine. The
routine does its work, writes the sentinel byte, and executes `RTS` to
return to BASIC, which resumes its READY prompt loop.

**If the sentinel never arrives, the host resets the 6510 before it
raises** (issue #313, PR #332). The routine's wait fragments
(`_build_wait_idle`, `_build_push_and_wait`, the turbo `JMP busy_loop`
forms) are unbounded, so a timed-out routine may still be executing at
`code_addr`, and the next call's chunked upload would land on live code.
On a timeout the host:

1. calls `transport.reset(scope="cpu")`. On a U64 that is the bodyless
   `PUT /v1/machine:reset`, so it costs no `/Temp` attachment;
2. sleeps `_TIMEOUT_RESET_SETTLE` (3 s), because the KERNAL reset clears
   `$0200-$03FF` and a `SYS` typed before `READY.` would be lost. The 3 s
   is borrowed from the live suites' post-`reset()` settle and is
   unmeasured for this path;
3. raises `TimeoutError`. If the reset itself raised, the `TimeoutError`
   is still what the caller gets, chained from the reset error, with no
   settle taken.

It never uses `scope="machine"`, which on a U64 is `machine:reboot`, a
different operation (see #299). **By source, the UCI enable survives the
reset:**

- `machine:reset` runs `MENU_C64_RESET` → `C64::reset()`.
- `C64::reset()` only pulses `C64_MODE_RESET`; it calls neither
  `set_emulation_flags()` nor `start_cartridge()`.
- Read at tag `1.1.0` (`c64.cc:593-601`, `c64_subsys.cc:183-190`,
  `route_machine.cc:30-36`) and at `7f6fcb51` (`c64.cc:612-620`,
  `c64_subsys.cc:217-224`, `route_machine.cc:73-85`).
- Two side effects, neither of which affects UCI:
  - on both refs, `MENU_C64_RESET` calls `release_host()` before
    resetting (`c64_subsys.cc:184-187` at `1.1.0`,
    `c64_subsys.cc:218-221` at `7f6fcb51`), which closes an open menu, on
    the C64U as well;
  - at `7f6fcb51` only, on success the route also releases REST-held
    keyboard keys and the joystick (`route_machine.cc:77-81`:
    `restReleaseAll`, `releaseAllRest`, under `#if U64`; the `1.1.0`
    route has no such block).

  So a timeout closes an open menu, and on `7f6fcb51` also releases held
  keys and joystick.
- The timeout path itself has not been measured on a device: its side
  effects, a reset while a routine is executing, and the C64U. The enable
  surviving the same `machine:reset` from `READY.` is measured on the U64E;
  see the prerequisite section above.

The reset does not clear a UCI STATE-bit wedge (#112); that still needs a
physical power-cycle. Whatever program was running on the C64 is gone
after a timeout.

```asm
; Tail of every UCI routine:
    LDA #$42            ; sentinel done value (_SENTINEL_DONE)
    STA sentinel_addr   ; host polls this byte
    RTS                 ; return to BASIC (SYS dispatch)
```

Dispatch is by typed `SYS`, not by patching the IMAIN vector at
`$0302/$0303`: BASIC's READY loop does not cycle through IMAIN on a cold
boot — only the command-line processor does — so a vector patch fires only
on a warm machine.

Custom builders MUST end with `RTS` (0x60), not `JMP` or `BRK`.

**After the push, every routine waits for the reply to be valid, not for
`CMD_BUSY` to clear** (#486). `$DF1C` bit 0 is the new-command flag, and the
firmware clears it (`HANDSHAKE_ACCEPT_COMMAND`, `command_intf.cc:169` at
bce4535e) *before* `copy_result` fills the queues and validates the reply
(`:173`). In between, STATE reads `01` with DATA_AV and STAT_AV both low, so
a drain started on bit 0 alone could store nothing and still record the
`00,OK` that arrived a few instructions later. On the U64E (2026-09-23,
1 MHz, 253-byte reads, interleaved n=8 per arm) the bit-0 wait returned the
whole datagram 5/16 times and a wait for STATE bit 5 16/16. The wait
(`_REPLY_WAIT_MASK`) ends on STATE bit 5 **or** the error bit, because a
PUSH while not idle sets only the error bit. It uses the old loop's bytes
(mask and branch sense), so no routine changed size; like the other waits it
is unbounded on the 6510 and bounded by the host timeout and reset above.
A custom routine that polls bit 0 has the same race.

## Datagram size limits

`uci_socket_write` accepts up to **892 bytes per call** (the constant `SOCKET_WRITE_MAX_BYTES`). This is the *empirical* firmware ceiling on the U64E: the theoretical `CMD_MAX_COMMAND_LEN - 3` from Gideon's source is 893, but the firmware truncates by exactly one byte at that boundary (a fencepost in how `command->length` counts — verified with a size sweep in `tests/test_uci_udp_send_large_live.py` and the standalone probe captured at session time). The 6502 inner loop in `build_socket_write` uses self-modifying code on the `LDA abs,Y` operand to push payloads across 6502 page boundaries in one call.

For UDP, one `uci_socket_write` call produces exactly one `lwip_send` on the firmware side, which is one UDP datagram on the wire (empirically confirmed by `tests/test_uci_udp_send_live.py`'s per-call-per-datagram probe). No firmware-side coalescing. For payloads larger than 892 bytes, call `uci_socket_write` in a loop; each call emits its own UDP datagram. Receivers must reassemble in application code.

`uci_socket_read` accepts up to **1472 bytes** per call
(`NET_MAX_SOCKET_READ`, the `READ_SOCKET` ceiling of firmware carrying
upstream #802, which bce4535e does), and a
larger `max_len` raises `ValueError` before any device contact. Up to
`SOCKET_READ_MAX_BYTES` (253) it uses the single-block routine, whose 8-bit
drain holds header plus 253 payload bytes; above that it uses the multi-block
routine (#420), which follows that firmware's Data More blocks (first block:
header with the *total* length plus up to 893 bytes; continuations: up to 895
bytes each) into `$C500-$CAC1` with a 16-bit count. The payload length is the
first block's header; the routine stores at most `max_len` payload bytes. If
fewer bytes arrive than the header announced, the helper raises
`UCISocketReadTruncatedError` carrying what did arrive (owner decision,
2026-09-23). An empty socket (`02,NO DATA`, header `$FFFF`) returns `b""`.
Firmware without upstream #802 (c0fd6d70) -- the C64U on 1.1.0, and 3.15
builds cut before it -- accepts up to 894 in one block, but an 894-byte reply
fills its 896-byte reply buffer exactly and the interface never reports it
drained (`network_target.cc` `> CMD_MAX_REPLY_LEN-2`, `command_protocol.vhd`;
source-read). So the helper raises `ValueError` before any write for
`max_len` above 893 when the grade rules #802 out or is missing, and for
`max_len` = 894 when it cannot tell, which is every 3.15 build (#802 is in the
public v3.15 but not in the release-candidate commit that began the line,
and both report `"3.15"`, so `uci_socket_read_multiblock` grades `None`; only an override of
`True` allows 894). 895 and up stay allowed there: a 3.15 build without #802
refuses them with `82,PARAMETER(S) OUT OF RANGE`, and the helper returns
`b""` with a WARNING naming that status. With
`turbo_safe=True` the timeout grows by 6 ms per requested byte (two ~2.5 ms
fences per byte at 1 MHz). The multi-block routine is 234 bytes plain and
610 turbo-safe: 2 or 5 PUTs at the 128-byte threshold, no `/Temp`
attachment.
Evidence grade: firmware source (bce4535e) and the interpreter model in
`tests/test_uci_socket_read_multiblock.py`; the device check is
`tests/test_u64_capabilities_live.py::TestSocketReadCeiling` (U64E only).

## Cost on leak-prone firmware: zero attachments through the transport

On a device without the upstream `/Temp` collector — the C64 Ultimate on
1.1.0 today — every body-carrying REST POST leaves a managed `/Temp`
attachment, and enough of them crash the device firmware. The mechanism,
the budget and the hygiene pass are in
[`docs/u64_recovery.md`](u64_recovery.md). For UCI the shape is:

- Every write a UCI helper makes goes through `transport.write_memory`:
  the routine (`_execute_uci_routine`), `uci_socket_write`'s socket-id
  byte, payload and two length bytes, the `CTL_ABORT` byte, the
  `SYS<addr>\r` string and the `$00C6` fill count. On a leak-prone or
  unknown grade `Ultimate64Transport.write_memory` splits each write into
  bodyless PUTs of at most 128 bytes
  ([#252](https://github.com/JC-000/c64-test-harness/issues/252)), so a UCI
  call from host Python costs **zero** attachments on the C64U. On a
  post-safe device a write above the threshold is one POST, which that
  firmware collects.
- The routines are mostly longer than 128 bytes (`len()` of a builder's
  output gives the size; `turbo_safe=True` roughly triples it), so on the
  leak-prone grade a routine upload is several PUTs with the 6510 running
  between them. Only `build_uci_probe` / `build_uci_status_peek` (either
  form) and `build_socket_close` without `turbo_safe` fit one PUT. The multi-block
  read routine is 234 bytes plain and 610 turbo-safe: 2 or 5 PUTs.
- A direct `client.write_mem` of a routine above the threshold bypasses the
  chunking and costs one attachment per call.
- `enable_uci` / `disable_uci` are `set_config_items` — bodyless config PUTs
  that cost nothing.

**The same protocol driven C64-side costs only the upload that put it
there.** A fetch made of many `socket_read`s is many round trips when the
loop runs in host Python, and one upload when the loop runs inside an
uploaded PRG — the only leak-free route for a caller that bypasses the
transport, and the first thing to reach for when round trips matter.

## Turbo speed support (`turbo_safe=True`)

The UCI FPGA inside the Ultimate 64 Elite needs **~38 µs** of wall-clock time
between consecutive register accesses regardless of CPU clock speed. At stock
1 MHz the 6502 bus cycle naturally provides ample settling time. At U64 turbo
speeds (4/8/16/24/48 MHz) the CPU outruns the FPGA, which causes:

- double-latched writes (the FPGA sees only the first of two back-to-back
  writes),
- stale/glitched reads (the first `LDA $DF1C` returns the previous value,
  not the current one),
- corrupted command/response sequencing.

### The fix: a delay-loop fence

Every builder and helper accepts an opt-in `turbo_safe: bool = False`
keyword. When set, the generated 6502 routine:

1. Inserts a nested delay-loop fence after every read/write of a UCI register
   (`$DF1C-$DF1F`). The fence burns ~2525 cycles — ~52 µs at 48 MHz, ~2.5 ms
   at 1 MHz. Loop parameters: `UCI_FENCE_OUTER = 5`, `UCI_FENCE_INNER = 100`.
2. Adds a 255-iteration settle delay after every `PUSH_CMD` write, before
   the first poll of the post-push wait. It was added because at turbo
   speeds the FPGA might not have asserted `CMD_BUSY` by the first poll;
   since #486 that wait is for the reply to be valid, not for `CMD_BUSY`,
   and the settle is kept as it was.
3. Converts loop-back short branches (`BNE`/`BEQ`) to `JMP` trampolines
   wherever the fence expansion blows the 8-bit branch range.

The fence preserves A and X via the stack, so callers that staged a status
byte in A (for a subsequent `AND #mask`) still get the correct value.

### When to enable it

| Scenario | `turbo_safe` |
|----------|--------------|
| Stock U64 / U64E at 1 MHz (default) | `False` |
| U64E with turbo on (4/8/16/24/48 MHz) | `True` |
| VICE emulator | either — unfenced is faster; fenced still correct |
| 1541 Ultimate cartridge | `False` |

### Example

```python
from c64_test_harness import (
    uci_probe, uci_tcp_connect, uci_socket_write,
    uci_socket_read, uci_socket_close,
)
from c64_test_harness import restore_speed_defaults
from c64_test_harness.backends.ultimate64_helpers import set_turbo_mhz

# Switch the U64 into 48 MHz turbo
set_turbo_mhz(client, 48)

# Every UCI call must now use turbo_safe=True
ident = uci_probe(transport, turbo_safe=True)           # 0xC9
sock  = uci_tcp_connect(transport, "example.com", 80, turbo_safe=True)
uci_socket_write(transport, sock, b"GET / HTTP/1.0\r\n\r\n",
                 turbo_safe=True)
data  = uci_socket_read(transport, sock, turbo_safe=True)
uci_socket_close(transport, sock, turbo_safe=True)

# Back to stock speed: set_turbo_mhz(client, None) writes only
# Turbo Control = Off and leaves CPU Speed behind; restore both items
# to the device's defaults instead.
restore_speed_defaults(client)
```

### Fence tuning (advanced)

The macro parameters are exposed at module top level:

```python
from c64_test_harness.uci_network import (
    UCI_FENCE_OUTER,       # default 5
    UCI_FENCE_INNER,       # default 100
    UCI_PUSH_SETTLE_ITERS, # default 0xFF
)
```

They are compiled into the emitted 6502 code, so changing the module-level
constant **before** calling a builder is the only way to retune (there is no
runtime override). Changing the defaults has not been necessary in any tested
configuration; the values were chosen via binary search on real U64E
hardware in the c64-https reference implementation (which is the authoritative
source for the timing analysis).

Minimum measured value: OUTER=3 INNER=122 (~1845 cycles / ~38.4 µs at 48 MHz).
Default: OUTER=5 INNER=100 (~2525 cycles / ~52 µs at 48 MHz, 35% margin).

## Ported from

The fence design is a direct port of c64-https PR #20
(`fix/uci-nop-fencing`, commits `6d6a717` → `87092bd` → `1b6ccf3`). The
c64-https implementation is a pure-6502 assembler macro (`uci_fence` in
`uci_regs.inc`); this harness port compiles the same macro into the
dynamically-generated 6502 routines that the Python builders emit.
