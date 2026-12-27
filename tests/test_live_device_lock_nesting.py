"""Every ``DeviceLock`` built in a device-driving test module must nest.

``allow_nested`` is a property of the *acquirer*, not of the holder, so a
plain ``DeviceLock(host)`` queues behind a hold that is already its own --
a wait nothing in the waiter can end.  Two holds can be there first:

* at function time, the one ``tests/conftest.py``'s autouse
  ``device_lock_guard`` takes on the same thread for every live test when
  ``U64_HOST`` is set (issue #273 class 2);
* at any time, the one of a lock shell the run is a child of
  (``docs/device_locking.md`` section "Lock shells").  A module-scoped
  fixture runs before the guard and still queues behind its parent process
  (issues #661 and #692).

So the check covers every ``DeviceLock(...)`` call in a module that drives
a device (``conftest.drives_a_device_file``: every ``*_live.py`` module and
any other that reads ``U64_HOST`` without supplying its own) -- fixtures of
any scope, helpers, test bodies and module level -- structurally, without a
device.  A module that must not nest would need an exemption written here;
none does today.

It also pins part of the second half — a live test that cannot take the
device lock must **fail**, not skip.  ``test_sid_u64_live`` skipped, which
is why its 120 s self-deadlock went unnoticed in every run.

**Part, not all of it, and the gap is in the scanner rather than in the
rule** (#279).  ``_skip_offenders`` matches one shape:
``if not <x>.acquire(...)`` guarding a ``pytest.skip`` whose callee is an
attribute.  ``_device_lock_calls`` matches a callee spelled literally
``DeviceLock``.  Five plausible shapes therefore evade them, measured by
driving both scanners on synthetic sources:
``import DeviceLock as DL``; a helper imported from a non-live module that
returns a lock; ``from pytest import skip`` then a bare ``skip(...)``;
``got = lock.acquire(...)`` then ``if not got:``; and
``if lock.acquire(...) is False:``.

That is a floor, not a guarantee, and it is a floor in the safe
direction: the guard is fail-closed where it does match (a variable
``allow_nested=`` is flagged).  Read this module as "these shapes cannot
regress", not as "no live test can skip on a lock failure".
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from conftest import drives_a_device_file

TESTS_DIR = Path(__file__).parent

#: Fixture scopes that resolve before the function-scoped autouse guard.
_SAFE_FIXTURE_SCOPES = {"module", "class", "session", "package"}


def _fixture_scope(func: ast.FunctionDef) -> str | None:
    """The declared scope of a ``@pytest.fixture``, or ``None`` if not one."""
    for dec in func.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        name = (
            target.attr
            if isinstance(target, ast.Attribute)
            else getattr(target, "id", None)
        )
        if name != "fixture":
            continue
        if isinstance(dec, ast.Call):
            for kw in dec.keywords:
                if kw.arg == "scope" and isinstance(kw.value, ast.Constant):
                    return str(kw.value.value)
        return "function"
    return None


def _runs_at_function_time(func: ast.FunctionDef) -> bool:
    scope = _fixture_scope(func)
    if scope is not None:
        return scope not in _SAFE_FIXTURE_SCOPES
    return func.name.startswith("test_")


def _device_lock_calls(node: ast.AST) -> list[ast.Call]:
    out = []
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        target = sub.func
        name = (
            target.attr
            if isinstance(target, ast.Attribute)
            else getattr(target, "id", None)
        )
        if name == "DeviceLock":
            out.append(sub)
    return out


def _has_allow_nested(call: ast.Call) -> bool:
    return any(
        kw.arg == "allow_nested"
        and isinstance(kw.value, ast.Constant)
        and kw.value.value is True
        for kw in call.keywords
    )


def _function_time_scopes(tree: ast.AST) -> list[ast.AST]:
    return [
        f
        for f in ast.walk(tree)
        if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _runs_at_function_time(f)
    ]


def _nesting_offenders(source: str, name: str) -> list[str]:
    """``DeviceLock(...)`` built anywhere without ``allow_nested=True``."""
    tree = ast.parse(source, filename=name)
    # ast.walk is breadth-first, so an inner function overwrites the outer
    # one and each call ends up labelled with its innermost function.
    owner: dict[ast.Call, str] = {}
    for func in ast.walk(tree):
        if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for call in _device_lock_calls(func):
                owner[call] = func.name
    return [
        f"{name}:{call.lineno} (in {owner.get(call, '<module>')})"
        for call in sorted(_device_lock_calls(tree), key=lambda c: c.lineno)
        if not _has_allow_nested(call)
    ]


def _skip_offenders(source: str, name: str) -> list[str]:
    """``pytest.skip`` reached from ``if not <x>.acquire(...)`` at function time."""
    tree = ast.parse(source, filename=name)
    offenders = []
    for node in (n for scope in _function_time_scopes(tree) for n in ast.walk(scope)):
        if not isinstance(node, ast.If):
            continue
        # Match `if not <something>.acquire(...)`, whatever the receiver.
        test = node.test
        if not (isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)):
            continue
        inner = test.operand
        if not (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Attribute)
            and inner.func.attr == "acquire"
        ):
            continue
        for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "skip"
            ):
                offenders.append(f"{name}:{sub.lineno}")
    return offenders


def _live_modules() -> list[Path]:
    mods = sorted(TESTS_DIR.glob("test_*_live.py"))
    assert mods, "no live test modules found -- the scan is looking in the wrong place"
    return mods


def _device_modules() -> list[Path]:
    """What the nesting check reads: the live modules and their like."""
    return sorted(
        p for p in TESTS_DIR.rglob("test_*.py") if drives_a_device_file(str(p))
    )


@pytest.mark.parametrize(
    "path", _device_modules(), ids=lambda p: p.name
)
def test_device_module_locks_allow_nesting(path: Path) -> None:
    offenders = _nesting_offenders(path.read_text(), path.name)
    assert not offenders, (
        "DeviceLock constructed without allow_nested=True; under the autouse "
        "device_lock_guard or a lock shell the device is already held, so "
        "these acquisitions queue behind their own hold and never get it: "
        + ", ".join(offenders)
    )


@pytest.mark.parametrize(
    "path", _live_modules(), ids=lambda p: p.name
)
def test_a_failed_lock_acquire_never_skips(path: Path) -> None:
    """``pytest.skip`` on a lock failure hides a deadlock as a clean run.

    Scoped to function-time acquisitions in ``*_live.py`` modules, a
    narrower set than the nesting check's.  There the skip is not "another
    job has the device", it is "I queued behind myself", and reporting it
    as a skip is what kept it invisible.  What a module-scoped fixture does
    when a *foreign* holder has the device is a separate policy question
    this module does not take a view on.
    """
    offenders = _skip_offenders(path.read_text(), path.name)
    assert not offenders, (
        "a live test skips when it cannot acquire the device lock; a lock "
        "it cannot get is a failure to report, not a test to drop: "
        + ", ".join(offenders)
    )


class TestTheScannerItselfCanFail:
    """A clean sweep is only evidence if the sweep can report dirt.

    Every module under test passes now, so without these the two checks
    above would keep passing if the AST matching silently stopped
    matching anything.
    """

    OFFENDING = (
        "import pytest\n"
        "from c64_test_harness.backends.device_lock import DeviceLock\n"
        "def test_thing():\n"
        "    lock = DeviceLock(HOST)\n"
        "    if not lock.acquire(timeout=600.0):\n"
        "        pytest.skip('no lock')\n"
    )

    SAFE = (
        "import pytest\n"
        "from c64_test_harness.backends.device_lock import DeviceLock\n"
        "@pytest.fixture(scope='module')\n"
        "def client():\n"
        "    lock = DeviceLock(HOST)\n"
        "    if not lock.acquire(timeout=600.0):\n"
        "        pytest.skip('no lock')\n"
        "    yield lock\n"
        "def test_thing(client):\n"
        "    lock = DeviceLock(HOST, allow_nested=True)\n"
        "    assert lock.acquire(timeout=5.0)\n"
    )

    def test_nesting_scanner_flags_a_bare_construction(self) -> None:
        assert _nesting_offenders(self.OFFENDING, "x.py") == [
            "x.py:4 (in test_thing)"
        ]

    def test_skip_scanner_flags_a_skip_on_acquire_failure(self) -> None:
        assert _skip_offenders(self.OFFENDING, "x.py") == ["x.py:6"]

    def test_nesting_scanner_flags_a_module_scoped_fixture(self) -> None:
        """It beats the in-process guard, not a lock shell (#692)."""
        assert _nesting_offenders(self.SAFE, "x.py") == [
            "x.py:5 (in client)"
        ]

    def test_nesting_scanner_flags_module_level_and_helpers(self) -> None:
        source = (
            "LOCK = DeviceLock(HOST)\n"
            "def _helper():\n"
            "    return device_lock.DeviceLock(HOST, allow_nested=False)\n"
            "class TestX:\n"
            "    @pytest.fixture(scope='class')\n"
            "    def lock(self):\n"
            "        with DeviceLock(HOST):\n"
            "            yield\n"
            "def outer():\n"
            "    def inner():\n"
            "        return DeviceLock(HOST)\n"
            "OTHER = DeviceLock(HOST, allow_nested=flag)\n"
        )
        assert _nesting_offenders(source, "x.py") == [
            "x.py:1 (in <module>)",
            "x.py:3 (in _helper)",
            "x.py:7 (in lock)",
            "x.py:11 (in inner)",
            "x.py:12 (in <module>)",
        ]

    def test_nesting_check_reads_device_modules_without_the_live_suffix(
        self,
    ) -> None:
        assert TESTS_DIR / "test_bridge_ping_tod.py" in _device_modules()

    def test_nesting_scanner_passes_a_nesting_lock(self) -> None:
        source = self.SAFE.replace(
            "DeviceLock(HOST)", "DeviceLock(HOST, allow_nested=True)"
        )
        assert source != self.SAFE
        assert _nesting_offenders(source, "x.py") == []

    def test_skip_scanner_ignores_a_module_scoped_fixture(self) -> None:
        assert _skip_offenders(self.SAFE, "x.py") == []


def test_the_module_docstring_does_not_overstate_the_scanners_reach():
    """#279: it claimed to pin "a live test that cannot take the device
    lock must fail, not skip" without qualification, while
    ``_skip_offenders`` matches exactly one shape.

    Pinned here because the overstatement is the kind that makes a later
    reader stop looking: a guard believed to be complete is not extended.
    The evaded shapes are named in the docstring, so the assertion is that
    the qualification is present, not merely that the claim is softened.
    """
    doc = __doc__ or ""
    assert "Part, not all of it" in doc
    assert "floor, not a guarantee" in doc
    for shape in ("import DeviceLock as DL", "from pytest import skip",
                  "is False:"):
        assert shape in doc, shape
