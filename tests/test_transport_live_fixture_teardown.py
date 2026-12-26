"""``test_ultimate64_transport_live``'s fixtures, driven offline with fakes (#276).

The module's ``transport`` teardown used to be a bare post-``yield``
sequence: an exception arriving at the ``yield`` (``generator.throw``, a
``GeneratorExit`` from ``close()``) skipped ``set_speed(1)``, ``t.close()``
and ``lock.release()`` alike, and a raising ``close()`` orphaned the
``DeviceLock``.  This pins the repaired shape without a device:

* every teardown step is attempted whatever arrives at the ``yield``, and
  the lock is released **last**, even when a step raises;
* a failed restore is reported (raised after the lock is released), not
  swallowed;
* the CPU-speed tests reconcile at **entry** through the merged mechanism
  -- ``resolve_baseline_on_entry`` plus ``apply_factory_baseline`` -- which
  runs on the generations the manager defaults on (``ultimate`` and ``cbm``,
  #675), honours the env opt-out, and **never** runs on an unidentified
  device, not even when ``U64_BASELINE_ON_ENTRY=1`` asks;
* every test in the module that writes CPU speed requests that fixture;
* its exit restore puts **both** ``CPU Speed`` and ``Turbo Control`` back to
  the ``default`` each reported at entry (#360 -- ``set_speed(1)`` alone left
  ``CPU Speed`` at the last test's value);
* that exit is one ``restore_speed_defaults(client, defaults=<the entry read>)``
  call (#370): it reads nothing, writes exactly the values validated at entry,
  and a failed PUT surfaces as the module's teardown ``RuntimeError`` whose
  ``__cause__`` is the helper's ``Ultimate64RestoreError`` naming each item.

The fixture bodies are lifted from the module source (decorators stripped)
and executed in a private copy of the module's namespace, so the fakes
patched onto that copy are what they see.  pytest's fixture wrapper is not
used (#314), and the same extraction runs against any revision of the
module, which is how the red run against the pre-#276 module was taken.
"""
from __future__ import annotations

import ast
import importlib.util
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from c64_test_harness import BASELINE_ON_ENTRY_ENV
from c64_test_harness.backends.ultimate64_baseline import (
    BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION,
)
from c64_test_harness.backends.ultimate64_client import Ultimate64Error
from c64_test_harness.backends.ultimate64_helpers import Ultimate64RestoreError

MODULE_PATH = Path(__file__).parent / "test_ultimate64_transport_live.py"


# --------------------------------------------------------------------------- #
# Harness                                                                     #
# --------------------------------------------------------------------------- #

def _load_module():
    spec = importlib.util.spec_from_file_location(
        "_teardown_probe_transport_live", MODULE_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fixture_body(module, name: str):
    """The module-level fixture *name* as a plain generator function."""
    tree = ast.parse(MODULE_PATH.read_text(), filename=str(MODULE_PATH))
    found = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == name
    ]
    if not found:
        pytest.fail(f"{MODULE_PATH.name} defines no module-level fixture {name!r}")
    fn = found[0]
    fn.decorator_list = []
    fn.returns = None
    code = compile(
        ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])),
        str(MODULE_PATH), "exec",
    )
    exec(code, module.__dict__)  # noqa: S102 -- the module's own source
    return module.__dict__[name]


class _FakeLock:
    def __init__(
        self, journal: list, host: str, *, allow_nested: bool = False,
        outer_claim: bool = False,
    ) -> None:
        self.journal = journal
        # A lock shell already holds the device: only an ``allow_nested``
        # acquirer joins it (#661); a plain one queues behind its own parent.
        self.blocked = outer_claim and not allow_nested
        journal.append(("lock", host))

    def acquire(self, timeout=None, **_kw) -> bool:
        self.journal.append("acquire")
        return not self.blocked

    def release(self) -> None:
        self.journal.append("release")


#: The fake device's ``U64 Specific Settings`` store.  The defaults are
#: deliberately NOT the factory ``" 1"``/``"Off"``, and the entry currents
#: differ from both, so a restore that hardcodes 1 MHz, writes ``current``
#: back, or skips an item cannot produce the expected end state (#360).
_FAKE_DEFAULTS = {"CPU Speed": " 3", "Turbo Control": "U64 Turbo Registers"}
_FAKE_ENTRY = {"CPU Speed": " 8", "Turbo Control": "Manual"}


