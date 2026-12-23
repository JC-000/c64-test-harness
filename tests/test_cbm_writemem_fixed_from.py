"""C64 Ultimate firmware from 1.2.1 on grades post-safe (#622).

Everything below goes through ``/v1/info`` payloads of the shape the device
answers with (product "C64 Ultimate", ``firmware_version`` a string) and
checks what the grade drives: the PUT/POST threshold, whether ``/Temp``
hygiene is armed, and whether an unlocked attachment-creating request is
refused.  No device: ``urllib.request.urlopen`` is replaced.
"""
from __future__ import annotations

import json
import logging
import warnings
from unittest.mock import MagicMock, patch

import pytest

import c64_test_harness.backends.u64_capabilities as caps_mod
from c64_test_harness.backends.u64_capabilities import (
    THRESHOLD_POST_RISKY,
    THRESHOLD_POST_SAFE,
    CbmFixConstantStaleWarning,
    DeviceCapabilities,
)
from c64_test_harness.backends.ultimate64_client import (
    Ultimate64Client,
    Ultimate64TempHygieneError,
)

_LOGGER = "c64_test_harness.backends.u64_capabilities"


class _Resp:
    def __init__(self, body: bytes = b"") -> None:
        self._body = body
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def read(self) -> bytes:
        return self._body


def _client_for(firmware: str, **kw):
    """Client over a fake device; the gap-release notice is consumed here."""
    mock, wire = _device(firmware)
    with patch("urllib.request.urlopen", mock), warnings.catch_warnings():
        warnings.simplefilter("ignore", CbmFixConstantStaleWarning)
        c = Ultimate64Client("h", warn_unlocked=False, **kw)
    return c, wire, mock


