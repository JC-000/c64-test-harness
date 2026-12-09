"""Functional tests for ``scripts/gen_exports_table.py`` against a fake package.

The generator is exercised on a small package written to ``tmp_path``; the
real package is never inspected and no summary sentence of a real export is
asserted.
"""

from __future__ import annotations

import importlib
import importlib.util
import itertools
import sys
import textwrap
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "gen_exports_table.py"
_counter = itertools.count()


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen_exports_table_under_test", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = _load_generator()


@pytest.fixture
def fake_pkg(tmp_path, monkeypatch):
    """Write a small package and return its (unique) import name."""
    name = f"fakeexp{next(_counter)}"
    root = tmp_path / name
    root.mkdir()
    (root / "__init__.py").write_text(
        textwrap.dedent(
            '''\
            """Fake package for the generator tests."""
            from .alpha import do_thing, Widget, WidgetError, NoDoc, wrapped, Color
            from .alpha import Careful, Shaped
            from .beta import helper, LIMIT, NAME, BIG, PIPE, REG, PLAIN, FRAC, LONGSTR, MODE, GUARD
            from .sub import DEEP, CHAIN
            from . import sub
            from .alpha import LATE
            __version__ = "9.9.9"
            __all__ = ["do_thing", "Widget", "WidgetError", "NoDoc", "wrapped",
                       "helper", "LIMIT", "NAME", "BIG", "PIPE", "LATE", "__version__", "Color",
                       "Careful", "Shaped", "REG", "PLAIN", "FRAC", "LONGSTR", "MODE", "DEEP", "CHAIN", "GUARD", "sub"]
            '''
        )
    )
    (root / "alpha.py").write_text(
        textwrap.dedent(
            '''\
            """Alpha module.

            More detail that must not reach the heading.
            """
            from dataclasses import dataclass

            def do_thing():
                """Do the thing across
                two physical lines. Second sentence ignored.

                Paragraph two.
                """

            def wrapped():
                """Mid-sentence first line that
                only ends on the third
                line."""

            class Widget:
                """A widget with e.g. a name. Extra."""

            class WidgetError(Exception):
                """Raised when a widget breaks."""

            @dataclass
            class NoDoc:
                a: int = 1

            import enum

            class Color(enum.Enum):
                """An enumeration."""  # what Python < 3.11 supplied unasked
                RED = 1

            class Careful(UserWarning):
                """Warns about something."""

            class Shaped:
                """Shaped(a: int = 1)"""

            LIMIT = 1  # same name as beta.LIMIT; the root imports beta's

            LATE = 5
            """Attribute docstring for LATE. More."""
            '''
        )
    )
    (root / "beta.py").write_text(
        textwrap.dedent(
            '''\
            def helper():
                pass

            LIMIT = 42
            NAME = "abc"
            BIG = tuple(range(7))
            PIPE = "a|b"
            REG = 0xDF1D
            PLAIN = 300
            LONGSTR = "x" * 60
            from fractions import Fraction
            from typing import Literal
            FRAC = Fraction(1, 3)
            MODE = Literal["a", "b"]
            try:
                import nonexistent_module_xyz
            except ImportError:
                GUARD = 0x10
            '''
        )
    )
    (root / "sub").mkdir()
    (root / "sub" / "__init__.py").write_text("from .mid import CHAIN\nfrom .mod import DEEP\n")
    (root / "sub" / "mid.py").write_text("from .mod import CHAIN\n")
    (root / "sub" / "mod.py").write_text('"""Sub module."""\nDEEP = 0xC000\nCHAIN = 2\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.import_module(name)
    yield name
    for m in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
        del sys.modules[m]


def _by_name(entries):
    return {e.name: e for e in entries}


def test_every_all_name_appears_exactly_once(fake_pkg):
    entries, _ = gen.collect(fake_pkg)
    mod = sys.modules[fake_pkg]
    assert sorted(e.name for e in entries) == sorted(mod.__all__)
    table = gen.render_table(entries, {})
    for n in mod.__all__:
        assert table.count(f"| `{n}` |") == 1


def test_kind_classification(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["do_thing"].kind == "function"
    assert e["Widget"].kind == "class"
    assert e["WidgetError"].kind == "exception"
    assert e["LIMIT"].kind == "constant"
    assert e["NAME"].kind == "constant"


def test_modules_are_relative_and_constants_found_by_source(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["do_thing"].module == "alpha"
    assert e["helper"].module == "beta"
    assert e["LIMIT"].module == "beta"
    assert e["LATE"].module == "alpha"


def test_first_sentence_multiline_and_paragraph(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["do_thing"].summary == "Do the thing across two physical lines."


def test_first_sentence_mid_sentence_first_line_continues(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["wrapped"].summary == (
        "Mid-sentence first line that only ends on the third line."
    )


def test_first_sentence_does_not_cut_at_eg():
    assert gen.first_sentence("A widget with e.g. a name. Extra.") == "A widget with e.g. a name."


def test_first_sentence_missing_and_blank():
    assert gen.first_sentence(None) == ""
    assert gen.first_sentence("  \n ") == ""


def test_first_sentence_without_period_takes_paragraph():
    assert gen.first_sentence("No period here\nstill one\n\nSecond.") == "No period here still one"


def test_first_sentence_truncates_long_text():
    out = gen.first_sentence("word " * 200)
    assert len(out) <= gen.MAX_SUMMARY and out.endswith("...")


def test_missing_docstring_gets_no_invented_prose(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    # dataclass-generated "NoDoc(a: int = 1)" docstring is not a summary
    assert e["NoDoc"].summary == ""
    assert e["helper"].summary == ""


def test_constant_fallback_is_type_and_value(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["LIMIT"].summary == "int = `42`"
    assert e["NAME"].summary == "str = `'abc'`"
    assert e["BIG"].summary == "tuple of 7"


def test_attribute_docstring_used_for_constant(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["LATE"].summary == "Attribute docstring for LATE."


def test_group_headings_and_ordering(fake_pkg):
    entries, summaries = gen.collect(fake_pkg)
    assert summaries["alpha"] == "Alpha module."
    table = gen.render_table(entries, summaries)
    assert "### `alpha` — Alpha module." in table
    assert table.index("### `alpha`") < table.index("### `beta`")
    names_in_beta = [ln.split("`")[1] for ln in table.split("### `beta`")[1].split("###")[0].splitlines() if ln.startswith("| `")]
    assert names_in_beta == sorted(names_in_beta)


def test_pipe_in_summary_is_escaped(fake_pkg):
    entries, summaries = gen.collect(fake_pkg)
    assert "str = `'a\\|b'`" in gen.render_table(entries, summaries)


def test_output_is_deterministic(fake_pkg):
    a = gen.render_block(*gen.collect(fake_pkg))
    b = gen.render_block(*gen.collect(fake_pkg))
    assert a == b


def test_duplicate_and_unresolved_names_are_refused(fake_pkg):
    mod = sys.modules[fake_pkg]
    mod.__all__.append("helper")
    with pytest.raises(gen.ExportsError, match="more than once"):
        gen.collect(fake_pkg)
    mod.__all__.pop()
    mod.__all__.append("ghost")
    with pytest.raises(gen.ExportsError, match="ghost"):
        gen.collect(fake_pkg)


def _doc(tmp_path):
    p = tmp_path / "EXPORTS.md"
    p.write_text(f"intro\n\n{gen.BEGIN}\nstale\n{gen.END}\n\noutro\n", encoding="utf-8")
    return p


def test_check_fails_when_stale_passes_when_fresh(fake_pkg, tmp_path, capsys):
    p = _doc(tmp_path)
    assert gen.run("check", p, fake_pkg) == 1
    assert gen.run("write", p, fake_pkg) == 0
    assert gen.run("check", p, fake_pkg) == 0
    text = p.read_text(encoding="utf-8")
    assert text.startswith("intro\n") and text.endswith("\noutro\n")


def test_write_is_idempotent(fake_pkg, tmp_path):
    p = _doc(tmp_path)
    gen.run("write", p, fake_pkg)
    first = p.read_bytes()
    gen.run("write", p, fake_pkg)
    assert p.read_bytes() == first


def test_check_exits_2_on_broken_all(fake_pkg, tmp_path):
    sys.modules[fake_pkg].__all__.append("ghost")
    assert gen.run("check", _doc(tmp_path), fake_pkg) == 2


def test_write_without_markers_raises(fake_pkg, tmp_path):
    p = tmp_path / "x.md"
    p.write_text("no markers\n", encoding="utf-8")
    with pytest.raises(ValueError):
        gen.run("write", p, fake_pkg)


def test_dunder_constant_value_is_not_embedded(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["__version__"].summary == "str"
    assert e["__version__"].module == gen.ROOT_GROUP


def test_sphinx_roles_and_double_backticks_are_flattened():
    assert gen.first_sentence("See :func:`foo` and ``bar``.") == "See `foo` and `bar`."


def test_enum_without_docstring_gets_no_language_boilerplate(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["Color"].kind == "class"
    assert e["Color"].summary == ""


def test_root_group_sorts_before_modules(fake_pkg):
    entries, summaries = gen.collect(fake_pkg)
    table = gen.render_table(entries, summaries)
    assert table.index("### (package root)") < table.index("### `alpha`")


def test_constant_defined_in_two_modules_follows_the_import(fake_pkg):
    # alpha (sorts first) also assigns LIMIT; the root imports beta's.
    assert _by_name(gen.collect(fake_pkg)[0])["LIMIT"].module == "beta"


def test_nested_reexport_resolves_to_defining_module(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["DEEP"].module == "sub.mod"
    assert e["DEEP"].summary == "int = `0xC000`"


def test_hex_literals_print_as_written_others_decimal(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["REG"].summary == "int = `0xDF1D`"
    assert e["PLAIN"].summary == "int = `300`"
    assert e["LIMIT"].summary == "int = `42`"


def test_warning_subclass_has_its_own_kind(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["Careful"].kind == "warning"
    assert e["WidgetError"].kind == "exception"


def test_fraction_and_long_values(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["FRAC"].summary == "Fraction = `1/3`"
    assert e["LONGSTR"].summary == "str"  # over MAX_VALUE: type only


def test_typing_alias_kind_and_module_object(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    assert e["MODE"].kind == "other"
    assert e["sub"].summary == "module"  # no "<module ... at 0x...>" repr


def test_signature_shaped_docstring_is_not_a_summary(fake_pkg):
    # what dataclass generates on Python 3.10-3.13, written out so the test
    # does not depend on the interpreter's dataclass behaviour
    assert _by_name(gen.collect(fake_pkg)[0])["Shaped"].summary == ""


def test_first_sentence_ie_guard_tilde_role_and_blank_indent():
    assert gen.first_sentence("Use i.e. this. Next.") == "Use i.e. this."
    assert gen.first_sentence("See :meth:`~a.b`.") == "See `a.b`."
    assert gen.first_sentence("Short para\n    \n    Second para.") == "Short para"


# --- the real package: API surface only, never prose -------------------------


def test_real_exports_resolve_and_render_once_each():
    """No duplicate or unresolved name in the real ``__all__``; each rendered once."""
    import c64_test_harness

    entries, summaries = gen.collect()  # raises ExportsError on a duplicate/unresolved name
    assert sorted(e.name for e in entries) == sorted(c64_test_harness.__all__)
    table = gen.render_table(entries, summaries)
    for n in c64_test_harness.__all__:
        assert table.count(f"| `{n}` |") == 1, n


def test_committed_exports_file_lists_exactly_the_exported_names():
    """The set of names in EXPORTS.md equals ``__all__`` (names only, not text).

    Fails when an export was added or removed without regenerating; a
    docstring edit alone never fails it.
    """
    import re

    import c64_test_harness

    block = gen.extract_block(gen.DOC_PATH.read_text(encoding="utf-8"))
    assert block is not None, f"{gen.DOC_PATH} has lost its markers"
    listed = set(re.findall(r"^\| `([^`]+)` \|", block, flags=re.M))
    exported = set(c64_test_harness.__all__)
    assert listed == exported, (
        f"EXPORTS.md is out of date: missing {sorted(exported - listed)}, "
        f"extra {sorted(listed - exported)}. Run scripts/gen_exports_table.py --write"
    )


def test_constant_through_plain_module_and_guarded_assignment(fake_pkg):
    e = _by_name(gen.collect(fake_pkg)[0])
    # root -> sub (package) -> sub.mid (plain module, relative import) -> sub.mod
    assert e["CHAIN"].module == "sub.mod"
    # assigned inside an `except ImportError:` block
    assert e["GUARD"].module == "beta"
    assert e["GUARD"].summary == "int = `0x10`"
