#!/usr/bin/env python3
"""The supply read: cells with the words that turned them off, limits with places in use, what lapsed, readings with age.

One test method per check T0-T17. The state is in memory; no test creates a file and no test needs a project or a home.
"""

from __future__ import annotations

import ast
import copy
import json
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(_ROOT / "ananta/src"))
sys.path.insert(0, str(_ROOT / "plugins/agent_messaging_plugin/src"))

from _real_state_fake import _STANDARDIZER_COLUMNS, RealShapeState  # noqa: E402
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE as NS  # noqa: E402
from model_cell_enablement_smoke import cell, change, typed  # noqa: E402
from session_limits_smoke import NOW, SESSIONS, add_session, put, session_row, write  # noqa: E402

from agent_messaging_plugin import model_cell_enablement as policy  # noqa: E402
from agent_messaging_plugin import session_limits as limits  # noqa: E402
from agent_messaging_plugin import supply_read as supply  # noqa: E402
from agent_messaging_plugin.model_capability_store import CatalogError  # noqa: E402
from agent_messaging_plugin.schema import (  # noqa: E402
    TABLE_ALLOWANCE_POOL_READING as READINGS,
)
from agent_messaging_plugin.schema import (  # noqa: E402
    TABLE_MODEL_CAPABILITY_CELL as CELLS,
)
from agent_messaging_plugin.schema import (  # noqa: E402
    TABLE_MODEL_CELL_POLICY as POLICY,
)
from agent_messaging_plugin.schema import (  # noqa: E402
    get_allowance_pool_reading_schema,
    get_managed_session_schema,
    get_model_capability_cell_schema,
    get_model_capability_observation_schema,
    get_model_capability_refresh_run_schema,
    get_model_cell_policy_schema,
)

DATA_BYTES = 16128
ESCAPED = 'w"\\é'  # a quote, a backslash and a two-byte character: each grows when escaped


def supply_state() -> RealShapeState:
    state = RealShapeState()
    tables = (
        limits.get_session_limit_schema_definition().tables[limits.TABLE_SESSION_LIMIT],
        get_managed_session_schema(),
        get_model_capability_cell_schema(),
        get_model_capability_observation_schema(),
        get_model_capability_refresh_run_schema(),
        get_model_cell_policy_schema(),
        get_allowance_pool_reading_schema(),
    )
    for table in tables:
        state._enforced_columns[table.table_name] = frozenset(table.columns) | _STANDARDIZER_COLUMNS
    return state


def read(state: RealShapeState, kind: str | None = None) -> dict[str, Any]:
    return supply.read_supply(typed(state), kind=kind, now=NOW)


def add_cells(state: RealShapeState, *models: str, runtime: str = "codex") -> None:
    for model in models:
        write(state, CELLS, cell(model, runtime=runtime))


def off(state: RealShapeState, model: str, words: str, **params: Any) -> str:
    """A rule that switches one model off; its identifier."""
    return str(change(state, selector={"model": model}, enabled=False, words=words, reason="fixture", **params)["rule_id"])


def reading(state: RealShapeState, pool: str, *, as_of: Any, next_reset_at: Any = None, expires_at: Any = None) -> None:
    write(
        state,
        READINGS,
        {
            "profile_id": "profile-a",
            "pool_id": pool,
            "native_unit": "provider_reported_usage",
            "consumed": 12.5,
            "remaining": 87.5,
            "as_of": as_of.isoformat(),
            "next_reset_at": None if next_reset_at is None else next_reset_at.isoformat(),
            "expires_at": None if expires_at is None else expires_at.isoformat(),
            "source": "fixture",
            "recorded_by": "fixture",
            "recorded_at": as_of.isoformat(),
        },
    )


def serialized(data: dict[str, Any]) -> int:
    return len(json.dumps(data, ensure_ascii=True).encode("utf-8"))


def echoed_texts(data: dict[str, Any]) -> list[str]:
    """Every free-text value the read echoes."""
    texts = [str(data["kind"])] if data["kind"] is not None else []
    texts += [str(row["words"]) for row in (*data["off_rules"], *data["limits"], *data["lapsed"]["rules"], *data["lapsed"]["limits"])]
    texts += [str(row["off_words"]) for row in data["cells"] if "off_words" in row]
    return [*texts, *data["advisories"]]


