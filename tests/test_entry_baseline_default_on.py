"""The entry baseline is default-on, and it costs the C64U nothing (#266).

Two owner decisions, both of which change what a lane gets *without*
asking for it, so each is pinned rather than described:

* **Default on for the Ultimate line and the CBM line (#533), off for
  unknown.**  The default consults the device
  (``DeviceCapabilities.generation``) rather than being one global
  boolean: an unreadable or timed-out probe (#262) grades ``unknown`` and
  must fall to **off** — a reset must never arm on a device the harness
  failed to identify.  The switch stays tri-state above that: an explicit
  ``baseline_on_entry=`` wins, then the env var (either way), then the
  generation default.  ``HarnessConfig.u64_baseline_on_entry=None`` still
  means "nobody asked".
* **It is bodyless throughout**, so arming it on the leak-prone,
  shared C64 Ultimate costs zero ``/Temp``
  attachments.  That is the safety property the default rests on, and it
  is asserted on the real :class:`Ultimate64Client` through its own
  attachment counter, not by reading the source.

The third pin here is a **scope rule**, in the form the repo's review
standard asks for (a fixture, not a sentence in a docstring): no module
under ``src/`` or ``tests/`` configures an ``Ethernet Settings`` item.
The network stores re-effectuate, so a write there re-applies config to
the live stack the device is reached over.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from c64_test_harness.backends.ultimate64_baseline import (
    BASELINE_CATEGORIES,
    BASELINE_NEVER_TOUCH,
    BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION,
    BASELINE_ON_ENTRY_ENV,
    apply_factory_baseline,
    baseline_default_for_generation,
    baseline_on_entry_enabled,
    resolve_baseline_on_entry,
)
from c64_test_harness.backends.ultimate64_client import Ultimate64Client
from c64_test_harness.backends.unified_manager import (
    UnifiedManager,
    _LockedU64Manager,
)

from test_entry_baseline import (  # noqa: E402  (same-directory test helper)
    _DRIFT,
    _FACTORY,
    FakeBaselineU64,
    HOST,
    _instance_of_generation,
    _decode_category,
    _mock_instance,
)

_PREFIXED = "C64TEST_U64_BASELINE_ON_ENTRY"
_MANAGER_LOGGER = "c64_test_harness.backends.unified_manager"

_REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither switch set: the state this file is about."""
    monkeypatch.delenv(BASELINE_ON_ENTRY_ENV, raising=False)
    monkeypatch.delenv(_PREFIXED, raising=False)


# --------------------------------------------------------------------------- #
# Default on                                                                   #
# --------------------------------------------------------------------------- #

class TestGenerationGatedDefault:
    def test_the_default_is_per_generation_not_one_boolean(self) -> None:
        assert BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION == {
            "ultimate": True, "cbm": True, "unknown": False,
        }

    @pytest.mark.parametrize("generation,expected", [
        ("ultimate", True), ("cbm", True), ("unknown", False),
    ])
    def test_each_known_generation(self, generation: str, expected: bool) -> None:
        assert baseline_default_for_generation(generation) is expected
        assert baseline_on_entry_enabled(generation) is expected

    @pytest.mark.parametrize("bad", [
        None, "", "Ultimate", "cbm2", "c64u", 3, True, object(),
        # Unhashable: these reach dict.get() and raise TypeError unless the
        # type is rejected first, so they are a crash, not a wrong answer.
        [], {}, {"generation": "ultimate"},
    ])
    def test_anything_unrecognised_falls_to_off(self, bad: object) -> None:
        """Not just the unknown string: a future generation name, a
        mis-cased one, a non-string, ``None``, an unhashable.  Guessing on
        means a config reset on a device that may not come back."""
        assert baseline_default_for_generation(bad) is False  # type: ignore[arg-type]

    def test_no_generation_in_hand_is_off(self) -> None:
        assert baseline_on_entry_enabled() is False

    @pytest.mark.parametrize("generation", ["ultimate", "cbm"])
    @pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
    def test_the_env_var_is_the_opt_out_on_both_lines(
        self, monkeypatch: pytest.MonkeyPatch, value: str, generation: str
    ) -> None:
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, value)
        assert baseline_on_entry_enabled(generation) is False

    @pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
    def test_the_env_var_is_the_explicit_opt_in_for_an_unknown_grade(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        """``unknown`` stays off by default but can be armed deliberately."""
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, value)
        assert baseline_on_entry_enabled("cbm") is True
        assert baseline_on_entry_enabled("unknown") is True

    def test_an_explicit_request_beats_the_env_and_the_generation(self) -> None:
        assert resolve_baseline_on_entry("ultimate", requested=False)[0] is False
        assert resolve_baseline_on_entry("cbm", requested=True)[0] is True

    def test_the_prefixed_form_still_wins_over_the_bare_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_PREFIXED, "0")
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        assert baseline_on_entry_enabled("ultimate") is False

    @pytest.mark.parametrize("generation,expected_in_reason", [
        ("ultimate", "generation 'ultimate'"), ("cbm", "generation 'cbm'"),
    ])
    def test_the_reason_names_what_decided_it(
        self, generation: str, expected_in_reason: str
    ) -> None:
        """A default that varies by hardware has to say so out loud."""
        _enabled, why = resolve_baseline_on_entry(generation)
        assert expected_in_reason in why

    def test_the_reason_distinguishes_env_from_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        assert BASELINE_ON_ENTRY_ENV in resolve_baseline_on_entry("cbm")[1]
        assert "explicit" in resolve_baseline_on_entry("cbm", requested=True)[1]

    def test_harness_config_stays_tri_state(self) -> None:
        """``None`` means "nobody asked" — it must not become a bool, or the
        documented wiring would stop deferring to the env and the device."""
        from c64_test_harness.config import HarnessConfig

        assert HarnessConfig().u64_baseline_on_entry is None
        assert HarnessConfig.from_env().u64_baseline_on_entry is None