class _FakeClient:
    def __init__(self, generation, journal: list | None = None) -> None:
        self._generation = generation
        self.journal = journal if journal is not None else []
        self.fail_items: set[str] = set()
        self.fail_gets = False
        self.store = {
            item: {"current": _FAKE_ENTRY[item], "default": _FAKE_DEFAULTS[item]}
            for item in _FAKE_DEFAULTS
        }

    def get_config_item(self, category, item):
        assert category == "U64 Specific Settings"
        if self.fail_gets:
            raise RuntimeError(f"GET {item} failed (injected)")
        return dict(self.store[item])

    def set_config_item(self, category, item, value) -> None:
        assert category == "U64 Specific Settings"
        self.journal.append(("config", item, value))
        if item in self.fail_items:
            raise RuntimeError(f"PUT {item} failed")
        self.store[item]["current"] = value

    @property
    def capabilities(self):
        if isinstance(self._generation, BaseException):
            raise self._generation
        return SimpleNamespace(generation=self._generation)


class _FakeTransport:
    def __init__(self, journal: list) -> None:
        self.journal = journal
        self.fail_close = False
        self.fail_speed = False
        self.client = _FakeClient("ultimate", journal)

    def close(self) -> None:
        self.journal.append("close")
        if self.fail_close:
            raise RuntimeError("close failed")

    def set_speed(self, multiplier) -> None:
        self.journal.append(("set_speed", multiplier))
        if self.fail_speed:
            raise RuntimeError("set_speed failed")
        # What Ultimate64Transport.set_speed does to the store: 1 writes only
        # Turbo Control, N writes CPU Speed then Turbo Control (#360).
        store = self.client.store
        if multiplier == 1:
            store["Turbo Control"]["current"] = "Off"
        else:
            store["CPU Speed"]["current"] = f"{multiplier:>2}"
            store["Turbo Control"]["current"] = "Manual"


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    for var in (BASELINE_ON_ENTRY_ENV, "C64TEST_" + BASELINE_ON_ENTRY_ENV):
        monkeypatch.delenv(var, raising=False)
    module = _load_module()
    journal: list = []
    state = SimpleNamespace(
        module=module,
        journal=journal,
        transport=_FakeTransport(journal),
        construct_error=None,
        outer_claim=False,
        generators=[],
    )

    def make_transport(**_kw):
        journal.append("construct")
        if state.construct_error is not None:
            raise state.construct_error
        return state.transport

    def fake_baseline(client, **_kw):
        journal.append("baseline")
        # What apply_factory_baseline does to the owned items: current ==
        # default.  Without this the fake starts every run drifted, and a
        # restore of only the items drifted at entry survives (#364 N6).
        for entry in getattr(client, "store", {}).values():
            if "default" in entry:
                entry["current"] = entry["default"]
        return SimpleNamespace(summary=lambda: "fake", drifted_items=lambda: [])

    module.DeviceLock = lambda host, **kw: _FakeLock(
        journal, host, outer_claim=state.outer_claim, **kw
    )
    module.Ultimate64Transport = make_transport
    module.apply_factory_baseline = fake_baseline
    module._HOST = "device-under-test"
    module._PW = None
    module._ALLOW_MUTATE = True
    return state


def _after(journal: list, mark: int) -> list:
    return journal[mark:]


#: The exit restore, as the journal records it.
_RESTORE = [
    ("config", "CPU Speed", _FAKE_DEFAULTS["CPU Speed"]),
    ("config", "Turbo Control", _FAKE_DEFAULTS["Turbo Control"]),
]


# --------------------------------------------------------------------------- #
# transport: lock, construct, close, release                                  #
# --------------------------------------------------------------------------- #

