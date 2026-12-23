"""#511: sweep ``/Temp`` when the device queue advances, and fail closed.

Owner, 2026-09-28: "Can we have the harness check the directory and clear it
when the device queue advances to the next user? I'm not sure we really need
to allow 6 deep either, I think only the most recent file gets a lock."

What is pinned here, against a fake device that answers REST and FTP and
records every request:

* a process that takes a leak-prone device's ``DeviceLock`` (or has never
  swept it at all) sweeps ``/Temp`` before its first attachment-creating
  request -- and if that sweep fails, the request is refused **before**
  anything is sent, so no process spends a budget on a device it could not
  clean first (the #433 gap: a fresh ledger used to spend six);
* the sweep keeps the youngest managed file and any image a drive has
  mounted, and nothing else -- the 1.1.0 source holds no other attachment
  open once its request has returned;
* once one attachment is pending, the next attachment-creating request
  sweeps first (budget 1), so resident managed files stay at two;
* a handover sweep that FTP refuses makes the process's one FTP-enable
  attempt and retries (owner decision 2026-09-28), and is refused if FTP
  still will not come up;
* the sweep and the enable happen only for a process that holds the
  device's ``DeviceLock``: an unlocked process is refused without touching
  FTP or config (supervisor ruling on the #513 review);
* a sweep never deletes a file whose upload is still in flight in this
  process, and deletes nothing when it cannot read the mounted-image list;
* ``U64_TEMP_GC_REQUIRED=0`` and ``temp_hygiene=False`` still disarm;
* a post-safe device (the U64E) sees no new request at all, even under
  ``U64_AUTO_TEMP_GC=1``.

No device: HTTP and FTP are faked.
"""
from __future__ import annotations

import ftplib
import json
import threading
import time
import urllib.parse
import uuid
from unittest.mock import MagicMock, patch

import pytest

from c64_test_harness.backends import ultimate64_temp_gc as gc_mod
from c64_test_harness.backends import device_lock as lock_mod
from c64_test_harness.backends.device_lock import DeviceLock
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Client,
    Ultimate64TempHygieneError,
)

PRG = b"\x01\x08" + b"\x00" * 40

LEAK_PRONE = {"product": "C64 Ultimate", "firmware_version": "1.1.0"}
POST_SAFE = {"product": "Ultimate 64", "firmware_version": "3.15"}


class _Resp:
    def __init__(self, body: bytes = b"", status: int = 200) -> None:
        self._body = body
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def read(self) -> bytes:
        return self._body


AUTO_CLEANUP_PATH = "/v1/configs/User Interface Settings/Temp Auto Cleanup"


class FakeDevice:
    """One Ultimate: REST routes that leave ``/Temp/temp%04x`` like 1.1.0
    (``attachment_writer.h``: a static hex counter per body-carrying POST),
    a drives listing, and an FTP server over the same ``/Temp``.

    ``log`` is every request in order, as ``("REST", method, path)`` or
    ``("FTP", command, argument)``.
    """

    def __init__(self, info: dict, *, ftp_up: bool = True) -> None:
        self.info = info
        self.ftp_up = ftp_up
        #: Whether ``PUT /v1/configs/Network Settings/FTP File Service``
        #: ``?value=Enabled`` brings FTP up. ``False`` models a device whose
        #: FTP will not come up however it is configured.
        self.ftp_enable_works = False
        #: What ``GET /v1/configs/Network Settings/FTP File Service`` reports
        #: as ``current``; the PUT sets it, a power-cycle puts it back.
        self.ftp_config = "Disabled"
        #: What ``GET /v1/configs/User Interface Settings/Temp Auto Cleanup``
        #: reports as ``current`` (#674); ``None`` answers HTTP 404, and
        #: ``"raise"`` an HTTP 500.
        self.auto_cleanup: str | None = "Enabled"
        #: ``GET /v1/drives`` answers HTTP 500 when set.
        self.drives_fail = False
        #: POSTs to these paths hold their attachment "in flight" until
        #: :attr:`release_in_flight` is set, like a body still streaming.
        self.hold_paths: set[str] = set()
        self.release_in_flight = threading.Event()
        self.in_flight: list[str] = []
        self.deleted_in_flight: list[str] = []
        self.ram = bytearray(0x10000)
        self.temp: list[str] = []
        #: Post-safe layout (upstream ``filemanager.cc``: ``Temp Subfolders``
        #: on): uploads land in ``/Temp/cache/upload`` and ``/Temp`` itself
        #: lists only ``cache``.  ``cwd`` is tracked per fake FTP session.
        self.cache_layout = False
        self.upload: list[str] = []
        #: Exceptions the fake FTP raises for the upload-directory listing.
        self.upload_cwd_error: Exception | None = None
        self.upload_nlst_error: Exception | None = None
        self.counter = 0
        self.mounted: dict[str, str] = {}
        self.log: list[tuple[str, str, str]] = []
        self.peak = 0

    # -- helpers ---------------------------------------------------------
    def attach(self) -> str:
        name = f"temp{self.counter:04x}"
        self.counter += 1
        (self.upload if self.cache_layout else self.temp).append(name)
        self.peak = max(self.peak, len(self.temp) + len(self.upload))
        return name

    def posts(self) -> list[str]:
        return [path for kind, method, path in self.log if kind == "REST" and method == "POST"]

    def ftp_sessions(self) -> int:
        return sum(1 for kind, cmd, _ in self.log if kind == "FTP" and cmd == "connect")

    def ftp_enables(self) -> list[str]:
        return [p for p in self.config_writes() if p.endswith("/FTP File Service")]

    def config_writes(self) -> list[str]:
        return [
            path for kind, method, path in self.log
            if kind == "REST" and method == "PUT" and path.startswith("/v1/configs")
        ]

    # -- REST ------------------------------------------------------------
    def urlopen(self, req, timeout=None):
        method = req.get_method()
        parsed = urllib.parse.urlsplit(req.full_url)
        path = urllib.parse.unquote(parsed.path)
        self.log.append(("REST", method, path))
        if path == "/v1/info":
            return _Resp(json.dumps(self.info).encode())
        if path == "/v1/machine:readmem":
            q = dict(urllib.parse.parse_qsl(parsed.query))
            addr, length = int(q["address"], 16), int(q["length"])
            return _Resp(bytes(self.ram[addr:addr + length]))
        if path == "/v1/machine:writemem" and method == "POST":
            q = dict(urllib.parse.parse_qsl(parsed.query))
            if "address" in q:
                addr = int(q["address"], 16)
                self.ram[addr:addr + len(req.data)] = req.data
        if path == "/v1/drives":
            if self.drives_fail:
                return _Resp(b"", status=500)
            drives = [
                {letter: {"image_file": name, "image_path": "/Temp/"}}
                for letter, name in sorted(self.mounted.items())
            ]
            return _Resp(json.dumps({"drives": drives}).encode())
        if method == "PUT" and path == "/v1/configs/Network Settings/FTP File Service":
            query = dict(urllib.parse.parse_qsl(parsed.query))
            self.ftp_config = query.get("value", self.ftp_config)
            if query.get("value") == "Enabled" and self.ftp_enable_works:
                self.ftp_up = True
            return _Resp(b"{}")
        if method == "GET" and path == AUTO_CLEANUP_PATH:
            if self.auto_cleanup is None:
                return _Resp(b"", status=404)
            if self.auto_cleanup == "raise":
                return _Resp(b"", status=500)
            if self.auto_cleanup == "exc":
                raise OSError("connection reset")
            if self.auto_cleanup == "absent":
                # Answers 200 with the category but not the item.
                return _Resp(json.dumps({
                    "User Interface Settings": {}, "errors": [],
                }).encode())
            return _Resp(json.dumps({
                "User Interface Settings": {"Temp Auto Cleanup": {
                    "current": self.auto_cleanup,
                    "values": ["Disabled", "Enabled"],
                    "default": "Enabled",
                }},
                "errors": [],
            }).encode())
        if method == "GET" and path == "/v1/configs/Network Settings/FTP File Service":
            return _Resp(json.dumps({
                "Network Settings": {"FTP File Service": {
                    "current": self.ftp_config,
                    "values": ["Disabled", "Enabled"],
                    "default": "Disabled",
                }},
                "errors": [],
            }).encode())
        if method == "POST" and req.data is not None:
            name = self.attach()
            if path.startswith("/v1/drives/") and path.endswith(":mount"):
                self.mounted[path.split("/")[3].split(":")[0]] = name
            if path in self.hold_paths:
                self.in_flight.append(name)
                assert self.release_in_flight.wait(5.0), "never released"
                self.in_flight.remove(name)
        return _Resp(b"{}")

    # -- FTP -------------------------------------------------------------
    def ftp_factory(self, *args, **kwargs):
        device = self

        class _FTP:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return None

            def connect(self, host, port=21, timeout=None):
                device.log.append(("FTP", "connect", host))
                if not device.ftp_up:
                    raise ConnectionRefusedError(61, "Connection refused")

            def login(self, user, password):
                device.log.append(("FTP", "login", user))

            cwd_path = "/"

            def cwd(self, path):
                device.log.append(("FTP", "cwd", path))
                if path not in ("/Temp", "/Temp/cache/upload"):
                    raise ftplib.error_perm("550 no such directory")
                if path == "/Temp/cache/upload" and device.upload_cwd_error:
                    raise device.upload_cwd_error
                if path == "/Temp/cache/upload" and not device.cache_layout:
                    raise ftplib.error_perm("550 no such directory")
                self.cwd_path = path

            def nlst(self):
                device.log.append(("FTP", "nlst", ""))
                if self.cwd_path == "/Temp/cache/upload":
                    if device.upload_nlst_error:
                        raise device.upload_nlst_error
                    return list(device.upload)
                if device.cache_layout:
                    return ["cache"] + list(device.temp)
                return list(device.temp)

            def delete(self, name):
                device.log.append(("FTP", "delete", name))
                base = name.rsplit("/", 1)[-1]
                if base in device.in_flight:
                    device.deleted_in_flight.append(base)
                if name.startswith("/Temp/cache/upload/") or (
                    "/" not in name and self.cwd_path == "/Temp/cache/upload"
                ):
                    device.upload.remove(base)
                else:
                    device.temp.remove(name)

        return _FTP()


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    for var in (
        gc_mod.AUTO_GC_ENV, gc_mod.BUDGET_ENV, gc_mod.REQUIRED_ENV,
        gc_mod.KEEP_ENV, gc_mod.PIN_ENV,
    ):
        monkeypatch.delenv(var, raising=False)
    gc_mod._reset_temp_ledgers()
    yield
    gc_mod._reset_temp_ledgers()