def _device(firmware: str, product: str = "C64 Ultimate"):
    wire: list[object] = []

    def _fake(req, timeout=None):
        wire.append(req)
        if req.get_full_url().endswith("/v1/info"):
            return _Resp(json.dumps(
                {"firmware_version": firmware, "product": product}
            ).encode())
        if req.get_full_url().endswith("Temp%20Auto%20Cleanup"):
            # Post-safe firmware's own cleanup is on (#674); a fake that does
            # not answer is graded leak-prone.
            return _Resp(json.dumps({"User Interface Settings": {"Temp Auto Cleanup": {
                "current": "Enabled", "default": "Enabled"}}}).encode())
        return _Resp()

    return MagicMock(side_effect=_fake), wire


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for var in ("U64_AUTO_TEMP_GC", "U64_TEMP_GC_REQUIRED", "U64_TEMP_GC_BUDGET"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(caps_mod, "_CBM_STALE_NOTICE_ISSUED", set())


def _grade(raw: str, product: str = "C64 Ultimate") -> DeviceCapabilities:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", CbmFixConstantStaleWarning)
        return DeviceCapabilities.from_info(
            {"firmware_version": raw, "product": product}
        )


# A pre-release suffix is ignored by the version parser, the way the Ultimate
# line treats "3.15a": "1.2.1-rc1" grades as 1.2.1.
POST_SAFE = ["1.2.1", "1.2.2", "1.3.0", "1.10.0", "1.2.1.0",
             "1.2.1-rc1", "1.2.1beta", "V1.2.1"]
LEAK_PRONE = ["1.1.0", "1.1.1", "1.2.0", "1.2", "1.0.9"]


@pytest.mark.parametrize("raw", POST_SAFE)
def test_official_1_2_1_and_later_grade_post_safe(raw):
    caps = _grade(raw)
    assert caps.generation == "cbm"
    assert caps.writemem_post_safe is True
    assert caps.runner_wedge_possible is False
    assert caps.write_mem_query_threshold == THRESHOLD_POST_SAFE


@pytest.mark.parametrize("raw", LEAK_PRONE)
def test_older_cbm_releases_stay_leak_prone(raw):
    caps = _grade(raw)
    assert caps.writemem_post_safe is False
    assert caps.write_mem_query_threshold == THRESHOLD_POST_RISKY


def test_ultimate_line_and_unknown_unchanged():
    assert _grade("3.15", "Ultimate 64").writemem_post_safe is True
    assert _grade("3.14d", "Ultimate 64").writemem_post_safe is False
    assert _grade("2.5").writemem_post_safe is False
    assert DeviceCapabilities.from_info(None).writemem_post_safe is False


@pytest.mark.parametrize("raw, post_safe", [("1.2.1", True), ("1.3.0", True),
                                             ("1.1.0", False), ("1.2.0", False)])
def test_grade_drives_the_client_threshold_and_write_path(raw, post_safe):
    c, wire, mock = _client_for(raw)
    with patch("urllib.request.urlopen", mock):
        wire.clear()
        c.write_mem(0x4000, bytes(100))
    methods = [r.get_method() for r in wire if "/v1/machine:writemem" in r.get_full_url()]
    assert c.write_mem_query_threshold == (48 if post_safe else 128)
    # 100 bytes: one POST on a post-safe grade, a PUT on a leak-prone one.
    assert methods == (["POST"] if post_safe else ["PUT"])


@pytest.mark.parametrize("raw, armed", [("1.2.1", False), ("1.3.0", False),
                                         ("1.1.0", True), ("1.2.0", True)])
def test_grade_drives_hygiene_arming(raw, armed):
    c, _, _ = _client_for(raw)
    assert c.temp_hygiene_armed is armed


def test_unlocked_upload_refused_on_1_2_0_but_goes_through_on_1_2_1():
    c, wire, mock = _client_for("1.2.0")
    with patch("urllib.request.urlopen", mock):
        with pytest.raises(Ultimate64TempHygieneError):
            c.run_prg(b"\x01\x08x")
    mock, wire = _device("1.2.1")
    with patch("urllib.request.urlopen", mock):
        c = Ultimate64Client("h", warn_unlocked=False)
        wire.clear()
        c.run_prg(b"\x01\x08x")
    assert any("/v1/runners:run_prg" in r.get_full_url() for r in wire)


# ---- the stale-constant notice follows the constant ------------------------

def test_no_notice_for_1_2_1_or_later(caplog):
    caplog.set_level(logging.WARNING, logger=_LOGGER)
    with warnings.catch_warnings(record=True) as rec:
        warnings.simplefilter("always")
        for raw in ("1.2.1", "1.3.0", "1.1.0", "3.15"):
            DeviceCapabilities.from_info({"firmware_version": raw})
    assert [w for w in rec if issubclass(w.category, CbmFixConstantStaleWarning)] == []
    assert [r for r in caplog.records if r.name == _LOGGER] == []


@pytest.mark.parametrize("raw", ["1.1.1", "1.2.0", "1.2"])
def test_unmeasured_release_between_the_known_points_is_noticed_and_leak_prone(raw):
    """Above the last known-unfixed release, below the first evidenced fix."""
    with pytest.warns(CbmFixConstantStaleWarning) as rec:
        caps = DeviceCapabilities.from_info({"firmware_version": raw})
    assert caps.writemem_post_safe is False
    assert caps.write_mem_query_threshold == THRESHOLD_POST_RISKY
    assert "1.2.1" in str(rec[0].message)


@pytest.mark.parametrize("raw", ["1.2.1", "1.3.0"])
def test_pinned_false_grade_at_or_above_the_fix_is_not_noticed(raw):
    """A caller who pins the grade False on a 1.2.1+ unit chose it; the notice
    ("below the fix") would be false there."""
    with warnings.catch_warnings(record=True) as rec:
        warnings.simplefilter("always")
        caps = DeviceCapabilities.from_info(
            {"firmware_version": raw}, overrides={"writemem_post_safe": False}
        )
    assert caps.writemem_post_safe is False
    assert [w for w in rec if issubclass(w.category, CbmFixConstantStaleWarning)] == []