class TestTransportFixture:
    def _gen(self, probe):
        return _fixture_body(probe.module, "transport")()

    def test_it_joins_a_lock_shell_that_already_holds_the_device(self, probe) -> None:
        probe.outer_claim = True
        try:
            got = next(self._gen(probe))
        except pytest.skip.Exception as exc:
            pytest.fail(f"queued behind the outer holder: {exc}")
        assert got is probe.transport

    def test_normal_exit_closes_and_releases_the_lock_last(self, probe) -> None:
        gen = self._gen(probe)
        assert next(gen) is probe.transport
        with pytest.raises(StopIteration):
            next(gen)
        assert "close" in probe.journal
        assert probe.journal[-1] == "release"

    def test_an_exception_at_the_yield_still_closes_and_releases(self, probe) -> None:
        gen = self._gen(probe)
        next(gen)
        mark = len(probe.journal)
        with pytest.raises(RuntimeError, match="test body"):
            gen.throw(RuntimeError("test body"))
        assert _after(probe.journal, mark) == ["close", "release"]

    def test_generator_close_still_closes_and_releases(self, probe) -> None:
        gen = self._gen(probe)
        next(gen)
        mark = len(probe.journal)
        gen.close()
        assert _after(probe.journal, mark) == ["close", "release"]

    def test_a_raising_close_still_releases_and_is_reported(self, probe) -> None:
        probe.transport.fail_close = True
        gen = self._gen(probe)
        next(gen)
        mark = len(probe.journal)
        with pytest.raises(RuntimeError, match="close failed"):
            next(gen)
        assert _after(probe.journal, mark) == ["close", "release"]

    def test_a_raising_constructor_still_releases_the_lock(self, probe) -> None:
        probe.construct_error = OSError("unreachable host")
        gen = self._gen(probe)
        with pytest.raises(OSError, match="unreachable host"):
            next(gen)
        assert probe.journal[-1] == "release"


# --------------------------------------------------------------------------- #
# speed_baseline: gate, entry reconciliation, restore to default             #
# --------------------------------------------------------------------------- #