@pytest.fixture
def host() -> str:
    return f"dev-{uuid.uuid4().hex[:10]}"


@pytest.fixture
def device(monkeypatch: pytest.MonkeyPatch):
    """A leak-prone device with FTP up; tests flip ``info``/``ftp_up``."""
    dev = FakeDevice(dict(LEAK_PRONE))
    monkeypatch.setattr(gc_mod, "FTP", dev.ftp_factory)
    with patch("urllib.request.urlopen", MagicMock(side_effect=dev.urlopen)):
        yield dev


def _client(host: str, **kwargs) -> Ultimate64Client:
    """A client that grades itself from the fake device's ``/v1/info``."""
    kwargs.setdefault("warn_unlocked", False)
    return Ultimate64Client(host, **kwargs)


def _lock(host: str, tmp_path) -> DeviceLock:
    lock = DeviceLock(host, lock_dir=tmp_path, heartbeat_interval=None)
    assert lock.acquire(timeout=1.0)
    return lock


# ------------------------------------------------------------- fail closed
def test_failed_acquire_sweep_refuses_the_first_upload(device, host, tmp_path):
    """FTP down at handover: the first upload is refused and nothing is sent."""
    device.ftp_up = False
    device.temp[:] = ["temp0000", "temp0001", "temp0002"]  # a crashed neighbour's
    lock = _lock(host, tmp_path)
    try:
        c = _client(host)
        assert c.temp_hygiene_armed
        with pytest.raises(Ultimate64TempHygieneError):
            c.run_prg(PRG)
        assert device.posts() == []
        assert device.ftp_sessions() >= 1, "the sweep must have been tried"
        assert device.temp == ["temp0000", "temp0001", "temp0002"]
        # Owner, 2026-09-28: the handover sweep makes the one FTP-enable
        # attempt; FTP stayed down, so the upload is still refused.
        assert device.ftp_enables() == ["/v1/configs/Network Settings/FTP File Service"]
        # And it stays refused: a second attempt sends nothing either, and
        # the enable is not tried again in this process.
        with pytest.raises(Ultimate64TempHygieneError):
            c.write_mem(0xC000, b"x" * 200)
        assert device.posts() == []
        c2 = _client(host)
        with pytest.raises(Ultimate64TempHygieneError):
            c2.run_prg(PRG)
    finally:
        lock.release()
    assert len(device.ftp_enables()) == 1


def test_ftp_off_at_handover_is_enabled_once_then_swept_then_uploaded(
    device, host, tmp_path
):
    """FTP File Service off (the 1.1.0 default): one enable, the sweep, the upload."""
    device.ftp_up = False
    device.ftp_enable_works = True
    device.temp[:] = ["temp0000", "temp0001"]
    device.counter = 2
    lock = _lock(host, tmp_path)
    try:
        c = _client(host)
        c.run_prg(PRG)
        c.run_prg(PRG)
        log = list(device.log)
    finally:
        lock.release()
    assert device.ftp_enables() == ["/v1/configs/Network Settings/FTP File Service"]
    enable = log.index(("REST", "PUT", "/v1/configs/Network Settings/FTP File Service"))
    first_post = log.index(("REST", "POST", "/v1/runners:run_prg"))
    # The failed sweep, then the enable, then a sweep that deletes, then the upload.
    assert ("FTP", "connect", host) in log[:enable]
    deletes = [i for i, entry in enumerate(log) if entry[1] == "delete"]
    assert deletes and enable < deletes[0] < first_post
    assert len(device.posts()) == 2