class SupplyReadSmoke(unittest.TestCase):
    def test_t0_the_module_is_this_worktrees(self) -> None:
        self.assertTrue(Path(supply.__file__).resolve().is_relative_to(_ROOT), supply.__file__)

    def test_t1_everything_off_then_planning_on_fable_shows_only_fable_on(self) -> None:
        state = supply_state()
        add_cells(state, "claude-fable-5-1", "claude-sonnet-5-5", runtime="claude_code")
        add_cells(state, "gpt-6-sol")
        change(state, selector={}, enabled=False, words="everything off for now", reason="fixture")
        change(state, selector={"model_family_prefix": "claude-fable"}, enabled=True, kind="planning", words="planning may use Fable", reason="fixture")
        first = policy.read_policy(typed(state)).rules[0].id
        self.assertEqual(policy.rule_words(typed(state), policy.read_policy(typed(state)).rules), {}, "both rules carry their own words, so none is recovered from history")
        planning = read(state, "planning")
        self.assertEqual([(row["model"], row["on"]) for row in planning["cells"]], [("claude-fable-5-1", True), ("claude-sonnet-5-5", False), ("gpt-6-sol", False)])
        self.assertEqual([row.get("off_by") for row in planning["cells"]], [None, first, first])
        self.assertEqual(planning["off_rules"], [{"rule_id": first, "words": "everything off for now", "cells_off": 2}])
        self.assertEqual(planning["cells_total"], {"on": 1, "off": 2})
        self.assertEqual(planning["kind"], "planning")
        for kind in ("author", None):
            answer = read(state, kind)
            self.assertEqual(answer["cells_total"], {"on": 0, "off": 3})
            self.assertEqual([row["on"] for row in answer["cells"]], [False, False, False])
            self.assertEqual([row["cells_off"] for row in answer["off_rules"]], [3])
            self.assertEqual(answer["kind"], kind)

    def test_t2_a_limit_with_two_of_five_places_in_use_shows_2_and_5(self) -> None:
        state = supply_state()
        limit_id = put(state, {"runtime": "codex"}, 5, "five codex", second=1)
        add_session(state, "agi-a")
        add_session(state, "agi-b")
        self.assertEqual(read(state)["limits"], [{"limit_id": limit_id, "selector": {"runtime": "codex"}, "sessions": 5, "in_use": 2, "words": "five codex"}])

    def test_t3_hand_started_ended_and_canary_sessions_are_not_places_in_use(self) -> None:
        state = supply_state()
        put(state, {"runtime": "codex"}, 5, "five codex", second=1)
        put(state, {}, 0, "start nothing new", second=2)
        add_session(state, "agi-a")
        add_session(state, "agi-b")
        write(state, SESSIONS, {**session_row("agi-hand"), "session_origin": "registered"})
        add_session(state, "agi-gone", lifecycle="terminated")
        write(state, SESSIONS, {**session_row("agi-canary"), "session_origin": "synthetic"})
        rows = read(state)["limits"]
        self.assertEqual([(row["words"], row["sessions"], row["in_use"]) for row in rows], [("five codex", 5, 2), ("start nothing new", 0, 2)])

    def test_t4_a_rule_or_limit_that_lapsed_in_the_last_day_is_listed_as_lapsed(self) -> None:
        state = supply_state()
        add_cells(state, "m-a")
        end = (NOW - timedelta(hours=3)).isoformat()
        rule_id = off(state, "m-a", "pause until noon", ends_at=end)
        limit_id = put(state, {"runtime": "codex"}, 2, "two until nine", second=1, ends_at=end)
        answer = read(state)
        self.assertEqual(answer["lapsed"]["rules"], [{"rule_id": rule_id, "words": "pause until noon", "ends_at": "2026-11-15T09:00:00+00:00"}])
        self.assertEqual(answer["lapsed"]["limits"], [{"limit_id": limit_id, "words": "two until nine", "ends_at": "2026-11-15T09:00:00+00:00"}])
        self.assertEqual(answer["limits"], [])
        self.assertEqual([row["on"] for row in answer["cells"]], [True])

    def test_t5_a_rule_or_limit_that_lapsed_more_than_a_day_ago_is_listed_nowhere(self) -> None:
        for hours, listed in ((30, False), (24, False), (0, True)):
            with self.subTest(hours=hours):
                state = supply_state()
                add_cells(state, "m-a")
                end = (NOW - timedelta(hours=hours)).isoformat()
                rule_id = off(state, "m-a", "ended", ends_at=end)
                limit_id = put(state, {"runtime": "codex"}, 1, "ended", second=1, ends_at=end)
                answer = read(state)
                self.assertEqual(answer["limits"], [])
                if listed:
                    self.assertEqual([row["rule_id"] for row in answer["lapsed"]["rules"]], [rule_id])
                    self.assertEqual([row["limit_id"] for row in answer["lapsed"]["limits"]], [limit_id])
                else:
                    self.assertEqual(answer["lapsed"], {"rules": [], "limits": [], "rules_not_shown": 0, "limits_not_shown": 0})

    def test_t6_readings_show_current_ones_with_their_age_and_count_expired_ones(self) -> None:
        state = supply_state()
        empty = read(state)
        self.assertEqual((empty["readings"], empty["readings_expired"], empty["advisories"]), ([], 0, []))
        reading(state, "current", as_of=NOW - timedelta(minutes=5), next_reset_at=NOW + timedelta(hours=2))
        row = {"profile_id": "profile-a", "pool_id": "current", "consumed": 12.5, "remaining": 87.5, "age_seconds": 300, "expires_at": "2026-11-15T14:00:00+00:00"}
        current = read(state)
        self.assertEqual((current["readings"], current["readings_expired"]), ([row], 0))
        reading(state, "expired", as_of=NOW - timedelta(hours=3), expires_at=NOW - timedelta(hours=1))
        reading(state, "future", as_of=NOW + timedelta(minutes=5), next_reset_at=NOW + timedelta(hours=2))
        answer = read(state)
        self.assertEqual(answer["readings"], [row])
        self.assertEqual((answer["readings_expired"], answer["readings_not_shown"]), (1, 0))

    def test_t7_cells_off_rules_and_words_are_bounded(self) -> None:
        state = supply_state()
        add_cells(state, *(f"m-{index:02d}" for index in range(40)), *(f"off-{index}" for index in range(6)))
        change(state, selector={"model_family_prefix": "off-"}, enabled=False, words="six off", reason="fixture")
        answer = read(state)
        self.assertEqual(len(answer["cells"]), supply.CELLS_SHOWN)
        self.assertTrue(all(row["on"] for row in answer["cells"]))
        self.assertEqual((answer["cells_total"], answer["cells_not_shown"]), ({"on": 40, "off": 6}, {"on": 10, "off": 6}))
        many = supply_state()
        add_cells(many, *(f"x-{index}" for index in range(8)))
        for index in range(8):
            off(many, f"x-{index}", f"switch off {index}")
        answer = read(many)
        self.assertEqual((len(answer["off_rules"]), answer["off_rules_not_shown"]), (supply.OFF_RULES_SHOWN, 2))
        long = supply_state()
        add_cells(long, "wordy")
        off(long, "wordy", "é" * 200)
        answer = read(long)
        row = answer["off_rules"][0]
        self.assertTrue(row["truncated"])
        self.assertLessEqual(len(row["words"].encode("utf-8")), supply.WORDS_MAX)
        self.assertTrue(row["words"].endswith(supply.TRUNCATED))
        self.assertTrue(answer["cells"][0]["truncated"])
        self.assertLessEqual(serialized(answer), DATA_BYTES)

    def test_t8_limits_lapsed_and_readings_are_bounded(self) -> None:
        state = supply_state()
        add_cells(state, *(f"lr-{index}" for index in range(6)))
        for index in range(10):
            put(state, {"model": f"gpt-{index}"}, 1, f"limit {index}", second=index + 1)
        for index in range(6):
            end = (NOW - timedelta(hours=index + 1)).isoformat()
            off(state, f"lr-{index}", f"lapsed rule {index}", ends_at=end)
            put(state, {"model": f"gone-{index}"}, 1, f"lapsed limit {index}", second=index + 20, ends_at=end)
        for index in range(10):
            reading(state, f"pool-{index}", as_of=NOW - timedelta(minutes=1), next_reset_at=NOW + timedelta(hours=1))
        answer = read(state)
        self.assertEqual((len(answer["limits"]), answer["limits_not_shown"]), (supply.LIMITS_SHOWN, 2))
        lapsed = answer["lapsed"]
        self.assertEqual((len(lapsed["rules"]), lapsed["rules_not_shown"], len(lapsed["limits"]), lapsed["limits_not_shown"]), (supply.LAPSED_SHOWN, 2, supply.LAPSED_SHOWN, 2))
        self.assertEqual([row["words"] for row in lapsed["rules"]], [f"lapsed rule {index}" for index in range(4)])
        self.assertEqual([row["words"] for row in lapsed["limits"]], [f"lapsed limit {index}" for index in range(4)])
        self.assertEqual((len(answer["readings"]), answer["readings_not_shown"]), (supply.READINGS_SHOWN, 2))

    def test_t9_the_result_stays_under_the_size_budget_at_the_bounds(self) -> None:
        state = supply_state()
        words = "é" * 127
        add_cells(state, *(f"on-{index:02d}" for index in range(20)), *(f"off-{index:02d}" for index in range(40)))
        for index in range(40):
            off(state, f"off-{index:02d}", words)
        for index in range(12):
            put(state, {"model": f"gpt-{index}"}, 1, words, second=index + 1)
        for index in range(6):
            end = (NOW - timedelta(hours=index + 1)).isoformat()
            off(state, f"on-{index:02d}", words, ends_at=end)
            put(state, {"model": f"gone-{index}"}, 1, words, second=index + 30, ends_at=end)
        for index in range(10):
            reading(state, f"pool-{index}", as_of=NOW - timedelta(minutes=1), next_reset_at=NOW + timedelta(hours=1))
        answer = read(state)
        self.assertEqual(supply.SIZE_BUDGET, 16384)
        self.assertLessEqual(serialized(answer), DATA_BYTES)
        self.assertEqual(json.loads(json.dumps(answer, ensure_ascii=True)), answer)
        shown_on = sum(1 for row in answer["cells"] if row["on"])
        self.assertEqual((shown_on + answer["cells_not_shown"]["on"], len(answer["cells"]) - shown_on + answer["cells_not_shown"]["off"]), (20, 40))
        self.assertEqual(answer["cells_total"], {"on": 20, "off": 40})
        self.assertEqual(len(answer["off_rules"]) + answer["off_rules_not_shown"], 40)
        self.assertEqual(len(answer["limits"]) + answer["limits_not_shown"], 12)
        lapsed = answer["lapsed"]
        self.assertEqual((len(lapsed["rules"]) + lapsed["rules_not_shown"], len(lapsed["limits"]) + lapsed["limits_not_shown"]), (6, 6))
        self.assertEqual(len(answer["readings"]) + answer["readings_not_shown"], 10)
        caps = supply.CELLS_SHOWN + supply.OFF_RULES_SHOWN + supply.LIMITS_SHOWN + 2 * supply.LAPSED_SHOWN + supply.READINGS_SHOWN
        shown = len(answer["cells"]) + len(answer["off_rules"]) + len(answer["limits"]) + len(lapsed["rules"]) + len(lapsed["limits"]) + len(answer["readings"])
        self.assertLess(shown, caps, "rows past the byte budget are trimmed from the tail, not shown")

    def test_t10_a_section_that_cannot_be_read_is_an_advisory_and_the_rest_is_still_answered(self) -> None:
        state = supply_state()
        add_cells(state, "m-a")
        off(state, "m-a", "off for now")
        put(state, {"runtime": "codex"}, 2, "two codex", second=1)
        state.rows(NS, POLICY)[0]["rules"] = "broken"
        answer = read(state)
        self.assertEqual((answer["cells"], answer["off_rules"], answer["cells_total"], answer["lapsed"]["rules"]), ([], [], {"on": 0, "off": 0}, []))
        self.assertEqual(len(answer["advisories"]), 1)
        self.assertTrue(answer["advisories"][0].startswith("cells:"))
        self.assertIn("policy_invalid", answer["advisories"][0])
        self.assertEqual([row["words"] for row in answer["limits"]], ["two codex"])
        healthy = supply_state()
        with patch.object(supply, "read_pool_readings", side_effect=CatalogError("catalog_invalid", "x")):
            answer = read(healthy)
        self.assertEqual(answer["readings"], [])
        self.assertEqual(len(answer["advisories"]), 1)
        self.assertTrue(answer["advisories"][0].startswith("readings:"))
        with patch.object(supply, "active_limits", side_effect=RuntimeError("boom")):
            answer = read(state)
        self.assertEqual((answer["limits"], answer["lapsed"]["limits"]), ([], []))
        self.assertEqual([text.split(":")[0] for text in answer["advisories"]], ["cells", "limits"])
        self.assertIn("RuntimeError", answer["advisories"][1])

    def test_t11_a_blank_or_non_text_kind_is_refused(self) -> None:
        state = supply_state()
        add_cells(state, "m-a")
        before = copy.deepcopy(state._rows)
        for kind in ("", "  ", 5):
            with self.subTest(kind=kind), self.assertRaises(CatalogError) as caught:
                supply.read_supply(typed(state), kind=kind, now=NOW)
            self.assertEqual(caught.exception.code, "parameter_invalid")
        self.assertEqual(state._rows, before)

    def test_t12_reading_changes_nothing(self) -> None:
        state = supply_state()
        add_cells(state, "m-a", "m-b")
        off(state, "m-a", "off for now")
        put(state, {"runtime": "codex"}, 2, "two codex", second=1)
        add_session(state, "agi-a")
        reading(state, "current", as_of=NOW - timedelta(minutes=5), next_reset_at=NOW + timedelta(hours=2))
        before = copy.deepcopy(state._rows)
        answer = read(state, "planning")
        self.assertEqual((len(answer["cells"]), len(answer["limits"]), len(answer["readings"])), (2, 1, 1))
        self.assertEqual(state._rows, before)

    def test_t13_an_empty_solet_answers_empty_and_without_advisories(self) -> None:
        answer = read(supply_state())
        for key in ("cells", "off_rules", "limits", "readings"):
            self.assertEqual(answer[key], [], key)
        self.assertEqual(answer["lapsed"], {"rules": [], "limits": [], "rules_not_shown": 0, "limits_not_shown": 0})
        self.assertEqual((answer["cells_total"], answer["cells_not_shown"], answer["readings_expired"]), ({"on": 0, "off": 0}, {"on": 0, "off": 0}, 0))
        self.assertEqual((answer["advisories"], answer["full_table"], answer["kind"], answer["as_of"]), ([], "read_model_cell_policy", None, "2026-11-15T12:00:00+00:00"))
        without_state = supply.empty_supply_answer(None, "no state was bound", NOW)
        self.assertEqual(without_state, {**answer, "advisories": ["no state was bound"]})

    def test_t14_no_policy_row_means_every_cell_is_on(self) -> None:
        state = supply_state()
        add_cells(state, "m-a", "m-b")
        answer = read(state, "planning")
        self.assertEqual([row["on"] for row in answer["cells"]], [True, True])
        self.assertEqual((answer["off_rules"], answer["advisories"]), ([], []))