class TestSpeedFixture:
    def _gen(self, probe):
        gen = _fixture_body(probe.module, "speed_baseline")(probe.transport)
        # Keep it referenced: a dropped generator is closed by the garbage
        # collector, and that close runs the exit restore before the assert.
        probe.generators.append(gen)
        return gen

    def test_skips_without_the_mutate_gate_and_writes_nothing(self, probe) -> None:
        probe.module._ALLOW_MUTATE = False
        with pytest.raises(pytest.skip.Exception):
            next(self._gen(probe))
        assert not any(
            e == "baseline"
            or (isinstance(e, tuple) and e[0] in ("set_speed", "config"))
            for e in probe.journal
        )

    def test_the_ultimate_line_reconciles_then_sets_1_mhz(self, probe) -> None:
        next(self._gen(probe))
        assert probe.journal == ["baseline", ("set_speed", 1)]

    @pytest.mark.parametrize("env", [None, "1"])
    def test_a_cbm_device_is_reset_at_entry_like_the_manager(
        self, probe, monkeypatch, caplog, env
    ) -> None:
        """#675: the manager defaults the entry reset on for ``cbm`` (#533)."""
        if env is not None:
            monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, env)
        probe.transport.client = _FakeClient("cbm", probe.journal)
        with caplog.at_level(logging.WARNING):
            next(self._gen(probe))
        assert probe.journal == ["baseline", ("set_speed", 1)]
        assert not [r for r in caplog.records if "REFUSED" in r.getMessage()]

    @pytest.mark.parametrize("env", [None, "1"])
    @pytest.mark.parametrize("generation", ["unknown", None, "a-future-line"])
    def test_an_unidentified_device_is_never_reset_at_entry(
        self, probe, monkeypatch, caplog, generation, env
    ) -> None:
        if env is not None:
            monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, env)
        probe.transport.client = _FakeClient(generation, probe.journal)
        with caplog.at_level(logging.INFO):
            next(self._gen(probe))
        assert probe.journal == [("set_speed", 1)]
        if env == "1":  # asked for and refused: a WARNING naming the grade
            graded = generation if isinstance(generation, str) else "unknown"
            refused = [
                r for r in caplog.records if "REFUSED" in r.getMessage()
            ]
            assert [r.levelno for r in refused] == [logging.WARNING]
            assert f"generation={graded}" in refused[0].getMessage()

    @pytest.mark.parametrize("env", [None, "1"])
    def test_an_unreadable_generation_is_never_reset_at_entry(
        self, probe, monkeypatch, env
    ) -> None:
        if env is not None:
            monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, env)
        probe.transport.client = _FakeClient(
            TimeoutError("probe timed out"), probe.journal
        )
        next(self._gen(probe))
        assert probe.journal == [("set_speed", 1)]

    @pytest.mark.parametrize("name", [BASELINE_ON_ENTRY_ENV, "C64TEST_" + BASELINE_ON_ENTRY_ENV])
    @pytest.mark.parametrize("generation", ["ultimate", "cbm"])
    def test_the_env_opt_out_skips_the_reset(
        self, probe, monkeypatch, generation, name
    ) -> None:
        monkeypatch.setenv(name, "0")
        probe.transport.client = _FakeClient(generation, probe.journal)
        next(self._gen(probe))
        assert probe.journal == [("set_speed", 1)]

    def test_the_grades_reset_are_the_managers_table(self, probe, monkeypatch) -> None:
        """#675: the fixture reads the manager's per-generation default, so a
        change there reaches it -- even with the env var asking."""
        monkeypatch.setitem(BASELINE_ON_ENTRY_DEFAULT_BY_GENERATION, "cbm", False)
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        probe.transport.client = _FakeClient("cbm", probe.journal)
        next(self._gen(probe))
        assert probe.journal == [("set_speed", 1)]

    def test_an_exception_at_the_yield_still_restores_both_items(self, probe) -> None:
        gen = self._gen(probe)
        next(gen)
        mark = len(probe.journal)
        with pytest.raises(RuntimeError, match="test body"):
            gen.throw(RuntimeError("test body"))
        assert _after(probe.journal, mark) == _RESTORE

    def test_a_failed_restore_is_reported_not_swallowed(self, probe) -> None:
        gen = self._gen(probe)
        next(gen)
        probe.transport.client.fail_items = {"CPU Speed"}
        with pytest.raises(RuntimeError, match="PUT CPU Speed failed") as info:
            next(gen)
        # #370: the helper's error, naming each failed item, is the cause.
        assert isinstance(info.value.__cause__, Ultimate64RestoreError)
        assert set(info.value.__cause__.failures) == {"CPU Speed"}

    def test_the_exit_restore_reads_nothing(self, probe) -> None:
        """#370: the defaults were read and validated at entry; exit only writes,
        so the restore still goes out when a read would fail by then."""
        gen = self._gen(probe)
        next(gen)
        probe.transport.client.fail_gets = True
        mark = len(probe.journal)
        with pytest.raises(StopIteration):
            next(gen)
        assert _after(probe.journal, mark) == _RESTORE

    def test_the_exit_writes_the_values_validated_at_entry(self, probe) -> None:
        """#370: exactly what was read at entry is written, not a second read."""
        gen = self._gen(probe)
        next(gen)
        store = probe.transport.client.store
        store["CPU Speed"]["default"] = " 9"
        store["Turbo Control"]["default"] = "Off"
        mark = len(probe.journal)
        with pytest.raises(StopIteration):
            next(gen)
        assert _after(probe.journal, mark) == _RESTORE

    def test_the_exit_is_one_helper_call_with_the_entry_defaults(self, probe) -> None:
        calls: list = []

        def recorder(client, **kwargs):
            calls.append((client, kwargs))
            return dict(kwargs.get("defaults") or {})

        probe.module.restore_speed_defaults = recorder
        gen = self._gen(probe)
        next(gen)
        with pytest.raises(StopIteration):
            next(gen)
        assert calls == [(probe.transport.client, {"defaults": _FAKE_DEFAULTS})]

    def test_a_failed_cpu_speed_put_still_restores_turbo_control(self, probe) -> None:
        gen = self._gen(probe)
        next(gen)
        probe.transport.client.fail_items = {"CPU Speed"}
        mark = len(probe.journal)
        with pytest.raises(RuntimeError):
            next(gen)
        assert _after(probe.journal, mark) == _RESTORE
        assert probe.transport.client.store["Turbo Control"]["current"] == (
            _FAKE_DEFAULTS["Turbo Control"]
        )


# --------------------------------------------------------------------------- #
# #360: after a speed test, both owned items are back at their default        #
# --------------------------------------------------------------------------- #