def test_the_handover_enable_is_attempted_once_per_process(device, host, tmp_path):
    """FTP will not come up: one enable, then refused. A later sweep lifts
    the block, the next handover fails again, and no second enable goes out."""
    device.ftp_up = False
    lock = _lock(host, tmp_path)
    c = _client(host)
    with pytest.raises(Ultimate64TempHygieneError):
        c.run_prg(PRG)
    device.ftp_up = True
    lock.release()  # the release drain sweeps, and succeeds: block lifted
    device.ftp_up = False
    lock = _lock(host, tmp_path)
    try:
        with pytest.raises(Ultimate64TempHygieneError):
            _client(host).run_prg(PRG)
    finally:
        lock.release()
    assert len(device.ftp_enables()) == 1
    assert device.posts() == []


def test_enable_ftp_service_then_relock_lifts_a_refusal(device, host, tmp_path):
    """The remedy the refusal names, end to end (#546 review, finding 1).

    The process's one hygiene enable is spent in the first hold; the device is
    then power-cycled (FTP off, ``/Temp`` empty), so the next hold's handover
    sweep fails and the upload is refused. ``enable_ftp_service`` brings FTP
    up but does not by itself lift the refusal: only a successful sweep does.
    Releasing the lock runs the release drain, which sweeps; the next hold's
    upload then goes through after its own handover sweep.
    """
    from c64_test_harness.backends.ultimate64_helpers import enable_ftp_service

    device.ftp_up = False
    device.ftp_enable_works = True
    lock = _lock(host, tmp_path)
    c = _client(host)
    c.run_prg(PRG)  # handover: the process's one enable, sweep, upload
    lock.release()
    assert len(device.ftp_enables()) == 1
    # The owner power-cycles the device: FTP and its config back to off.
    device.ftp_up, device.ftp_config, device.temp[:] = False, "Disabled", []
    lock = _lock(host, tmp_path)
    try:
        with pytest.raises(Ultimate64TempHygieneError):
            c.run_prg(PRG)
        posts = len(device.posts())
        assert enable_ftp_service(c) is True
        assert device.ftp_up
        # Same hold: still refused, and nothing is swept or sent.
        sessions = device.ftp_sessions()
        with pytest.raises(Ultimate64TempHygieneError):
            c.run_prg(PRG)
        assert device.ftp_sessions() == sessions
        assert len(device.posts()) == posts
    finally:
        lock.release()  # the release drain sweeps, and succeeds
    assert device.ftp_sessions() > sessions, "the release drain must sweep"
    lock = _lock(host, tmp_path)
    try:
        c.run_prg(PRG)
    finally:
        lock.release()
    assert len(device.posts()) == posts + 1
    assert len(device.ftp_enables()) == 2  # the hygiene's one, and the helper's


def test_required_zero_makes_no_enable_attempt_at_handover(
    device, host, tmp_path, monkeypatch
):
    """``U64_TEMP_GC_REQUIRED=0`` opts out of enforcement: no config write."""
    monkeypatch.setenv(gc_mod.REQUIRED_ENV, "0")
    device.ftp_up = False
    device.ftp_enable_works = True
    lock = _lock(host, tmp_path)
    try:
        _client(host).run_prg(PRG)
        log = list(device.log)
    finally:
        lock.release()
    assert ("REST", "PUT", "/v1/configs/Network Settings/FTP File Service") not in log


def test_a_fresh_process_is_refused_before_spending_anything(device, host, tmp_path):
    """The #433 gap: a new process against a device whose sweep fails.

    Before #511 its fresh ledger spent a whole budget (six uploads) before
    its first sweep could fail. Now nothing goes out.
    """
    device.ftp_up = False
    for _process in range(3):
        gc_mod._reset_temp_ledgers()  # a new pytest invocation
        lock = _lock(host, tmp_path)
        try:
            c = _client(host)
            with pytest.raises(Ultimate64TempHygieneError):
                c.run_prg(PRG)
        finally:
            lock.release()
    assert device.posts() == []
    assert device.temp == []
    # One enable attempt per process, each of which failed.
    assert len(device.ftp_enables()) == 3


def test_an_unlocked_process_is_refused_without_touching_ftp_or_config(device, host):
    """Only lock holders are in the queue: an unlocked process gets neither
    the sweep nor the FTP-enable, and its upload is refused."""
    device.ftp_up = False
    device.ftp_enable_works = True
    device.temp[:] = ["temp0000", "temp0001"]
    c = _client(host)
    with pytest.raises(Ultimate64TempHygieneError, match="DeviceLock"):
        c.run_prg(PRG)
    assert device.posts() == []
    assert device.ftp_sessions() == 0
    assert device.config_writes() == []
    assert device.temp == ["temp0000", "temp0001"]


def test_a_lock_shells_child_is_still_unlocked_to_the_hygiene(device, host, monkeypatch):
    """#582 let the storage helpers and the Remote Menu accept a verified ancestor lock shell. The /Temp gate did
    not move: the ledger and its drains belong to the process that holds the lock, so the shell's child is
    refused before anything is sent, FTP and config untouched."""
    from lock_shell_fake import fake_lock_shell
    fake_lock_shell(monkeypatch, host)
    assert gc_mod.lock_shell_refusal(host) is None          # the shell is genuine: the storage gate would open
    assert not gc_mod.lock_held_for(host)
    device.ftp_up = False
    device.ftp_enable_works = True
    device.temp[:] = ["temp0000", "temp0001"]
    with pytest.raises(Ultimate64TempHygieneError, match="DeviceLock"):
        _client(host).run_prg(PRG)
    assert device.posts() == []
    assert device.ftp_sessions() == 0
    assert device.config_writes() == []
    assert device.temp == ["temp0000", "temp0001"]


def test_an_unlocked_process_is_refused_even_with_ftp_up(device, host):
    device.temp[:] = ["temp0000", "temp0001"]
    with pytest.raises(Ultimate64TempHygieneError, match="DeviceLock"):
        _client(host).run_prg(PRG)
    assert device.posts() == []
    assert device.ftp_sessions() == 0


def test_holding_another_devices_lock_does_not_count(device, host, tmp_path):
    """The lock that counts is this device's, in any lock directory."""
    other = _lock(host + "-other", tmp_path)
    try:
        with pytest.raises(Ultimate64TempHygieneError, match="DeviceLock"):
            _client(host).run_prg(PRG)
        assert device.ftp_sessions() == 0
        mine = _lock(host, tmp_path)
        try:
            _client(host).run_prg(PRG)
        finally:
            mine.release()
    finally:
        other.release()
    assert device.posts() == ["/v1/runners:run_prg"]


