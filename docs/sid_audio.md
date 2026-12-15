# SID measurement and audio capture

Three failure modes in this area produce **plausible data instead of an
error**. None of them raises, and all three were found by a downstream
SID-measurement project building against this harness (issues #193, #195,
#196). This page is the reference for what is true and what to do.

Source citations marked `S` are VICE 3.10 (a local checkout of the source tree)
or the Ultimate 3.15 pre-release firmware tree
(a local checkout of the pre-release source).

---

## 1. `sound=False` disables SID *emulation*, not just audio output

`ViceConfig.sound` defaults to `False`, which (with no `sounddev` set)
emits VICE's `+sound`; a configured `sounddev` forces `-sound`. `+sound`
stops the sound core being clocked, and reSID with it. Reads of
`$D400-$D41F` then come from the sound-off fallback:

| Register | Value with sound off | Source |
|---|---|---|
| `$D41B` (OSC3) | `maincpu_clk % 256` | S `sid.c:137`, `sid.c:279` |
| `$D41C` (ENV3) | `maincpu_clk % 256` | same |
| `$D419` / `$D41A` (paddles) | `0xff` | S `sid.c:134`, `sid.c:276` |
| everything else | `0` | S `sid.c:139`, `sid.c:281` |

A sampling loop reading OSC3 therefore gets a clean ramp at its own
stride. It does not look broken; it looks like a working oscillator.
Measured downstream against an analytic oracle (a sawtooth swept over
phase 0..7, where OSC3 is exactly `phase + 3`):

```
sound=False      : [203, 27, 109, 193, 23, 111, 201, 37]   <- maincpu_clk % 256
sounddev="dummy" : [0, 0, 0, 0, ...]                        <- frozen
sound=True/wav   : [3, 4, 5, 6, 7, 8, 9, 10]                <- correct
```

### `sounddev="dummy"` is a *different* broken mode

Sound is enabled, so the core runs — but nothing drains the buffer, the
SID stops advancing, and reads return real state frozen at an arbitrary
past moment. There is no ramp to notice it by, and a freeze-and-read
health check cannot distinguish it from a healthy SID holding `TEST`.
Detecting it needs a *released* oscillator and an assertion that the
value moves.

|                            | freeze-and-read probe | moving-oscillator ramp |
|----------------------------|-----------------------|------------------------|
| `sound=False`              | CLOCK (caught)        | WRONG                  |
| `sound=True` (default dev) | "answering"           | RAMP                   |
| `sound=True -soundvolume 0`| "answering"           | RAMP                   |
| `sounddev="dummy"`         | "answering" (MISSED)  | FROZEN                 |
| `sounddev="wav"`           | "answering"           | RAMP                   |

### What to use

```python
from c64_test_harness import headless_sid_config

cfg = headless_sid_config()          # sound on, sounddev="wav", -soundvolume 0
```

A file writer always drains, so this is the only healthy option that does
not depend on the host having a working audio device. `-soundvolume 0`
keeps a test run from screeching and is safe **for register-domain
measurement**: the volume is applied *after* reSID has been clocked
(S `sound.c:1432` generates, `sound.c:1441-1449` attenuates).

It is **not** safe for audio-domain measurement: at volume 0 `amp` is 0
and VICE `memset`s the sample buffer to zero (S `sound.c:1447`) before it
reaches the play *or* record device, so the WAV is silence.
`render_wav()` refuses `soundvolume=0` for that reason.

The default stays `False`. Turning it on globally would open a host audio
device on every launch, which is not what a headless harness should do —
so the defence is the launch-time warning, the predicates
`sid_emulation_enabled(cfg)` and `sid_sound_device_drains(cfg)` (both
exported at the package root), and this page.

### Sample the SID from the 6510, never from the host

Under VICE, host-side `transport.read_memory($D41B)` samples a SID the
monitor has **halted**. The binary monitor's memory commands go through
bank `default`, which is the 6510's current memory map, so they do reach
the chips -- host writes to `$D020`/`$D021` read back on the 6510 as the
new values, and `read_memory($D020)` returns the VIC's own unused-bit
pattern (measured, VICE 3.10). The problem is *when* the sample is taken:
the monitor services commands once per frame from its vsync hook, so a
command to a running machine always halts it at the same frame phase --
`read_memory($D012)` returns the same raster line across resume-and-reread
cycles -- and `$D41B`/`$D41C` read host-side are one sample of a stopped
oscillator, not a waveform. Configuring the SID host-side does land in the
chip; *measuring* it host-side measures nothing.

So a register-domain measurement has to run on the machine: a routine
that writes the voice registers and samples `$D41B` into a RAM buffer,
called with `jsr()`, with the host reading only the buffer.
`tests/test_sid_emulation_live.py` is the worked example.

A host-side freeze-and-read probe therefore reports "not a SID" for
**every** configuration, including the healthy one, which is why the
harness guards `sound=False` with a launch-time warning rather than a
read-time check on `$D400-$D41F` (#193).

---

## 2. VICE discards audio under warp — `-soundrecdev` does not rescue it

`-soundwarpmode 1` (which the harness always passes) keeps an *enabled*
sound core generating samples under warp, so **register**-read
experiments work warped. It does not get the audio to a device:

- `sound_flush()` zeroes the buffer outright when warp is on and no
  record device is configured (S `sound.c:1528`).
- With a record device configured that early return is skipped — but the
  loop that writes to the play *and* record devices is
  `while (!warp_mode_enabled)` (S `sound.c:1573-1613`), so under warp it
  never executes, and `snddata.bufptr -= nr` drops the samples anyway
  (with `Sound buffer overflow (cycle based)` in the log, S
  `sound.c:1407`).

So the fix is **warp off**, full stop; a configured `-soundrecdev` is
not an alternative (contrary to the suggestion in #196).

`render_wav()` sets `warp=False` and refuses a `-warp` smuggled in
through `extra_args`, since VICE takes the last setting of a resource and
`extra_args` is appended last.

---

## 3. The U64 audio stream is not 48000 Hz

`DEFAULT_SAMPLE_RATE` is 48000 — the nominal figure, kept for API
stability. The device's NTSC stream is clock-derived, so the true figures
are exact rationals:

```
Fc    = 315e6/88   = 3579545.4545... Hz
phi2  = Fc * 2/7   = 11250000/11    = 1022727.2727... Hz
audio = Fc * 3/224 =  2109375/44    =   47940.3409... Hz
```

48000 against that is **1244 ppm**, about **75 ms of slip per minute** —
fatal within a single measurement block, not a drift to correct
afterwards.

`Fc` cancels out of the ratio:

```
phi2 : audio = (2/7) / (3/224) = 64 : 3   exactly
```

Three audio samples span exactly 64 phi2 cycles regardless of what the
crystal actually runs at, so crystal error and drift cancel. Two things
follow:

- **Coherent capture** — size blocks in multiples of 64 cycles and each
  holds a whole number of samples. `coherent_block_cycles(samples)`
  computes it and refuses a sample count that is not a multiple of 3.
- **Equivalent-time reconstruction** — stepping the start offset over
  1..63 cycles across repeats places the sampling instants at 64
  sub-sample phases, an effective 3068182 Hz (exactly 3 per phi2 cycle),
  resolving repeatable trajectories far below one audio sample.

Do the arithmetic in `Fraction`, not floats: `1022727.14 / 47940.0` gives
21.333482 against a true 21.333333, a 7 ppm error that can fail a lock
test for reasons unrelated to the hardware.

```python
from c64_test_harness import U64_NTSC_AUDIO_RATE_HZ, AudioCapture

cap = AudioCapture(sample_rate=U64_NTSC_AUDIO_RATE_HZ)
```

The WAV header still has to be an integer; passing the exact rate makes
it 47940 (7 ppm) instead of 48000 (1244 ppm), and
`CaptureResult.sample_rate_exact` carries the rational.

**Harness-verified on hardware** (issue #205, U64E fw 3.15, 2026-09-05,
`tests/test_audio_rate_lock_live.py`, gate `AUDIO_RATE_LIVE=1`): a
6510 window counted by CIA2 A+B chained as a phi2 counter (SEI, screen
blanked) against the captured sample count gives the 64:3 identity to
+8.8 ppm over 60.2 s (61 565 284 cycles / 2 885 898 samples, n=2
identical) and −1234 ppm from 48000; 10 s windows read +47..+55 ppm
from a fixed ~25-sample edge offset that cancels in the slope
(+0.36/+0.9 ppm, n=2). Two 60 s captures with 7 and 66 dropped packets
read −457 and −4382 ppm and were discarded — see the next section.

**PAL does not lock**, structurally rather than by a different constant:
PAL's phi2 divides 17734472 while its colour carrier is 17734475/4 —
different base integers, and the ratio does not reduce. No PAL audio
constant is published here because the U64's PAL stream rate has not been
measured on this bench.

### A dropped packet is filled with silence (#410)

Every audio datagram carries 192 stereo frames (768 PCM bytes; the Ultimate
"Data Streams" format, 770 B with the sequence number, measured on every
datagram in #410). `AudioCapture` replaces each lost packet with 768 zero
bytes at its own position, so sample index stays a clock across loss.

- The zeros are **not signal**. `packets_filled`, `fill_fraction` and
  `filled_frame_ranges` (`(start_frame, frame_count)`) say how much and
  where. Bound the fraction, or skip the ranges, before analysing.
- `time_base_intact` means every drop was filled at a trusted length: no
  unfilled drop, no sequence resync, and, if anything was filled, no
  datagram of another size (`nonstandard_payloads`). It does not mean nothing was lost;
  `packets_dropped == 0` does.
- A late packet overwrites its own fill and a duplicate is discarded (#430).
- **Discarded payloads are lost stream time, and no fill field shows it
  (#443).** Two paths reach it, and both leave `packets_dropped`,
  `packets_filled` and `fill_fraction` at 0, `filled_frame_ranges` at `()`,
  `sequence_resyncs` at 0 and `time_base_intact` True:
  - **a counter that restarts over a number that was itself lost** reads as a
    run of duplicates, so their PCM is discarded (loopback: 52 datagrams in,
    41 packets in the WAV, 11 never delivered). Every stream start resets
    the FPGA's sequence counter to 0 (#452, measured 12/12 restarts on the
    U64E), so this is reached whenever a caller restarts the stream while
    one capture is open; the harness's own helpers never do.
  - **a tail of duplicate-looking datagrams still held at `stop()`**, which
    `flush_held` discards (106 in, 100 packets in the WAV, 6 discarded). No
    lost packet and no restart is needed, so this path does not depend on a
    stream restart — it is the one that justifies counting discards at all — and it is
    bounded by `MAX_HELD_DUPLICATES` (8 packets, 32 ms).

  The harm is **duration, not content**: the discarded bytes are identical to
  PCM already in the file, but the stream time they carried is gone, so the
  count is an *upper bound on packets of lost time*. `payloads_discarded`
  (#443) counts these datagrams directly; on a result built before that field
  existed, `packets_reordered` is the **only trace** (it counts every datagram
  behind the highest number, held ones included), so reorders without drops do
  not mean the capture is complete. A discard is not in itself a fault — a
  genuine retransmission is discarded correctly (101 in, 100 in the WAV, 1
  discarded) — so `tests/audio_link_loss.py` bounds lost time rather than
  requiring zero.
- **Older captures:** before #410 gaps were not padded (the capture was the
  concatenation of what arrived) and `time_base_intact` was
  `packets_dropped == 0`. #430 on its own left zero-length placeholders,
  which is the same concatenation. A result without `packets_filled` never
  padded.
- On this bench's Wi-Fi link, loss is 0-1.4% of a capture when idle and
  9-26% under other host traffic (#410). `tests/audio_link_loss.py` holds
  the live tests' bound and retry count.

```python
result = cap.stop(wav_path="run.wav")
assert result.time_base_intact          # every drop zero-filled in place
assert result.fill_fraction <= 0.05     # bound the silence you analyse
```

---

## 4. Capturing around a run you drive yourself

`capture_sid_u64()` owns the whole run: it hands a `.sid` to the
firmware's player and resets the C64 in its `finally`. That reset
destroys a program reached through a host handshake. Two escapes:

```python
from c64_test_harness import capture_u64_audio

with capture_u64_audio(client, "run.wav") as captured:
    target.jsr(0xC000)
    target.wait_for_text("DONE")
result = captured[0]
```

`capture_u64_audio()` brings the UDP receiver and the device's audio
stream up and down around an arbitrary block and touches nothing else —
no player, no reset. `capture_sid_u64(..., reset_after=False)` is the
narrower escape when the firmware player *is* wanted but the reset is
not (the tune then keeps playing).

If the capture joins a **multicast** group, pass `device_host=` (or an
explicit `multicast_interface=`) to `AudioCapture`: the default join is
INADDR_ANY, which follows the kernel's route for the group, and on this
bench that route is the VPN (`utun0`), where a join received nothing in 6/6
arms while a join towards the device received the stream (#399, U64E,
2026-09-23). A default join whose route is a tunnel logs a WARNING (#494).

---

## 5. Remapping SIDs safely

`Auto Address Mirroring` ships **Enabled** (firmware
`u64_config.cc:411`, `def` column 1) with all four slots decoded at
`$D400`. When enabled, `auto_mirror()` (`u64_config.cc:857-858`,
implementation at `:2378-2430`) clears decode mask bits A5..A9 wherever
the in-range slots agree on that bit — filling `$D400-$D7FF` with
mirrors.

**Giving the slots distinct base addresses is not sufficient.** With
mirroring on, an address *no* slot occupies is answered by a widened
decode of one that does, so a two-chip comparison run reads the same chip
twice and looks entirely correct doing it. (Four slots at
`$D400/$D420/$D440/$D460` still get A7..A9 widened, because all four
agree on those bits.)

The safe recipe, in order:

1. Snapshot the whole `SID Addressing` category, not just the slots being
   moved.
2. Set `Auto Address Mirroring` to `Disabled` **and assert the
   read-back**.
3. Give *every* slot a base of its own, including the ones not under
   test — a second real SID left sharing a decode is written by every
   measurement aimed at the first.
4. Restore **per item** on every exit path.

Step 4 is per-item deliberately: `set_config_items()` issues one PUT per
item in insertion order and does not catch per-item failures, so a single
rejection aborts the batch and strands the rest of the user's settings in
the test's configuration. `restore_config_items()` attempts every item
and raises `Ultimate64RestoreError` at the end. (The *write* paths keep
`set_config_items` on purpose — `set_reu()` relies on a rejected
`Cartridge` write aborting before the REU is half-enabled.)

All of it is packaged. `isolated_sid_addressing()` reads the whole
address map back after writing it and raises `Ultimate64Error` on any
slot that did not take (hardware-verified in #204: with mirroring off a
two-slot map decodes distinctly, 27/27; with it on the stock map
aliases). A mocked client whose category read does not reflect writes
raises rather than reporting a clean run.

```python
from c64_test_harness import isolated_sid_addressing, SidSlot

with isolated_sid_addressing(
    client, {SidSlot.SOCKET1: "$D400", SidSlot.SOCKET2: "$D420"}
) as addresses:
    ...   # addresses is the full four-slot map now in effect
```

`others` picks what happens to the slots not named. The default,
`"distinct"`, moves any that collide to a free address and leaves unmapped
ones unmapped. `others="unmapped"` is the strongest isolation (everything not named goes
to `Unmapped`, whose firmware offset `0x01` is odd where every real
decode is even, so it can never alias). `others="leave"` touches nothing
else and only checks the result.

`snapshot_state()` / `restore_state()` cover the `SID Addressing`
category too (restoring `Auto Address Mirroring` last), so a run that used
the helpers above and crashed still gets the category put back by the
surrounding state restore.

---

## Test coverage

| File | Covers |
|---|---|
| `tests/test_vice_sound_sid.py` | §1, §2 — predicates, launch warnings, `-soundvolume`, `render_wav` guards |
| `tests/test_u64_audio_rates.py` | §3, §4 — exact rates, coherent blocks, WAV header, drop semantics, `reset_after`, `capture_u64_audio` |
| `tests/test_sid_isolation.py` | §5 — mirroring read-back, allocation, restore ordering |

All three are offline: no x64sc is spawned and no device is touched.
