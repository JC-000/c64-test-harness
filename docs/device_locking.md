# Device locking: sharing one Ultimate 64 between lanes

`DeviceLock` is how independent processes take turns on one physical
Ultimate 64. It is a `fcntl.flock` on a per-device file, so the kernel
releases it even if the holder crashes, and `acquire()` queues rather
than failing.

It is also **advisory**. Nothing in the kernel, the harness, or the
firmware stops a process from driving a device it has not locked. That
one property is responsible for every incident in this document, so it
is worth stating in its strongest form:

> A lane that does not take the lock is invisible to every lane that
> does. The careful lane gets no protection from it and, until issue
> #194, no way to detect it.

## The failure this produces

Two lanes, one device (issue #194). Lane A ran pytest through
`create_manager(backend="u64", lock_timeout=...)` and took the lock
correctly every time. Lane B's runner did not use this package at all,
so it took no lock, and held a program live on the C64 for ~18 minutes.

Lane A's `run_prg` is a **load-and-run**: the firmware resets the
machine, loads the PRG and starts it. It does not interleave with
anything — it *replaces the program lane B believed it was talking to*.
Neither side gets an error.

What lane B saw was its own protocol answering nonsense: `OPEN_UDP`
returning `21,UNKNOWN COMMAND` where the same opcode answered
`81,INVALID PARAMS` correctly a minute later, and three runs aborting at
*different* scenarios each time. Device degradation is the natural
reading of that, and it is wrong. The variable was lane A's timing, not
lane B's code. A controlled comparison settled it: identical code,
identical device, three failures inside lane A's window and two clean
runs immediately outside it. Lane B came close to a physical
power-cycle, which would have destroyed the evidence while appearing to
fix the problem.

The lesson is not "lane B was careless". Lane A had also made ad-hoc
unlocked `Ultimate64Client(host)` reads all evening — read-only, so not
the cause, but the same class of mistake. **Two lanes each
half-participating is how a mechanism like this quietly stops being
one.**

## One device, one lockfile: how the host string is keyed

The lock is a file per device, so **which file** a host string names is
the whole of the exclusion: two spellings that reached two lockfiles would
let two lanes each hold "the lock" on the same hardware. Keying on the raw
string did exactly that (`U64.lan`, `http://u64.lan/` and `u64.lan:80` were
separate lockfiles for one device) until
[#434](https://github.com/JC-000/c64-test-harness/issues/434).

The key is `normalize_device_host()` (in `backends/device_lock.py`)
followed by the filename sanitiser. It folds case, surrounding
whitespace, an `http(s)://` scheme, a trailing path, IPv6 brackets, a
trailing dot, the `:80` default port, and the textual forms of one IP
address. As its last step it folds every spelling listed in the offline
alias map into `uid-<unique_id>`
([below](#multi-interface-devices-the-alias-map), #519).

Two things it does **not** fold on its own:

- **A non-default port.** `gw:8080` and `gw:8081` are two devices behind
  one name, and merging them would let one device's failed `/Temp`
  hygiene pass block requests to the other. A caller that holds the port
  separately (`Ultimate64Client(host, port=...)`, the manager's lock,
  `liveness_probe(host, port=...)`) keys on `device_key(host, port)` from
  `device_lock`, which also re-brackets IPv6 (`[::1]:8080`). Lock a device
  on another port as `DeviceLock(device_key(host, port))`, or the lock does
  not cover that client and its lock-release `/Temp` drain never runs.
- **Two spellings that only the network can relate**: a name and the
  address it resolves to (`c64u.lan` and `192.0.2.26`), or a device's
  ethernet and WiFi addresses. Folding them automatically needs either a
  DNS lookup or a `GET /v1/info` probe in the path that takes the lock.
  Either can block for seconds, and the probe is aimed at a device that
  may already be wedged. Instead, list them together in the alias map
  below, which uses the device's `unique_id` without contacting it. A
  spelling that isn't listed keeps its own key, so use one spelling per
  device.

`ultimate64_temp_gc.temp_ledger_key`, which keys the `/Temp` ledger,
delegates to this same function and adds nothing. The two must agree: a spelling that reaches one
lockfile has to reach one ledger, or a lane could hold the lock under one
spelling while another spelling spent a second `/Temp` budget on the same
hardware, or swept at a handover that the other spelling's lock never
signalled.

A process still running pre-#434 code holds its lock on the old,
un-normalised filename. For a bare lowercase IP or hostname (every
spelling this bench uses) the two filenames are identical; for any other
spelling, drain the old lane before running new code against the device.

## Multi-interface devices: the alias map

A U64E or C64U has an ethernet interface and a WiFi interface, and each
answers on its own address. A reflash that resets the config, a DHCP
lease change, or a switch between wired and WiFi moves the address while
the device stays the same. If both interfaces are up, both addresses work
at once. Every address is a separate key, so a lane keyed on `.81` and a
lane keyed on `.83` take two lockfiles and two `/Temp` ledgers for one
device, and neither excludes the other
([#519](https://github.com/JC-000/c64-test-harness/issues/519)).

The fix is to declare once which spellings are one device:

```toml
# ~/.config/c64-test-harness/devices.toml  (or $C64_DEVICE_ALIASES_FILE)
[devices.abc123]                       # the device's unique_id
hosts = ["192.0.2.81", "192.0.2.83", "u64e.lan"]
```

`normalize_device_host()` folds every listed spelling into
`uid-abc123`. The lockfile, the `/Temp` ledger and `device_lock_holder()`
all use that key, so it reaches every harness path in every project on
the machine that uses the harness. The lockfile record carries both the
spelling the holder used (`device_host`) and the folded key
(`device_key`).

- **The table name is the device's `unique_id`** from `GET /v1/info`, not
  an address. By default the firmware derives it from the flash chip's
  serial (`getProductUniqueId()` in `software/system/product.cc`). It
  survives reflashes and DHCP changes, and both interfaces report the
  same value, which is not true of the MAC. It is still a config item:
  Network Settings > Unique ID is `Default` (the serial-derived id), a
  value set by hand, or empty (omitted from `/v1/info`). Read it with a
  bodyless `GET /v1/info`, which costs no `/Temp` attachment.
- **For one-off runs**, `C64_DEVICE_ALIASES="abc123=192.0.2.81,192.0.2.83;..."`
  adds groups. On conflict the environment wins over the file.
- **Ports.** A port other than the default folds only if it is listed
  literally (`"192.0.2.81:8080"`). `device_key(host, port)` builds
  `host:port` before folding.
- **A broken map is fatal.** These all raise `DeviceAliasConfigError`
  (`backends/device_aliases.py`) before any lock is tried or any device
  contacted: a spelling listed under two ids, an empty `hosts`, an unknown
  key, an id that is not a filename-safe `unique_id`, invalid TOML, or a
  file present when no TOML parser is available. A missing file is an
  empty map.
- **The map is fixed once per process.** An edit takes effect in new
  processes only. That is deliberate: a held lock, its release `/Temp`
  drain and the client's ledger are each looked up by host at different
  times, and a map that changed in between would key them differently. A
  broken edit mid-hold would then make `release()` fail with the lock
  still held. Install or change the file between runs. Threads that race
  the very first read may each read the file, but the first complete map
  is the one every thread gets, then and for the rest of the process.
- **The map's readers use the normaliser you pass.** `configured_spellings`,
  `configured_unique_id` and `fold_alias` take the normaliser that reads
  the listed hosts. `normalize_device_host` and the spelling-only
  normaliser give the same map: `normalize_device_host` folds aliases
  itself, but no alias exists while the map is being built, so inside the
  build it applies its spelling rules only
  ([#557](https://github.com/JC-000/c64-test-harness/issues/557); before
  that fix this call hung on the first read in a process). What is frozen
  once per process is the configuration as written (file and
  environment); each normaliser passed gets the map built from it with
  that normaliser, and never sees another's. The built maps are kept by
  the callable's identity, at most eight at a time (oldest dropped and
  rebuilt to the same result), so a fresh lambda per call is rebuilt on
  each call and retains nothing past that bound. The configuration is
  frozen only once it has built for the first caller: one that does not
  build (a conflict, a `uid-` spelling) is not frozen, and every call
  raises until the file is fixed
  ([#602](https://github.com/JC-000/c64-test-harness/issues/602)). A
  listing that is a conflict only under one normaliser (two spellings
  that fold together under it, listed for two devices) raises
  `DeviceAliasConfigError` for that normaliser only.

### Catching an alias nobody configured

If an address isn't in the map, it keeps its own key. The client catches
that case **after** it has the lock, without making any request of its
own. It reuses the `unique_id` from the capability probe it already made,
and records "device X was reached under key K" in
`<lock dir>/identity-uid-<id>.json`. Before every attachment-creating
request it then checks:

| Finding | Leak-prone grade, hygiene armed | Otherwise |
|---|---|---|
| A configured address's **raw lockfile** is held by another process: a process running a harness without the alias map, or a wrapper that flocks the raw-address lockfile itself, possibly this process's own parent. The message gives the pid from the lockfile record, which a bare flock never rewrites, so it may name a former holder; a lockfile with no pid is reported as "pid unknown" (#539). Drop such a wrapper's flock: the `uid-` key already covers every listed address | `Ultimate64DeviceAliasError` before sending (a `Ultimate64TempHygieneError`; `U64_TEMP_GC_REQUIRED=0` does **not** lift it) | WARNING; raises under `U64_REQUIRE_DEVICE_LOCK=1` |
| Another key for this device is **locked right now** by the process that recorded it, after recording it (a lane the device has answered) | same refusal | WARNING; raises under `U64_REQUIRE_DEVICE_LOCK=1` |
| The alias map says this address is a **different device** from the one that answered | same refusal | WARNING; raises under `U64_REQUIRE_DEVICE_LOCK=1` |
| The device was reached under another key before, and that key is free, or held by a process the device has not answered under it (an address since handed to another device, a lock-only wrapper, a lane that has not uploaded yet) | WARNING once per process | WARNING once per process |

Each message names both keys and gives the exact TOML to add. A stale
record can only ever produce the warning, never a refusal. When an address
is recorded under one device it is removed from every other device's
record. The check does not run for a process that does not hold the lock.
A client that never probed (one constructed with an explicit
`write_mem_query_threshold`), or a device whose Unique ID config is empty,
gets only the raw-lockfile check.

### Migrating lanes

**Retire the #519 stopgap wrapper in the same step that installs the alias
file.** An upgraded wrapper's `DeviceLock("192.0.2.81")` folds to
`uid-abc123`, the same key its upgraded child takes, so the child would
queue behind its own parent until it timed out.

Lanes still on a harness without this change lock the raw address and
cannot see upgraded lanes. The reverse is covered: an upgraded lane probes
the raw lockfile of every configured address before each
attachment-creating request. It is refused on a leak-prone grade, and
warned on a post-safe one, or refused under `U64_REQUIRE_DEVICE_LOCK=1`.
Upgrade every lane that drives a device before relying on the map. On the
U64E, set `U64_REQUIRE_DEVICE_LOCK=1` in upgraded lanes until then.

## The rules

1. **Hold the lock for the whole run, not per call.** The unit of
   exclusion is the program on the machine, not the HTTP request. This
   is what a script does: everything under `scripts/` that drives a
   device holds it through `scripts/_u64_host.py` `hold_device_lock(host)`.

   **One deliberate exception: pytest runs lock per test, not per run.**
   `tests/conftest.py`'s autouse `device_lock_guard` takes the lock around
   each live test and releases it between tests, and the pytest runner
   scripts (`run_all_u64_live.py`, `run_sid_u64_live.py`,
   `run_u64_parallel_locked.py`) take no lock of their own. So a pytest
   run does **not** give whole-run exclusion: a neighbouring lane can take
   the device between two tests of your run, and device state one test
   leaves can be seen by another lane's next test. The reason is `/Temp`
   hygiene (issue #324). `Ultimate64Client` drains `/Temp` in two places.
   `close()` drains a client that leaked with no nesting check (on a
   leak-prone grade only while this process holds the lock, #513),
   so `close()` still drains a leaking client under any hold. A lock
   release callback drains it as well, and that is the only drain that
   catches a client the test never closes. Those callbacks fire only on
   the **outermost** release and are held weakly. An outer hold would
   therefore defer the lock-release drain on a leak-prone device (the
   C64U) to the end of the run, leaving every attachment the tests leaked
   in `/Temp` meanwhile. That trades a courtesy problem for a
   hardware-safety one. If you
   need whole-run exclusion, you need a different mechanism, not a wrapper
   around `pytest.main`.
2. **`run_prg` replaces the running program.** So does `run_crt`,
   `sid_play`, `reset()`, `reboot()`, and a `writemem` over live code.
   An unlocked `run_prg` is destructive, not merely rude.
3. **Fail closed.** If you cannot import the harness, refuse to run.
   Falling back to an unlocked run is precisely the failure being
   guarded against — and it is silent.
4. **Never diagnose a shared device alone.** Before concluding
   "degradation", check whether anyone else holds the lock, and re-run
   outside their window.

## Taking the lock

Through the manager, which locks for you:

```python
from c64_test_harness import create_manager

with create_manager(backend="u64", lock_timeout=1800.0) as mgr:
    with mgr.instance() as target:
        ...
```

Or directly, for a fixture or a bench tool:

```python
from c64_test_harness import DeviceLock, DeviceLockTimeout

lock = DeviceLock(host)
try:
    lock.acquire_or_raise(timeout=120.0)   # structured error, not a bare False
except DeviceLockTimeout as e:
    # e.holder_pid / e.pid_alive / e.lockfile_age_seconds /
    # e.device_reachable_rest.  Do NOT reboot the device on a timeout.
    raise
try:
    ...
finally:
    lock.release()
```

`lock_timeout` bounds the wait against **wedged or dead** holders only.
A live, progressing holder extends a waiter's deadline indefinitely, so
a neighbour running a multi-hour suite does not time you out.

## Rescuing a self-held wait from another thread

An `acquire()` on a lock **its own thread already holds** (through a
second `DeviceLock` instance, without `allow_nested=True`) cannot end its
own wait: the thread that would have to call `release()` is the one
blocked. Such a wait never extends its deadline, and since issue #273 it
is also capped.

Another thread holding a reference to the holder may release it
mid-wait, and the blocked acquire then succeeds. That rescue is supported
**within the grace only**: `_SELF_HELD_WAIT_GRACE` = 2.0 s. When the
caller's timeout is longer than that, the acquire logs a WARNING naming
the device, the requested timeout and the cap, and the timeout is capped
at 2.0 s. A helper that releases later than that is too late: `acquire()`
returns `False` and `acquire_or_raise()` raises `DeviceLockTimeout`. A
timeout shorter than the grace is served as given; the grace is a cap,
never a floor.

There is no opt-out keyword and no environment variable for this
(owner decision on #277, 2026-09-14). The measured cliff sits exactly at
the constant: a helper releasing at 1.95 s rescues, one releasing at
2.20 s does not. If what you actually have is one owner re-entering the
library while it already holds the device, pass `allow_nested=True`
instead; that joins the hold rather than waiting on it.

## The acquire budget: `U64_DEVICE_LOCK_TIMEOUT`

Where a caller does not pass a timeout, the budget comes from the
environment (issue #233):

| Call | Explicit argument | `U64_DEVICE_LOCK_TIMEOUT` unset |
|---|---|---|
| `DeviceLock.acquire()` / `acquire_or_raise()` | `timeout=` | 30 s (`DEFAULT_ACQUIRE_TIMEOUT`) |
| `create_manager()` / `UnifiedManager` | `lock_timeout=` | 60 s (`backends/unified_manager.py` `DEFAULT_LOCK_TIMEOUT`) |

- **An explicit argument always wins**, and when one is given the
  variable is not read at all. An explicit value is not checked against
  the rules below, with one exception: NaN raises `ValueError`, because a
  NaN deadline never expires. An explicit `inf` waits for ever, and zero or
  less makes a single attempt.
- **The variable is read at call time**, on every acquire. A long-lived
  manager sees a change.
- **Malformed, zero or negative, or non-finite is fatal**:
  `DeviceLockTimeoutConfigError`, a `ValueError`, so an `except
  TimeoutError` retry arm will not swallow a typo. It is raised before the
  lock is tried, and on the manager path before the device pool probes
  any device. `U64_DEVICE_LOCK_TIMEOUT` values of `30m`, `0`, `inf` and
  `nan` are all refused, including by the live-test guard in
  `tests/conftest.py`, which reads the variable through the same resolver
  with its own 300 s default. A budget of
  zero fails every queued run at once, and an infinite one makes a wedged
  device look the same as a busy one.
- **Empty (`U64_DEVICE_LOCK_TIMEOUT=`) means unset**: the default, plus
  one WARNING saying so.

This is the harness's first environment variable that is a *budget*
rather than a gate: it changes how long a wait may last, never whether
anything runs. What it bounds is unchanged, too. A live, progressing
holder still extends the deadline indefinitely, so raising the budget
buys time against wedged or dead holders and against the handoff-chain
bound, not against one long healthy run.

## Seeing the wait: progress lines and `on_wait`

A blocked acquire reports every 30 s, whether or not its deadline is
being extended (#233). Two forms carry the same four fields:

- **A log line** from `c64_test_harness.backends.device_lock`:
  `DeviceLock <host>: still waiting after Ns; holder pid=P, lockfile
  age=As, queue depth=D; <state>`. It is logged at INFO while the deadline
  is being extended (the existing extension WARNING already covers that
  case) and at WARNING otherwise.
- **A callback**: `acquire(..., on_wait=cb)` and `acquire_or_raise(...,
  on_wait=cb)` call `cb(elapsed, holder_pid, lockfile_age, queue_depth)`
  from the waiting thread. It is never called for an uncontended acquire.
  `queue_depth` counts the caller too. An exception the callback raises
  propagates out of `acquire`, abandons the wait and deregisters the
  waiter, so a caller can use it to cancel.

`lockfile_age` is the field that separates "healthy long run" from
"wedged". The line's `<state>` says `STALE, holder may be wedged` only
when two things hold: acquire is **not** extending on that poll, and the
age exceeds `progress_window`. That is the same threshold acquire extends
on, checked against acquire's own decision. So a progress line can never
call a holder wedged while acquire is still extending behind it. The
other states are "deadline extended", "held by this thread" (the
self-held cap above, which still logs its own WARNING),
"`progress_window=None`", "handoff chain", and "holder not progressing".

`DeviceLockTimeout` and its diagnostics are unchanged.

## Checking without adopting the package

For a runner that wants to be a good neighbour without restructuring
itself around the harness:

```python
import sys

try:
    from c64_test_harness import device_lock_holder, device_lock_path
except ImportError as exc:
    # Fail closed.  An unlocked run is worse than no run: it is a run
    # whose results you cannot trust and whose damage you will attribute
    # to the device.
    sys.exit(f"refusing to run: c64-test-harness unavailable ({exc})")

holder = device_lock_holder(HOST)
if holder is not None:
    sys.exit(
        f"device {HOST} is held by PID {holder['pid']} right now "
        f"({device_lock_path(HOST)}); not starting"
    )
```

`device_lock_holder()` costs one `open`, one non-blocking shared
`flock`, and one small read. No network traffic, no blocking, and it
cannot steal the lock from a real acquirer.

Checking is not holding, though. Between the check and your first write
somebody else can acquire. If your run matters, take the lock.

## The trap: `read_info()` is not the current holder

Both lanes in #194 independently got this wrong, so it gets its own
section.

**`release()` deliberately does not unlink the lockfile.** Deleting it
would race a process that has already opened the path and is about to
`flock` it: flocks are per-inode, re-creating the file yields a new
inode, and the two processes would then hold independent locks on the
same device. So the file is left behind on purpose.

The consequence:

> **A lockfile naming a dead PID is the normal state after any completed
> run.** It is not a stale lock, not a leak, and not a wedged holder.
> There is nothing to clean up.

(An unheld lockfile is swept by the next `acquire()` on *any* device, via
`cleanup_stale()`, which proves nobody holds it by taking the flock
first. A manual `rm` cannot prove that and must not be used.)

Two methods read that file and they answer different questions:

| | Question answered | Consults the flock? | Reports a finished run as a holder? |
|---|---|---|---|
| `DeviceLock.read_info()` | who held it **last** | no | **yes — this is the trap** |
| `device_lock_holder(host)` / `DeviceLock.foreign_holder(host)` | who holds it **now** | yes | no |

`read_info()` is the one a wrapper author reaches for first, and it
gives a confidently wrong answer — the same class of answer the lock
exists to prevent. It is for diagnostics only. Build on
`device_lock_holder()`.

`DeviceLock.held_by_this_process(host)` answers the other half ("is it
*us*?") from an in-process registry, at the cost of a dict lookup.

Note also that the lock record is live status only: it is a single
last-writer-wins slot, and unheld files are swept by unrelated acquires.
Nothing in this package can tell you which lane held a device an hour
ago.

## Taking and releasing the lock both matter to `/Temp`

**Acquiring is local**, and it is also the handover signal (#511). Each
time a process takes a device's flock (a nested join does not count), the
device's *acquire epoch* goes up (`device_lock.acquire_epoch(host)`, a dict
lookup). `acquire()` itself makes no network call. The `/Temp` ledger
compares that epoch with the epoch of its last successful sweep. So an
armed client on a leak-prone device sweeps `/Temp` before this hold's
first attachment-creating request, and if that sweep fails the request is
refused before anything is sent. A process that does **not** hold the
lock (in any lock directory) gets no sweep and no FTP-enable, and its
attachment-creating requests to a leak-prone device are refused. Only lock
holders are in the queue (#513 review). The sweep waits for the first upload,
not for `acquire()`, because at acquire time there is often no client and
so no grade to decide with. A post-safe device (the U64E, a C64 Ultimate ≥ 1.2.1) therefore sees
no sweep, no FTP-enable and no lock refusal. Its one extra request is a bodyless GET of
`User Interface Settings` -> `Temp Auto Cleanup`, once per device per process, before the
first attachment-creating request; if that reads `Disabled`, missing or unreadable, or the
caller pinned the device (`temp_hygiene_pin=True`, `U64_TEMP_HYGIENE_PIN=1`), the device is
treated as leak-prone and everything above applies (#674). Every locked path takes the flock through
`DeviceLock._try_acquire_once`: the manager, the conftest guard,
`hold_device_lock` and a bare `DeviceLock`. That is why the epoch lives
there.

**Releasing can make network calls.**

Releasing a `DeviceLock` is not purely local. Each `Ultimate64Client` registers its device's `/Temp`
ledger (`ultimate64_temp_gc.TempLedger.drain_on_lock_release`) through
`device_lock.register_release_callback`. The release path fires it **while
the flock is still held**, so the device is still exclusively ours when
the drain runs. Nested acquires fire it only on the outermost release. The
ledger is registered once per host, not once per client, so one release
drains once however many clients the process built (issue #295). The
callback registry holds weak references, and the ledger holds its clients
weakly, so registering never keeps a client alive. The ledger itself is held
for the life of the process, so a client that leaked and was garbage-collected
before the release is still drained: the ledger sweeps the device itself.

Two consequences for a lane author: a release may take FTP round trips
on a leak-prone device (it never raises out of `release()`, but it is not
infallible: a failed drain of attachments this process leaked blocks later
attachment-creating requests to that device until a sweep succeeds
(`U64_TEMP_GC_REQUIRED=0` downgrades that refusal to a WARNING), while a failed
inherited drain by a lane that leaked nothing only warns, and a release that did not drain
anything does not prove a clean device), and it is *why* handing the device to the next
lane clean is automatic rather than something each lane remembers to do.
The mechanism, the handover sweep, the budget and the failure modes are in
[`docs/u64_recovery.md`](u64_recovery.md) § "Harness-side mitigation:
FTP `/Temp` GC".

## The two warnings, and why there are two

### `advisory_lock_check` — at destructive-call time

Called before every non-GET request. It warns when **this** process
does not hold the lock and **another live process does** — and raises
`DeviceLockContentionError` instead under `U64_REQUIRE_DEVICE_LOCK=1`.
Single-user flows never see it.

Its blind spot is exactly the #194 shape: a colliding lane that never
took the lock is not a "live holder", so there is nothing for this check
to see.

### The unlocked-client notice — at construction time

Constructing an `Ultimate64Client` while this process holds no lock for
that host logs one WARNING, once per process per host, naming the
lockfile. It does not require anyone else to be visible; the point is to
tell *you* that *you* are unlocked, before the collision rather than
after.

A process running under a verified lock shell (see "Lock shells" below)
gets no notice: the shell's hold is its hold. A claim that does not verify,
or any error while checking it, does not silence it. The check reads the
default lock directory.

The destructive-call check (`advisory_lock_check`, above) treats a verified
shell the same way, but only for the holder that is the shell: a holder
with the shell's PID (`C64U_LOCK_PID`) gives no warning and no
`DeviceLockContentionError` under `U64_REQUIRE_DEVICE_LOCK=1`; any other
holder, including one in a caller-supplied `lock_dir`, still does.

Silence it with `U64_UNLOCKED_CLIENT_WARNING=0`, or per client with
`Ultimate64Client(host, warn_unlocked=False)`. Code that must build a
client just before acquiring the lock can wrap that construction in
`suppress_unlocked_warning()` — the harness's own `_LockedU64Manager`
does, because the inner pool chooses the device (and builds the
transport) before the host to lock is known. All three suppress a
*message*, never a check.

### Why the client does not just take the lock itself

It was considered and rejected. `Ultimate64Client` has many downstream
consumers for whom construction is not the unit of exclusion, and a
constructor that acquires a cross-process lock has its own failure modes
(when is it released? what happens on a 30-minute queue inside
`__init__`? what about the read-only probe?). The lock belongs to the
run, and the run is the caller's to scope.

## Lock shells: `C64U_LOCK_PID` and `require_device_lock`

A lock shell is an external process that holds the DeviceLock and runs a
child command with `C64U_LOCK_PID=<its pid>` and `C64U_LOCK_HOST=<host>`.
The child takes no lock of its own: the shell's hold is the hold. The
shell must keep the DeviceLock for that host for as long as the child
runs. The lockfile's holder must be the shell's PID, so the shell takes
the lock itself; a holder it merely knows about does not count.

`lock_shell_holds(host)` checks the claim. It lives in
`backends/device_lock.py`, and `scripts/_u64_host.py` re-exports it for the
scripts:

- `C64U_LOCK_PID` unset: there is no shell, so the answer is False.
- `C64U_LOCK_HOST` set and naming another device: False.
- Otherwise the claim must hold, or `LockShellClaimError` is raised:
  `device_lock_holder(host)` names that PID, and that PID is an ancestor of
  the current process (its parent, grandparent, ... read with `ps`). A
  process that inherited the variables but was not started under the shell
  is refused.

`require_device_lock(host)` in `scripts/_u64_host.py` (not the no-argument
`backends/device_lock.require_device_lock()`, which only reports whether
`U64_REQUIRE_DEVICE_LOCK` is set) refuses
(`DeviceLockNotHeldError`, also defined there) unless this process holds the lock
(`lock_held_for`) or a lock shell holds it as above. A script that reaches
the device through an injected factory calls it as the first statement of
that factory; `tests/test_u64_runner_script_gates.py` accepts that shape in
place of a `with hold_device_lock(...)` block. It takes no lock and waits
for nothing.

Since #582 these gates of the harness's own accept the same verified claim:
the FTP storage helpers (`storage_*`), the Remote Menu driver
(`Ultimate64RemoteMenu`, every call), `read_wifi_ident`, the tape
functions (`tape_*`, #584), and `uci_control_command` (#594). Each asks
`lock_held_for` first, which sees only locks this process holds, and then
`lock_shell_refusal(host)` (`backends/ultimate64_temp_gc.py`), which is
`None` only when `lock_shell_holds(host)` is true. They ask before every
FTP session and every telnet session, so a shell that drops the lock
mid-run stops its child at the next one (a child that joined the shell's
hold with `allow_nested` is asked the same way, below). A claim that does not hold, or a
shell bound to another device, is refused as an unlocked process is:
`Ultimate64StorageError`, `RemoteMenuLockError` or `UCILockError`, before any
connection.

That is what lets `scripts/ram_run_u64.py` and
`python -m c64_test_harness.tools.flash_esp` run under a lock the caller
already holds, like `jtag_load.py`, `blaster_load_u64.py` and
`power_outlet.py`:

- **In process.** A driver that holds the `DeviceLock` and calls
  `ram_run(...)` or `flash_esp.main([...])` is joined (`allow_nested=True`)
  and still holds the lock on return. This process's own hold is asked
  first and the environment second, so a driver that is also a lock shell
  for its children, with its own PID in `C64U_LOCK_PID`, is not refused as
  a non-ancestor.
- **Under a lock shell.** Neither tool takes a lock. Each verifies the
  claim once before anything is sent (`ram_run`: `JtagLoadError("lock")`
  before the `/v1/info` read; `flash_esp`: exit 2), so a forged or stale
  claim cannot stop a run after its upload.
- **A shell bound to another device** covers nothing: the tool takes this
  device's lock itself, and waits or times out as any other process would.

The scripts can run against another harness tree (`C64_HARNESS_SRC`). A
tree from before #582 has no `lock_shell_holds`: with `C64U_LOCK_PID`
unset the scripts lock as they always did, and with it set the claim
cannot be verified and is refused (`LockShellClaimError`). Such a tree
also has no `bound_device_id` (#592): the scripts compute the same answer
from `normalize_device_host` (`scripts/_u64_host.py`), never an
ImportError.

**`DeviceLock(allow_nested=True)` joins a verified lock shell (#661).** A
live module run as a child of a lock shell used to queue behind its own
parent until the timeout, in the module-scoped live fixtures, in
`tests/conftest.py`'s per-test guard and in `create_manager`, because
`allow_nested` joined only a hold of the same process. Now an `acquire` with
`allow_nested=True` that finds no in-process hold asks `lock_shell_holds`
(the claim is verified, never trusted: the lockfile's live holder, after
alias folding, is the PID in `C64U_LOCK_PID`, and that PID is an ancestor of
this process) and, if it verifies, joins. Any other outcome (variable unset,
another device, a dead pid, a holder that is not that pid, an ancestor that
is not the holder, a `lock_dir` other than the default, any error) changes
nothing: the acquire queues exactly as before, and when `C64U_LOCK_PID` is
set the refusal is logged at WARNING once per process and device, naming why.
Without `allow_nested` nothing changes.

What a joined child may and may not do:

- **Joiners take turns.** Joining processes take an exclusive flock on
  `<lockfile>.join` (the shell never does), with the acquire's timeout and
  progress lines, taken at the first join in a process and dropped at its
  last joined release. So `scripts/run_u64_parallel_locked.py` or xdist
  inside a lock shell runs its children one at a time, as the per-test guard
  does without a shell. **A wait for the turn that runs out does not queue
  behind the shell.** The wait is bounded by the acquire's timeout, once:
  when it runs out, the claim is verified again. If it still verifies (a
  sibling has the turn and the shell is still holding), `acquire` returns
  `False` (`acquire_or_raise` raises its timeout error) after one WARNING
  saying a sibling holds the turn; the flock queue could not succeed while
  the shell holds, and waiting there would last as long as the shell run
  (#661 again, for siblings). If the claim no longer verifies, the acquire
  queues as for any caller without a shell, with a fresh timeout, so a
  caller whose claim stopped verifying during the turn wait can wait up to
  twice its budget in total. Each first join advances the acquire epoch: for the
  `/Temp` hygiene it is a handover, so the ledger sweeps before its next
  attachment, exactly as between consecutive real holders; no other joiner
  has an upload in flight while it does.
- **Every lock question is re-verified.** A join is not a flock this process
  owns and is not kept in the in-process registry as one:
  `held_by_this_process`, `held_by_this_process_in_any_dir` (so
  `lock_held_for`, and with it the storage, Remote Menu, tape and UCI gates
  and the leak-prone `/Temp` refusal) answer a joined hold with a fresh
  `lock_shell_holds`. A shell that has released, died, or lost the lock to
  another process stops its child at the next question, as the #582
  paragraph above says. An operation already in flight is not interrupted.
  A real flock hold in the same process wins over a join.
- **Flash and persistence gates refuse a join.** `flash_firmware` (and its
  re-check during the flash), `save_config_item_to_flash` and
  `save_time_zone_to_flash` need a flock this process took
  (`owned_by_this_process_in_any_dir`, `lock_owned_for`) and say so. All the
  other gates (`storage_*`, Remote Menu, `read_wifi_ident`, tape,
  `uci_control_command`, the `/Temp` hygiene, the client's identity check and
  `enable_ftp_service`) accept a freshly verified join: the FTP enable is a
  RAM-only config write that the joined process's own `/Temp` handover sweep
  makes anyway.
- **Hygiene.** The shell's own release runs in another process and cannot
  see this process's ledger, so the last joined release in the process runs
  this process's release drain (the registered release callbacks), while the
  shell's flock is still held and only if the claim still verifies; if the
  shell has gone the drain is skipped with a WARNING (it would run
  unlocked). A child that crashes leaves its uploads for the next process
  that sweeps.
- **One joined process at a time, and no nesting across processes.** A
  process tree under a lock shell gets one joined process at a time. A joined
  process must not spawn another process that takes the lock while it still
  holds its join: the grandchild would queue for the turn behind its own
  parent. It fails after one timeout with the WARNING above, not with a hang.
  A joined process is not a lock shell for its children. Finish the join
  (release the lock) before starting a child that needs it, or run the
  children as siblings of the joined process.
- **Joining happens at acquire time.** If the shell goes away mid-run, the
  next lock question fails; nothing already running is stopped.

**Outside a `DeviceLock` join, the `/Temp` hygiene does not accept a lock
shell.** Its ledger, its handover sweep and its release drains belong to
the process that holds the flock or has joined it as above, so
`Ultimate64Client` and `liveness_probe` still gate on `lock_held_for`
alone. On a leak-prone device a lock shell's child that did not join (a
plain `DeviceLock` or no lock at all) is refused every attachment-creating
request (`Ultimate64TempHygieneError`), exactly as an unlocked process is.
`flash_firmware`,
`save_config_item_to_flash` and `save_time_zone_to_flash` need a lock this
process took itself; a lock shell's hold does not count, joined or not.

`scripts/volatile_load.py`'s session takes the lock in this process (or leaves it to a verified lock
shell), so the storage helpers, the Remote Menu driver and the bench scripts called in its
body pass their checks either way.

## Related

- `docs/u64_recovery.md` — wedge tiers and what to do instead of a
  power-cycle. Read it before concluding a shared device is broken.
- [`docs/u64_recovery.md`](u64_recovery.md) § "Recovery primitives" and
  § "The poweroff guard" — what `reset()`, `reboot()` and `recover()` do
  and do not clear, and why `poweroff()` is irrecoverable over the
  network.