def test_required_zero_does_not_lift_the_unlocked_refusal(device, host, monkeypatch):
    """#513 re-verify, finding 1: ``U64_TEMP_GC_REQUIRED=0`` downgrades only
    the "hygiene impossible" refusal. Before, an unlocked process under it
    uploaded 20 times with no sweep (resident 20). ``temp_hygiene=False``
    stays the one explicit disarm."""
    monkeypatch.setenv(gc_mod.REQUIRED_ENV, "0")
    c = _client(host)
    for _ in range(20):
        with pytest.raises(Ultimate64TempHygieneError, match="DeviceLock"):
            c.run_prg(PRG)
    c.close()
    assert device.posts() == []
    assert device.temp == []
    assert device.ftp_sessions() == 0
    assert device.config_writes() == []


def test_the_free_probe_refuses_unlocked_even_under_required_zero(device, host, monkeypatch):
    from c64_test_harness.backends import ultimate64_probe as probe_mod

    monkeypatch.setenv(gc_mod.REQUIRED_ENV, "0")
    with pytest.raises(Ultimate64TempHygieneError, match="DeviceLock"):
        probe_mod._reserve_probe_attachments(
            host, 2, armed=True, operation="liveness_probe"
        )
    assert gc_mod.temp_ledger_for(host).pending == 0
    assert device.ftp_sessions() == 0


def test_close_does_not_sweep_or_enable_while_unlocked(device, host, tmp_path, monkeypatch):
    """A client that leaked under the lock (REQUIRED=0, FTP down) and then
    closes after the lock is gone must not sweep or write config unlocked."""
    monkeypatch.setenv(gc_mod.REQUIRED_ENV, "0")
    device.ftp_up = False
    lock = _lock(host, tmp_path)
    c = _client(host)
    try:
        c.run_prg(PRG)                       # handover fails, warned, sent
    finally:
        lock.release()                       # release drain runs under the lock
    sessions, writes = device.ftp_sessions(), list(device.config_writes())
    device.ftp_up = True
    c.close()
    assert device.ftp_sessions() == sessions
    assert device.config_writes() == writes


def test_the_free_probe_is_refused_unlocked(device, host):
    from c64_test_harness.backends import ultimate64_probe as probe_mod

    with pytest.raises(Ultimate64TempHygieneError, match="DeviceLock"):
        probe_mod._reserve_probe_attachments(
            host, 2, armed=True, operation="liveness_probe"
        )
    assert device.ftp_sessions() == 0
    assert gc_mod.temp_ledger_for(host).pending == 0


# ----------------------------------------------------- in-flight uploads
def test_a_sweep_never_deletes_an_upload_still_in_flight(device, host, tmp_path):
    """#513 review, finding 1: two of this process's uploads are still
    streaming when a third sweeps. keep=1 deleted the older one mid-write;
    1.1.0 FatFS has no open-file lock (FF_FS_LOCK 0), so that is a delete of
    an open file on the RAM disk."""
    lock = _lock(host, tmp_path)
    try:
        c = _client(host)
        c.run_prg(PRG)                       # handover sweep, then temp0000
        device.hold_paths.add("/v1/machine:writemem")
        workers = [
            threading.Thread(target=c.write_mem, args=(0xC000, b"x" * 200))
            for _ in range(2)
        ]
        for w in workers:
            w.start()
        deadline = time.monotonic() + 5.0
        while len(device.in_flight) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(device.in_flight) == 2
        c.run_prg(PRG)                       # sweeps: pending > 0
        device.release_in_flight.set()
        for w in workers:
            w.join(5.0)
    finally:
        device.release_in_flight.set()
        lock.release()
    assert device.deleted_in_flight == []


def test_the_free_probe_sweep_keeps_in_flight_uploads(device, host, tmp_path):
    from c64_test_harness.backends import ultimate64_probe as probe_mod

    device.temp[:] = ["temp0000", "temp0001", "temp0002"]
    device.counter = 3
    ledger = gc_mod.temp_ledger_for(host)
    ledger.begin_reservation(2, armed=True)  # two uploads still streaming
    lock = _lock(host, tmp_path)
    try:
        probe_mod._reserve_probe_attachments(
            host, 2, armed=True, operation="liveness_probe"
        )
    finally:
        lock.release()
    deleted = [arg for kind, cmd, arg in device.log if cmd == "delete"]
    assert "temp0001" not in deleted and "temp0002" not in deleted


# ------------------------------------------------- unreadable drives list
def test_an_unreadable_drives_list_deletes_nothing_and_refuses(device, host, tmp_path):
    """#513 review, finding 4: without the mounted list a non-youngest image
    could be deleted while open. Fail closed instead."""
    device.temp[:] = ["temp0000", "temp0001", "temp0002"]
    device.counter = 3
    device.mounted["a"] = "temp0000"
    device.drives_fail = True
    lock = _lock(host, tmp_path)
    try:
        c = _client(host)
        with pytest.raises(Ultimate64TempHygieneError):
            c.run_prg(PRG)
        log = list(device.log)
    finally:
        lock.release()
    assert [arg for kind, cmd, arg in log if cmd == "delete"] == []
    assert device.posts() == []


def test_the_handover_sweep_runs_before_the_first_post(device, host, tmp_path):
    """FTP up: the sweep collects what a neighbour left, then the upload goes."""
    device.temp[:] = ["temp0000", "temp0001", "temp0002"]
    device.counter = 3
    lock = _lock(host, tmp_path)
    try:
        c = _client(host)
        c.run_prg(PRG)
        log = list(device.log)  # before the release drain adds its own
    finally:
        lock.release()
    first_post = log.index(("REST", "POST", "/v1/runners:run_prg"))
    deleted = [arg for kind, cmd, arg in log[:first_post] if cmd == "delete"]
    assert deleted == ["temp0000", "temp0001"]
    assert ("FTP", "delete", "temp0002") not in log


def test_a_reacquire_sweeps_what_arrived_between_holds(device, host, tmp_path):
    """The queue advanced and came back: whatever another lane left is swept
    before this process uploads again."""
    lock = _lock(host, tmp_path)
    c = _client(host)
    c.run_prg(PRG)
    lock.release()
    # Another process's lane, between our holds.
    for _ in range(3):
        device.attach()
    neighbour = list(device.temp)
    lock = _lock(host, tmp_path)
    try:
        mark = len(device.log)
        c.run_prg(PRG)
        after = device.log[mark:]
    finally:
        lock.release()
    post = after.index(("REST", "POST", "/v1/runners:run_prg"))
    deleted_before_post = {arg for kind, cmd, arg in after[:post] if cmd == "delete"}
    assert set(neighbour[:-1]) <= deleted_before_post