def _graded(client: Any, generation: str) -> Any:
    """Give a FakeBaselineU64 a capability grade, as a real client has."""
    client.capabilities = SimpleNamespace(generation=generation)
    return client


class TestManagerResolvesPerDevice:
    """``UnifiedManager`` cannot decide this at construction — no device is
    in hand — so it passes the tri-state through and ``_LockedU64Manager``
    resolves it at acquire, against the generation the device reported."""

    def test_the_manager_passes_the_tri_state_through_undecided(self) -> None:
        with patch("c64_test_harness.backends.unified_manager._LockedU64Manager") as Locked:
            UnifiedManager(backend="u64", u64_hosts=[HOST])
        assert Locked.call_args.kwargs["baseline_on_entry"] is None, (
            "collapsing to a bool here would decide before the device is known"
        )

    def test_the_documented_wiring_also_stays_undecided(self) -> None:
        from c64_test_harness.config import HarnessConfig

        with patch("c64_test_harness.backends.unified_manager._LockedU64Manager") as Locked:
            UnifiedManager(backend="u64", u64_hosts=[HOST],
                           baseline_on_entry=HarnessConfig().u64_baseline_on_entry)
        assert Locked.call_args.kwargs["baseline_on_entry"] is None

    def test_explicit_false_is_the_opt_out(self) -> None:
        with patch("c64_test_harness.backends.unified_manager._LockedU64Manager") as Locked:
            UnifiedManager(backend="u64", u64_hosts=[HOST], baseline_on_entry=False)
        assert Locked.call_args.kwargs["baseline_on_entry"] is False

    @pytest.mark.parametrize("generation,should_reset", [
        ("ultimate", True), ("cbm", True), ("unknown", False),
    ])
    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_acquire_resets_on_both_known_lines_and_not_on_unknown(
        self, MockDeviceLock: MagicMock, generation: str, should_reset: bool
    ) -> None:
        MockDeviceLock.return_value = MagicMock()
        client = _graded(FakeBaselineU64(drift=_DRIFT), generation)
        inner = MagicMock()
        inner.acquire.return_value = _mock_instance(client)
        _LockedU64Manager(inner, baseline_on_entry=None).acquire()
        if should_reset:
            assert client.mismatches() == {}
            assert [c for k, c in client.requests if k == "reset"]
            assert not {c for _k, c in client.requests} & set(BASELINE_NEVER_TOUCH)
        else:
            assert client.requests == [] and client.gets == [], (
                f"a {generation!r} device must not be reset by the default"
            )
            assert client.mismatches(), "the drift is left untouched"

    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_a_client_that_will_not_grade_is_treated_as_unknown(
        self, MockDeviceLock: MagicMock
    ) -> None:
        """#262: the probe can time out on a real, slow device — and the
        C64U is exactly the device a slow probe mis-grades.  A grade that
        raises must resolve off, not crash the acquire and not arm."""
        MockDeviceLock.return_value = MagicMock()
        client = FakeBaselineU64(drift=_DRIFT)       # no .capabilities at all
        inner = MagicMock()
        inner.acquire.return_value = _mock_instance(client)
        _LockedU64Manager(inner, baseline_on_entry=None).acquire()
        assert client.requests == [] and client.gets == []

        boom = _graded(FakeBaselineU64(drift=_DRIFT), "ultimate")
        type(boom).capabilities = property(
            lambda self: (_ for _ in ()).throw(RuntimeError("probe timed out"))
        )
        try:
            inner2 = MagicMock()
            inner2.acquire.return_value = _mock_instance(boom)
            _LockedU64Manager(inner2, baseline_on_entry=None).acquire()
            assert boom.requests == [], "a raising probe must not arm the reset"
        finally:
            del type(boom).capabilities

    def test_the_env_var_also_decides_without_a_probe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Setting the switch is asking, so it must work on a device that
        will not grade — the C64U on a slow probe is exactly that case."""
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        instance = MagicMock()
        type(instance.transport.client).capabilities = property(
            lambda self: pytest.fail("the env var must not consult the probe")
        )
        mgr = _LockedU64Manager(MagicMock(), baseline_on_entry=None)
        enabled, why, generation = mgr._resolve_baseline(instance)
        assert enabled is True and generation is None
        assert BASELINE_ON_ENTRY_ENV in why

    @pytest.mark.parametrize("grade", [3, None, object()])
    def test_a_non_string_grade_is_normalised_to_unknown(self, grade: object) -> None:
        """A miswired or mocked client hands back something that is not a
        generation name.  Passing it through would put an arbitrary object
        into the default lookup — which, for a MagicMock, is exactly how a
        test harness ends up arming a reset it never asked for."""
        instance = MagicMock()
        instance.transport.client.capabilities.generation = grade
        assert _LockedU64Manager._generation_of(instance) == "unknown"
        mgr = _LockedU64Manager(MagicMock(), baseline_on_entry=None)
        assert mgr._resolve_baseline(instance)[0] is False

    def test_a_bare_magicmock_client_does_not_arm(self) -> None:
        """The shape that bites in tests: every attribute of a MagicMock
        answers, so ``.generation`` is a MagicMock, not ``"ultimate"``."""
        instance = MagicMock()
        mgr = _LockedU64Manager(MagicMock(), baseline_on_entry=None)
        enabled, _why, generation = mgr._resolve_baseline(instance)
        assert generation == "unknown" and enabled is False

    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_the_env_var_opts_an_ungraded_device_in_at_acquire(
        self, MockDeviceLock: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``unknown`` is the one grade the default leaves off, so the env
        opt-in is what arms the reset here: it must beat the default."""
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        MockDeviceLock.return_value = MagicMock()
        client = _graded(FakeBaselineU64(drift=_DRIFT), "unknown")
        inner = MagicMock()
        inner.acquire.return_value = _mock_instance(client)
        _LockedU64Manager(inner, baseline_on_entry=None).acquire()
        assert client.mismatches() == {}

    @pytest.mark.parametrize("generation", ["ultimate", "cbm"])
    @pytest.mark.parametrize("how", ["param", "env"])
    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_the_opt_out_beats_the_default_at_acquire(
        self, MockDeviceLock: MagicMock, monkeypatch: pytest.MonkeyPatch,
        generation: str, how: str,
    ) -> None:
        MockDeviceLock.return_value = MagicMock()
        requested = None
        if how == "env":
            monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "0")
        else:
            requested = False
        client = _graded(FakeBaselineU64(drift=_DRIFT), generation)
        inner = MagicMock()
        inner.acquire.return_value = _mock_instance(client)
        _LockedU64Manager(inner, baseline_on_entry=requested).acquire()
        assert client.requests == [] and client.gets == []
        assert client.mismatches(), "the drift is left untouched"

    @pytest.mark.parametrize("how", ["param", "env"])
    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_an_opted_out_acquire_never_touches_the_probe(
        self, MockDeviceLock: MagicMock, monkeypatch: pytest.MonkeyPatch,
        how: str,
    ) -> None:
        """Off means no requests at all — including the capability probe.
        The grade is consulted for the *log* only when something is about
        to be reset; an opted-out lane must reach the device for nothing."""
        MockDeviceLock.return_value = MagicMock()
        requested = None
        if how == "env":
            monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "0")
        else:
            requested = False
        instance = _mock_instance(FakeBaselineU64())
        type(instance.transport.client).capabilities = property(
            lambda self: pytest.fail("an opted-out lane must not probe")
        )
        inner = MagicMock()
        inner.acquire.return_value = instance
        try:
            _LockedU64Manager(inner, baseline_on_entry=requested).acquire()
        finally:
            del type(instance.transport.client).capabilities

    def test_an_explicit_value_does_not_probe_the_device(self) -> None:
        """Opting in or out must not depend on a grade, so an unreachable
        or slow device can still be driven deliberately."""
        instance = MagicMock()
        type(instance.transport.client).capabilities = property(
            lambda self: pytest.fail("explicit value must not consult the probe")
        )
        for requested in (True, False):
            mgr = _LockedU64Manager(MagicMock(), baseline_on_entry=requested)
            enabled, _why, generation = mgr._resolve_baseline(instance)
            assert enabled is requested
            assert generation is None, "an explicit value consults no device"


