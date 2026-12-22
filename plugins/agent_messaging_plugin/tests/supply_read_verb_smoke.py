#!/usr/bin/env python3
"""Exercise the supply read through its registered verb with offline state."""

from __future__ import annotations

import json
import sys
import unittest
from collections import UserDict
from pathlib import Path
from typing import Any
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(_ROOT / "ananta/src"))
sys.path.insert(0, str(_ROOT / "plugins/agent_messaging_plugin/src"))

from model_cell_enablement_smoke import change, typed  # noqa: E402
from session_limit_verbs_smoke import LimitPlugin, completed, failed_code  # noqa: E402
from supply_read_smoke import ESCAPED, add_cells, echoed_texts, off, supply_state  # noqa: E402

from agent_messaging_plugin import plugin as plugin_module  # noqa: E402
from agent_messaging_plugin import supply_read as supply  # noqa: E402

_PROCESS_DIR = _ROOT / "plugins/agent_messaging_plugin/knowledge_base/processes"
_KEYS = {
    "kind",
    "as_of",
    "cells",
    "cells_total",
    "cells_not_shown",
    "off_rules",
    "off_rules_not_shown",
    "limits",
    "limits_not_shown",
    "lapsed",
    "readings",
    "readings_not_shown",
    "readings_expired",
    "full_table",
    "advisories",
}


def make_plugin(*, bound: bool = True) -> LimitPlugin:
    plugin = object.__new__(LimitPlugin)
    plugin.fixture_state = typed(supply_state()) if bound else None
    return plugin


def process_text(name: str) -> dict[str, Any]:
    return json.loads((_PROCESS_DIR / f"{name}.json").read_text(encoding="utf-8"))


def encoded(answer: dict[str, Any]) -> bytes:
    return json.dumps(answer, ensure_ascii=True).encode("utf-8")


def assert_empty_answer(test: unittest.TestCase, data: dict[str, Any]) -> None:
    test.assertEqual(set(data), _KEYS)
    for key in ("cells", "off_rules", "limits", "readings"):
        test.assertEqual(data[key], [], key)
    test.assertEqual(data["lapsed"], {"rules": [], "limits": [], "rules_not_shown": 0, "limits_not_shown": 0})
    test.assertEqual(data["cells_total"], {"on": 0, "off": 0})
    test.assertEqual(len(data["advisories"]), 1)
    test.assertLessEqual(len(data["advisories"][0].encode("utf-8")), 256)