def test_a_sweep_that_succeeds_later_lifts_the_refusal(device, host, tmp_path):
    device.ftp_up = False
    lock = _lock(host, tmp_path)
    c = _client(host)
    with pytest.raises(Ultimate64TempHygieneError):
        c.run_prg(PRG)
    device.ftp_up = True
    lock.release()  # the release drain sweeps, and now succeeds
    lock = _lock(host, tmp_path)
    try:
        c.run_prg(PRG)
    finally:
        lock.release()
    assert device.posts() == ["/v1/runners:run_prg"]


# ------------------------------------------------------------ budget depth
def test_resident_attachments_stay_at_two(device, host, tmp_path):
    """Budget 1, keep 1: a sweep before every upload once one is pending."""
    lock = _lock(host, tmp_path)
    try:
        c = _client(host)
        for _ in range(8):
            c.run_prg(PRG)
            assert len(device.temp) <= 2, device.temp
    finally:
        lock.release()
    assert device.peak == 2
    assert len(device.posts()) == 8


def test_one_handover_sweep_per_hold_not_one_per_upload(device, host, tmp_path):
    """The handover sweep is once per hold: with a larger budget
    (``U64_TEMP_GC_BUDGET`` / ``temp_gc_budget=``) three uploads cost one FTP
    session, and the next hold pays one more."""
    c = _client(host, temp_gc_budget=4)
    for hold in (1, 2):
        lock = _lock(host, tmp_path)
        try:
            for _ in range(3):
                c.run_prg(PRG)
            assert device.ftp_sessions() == 2 * hold - 1
        finally:
            lock.release()  # the release drain is the other session per hold
    assert len(device.posts()) == 6


def test_the_keep_env_raises_the_sweep_keep(device, host, tmp_path, monkeypatch):
    """#513 re-verify, finding 3 (mutant N14): ``U64_TEMP_GC_KEEP`` still
    sets the floor of a client sweep's keep-count."""
    monkeypatch.setenv(gc_mod.KEEP_ENV, "3")
    device.temp[:] = [f"temp{i:04x}" for i in range(5)]
    device.counter = 5
    lock = _lock(host, tmp_path)
    try:
        _client(host).run_prg(PRG)
        log = list(device.log)
    finally:
        lock.release()
    first_post = log.index(("REST", "POST", "/v1/runners:run_prg"))
    deleted = [arg for kind, cmd, arg in log[:first_post] if cmd == "delete"]
    assert deleted == ["temp0000", "temp0001"]


def test_the_sweep_keeps_the_youngest_and_the_mounted_image(device, host, tmp_path):
    device.temp[:] = ["temp0000", "temp0001", "temp0002", "temp0003", "temp0004"]
    device.counter = 5
    device.mounted["a"] = "temp0001"
    lock = _lock(host, tmp_path)
    try:
        result = _client(host).gc_temp_folder()
    finally:
        lock.release()
    assert result.ok
    assert sorted(result.deleted) == ["temp0000", "temp0002", "temp0003"]
    assert result.mounted_excluded == ["temp0001"]
    assert result.kept == ["temp0004"]


def test_a_mounted_image_survives_the_handover_sweep(device, host, tmp_path):
    """Mounted via a raw upload, then another lane takes the device."""
    device.temp[:] = ["temp0000", "temp0001"]
    device.counter = 2
    device.mounted["b"] = "temp0000"
    lock = _lock(host, tmp_path)
    try:
        _client(host).run_prg(PRG)
    finally:
        lock.release()
    assert "temp0000" in device.temp
    assert ("FTP", "delete", "temp0000") not in device.log


def test_liveness_probe_fits_a_budget_of_one(device, host, tmp_path):
    """The probe's two POSTs are reserved whole after a sweep; the next
    upload sweeps them."""
    from c64_test_harness.backends import ultimate64_probe as probe_mod

    def _fake_probe(host_, *, request, **kwargs):
        request("POST", host_, 80, "/v1/machine:writemem", None, 2.0, body=b"x" * 128)
        request("POST", host_, 80, "/v1/machine:writemem", None, 2.0, body=b"x" * 128)
        return "ok"

    lock = _lock(host, tmp_path)
    try:
        c = _client(host)
        with patch.object(probe_mod, "liveness_probe", _fake_probe):
            assert c.liveness_probe() == "ok"
        assert len(device.temp) == 2
        c.run_prg(PRG)
        assert len(device.temp) <= 2
    finally:
        lock.release()


def test_the_free_liveness_probe_is_gated_at_handover(device, host, tmp_path):
    """The root-exported spelling reaches the same ledger and the same gate."""
    from c64_test_harness.backends import ultimate64_probe as probe_mod

    device.ftp_up = False
    lock = _lock(host, tmp_path)
    try:
        with pytest.raises(Ultimate64TempHygieneError):
            probe_mod._reserve_probe_attachments(
                host, 2, armed=True, operation="liveness_probe"
            )
    finally:
        lock.release()
    assert gc_mod.temp_ledger_for(host).pending == 0
    assert device.ftp_sessions() == 1