class SupplyReadTextSmoke(unittest.TestCase):
    """T15 and T16: the words of a displayed off cell and the bound on echoed text; a second class keeps each under the god-class method limit."""

    def test_t15_a_displayed_off_cell_has_its_words_beyond_the_rule_shortlist(self) -> None:
        state = supply_state()
        add_cells(state, *(f"c-{index}" for index in range(7)))
        ids = [off(state, f"c-{index}", f"rule {index}") for index in range(7)]
        answer = read(state)
        self.assertEqual(answer["off_rules_not_shown"], 1)
        self.assertNotIn(ids[6], [row["rule_id"] for row in answer["off_rules"]])
        seventh = next(row for row in answer["cells"] if row["model"] == "c-6")
        self.assertEqual((seventh["off_by"], seventh["off_words"]), (ids[6], "rule 6"))
        self.assertLessEqual(serialized(answer), DATA_BYTES)

    def test_t16_oversized_and_escaped_text_on_returned_json(self) -> None:
        state = supply_state()
        kind = ESCAPED * 5000
        add_cells(state, "planner", "other")
        rule_id = off(state, "planner", ESCAPED * 100, kind=kind)
        with patch.object(supply, "read_pool_readings", side_effect=CatalogError("catalog_invalid", ESCAPED * 200)):
            answer = read(state, kind)
        self.assertEqual([(row["model"], row["on"]) for row in answer["cells"]], [("other", True), ("planner", False)])
        self.assertEqual(answer["cells"][1]["off_by"], rule_id)
        self.assertEqual((len(answer["cells"]) + sum(answer["cells_not_shown"].values()), answer["off_rules_not_shown"]), (2, 0))
        self.assertTrue(answer["off_rules"][0]["kind"].endswith(supply.TRUNCATED))
        texts = echoed_texts(answer)
        self.assertEqual(len(texts), 4, "the kind, the rule words, the cell's off words and the advisory")
        for text in texts:
            self.assertLessEqual(len(text.encode("utf-8")), supply.WORDS_MAX, text[:20])
            self.assertTrue(text.endswith(supply.TRUNCATED), text[:20])
        self.assertLessEqual(serialized(answer), DATA_BYTES)
        self.assertEqual([row["on"] for row in read(state)["cells"]], [True, True], "no kind: the kind-bound rule does not apply")
        without_state = supply.empty_supply_answer(kind, ESCAPED * 200, NOW)
        self.assertEqual([len(text.encode("utf-8")) <= supply.WORDS_MAX and text.endswith(supply.TRUNCATED) for text in echoed_texts(without_state)], [True, True])
        self.assertLessEqual(serialized(without_state), DATA_BYTES)


