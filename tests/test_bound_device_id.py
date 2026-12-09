"""bound_device_id: one helper for "the unique_id this host is bound to" (#592).

The helper reads only the offline alias map. Fake alias environment, fake ids;
the real ``devices.toml`` is never read (conftest isolates it).
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts"))

import c64_test_harness as pkg  # noqa: E402
from c64_test_harness.backends import device_aliases as aliases  # noqa: E402
from c64_test_harness.backends.device_lock import bound_device_id  # noqa: E402
import jtag_load as jl  # noqa: E402
import _u64_host  # noqa: E402
import power_outlet as po  # noqa: E402
import volatile_load as vl  # noqa: E402


@pytest.fixture
def mapped(monkeypatch):
    monkeypatch.setenv("C64_DEVICE_ALIASES", "abc123=192.0.2.81,u64e.lan;def456=192.0.2.26")
    aliases._reset_alias_cache()
    yield
    aliases._reset_alias_cache()


def test_every_listed_spelling_gives_the_upper_case_id(mapped):
    assert bound_device_id("192.0.2.81") == "ABC123"
    assert bound_device_id(" HTTP://U64E.lan/ ") == "ABC123"
    assert bound_device_id("192.0.2.26") == "DEF456"


def test_an_unlisted_host_has_no_id(mapped):
    assert bound_device_id("192.0.2.99") is None


def test_the_helper_is_exported_at_the_package_root():
    assert pkg.bound_device_id is bound_device_id


def test_a_broken_alias_configuration_is_raised_not_swallowed(monkeypatch):
    monkeypatch.setenv("C64_DEVICE_ALIASES", "abc123=192.0.2.81;def456=192.0.2.81")
    aliases._reset_alias_cache()
    try:
        with pytest.raises(aliases.DeviceAliasConfigError):
            bound_device_id("192.0.2.81")
    finally:
        aliases._reset_alias_cache()


def test_a_normalizer_argument_replaces_the_default(mapped):
    assert bound_device_id("anything", normalize=lambda h: "uid-zz9") == "ZZ9"
    assert bound_device_id("192.0.2.81", normalize=lambda h: h) is None


def test_call_sites_keep_their_own_errors(mapped):
    assert vl._uid("192.0.2.81") == "ABC123"
    assert po._uid("u64e.lan") == "ABC123"
    with pytest.raises(jl.JtagLoadError) as e:
        vl._uid("192.0.2.99")
    assert e.value.stage == "binding" and "no unique_id to bind to" in str(e.value)
    with pytest.raises(po.OutletError, match="no outlet binding"):
        po._uid("192.0.2.99")


# -- an older harness tree (C64_HARNESS_SRC naming a branch from before #592) ------------------------------------

import importlib.util  # noqa: E402

import c64_test_harness.backends.device_lock as dl  # noqa: E402

_SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts")


def _load_script_afresh(name):
    spec = importlib.util.spec_from_file_location(f"{name}_older_harness", os.path.join(_SCRIPTS, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def older_tree(monkeypatch):
    monkeypatch.delattr(dl, "bound_device_id")
    monkeypatch.delitem(sys.modules, "jtag_load", raising=False)     # the four others re-import it against this tree


@pytest.mark.parametrize("script", ["jtag_load", "volatile_load", "power_outlet", "ram_run_u64", "blaster_load_u64"])
def test_against_an_older_harness_every_script_still_imports(older_tree, script):
    mod = _load_script_afresh(script)
    assert callable(mod.jl.bound_device_id if script != "jtag_load" else mod.bound_device_id)


def test_against_an_older_harness_a_script_still_resolves_the_bound_id(older_tree, mapped):
    mod = _load_script_afresh("volatile_load")
    assert mod._uid("192.0.2.81") == "ABC123"
    with pytest.raises(mod.jl.JtagLoadError) as e:
        mod._uid("192.0.2.99")
    assert e.value.stage == "binding"


HOSTS = ["192.0.2.81", " HTTP://U64E.lan/ ", "192.0.2.26", "192.0.2.99", "uid-", "uid-zzz999", "UID-ABC123",
         "uidhost", ""]


@pytest.mark.parametrize("host", HOSTS)
def test_the_script_fallback_agrees_with_the_real_helper(mapped, monkeypatch, host):
    real = bound_device_id(host)
    monkeypatch.delattr(dl, "bound_device_id")
    assert _u64_host.bound_device_id(host) == real
    assert _u64_host.bound_device_id(host, normalize=lambda h: h) == (
        None if not host.startswith("uid-") or host == "uid-" else host[4:].upper())


@pytest.mark.parametrize("host,expect", [("uid-", None), ("uid-zzz999", "ZZZ999"), ("uidhost", None),
                                         ("UID-ABC123", "ABC123")])
def test_a_uid_spelling_passes_through_and_an_empty_one_is_unbound(mapped, host, expect):
    assert bound_device_id(host) == expect