# ----------------------------------------------------------------- disarm
def test_required_zero_proceeds_with_a_warning(device, host, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv(gc_mod.REQUIRED_ENV, "0")
    device.ftp_up = False
    lock = _lock(host, tmp_path)
    try:
        _client(host).run_prg(PRG)
    finally:
        lock.release()
    assert device.posts() == ["/v1/runners:run_prg"]
    assert "U64_TEMP_GC_REQUIRED=0" in caplog.text


def test_temp_hygiene_false_touches_no_ftp(device, host, tmp_path):
    device.ftp_up = False
    lock = _lock(host, tmp_path)
    try:
        c = _client(host, temp_hygiene=False)
        c.run_prg(PRG)
        c.run_prg(PRG)
    finally:
        lock.release()
    assert device.posts() == ["/v1/runners:run_prg"] * 2
    assert device.ftp_sessions() == 0
    assert device.config_writes() == []


def test_a_forced_arm_on_a_post_safe_device_gets_no_handover_enable(
    device, host, tmp_path, monkeypatch
):
    """#513 review, finding 2: ``U64_AUTO_TEMP_GC=1`` arms any device, but the
    handover sweep and its FTP-enable are for leak-prone grades only."""
    monkeypatch.setenv(gc_mod.AUTO_GC_ENV, "1")
    device.info = dict(POST_SAFE)
    device.ftp_up = False
    device.ftp_enable_works = True
    lock = _lock(host, tmp_path)
    try:
        c = _client(host)
        assert c.temp_hygiene_armed
        c.run_prg(PRG)
    finally:
        lock.release()
    assert device.config_writes() == []
    assert device.posts() == ["/v1/runners:run_prg"]


def test_the_free_liveness_probe_on_a_forced_post_safe_device_is_not_gated(
    device, host, monkeypatch
):
    """#513 re-verify, finding 2 (mutant N8): the free probe grades the
    device itself; ``U64_AUTO_TEMP_GC=1`` on a post-safe device arms it but
    adds no lock refusal and no handover sweep."""
    from c64_test_harness.backends import ultimate64_probe as probe_mod

    monkeypatch.setenv(gc_mod.AUTO_GC_ENV, "1")
    device.info = dict(POST_SAFE)
    with patch.object(
        probe_mod, "probe_u64", return_value=MagicMock(reachable=True, error=None)
    ):
        probe_mod.liveness_probe(host)
    assert device.ftp_sessions() == 0
    assert device.config_writes() == []
    assert device.posts() == ["/v1/machine:writemem", "/v1/machine:writemem"]


def test_a_post_safe_device_with_ftp_off_gets_no_enable(device, host, tmp_path):
    """The owner's allowance is for leak-prone devices only: FTP off on a
    post-safe device is left alone, and uploads go straight out."""
    device.info = dict(POST_SAFE)
    device.ftp_up = False
    device.ftp_enable_works = True
    for _ in range(2):
        lock = _lock(host, tmp_path)
        try:
            _client(host).run_prg(PRG)
        finally:
            lock.release()
    assert device.config_writes() == []
    assert device.ftp_sessions() == 0
    assert device.posts() == ["/v1/runners:run_prg"] * 2


# -------------------------------------------------------------- post-safe
def test_a_post_safe_device_sees_no_new_traffic(device, host, tmp_path):
    """The U64E: lock handovers and uploads, and not one extra request."""
    device.info = dict(POST_SAFE)
    device.temp[:] = ["temp0000", "temp0001", "temp0002"]
    lock = _lock(host, tmp_path)
    c = _client(host)
    assert not c.temp_hygiene_armed
    c.run_prg(PRG)
    lock.release()
    for _ in range(3):
        lock = _lock(host, tmp_path)
        c.run_prg(PRG)
        c.write_mem(0xC000, b"x" * 200)
        lock.release()
    # One bodyless GET of Temp Auto Cleanup per device per process (#674),
    # before the first upload; nothing else beyond the uploads themselves.
    assert device.log == [
        ("REST", "GET", "/v1/info"),
        ("REST", "GET", AUTO_CLEANUP_PATH),
    ] + [
        ("REST", "POST", "/v1/runners:run_prg")
    ] + [
        ("REST", "POST", "/v1/runners:run_prg"),
        ("REST", "POST", "/v1/machine:writemem"),
    ] * 3


# ------------------------------------------------------------- the epoch
def test_the_acquire_epoch_counts_handovers_not_nested_joins(tmp_path):
    acquire_epoch = lock_mod.acquire_epoch
    h = f"dev-{uuid.uuid4().hex[:10]}"
    before = acquire_epoch(h)
    outer = DeviceLock(h, lock_dir=tmp_path, heartbeat_interval=None, allow_nested=True)
    assert outer.acquire(timeout=1.0)
    assert acquire_epoch(h) == before + 1
    inner = DeviceLock(h, lock_dir=tmp_path, heartbeat_interval=None, allow_nested=True)
    assert inner.acquire(timeout=1.0)
    assert acquire_epoch(h) == before + 1
    inner.release()
    outer.release()
    assert outer.acquire(timeout=1.0)
    assert acquire_epoch(h) == before + 2
    outer.release()


# ------------------------------------------------- #674: grade follows reality
# A post-safe grade protects only while the firmware's own cleanup runs.  Two
# ways to say "this device is leak-prone anyway": the setting reads off
# (missing and unreadable count as off), or the caller pins it.
def _off_device(device, state):
    device.info = dict(POST_SAFE)
    device.auto_cleanup = state


@pytest.mark.parametrize("state", ["Disabled", None, "raise", "absent"])
def test_cleanup_off_post_safe_device_refuses_an_unlocked_upload(device, host, state):
    _off_device(device, state)
    c = _client(host)
    with pytest.raises(Ultimate64TempHygieneError):
        c.run_prg(PRG)
    assert device.posts() == []
    assert c.temp_hygiene_armed


@pytest.mark.parametrize("state", ["Disabled", None, "raise", "absent"])
def test_cleanup_off_post_safe_device_gets_the_handover_sweep(
    device, host, tmp_path, state
):
    _off_device(device, state)
    device.temp[:] = ["temp0000", "temp0001", "temp0002"]
    lock = _lock(host, tmp_path)
    try:
        _client(host).run_prg(PRG)
    finally:
        lock.release()
    assert ("FTP", "nlst", "") in device.log
    assert device.log.index(("FTP", "nlst", "")) < device.log.index(
        ("REST", "POST", "/v1/runners:run_prg")
    )


def test_cleanup_off_post_safe_device_gets_the_ftp_enable(device, host, tmp_path):
    _off_device(device, "Disabled")
    device.ftp_up = False
    device.ftp_enable_works = True
    lock = _lock(host, tmp_path)
    try:
        _client(host).run_prg(PRG)
    finally:
        lock.release()
    assert device.ftp_enables() == ["/v1/configs/Network Settings/FTP File Service"]


def test_cleanup_is_read_once_per_device_and_warned_once(device, host, tmp_path, caplog):
    _off_device(device, "Disabled")
    lock = _lock(host, tmp_path)
    try:
        c = _client(host)
        with caplog.at_level("WARNING"):
            for _ in range(3):
                c.run_prg(PRG)
            _client(host).run_prg(PRG)
    finally:
        lock.release()
    reads = [e for e in device.log if e == ("REST", "GET", AUTO_CLEANUP_PATH)]
    assert len(reads) == 1
    assert sum("Temp Auto Cleanup" in r.getMessage() for r in caplog.records) == 1


def test_a_leak_prone_grade_never_reads_the_setting(device, host, tmp_path):
    device.auto_cleanup = "Disabled"
    lock = _lock(host, tmp_path)
    try:
        _client(host).run_prg(PRG)
    finally:
        lock.release()
    assert ("REST", "GET", AUTO_CLEANUP_PATH) not in device.log


def test_constructing_a_client_never_reads_the_setting(device, host):
    device.info = dict(POST_SAFE)
    c = _client(host)
    assert not c.temp_hygiene_armed
    assert ("REST", "GET", AUTO_CLEANUP_PATH) not in device.log


# ---- the pin
@pytest.mark.parametrize("how", ["ctor", "env"])
def test_pinned_post_safe_device_refuses_an_unlocked_upload(
    device, host, monkeypatch, how
):
    device.info = dict(POST_SAFE)
    if how == "env":
        monkeypatch.setenv(gc_mod.PIN_ENV, "1")
    c = _client(host, temp_hygiene_pin=(how == "ctor"))
    assert c.temp_hygiene_armed
    with pytest.raises(Ultimate64TempHygieneError):
        c.run_prg(PRG)
    assert device.posts() == []
    # The pin makes the setting irrelevant: it is not even read.
    assert ("REST", "GET", AUTO_CLEANUP_PATH) not in device.log


@pytest.mark.parametrize("how", ["ctor", "env"])
def test_pinned_post_safe_device_gets_sweep_and_ftp_enable(
    device, host, tmp_path, monkeypatch, how
):
    device.info = dict(POST_SAFE)
    device.ftp_up = False
    device.ftp_enable_works = True
    if how == "env":
        monkeypatch.setenv(gc_mod.PIN_ENV, "1")
    lock = _lock(host, tmp_path)
    try:
        _client(host, temp_hygiene_pin=(how == "ctor")).run_prg(PRG)
    finally:
        lock.release()
    assert device.ftp_enables() == ["/v1/configs/Network Settings/FTP File Service"]
    assert ("FTP", "nlst", "") in device.log


def test_the_pin_survives_the_capability_probe_and_a_regrade(device, host):
    """Probe says post-safe, then a regrade replaces the caps: still pinned."""
    from c64_test_harness.backends.u64_capabilities import DeviceCapabilities

    device.info = dict(POST_SAFE)
    c = _client(host, temp_hygiene_pin=True)
    assert c.cached_capabilities.runner_wedge_possible is False
    assert c._leak_prone_grade()
    c._capabilities = DeviceCapabilities.from_info(dict(POST_SAFE))
    assert c._leak_prone_grade()
    c._capabilities = None  # an unanswered grade, then the settle point
    c._settle_temp_grade()
    assert c._leak_prone_grade()
    assert c.temp_hygiene_armed


def test_the_pin_is_read_from_the_environment_at_call_time(device, host, monkeypatch):
    device.info = dict(POST_SAFE)
    c = _client(host)
    assert not c._leak_prone_grade()
    monkeypatch.setenv(gc_mod.PIN_ENV, "1")
    assert c._leak_prone_grade()
    monkeypatch.setenv(gc_mod.PIN_ENV, "0")
    assert not c._leak_prone_grade()


def test_the_pin_beats_auto_gc_off_and_contradicts_hygiene_false(
    device, host, monkeypatch
):
    device.info = dict(POST_SAFE)
    monkeypatch.setenv(gc_mod.AUTO_GC_ENV, "0")
    assert _client(host, temp_hygiene_pin=True).temp_hygiene_armed
    with pytest.raises(ValueError):
        _client(host, temp_hygiene_pin=True, temp_hygiene=False)


def test_the_transport_and_manager_carry_the_pin_to_the_client(device):
    from c64_test_harness.backends.ultimate64 import Ultimate64Transport

    device.info = dict(POST_SAFE)
    assert Ultimate64Transport("pin-host", temp_hygiene_pin=True).client._temp_hygiene_pin
    assert not Ultimate64Transport("pin-host").client._temp_hygiene_pin


def test_the_free_probe_grades_with_the_read_setting_and_the_pin(host, monkeypatch):
    """liveness_probe has no client: it follows the ledger's read and the env pin."""
    from c64_test_harness.backends import ultimate64_probe as probe_mod

    grade, armed = (
        probe_mod._probe_hygiene_armed_by_grade,
        probe_mod._probe_hygiene_armed,
    )
    assert not grade("3.15", host) and not armed("3.15", host)
    gc_mod.temp_ledger_for(host).auto_cleanup = "disabled"
    assert grade("3.15", host) and armed("3.15", host)
    gc_mod._reset_temp_ledgers()
    assert not grade("3.15", host)
    monkeypatch.setenv(gc_mod.PIN_ENV, "1")
    assert grade("3.15", host) and armed("3.15", host)


def test_the_unified_manager_hands_the_pin_to_the_device_pool():
    from c64_test_harness.backends.unified_manager import UnifiedManager

    pinned = UnifiedManager._build_u64_manager("10.0.0.9", None, temp_hygiene_pin=True)
    plain = UnifiedManager._build_u64_manager("10.0.0.9", None)
    inner = lambda m: getattr(m, "_inner", m)  # noqa: E731 - locked wrapper or bare pool
    assert inner(pinned)._temp_hygiene_pin is True
    assert inner(plain)._temp_hygiene_pin is False


# ------------------------------------------------- #674 review r1, finding 1
def test_the_sweep_reaches_the_post_safe_upload_directory(device, host, tmp_path):
    """Positive control: the firmware's uploads sit in /Temp/cache/upload."""
    _off_device(device, "Disabled")
    device.cache_layout = True
    device.upload[:] = ["temp0000", "temp0001", "temp0002"]
    device.counter = 3
    lock = _lock(host, tmp_path)
    try:
        _client(host).run_prg(PRG)
    finally:
        lock.release()
    # The handover sweep (keep 1) ran before the POST; the upload made by the
    # POST itself is the one left beside the youngest kept.
    first_post = device.log.index(("REST", "POST", "/v1/runners:run_prg"))
    deleted_before = [
        e for e in device.log[:first_post] if e[:2] == ("FTP", "delete")
    ]
    assert [e[2] for e in deleted_before] == [
        "/Temp/cache/upload/temp0000", "/Temp/cache/upload/temp0001",
    ]
    assert "temp0000" not in device.upload and "temp0001" not in device.upload


# ------------------------------------------------- #674 review r1, finding 2
def _write_paths(device, method):
    return [p for k, m, p in device.log if k == "REST" and m == method
            and p == "/v1/machine:writemem"]


@pytest.mark.parametrize("how", ["plain", "pinned", "cleanup_off"])
def test_the_transport_chunks_onto_put_when_hygiene_treats_the_device_as_leaky(
    device, host, tmp_path, how
):
    from c64_test_harness.backends.ultimate64 import Ultimate64Transport

    device.info = dict(POST_SAFE)
    device.auto_cleanup = "Disabled" if how == "cleanup_off" else "Enabled"
    lock = _lock(host, tmp_path)
    try:
        client = _client(host, temp_hygiene_pin=(how == "pinned"))
        transport = Ultimate64Transport(host, client=client)
        if how == "cleanup_off":
            client.run_prg(PRG)  # the first attachment request reads the setting
        n_post_before = len(_write_paths(device, "POST"))
        transport.write_memory(0x2000, bytes(200))
    finally:
        lock.release()
    posts = len(_write_paths(device, "POST")) - n_post_before
    if how == "plain":
        assert posts == 1  # positive control: POST is the post-safe wire form
    else:
        assert posts == 0
        assert len(_write_paths(device, "PUT")) >= 2


# ------------------------------------------------- #674 review r1, finding 3
@pytest.mark.parametrize("pin", [True, None])
def test_unified_manager_pin_reaches_the_acquired_transports_client(
    host, monkeypatch, pin
):
    """The documented entry point, end to end: UnifiedManager(...) -> pool
    -> acquired transport -> the client's pin."""
    from types import SimpleNamespace

    from c64_test_harness.backends import ultimate64_manager as mgr_mod
    from c64_test_harness.backends.unified_manager import UnifiedManager

    monkeypatch.setattr(
        mgr_mod, "probe_u64", lambda *a, **k: SimpleNamespace(reachable=True, error=None)
    )
    um = UnifiedManager(backend="u64", u64_hosts=host, u64_temp_hygiene_pin=pin)
    pool = getattr(um._manager, "_inner", um._manager)
    inst = pool.acquire()
    try:
        assert inst.transport.client._temp_hygiene_pinned() is bool(pin)
    finally:
        pool.release(inst)


# ------------------------------------------------- #674 review r1, finding 4
@pytest.mark.parametrize("state", ["Disabled", None, "raise", "absent", "On", "exc"])
def test_the_free_liveness_probe_reads_the_setting_and_is_refused_unlocked(
    device, host, monkeypatch, state
):
    from types import SimpleNamespace

    from c64_test_harness.backends import ultimate64_probe as probe_mod

    monkeypatch.setattr(
        probe_mod, "probe_u64", lambda *a, **k: SimpleNamespace(reachable=True, error=None)
    )
    _off_device(device, state)
    with pytest.raises(Ultimate64TempHygieneError):
        probe_mod.liveness_probe(host)
    assert device.posts() == []
    assert ("REST", "GET", AUTO_CLEANUP_PATH) in device.log


def test_the_free_liveness_probe_on_a_protected_device_is_not_refused(
    device, host, monkeypatch
):
    from types import SimpleNamespace

    from c64_test_harness.backends import ultimate64_probe as probe_mod

    monkeypatch.setattr(
        probe_mod, "probe_u64", lambda *a, **k: SimpleNamespace(reachable=True, error=None)
    )
    _off_device(device, "Enabled")
    probe_mod.liveness_probe(host)  # positive control: setting on, no refusal
    assert len(device.posts()) == 2


# --------------------------------------- #674 review r1, findings 5 and 6
def test_the_environment_pin_beats_an_explicit_hygiene_false_and_says_so(
    device, host, monkeypatch
):
    device.info = dict(POST_SAFE)
    monkeypatch.setenv(gc_mod.PIN_ENV, "1")
    c = _client(host, temp_hygiene=False)
    assert c.temp_hygiene_armed
    with pytest.raises(Ultimate64TempHygieneError) as ei:
        c.run_prg(PRG)
    assert "U64_TEMP_HYGIENE_PIN" in str(ei.value)
    assert "leaks a /Temp attachment" not in str(ei.value)
    assert device.posts() == []


def test_a_cleanup_off_refusal_names_the_setting(device, host):
    _off_device(device, "Disabled")
    with pytest.raises(Ultimate64TempHygieneError) as ei:
        _client(host).run_prg(PRG)
    assert "Temp Auto Cleanup" in str(ei.value)


@pytest.mark.parametrize("value", ["On", "", 1])
def test_an_unexpected_setting_value_is_not_protection(device, host, value):
    _off_device(device, value)
    c = _client(host)
    with pytest.raises(Ultimate64TempHygieneError):
        c.run_prg(PRG)
    assert gc_mod.temp_ledger_for(c._device_key).auto_cleanup == "unreadable"


# ------------------------------------------------- #674 review r2, finding D1
def _upload_layout(device):
    device.info = dict(POST_SAFE)
    device.cache_layout = True
    device.upload[:] = ["temp0001", "temp0002", "temp0003"]
    device.counter = 4


def test_a_missing_upload_directory_is_an_empty_listing_not_a_failure(device, host):
    """Only a 550 on the CWD means the directory is absent (positive control)."""
    device.temp[:] = ["temp0000", "temp0001", "temp0002"]
    result = gc_mod.gc_temp_folder(host, keep=1)
    assert result.ok
    assert result.deleted == ["temp0000", "temp0001"]


@pytest.mark.parametrize(
    "where, error",
    [
        ("cwd", TimeoutError("timed out")),
        ("cwd", ftplib.error_temp("421 service not available")),
        ("nlst", ftplib.error_temp("451 cannot open directory")),
    ],
)
def test_a_failed_upload_directory_listing_fails_the_pass(device, host, where, error):
    _upload_layout(device)
    setattr(device, f"upload_{where}_error", error)
    result = gc_mod.gc_temp_folder(host, keep=1)
    assert not result.ok
    assert result.error
    assert device.upload == ["temp0001", "temp0002", "temp0003"]


def test_a_failed_upload_listing_blocks_the_next_upload(device, host, tmp_path):
    _off_device(device, "Disabled")
    _upload_layout(device)
    device.upload_nlst_error = ftplib.error_temp("451 cannot open directory")
    lock = _lock(host, tmp_path)
    try:
        c = _client(host)
        with pytest.raises(Ultimate64TempHygieneError):
            c.run_prg(PRG)
    finally:
        lock.release()
    assert device.posts() == []


def test_the_sweep_returns_to_temp_so_both_layouts_are_collected(device, host):
    """Top-level and upload-directory names in one pass: the relative deletes
    of the first must run in /Temp, not in the upload directory."""
    _upload_layout(device)
    device.temp[:] = ["temp0000"]
    result = gc_mod.gc_temp_folder(host, keep=1)
    assert result.ok
    assert sorted(result.deleted) == [
        "/Temp/cache/upload/temp0001", "/Temp/cache/upload/temp0002", "temp0000",
    ]
    assert device.temp == [] and device.upload == ["temp0003"]


# ------------------------------------------------- #674 review r2, finding D3
def test_refusal_messages_name_the_real_cause(device, host, monkeypatch):
    """The blocked-sweep refusal of the client and of the free probe must not
    claim a firmware leak when the cause is a pin or the setting."""
    from types import SimpleNamespace

    from c64_test_harness.backends import ultimate64_probe as probe_mod

    monkeypatch.setattr(
        probe_mod, "probe_u64", lambda *a, **k: SimpleNamespace(reachable=True, error=None)
    )
    _off_device(device, "Disabled")
    c = _client(host)
    c._temp_hygiene_blocked = "FTP down"
    gc_mod.temp_ledger_for(c._device_key).auto_cleanup = "disabled"
    with pytest.raises(Ultimate64TempHygieneError) as ei:
        c._refuse_or_warn("run_prg")
    assert "Temp Auto Cleanup" in str(ei.value)
    assert "leaks a /Temp attachment" not in str(ei.value)

    with pytest.raises(Ultimate64TempHygieneError) as ei:
        probe_mod.liveness_probe(host)  # unlocked
    assert "Temp Auto Cleanup" in str(ei.value)
    assert "leaks a /Temp attachment" not in str(ei.value)

    monkeypatch.setenv(gc_mod.PIN_ENV, "1")
    with pytest.raises(Ultimate64TempHygieneError) as ei:
        probe_mod.liveness_probe(host)
    assert "pinned as leak-prone" in str(ei.value)
    assert "only deliberate disarm" not in str(ei.value)
    with pytest.raises(Ultimate64TempHygieneError) as ei:
        c._refuse_or_warn("run_prg")
    assert "pinned as leak-prone" in str(ei.value)