PLUGIN_SRC = Path(supply.__file__).resolve().parent
RETIRED_ALIAS = "_rule" + "_words"  # two parts, so a search for the retired name finds only code that uses it


def _private_imports(file_name: str, module: str) -> list[str]:
    """``file:line name`` for each underscore name the plugin file imports from its sibling ``module``."""
    tree = ast.parse((PLUGIN_SRC / file_name).read_text(encoding="utf-8"))
    return [f"{file_name}:{node.lineno} {alias.name}" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module == module for alias in node.names if alias.name.startswith("_")]


def _module_level_assignments(file_name: str, name: str) -> list[str]:
    """``file:line`` for each top-level statement that binds ``name`` in the plugin file."""
    tree = ast.parse((PLUGIN_SRC / file_name).read_text(encoding="utf-8"))
    return [f"{file_name}:{node.lineno}" for node in tree.body if isinstance(node, ast.Assign) for target in node.targets if isinstance(target, ast.Name) and target.id == name]


class SupplyReadImportSmoke(unittest.TestCase):
    """T17: the supply read and the cell-rule layer use the public names of the modules they read; a third class keeps each under the god-class method limit."""

    def test_t17_the_fixed_pairs_import_no_private_name(self) -> None:
        offenders = [f"{hit} (private import)" for hit in _private_imports("supply_read.py", "session_limits")]
        offenders += [f"{hit} (private import)" for hit in _private_imports("model_kind_rule_layer.py", "model_cell_enablement")]
        offenders += [f"{hit} (compatibility alias {RETIRED_ALIAS})" for hit in _module_level_assignments("model_cell_enablement.py", RETIRED_ALIAS)]
        self.assertEqual(offenders, [], "a private cross-module name or the retired alias is back")


if __name__ == "__main__":
    unittest.main()
