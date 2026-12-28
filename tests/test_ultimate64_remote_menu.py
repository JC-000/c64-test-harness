"""The Telnet Remote Menu driver (issue #543), offline.

Functional: the VT100 model is checked against the bytes two devices sent
on 2026-11-09 and the screens the 1541ultimate lane's own renderer drew
from them; the driver is run against ``tests/remote_menu_fake.py``, a
telnet server that models the firmware's UI on 127.0.0.1.

Safety: every call refuses without the device's ``DeviceLock`` before
connecting; a state-changing ENTER is sent exactly once and verified on a
fresh connection, never resent; a dry run sends no committing key; Run
Update needs an explicit confirmation; only allow-listed keys reach the
wire. No test here talks to a device.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from c64_test_harness.backends.device_lock import DeviceLock
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Error,
    Ultimate64UnsafeOperationError,
)
from c64_test_harness.backends import ultimate64_remote_menu as rm
from c64_test_harness.backends.ultimate64_remote_menu import (
    RemoteMenuConnectError,
    RemoteMenuLockError,
    RemoteMenuNavigationError,
    RemoteMenuNotFoundError,
    RemoteMenuTiming,
    RemoteMenuUnexpectedScreenError,
    RemoteMenuVerifyError,
    TelnetScreen,
    Ultimate64RemoteMenu,
    Ultimate64RemoteMenuError,
    UpdateImageRejectedError,
    parse_wifi_row,
    read_view,
)

from lock_shell_fake import FORGED_IDS, FORGED_KW, fake_lock_shell, forge
import remote_menu_fake
from remote_menu_fake import Entry, FakeUltimate

FIXTURES = Path(__file__).parent / "fixtures" / "remote_menu"

FAST = RemoteMenuTiming(
    connect_timeout=2.0,
    first_byte_timeout=0.5,
    idle_gap=0.03,
    max_drain=5.0,
    poll_interval=0.05,
    first_probe_delay=0.05,
)

#: Every key name the fake may ever see from the driver. Nothing that
#: deletes (ESC[2~ is KEY_INSERT = delete selected), no LF (0x0A is
#: KEY_CTRL_J = swap joysticks). F1/F5 only open the task menu
#: (test_no_other_call_sends_an_f_key).
ALLOWED_KEYS = {"UP", "DOWN", "RIGHT", "LEFT", "PAGEUP", "PAGEDOWN", "ENTER", "o", "F1", "F5"}


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def _rx_chunks(fixture: dict) -> list[bytes]:
    return [bytes.fromhex(e["hex"]) for e in fixture["events"] if e["dir"] == "RX"]


# ---------------------------------------------------------------------------
# The screen model, against real device bytes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "c64u_2026-11-09_flash_select.json",
    "u64e_2026-11-09_flash_select.json",
])
def test_replay_matches_the_lanes_rendering(name):
    """Feeding the recorded RX stream reproduces every screen the lane printed.

    The lane's recorder (a bench transcript tool) dumps "screen
    after RX" from inside ``recv``, before its backend feeds that chunk, so
    such a screen shows every chunk but the one it is logged with. "screen
    after connect" is dumped after the connect drain and includes them all.
    """
    fx = _load(name)
    chunks = _rx_chunks(fx)
    assert fx["checkpoints"], "fixture has no screens to compare"
    for cp in fx["checkpoints"]:
        fed = cp["rx_chunks"] - (1 if cp["after"] == "RX" else 0)
        scr = TelnetScreen()
        for chunk in chunks[:fed]:
            scr.feed(chunk)
        ours = [r.rstrip() for r in scr.rows()]
        theirs = [r.rstrip() for r in cp["rows"]]
        assert ours == theirs, f"{name} @ {cp['t']} ({cp['after']})"


def test_screen_is_sixty_by_twenty_four_on_both_products():
    for name in ("c64u_2026-11-09_flash_select.json", "u64e_2026-11-09_flash_select.json"):
        chunks = _rx_chunks(_load(name))
        scr = TelnetScreen()
        for c in chunks[:3]:
            scr.feed(c)
        rows = scr.rows()
        assert len(rows) == 24 and all(len(r) == 60 for r in rows)
        assert rows[1] == "-" * 60  # the header rule spans exactly 60 columns


def test_negotiation_is_never_drawn_even_split_across_reads():
    first = _rx_chunks(_load("c64u_2026-11-09_flash_select.json"))[0]
    assert first[:6] == b"\xff\xfe\x22\xff\xfb\x01"
    whole = TelnetScreen()
    whole.feed(first)
    split = TelnetScreen()
    for part in (first[:1], first[1:4], first[4:]):
        split.feed(part)
    assert whole.rows() == split.rows()
    assert "\xff" not in "".join(split.rows())


def test_c64u_context_menu_is_parsed_from_the_recorded_bytes():
    fx = _load("c64u_2026-11-09_flash_select.json")
    chunks = _rx_chunks(fx)
    # Everything up to and including the RX that drew the menu (10:13:53.827).
    idx = [e["t"] for e in fx["events"] if e["dir"] == "RX"].index("10:13:53.827")
    scr = TelnetScreen()
    for c in chunks[: idx + 1]:
        scr.feed(c)
    view = read_view(scr)
    assert view.path == "/SD/"
    assert view.menu is not None
    assert view.menu.labels == ("Run Update", "Copy to...", "Move to...", "Rename", "Delete")
    assert view.menu.highlighted == 0
    assert view.popup is None


def test_u64e_listing_selection_is_read_from_colour():
    fx = _load("u64e_2026-11-09_flash_select.json")
    chunks = _rx_chunks(fx)
    idx = [e["t"] for e in fx["events"] if e["dir"] == "RX"].index("10:00:43.556")
    scr = TelnetScreen()
    for c in chunks[:idx]:   # before the menu opened
        scr.feed(c)
    view = read_view(scr)
    assert view.path == "/USB1/"
    assert view.menu is None
    assert view.selected is not None and view.selected.name == "vf_ue.u64"
    assert view.selected.kind == "U64"


def test_a_menu_whose_last_label_is_a_button_word_is_still_a_menu():
    """A popup has a blank row above its buttons (UIPopup::init); a menu
    box does not, whatever its last label says."""
    import remote_menu_fake as rmf
    cells = rmf._blank_screen()
    rmf._put(cells, 23, 0, "/", rmf.SGR_PATH)
    rmf._put(cells, 2, 0, "Temp    RAM Disk", rmf.SGR_SEL)
    rmf._put(cells, 8, 20, "lqqqqqqk", glyph=True)
    for r, label in ((9, "Flush "), (10, "Reset "), (11, "Cancel")):
        rmf._put(cells, r, 20, "x", glyph=True)
        rmf._put(cells, r, 21, label)
        rmf._put(cells, r, 27, "x", glyph=True)
    rmf._put(cells, 12, 20, "mqqqqqqj", glyph=True)
    scr = TelnetScreen()
    for r in range(24):
        scr.feed(rmf.render_row(r, cells[r]))
    view = read_view(scr)
    assert view.popup is None
    assert view.menu is not None and view.menu.labels == ("Flush", "Reset", "Cancel")


@pytest.mark.parametrize("row,state,ident,ip,mac", [
    ("WiFi    ESP32 WiFi Bridge V0.903 bench             Disabled", "disabled",
     "ESP32 WiFi Bridge V0.903 bench", None, None),
    ("WiFi                                               Disabled", "disabled", None, None, None),
    ("WiFi    IP: 192.0.2.158                            Link Up", "link-up", None, "192.0.2.158", None),
    ("WiFi    MAC 02:C6:40:00:00:01                      Link Down", "link-down", None, None,
     "02:C6:40:00:00:01"),
    ("WiFi    ESP32 WiFi Bridge V0.903 bench             Scanning", "scanning", None, None, None),
    ("WiFi    Programming ESP32                          Busy", "busy", None, None, None),
    ("WiFi    ESP32                                      Firmware?", "firmware?", None, None, None),
    ("WiFi                                               No Module", "no-module", None, None, None),
])
def test_wifi_row_states(row, state, ident, ip, mac):
    st = parse_wifi_row(row)
    assert (st.state, st.ident, st.ip, st.mac) == (state, ident, ip, mac)


def test_wifi_row_rejects_other_rows_and_unknown_words():
    assert parse_wifi_row("Net0    IP: 192.0.2.26                             Link Up") is None
    with pytest.raises(RemoteMenuUnexpectedScreenError):
        parse_wifi_row("WiFi                                               Exploded")


def test_errors_are_ultimate64_errors():
    for cls in (Ultimate64RemoteMenuError, RemoteMenuLockError, RemoteMenuConnectError,
                RemoteMenuNotFoundError, RemoteMenuUnexpectedScreenError,
                RemoteMenuVerifyError, UpdateImageRejectedError):
        assert issubclass(cls, Ultimate64Error)


# ---------------------------------------------------------------------------
# The driver, against the fake server
# ---------------------------------------------------------------------------

@pytest.fixture
def lock_dir(tmp_path):
    return tmp_path / "locks"


@pytest.fixture
def held(lock_dir):
    lock = DeviceLock("127.0.0.1", lock_dir=lock_dir, heartbeat_interval=None)
    assert lock.acquire(timeout=5)
    yield lock
    lock.release()


@pytest.fixture
def make():
    fakes = []

    def _make(**kw):
        fake = FakeUltimate(**kw)
        host, port = fake.start()
        fakes.append(fake)
        menu = Ultimate64RemoteMenu(host, port=port, timing=FAST, connector=fake.connector)
        return fake, menu

    yield _make
    for f in fakes:
        for s in f.sessions:
            assert set(s.keys) <= ALLOWED_KEYS, f"disallowed key sent: {s.keys}"
            assert b"\n" not in bytes(s.raw)
        f.stop()


# -- the lock gate -----------------------------------------------------------

@pytest.mark.parametrize("call", [
    lambda m: m.wifi_status(),
    lambda m: m.set_wifi_enabled(False),
    lambda m: m.set_wifi_enabled(True, dry_run=True),
    lambda m: m.context_actions("/USB1/vf_ue.u64"),
    lambda m: m.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True),
    lambda m: m.run_update("/USB1/vf_ue.u64", dry_run=True),
    lambda m: m.read_screen(),
    lambda m: m.run_task("Printer", "Turn Off"),
    lambda m: m.run_task("Printer", "Flush/Eject", dry_run=True),
    lambda m: m.task_items("Printer"),
    lambda m: m.task_categories(),
])
def test_every_call_refuses_without_the_lock_before_connecting(make, call):
    fake, menu = make()
    with pytest.raises(RemoteMenuLockError, match="DeviceLock"):
        call(menu)
    assert fake.connect_attempts == 0
    assert fake.sessions == []


def test_a_lock_on_another_device_does_not_count(make, lock_dir):
    fake, menu = make()
    other = DeviceLock("10.99.99.99", lock_dir=lock_dir, heartbeat_interval=None)
    assert other.acquire(timeout=5)
    try:
        with pytest.raises(RemoteMenuLockError):
            menu.wifi_status()
    finally:
        other.release()
    assert fake.connect_attempts == 0


# -- reading -------------------------------------------------------------------

def test_wifi_status_returns_the_ident_when_disabled(make, held):
    fake, menu = make(wifi={"state": "disabled", "ident": "ESP32 WiFi Bridge V1.494"})
    st = menu.wifi_status()
    assert st.state == "disabled"
    assert st.ident == "ESP32 WiFi Bridge V1.494"
    assert fake.all_commits() == []
    assert all(s.keys == [] for s in fake.sessions)  # the root row is read without a key


def test_read_screen_sends_not_one_byte(make, held):
    """No negotiation reply either: on the u64ii target ``char`` is unsigned, so
    SocketStream::get_char never recognises IAC and ``IAC DO ECHO`` would arrive
    as three keys, the last ``$01`` = KEY_CTRL_A, select all."""
    fake, menu = make()
    rows = menu.read_screen()
    assert rows[23].startswith("/ ")
    time.sleep(0.2)  # let the fake read anything still in flight
    assert bytes(fake.sessions[0].raw) == b""


def test_context_actions_reads_the_menu_and_commits_nothing(make, held):
    fake, menu = make()
    labels = menu.context_actions("/USB1/vf_ue.u64")
    assert labels == ("Run Update", "Copy to...", "Move to...", "Rename", "Delete")
    assert fake.all_commits() == []


def test_navigation_enters_subdirectories(make, held):
    fake, menu = make()
    assert menu.context_actions("/USB1/firmware/cu_vf.ue2")[0] == "Run Update"
    assert fake.all_commits() == []


def test_missing_entry_is_not_found_and_commits_nothing(make, held):
    fake, menu = make()
    with pytest.raises(RemoteMenuNotFoundError, match="nope.u64"):
        menu.context_actions("/USB1/nope.u64")
    with pytest.raises(RemoteMenuNotFoundError, match="SD"):
        menu.context_actions("/SD/x.ue2")
    assert fake.all_commits() == []


def test_long_listing_is_paged(make, held):
    names = [f"file{i:03d}.prg" for i in range(70)]
    tree = {"/USB1/": [Entry(n, "PRG", "1K") for n in names] + [Entry("zz_last.u64", "U64", "5K")]}
    fake, menu = make(tree=tree)
    assert menu.context_actions("/USB1/zz_last.u64")[0] == "Run Update"
    keys = fake.sessions[-1].keys
    assert "PAGEDOWN" in keys
    assert keys.count("DOWN") < 40


def test_a_name_wider_than_the_name_field_is_refused_before_connecting(make, held):
    fake, menu = make()
    with pytest.raises(RemoteMenuNotFoundError, match="49"):
        menu.context_actions("/USB1/" + "x" * 49 + ".u64")
    assert fake.connect_attempts == 0


# -- modal screens on a fresh session --------------------------------------------

def test_sid_changed_message_is_dismissed_once_and_reported(make, held):
    fake, menu = make(messages=["SID changed. Please review settings"])
    st = menu.wifi_status()
    assert st.state == "link-up"
    assert fake.sessions[0].keys == ["o"]
    assert menu.dismissed_messages == ["SID changed. Please review settings"]


def test_an_unknown_message_stops_without_a_key(make, held):
    fake, menu = make(messages=["Recovery server not stored."])
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="Recovery server not stored"):
        menu.wifi_status()
    assert fake.sessions[0].keys == []


def test_password_prompt_is_refused(make, held):
    fake, menu = make(password="secret")
    with pytest.raises(RemoteMenuConnectError, match="[Pp]assword"):
        menu.wifi_status()
    assert bytes(fake.sessions[0].raw) == b""


def test_session_cap_is_reported(make, held):
    fake, menu = make(refuse_sessions=True)
    with pytest.raises(RemoteMenuConnectError, match="Too many connections"):
        menu.wifi_status()


# -- WiFi Disable / Enable -------------------------------------------------------

def test_disable_sends_one_enter_and_verifies_on_a_fresh_connection(make, held):
    fake, menu = make()
    res = menu.set_wifi_enabled(False)
    assert fake.all_commits() == [("Disable", "/")]
    assert res.enter_sent and not res.dry_run and res.changed
    assert res.before.state == "link-up"
    assert res.after.state == "disabled"
    assert res.after.ident == "ESP32 WiFi Bridge V0.903 bench"
    commit_session = next(s for s in fake.sessions if s.commits)
    # Nothing was sent on the committing session after its ENTER ...
    assert commit_session.keys[-1] == "ENTER"
    # ... and the verdict came from a later connection.
    assert len(fake.sessions) > commit_session.index + 1


def test_disable_succeeds_when_the_mirror_does_not_redraw(make, held):
    fake, menu = make(redraw_after_commit=False)
    res = menu.set_wifi_enabled(False)
    assert res.after.state == "disabled"
    assert fake.all_commits() == [("Disable", "/")]


def test_a_lost_enter_is_reported_not_resent(make, held):
    fake, menu = make(commit_takes_effect=False, redraw_after_commit=False)
    with pytest.raises(RemoteMenuVerifyError) as exc:
        menu.set_wifi_enabled(False, verify_timeout=0.5)
    assert exc.value.enter_sent is True
    assert fake.all_commits() == [("Disable", "/")]
    assert sum(s.keys.count("ENTER") for s in fake.sessions) == 2  # open menu + the one commit


def test_enable_waits_through_the_transitional_states(make, held):
    fake, menu = make(wifi={"state": "disabled", "ident": "ESP32 WiFi Bridge V0.903 bench"})
    res = menu.set_wifi_enabled(True)
    assert fake.all_commits() == [("Enable", "/")]
    assert res.before.ident == "ESP32 WiFi Bridge V0.903 bench"
    assert res.after.state in ("link-down", "link-up")


def test_already_in_the_target_state_opens_no_menu(make, held):
    fake, menu = make(wifi={"state": "disabled", "ident": "x"})
    res = menu.set_wifi_enabled(False)
    assert not res.enter_sent and not res.changed
    assert fake.all_commits() == []
    assert all("ENTER" not in s.keys for s in fake.sessions)


def test_transient_state_is_refused_without_a_key(make, held):
    fake, menu = make(wifi={"state": "scanning", "ident": "ESP32"})
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="scanning"):
        menu.set_wifi_enabled(False)
    assert all(s.keys == [] for s in fake.sessions)


def test_dry_run_opens_the_menu_but_commits_nothing(make, held):
    fake, menu = make()
    res = menu.set_wifi_enabled(False, dry_run=True)
    assert res.dry_run and not res.enter_sent
    assert res.menu == ("Forget APs", "Disconnect", "Disable")
    assert fake.all_commits() == []
    assert fake.wifi["state"] == "link-up"


def test_disabling_the_interface_we_are_connected_through_is_refused(make, held):
    fake, menu = make(wifi={"state": "link-up", "ip": "127.0.0.1"})
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="connected through"):
        menu.set_wifi_enabled(False)
    assert fake.all_commits() == []


# -- Run Update ------------------------------------------------------------------

def test_run_update_needs_explicit_confirmation(make, held):
    fake, menu = make()
    with pytest.raises(Ultimate64UnsafeOperationError, match="confirm_device_powers_off"):
        menu.run_update("/USB1/vf_ue.u64")
    assert fake.connect_attempts == 0


def test_run_update_dry_run_commits_nothing(make, held):
    fake, menu = make()
    res = menu.run_update("/USB1/vf_ue.u64", dry_run=True)
    assert res.dry_run and not res.enter_sent and not res.started
    assert res.menu[0] == "Run Update"
    assert fake.all_commits() == []
    assert not fake.app_stopped


def test_run_update_sends_one_enter_and_confirms_the_application_stopped(make, held):
    fake, menu = make()
    res = menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=3.0)
    assert fake.all_commits() == [("Run Update", "/USB1/")]
    assert res.enter_sent and res.started
    assert any("no answer" in e for e in res.evidence)
    assert res.prompts_visible is False


def test_run_update_through_a_slow_load_does_not_resend(make, held):
    """A silent stretch after the ENTER while new sessions still show the
    browser (a slow load in this fake). On the C64U on 2026-11-09 the kit
    pressed ENTER again after 7 s of silence; whether its first ENTER had been
    lost is not established. The driver never resends either way."""
    fake, menu = make(update_load_s=0.6)   # longer than FAST.first_byte_timeout
    res = menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=5.0)
    assert res.started
    assert fake.all_commits() == [("Run Update", "/USB1/")]
    assert len(fake.sessions) >= 2  # a fresh session answered during the load
    time.sleep(0.3)  # let the fake read anything still in flight
    committing = fake.sessions[0]
    # One CR opened the menu and one ran the action; nothing more went on the
    # wire, including while the application was busy loading the image.
    assert bytes(committing.raw).count(b"\r") == 2


def test_run_update_that_does_not_start_is_reported_not_resent(make, held):
    fake, menu = make(update="ignore")
    with pytest.raises(RemoteMenuVerifyError) as exc:
        menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=0.6)
    assert exc.value.enter_sent is True
    assert fake.all_commits() == [("Run Update", "/USB1/")]


def test_one_unanswered_connect_is_not_taken_as_started(make, held):
    """A single blip is not the application stopping: two in a row are needed."""
    fake, menu = make(update="ignore")
    calls = {"n": 0}

    def flaky(address, timeout=None):
        calls["n"] += 1
        if calls["n"] == 2:  # the first probe after the ENTER (call 1 opened the session)
            raise TimeoutError("blip")
        return fake.connector(address, timeout)

    menu._connector = flaky
    with pytest.raises(RemoteMenuVerifyError):
        menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=PROBE_BUDGET)
    assert calls["n"] >= 3
    assert fake.all_commits() == [("Run Update", "/USB1/")]


CFW_TREE = {"/USB1/": [Entry("other.cfw", "CFW", "9000K"), Entry("vf_ue.u64", "U64", "5503K")]}


def test_cfw_refusal_popup_is_reported_and_left_alone(make, held):
    """Only a .cfw image is checked by the application (FileTypeUpdate::load_format_1)."""
    fake, menu = make(tree=CFW_TREE, update="reject:Update for Wrong Product")
    with pytest.raises(UpdateImageRejectedError, match="Update for Wrong Product") as exc:
        menu.run_update("/USB1/other.cfw", confirm_device_powers_off=True, verify_timeout=2.0)
    assert exc.value.enter_sent is True
    assert fake.all_commits() == [("Run Update", "/USB1/")]
    assert "o" not in fake.sessions[0].keys


def test_file_open_error_popup_stops_the_call(make, held):
    """A .u64/.ue2 is not validated; the one popup it can get is a file error."""
    fake, menu = make(update="reject:No file")
    with pytest.raises(UpdateImageRejectedError, match="No file") as exc:
        menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=2.0)
    assert exc.value.enter_sent is True
    assert fake.all_commits() == [("Run Update", "/USB1/")]


def test_run_update_on_a_file_without_the_action_commits_nothing(make, held):
    fake, menu = make()
    with pytest.raises(RemoteMenuNotFoundError, match="Run Update"):
        menu.run_update("/USB1/wraptor.d64", confirm_device_powers_off=True)
    assert fake.all_commits() == []


# -- the official C64U 1.1.0 layout (source-read, COMMODORE build) -----------------

def test_framed_layout_reads_and_navigates(make, held):
    fake, menu = make(
        framed=True,
        title="*** C64 Ultimate 1.1.0 *** Remote ***",
        root=[("SD", "SD Card", "Ready"), ("Flash", "Flash Disk", "Ready"),
              ("Temp", "RAM Disk", "Ready"), ("WiFi", "", "")],
        tree={"/SD/": [Entry("cu_vf.ue2", "UE2", "8830K")]},
        wifi={"state": "disabled", "ident": "ESP32 WiFi Bridge V1.11"},
    )
    st = menu.wifi_status()
    assert (st.state, st.ident) == ("disabled", "ESP32 WiFi Bridge V1.11")
    res = menu.run_update("/SD/cu_vf.ue2", dry_run=True)
    assert res.menu[0] == "Run Update"
    assert fake.all_commits() == []


def test_module_never_imports_a_rest_or_ftp_path():
    """Zero /Temp cost by construction: the driver has no REST or FTP call."""
    src = Path(rm.__file__).read_text()
    for forbidden in ("urllib", "http.client", "ftplib", "requests", "_request(", "Ultimate64Client("):
        assert forbidden not in src, forbidden


# ---------------------------------------------------------------------------
# Review round 1 (b261cc8 -> FIX-THEN-MERGE)
# ---------------------------------------------------------------------------

def _after_commit(fake, action):
    """Run *action* in a thread as soon as the fake records a commit."""
    import threading

    def run():
        end = time.monotonic() + 5
        while time.monotonic() < end and not fake.all_commits():
            time.sleep(0.005)
        action()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


#: Wall-clock verify time for tests that count probes: room for a slow fake.
PROBE_BUDGET = 3.0


def test_a_probe_after_the_lock_is_lost_refuses_without_connecting(make, held):
    fake, menu = make(update="ignore")
    t = _after_commit(fake, held.release)
    with pytest.raises(RemoteMenuLockError) as exc:
        menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=2.0)
    t.join()
    assert exc.value.enter_sent is True
    assert fake.connect_attempts == 1  # the committing session only
    assert held.acquire(timeout=5)  # the fixture releases it again


def test_a_refused_probe_is_not_taken_as_started(make, held):
    fake, menu = make(update="ignore")
    calls = {"n": 0}

    def refusing(address, timeout=None):
        calls["n"] += 1
        if calls["n"] > 1:
            raise ConnectionRefusedError(61, "Connection refused")
        return fake.connector(address, timeout)

    menu._connector = refusing
    with pytest.raises(RemoteMenuVerifyError, match="refused"):
        menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=PROBE_BUDGET)
    assert calls["n"] >= 3


def test_unanswered_answered_unanswered_is_not_started(make, held):
    fake, menu = make(update="ignore")
    calls = {"n": 0}

    def alternating(address, timeout=None):
        calls["n"] += 1
        if calls["n"] in (2, 4):  # probes 1 and 3 get no answer, probe 2 answers
            raise TimeoutError("blip")
        if calls["n"] > 4:
            raise ConnectionRefusedError(61, "Connection refused")
        return fake.connector(address, timeout)

    menu._connector = alternating
    with pytest.raises(RemoteMenuVerifyError):
        menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=PROBE_BUDGET)
    assert calls["n"] >= 5


def test_the_first_probe_waits_the_named_delay(make, held, monkeypatch):
    fake, menu = make(update="ignore")
    sent_at = []        # the driver's ENTER: the fake may handle it much later
    real = rm._Once.enter

    def timed(self, *args):
        sent_at.append(time.monotonic())
        real(self, *args)

    monkeypatch.setattr(rm._Once, "enter", timed)
    menu.timing = RemoteMenuTiming(connect_timeout=2.0, first_byte_timeout=0.5, idle_gap=0.03,
                                   max_drain=5.0, poll_interval=0.05, first_probe_delay=0.5)
    with pytest.raises(RemoteMenuVerifyError):
        menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=PROBE_BUDGET)
    probe_at = fake.sessions[1].connected_at
    assert probe_at - sent_at[0] >= 0.45


def test_a_probe_records_the_popup_it_consumed(make, held):
    """Every new session can take one queued device message; a probe reports it."""
    fake, menu = make(update_load_s=0.8)
    _after_commit(fake, lambda: fake.post_message("Recovery server not stored."))
    res = menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=5.0)
    assert res.started
    assert "Recovery server not stored." in res.messages


def test_a_poll_that_dismisses_a_message_records_it(make, held):
    fake, menu = make()
    _after_commit(fake, lambda: fake.post_message("SID changed. Please review settings"))
    res = menu.set_wifi_enabled(False)
    assert res.messages == ("SID changed. Please review settings",)


@pytest.mark.parametrize("message", [
    ("SID changed. Please review settings", ("Yes", "No")),   # not Ok-only
    "SID changed.",                                             # not the exact text
    "SID changed. Please review settings!",
])
def test_the_dismissal_gate_needs_the_exact_text_and_an_ok_only_popup(make, held, message):
    fake, menu = make(messages=[message])
    with pytest.raises(RemoteMenuUnexpectedScreenError):
        menu.wifi_status()
    assert fake.sessions[0].keys == []


def test_an_unknown_popup_after_the_enter_stops_the_call(make, held):
    fake, menu = make(update="reject:Something nobody recorded")
    with pytest.raises(UpdateImageRejectedError, match="Something nobody recorded") as exc:
        menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=1.0)
    assert exc.value.enter_sent is True
    assert fake.connect_attempts == 1


def test_a_directory_with_the_files_name_is_not_the_file(make, held):
    fake, menu = make(tree={"/USB1/": [Entry("a", "DIR"), Entry("vf_ue.u64", "DIR"),
                                       Entry("z", "DIR")]})
    with pytest.raises(RemoteMenuNotFoundError, match="vf_ue.u64"):
        menu.context_actions("/USB1/vf_ue.u64")
    assert all("ENTER" not in s.keys for s in fake.sessions)


def test_an_error_after_the_enter_carries_enter_sent(make, held):
    fake, menu = make(flood_after_commit=True)
    menu.timing = RemoteMenuTiming(connect_timeout=2.0, first_byte_timeout=0.5, idle_gap=0.03,
                                   max_drain=0.4, poll_interval=0.05)
    with pytest.raises(Ultimate64RemoteMenuError, match="quiet") as exc:
        menu.set_wifi_enabled(False)
    assert exc.value.enter_sent is True
    assert fake.all_commits() == [("Disable", "/")]


def test_a_session_that_opens_in_a_home_directory_walks_back_to_the_root(make, held):
    fake, menu = make(start_path="/USB1/firmware/")
    st = menu.wifi_status()
    assert st.state == "link-up"
    assert fake.sessions[0].keys == ["LEFT", "LEFT"]


def test_a_name_that_fills_the_framed_field_is_refused_before_scanning(make, held):
    name = "y" * 43 + ".ue2"   # 47 characters: under 49, but the framed field is 47
    fake, menu = make(framed=True, root=[("SD", "SD Card", "Ready"), ("Flash", "Flash Disk", "Ready"),
                                         ("Temp", "RAM Disk", "Ready"), ("WiFi", "", "")],
                      tree={"/SD/": [Entry(name, "UE2", "1K")]})
    with pytest.raises(RemoteMenuNotFoundError, match="47 wide"):
        menu.context_actions("/SD/" + name)
    keys = fake.sessions[0].keys
    assert "PAGEUP" not in keys and "PAGEDOWN" not in keys


def test_a_volume_name_too_long_for_the_root_field_is_refused_before_connecting(make, held):
    fake, menu = make()
    with pytest.raises(RemoteMenuNotFoundError, match="volume"):
        menu.context_actions("/Volume12/x.u64")
    assert fake.connect_attempts == 0


def test_run_update_validates_the_path_before_connecting(make, held):
    fake, menu = make()
    with pytest.raises(RemoteMenuNotFoundError):
        menu.run_update("USB1/vf_ue.u64", confirm_device_powers_off=True)
    with pytest.raises(RemoteMenuNotFoundError):
        menu.run_update("/USB1/../Temp/x.u64", dry_run=True)
    assert fake.connect_attempts == 0


def test_a_highlight_that_moves_the_wrong_way_stops_at_once(make, held):
    fake, menu = make(menu_initial=1, menu_keys_swapped=True)
    with pytest.raises(RemoteMenuNavigationError):
        menu.set_wifi_enabled(False)
    keys = fake.sessions[0].keys
    after_menu = keys[keys.index("ENTER") + 1:]
    assert after_menu == ["DOWN"]
    assert fake.all_commits() == []


def test_the_volume_is_matched_case_insensitively(make, held):
    fake, menu = make()
    assert menu.context_actions("/usb1/vf_ue.u64")[0] == "Run Update"


def test_the_listing_is_searched_upward_first(make, held):
    tree = {"/USB1/": [Entry("aa_first.u64", "U64", "5K")]
            + [Entry(f"file{i:03d}.prg", "PRG", "1K") for i in range(70)]}
    fake, menu = make(tree=tree, enter_cursor_at_end=True)
    assert menu.context_actions("/USB1/aa_first.u64")[0] == "Run Update"
    assert "PAGEUP" in fake.sessions[0].keys


def test_enable_from_no_module_is_refused(make, held):
    fake, menu = make(wifi={"state": "no-module"})
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="no-module"):
        menu.set_wifi_enabled(True)
    assert fake.all_commits() == []


def test_two_visible_rows_with_the_wanted_name_are_refused(make, held):
    fake, menu = make(tree={"/USB1/": [Entry("a", "DIR"), Entry("vf_ue.u64", "U64", "1K"),
                                       Entry("vf_ue.u64", "U64", "1K")]})
    with pytest.raises(RemoteMenuNotFoundError, match="more than one"):
        menu.context_actions("/USB1/vf_ue.u64")
    assert all("ENTER" not in s.keys for s in fake.sessions)


@pytest.mark.parametrize("call", [
    lambda m: m.set_wifi_enabled(False, dry_run=True),
    lambda m: m.run_update("/USB1/vf_ue.u64", dry_run=True),
    lambda m: m.run_task("Printer", "Reset", dry_run=True),
    lambda m: m.run_task("Printer", "Reset"),
], ids=["set_wifi_enabled", "run_update", "run_task_dry", "run_task"])
def test_each_result_lists_only_its_own_calls_messages(make, held, call):
    """Two calls on one object: the message shown during the first call is
    not reported again by the second."""
    sid = "SID changed. Please review settings"
    fake, menu = make(messages=[sid])
    first = call(menu)
    second = call(menu)
    assert first.messages == (sid,)
    assert second.messages == ()
    assert menu.dismissed_messages == [sid]


# -- the task menu (#566) ------------------------------------------------------

def test_run_task_turn_off_sends_one_enter_and_verifies_on_a_fresh_connection(make, held):
    fake, menu = make()
    res = menu.run_task("Printer", "Turn Off")
    assert fake.all_commits() == [("Printer/Turn Off", "tasks")]
    assert fake.sessions[0].keys == ["F5", "RIGHT", "DOWN", "DOWN", "ENTER"]
    assert fake.printer_on is False
    assert res.enter_sent and res.verified is True and res.closed is True
    assert res.items == ("Flush/Eject", "Reset", "Turn Off")
    assert res.after_items == ("Flush/Eject", "Reset", "Turn On")
    assert res.categories[0] == "Printer"
    # Every session after the committing one only read: no ENTER.
    assert all("ENTER" not in s.keys for s in fake.sessions[1:])


def test_run_task_turn_on_is_verified_the_other_way(make, held):
    fake, menu = make(printer_on=False)
    res = menu.run_task("Printer", "Turn On")
    assert fake.all_commits() == [("Printer/Turn On", "tasks")]
    assert fake.printer_on is True
    assert res.after_items == ("Flush/Eject", "Reset", "Turn Off")


def test_run_task_dry_run_highlights_and_commits_nothing(make, held):
    fake, menu = make()
    res = menu.run_task("Printer", "Reset", dry_run=True)
    assert fake.all_commits() == []
    assert "ENTER" not in fake.sessions[0].keys
    assert res.dry_run and not res.enter_sent and res.verified is None
    assert fake.printer_on is True


def test_the_framed_layout_opens_tasks_with_f1_never_f5(make, held):
    fake, menu = make(framed=True)
    menu.run_task("Printer", "Flush/Eject", dry_run=True)
    assert fake.sessions[0].keys[0] == "F1"
    assert "F5" not in fake.sessions[0].keys


@pytest.mark.parametrize("category", ["Power", "Software IEC", "printer", "Printer "])
def test_a_category_not_on_the_list_is_refused_before_connecting(make, held, category):
    """Power holds one action, which the firmware runs as the category opens."""
    fake, menu = make()
    with pytest.raises(RemoteMenuNotFoundError, match="TASK_CATEGORIES"):
        menu.run_task(category, "Reboot")
    with pytest.raises(RemoteMenuNotFoundError, match="TASK_CATEGORIES"):
        menu.task_items(category)
    assert fake.connect_attempts == 0


def test_task_items_lists_disabled_items_and_commits_nothing(make, held):
    fake, menu = make(printer_on=False)
    assert menu.task_items("Printer") == ("Flush/Eject", "Reset", "Turn On")
    assert fake.all_commits() == []
    assert "ENTER" not in fake.sessions[0].keys


def test_task_categories_opens_no_category(make, held):
    fake, menu = make()
    assert menu.task_categories() == ("Printer", "Software IEC", "Power")
    assert fake.sessions[0].keys == ["F5"]
    assert fake.all_commits() == []


def test_a_disabled_item_is_not_chosen(make, held):
    fake, menu = make(printer_on=False)
    with pytest.raises(RemoteMenuNavigationError) as ei:
        menu.run_task("Printer", "Reset")
    assert ei.value.enter_sent is False
    assert fake.all_commits() == []


def test_an_item_the_submenu_does_not_offer_is_not_found(make, held):
    fake, menu = make(printer_on=False)
    with pytest.raises(RemoteMenuNotFoundError) as ei:
        menu.run_task("Printer", "Turn Off")
    assert ei.value.enter_sent is False
    assert fake.all_commits() == []


def test_a_lost_turn_off_is_reported_not_resent(make, held):
    fake, menu = make(commit_takes_effect=False)
    with pytest.raises(RemoteMenuVerifyError) as ei:
        menu.run_task("Printer", "Turn Off", verify_timeout=0.3)
    assert ei.value.enter_sent is True
    assert fake.all_commits() == [("Printer/Turn Off", "tasks")]


def test_flush_without_a_redraw_is_unknown_not_an_error(make, held):
    fake, menu = make(redraw_after_commit=False)
    res = menu.run_task("Printer", "Flush/Eject", settle_timeout=0.3)
    assert fake.all_commits() == [("Printer/Flush/Eject", "tasks")]
    assert res.closed is None and res.verified is None and res.after_items is None
    assert len(fake.sessions) == 1   # nothing to verify, so no fresh connection


def test_flush_waits_out_its_progress_box(make, held):
    fake, menu = make(task_progress_s=0.6)
    res = menu.run_task("Printer", "Flush/Eject", settle_timeout=5.0)
    assert res.closed is True
    assert fake.all_commits() == [("Printer/Flush/Eject", "tasks")]
    assert "Flushing" not in "".join(res.screen)


#: The popup rows the U64E drew after Flush/Eject's 20 s wait ran out (3.15a,
#: 1541ultimate lane, ``lanes/async-impl/printer-uaf/hw-uaf-probe.log`` run 1,
#: 2026-11-13; the log drops blank rows, so these are screen rows 9-14).
_STILL_PRINTING_ROWS = (
    "             +--+----------------------------++             ",
    "             |  |The page is still printing. ||             ",
    "             |  |It is saved when it is done.||             ",
    "             |  |                            ||             ",
    "             +--|             Ok             |+             ",
    "                +----------------------------+              ",
)


def test_flush_that_outlasts_its_wait_returns_the_popup_unanswered(make, held):
    """The firmware's "still printing" popup is two lines high; the call
    returns it in the result at once and sends no key after the ENTER."""
    import remote_menu_fake as rmf
    fake, menu = make(task_progress_s=0.3, flush_outlasts_wait=True)
    t0 = time.monotonic()
    res = menu.run_task("Printer", "Flush/Eject", settle_timeout=5.0)
    assert time.monotonic() - t0 < 3.0          # not the settle deadline
    assert res.screen[9:15] == _STILL_PRINTING_ROWS
    assert res.popup == rmf.STILL_PRINTING
    assert res.popup_buttons == ("Ok",)
    assert rmf.STILL_PRINTING in res.messages
    assert res.closed is False and res.enter_sent is True and res.verified is None
    assert fake.all_commits() == [("Printer/Flush/Eject", "tasks")]
    assert fake.sessions[0].keys == ["F5", "RIGHT", "ENTER"]
    assert len(fake.sessions) == 1


def test_any_popup_after_the_task_enter_is_returned_with_its_buttons(make, held, monkeypatch):
    import remote_menu_fake as rmf
    fake, menu = make()
    real = rmf._Session.run_task_action

    def with_popup(self, cat, label):
        real(self, cat, label)
        self.popup = ("Printer error\nCheck the paper", ["Yes", "No"])
        self.redraw()
    monkeypatch.setattr(rmf._Session, "run_task_action", with_popup)
    res = menu.run_task("Printer", "Reset")
    assert res.popup == "Printer error\nCheck the paper"
    assert res.popup_buttons == ("Yes", "No")
    assert res.closed is False and res.enter_sent is True
    assert fake.all_commits() == [("Printer/Reset", "tasks")]
    assert fake.sessions[0].keys.count("ENTER") == 1
    assert fake.sessions[0].keys[-1] == "ENTER"


def test_a_task_that_closes_cleanly_reports_no_popup(make, held):
    fake, menu = make(task_progress_s=0.3)
    res = menu.run_task("Printer", "Flush/Eject", settle_timeout=5.0)
    assert res.closed is True
    assert res.popup is None and res.popup_buttons == ()


def test_a_two_line_message_on_a_fresh_session_stops_the_call(make, held):
    fake, menu = make(messages=[("Something\nunexpected", ["Ok"])])
    with pytest.raises(RemoteMenuUnexpectedScreenError, match="modal popup"):
        menu.wifi_status()
    assert fake.sessions[0].keys == []


def test_no_other_call_sends_an_f_key(make, held):
    fake, menu = make()
    menu.wifi_status()
    menu.context_actions("/USB1/vf_ue.u64")
    menu.run_update("/USB1/vf_ue.u64", dry_run=True)
    menu.set_wifi_enabled(False, dry_run=True)
    assert all(not {"F1", "F5"} & set(s.keys) for s in fake.sessions)


def test_a_category_that_opens_no_submenu_stops_before_any_enter(make, held):
    fake, menu = make(task_right_ignored=True)
    with pytest.raises(RemoteMenuNavigationError, match="opened no submenu") as ei:
        menu.run_task("Printer", "Reset")
    assert ei.value.enter_sent is False
    assert fake.all_commits() == []
    assert "ENTER" not in fake.sessions[0].keys


@pytest.mark.parametrize("settle, closed", [(1.0, False), (6.0, True)])
def test_a_redraw_longer_than_max_drain_is_still_settling_not_an_error(make, held, settle, closed):
    """A progress bar may redraw for longer than timing.max_drain: the fake
    redraws for 3 s after the ENTER. Within the settle it is waited out;
    past it, it is reported as not closed. Neither is an error."""
    import dataclasses
    fake, menu = make(flood_after_commit=True)
    menu.timing = dataclasses.replace(FAST, max_drain=0.3)
    res = menu.run_task("Printer", "Reset", settle_timeout=settle)
    assert res.enter_sent is True and res.closed is closed
    assert fake.all_commits() == [("Printer/Reset", "tasks")]


def test_a_progress_box_that_outlasts_the_settle_is_not_closed(make, held):
    fake, menu = make(task_progress_s=1.5)
    res = menu.run_task("Printer", "Flush/Eject", settle_timeout=0.4)
    assert res.closed is False
    assert fake.all_commits() == [("Printer/Flush/Eject", "tasks")]


class _BreakingSock:
    """A socket whose sendall fails once *armed*; everything else delegates."""

    def __init__(self, sock, armed):
        self._sock = sock
        self._armed = armed

    def sendall(self, data):
        if self._armed(data):
            raise ConnectionResetError(54, "Connection reset by peer")
        return self._sock.sendall(data)

    def __getattr__(self, name):
        return getattr(self._sock, name)


def test_a_reset_on_the_enter_raises_a_remote_menu_error_with_enter_sent(make, held):
    fake, menu = make()
    real = menu._connector
    menu._connector = lambda a, t=None: _BreakingSock(real(a, t), lambda d: d == b"\r")
    with pytest.raises(rm.RemoteMenuConnectError) as ei:
        menu.run_task("Printer", "Turn Off")
    assert ei.value.enter_sent is True


def test_a_failed_verify_session_is_a_verify_error_with_enter_sent(make, held):
    fake, menu = make()
    real = menu._connector
    calls = []

    def connector(address, timeout=None):
        calls.append(address)
        sock = real(address, timeout)
        return sock if len(calls) == 1 else _BreakingSock(sock, lambda d: True)
    menu._connector = connector
    with pytest.raises(RemoteMenuVerifyError) as ei:
        menu.run_task("Printer", "Turn Off")
    assert ei.value.enter_sent is True
    assert fake.all_commits() == [("Printer/Turn Off", "tasks")]


def test_a_refused_verify_connection_is_a_verify_error_with_enter_sent(make, held):
    fake, menu = make(refuse_after_commit=True)
    with pytest.raises(RemoteMenuVerifyError) as ei:
        menu.run_task("Printer", "Turn Off")
    assert ei.value.enter_sent is True
    assert fake.all_commits() == [("Printer/Turn Off", "tasks")]


def test_a_task_key_that_opens_nothing_stops_before_any_enter(make, held):
    fake, menu = make(task_key_ignored=True)
    with pytest.raises(RemoteMenuNavigationError, match="opened no task menu") as ei:
        menu.run_task("Printer", "Reset")
    assert ei.value.enter_sent is False
    assert fake.all_commits() == []


# -- a lock shell's hold (#582) ---------------------------------------------
def test_a_verified_lock_shell_opens_a_session(make, monkeypatch):
    fake, menu = make()
    fake_lock_shell(monkeypatch, "127.0.0.1")
    assert menu.wifi_status().state == "link-up"
    assert len(fake.sessions) == 1


@pytest.mark.parametrize("kw", FORGED_KW, ids=FORGED_IDS)
def test_a_lock_shell_claim_that_does_not_hold_is_refused_before_connecting(make, monkeypatch, kw):
    fake, menu = make()
    forge(monkeypatch, "127.0.0.1", kw)
    with pytest.raises(RemoteMenuLockError, match="DeviceLock"):
        menu.wifi_status()
    with pytest.raises(RemoteMenuLockError, match="DeviceLock"):
        menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True)
    assert fake.connect_attempts == 0 and fake.sessions == []


def test_a_lock_shell_for_another_device_is_refused_before_connecting(make, monkeypatch):
    """The fake names the shell as holder of every lockfile: only C64U_LOCK_HOST keeps it off this device."""
    fake, menu = make()
    fake_lock_shell(monkeypatch, "192.0.2.99")
    with pytest.raises(RemoteMenuLockError, match="DeviceLock"):
        menu.wifi_status()
    assert fake.connect_attempts == 0


# -- the fake's redraw clock ------------------------------------------------------
# The driver's tests run on short timeouts; remote_menu_fake holds the driver's
# clock while its own threads are late. Without that, the suite depends on load.

@pytest.mark.parametrize("where", ["accept", "preamble", "key"])
def test_a_late_fake_thread_is_not_read_as_a_quiet_screen(make, held, monkeypatch, where):
    """Each stall is longer than the driver's ``first_byte_timeout`` here, and
    is not one the fake declares (``_delay``): the driver must not see it."""
    session = remote_menu_fake._Session
    send, key = session.send, session.key

    def late_send(self, data):
        send(self, data)
        if where == "preamble" and data.startswith(remote_menu_fake.PREAMBLE):
            time.sleep(0.2)     # between the preamble and the first screen

    def late_key(self, name):
        if where == "key":
            time.sleep(0.2)
        key(self, name)

    monkeypatch.setattr(session, "send", late_send)
    monkeypatch.setattr(session, "key", late_key)
    fake, menu = make()
    if where == "accept":
        real_log = remote_menu_fake.SessionLog

        def late_log(**kw):
            time.sleep(0.2)     # connected, not yet in fake.sessions
            return real_log(**kw)

        monkeypatch.setattr(remote_menu_fake, "SessionLog", late_log)
    menu.timing = RemoteMenuTiming(connect_timeout=2.0, first_byte_timeout=0.1, idle_gap=0.03,
                                   max_drain=5.0, poll_interval=0.05)
    assert "Run Update" in menu.context_actions("/USB1/vf_ue.u64")


def test_a_slow_answer_is_waited_for_up_to_first_byte_timeout(make, held, monkeypatch):
    """Every answer starts later than ``idle_gap``, on purpose (``_delay``, so
    the driver's clock runs): only ``drain(expect=True)`` waits that long."""
    send, consume = remote_menu_fake._Session.send, remote_menu_fake._Session._consume

    def slow_first_byte(self, data):
        if data.startswith(remote_menu_fake.PREAMBLE):
            self._delay(0.1)
        send(self, data)

    def slow_input(self, buf):
        self._delay(0.1)
        return consume(self, buf)

    monkeypatch.setattr(remote_menu_fake._Session, "send", slow_first_byte)
    monkeypatch.setattr(remote_menu_fake._Session, "_consume", slow_input)
    fake, menu = make(update="ignore")
    menu.timing = RemoteMenuTiming(connect_timeout=2.0, first_byte_timeout=5.0, idle_gap=0.03,
                                   max_drain=5.0, poll_interval=0.05, first_probe_delay=0.05)
    assert "Run Update" in menu.context_actions("/USB1/vf_ue.u64")
    # ... and on the read-only probes after an ENTER, where a screen not waited
    # for would count as a device that stopped answering.
    with pytest.raises(RemoteMenuVerifyError, match="answered, path"):
        menu.run_update("/USB1/vf_ue.u64", confirm_device_powers_off=True, verify_timeout=1.0)


def test_a_stopped_fake_owes_nothing(make):
    """A drain on a connection the fake never accepted must end once the fake
    has stopped, not be held until the hang limit."""
    fake, _ = make()
    never_accepted = ("127.0.0.1", 9)
    assert remote_menu_fake._owes(fake, never_accepted, 0)
    fake.stop()
    assert not remote_menu_fake._owes(fake, never_accepted, 0)