class TestSpeedRestoreEndsAtDefault:
    def test_fake_defaults_are_not_what_the_old_restore_leaves(self) -> None:
        """Guard the fixture of this class: its expectations must be falsifiable."""
        assert _FAKE_DEFAULTS["CPU Speed"] not in (" 1", _FAKE_ENTRY["CPU Speed"], " 8")
        assert _FAKE_DEFAULTS["Turbo Control"] not in ("Off", _FAKE_ENTRY["Turbo Control"])

    @pytest.mark.parametrize("generation", ["ultimate", "cbm", "unknown"])
    def test_a_speed_test_leaves_current_equal_to_default(self, probe, generation) -> None:
        client = _FakeClient(generation, probe.journal)
        probe.transport.client = client
        gen = _fixture_body(probe.module, "speed_baseline")(probe.transport)
        probe.generators.append(gen)
        t = next(gen)
        t.set_speed(8)  # what TestSetSpeed does between entry and exit
        assert client.store["CPU Speed"]["current"] == " 8"
        mark = len(probe.journal)
        with pytest.raises(StopIteration):
            next(gen)
        assert _after(probe.journal, mark) == _RESTORE
        assert {i: e["current"] for i, e in client.store.items()} == _FAKE_DEFAULTS

    @pytest.mark.parametrize("generation", ["ultimate", "cbm"])
    def test_a_clean_entry_is_still_restored_after_a_speed_test(
        self, probe, generation
    ) -> None:
        """#364 N6 -- #360's real U64E path.  The entry baseline leaves
        ``current == default``, the speed tests then drift ``CPU Speed``; a
        restore limited to the items drifted at entry would write nothing."""
        client = _FakeClient(generation, probe.journal)
        for entry in client.store.values():  # clean at entry on every path
            entry["current"] = entry["default"]
        probe.transport.client = client
        gen = _fixture_body(probe.module, "speed_baseline")(probe.transport)
        probe.generators.append(gen)
        t = next(gen)
        assert client.store["CPU Speed"]["current"] == _FAKE_DEFAULTS["CPU Speed"]
        t.set_speed(8)
        mark = len(probe.journal)
        with pytest.raises(StopIteration):
            next(gen)
        assert _after(probe.journal, mark) == _RESTORE
        assert {i: e["current"] for i, e in client.store.items()} == _FAKE_DEFAULTS

    @pytest.mark.parametrize("breakage", ["missing", "empty"])
    def test_a_map_without_a_default_refuses_to_start(self, probe, breakage) -> None:
        entry = probe.transport.client.store["CPU Speed"]
        if breakage == "missing":
            del entry["default"]
        else:
            entry["default"] = ""  # #364 N3: "" is not a restorable default
        gen = _fixture_body(probe.module, "speed_baseline")(probe.transport)
        probe.generators.append(gen)
        with pytest.raises(RuntimeError, match="no default"):
            next(gen)
        assert ("set_speed", 1) not in probe.journal
        assert not any(isinstance(e, tuple) and e[0] == "config" for e in probe.journal)

    def test_a_drifted_entry_warns_that_exit_writes_the_default(
        self, probe, caplog
    ) -> None:
        """#364 N4: with the entry reset skipped, drift is only visible in
        this WARNING -- which must say what exit will do."""
        probe.transport.client = _FakeClient("unknown", probe.journal)
        gen = _fixture_body(probe.module, "speed_baseline")(probe.transport)
        probe.generators.append(gen)
        with caplog.at_level(logging.WARNING):
            next(gen)
        drift = [
            r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and "drifted at entry" in r.getMessage()
        ]
        assert len(drift) == 2, drift
        for item, message in zip(("CPU Speed", "Turbo Control"), drift):
            assert f"U64 Specific Settings / {item} drifted at entry" in message
            assert repr(_FAKE_ENTRY[item]) in message
            assert repr(_FAKE_DEFAULTS[item]) in message
            assert "will be written to its default at exit" in message

    def test_a_clean_entry_does_not_warn(self, probe, caplog) -> None:
        gen = _fixture_body(probe.module, "speed_baseline")(probe.transport)
        probe.generators.append(gen)
        with caplog.at_level(logging.WARNING):
            next(gen)  # generation "ultimate": the fake baseline cleans the store
        assert not [r for r in caplog.records if "drifted at entry" in r.getMessage()]


# --------------------------------------------------------------------------- #
# Both fixtures together, as pytest finalises them                            #
# --------------------------------------------------------------------------- #

def test_an_exception_reaches_every_restore_and_the_lock_is_released_last(probe) -> None:
    outer = _fixture_body(probe.module, "transport")()
    t = next(outer)
    inner = _fixture_body(probe.module, "speed_baseline")(t)
    next(inner)
    mark = len(probe.journal)
    boom = RuntimeError("killed mid-test")
    with pytest.raises(RuntimeError, match="killed mid-test"):
        inner.throw(boom)
    with pytest.raises(RuntimeError, match="killed mid-test"):
        outer.throw(boom)
    assert _after(probe.journal, mark) == [*_RESTORE, "close", "release"]