class SupplyReadVerbSmoke(unittest.TestCase):
    def test_v0_the_modules_are_this_worktrees(self) -> None:
        for module in (plugin_module, supply):
            origin = module.__file__
            assert origin is not None, module.__name__
            self.assertTrue(Path(origin).resolve().is_relative_to(_ROOT), origin)

    def test_v1_the_process_is_declared_with_one_optional_kind(self) -> None:
        plugin = make_plugin()
        self.assertEqual(plugin.get_edge_process_definitions()["read_supply"].name, "read_supply")
        method: Any = plugin.read_supply
        parameters = method._platform_process_metadata.parameters
        self.assertEqual(set(parameters), {"kind"})
        self.assertFalse(parameters["kind"].required)

    def test_v2_a_call_with_no_parameters_and_no_context_completes_with_every_key(self) -> None:
        data = completed(make_plugin().read_supply({}, {}))
        self.assertEqual(set(data), _KEYS)
        self.assertIsNone(data["kind"])
        self.assertEqual(data["full_table"], "read_model_cell_policy")
        self.assertEqual(data["advisories"], [])

    def test_v3_kind_reaches_the_read_and_the_nested_parameters_form_works(self) -> None:
        fixture = supply_state()
        add_cells(fixture, "claude-fable-5-1", "claude-sonnet-5-5", runtime="claude_code")
        add_cells(fixture, "gpt-6-sol")
        change(fixture, selector={}, enabled=False, words="everything off for now", reason="fixture")
        change(
            fixture,
            selector={"model_family_prefix": "claude-fable"},
            enabled=True,
            kind="planning",
            words="planning may use Fable",
            reason="fixture",
        )
        plugin = make_plugin()
        plugin.fixture_state = typed(fixture)
        direct = completed(plugin.read_supply({"kind": "planning"}, {}))
        nested = completed(plugin.read_supply({"parameters": UserDict({"kind": "planning"})}, {}))
        self.assertEqual(direct["kind"], "planning")
        self.assertEqual(
            [(row["model"], row["on"]) for row in direct["cells"]],
            [("claude-fable-5-1", True), ("claude-sonnet-5-5", False), ("gpt-6-sol", False)],
        )
        self.assertEqual(nested["cells"], direct["cells"])
        self.assertEqual(completed(plugin.read_supply({}, {}))["cells_total"], {"on": 0, "off": 3})

    def test_v4_a_blank_or_non_text_kind_fails_with_parameter_invalid(self) -> None:
        plugin = make_plugin()
        for kind in ("", "  ", 5):
            with self.subTest(kind=kind):
                self.assertEqual(failed_code(plugin.read_supply({"kind": kind}, {})), "parameter_invalid")

    def test_v5_no_state_service_is_advisory(self) -> None:
        data = completed(make_plugin(bound=False).read_supply({}, {}))
        assert_empty_answer(self, data)
        self.assertIn("state_service is not bound", data["advisories"][0])

    def test_v6_an_unreadable_section_is_an_advisory_not_a_failure(self) -> None:
        plugin = make_plugin()
        fixture = supply_state()
        add_cells(fixture, "available")
        plugin.fixture_state = typed(fixture)
        with patch.object(supply, "active_limits", side_effect=RuntimeError("boom")):
            data = completed(plugin.read_supply({}, {}))
        self.assertEqual(data["limits"], [])
        self.assertEqual([row["model"] for row in data["cells"]], ["available"])
        self.assertEqual(len(data["advisories"]), 1)
        self.assertTrue(data["advisories"][0].startswith("limits:"))

    def test_v7_the_process_text_matches_its_siblings_and_the_code(self) -> None:
        doc = process_text("read_supply")
        sibling = process_text("list_session_limits")
        self.assertEqual(doc["process_key"], "plugin::agent_messaging_plugin::read_supply")
        self.assertEqual(set(doc), set(sibling))
        self.assertEqual(doc["processor_policy_category"], "edge")
        self.assertIn("kind", doc["description"])
        self.assertIn("read_model_cell_policy", doc["description"])
        for key in ("result_processor_customizations", "error_processor_customizations"):
            self.assertEqual(set(doc[key]), set(sibling[key]))
        for name in ("list_session_limits", "read_model_cell_policy", "read_allowance_pool_readings"):
            self.assertNotEqual(doc["embedding_description"], process_text(name)["embedding_description"])
        interpretation: str = doc["error_processor_customizations"]["error_interpretation"]
        self.assertEqual(interpretation.split(":")[0], "parameter_invalid")
        self.assertIn("only failure code", interpretation)
        self.assertIn("absent state binding produces an advisory", interpretation)

    def test_v8_the_returned_json_is_bounded(self) -> None:
        fixture = supply_state()
        models = [f"m-{index:02d}" for index in range(40)]
        add_cells(fixture, *models)
        kind = ESCAPED * 5000
        for model in models:
            off(fixture, model, ESCAPED * 100, kind=kind)
        plugin = make_plugin()
        plugin.fixture_state = typed(fixture)
        with patch.object(supply, "read_pool_readings", side_effect=RuntimeError(ESCAPED * 5000)):
            answer = plugin.read_supply({"kind": kind}, {})
        data = completed(answer)
        self.assertLessEqual(len(encoded(answer)), 16384)
        self.assertEqual(json.loads(encoded(answer)), answer)
        self.assertEqual(data["cells_total"], {"on": 0, "off": 40})
        self.assertGreater(data["cells_not_shown"]["off"], 0)
        self.assertEqual(len(data["cells"]) + data["cells_not_shown"]["off"], 40)
        self.assertEqual(len(data["off_rules"]) + data["off_rules_not_shown"], 40)
        self.assertTrue(data["cells"])
        self.assertTrue(data["advisories"])
        for value in echoed_texts(data):
            self.assertLessEqual(len(value.encode("utf-8")), 256)
            self.assertTrue(value.endswith(supply.TRUNCATED))

    def test_v9_malformed_nested_parameters_fail_with_parameter_invalid(self) -> None:
        plugin = make_plugin()
        for envelope in (None, [], "x"):
            with self.subTest(envelope=envelope):
                self.assertEqual(failed_code(plugin.read_supply({"parameters": envelope}, {})), "parameter_invalid")
        self.assertIsNone(completed(plugin.read_supply({"parameters": {}}, {}))["kind"])

    def test_v10_invalid_input_with_absent_state_is_refused(self) -> None:
        plugin = make_plugin(bound=False)
        with patch.object(plugin, "_get_state_service", wraps=plugin._get_state_service) as state_getter:
            for params in ({"kind": ""}, {"parameters": None}):
                self.assertEqual(failed_code(plugin.read_supply(params, {})), "parameter_invalid")
            state_getter.assert_not_called()
        data = completed(plugin.read_supply({"kind": "planning"}, {}))
        self.assertEqual(data["kind"], "planning")
        assert_empty_answer(self, data)

    def test_v11_wrapper_state_error_is_bounded_advisory(self) -> None:
        plugin = make_plugin()
        with patch.object(plugin, "_get_state_service", side_effect=RuntimeError(ESCAPED * 5000)):
            answer = plugin.read_supply({}, {})
        data = completed(answer)
        assert_empty_answer(self, data)
        self.assertTrue(data["advisories"][0].endswith(supply.TRUNCATED))
        self.assertLessEqual(len(encoded(answer)), 16384)


if __name__ == "__main__":
    unittest.main()
