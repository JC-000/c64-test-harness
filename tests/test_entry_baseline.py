"""Reset-on-entry to the factory-default baseline (issue #227), mocked.

The contract under test (owner's decisions, #227):

* The baseline is the firmware's own factory default: every item whose
  map carries a ``default`` key must read ``current == default`` at entry.
  There is no harness-owned table.
* Mechanism: per-category ``PUT /v1/configs/{category}:reset_to_default``
  for a fixed covered set.  **Never** the global route, **never**
  ``Ethernet Settings`` / ``Network Settings`` / the WiFi store.
* Ordering: **reset, then assert.**  A mismatch *before* the reset is the
  normal state of a shared device (another lane's leftovers) and is
  logged per item as inherited drift; a mismatch *after* the reset means
  the reset did not take and is a hard failure naming the item.
* On by default since #266, with ``U64_BASELINE_ON_ENTRY=0`` /
  ``baseline_on_entry=False`` as the opt-out -> no requests at all.  The
  default and the measurement behind it are pinned in
  ``tests/test_entry_baseline_default_on.py``.
* The entry reset runs inside the ``DeviceLock`` in the manager path.  The
  standalone callable relies on the #194 unlocked-client notice; it adds
  no second mechanism.

The fake below is modelled on ``tests/test_sid_isolation.py``'s stateful
``FakeU64`` (reads see earlier writes; a ``frozen`` item accepts the reset
and does not move — the #204 shape) and on the #214 item-map contract.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from c64_test_harness.backends import device_lock as lock_mod
from c64_test_harness.backends.device_lock import (
    UNLOCKED_NOTICE_PHRASE,
    UNLOCKED_WARNING_ENV,
    _reset_advisory_state,
)
from c64_test_harness.backends.ultimate64_baseline import (
    BASELINE_CATEGORIES,
    BASELINE_EXCLUDED_CATEGORIES,
    BASELINE_ON_ENTRY_ENV,
    BaselineReport,
    U64BaselineError,
    apply_factory_baseline,
    baseline_on_entry_enabled,
)
from c64_test_harness.backends.ultimate64_client import Ultimate64Client
from c64_test_harness.backends.ultimate64_helpers import (
    CARTRIDGE_PREFERENCE_ITEM,
    CAT_CART,
    CAT_U64_SPECIFIC,
)
from c64_test_harness.backends.unified_manager import (
    UnifiedManager,
    _LockedU64Manager,
)

_BASELINE_LOGGER = "c64_test_harness.backends.ultimate64_baseline"
HOST = "192.0.2.81"

GLOBAL_RESET_PATH = "/v1/configs:reset_to_default"

# (current, default) per item; default None = the item carries no default
# key (preset / info types) and is reported, never asserted.
_FACTORY: dict[str, dict[str, tuple[Any, Any]]] = {
    CAT_CART: {
        "RAM Expansion Unit": ("Disabled", "Disabled"),
        "REU Size": ("2 MB", "2 MB"),
        "Cartridge": ("", None),
        CARTRIDGE_PREFERENCE_ITEM: ("Auto", "Auto"),
        "Command Interface": ("Disabled", "Disabled"),
    },
    CAT_U64_SPECIFIC: {
        "Turbo Control": ("Off", "Off"),
        "CPU Speed": (" 1", " 1"),
        "Badline Timing": ("Enabled", "Enabled"),
    },
    "SID Addressing": {
        "Auto Address Mirroring": ("Enabled", "Enabled"),
    },
    "Audio Mixer": {"Vol UltiSid 1": ("0 dB", "0 dB")},
    "Drive A Settings": {"Drive": ("Enabled", "Enabled"), "Drive Bus ID": (8, 8)},
    "Drive B Settings": {"Drive": ("Disabled", "Disabled")},
    "SoftIEC Drive Settings": {"IEC Drive and Printer": ("Disabled", "Disabled")},
    "Tape Settings": {"Datasette Playback Clock": ("PAL", "PAL")},
    "Printer Settings": {"IEC printer": ("Disabled", "Disabled")},
    "LED Strip Settings": {"LED Strip Length": (40, 40)},
    "Modem Settings": {"ACIA": ("Disabled", "Disabled")},
    "User Interface Settings": {"Menu Theme": ("Default", "Default")},
    # The stores the entry reset must never touch.  The RTC and the SID
    # socket store deliberately read != default: a reset of either would
    # "fix" them and the never-requested assertions would not notice.
    "Clock Settings": {"Year": (2026, 2015), "Hours": (9, 16), "Correction": (0, 0)},
    "SID Sockets Configuration": {
        "SID Detected Socket 1": ("8580", "None"),
        "SID Detected Socket 2": ("8580", "None"),
        "SID Socket 1": ("Enabled", "Disabled"),
        "SID Socket 2": ("Enabled", "Disabled"),
        "SID Socket 1 Capacitors": ("22 nF", "470 pF"),
        "SID Socket 2 Capacitors": ("22 nF", "470 pF"),
    },
    "Ethernet Settings": {"Use DHCP": ("Enabled", "Enabled")},
    "Network Settings": {"Ultimate DMA Service": ("Enabled", "Enabled")},
    "WiFi settings": {"WiFi": ("Enabled", "Enabled")},
}


class FakeBaselineU64:
    """Stateful Ultimate64Client stand-in for the config-reset surface.

    * ``state``  — category -> item -> current value (reads see writes).
    * ``defaults`` — category -> item -> default (``None`` = no default key).
    * ``frozen`` — items that accept a reset/PUT and do not move (#204).
    * ``requests`` — every state-changing call in order, as
      ``(kind, category)`` where kind is ``"reset"`` / ``"put"`` /
      ``"global-reset"``.
    """

    host = HOST

    def __init__(
        self,
        factory: dict[str, dict[str, tuple[Any, Any]]] | None = None,
        *,
        drift: dict[str, dict[str, Any]] | None = None,
        frozen: set[str] | None = None,
        absent: set[str] | None = None,
    ) -> None:
        factory = factory or _FACTORY
        self.state: dict[str, dict[str, Any]] = {
            cat: {item: cur for item, (cur, _d) in items.items()}
            for cat, items in factory.items()
            if cat not in (absent or set())
        }
        self.defaults: dict[str, dict[str, Any]] = {
            cat: {item: d for item, (_c, d) in items.items()}
            for cat, items in factory.items()
            if cat not in (absent or set())
        }
        for cat, items in (drift or {}).items():
            self.state[cat].update(items)
        self.frozen: set[str] = set(frozen or ())
        self.requests: list[tuple[str, str]] = []
        self.gets: list[tuple[str, str | None]] = []

    # --- reads -------------------------------------------------------
    def list_configs(self) -> list[str]:
        return list(self.state)

    def get_config_category(self, category: str) -> dict:
        self.gets.append((category, None))
        return {category: dict(self.state[category]), "errors": []}

    def get_config_item(self, category: str, item: str) -> dict:
        self.gets.append((category, item))
        item_map: dict[str, Any] = {"current": self.state[category][item]}
        default = self.defaults[category][item]
        if default is None:
            item_map["presets"] = [""]
        else:
            item_map["default"] = default
            item_map["values"] = [default, self.state[category][item]]
        return item_map

    # --- writes ------------------------------------------------------
    def reset_config_category_to_default(self, category: str) -> list[str]:
        self.requests.append(("reset", category))
        if category not in self.state:
            return []
        for item, default in self.defaults[category].items():
            if default is not None and item not in self.frozen:
                self.state[category][item] = default
        return [category]

    def reset_config_to_default(self) -> None:
        self.requests.append(("global-reset", "*"))
        for cat in self.state:
            self.reset_config_category_to_default(cat)

    def set_config_item(self, category: str, item: str, value: Any) -> None:
        self.requests.append(("put", category))
        if item not in self.frozen:
            self.state[category][item] = value

    def set_config_items(self, category: str, updates: dict) -> None:
        for item, value in updates.items():
            self.set_config_item(category, item, value)

    # --- assertions helpers -----------------------------------------
    def mismatches(self, categories=BASELINE_CATEGORIES) -> dict[tuple[str, str], tuple[Any, Any]]:
        out = {}
        for cat in categories:
            if cat not in self.state:
                continue
            for item, default in self.defaults[cat].items():
                if default is not None and self.state[cat][item] != default:
                    out[(cat, item)] = (self.state[cat][item], default)
        return out


_DRIFT = {
    CAT_CART: {"REU Size": "16 MB", "RAM Expansion Unit": "Enabled",
               CARTRIDGE_PREFERENCE_ITEM: "External"},
    CAT_U64_SPECIFIC: {"CPU Speed": "48", "Turbo Control": "Manual"},
}


# --------------------------------------------------------------------------- #
# The covered / excluded sets                                                  #
# --------------------------------------------------------------------------- #

class TestCoveredSet:
    def test_the_covered_categories(self) -> None:
        """Twelve stores both generations can list, plus the two C64U-only
        stores the owner classified as covered on 2026-09-15 (#310)."""
        assert set(BASELINE_CATEGORIES) == {
            "C64 and Cartridge Settings", "U64 Specific Settings",
            "SID Addressing", "Audio Mixer",
            "Drive A Settings", "Drive B Settings", "SoftIEC Drive Settings",
            "Tape Settings", "Printer Settings",
            "LED Strip Settings", "Modem Settings", "User Interface Settings",
            "Speaker Mixer", "Keyboard Lighting",
        }
        assert len(BASELINE_CATEGORIES) == len(set(BASELINE_CATEGORIES)) == 14

    def test_the_never_touch_set_is_pinned_with_its_reasons(self) -> None:
        """Structural: the never-touch set, literally, each with the reason
        it must stay out — the assertion message carries it (adversarial
        review of #227, pre-release 3.15 firmware)."""
        from c64_test_harness.backends.ultimate64_baseline import BASELINE_NEVER_TOUCH

        expected = {
            # The stranding claim this used to assert is RETRACTED
            # (measured U64E 2026-09-10: Use DHCP is already Enabled and
            # all five items already equal their defaults, so the reset
            # would change no value).  The category stays never-touch for
            # re-effectuation onto the live stack -- see
            # tests/test_entry_baseline_default_on.py::TestEthernetReason.
            "Ethernet Settings": BASELINE_NEVER_TOUCH["Ethernet Settings"],
            "Network Settings": (
                "reset blanks Network Password, hostname and the FTP/Telnet/Web/"
                "SNTP service flags (and sets Ultimate DMA Service=Enabled)"
            ),
            "WiFi settings": (
                "the C64 Ultimate can be reached over WiFi; its store has "
                "never been read, so a reset there is unassessed"
            ),
            "SID Sockets Configuration": (
                "ConfigStore::reset sets SID Socket 1/2=Disabled, then "
                "U64SidSockets::effectuate_settings (u64_config.cc:744-800) writes "
                "regulator bits 0 to the PLD SIDCTRL / I2C: the reset cuts socket "
                "power and detection state (U64E n=3: all six items flip) while the "
                "report reads clean; detection never re-runs over REST, recovery is "
                "a PUT of the detected values, which on a 6581 bench applies socket "
                "voltage without the human 12 V approval (u64_config.cc:698-705)"
            ),
            "Clock Settings": (
                "the RTC (Year..Seconds, defaults 2015-10-13 16:52:55, rtc.cc:26-34): "
                "RtcConfigStore::effectuate is empty so a reset only sets RAM + "
                "staleEffect (RAM already reads the 2015 defaults: at_open_config "
                "fills from the chip only when the menu opens), showing no drift and "
                "no mismatch while arming the rollback -- the next PUT runs "
                "at_close_config (rtc.cc:350-409), which writes every item to the chip"
            ),
        }
        for cat in ("SID Sockets Configuration", "Clock Settings"):
            for token in ("u64_config.cc:744-800", "POWERED OFF") if cat.startswith("SID") \
                    else ("rtc.cc:350-409", "RTC"):
                assert token in BASELINE_NEVER_TOUCH[cat], f"{cat}: reason must cite {token}"
        assert set(BASELINE_NEVER_TOUCH) == set(expected), (
            f"never-touch set changed: {sorted(BASELINE_NEVER_TOUCH)!r}"
        )
        for cat, reason in expected.items():
            assert BASELINE_NEVER_TOUCH[cat], f"{cat}: a never-touch entry needs its reason: {reason}"
        assert tuple(BASELINE_NEVER_TOUCH) == BASELINE_EXCLUDED_CATEGORIES

    def test_the_network_stores_are_excluded(self) -> None:
        assert {"Ethernet Settings", "Network Settings", "WiFi settings"} <= set(
            BASELINE_EXCLUDED_CATEGORIES
        )
        assert not set(BASELINE_CATEGORIES) & set(BASELINE_EXCLUDED_CATEGORIES)

    @pytest.mark.parametrize("cat,why", [
        ("SID Sockets Configuration",
         "its per-category reset powers the socketed SIDs off (u64_config.cc:744-800)"),
        ("Clock Settings",
         "it is the RTC; the PUT after a reset writes the chip (rtc.cc:350-409)"),
    ])
    def test_these_two_can_never_enter_the_covered_set(self, cat: str, why: str) -> None:
        assert cat not in BASELINE_CATEGORIES, f"{cat!r} must never be covered: {why}"
        assert cat in BASELINE_EXCLUDED_CATEGORIES, f"{cat!r} must be never-touch: {why}"
        client = FakeBaselineU64()
        with pytest.raises(ValueError, match="never"):
            apply_factory_baseline(client, categories=(cat,))
        assert client.requests == [] and client.gets == []

    def test_no_covered_name_is_a_glob(self) -> None:
        """The firmware route takes a *pattern*; a wildcard in a covered
        name could widen to a network store."""
        for cat in BASELINE_CATEGORIES:
            assert "*" not in cat and "?" not in cat


# --------------------------------------------------------------------------- #
# Per-generation category sets (#287)                                          #
# --------------------------------------------------------------------------- #

#: The device reads, literally, duplicated from the module on purpose: a
#: change to a recorded set has to change this file too.
#: Ultimate 64 Elite: read 2026-09-12 on 3.15, unchanged on the 3.15a
#: development build read 2026-12-15 (#641).
_U64E_CATEGORIES_2026_09_12 = frozenset({
    "Audio Mixer", "SID Sockets Configuration", "UltiSID Configuration",
    "SID Addressing", "U64 Specific Settings", "C64 and Cartridge Settings",
    "Clock Settings", "SoftIEC Drive Settings", "Printer Settings",
    "Network Settings", "Ethernet Settings", "WiFi settings", "Tape Settings",
    "LED Strip Settings", "Drive A Settings", "Drive B Settings",
    "Data Streams", "Modem Settings", "User Interface Settings",
})
#: C64U fw 1.1.0, 2026-09-15, one bodyless GET /v1/configs, n=1 (#287).
_C64U_CATEGORIES_2026_09_15 = frozenset({
    "Audio Mixer", "Speaker Mixer", "SID Sockets Configuration",
    "UltiSID Configuration", "SID Addressing", "U64 Specific Settings",
    "C64 and Cartridge Settings", "SoftIEC Drive Settings", "Printer Settings",
    "Network Settings", "Ethernet Settings", "WiFi settings", "Tape Settings",
    "LED Strip Settings", "Keyboard Lighting", "Drive A Settings",
    "Drive B Settings", "Data Streams", "Modem Settings",
    "User Interface Settings",
})
#: C64 Ultimate hardware on a 3.15a development build, 2026-12-15 (#641):
#: the Elite's list with "Speaker Mixer" for "Clock Settings".
_C64U_3_15A_CATEGORIES = (_U64E_CATEGORIES_2026_09_12 - {"Clock Settings"}) | {
    "Speaker Mixer"}


def _unclassified(listed, covered, never_touch, unclassified) -> set[str]:
    """Names a device lists that no list decides about."""
    return set(listed) - set(covered) - set(never_touch) - set(unclassified)


class TestRecordedCategorySets:
    """Every category a recorded device lists is classified (#287).

    A store that appears in a device's ``GET /v1/configs`` without being
    covered, never-touch or explicitly unclassified is exactly how the
    C64U's ``Speaker Mixer`` and ``Keyboard Lighting`` went unexamined, and
    how ``Clock Settings``'s RTC reason came to read as covering a device
    that has no RTC store.
    """

    @staticmethod
    def _mod():
        from c64_test_harness.backends import ultimate64_baseline as mod
        return mod

    def test_the_recorded_sets_are_the_device_reads(self) -> None:
        rec = self._mod().BASELINE_RECORDED_CATEGORY_SETS
        assert set(rec) == {"ultimate", "ultimate-c64u", "cbm", "cbm-1.2.1"}
        assert rec["ultimate"].categories == _U64E_CATEGORIES_2026_09_12
        assert rec["ultimate-c64u"].categories == _C64U_3_15A_CATEGORIES
        assert len(_C64U_3_15A_CATEGORIES) == 19
        assert rec["cbm"].categories == _C64U_CATEGORIES_2026_09_15
        assert rec["cbm-1.2.1"].categories == _C64U_CATEGORIES_2026_09_15
        assert len(_U64E_CATEGORIES_2026_09_12) == 19
        assert len(_C64U_CATEGORIES_2026_09_15) == 20

    def test_each_record_names_its_source(self) -> None:
        import re

        rec = self._mod().BASELINE_RECORDED_CATEGORY_SETS
        for gen, r in rec.items():
            assert gen == r.generation or gen.startswith(r.generation + "-")
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", r.date), r.date
            assert r.device and r.firmware and r.source, gen
        assert rec["ultimate"].date == "2026-12-15"
        assert rec["ultimate-c64u"].date == "2026-12-15"
        # Neither 3.15a record is keyed on a build hash or a product string.
        for gen in ("ultimate", "ultimate-c64u"):
            assert rec[gen].firmware.split()[0] == "3.15a"
        assert rec["cbm"].date == "2026-09-15"
        assert "1.1.0" in rec["cbm"].firmware
        assert "C64U" in rec["cbm"].device
        assert "#287" in rec["cbm"].source
        assert "bodyless GET /v1/configs" in rec["cbm"].source

    @pytest.mark.parametrize("gen", ["ultimate", "ultimate-c64u", "cbm"])
    def test_every_listed_category_is_classified(self, gen: str) -> None:
        mod = self._mod()
        listed = mod.BASELINE_RECORDED_CATEGORY_SETS[gen].categories
        # Vacuity guard: a subset check passes on an empty record.
        assert len(listed) >= 19, f"{gen}: recorded set is implausibly small"
        missing = _unclassified(listed, mod.BASELINE_CATEGORIES,
                                mod.BASELINE_NEVER_TOUCH,
                                mod.BASELINE_UNCLASSIFIED_CATEGORIES)
        assert not missing, (
            f"{gen} lists {sorted(missing)!r}, which is in no list: add it to "
            f"BASELINE_UNCLASSIFIED_CATEGORIES with its evidence, and ask the "
            f"owner to classify it"
        )

    def test_the_classification_check_can_fail(self) -> None:
        """Positive control for the check above, on the real lists."""
        mod = self._mod()
        listed = mod.BASELINE_RECORDED_CATEGORY_SETS["cbm"].categories
        lists = (mod.BASELINE_CATEGORIES, mod.BASELINE_NEVER_TOUCH)
        assert _unclassified(listed | {"Bogus Store"}, *lists,
                             mod.BASELINE_UNCLASSIFIED_CATEGORIES) == {"Bogus Store"}
        without = {k: v for k, v in mod.BASELINE_UNCLASSIFIED_CATEGORIES.items()
                   if k != "Data Streams"}
        assert _unclassified(listed, *lists, without) == {"Data Streams"}

    def test_the_three_lists_are_disjoint(self) -> None:
        mod = self._mod()
        covered = set(mod.BASELINE_CATEGORIES)
        never = set(mod.BASELINE_NEVER_TOUCH)
        unclassified = set(mod.BASELINE_UNCLASSIFIED_CATEGORIES)
        assert not covered & never
        assert not covered & unclassified
        assert not never & unclassified

    def test_no_classified_name_is_stale(self) -> None:
        """Every listed name is one some recorded device reports (catches a
        misspelling, which the classification check cannot)."""
        mod = self._mod()
        seen: set[str] = set()
        for r in mod.BASELINE_RECORDED_CATEGORY_SETS.values():
            seen |= r.categories
        assert seen, "no recorded category sets"
        named = (set(mod.BASELINE_CATEGORIES) | set(mod.BASELINE_NEVER_TOUCH)
                 | set(mod.BASELINE_UNCLASSIFIED_CATEGORIES))
        assert named - seen == set(), sorted(named - seen)

    @pytest.mark.parametrize("cat,citations", [
        ("Speaker Mixer", ("u64_config.cc:433-449", "u64_config.cc:1164-1199")),
        ("Keyboard Lighting", ("bling_board.cc:757-787",)),
    ])
    def test_c64u_only_stores_are_covered_with_evidence(
        self, cat: str, citations: tuple[str, ...]
    ) -> None:
        """Owner decision 2026-09-15 (#310): both C64U-only stores are covered.

        The source reading that supported it moves with them, into the
        comment above ``BASELINE_CATEGORIES`` -- a classification without
        its basis is how the never-touch reasons came to be re-litigated.
        """
        import inspect

        mod = self._mod()
        assert cat in _C64U_CATEGORIES_2026_09_15
        assert cat not in _U64E_CATEGORIES_2026_09_12
        assert cat in mod.BASELINE_CATEGORIES
        assert cat not in mod.BASELINE_UNCLASSIFIED_CATEGORIES
        assert cat not in mod.BASELINE_NEVER_TOUCH
        src = inspect.getsource(mod)
        start = src.index("#: The stores the entry reset covers")
        block = src[start:src.index("BASELINE_CATEGORIES: tuple", start)]
        for token in (cat, "#310", "2026-09-15", "tag 1.1.0", *citations,
                      "U64_BASELINE_ON_ENTRY", "not a measurement"):
            assert token in block, f"{cat}: covered-set comment must carry {token!r}"

    def test_never_touch_presence_agrees_with_the_recorded_sets(self) -> None:
        mod = self._mod()
        rec = mod.BASELINE_RECORDED_CATEGORY_SETS
        by_gen = mod.BASELINE_NEVER_TOUCH_BY_GENERATION
        assert set(by_gen) == set(mod.BASELINE_NEVER_TOUCH)
        for store, per in by_gen.items():
            assert set(per) == set(rec), store
            for gen, note in per.items():
                expected = "present" if store in rec[gen].categories else "absent"
                assert note.startswith(expected), (
                    f"{store} on {gen}: note says {note.split(';')[0]!r}, "
                    f"the recorded device read says {expected}"
                )
        # Vacuity guard: the 'absent' branch must actually be exercised.
        assert by_gen["Clock Settings"]["cbm"].startswith("absent")

    def test_the_clock_reason_is_scoped_to_the_ultimate_line(self) -> None:
        mod = self._mod()
        assert "Clock Settings" in _U64E_CATEGORIES_2026_09_12
        assert "Clock Settings" not in _C64U_CATEGORIES_2026_09_15
        # Kept: absent on the C64U is harmless, removing it unprotects the U64E.
        assert "Clock Settings" in mod.BASELINE_NEVER_TOUCH
        reason = mod.BASELINE_NEVER_TOUCH["Clock Settings"]
        for token in ("ULTIMATE LINE ONLY", "DOES NOT EXIST", "rtc_dummy.cc",
                      "target/u64ii/riscv/ultimate/Makefile:70", "2026-09-15",
                      "rtc.cc:350-409"):
            assert token in reason, f"Clock Settings reason must carry {token!r}"

    def test_patterns_never_touch_bullet_scopes_the_clock_reason(self) -> None:
        patterns = (Path(__file__).resolve().parents[1]
                    / ".claude" / "skills" / "c64-test" / "PATTERNS.md")
        bullets = [line for line in patterns.read_text().splitlines()
                   if line.startswith("- **Two hardware stores are never touched")]
        # Vacuity guard: a renamed bullet must fail here, not pass silently.
        assert len(bullets) == 1, "PATTERNS.md never-touch bullet not found"
        for token in ("**Ultimate-line only**", "rtc_dummy.cc",
                      "measured 2026-09-15", "BASELINE_RECORDED_CATEGORY_SETS",
                      "BASELINE_UNCLASSIFIED_CATEGORIES", "#310"):
            assert token in bullets[0], f"PATTERNS never-touch bullet lacks {token!r}"


# --------------------------------------------------------------------------- #
# Per-generation item counts (#342)                                           #
# --------------------------------------------------------------------------- #

#: Item counts per category, literally -- duplicated from the module on
#: purpose, like the category sets above.
#: Ultimate 64 Elite, 3.15a development build: device-read 2026-12-15
#: (#641); SoftIEC Drive Settings 2 -> 4 and User Interface Settings 10 -> 11
#: against the earlier 3.15 record.
_U64E_COUNTS = {
    "Audio Mixer": 21, "SID Sockets Configuration": 8,
    "UltiSID Configuration": 8, "SID Addressing": 8,
    "U64 Specific Settings": 27, "C64 and Cartridge Settings": 19,
    "Clock Settings": 7, "SoftIEC Drive Settings": 4, "Printer Settings": 11,
    "Network Settings": 14, "Ethernet Settings": 5, "WiFi settings": 6,
    "Tape Settings": 1, "LED Strip Settings": 8, "Drive A Settings": 14,
    "Drive B Settings": 14, "Data Streams": 4, "Modem Settings": 16,
    "User Interface Settings": 11,
}
#: C64 Ultimate hardware, 3.15a development build: device-read 2026-12-15.
_C64U_3_15A_COUNTS = {
    "Audio Mixer": 21, "Speaker Mixer": 11, "SID Sockets Configuration": 8,
    "UltiSID Configuration": 8, "SID Addressing": 8,
    "U64 Specific Settings": 29, "C64 and Cartridge Settings": 19,
    "SoftIEC Drive Settings": 4, "Printer Settings": 11,
    "Network Settings": 14, "Ethernet Settings": 5, "WiFi settings": 6,
    "Tape Settings": 1, "LED Strip Settings": 8, "Drive A Settings": 14,
    "Drive B Settings": 14, "Data Streams": 4, "Modem Settings": 16,
    "User Interface Settings": 11,
}
#: C64U fw 1.1.0: SOURCE-DERIVED ONLY at tag 1.1.0 (u64ii flags),
#: never read on the device.
_C64U_COUNTS = {
    "Audio Mixer": 20, "Speaker Mixer": 11, "SID Sockets Configuration": 8,
    "UltiSID Configuration": 8, "SID Addressing": 8,
    "U64 Specific Settings": 22, "C64 and Cartridge Settings": 19,
    "SoftIEC Drive Settings": 3, "Printer Settings": 11,
    "Network Settings": 14, "Ethernet Settings": 5, "WiFi settings": 5,
    "Tape Settings": 1, "LED Strip Settings": 7, "Keyboard Lighting": 7,
    "Drive A Settings": 13, "Drive B Settings": 13, "Data Streams": 4,
    "Modem Settings": 16, "User Interface Settings": 6,
}
_BASES = frozenset({"device-read", "source-derived"})


def _count_errors(record: Any, covered: Any, never_touch: Any) -> list[str]:
    """Everything wrong with one record's counts, computed from the lists.

    The totals are recomputed here from the per-category counts and the
    classification lists, never read from a helper in the module, so a
    module that computed them wrongly cannot also vouch for itself.
    """
    errs: list[str] = []
    counts = record.item_counts
    if set(counts) != set(record.categories):
        errs.append(
            f"{record.generation}: counted {sorted(set(counts) ^ set(record.categories))}"
            f" differ from the recorded category list"
        )
    n = {c: e.items for c, e in counts.items()}
    expected = {
        "covered": sum(v for c, v in n.items() if c in covered),
        "never_touch": sum(v for c, v in n.items() if c in never_touch),
        "neither": sum(v for c, v in n.items()
                       if c not in covered and c not in never_touch),
        "all": sum(n.values()),
    }
    if dict(record.totals) != expected:
        errs.append(f"{record.generation}: totals {dict(record.totals)} != "
                    f"recomputed {expected}")
    for c, e in counts.items():
        if not isinstance(e.items, int) or isinstance(e.items, bool) or e.items <= 0:
            errs.append(f"{record.generation}/{c}: count {e.items!r}")
        if not e.basis or not set(e.basis) <= _BASES:
            errs.append(f"{record.generation}/{c}: basis {e.basis!r}")
        if not (e.firmware and e.date):
            errs.append(f"{record.generation}/{c}: firmware/date missing")
    return errs


class TestRecordedItemCounts:
    """One table owns the item counts, per generation (#342).

    The figure changed position four times in three days because it lived
    only in prose (#286, #288, #292).  Docs now cite
    ``BASELINE_RECORDED_CATEGORY_SETS`` by name; this class is where the
    numbers are pinned and where their arithmetic is checked.
    """

    @staticmethod
    def _mod():
        from c64_test_harness.backends import ultimate64_baseline as mod
        return mod

    def test_the_counts_are_the_recorded_reads(self) -> None:
        rec = self._mod().BASELINE_RECORDED_CATEGORY_SETS
        assert {c: e.items for c, e in rec["ultimate"].item_counts.items()} == _U64E_COUNTS
        assert {c: e.items for c, e in rec["ultimate-c64u"].item_counts.items()} == _C64U_3_15A_COUNTS
        assert {c: e.items for c, e in rec["cbm"].item_counts.items()} == _C64U_COUNTS

    @pytest.mark.parametrize("gen,totals", [
        ("ultimate", {"covered": 154, "never_touch": 40, "neither": 12, "all": 206}),
        ("ultimate-c64u", {"covered": 167, "never_touch": 33, "neither": 12, "all": 212}),
        ("cbm", {"covered": 157, "never_touch": 32, "neither": 12, "all": 201}),
        ("cbm-1.2.1", {"covered": 169, "never_touch": 32, "neither": 12, "all": 213}),
    ])
    def test_totals_agree_with_the_lists_and_the_per_category_sum(
        self, gen: str, totals: dict[str, int]
    ) -> None:
        mod = self._mod()
        record = mod.BASELINE_RECORDED_CATEGORY_SETS[gen]
        assert not _count_errors(record, mod.BASELINE_CATEGORIES,
                                 mod.BASELINE_NEVER_TOUCH)
        assert dict(record.totals) == totals
        # Vacuity guard: every bucket is exercised on both generations.
        assert all(v > 0 for v in record.totals.values())

    def test_the_neither_bucket_is_the_unclassified_list(self) -> None:
        mod = self._mod()
        for record in mod.BASELINE_RECORDED_CATEGORY_SETS.values():
            neither = {c for c in record.categories
                       if c not in mod.BASELINE_CATEGORIES
                       and c not in mod.BASELINE_NEVER_TOUCH}
            assert neither == set(mod.BASELINE_UNCLASSIFIED_CATEGORIES) & set(
                record.categories), record.generation

    @pytest.mark.parametrize("label", [
        "one count +1", "a covered total off by one", "a category uncounted",
        "classification moved without the total", "unknown basis",
        "a zero count",
    ])
    def test_the_count_check_can_fail(self, label: str) -> None:
        """Positive controls: each mangle must change something, and be caught."""
        import dataclasses

        mod = self._mod()
        record = mod.BASELINE_RECORDED_CATEGORY_SETS["cbm"]
        covered, never = mod.BASELINE_CATEGORIES, mod.BASELINE_NEVER_TOUCH
        counts = dict(record.item_counts)
        totals = dict(record.totals)
        if label == "one count +1":
            e = counts["Keyboard Lighting"]
            counts["Keyboard Lighting"] = dataclasses.replace(e, items=e.items + 1)
        elif label == "a covered total off by one":
            totals["covered"] += 1
        elif label == "a category uncounted":
            del counts["Speaker Mixer"]
        elif label == "classification moved without the total":
            covered = tuple(c for c in covered if c != "Speaker Mixer")
        elif label == "unknown basis":
            e = counts["Audio Mixer"]
            counts["Audio Mixer"] = dataclasses.replace(e, basis=("guessed",))
        elif label == "a zero count":
            e = counts["Tape Settings"]
            counts["Tape Settings"] = dataclasses.replace(e, items=0)
            totals = {k: v - (1 if k in ("covered", "all") else 0)
                      for k, v in totals.items()}
        mangled = dataclasses.replace(record, item_counts=counts, totals=totals)
        assert (mangled != record or covered != mod.BASELINE_CATEGORIES), (
            f"{label}: the mangle did nothing"
        )
        assert _count_errors(mangled, covered, never), label

    def test_basis_firmware_and_date_per_category(self) -> None:
        rec = self._mod().BASELINE_RECORDED_CATEGORY_SETS
        for c, e in rec["ultimate"].item_counts.items():
            assert e.basis == ("device-read",), c
            assert e.firmware.startswith("3.15a"), c
            assert e.date == "2026-12-15", c
        for c, e in rec["ultimate-c64u"].item_counts.items():
            assert e.basis == ("device-read",), c
            assert e.firmware.startswith("3.15a"), c
            assert e.date == "2026-12-15", c
        for c, e in rec["cbm"].item_counts.items():
            # Never read on the device: source-derived ONLY, and it must say so.
            assert e.basis == ("source-derived",), c
            assert "1.1.0" in e.firmware and "7b628eb1" in e.firmware, c
            assert e.date == "2026-09-15", c

    def test_the_1_2_1_record_is_a_device_read(self) -> None:
        rec = self._mod().BASELINE_RECORDED_CATEGORY_SETS["cbm-1.2.1"]
        assert rec.generation == "cbm"
        assert rec.firmware.split()[0] == "1.2.1"
        for c, e in rec.item_counts.items():
            assert e.basis == ("device-read",), c
            assert e.firmware.startswith("1.2.1"), c
            assert e.date == "2026-12-18", c

    @pytest.mark.parametrize("gen,tokens", [
        ("cbm", ("UNVERIFIED", "never been read", "tag 1.1.0", "7b628eb1",
                 "target/u64ii/riscv/ultimate/Makefile:226", "-DU64=2",
                 "-DCLOCK_FREQ=100000000", "-DCOMMODORE=1", "cc -E -P",
                 "STRING", "STRFUNC", "STRPASS", "ENUM", "VALUE",
                 "194", "Keyboard Lighting", "hide()")),
    ])
    def test_each_count_record_names_its_derivation(self, gen: str, tokens) -> None:
        source = self._mod().BASELINE_RECORDED_CATEGORY_SETS[gen].counts_source
        for token in tokens:
            assert token in source, f"{gen}: counts_source lacks {token!r}"


# --------------------------------------------------------------------------- #
# Entry after a simulated kill                                                #
# --------------------------------------------------------------------------- #

class TestEntryAfterKill:
    def test_entry_without_restore_on_exit_ends_at_defaults(self) -> None:
        """The previous lane drifted five items and never restored (killed).
        The next entry still ends with ``current == default`` everywhere."""
        client = FakeBaselineU64(drift=_DRIFT)
        assert client.mismatches(), "precondition: the device is drifted"
        report = apply_factory_baseline(client)
        assert client.mismatches() == {}
        assert isinstance(report, BaselineReport)
        assert report.ok

    def test_report_names_every_drifted_item(self) -> None:
        client = FakeBaselineU64(drift=_DRIFT)
        report = apply_factory_baseline(client)
        assert set(report.drifted_items()) == {
            (CAT_CART, "REU Size"),
            (CAT_CART, "RAM Expansion Unit"),
            (CAT_CART, CARTRIDGE_PREFERENCE_ITEM),
            (CAT_U64_SPECIFIC, "CPU Speed"),
            (CAT_U64_SPECIFIC, "Turbo Control"),
        }
        assert report.drifted[CAT_CART]["REU Size"] == ("16 MB", "2 MB")

    def test_every_covered_category_present_is_reset(self) -> None:
        client = FakeBaselineU64()
        report = apply_factory_baseline(client)
        resets = [cat for kind, cat in client.requests if kind == "reset"]
        # _FACTORY is U64E-shaped: every covered store it lists is reset.
        assert set(resets) == _U64E_COVERED
        assert set(report.reset) == _U64E_COVERED
        assert len(resets) == len(_U64E_COVERED), "one reset per category"

    def test_nothing_drifted_is_still_reset_and_reported_clean(self) -> None:
        client = FakeBaselineU64()
        report = apply_factory_baseline(client)
        assert report.drifted == {}
        assert report.mismatched == {}
        assert report.ok


# --------------------------------------------------------------------------- #
# Reset, then assert                                                          #
# --------------------------------------------------------------------------- #

class TestOrdering:
    def test_pre_reset_drift_is_logged_not_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = FakeBaselineU64(drift=_DRIFT)
        with caplog.at_level(logging.INFO, logger=_BASELINE_LOGGER):
            apply_factory_baseline(client)   # must not raise
        drift_lines = [
            r for r in caplog.records
            if "inherited drift" in r.getMessage() and r.levelno == logging.INFO
        ]
        assert drift_lines, "inherited drift must be logged at INFO"
        text = "\n".join(r.getMessage() for r in drift_lines)
        for item in ("REU Size", "CPU Speed", CARTRIDGE_PREFERENCE_ITEM):
            assert item in text
        assert "16 MB" in text and "2 MB" in text, "old and default values are named"
        assert not any(r.levelno >= logging.WARNING for r in caplog.records)

    def test_reset_precedes_every_post_read(self) -> None:
        """Structural: for each category the reset request lands before
        the item reads whose ``current`` is asserted."""
        client = FakeBaselineU64(drift=_DRIFT)
        events: list[tuple[str, str]] = []
        real_reset = client.reset_config_category_to_default
        real_item = client.get_config_item

        def _reset(cat):
            events.append(("reset", cat))
            return real_reset(cat)

        def _item(cat, item):
            events.append(("item", cat))
            return real_item(cat, item)

        client.reset_config_category_to_default = _reset  # type: ignore[method-assign]
        client.get_config_item = _item  # type: ignore[method-assign]
        apply_factory_baseline(client)
        for cat in sorted(_U64E_COVERED):
            kinds = [k for k, c in events if c == cat]
            assert kinds and kinds[0] == "reset", f"{cat}: reads before the reset: {kinds}"
            assert "item" in kinds

    def test_a_frozen_item_fails_post_reset_by_name(self) -> None:
        """The #204 shape: the reset is accepted and the item does not move."""
        client = FakeBaselineU64(drift=_DRIFT, frozen={"REU Size"})
        with pytest.raises(U64BaselineError) as ei:
            apply_factory_baseline(client)
        msg = str(ei.value)
        assert "reset did not take" in msg
        assert CAT_CART in msg and "REU Size" in msg
        assert "16 MB" in msg and "2 MB" in msg, "current and default are named"
        assert ei.value.mismatched == {CAT_CART: {"REU Size": ("16 MB", "2 MB")}}
        # The rest was still reset: only the frozen item mismatches.
        assert client.mismatches() == {(CAT_CART, "REU Size"): ("16 MB", "2 MB")}

    def test_frozen_failure_is_raised_after_every_category(self) -> None:
        """A failing category does not stop the others being reset — the
        error is raised once, at the end, with the full mismatch map."""
        client = FakeBaselineU64(drift=_DRIFT, frozen={"REU Size", "CPU Speed"})
        with pytest.raises(U64BaselineError) as ei:
            apply_factory_baseline(client)
        resets = {cat for kind, cat in client.requests if kind == "reset"}
        assert resets == _U64E_COVERED
        assert set(ei.value.mismatched) == {CAT_CART, CAT_U64_SPECIFIC}
        assert ei.value.report.reset and set(ei.value.report.reset) == _U64E_COVERED

    def test_post_reset_mismatch_is_not_a_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = FakeBaselineU64(drift=_DRIFT, frozen={"REU Size"})
        with caplog.at_level(logging.DEBUG, logger=_BASELINE_LOGGER):
            with pytest.raises(U64BaselineError):
                apply_factory_baseline(client)


# --------------------------------------------------------------------------- #
# Never the global route, never the network stores                            #
# --------------------------------------------------------------------------- #

class TestExclusions:
    def test_excluded_categories_are_never_requested(self) -> None:
        client = FakeBaselineU64(drift={
            "Ethernet Settings": {"Use DHCP": "Disabled"},
            "Network Settings": {"Ultimate DMA Service": "Disabled"},
            "WiFi settings": {"WiFi": "Disabled"},
            **_DRIFT,
        })
        before = {cat: dict(client.state[cat]) for cat in BASELINE_EXCLUDED_CATEGORIES}
        apply_factory_baseline(client)
        touched = {cat for _kind, cat in client.requests}
        assert not touched & set(BASELINE_EXCLUDED_CATEGORIES)
        assert all(client.state[cat] == before[cat] for cat in before), (
            "the excluded stores must be byte-identical before/after"
        )
        assert not any(cat in BASELINE_EXCLUDED_CATEGORIES for cat, _i in client.gets), (
            "not even read: the entry path has no business in the network stores"
        )

    def test_global_route_is_never_used(self) -> None:
        client = FakeBaselineU64(drift=_DRIFT)
        apply_factory_baseline(client)
        assert ("global-reset", "*") not in client.requests

    @pytest.mark.parametrize("bad", ["Ethernet Settings", "Network Settings", "WiFi settings",
                                     "ethernet settings", "Network*",
                                     # Not exact never-touch names: only the substring
                                     # marker guard (_EXCLUDED_MARKERS) catches these,
                                     # so a future firmware store cannot slip in.
                                     "Ethernet Settings 2", "WiFi Client Settings",
                                     "Wi-Fi settings", "Secondary Network Settings"])
    def test_passing_an_excluded_or_glob_category_is_refused_before_any_request(
        self, bad: str
    ) -> None:
        client = FakeBaselineU64()
        with pytest.raises(ValueError, match="never"):
            apply_factory_baseline(client, categories=(CAT_CART, bad))
        assert client.requests == [] and client.gets == []

    @pytest.mark.parametrize("pattern", ["*", "Drive ? Settings", "SID*"])
    def test_a_glob_category_is_refused(self, pattern: str) -> None:
        """The firmware route matches globs; ``*`` would be the global reset
        by another name."""
        client = FakeBaselineU64()
        with pytest.raises(ValueError, match="pattern"):
            apply_factory_baseline(client, categories=(pattern,))
        assert client.requests == []

    def test_wire_level_the_entry_path_cannot_emit_the_global_route(self) -> None:
        """Structural, on the real client: record every request the entry
        path emits and assert the global route and the network stores are
        absent from the wire."""
        client = Ultimate64Client(HOST, write_mem_query_threshold=48, warn_unlocked=False)
        wire: list[tuple[str, str]] = []

        def _request(method, path, *, body=None, content_type=None, query=None):
            wire.append((method, path))
            if path == "/v1/configs":
                return 200, json.dumps({"categories": list(_FACTORY), "errors": []}).encode()
            if path.endswith(":reset_to_default"):
                cat = _decode_category(path[len("/v1/configs/"):-len(":reset_to_default")])
                return 200, json.dumps({"reset": [cat], "errors": []}).encode()
            parts = path[len("/v1/configs/"):].split("/")
            cat = _decode_category(parts[0])
            if len(parts) == 1:
                return 200, json.dumps({cat: {
                    item: cur for item, (cur, _d) in _FACTORY[cat].items()}, "errors": []}).encode()
            item = _decode_category(parts[1])
            cur, default = _FACTORY[cat][item]
            item_map = {"current": cur}
            if default is not None:
                item_map["default"] = default
                item_map["values"] = [default]
            else:
                item_map["presets"] = [""]
            return 200, json.dumps({cat: {item: item_map}, "errors": []}).encode()

        with patch.object(client, "_request", side_effect=_request):
            report = apply_factory_baseline(client)
        assert report.ok
        paths = [p for _m, p in wire]
        assert GLOBAL_RESET_PATH not in paths
        assert not any("Ethernet" in p or "Network" in p or "WiFi" in p for p in paths)
        puts = [p for m, p in wire if m != "GET"]
        assert puts and all(p.endswith(":reset_to_default") for p in puts)
        assert len(puts) == len(_U64E_COVERED)
        assert not any("SID%20Sockets%20Configuration" in p or "Clock%20Settings" in p
                       for p in paths), (
            "the SID socket store and the RTC are never on the wire"
        )
        assert any("Datasette%20Playback%20Clock" in p for p in paths), (
            "sanity: the Tape Settings item containing 'Clock' is still read"
        )


def _decode_category(segment: str) -> str:
    import urllib.parse
    return urllib.parse.unquote(segment)


# --------------------------------------------------------------------------- #
# Categories missing on the device / items without a default                  #
# --------------------------------------------------------------------------- #

#: The two covered stores only the C64U lists (#310), in C64U factory shape.
_C64U_ONLY_COVERED = frozenset({"Speaker Mixer", "Keyboard Lighting"})
#: What a U64E-shaped device (``_FACTORY``) actually resets.
_U64E_COVERED = frozenset(BASELINE_CATEGORIES) - _C64U_ONLY_COVERED
_C64U_ONLY_FACTORY: dict[str, dict[str, tuple[Any, Any]]] = {
    "Speaker Mixer": {"Speaker Enable": ("Enabled", "Enabled"),
                      "Vol UltiSid 1": ("0 dB", "0 dB")},
    "Keyboard Lighting": {"LedStrip Mode": ("Default", "Default"),
                          "Strip Intensity": (15, 15)},
}


class TestDeviceShape:
    def test_c64u_only_covered_stores_are_skipped_on_a_u64e(self) -> None:
        """#310 must not change a U64E run: neither store is listed there, so
        neither is requested, read or reported as reset."""
        client = FakeBaselineU64()            # U64E-shaped: lists neither
        assert not _C64U_ONLY_COVERED & set(client.list_configs())
        assert _C64U_ONLY_COVERED <= set(BASELINE_CATEGORIES)
        report = apply_factory_baseline(client)
        assert _C64U_ONLY_COVERED <= set(report.skipped)
        assert not _C64U_ONLY_COVERED & set(report.reset)
        assert not any(cat in _C64U_ONLY_COVERED for _k, cat in client.requests)
        assert not any(cat in _C64U_ONLY_COVERED for cat, _i in client.gets)
        assert report.ok

    def test_c64u_only_covered_stores_are_reset_where_listed(self) -> None:
        client = FakeBaselineU64(
            {**_FACTORY, **_C64U_ONLY_FACTORY},
            absent={"Clock Settings"},        # C64U-shaped
            drift={"Speaker Mixer": {"Speaker Enable": "Disabled"},
                   "Keyboard Lighting": {"LedStrip Mode": "Off"}},
        )
        report = apply_factory_baseline(client)
        assert _C64U_ONLY_COVERED <= set(report.reset)
        assert not _C64U_ONLY_COVERED & set(report.skipped)
        assert report.drifted["Speaker Mixer"]["Speaker Enable"] == ("Disabled", "Enabled")
        assert report.drifted["Keyboard Lighting"]["LedStrip Mode"] == ("Off", "Default")
        assert client.state["Speaker Mixer"]["Speaker Enable"] == "Enabled"
        assert client.state["Keyboard Lighting"]["LedStrip Mode"] == "Default"
        assert report.ok

    def test_a_c64u_only_reset_that_did_not_take_is_a_mismatch(self) -> None:
        client = FakeBaselineU64(
            {**_FACTORY, **_C64U_ONLY_FACTORY},
            drift={"Speaker Mixer": {"Speaker Enable": "Disabled"}},
            frozen={"Speaker Enable"},
        )
        with pytest.raises(U64BaselineError) as exc:
            apply_factory_baseline(client)
        assert exc.value.mismatched["Speaker Mixer"]["Speaker Enable"] == (
            "Disabled", "Enabled")

    def test_missing_categories_are_skipped_with_a_log_line(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The C64U's category set differs; absence is a skip, not an error."""
        absent = {"LED Strip Settings", "Tape Settings"}
        client = FakeBaselineU64(absent=absent)
        with caplog.at_level(logging.INFO, logger=_BASELINE_LOGGER):
            report = apply_factory_baseline(client)
        # _FACTORY is U64E-shaped: the C64U-only covered stores are absent too.
        assert set(report.skipped) == absent | _C64U_ONLY_COVERED
        assert set(report.reset).isdisjoint(report.skipped), (
            "a skipped category cannot also be reported as reset"
        )
        assert set(report.reset) == set(BASELINE_CATEGORIES) - absent - _C64U_ONLY_COVERED
        assert not any(cat in absent for _k, cat in client.requests)
        text = "\n".join(r.getMessage() for r in caplog.records)
        for cat in absent:
            assert cat in text and "skipp" in text
        assert report.ok

    def test_items_without_a_default_are_reported_not_asserted(self) -> None:
        client = FakeBaselineU64(drift={CAT_CART: {"Cartridge": "foo.crt"}})
        report = apply_factory_baseline(client)   # no raise: no default to assert
        assert report.unasserted[CAT_CART] == ("Cartridge",)
        assert (CAT_CART, "Cartridge") not in report.drifted_items()
        assert report.ok

    def test_a_category_the_firmware_did_not_reset_is_a_failure(self) -> None:
        """Listed by ``/v1/configs`` but the reset answered an empty list:
        the store did not match — report it rather than assert on stale
        reads."""
        client = FakeBaselineU64()
        real = client.reset_config_category_to_default
        client.reset_config_category_to_default = (  # type: ignore[method-assign]
            lambda cat: [] if cat == "Tape Settings" else real(cat)
        )
        with pytest.raises(U64BaselineError, match="Tape Settings"):
            apply_factory_baseline(client)

    def test_int_valued_items_compare_as_values(self) -> None:
        client = FakeBaselineU64(drift={"Drive A Settings": {"Drive Bus ID": 9}})
        report = apply_factory_baseline(client)
        assert report.drifted["Drive A Settings"]["Drive Bus ID"] == (9, 8)
        assert client.state["Drive A Settings"]["Drive Bus ID"] == 8


# --------------------------------------------------------------------------- #
# dry_run                                                                     #
# --------------------------------------------------------------------------- #

class TestDryRun:
    def test_dry_run_makes_no_state_changing_request(self) -> None:
        client = FakeBaselineU64(drift=_DRIFT)
        report = apply_factory_baseline(client, dry_run=True)
        assert client.requests == []
        assert client.mismatches(), "nothing was reset"
        assert report.dry_run is True
        assert report.reset == ()
        assert set(report.drifted_items()) == {
            (CAT_CART, "REU Size"), (CAT_CART, "RAM Expansion Unit"),
            (CAT_CART, CARTRIDGE_PREFERENCE_ITEM),
            (CAT_U64_SPECIFIC, "CPU Speed"), (CAT_U64_SPECIFIC, "Turbo Control"),
        }
        assert report.mismatched == {}, "nothing was asserted"


# --------------------------------------------------------------------------- #
# The unlocked notice (#194) — no second mechanism                            #
# --------------------------------------------------------------------------- #

@pytest.fixture
def default_lock_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    d = tmp_path / "locks"
    d.mkdir()
    monkeypatch.setattr(lock_mod, "_default_lock_dir", lambda create=True: d)
    monkeypatch.delenv(UNLOCKED_WARNING_ENV, raising=False)
    _reset_advisory_state()
    yield d
    _reset_advisory_state()


class TestUnlockedNotice:
    def test_calling_without_the_lock_logs_the_194_notice(
        self, default_lock_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = FakeBaselineU64()
        with caplog.at_level(logging.WARNING, logger=_BASELINE_LOGGER):
            apply_factory_baseline(client)
        notices = [r for r in caplog.records if UNLOCKED_NOTICE_PHRASE in r.getMessage()]
        assert len(notices) == 1
        assert "apply_factory_baseline" in notices[0].getMessage()
        assert HOST in notices[0].getMessage()

    def test_silent_when_this_process_holds_the_lock(
        self, default_lock_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        lock = lock_mod.DeviceLock(HOST, lock_dir=default_lock_dir)
        assert lock.acquire(timeout=1.0)
        try:
            with caplog.at_level(logging.WARNING, logger=_BASELINE_LOGGER):
                apply_factory_baseline(FakeBaselineU64())
        finally:
            lock.release()
        assert not [r for r in caplog.records if UNLOCKED_NOTICE_PHRASE in r.getMessage()]


    def test_silent_for_a_port_8080_client_under_its_host_and_port_lock(
        self, default_lock_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """#434: ``_LockedU64Manager`` locks ``host:port``, so asking about the
        bare host gave every device on another port a spurious notice."""
        real = Ultimate64Client(HOST, port=8080, warn_unlocked=False)

        class _OnPort8080(FakeBaselineU64):
            _device_key = real._device_key  # the key the real client carries

        lock = lock_mod.DeviceLock(f"{HOST}:8080", lock_dir=default_lock_dir)
        assert lock.acquire(timeout=1.0)
        try:
            with caplog.at_level(logging.WARNING, logger=_BASELINE_LOGGER):
                apply_factory_baseline(_OnPort8080())
        finally:
            lock.release()
        assert not [r for r in caplog.records if UNLOCKED_NOTICE_PHRASE in r.getMessage()]


# --------------------------------------------------------------------------- #
# Opt-in                                                                      #
# --------------------------------------------------------------------------- #

class TestOptIn:
    def test_env_name(self) -> None:
        assert BASELINE_ON_ENTRY_ENV == "U64_BASELINE_ON_ENTRY"

    @pytest.mark.parametrize("value,expected", [
        ("1", True), ("true", True), ("YES", True), ("on", True),
        ("0", False), ("", False), ("false", False), ("no", False),
    ])
    def test_env_parsing(self, monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, value)
        assert baseline_on_entry_enabled() is expected

    def test_prefixed_config_form_wins_for_the_manager_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One precedence for both paths (review re-read of ce4b0af): with
        ``C64TEST_U64_BASELINE_ON_ENTRY=0`` and ``U64_BASELINE_ON_ENTRY=1``
        HarnessConfig says off, so a bare create_manager must say off too."""
        monkeypatch.setenv("C64TEST_U64_BASELINE_ON_ENTRY", "0")
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        assert baseline_on_entry_enabled("ultimate") is False
        monkeypatch.setenv("C64TEST_U64_BASELINE_ON_ENTRY", "1")
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "0")
        assert baseline_on_entry_enabled("cbm") is True
        mgr = _LockedU64Manager(MagicMock(), baseline_on_entry=None)
        assert mgr._resolve_baseline(_instance_of_generation("cbm"))[0] is True

    def test_unset_defers_to_the_generation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The default is per generation — see
        ``tests/test_entry_baseline_default_on.py`` for the full contract.
        With no generation in hand the answer is the conservative one."""
        monkeypatch.delenv(BASELINE_ON_ENTRY_ENV, raising=False)
        monkeypatch.delenv("C64TEST_U64_BASELINE_ON_ENTRY", raising=False)
        assert baseline_on_entry_enabled("ultimate") is True
        assert baseline_on_entry_enabled("cbm") is True
        assert baseline_on_entry_enabled("unknown") is False
        assert baseline_on_entry_enabled() is False
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "0")
        assert baseline_on_entry_enabled("ultimate") is False
        assert baseline_on_entry_enabled("cbm") is False


def _instance_of_generation(generation: str) -> MagicMock:
    """An instance stand-in whose client grades as *generation*."""
    instance = MagicMock()
    instance.transport.client.capabilities.generation = generation
    return instance


def _mock_instance(client: Any, host: str = HOST) -> MagicMock:
    inst = MagicMock()
    inst.pid = None
    inst.device.host = host
    inst.transport = MagicMock()
    inst.transport.client = client
    return inst


class TestManagerPath:
    """``_LockedU64Manager.acquire`` runs the entry reset inside the lock."""

    def _locked(self, MockDeviceLock: MagicMock, order: list[str]) -> MagicMock:
        lock = MagicMock()
        lock.acquire_or_raise.side_effect = lambda **kw: order.append("lock")
        lock.release.side_effect = lambda: order.append("unlock")
        MockDeviceLock.return_value = lock
        return lock

    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_opted_out_makes_no_requests(self, MockDeviceLock: MagicMock) -> None:
        """``_LockedU64Manager``'s own parameter still defaults to False;
        the default-on decision lives at ``UnifiedManager``, which passes
        an explicit value.  Opted out means no requests at all."""
        order: list[str] = []
        self._locked(MockDeviceLock, order)
        client = FakeBaselineU64(drift=_DRIFT)
        inner = MagicMock()
        inner.acquire.return_value = _mock_instance(client)
        mgr = _LockedU64Manager(inner)
        mgr.acquire()
        assert client.requests == [] and client.gets == []
        assert client.mismatches(), "the drift is untouched when opted out"

    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_opted_in_resets_after_the_lock_and_before_handing_out(
        self, MockDeviceLock: MagicMock
    ) -> None:
        order: list[str] = []
        self._locked(MockDeviceLock, order)
        client = FakeBaselineU64(drift=_DRIFT)
        real_reset = client.reset_config_category_to_default

        def _reset(cat):
            order.append("reset")
            return real_reset(cat)

        client.reset_config_category_to_default = _reset  # type: ignore[method-assign]
        inner = MagicMock()
        inst = _mock_instance(client)
        inner.acquire.return_value = inst
        mgr = _LockedU64Manager(inner, baseline_on_entry=True)
        got = mgr.acquire()
        assert got is inst
        assert order[0] == "lock", "the reset must run INSIDE the lock"
        assert order.count("reset") == len(_U64E_COVERED)
        assert "unlock" not in order
        assert client.mismatches() == {}

    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_entry_reset_failure_releases_lock_and_device(
        self, MockDeviceLock: MagicMock
    ) -> None:
        order: list[str] = []
        self._locked(MockDeviceLock, order)
        client = FakeBaselineU64(drift=_DRIFT, frozen={"REU Size"})
        inner = MagicMock()
        inst = _mock_instance(client)
        inner.acquire.return_value = inst
        mgr = _LockedU64Manager(inner, baseline_on_entry=True)
        with pytest.raises(U64BaselineError, match="REU Size"):
            mgr.acquire()
        assert order[-1] == "unlock"
        inner.release.assert_called_once_with(inst)
        assert mgr._locks == {}

    @patch("c64_test_harness.backends.unified_manager.DeviceLock")
    def test_release_after_a_baselined_acquire(self, MockDeviceLock: MagicMock) -> None:
        order: list[str] = []
        lock = self._locked(MockDeviceLock, order)
        client = FakeBaselineU64()
        inner = MagicMock()
        inst = _mock_instance(client)
        inner.acquire.return_value = inst
        mgr = _LockedU64Manager(inner, baseline_on_entry=True)
        mgr.release(mgr.acquire())
        lock.release.assert_called_once()
        inner.release.assert_called_once_with(inst)

    def test_manager_refuses_the_entry_reset_without_the_device_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No DeviceLock available -> a bare client would run the reset
        unlocked.  An *explicit* ``baseline_on_entry=True``, which is what
        this test passes, is refused rather than degraded.  An *inherited*
        generation default is the other case and degrades to off with a
        WARNING instead (``TestDefaultDoesNotSilentlyArmWithoutTheLock`` in
        tests/test_entry_baseline_default_on.py); do not read this
        docstring as covering it."""
        monkeypatch.setattr(
            "c64_test_harness.backends.unified_manager._HAS_DEVICE_LOCK", False
        )
        with patch("c64_test_harness.backends.unified_manager.Ultimate64InstanceManager", create=True), \
             patch("c64_test_harness.backends.unified_manager.Ultimate64Device", create=True):
            with pytest.raises(RuntimeError, match="DeviceLock"):
                UnifiedManager(backend="u64", u64_hosts=[HOST], baseline_on_entry=True)

    def test_env_opts_the_manager_in(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The env var reaches the wrapper as the tri-state ``None`` and is
        re-read at acquire, where it beats the generation default — so it
        opts a C64U in, which is the whole point of an explicit opt-in."""
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        with patch("c64_test_harness.backends.unified_manager._LockedU64Manager") as Locked:
            UnifiedManager(backend="u64", u64_hosts=[HOST])
        assert Locked.call_args.kwargs["baseline_on_entry"] is None
        mgr = _LockedU64Manager(MagicMock(), baseline_on_entry=None)
        enabled, why, generation = mgr._resolve_baseline(
            _instance_of_generation("cbm"))
        assert enabled is True and BASELINE_ON_ENTRY_ENV in why
        assert generation is None, "the env decided; no probe was needed"

    def test_env_off_opts_the_manager_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The env var is the opt-out, and it beats the on-by-default
        'ultimate' generation."""
        monkeypatch.delenv("C64TEST_U64_BASELINE_ON_ENTRY", raising=False)
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "0")
        mgr = _LockedU64Manager(MagicMock(), baseline_on_entry=None)
        enabled, why, _gen = mgr._resolve_baseline(
            _instance_of_generation("ultimate"))
        assert enabled is False and BASELINE_ON_ENTRY_ENV in why

    def test_explicit_false_beats_the_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        with patch("c64_test_harness.backends.unified_manager._LockedU64Manager") as Locked:
            UnifiedManager(backend="u64", u64_hosts=[HOST], baseline_on_entry=False)
        assert Locked.call_args.kwargs["baseline_on_entry"] is False

    def test_documented_wiring_lets_the_shell_switch_work(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """REFERENCE says ``UnifiedManager(..., baseline_on_entry=cfg.u64_baseline_on_entry)``.
        With a default config that must not pass an explicit False that
        beats ``U64_BASELINE_ON_ENTRY=1`` (review should-fix 3): the field
        is tri-state and its default defers to the env."""
        from c64_test_harness.config import HarnessConfig

        cfg = HarnessConfig()
        assert cfg.u64_baseline_on_entry is None
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        with patch("c64_test_harness.backends.unified_manager._LockedU64Manager") as Locked:
            UnifiedManager(backend="u64", u64_hosts=[HOST],
                           baseline_on_entry=cfg.u64_baseline_on_entry)
        assert Locked.call_args.kwargs["baseline_on_entry"] is None
        mgr = _LockedU64Manager(MagicMock(), baseline_on_entry=None)
        assert mgr._resolve_baseline(_instance_of_generation("cbm"))[0] is True

    def test_vice_backend_ignores_the_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(BASELINE_ON_ENTRY_ENV, "1")
        with patch("c64_test_harness.backends.unified_manager.ViceInstanceManager"):
            mgr = UnifiedManager(backend="vice", baseline_on_entry=True)
        assert mgr.backend == "vice"


# --------------------------------------------------------------------------- #
# The SID socket store and the RTC: never touched                             #
# --------------------------------------------------------------------------- #
#
# ``SID Sockets Configuration`` carries items whose value the firmware
# derives from SID detection at boot (U64E, two 8580s, 2026-09-05: '8580' /
# 'Enabled' / '22 nF' against defaults 'None' / 'Disabled' / '470 pF',
# unchanged across a physical power-cycle, n=1).  Exempting them from the
# comparison was the first fix; the adversarial review showed the reset PUT
# itself is the damage (the store's effectuate powers the sockets off), so
# the whole category is never-touch.  The generic ``exempt=`` fallback stays
# for the class.

_SID_SOCKETS = "SID Sockets Configuration"
_DETECTION_DERIVED: dict[str, tuple[str, str]] = {
    "SID Detected Socket 1": ("8580", "None"),
    "SID Detected Socket 2": ("8580", "None"),
    "SID Socket 1": ("Enabled", "Disabled"),
    "SID Socket 2": ("Enabled", "Disabled"),
    "SID Socket 1 Capacitors": ("22 nF", "470 pF"),
    "SID Socket 2 Capacitors": ("22 nF", "470 pF"),
}


class TestSidSocketStoreIsNeverTouched:
    def test_no_exemption_set_survives(self) -> None:
        """The six-item ``DETECTION_DERIVED_ITEMS`` set was dropped with the
        category: an assertion-level exemption left the reset PUT (the
        damage) in place, and the literal six were incomplete anyway — on
        a 6581 bench detection also writes ``SID Socket 1/2 1K Ohm
        Resistor`` (u64_config.cc:704/708).  The store is never-touch;
        ``exempt=`` is the per-run fallback for the class."""
        import c64_test_harness as pkg
        from c64_test_harness.backends import ultimate64_baseline as mod

        assert not hasattr(mod, "DETECTION_DERIVED_ITEMS")
        assert "DETECTION_DERIVED_ITEMS" not in pkg.__all__
        assert not hasattr(pkg, "DETECTION_DERIVED_ITEMS")

    def test_sids_fitted_device_passes_with_the_store_untouched(self) -> None:
        """Before the fix the six raised 'reset did not take'; after the
        first fix they were exempt but the store was still reset (powering
        the sockets off).  Now: no reset, no read, clean report."""
        client = FakeBaselineU64()          # _FACTORY carries the six != default
        report = apply_factory_baseline(client)
        assert report.ok
        assert _SID_SOCKETS not in report.reset
        assert _SID_SOCKETS not in report.skipped
        assert _SID_SOCKETS not in report.mismatched and _SID_SOCKETS not in report.drifted
        assert not any(cat == _SID_SOCKETS for _k, cat in client.requests), "never reset, never PUT"
        assert not any(cat == _SID_SOCKETS for cat, _i in client.gets), "not even read"
        assert client.state[_SID_SOCKETS] == {i: c for i, (c, _d) in _DETECTION_DERIVED.items()}

    def test_the_rtc_is_never_touched_either(self) -> None:
        client = FakeBaselineU64()          # Clock Settings reads 2026 vs default 2015
        report = apply_factory_baseline(client)
        assert report.ok
        assert "Clock Settings" not in report.reset and "Clock Settings" not in report.skipped
        assert not any(cat == "Clock Settings" for _k, cat in client.requests)
        assert not any(cat == "Clock Settings" for cat, _i in client.gets)
        assert client.state["Clock Settings"]["Year"] == 2026

    @pytest.mark.parametrize("cat", [_SID_SOCKETS, "Clock Settings", "sid sockets configuration"])
    def test_passing_the_store_as_a_category_is_refused_with_the_reason(self, cat: str) -> None:
        client = FakeBaselineU64()
        with pytest.raises(ValueError) as ei:
            apply_factory_baseline(client, categories=(CAT_CART, cat))
        msg = str(ei.value)
        assert "never" in msg
        assert ("POWERED OFF" in msg) or ("RTC" in msg), "the refusal names the reason"
        assert client.requests == [] and client.gets == []


class TestCallerExemption:
    """The generic fallback for the detection-derived class, on a covered
    category: a post-reset mismatch on a non-exempt item is a hard failure
    whose message says how to exempt; an exempt item is listed apart."""

    _CAT, _ITEM = CAT_U64_SPECIFIC, "Badline Timing"

    def test_a_non_exempt_mismatch_is_a_failure_that_names_the_remedy(self) -> None:
        client = FakeBaselineU64(drift={self._CAT: {self._ITEM: "Disabled"}}, frozen={self._ITEM})
        with pytest.raises(U64BaselineError) as ei:
            apply_factory_baseline(client)
        msg = str(ei.value)
        assert self._ITEM in msg and "Disabled" in msg and "Enabled" in msg
        assert "exempt=" in msg and "BASELINE_NEVER_TOUCH" in msg, (
            "the message must say how to declare an exemption, per run and for good"
        )
        assert ei.value.mismatched == {self._CAT: {self._ITEM: ("Disabled", "Enabled")}}
        assert ei.value.report.detection_derived == {}

    def test_caller_exemption_is_honoured_and_reported_apart(self) -> None:
        client = FakeBaselineU64(drift={self._CAT: {self._ITEM: "Disabled"}}, frozen={self._ITEM})
        report = apply_factory_baseline(client, exempt=[(self._CAT, self._ITEM)])
        assert report.ok
        assert report.mismatched == {}
        assert report.detection_derived == {self._CAT: {self._ITEM: ("Disabled", "Enabled")}}
        assert self._ITEM not in report.drifted.get(self._CAT, {})
        assert ("reset", self._CAT) in client.requests, "the category is still reset"
        assert not [r for r in client.requests if r[0] == "put"], "never PUT"

    def test_an_exempt_item_at_default_is_still_listed(self) -> None:
        client = FakeBaselineU64()
        report = apply_factory_baseline(client, exempt=[(self._CAT, self._ITEM)])
        assert report.detection_derived[self._CAT][self._ITEM] == ("Enabled", "Enabled")

    @pytest.mark.parametrize("bad", [("Ethernet Settings", "Use DHCP"), (_SID_SOCKETS, "SID Socket 1"),
                                     ("Clock Settings", "Year"), ("Drive * Settings", "Drive")])
    def test_exemption_cannot_name_a_never_touch_store_or_a_glob(self, bad) -> None:
        client = FakeBaselineU64()
        with pytest.raises(ValueError):
            apply_factory_baseline(client, exempt=[bad])
        assert client.requests == []

    def test_summary_counts_the_exempt_items(self) -> None:
        client = FakeBaselineU64()
        report = apply_factory_baseline(client, exempt=[(self._CAT, self._ITEM)])
        assert "1 detection-derived" in report.summary()


class TestPackageSurface:
    def test_exported_from_the_package_root(self) -> None:
        import c64_test_harness as pkg

        for name in ("apply_factory_baseline", "BaselineReport", "U64BaselineError",
                     "BASELINE_CATEGORIES", "BASELINE_EXCLUDED_CATEGORIES",
                     "BASELINE_ON_ENTRY_ENV"):
            assert name in pkg.__all__
            assert getattr(pkg, name) is not None

    def test_baseline_error_is_an_ultimate64_error(self) -> None:
        from c64_test_harness.backends.ultimate64_client import Ultimate64Error

        assert issubclass(U64BaselineError, Ultimate64Error)


# --------------------------------------------------------------------------- #
# The read-only table comparison (tests/test_entry_baseline_table_live.py)     #
# --------------------------------------------------------------------------- #

_TABLE_LIVE = Path(__file__).resolve().parent / "test_entry_baseline_table_live.py"
#: The only client methods the table comparison may call: bodyless GETs.
_TABLE_LIVE_CLIENT_CALLS = frozenset({"get_info", "list_configs", "get_config_category"})


def _table_live_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("_table_live_under_test", _TABLE_LIVE)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _client_calls(source: str) -> set[str]:
    """Every ``client.<method>(...)`` called in *source*."""
    import ast

    return {
        node.func.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "client"
    }


class TestTableLiveModule:
    """Gating and read-only-ness of the #342 live comparison, without a device."""

    def test_the_c64u_needs_its_own_gate(self) -> None:
        mod = _table_live_module()
        rec, why = mod.record_for("cbm", c64u_allowed=False)
        assert rec is None and mod.C64U_ENV in why
        recs = mod.BASELINE_RECORDED_CATEGORY_SETS
        cats = sorted(_C64U_CATEGORIES_2026_09_15)
        rec, _why = mod.record_for(
            "cbm", cats, c64u_allowed=True, firmware_version="1.1.0")
        assert rec is recs["cbm"]
        rec, _why = mod.record_for(
            "cbm", cats, c64u_allowed=True, firmware_version="1.2.1")
        assert rec is recs["cbm-1.2.1"]
        # Same category list, no version, no counts: a tie, no guess.
        rec, why = mod.record_for("cbm", cats, c64u_allowed=True)
        assert rec is None and "ambiguous" in why

    def test_firmware_version_and_counts_pick_between_cbm_records(self) -> None:
        mod = _table_live_module()
        recs = mod.BASELINE_RECORDED_CATEGORY_SETS
        cats = sorted(_C64U_CATEGORIES_2026_09_15)
        for key in ("cbm", "cbm-1.2.1"):
            counts = {c: n.items for c, n in recs[key].item_counts.items()}
            # Unknown version: the counts decide.
            assert mod.recorded_set_for("cbm", cats, None, counts) is recs[key]
            assert mod.recorded_set_for("cbm", cats, "9.9.9", counts) is recs[key]
            # A known version wins over contradicting counts.
        old = {c: n.items for c, n in recs["cbm"].item_counts.items()}
        assert mod.recorded_set_for("cbm", cats, "1.2.1", old) is recs["cbm-1.2.1"]
        # Counts equidistant from both records: still no guess.
        half = dict(old)
        half["Audio Mixer"] = 21
        half["U64 Specific Settings"] = 29
        half["User Interface Settings"] = 99
        assert mod.recorded_set_for("cbm", cats, None, half) is None
        # A version of another generation's record does not leak across.
        assert mod.recorded_set_for("ultimate", sorted(_U64E_CATEGORIES_2026_09_12),
                                    "1.2.1") is recs["ultimate"]

    def test_recorded_set_for_strips_and_takes_the_last_candidate(self) -> None:
        mod = _table_live_module()
        recs = mod.BASELINE_RECORDED_CATEGORY_SETS
        cats = sorted(_C64U_CATEGORIES_2026_09_15)
        assert mod.recorded_set_for("cbm", cats, " 1.2.1 ") is recs["cbm-1.2.1"]
        # No category listing: the version alone can still leave one record.
        assert mod.recorded_set_for("cbm", None, "1.2.1") is recs["cbm-1.2.1"]
        assert mod.recorded_set_for("cbm", None, "1.1.0") is recs["cbm"]
        assert mod.recorded_set_for("cbm", None, None) is None

    def test_the_version_never_picks_the_other_hardware(self) -> None:
        """Hardware (the category list) is decided before the version."""
        import dataclasses
        from unittest import mock
        mod = _table_live_module()
        recs = dict(mod.BASELINE_RECORDED_CATEGORY_SETS)
        recs["ultimate"] = dataclasses.replace(recs["ultimate"], firmware="3.15b")
        from c64_test_harness.backends import ultimate64_baseline as base
        with mock.patch.object(base, "BASELINE_RECORDED_CATEGORY_SETS", recs):
            elite = sorted(_U64E_CATEGORIES_2026_09_12)
            c64u = sorted(_C64U_3_15A_CATEGORIES)
            assert mod.recorded_set_for("ultimate", elite, "3.15a") is recs["ultimate"]
            assert mod.recorded_set_for("ultimate", c64u, "3.15b") is recs["ultimate-c64u"]

    def test_pick_record_reads_counts_for_an_unrecorded_release(self) -> None:
        mod = _table_live_module()
        recs = mod.BASELINE_RECORDED_CATEGORY_SETS
        cats = sorted(_C64U_CATEGORIES_2026_09_15)
        info = {"product": "C64 Ultimate", "firmware_version": "1.2.2"}
        gen = mod.DeviceCapabilities.from_info(info).generation
        assert gen == "cbm"
        # The recorded version picks without reading anything.
        known = dict(info, firmware_version="1.2.1")
        rec, _ = mod.pick_record(known, cats, c64u_allowed=True,
                                 read_counts=lambda: pytest.fail("read"))
        assert rec is recs["cbm-1.2.1"]
        # Unrecorded version: ambiguous without counts, resolved with them.
        rec, why = mod.pick_record(info, cats, c64u_allowed=True)
        assert rec is None and why.startswith("ambiguous")
        counts = {c: n.items for c, n in recs["cbm-1.2.1"].item_counts.items()}
        rec, _ = mod.pick_record(info, cats, c64u_allowed=True,
                                 read_counts=lambda: counts)
        assert rec is recs["cbm-1.2.1"]
        # The C64 Ultimate gate holds through pick_record, before any read.
        rec, why = mod.pick_record(known, cats, c64u_allowed=False,
                                   read_counts=lambda: pytest.fail("read"))
        assert rec is None and why.startswith("device answers as the C64 Ultimate")

    def test_the_u64e_needs_no_second_gate(self) -> None:
        mod = _table_live_module()
        rec, why = mod.record_for(
            "ultimate", sorted(_U64E_CATEGORIES_2026_09_12), c64u_allowed=False)
        assert rec is mod.BASELINE_RECORDED_CATEGORY_SETS["ultimate"] and why == ""

    def test_the_ultimate_line_has_a_record_per_hardware_type(self) -> None:
        """#641: generation alone does not tell the Elite from C64 Ultimate
        hardware on Ultimate-line firmware; the category list does."""
        mod = _table_live_module()
        recs = mod.BASELINE_RECORDED_CATEGORY_SETS
        for key, cats in (("ultimate", _U64E_CATEGORIES_2026_09_12),
                          ("ultimate-c64u", _C64U_3_15A_CATEGORIES)):
            rec, why = mod.record_for("ultimate", sorted(cats), c64u_allowed=False)
            assert rec is recs[key] and why == "", key
        # Without a category list the generation is ambiguous: no guess.
        rec, why = mod.record_for("ultimate", c64u_allowed=False)
        assert rec is None and "ambiguous" in why

    @pytest.mark.parametrize("listing", [
        [],
        sorted(_U64E_CATEGORIES_2026_09_12 | {"Speaker Mixer"}),
    ])
    def test_a_tie_between_records_selects_none(self, listing) -> None:
        """An empty listing, or one with both distinguishing stores, is
        equally far from both Ultimate-line records: no guess, and the
        table module says so instead of picking one or crashing."""
        mod = _table_live_module()
        assert mod.recorded_set_for("ultimate", listing) is None
        rec, why = mod.record_for("ultimate", listing, c64u_allowed=False)
        assert rec is None and "ambiguous" in why

    def test_a_drifted_listing_still_selects_its_nearest_record(self) -> None:
        """A new store on a known device must surface as a diff, not as
        'no record'."""
        mod = _table_live_module()
        recs = mod.BASELINE_RECORDED_CATEGORY_SETS
        drifted = sorted(_C64U_3_15A_CATEGORIES | {"Brand New Store"})
        rec, _ = mod.record_for("ultimate", drifted, c64u_allowed=False)
        assert rec is recs["ultimate-c64u"]
        drifted = sorted(_U64E_CATEGORIES_2026_09_12 - {"Tape Settings"})
        rec, _ = mod.record_for("ultimate", drifted, c64u_allowed=False)
        assert rec is recs["ultimate"]

    @pytest.mark.parametrize("generation", ["unknown", None, "future-line"])
    @pytest.mark.parametrize("allowed", [False, True])
    def test_an_ungraded_device_has_no_record(self, generation, allowed) -> None:
        rec, why = _table_live_module().record_for(generation, c64u_allowed=allowed)
        assert rec is None and "no recorded table" in why

    @pytest.mark.parametrize("gen", ["ultimate", "ultimate-c64u", "cbm"])
    def test_live_totals_bucket_like_the_record(self, gen: str) -> None:
        mod = _table_live_module()
        record = mod.BASELINE_RECORDED_CATEGORY_SETS[gen]
        counts = {c: e.items for c, e in record.item_counts.items()}
        assert mod.totals_for(counts) == dict(record.totals)
        bumped = {**counts, "Tape Settings": counts["Tape Settings"] + 1}
        assert mod.totals_for(bumped) != dict(record.totals)

    @pytest.mark.parametrize("gen,reported", [
        ("ultimate", "3.15a"),
        ("ultimate", " 3.15a\n"),           # whitespace around the version
        ("ultimate-c64u", "3.15a"),
        ("cbm", "1.1.0"),
    ])
    def test_firmware_version_string_matches(self, gen: str, reported: str) -> None:
        mod = _table_live_module()
        record = mod.BASELINE_RECORDED_CATEGORY_SETS[gen]
        # The record's firmware carries a build suffix ("3.15a (development build ...)");
        # only the version string is compared.
        assert " " in record.firmware
        assert mod.firmware_mismatch(record, reported) == ""

    @pytest.mark.parametrize("gen,reported", [
        ("ultimate", "3.16"),
        ("ultimate", "3.15"),               # the public release, not the 3.15a build
        ("ultimate", "3.15a-85"),           # a build suffix the device does not report
        ("ultimate-c64u", "3.15"),
        ("cbm", "1.1.1"),
        ("cbm", None),
        ("cbm", ""),
    ])
    def test_firmware_version_string_mismatch_names_both(self, gen, reported) -> None:
        mod = _table_live_module()
        record = mod.BASELINE_RECORDED_CATEGORY_SETS[gen]
        why = mod.firmware_mismatch(record, reported)
        assert why and record.firmware in why and repr(reported).strip("'") in why

    def test_the_module_calls_only_bodyless_gets(self) -> None:
        calls = _client_calls(_TABLE_LIVE.read_text(encoding="utf-8"))
        # Vacuity guard: the scan must see the calls the module does make.
        assert calls == _TABLE_LIVE_CLIENT_CALLS, sorted(calls)

    @pytest.mark.parametrize("added", [
        "client.set_config_item('Audio Mixer', 'Vol UltiSid 1', '0 dB')",
        "client.liveness_probe()",
        "client._request('POST', '/v1/machine:writemem')",
    ])
    def test_the_read_only_scan_can_fail(self, added: str) -> None:
        source = _TABLE_LIVE.read_text(encoding="utf-8") + f"\n\ndef _x(client):\n    {added}\n"
        assert _client_calls(source) - _TABLE_LIVE_CLIENT_CALLS, added

    def test_the_module_is_gated_and_never_asks_to_mutate(self) -> None:
        mod = _table_live_module()
        reasons = [m.kwargs.get("reason", "") for m in mod.pytestmark]
        assert any(mod.LIVE_ENV in r for r in reasons)
        assert any("U64_HOST" in r for r in reasons)
        # Read-only, so no mutate gate: nothing may read that switch.
        assert not any("U64_ALLOW_MUTATE" in r for r in reasons)
        assert "environ.get(\"U64_ALLOW_MUTATE\")" not in _TABLE_LIVE.read_text(encoding="utf-8")