def test_a_failing_restore_does_not_skip_close_or_release(probe) -> None:
    outer = _fixture_body(probe.module, "transport")()
    t = next(outer)
    inner = _fixture_body(probe.module, "speed_baseline")(t)
    next(inner)
    probe.transport.client.fail_items = {"CPU Speed", "Turbo Control"}
    mark = len(probe.journal)
    with pytest.raises(RuntimeError, match="PUT CPU Speed failed") as info:
        next(inner)
    assert isinstance(info.value.__cause__, Ultimate64RestoreError)
    assert set(info.value.__cause__.failures) == {"CPU Speed", "Turbo Control"}
    with pytest.raises(StopIteration):
        next(outer)
    assert _after(probe.journal, mark) == [*_RESTORE, "close", "release"]


# --------------------------------------------------------------------------- #
# Structure: every CPU-speed-writing test requests speed_baseline             #
# --------------------------------------------------------------------------- #

def _usefixtures(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for dec in getattr(node, "decorator_list", []):
        if (
            isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and dec.func.attr == "usefixtures"
        ):
            names.update(
                a.value for a in dec.args
                if isinstance(a, ast.Constant) and isinstance(a.value, str)
            )
    return names


def speed_writers_without_the_fixture(source: str) -> tuple[list[str], int]:
    """(offending test names, number of speed-writing tests seen)."""
    tree = ast.parse(source)
    offenders: list[str] = []
    seen = 0

    def visit(node: ast.AST, inherited: set[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, inherited | _usefixtures(child))
            elif isinstance(child, ast.FunctionDef) and child.name.startswith("test"):
                writes = any(
                    isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Attribute)
                    and c.func.attr == "set_speed"
                    for c in ast.walk(child)
                )
                if not writes:
                    continue
                nonlocal seen
                seen += 1
                params = {a.arg for a in child.args.args}
                if "speed_baseline" not in (inherited | _usefixtures(child) | params):
                    offenders.append(child.name)

    visit(tree, set())
    return offenders, seen


def test_every_cpu_speed_test_requests_the_speed_fixture() -> None:
    offenders, seen = speed_writers_without_the_fixture(MODULE_PATH.read_text())
    assert seen >= 9, f"only {seen} speed-writing tests found; the scan is broken"
    assert not offenders, (
        "these tests write CPU speed without requesting speed_baseline, so "
        "they get neither entry reconciliation nor the exit restore: "
        + ", ".join(offenders)
    )


def test_the_structure_scan_can_fail() -> None:
    source = (
        "import pytest\n"
        "@pytest.mark.usefixtures('speed_baseline')\n"
        "class TestA:\n"
        "    def test_ok(self, transport):\n        transport.set_speed(4)\n"
        "class TestB:\n"
        "    def test_bad(self, transport):\n        transport.set_speed(4)\n"
        "    @pytest.mark.usefixtures('speed_baseline')\n"
        "    def test_marked(self, transport):\n        transport.set_speed(4)\n"
        "def test_param(speed_baseline, transport):\n    transport.set_speed(2)\n"
        "def test_read_only(transport):\n    transport.get_speed()\n"
    )
    assert speed_writers_without_the_fixture(source) == (["test_bad"], 4)


# --------------------------------------------------------------------------- #
# Which rejected stream starts the framebuffer test skips (#693)              #
# --------------------------------------------------------------------------- #

_RESOLVE_BODY = '{ "errors" : [ "Network Host Resolve Error" ] }'
_NO_INTERFACE_BODY = '{ "errors" : [ "No Operational Network Interface" ] }'


@pytest.mark.parametrize(
    "status, body, skips",
    [
        (404, _RESOLVE_BODY, True),
        (500, _NO_INTERFACE_BODY, True),
        (404, '{ "errors" : [ "Not Found" ] }', False),
        (404, None, False),
        (403, _RESOLVE_BODY, False),
        (503, _RESOLVE_BODY, False),
    ],
)
def test_framebuffer_test_skips_only_the_known_stream_rejections(
    status, body, skips
) -> None:
    error = Ultimate64Error(
        f"PUT video:start returned HTTP {status}: {body}",
        status=status, body=body,
    )

    def read_framebuffer(*, timeout):
        raise error

    live = _load_module()
    skipped = raised = None
    # Caught by hand: a wrong skip left to propagate would report this test
    # as skipped, not failed.
    try:
        live.test_read_framebuffer_returns_one_frame(
            SimpleNamespace(read_framebuffer=read_framebuffer)
        )
    except pytest.skip.Exception as exc:
        skipped = str(exc)
    except Ultimate64Error as exc:
        raised = exc

    if skips:
        assert raised is None
        assert skipped is not None and str(error) in skipped
        if status == 404:
            assert "#693" in skipped
    else:
        assert skipped is None
        assert raised is error