class TestAcquireSaysWhatItDid:
    """The resolved value is logged at INFO on every acquire, naming the
    device, the generation and why — a default that varies silently by
    hardware is how "it worked on my device" happens a month later."""

    @pytest.mark.parametrize("generation,ran", [("ultimate", True), ("cbm", True)])
    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_the_info_line_names_device_generation_and_outcome(
        self, MockDeviceLock: MagicMock, caplog: pytest.LogCaptureFixture,
        generation: str, ran: bool,
    ) -> None:
        MockDeviceLock.return_value = MagicMock()
        client = _graded(FakeBaselineU64(), generation)
        inner = MagicMock()
        inner.acquire.return_value = _mock_instance(client)
        with caplog.at_level(logging.INFO, logger=_MANAGER_LOGGER):
            _LockedU64Manager(inner, baseline_on_entry=None).acquire()
        text = caplog.text
        assert HOST in text, "the line must name the device"
        # NOT a bare `generation in text`: the baseline module's own logger
        # is named ...backends.ultimate64_baseline, so "ultimate" matches
        # the logger name and that assertion passes with the field gone.
        assert f"[generation={generation}]" in text, (
            f"the line must carry the generation as its own field: {text!r}"
        )
        assert f"baseline {'RAN' if ran else 'SKIPPED'}" in text
        assert "default for generation" in text, (
            "the line must say what decided it"
        )

    @pytest.mark.parametrize("generation", ["ultimate", "cbm", "unknown"])
    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_arming_explicitly_does_not_warn_on_any_generation(
        self, MockDeviceLock: MagicMock, caplog: pytest.LogCaptureFixture,
        generation: str,
    ) -> None:
        """The C64 Ultimate used to get a WARNING when armed explicitly,
        because its default was off (#533).  It is on now, like the
        Ultimate line, so arming it is not news."""
        MockDeviceLock.return_value = MagicMock()
        inner = MagicMock()
        inner.acquire.return_value = _mock_instance(
            _graded(FakeBaselineU64(), generation))
        with caplog.at_level(logging.WARNING, logger=_MANAGER_LOGGER):
            _LockedU64Manager(inner, baseline_on_entry=True).acquire()
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_a_cbm_default_run_logs_the_generation_that_decided_it(
        self, MockDeviceLock: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        MockDeviceLock.return_value = MagicMock()
        inner = MagicMock()
        inner.acquire.return_value = _mock_instance(
            _graded(FakeBaselineU64(), "cbm"))
        with caplog.at_level(logging.INFO, logger=_MANAGER_LOGGER):
            _LockedU64Manager(inner, baseline_on_entry=None).acquire()
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
        assert "[generation=cbm]" in caplog.text and "baseline RAN" in caplog.text

    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_a_failed_grade_does_not_block_an_explicit_opt_in(
        self, MockDeviceLock: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Consulting the grade for the log must not make the opt-in depend
        on it: a device that will not grade is still opted in, and the line
        says 'not consulted' rather than failing."""
        MockDeviceLock.return_value = MagicMock()
        client = FakeBaselineU64()
        instance = _mock_instance(client)
        type(instance.transport.client).capabilities = property(
            lambda self: (_ for _ in ()).throw(RuntimeError("probe timed out"))
        )
        inner = MagicMock()
        inner.acquire.return_value = instance
        try:
            with caplog.at_level(logging.INFO, logger=_MANAGER_LOGGER):
                _LockedU64Manager(inner, baseline_on_entry=True).acquire()
        finally:
            del type(instance.transport.client).capabilities
        assert "baseline RAN" in caplog.text
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_the_skip_line_says_the_lane_inherits_state(
        self, MockDeviceLock: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        MockDeviceLock.return_value = MagicMock()
        inner = MagicMock()
        inner.acquire.return_value = _mock_instance(
            _graded(FakeBaselineU64(), "unknown"))
        with caplog.at_level(logging.INFO, logger=_MANAGER_LOGGER):
            _LockedU64Manager(inner, baseline_on_entry=None).acquire()
        assert "inherits" in caplog.text


class TestDefaultDoesNotSilentlyArmWithoutTheLock:
    """The reset must run inside the ``DeviceLock``.  Explicitly asking for
    it on a host with no ``DeviceLock`` is still a hard refusal; *inheriting
    it from the generation default* must not turn a working configuration
    into a RuntimeError — it degrades to off, loudly."""

    def _no_device_lock(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "c64_test_harness.backends.unified_manager._HAS_DEVICE_LOCK", False
        )

    def test_explicit_on_without_the_lock_is_still_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._no_device_lock(monkeypatch)
        with patch("c64_test_harness.backends.unified_manager.Ultimate64InstanceManager",
                   create=True), \
             patch("c64_test_harness.backends.unified_manager.Ultimate64Device", create=True):
            with pytest.raises(RuntimeError, match="DeviceLock"):
                UnifiedManager(backend="u64", u64_hosts=[HOST], baseline_on_entry=True)

    def test_env_on_without_the_lock_is_still_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Setting the switch is asking for it, wherever it is set."""
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        self._no_device_lock(monkeypatch)
        with patch("c64_test_harness.backends.unified_manager.Ultimate64InstanceManager",
                   create=True), \
             patch("c64_test_harness.backends.unified_manager.Ultimate64Device", create=True):
            with pytest.raises(RuntimeError, match="DeviceLock"):
                UnifiedManager(backend="u64", u64_hosts=[HOST])

    @pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
    def test_the_documented_opt_out_does_not_raise_here(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        """Explicitly *off* is not "asked for it" — it is asked for it not
        to happen, which a host with no DeviceLock can honour trivially.
        Conflating the two made the documented opt-out raise."""
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, value)
        self._no_device_lock(monkeypatch)
        with patch("c64_test_harness.backends.unified_manager.Ultimate64InstanceManager",
                   create=True), \
             patch("c64_test_harness.backends.unified_manager.Ultimate64Device", create=True):
            mgr = UnifiedManager(backend="u64", u64_hosts=[HOST])
        assert mgr._baseline_on_entry is False

    def test_the_warnings_own_advice_is_followable(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The degrade WARNING tells the reader to set the switch to 0 to
        silence it.  Doing exactly that must not convert the warning into a
        RuntimeError — advice a caller cannot follow is worse than none."""
        self._no_device_lock(monkeypatch)
        with patch("c64_test_harness.backends.unified_manager.Ultimate64InstanceManager",
                   create=True), \
             patch("c64_test_harness.backends.unified_manager.Ultimate64Device", create=True):
            with caplog.at_level(logging.WARNING, logger=_MANAGER_LOGGER):
                UnifiedManager(backend="u64", u64_hosts=[HOST])
            advice = caplog.text
            assert f"{BASELINE_ON_ENTRY_ENV}=0" in advice
            monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "0")
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger=_MANAGER_LOGGER):
                mgr = UnifiedManager(backend="u64", u64_hosts=[HOST])
        assert mgr._baseline_on_entry is False
        assert caplog.text == "", "following the advice must also silence it"

    def test_explicit_false_without_the_lock_does_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._no_device_lock(monkeypatch)
        with patch("c64_test_harness.backends.unified_manager.Ultimate64InstanceManager",
                   create=True), \
             patch("c64_test_harness.backends.unified_manager.Ultimate64Device", create=True):
            mgr = UnifiedManager(backend="u64", u64_hosts=[HOST],
                                 baseline_on_entry=False)
        assert mgr._baseline_on_entry is False

    def test_the_inherited_default_degrades_to_off_with_a_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._no_device_lock(monkeypatch)
        with patch("c64_test_harness.backends.unified_manager.Ultimate64InstanceManager",
                   create=True), \
             patch("c64_test_harness.backends.unified_manager.Ultimate64Device", create=True):
            with caplog.at_level(logging.WARNING, logger=_MANAGER_LOGGER):
                mgr = UnifiedManager(backend="u64", u64_hosts=[HOST])
        assert mgr._baseline_on_entry is False, (
            "tri-state None must be decided to False here, not left to acquire"
        )
        assert "DeviceLock" in caplog.text
        assert BASELINE_ON_ENTRY_ENV in caplog.text, (
            "the warning must name the switch that turns it back on"
        )


# --------------------------------------------------------------------------- #
# The safety property the default rests on: no /Temp attachments              #
# --------------------------------------------------------------------------- #

class TestBodylessThroughout:
    """Every request the entry baseline makes is a GET or a bodyless PUT.

    The C64 Ultimate (fw 1.1.0) has no ``/Temp`` garbage collection: a
    body-carrying POST leaves a managed file behind and enough of them
    crash the firmware, recoverable only by a physical power-cycle at
    the bench.  Arming anything by default on that
    device is only safe if it costs zero attachments, so the claim is
    measured on the client's own counter.
    """

    def _wire_client(self) -> tuple[Ultimate64Client, list[tuple[str, str, bytes | None]], Any]:
        client = Ultimate64Client(
            HOST,
            write_mem_query_threshold=128,   # the leak-prone (C64U) grade
            warn_unlocked=False,
            temp_hygiene=True,               # armed, as it is on the C64U
        )
        wire: list[tuple[str, str, bytes | None]] = []

        def _uncounted(method, path, *, body=None, content_type=None, query=None):
            wire.append((method, path, body))
            if path == "/v1/configs":
                return 200, json.dumps(
                    {"categories": list(_FACTORY), "errors": []}
                ).encode()
            if path.endswith(":reset_to_default"):
                cat = _decode_category(path[len("/v1/configs/"):-len(":reset_to_default")])
                return 200, json.dumps({"reset": [cat], "errors": []}).encode()
            parts = path[len("/v1/configs/"):].split("/")
            cat = _decode_category(parts[0])
            if len(parts) == 1:
                return 200, json.dumps({cat: {
                    item: cur for item, (cur, _d) in _FACTORY[cat].items()
                }, "errors": []}).encode()
            item = _decode_category(parts[1])
            cur, default = _FACTORY[cat][item]
            item_map: dict[str, Any] = {"current": cur}
            if default is not None:
                item_map["default"] = default
                item_map["values"] = [default]
            else:
                item_map["presets"] = [""]
            return 200, json.dumps({cat: {item: item_map}, "errors": []}).encode()

        return client, wire, _uncounted

    def test_the_entry_baseline_creates_no_temp_attachment(self) -> None:
        client, wire, uncounted = self._wire_client()
        assert client.pending_temp_attachments == 0
        with patch.object(client, "_request_uncounted", side_effect=uncounted):
            report = apply_factory_baseline(client)
        assert report.ok
        assert wire, "sanity: the baseline did make requests"
        assert client.pending_temp_attachments == 0, (
            "the entry baseline must cost the C64 Ultimate nothing in /Temp; "
            f"counter says {client.pending_temp_attachments} after "
            f"{len(wire)} requests"
        )

    def test_no_request_it_makes_carries_a_body(self) -> None:
        client, wire, uncounted = self._wire_client()
        with patch.object(client, "_request_uncounted", side_effect=uncounted):
            apply_factory_baseline(client)
        with_body = [(m, p) for m, p, b in wire if b]
        assert with_body == [], f"body-carrying requests on the entry path: {with_body}"

    def test_it_issues_no_post_at_all(self) -> None:
        """A POST route binds the firmware's attachment writer; a PUT
        binds NULL.  The entry path uses GET and PUT only."""
        client, wire, uncounted = self._wire_client()
        with patch.object(client, "_request_uncounted", side_effect=uncounted):
            apply_factory_baseline(client)
        methods = {m for m, _p, _b in wire}
        assert methods == {"GET", "PUT"}, f"unexpected methods on the entry path: {methods}"

    def test_a_hypothetical_post_would_be_counted(self) -> None:
        """Positive control for the instrument: the counter is live on this
        client, so a zero above is evidence and not a dead gauge."""
        client, _wire, uncounted = self._wire_client()
        with patch.object(client, "_request_uncounted", side_effect=uncounted):
            client._request("POST", "/v1/configs", body=b"{}",
                            content_type="application/json")
        assert client.pending_temp_attachments == 1


# --------------------------------------------------------------------------- #
# Ethernet Settings: the reason, corrected                                     #
# --------------------------------------------------------------------------- #

class TestEthernetReason:
    """Measured on the bench U64E, 2026-09-10: ``Use DHCP`` is ``Enabled``
    and all five items already equal their defaults, so a reset of the
    category changes no value at all.  The static fields are unused
    factory values; the stranding claim was wrong.  The category stays
    never-touch for the accurate reason: the network stores re-effectuate,
    so a reset re-applies config to the live stack and can bounce the
    interface the device is reached over."""

    def test_the_category_is_still_never_touched(self) -> None:
        assert "Ethernet Settings" in BASELINE_NEVER_TOUCH
        assert "Ethernet Settings" not in BASELINE_CATEGORIES

class TestTheMarkerScanIsNotANetworkFilter:
    """Measured against the live validator, 2026-09-11.  The marker list is
    a spelling guard for the three never-touch names; it is not a network
    detector, and the module must not claim otherwise."""

    #: Plausibly network-named stores the validator accepts today.  This is
    #: a characterization, not a wish: it fails if the marker list silently
    #: widens, which would be a behaviour change deserving its own review.
    ACCEPTED_NETWORK_ISH = (
        "LAN Settings", "IP Configuration", "TCP/IP", "Wireless",
        "ESP32 Settings", "Modem Settings",
    )

    @pytest.mark.parametrize("name", ACCEPTED_NETWORK_ISH)
    def test_a_network_named_store_is_not_caught_by_the_markers(
        self, name: str
    ) -> None:
        from c64_test_harness.backends.ultimate64_baseline import _validate_categories

        assert _validate_categories((name,)) == (name,), (
            f"{name!r} is now refused — if that is intended, the note on "
            f"_EXCLUDED_MARKERS saying this is only a spelling guard needs "
            f"rewriting too"
        )

    @pytest.mark.parametrize("name", [
        "Ethernet Settings", "WiFi settings", "Network Settings",
        "ethernet settings", "ETHERNET SETTINGS", "Ethernet Settings 2",
        "WiFi Client Settings", "Wi-Fi Settings",
    ])
    def test_the_three_named_stores_and_their_near_misses_are_refused(
        self, name: str
    ) -> None:
        from c64_test_harness.backends.ultimate64_baseline import _validate_categories

        with pytest.raises(ValueError):
            _validate_categories((name,))

class TestDocumentedBoundaries:
    def test_the_client_call_bypasses_the_never_touch_list(self) -> None:
        """Stated, not fixed: the guard lives in apply_factory_baseline, so
        a direct client call can reset a never-touch store.  Pinned so the
        claim in the module docstring stays true of the code."""
        client = Ultimate64Client(HOST, write_mem_query_threshold=128,
                                  warn_unlocked=False)
        sent: list[tuple[str, str]] = []

        def _uncounted(method, path, *, body=None, content_type=None, query=None):
            sent.append((method, path))
            return 200, b'{"reset": ["Ethernet Settings"], "errors": []}'

        with patch.object(client, "_request_uncounted", side_effect=_uncounted):
            client.reset_config_category_to_default("Ethernet Settings")
        assert sent and "Ethernet" in sent[0][1], (
            "if the client ever gains its own guard, the docstring boundary "
            "note must be updated with it"
        )
        # ... while the module-level entry point refuses the same name.
        with pytest.raises(ValueError):
            apply_factory_baseline(FakeBaselineU64(),
                                   categories=("Ethernet Settings",))

class TestTheDefaultResetNeverReachesANeverTouchStore:
    """Safety: whatever the generation, the default entry reset must not
    read, request or change a ``BASELINE_NEVER_TOUCH`` store (the network
    stores re-effectuate onto the live link; #533 made this the C64
    Ultimate's default too)."""

    @pytest.mark.parametrize("generation", ["ultimate", "cbm"])
    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_the_default_entry_reset_leaves_the_network_stores_alone(
        self, MockDeviceLock: MagicMock, generation: str
    ) -> None:
        """Safety (#533): with the C64 Ultimate defaulting on, an acquire on
        either line resets the covered stores and **nothing** in
        ``BASELINE_NEVER_TOUCH`` -- no request names one, and each reads
        byte-identical afterwards.  Fails if a never-touch store ever
        joins the covered set (``apply_factory_baseline`` would then
        refuse the default list, or reset the store)."""
        MockDeviceLock.return_value = MagicMock()
        client = _graded(FakeBaselineU64(drift={
            "Ethernet Settings": {"Use DHCP": "Disabled"},
            "Network Settings": {"Ultimate DMA Service": "Disabled"},
            "WiFi settings": {"WiFi": "Disabled"},
            **_DRIFT,
        }), generation)
        kept = {c: dict(client.state[c]) for c in BASELINE_NEVER_TOUCH
                if c in client.state}
        assert {"Ethernet Settings", "Network Settings", "WiFi settings"} <= set(kept)
        inner = MagicMock()
        inner.acquire.return_value = _mock_instance(client)
        _LockedU64Manager(inner, baseline_on_entry=None).acquire()
        assert client.mismatches() == {}, "the covered stores were reset"
        assert not {c for _k, c in client.requests} & set(BASELINE_NEVER_TOUCH)
        assert not {c for c, _i in client.gets} & set(BASELINE_NEVER_TOUCH)
        assert {c: dict(client.state[c]) for c in kept} == kept


class TestStaticAddressIsOutOfScopeForTests:
    """Scope rule, pinned rather than written down: a test must not
    configure a static address on the device.  Nothing in the tree may
    write an ``Ethernet Settings`` or WiFi item.

    ``Network Settings`` is deliberately **not** on this list even though
    it is never-touch for the entry baseline: it carries service flags
    rather than addresses, and the ``/Temp`` hygiene pass legitimately
    writes ``FTP File Service`` there
    (``ultimate64_client.py``, ``_run_temp_hygiene``).  The rule the owner
    set is about addressing the device, not about the store list.
    """

    _WRITERS = {"set_config_item", "set_config_items", "set_config_items_batch"}
    _FORBIDDEN = {"ethernet settings", "wifi settings"}

    def _offenders(
        self, root: Path, forbidden: set[str] | None = None
    ) -> tuple[list[str], list[str]]:
        """``(offenders, files_parsed)``.

        The second element exists because the first cannot distinguish "no
        violations" from "scanned nothing": ``rglob`` on a path that does
        not exist yields no files and returns a clean ``[]``.  An earlier
        version asserted only on the offenders and its positive control
        planted the violation in ``tmp_path``, so the whole class passed
        with ``_REPO`` pointed at ``/nonexistent/typo/repo`` -- green while
        blind.  Callers must assert on what was parsed.
        """
        forbidden = self._FORBIDDEN if forbidden is None else forbidden
        found: list[str] = []
        parsed: list[str] = []
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(), filename=str(path))
            parsed.append(path.name)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                if name not in self._WRITERS or not node.args:
                    continue
                first = node.args[0]
                if (isinstance(first, ast.Constant) and isinstance(first.value, str)
                        and first.value.lower() in forbidden):
                    where = path.relative_to(root)
                    found.append(f"{where}:{node.lineno} -> {first.value!r}")
        return found, parsed

    # (root, a file that must be among those parsed) — names the target so a
    # mistyped or moved root fails loudly instead of scanning an empty set.
    _ROOTS = [
        ("tests", "test_entry_baseline_default_on.py"),
        ("src", "ultimate64_baseline.py"),
    ]

    @pytest.mark.parametrize("root_name,sentinel", _ROOTS)
    def test_the_scan_actually_reaches_the_tree(
        self, root_name: str, sentinel: str
    ) -> None:
        """Vacuity guard: prove the root resolved and was walked."""
        _offenders, parsed = self._offenders(_REPO / root_name)
        assert len(parsed) > 50, (
            f"{root_name}/ yielded only {len(parsed)} files — the root did "
            f"not resolve, so every scan below is vacuously green"
        )
        assert sentinel in parsed, f"{sentinel} was not parsed under {root_name}/"

    @pytest.mark.parametrize("root_name,_sentinel", _ROOTS)
    def test_the_scan_fires_on_a_real_write_in_the_real_tree(
        self, root_name: str, _sentinel: str
    ) -> None:
        """Positive control **against the target**, not a synthetic copy.

        ``Network Settings`` is deliberately not forbidden (see the class
        docstring), and both roots really do write it — the ``/Temp``
        hygiene pass enables FTP File Service, and a test exercises that.
        Pointing the matcher at it must therefore produce hits from the
        real tree; if it does not, the scan is not seeing this tree.
        """
        offenders, _parsed = self._offenders(
            _REPO / root_name, forbidden={"network settings"}
        )
        assert offenders, (
            f"the scan found no 'Network Settings' write under {root_name}/, "
            f"but the harness and its tests both contain one — the scan is "
            f"not looking at the real tree"
        )

    def test_no_test_configures_a_static_address(self) -> None:
        offenders, parsed = self._offenders(_REPO / "tests")
        assert parsed, "vacuity: nothing scanned"
        assert offenders == [], (
            "tests must not configure a static address: the Ethernet/WiFi "
            "stores re-effectuate, so the write lands on the live stack the "
            f"device is reached over — {offenders}"
        )

    def test_no_harness_module_configures_a_static_address(self) -> None:
        offenders, parsed = self._offenders(_REPO / "src")
        assert parsed, "vacuity: nothing scanned"
        assert offenders == [], f"harness addresses the device: {offenders}"

    def test_the_matcher_recognises_the_call_shape(self, tmp_path: Path) -> None:
        """Unit-level: the matcher itself.  This proves nothing about the
        real roots — see the two tests above for that."""
        (tmp_path / "bad.py").write_text(
            'client.set_config_item("Ethernet Settings", "IP Address", "10.0.0.9")\n'
        )
        offenders, parsed = self._offenders(tmp_path)
        assert offenders, "the matcher must catch a real write"
        assert parsed == ["bad.py"]


@pytest.fixture(autouse=True)
def _empty_temp_over_ftp(monkeypatch):
    """#511: a leak-prone client sweeps ``/Temp`` before its first POST;
    answer with an empty ``/Temp`` rather than dial the fake host's FTP
    port."""
    import fake_temp_ftp

    fake_temp_ftp.install(monkeypatch)
