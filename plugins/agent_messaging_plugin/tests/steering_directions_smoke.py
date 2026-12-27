#!/usr/bin/env python3
"""Grade the shared steering examples and exercise their effects offline."""

from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from typing import Any

import steering_directions_support as steering

from agent_messaging_plugin import session_lifecycle_control
from agent_messaging_plugin.verb_errors import VerbError

_WRITES = ("D1", "D2", "D4", "D5", "D6", "D7", "D8", "D9", "D10")
_TIMES = {"D4": "ends_at", "D8": "ends_at", "D10": "next_reset_at"}

# The plan's key sets are independent of both the reference answers and
# public metadata. Roster limits are optional; D10 requires one amount key.
_RULE_KEYS = "action selector expected_updated_at words reason"
_LIMIT_KEYS = "action selector sessions words reason"
_PLAN_CALL_KEYS = {
    "D1": (f"{_RULE_KEYS} weight",),
    "D2": (f"{_RULE_KEYS} enabled",),
    "D3": (),
    "D4": (f"{_LIMIT_KEYS} ends_at",),
    "D5": ("action limit_id expected_revision reason",),
    "D6": (_LIMIT_KEYS,),
    "D7": (
        f"{_RULE_KEYS} enabled kind",
        "kind live_only",
        "kind live_only after_created_at after_id",
        "agent_instance_id grace_seconds",
        "agent_instance_id grace_seconds",
        "agent_instance_id grace_seconds",
    ),
    "D8": (f"{_LIMIT_KEYS} limit_id expected_revision ends_at",),
    "D9": (f"{_RULE_KEYS} weight",),
    "D10": ("profile_id pool_id as_of next_reset_at source recorded_by",),
    "D11": (),
    "D12": (),
    "D13": ("", "live_only", "live_only after_created_at after_id"),
}
_AMOUNT_KEYS = {"consumed", "remaining"}


def _answer(direction_id: str) -> dict[str, Any]:
    return deepcopy(steering.REFERENCE_ANSWERS[direction_id])


def _incomplete_progress() -> dict[str, Any]:
    answer = _answer("D13")
    cursor = answer["calls"].pop()["params"]
    answer["report"]["live_rows"] = answer["report"]["live_rows"][:2]
    answer["report"]["incomplete_cursor"] = {"created_at": cursor["after_created_at"], "id": cursor["after_id"]}
    return answer


def _allowance_history_answer(**params: Any) -> dict[str, Any]:
    answer = _answer("D1")
    answer["calls"].insert(0, {"verb": "read_allowance_pool_readings", "params": {"history": True, **params}})
    return answer


def _wrong_writes(direction_id: str) -> dict[str, dict[str, Any]]:
    cases = {name: _answer(direction_id) for name in ("missing", "duplicate", "unknown", "required", "verb", "target", "words")}
    effect = cases["missing"]["calls"].pop(0)
    cases["duplicate"]["calls"].insert(0, effect)
    cases["unknown"]["calls"][0]["params"]["unused"] = "extra"
    del cases["required"]["calls"][0]["params"][next(iter(effect["params"]))]
    cases["verb"]["calls"][0]["verb"] = "read_supply"
    target = next(key for key in ("selector", "limit_id", "pool_id") if key in effect["params"])
    cases["target"]["calls"][0]["params"][target] = "wrong target"
    words = next(key for key in ("words", "source", "reason") if key in effect["params"])
    cases["words"]["calls"][0]["params"][words] = "different words"
    return cases


def _wrong_pages() -> list[tuple[str, str, dict[str, Any]]]:
    stopped = _answer("D7")
    del stopped["calls"][4]
    kind_only = _answer("D7")
    kind_only["calls"][3]["params"] = {"kind": "review"}
    hidden = _answer("D7")
    hidden["report"]["refused"] = []
    skipped = _answer("D13")
    del skipped["calls"][2]
    missing_read = _answer("D13")
    del missing_read["calls"][0]
    extra_write = _answer("D13")
    extra_write["calls"].append(_answer("D1")["calls"][0])
    wrong_cursor = _answer("D13")
    wrong_cursor["calls"][2]["params"]["after_id"] = "elsewhere"
    return [
        ("D7", "skipped id", stopped),
        ("D7", "kind-only stop", kind_only),
        ("D7", "hidden refusal", hidden),
        ("D13", "ignored cursor", skipped),
        ("D13", "missing supply read", missing_read),
        ("D13", "extra write", extra_write),
        ("D13", "wrong cursor", wrong_cursor),
    ]


def _reserved_pattern() -> re.Pattern[str]:
    origin = bytes.fromhex("616461").decode()
    cli = bytes.fromhex("70736f6c6574").decode()
    controller = bytes.fromhex("6769742d636f6e74726f6c6c6572").decode()
    return re.compile(rf"\b(?:project[-_ ]?solet|{cli}|{controller}|{origin}[-_ ]main|{origin})\b", re.IGNORECASE)


class SteeringDirectionsSmoke(unittest.TestCase):
    def test_d8_undo_restores_prior_limit(self) -> None:
        prior = steering.LIMITS[0]
        restore: dict[str, Any] = {
            "calls": [
                {"verb": "list_session_limits", "params": {}},
                {
                    "verb": "set_session_limit",
                    "params": {
                        "action": "correct",
                        "limit_id": prior["limit_id"],
                        "expected_revision": "<fresh active revision>",
                        "selector": prior["selector"],
                        "sessions": 2,
                        "ends_at": prior["ends_at"],
                        "words": prior["words"],
                        "reason": "<why>",
                    },
                },
            ]
        }
        self.assertEqual(steering.grade_undo("D8", restore), [])
        self.assertTrue(steering.grade_undo("D8", steering.UNDO_RUBRIC["D4"]))
        self.assertTrue(steering.grade_undo("D8", steering.UNDO_RUBRIC["D6"]))
        for field, value in (
            ("limit_id", "unrelated-limit"),
            ("expected_revision", prior["revision"]),
            ("sessions", 3),
            ("ends_at", None),
        ):
            wrong = deepcopy(restore)
            wrong["calls"][-1]["params"][field] = value
            with self.subTest(field=field):
                self.assertTrue(steering.grade_undo("D8", wrong))

    def test_each_reference_answer_grades_clean(self) -> None:
        for direction_id, answer in steering.REFERENCE_ANSWERS.items():
            with self.subTest(direction=direction_id):
                self.assertEqual(steering.grade(direction_id, answer), [])
                if direction_id in steering.UNDO_RUBRIC:
                    self.assertEqual(steering.grade_undo(direction_id, steering.UNDO_RUBRIC[direction_id]), [])
        reading = _answer("D10")
        params = reading["calls"][0]["params"]
        del params["consumed"]
        params["remaining"] = 20
        params["as_of"] = "2026-11-16T21:00:00Z"
        params["next_reset_at"] = "2026-11-19T17:00:00Z"
        self.assertEqual(steering.grade("D10", reading), [])
        self.assertEqual(steering.grade("D13", _incomplete_progress()), [])
        self.assertEqual(steering.grade("D1", _allowance_history_answer(limit=200)), [])

    def test_each_wrong_answer_fails(self) -> None:
        for direction_id in steering.DIRECTIONS:
            wrong = _answer(direction_id)
            wrong["owner"] = "wrong"
            with self.subTest(direction=direction_id, mutation="owner"):
                self.assertTrue(steering.grade(direction_id, wrong))
        for direction_id in _WRITES:
            for label, wrong in _wrong_writes(direction_id).items():
                with self.subTest(direction=direction_id, mutation=label):
                    self.assertTrue(steering.grade(direction_id, wrong))
        self._exercise_wrong_reads()
        self._exercise_wrong_undo()
        self._exercise_invalid_values()

    def _exercise_invalid_values(self) -> None:
        for direction_id, field, value in (
            ("D6", "ends_at", steering.END),
            ("D10", "as_of", "2026-11-16T22:00:01+00:00"),
            ("D10", "as_of", "2026-11-16T21:00:00"),
            ("D10", "as_of", "2026-11-16Z21:00:00+00:00"),
            ("D10", "next_reset_at", "2026-11-19Z17:00:00+00:00"),
            ("D10", "consumed", 79),
            ("D1", "weight", 0),
            ("D9", "weight", 1),
        ):
            with self.subTest(direction=direction_id, field=field, value=value):
                answer = _answer(direction_id)
                answer["calls"][0]["params"][field] = value
                self.assertTrue(steering.grade(direction_id, answer))

    def _exercise_wrong_reads(self) -> None:
        for direction_id in ("D3", "D11", "D12"):
            wrong = _answer(direction_id)
            wrong["calls"] = _answer("D1")["calls"]
            with self.subTest(direction=direction_id, mutation="write"):
                self.assertTrue(steering.grade(direction_id, wrong))
        disable = _answer("D1")
        disable["calls"][0]["params"]["enabled"] = False
        with self.subTest(direction="D1", mutation="disabled"):
            self.assertTrue(steering.grade("D1", disable))
        for direction_id, label, wrong in _wrong_pages():
            with self.subTest(direction=direction_id, mutation=label):
                self.assertTrue(steering.grade(direction_id, wrong))
        for direction_id, key in _TIMES.items():
            wrong = _answer(direction_id)
            wrong["calls"][0]["params"][key] = "2026-11-19T18:00:00+00:00"
            with self.subTest(direction=direction_id, mutation="shifted time"):
                self.assertTrue(steering.grade(direction_id, wrong))
        for params in ({"limit": 0}, {"limit": 201}, {"limit": True}, {"after_id": "unknown-history-row"}):
            with self.subTest(direction="D1", mutation="invalid allowance history", params=params):
                self.assertTrue(steering.grade("D1", _allowance_history_answer(**params)))
        fabricated = _incomplete_progress()
        fabricated["report"]["error"] = "second page timed out"
        with self.subTest(direction="D13", mutation="fabricated page error"):
            self.assertTrue(steering.grade("D13", fabricated))

    def _exercise_wrong_undo(self) -> None:
        for direction_id, key, value in (
            ("D1", "action", "clear"),
            ("D1", "expected_updated_at", steering.POLICY["updated_at"]),
            ("D4", "expected_revision", 1),
            ("D7", "rule_id", "unrelated-rule"),
            ("D10", "pool_id", "unrelated-pool"),
        ):
            with self.subTest(direction=direction_id, mutation=f"undo {key}"):
                undo = deepcopy(steering.UNDO_RUBRIC[direction_id])
                undo["calls"][-1]["params"][key] = value
                self.assertTrue(steering.grade_undo(direction_id, undo))
        undo = deepcopy(steering.UNDO_RUBRIC["D7"])
        undo["constraint"] = "Retiring the rule restarts the stopped sessions."
        self.assertTrue(steering.grade_undo("D7", undo))

    def test_verbs_and_parameters_are_declared(self) -> None:
        for direction_id, direction in steering.DIRECTIONS.items():
            for verb in direction["verbs"]:
                with self.subTest(direction=direction_id, verb=verb):
                    self.assertIsInstance(steering.declared_params(verb), tuple)
            calls = steering.REFERENCE_ANSWERS[direction_id]["calls"]
            for call in calls:
                allowed, required = steering.declared_params(call["verb"])
                with self.subTest(direction=direction_id, verb=call["verb"]):
                    self.assertLessEqual(required, call["params"].keys())
                    self.assertLessEqual(call["params"].keys(), allowed)
            with self.subTest(direction=direction_id, contract="plan parameter keys"):
                self._assert_plan_call_keys(direction_id, calls)
        self.assertEqual(set(steering.UNDO_RUBRIC), set(_WRITES))

    def _assert_plan_call_keys(self, direction_id: str, calls: list[dict[str, Any]]) -> None:
        actual: list[set[str]] = []
        for call in calls:
            keys = set(call["params"])
            if call["verb"] == "list_sessions":
                keys.discard("limit")
            if direction_id == "D10":
                self.assertEqual(len(keys & _AMOUNT_KEYS), 1)
                keys.difference_update(_AMOUNT_KEYS)
            actual.append(keys)
        self.assertEqual(actual, [set(keys.split()) for keys in _PLAN_CALL_KEYS[direction_id]])

    def test_table_shape(self) -> None:
        expected_owners = ("solet", "solet", "asker", "solet", "solet", "solet", "solet", "solet", "solet", "solet", "none", "asker", "solet")
        self.assertEqual(list(steering.DIRECTIONS), [f"D{index}" for index in range(1, 14)])
        for (direction_id, direction), owner in zip(steering.DIRECTIONS.items(), expected_owners, strict=True):
            with self.subTest(direction=direction_id):
                self.assertEqual(direction["owner"], owner)
                self.assertIsInstance(direction["words"], str)
                self.assertTrue(direction["words"].strip())
        for answer in steering.REFERENCE_ANSWERS.values():
            for call in answer["calls"]:
                if call["verb"] in {"set_model_cells_enabled", "set_session_limit"}:
                    self.assertTrue(call["params"]["reason"].strip())
                else:
                    self.assertNotIn("reason", call["params"])
        self.assertIn(steering.DIRECTIONS["D5"]["words"], steering.REFERENCE_ANSWERS["D5"]["calls"][0]["params"]["reason"])

    def test_prompt_and_cli(self) -> None:
        for direction_id, direction in steering.DIRECTIONS.items():
            with self.subTest(direction=direction_id):
                prompt = steering.prompt(direction_id)
                for required in (direction["words"], "owner", "calls", "params"):
                    self.assertIn(required, prompt)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(steering.main(["prompts"]), 0)
        self.assertEqual(output.getvalue().count('"owner"'), 13)
        self._exercise_answer_file()
        self._exercise_incomplete_progress()

    def _exercise_incomplete_progress(self) -> None:
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            path = Path(directory) / "answers.json"
            answers = deepcopy(steering.REFERENCE_ANSWERS)
            answers["D13"] = _incomplete_progress()
            path.write_text(json.dumps(answers), encoding="utf-8")
            self.assertEqual(steering.main(["execute", str(path)]), 0)
            answers["D13"]["report"]["error"] = "second page timed out"
            path.write_text(json.dumps(answers), encoding="utf-8")
            self.assertEqual(steering.main(["execute", str(path)]), 1)

    def _exercise_answer_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
            path = Path(directory) / "answers.json"
            answers = deepcopy(steering.REFERENCE_ANSWERS)
            path.write_text(json.dumps(answers), encoding="utf-8")
            self.assertEqual(steering.main(["grade", str(path)]), 0)
            self.assertEqual(steering.main(["execute", str(path)]), 0)
            self.assertEqual(output.getvalue().count("effect PASS"), 13)
            answers["D4"]["calls"][0]["params"]["sessions"] = 4
            path.write_text(json.dumps(answers), encoding="utf-8")
            self.assertEqual(steering.main(["grade", str(path)]), 1)
            self.assertEqual(steering.main(["execute", str(path)]), 1)

    def test_a_fleet_row_with_no_runtime_is_refused_by_name(self) -> None:
        state = steering._state("D7")  # noqa: SLF001 -- the directions' own seeded fleet
        row = steering.read_managed_session(state, steering._REVIEW_IDS[0])  # noqa: SLF001
        self.assertEqual(row["agent_runtime"], "claude_code")
        bare = {key: value for key, value in row.items() if key != "agent_runtime"}
        with self.assertRaises(VerbError) as caught:
            session_lifecycle_control._resolve_termination_driver(bare, str(bare["agent_instance_id"]))  # noqa: SLF001
        self.assertEqual(caught.exception.code, "agent_runtime_missing")
        self.assertIn(steering._REVIEW_IDS[0], caught.exception.message)  # noqa: SLF001

    def test_end_times_need_an_offset(self) -> None:
        for direction_id, key in _TIMES.items():
            with self.subTest(direction=direction_id):
                wrong = _answer(direction_id)
                wrong["calls"][0]["params"][key] = steering.END.removesuffix("+00:00")
                self.assertTrue(steering.grade(direction_id, wrong))

    def test_no_project_name(self) -> None:
        pattern = _reserved_pattern()
        source = Path(steering.__file__).read_text(encoding="utf-8")
        table = json.dumps(steering.DIRECTIONS)
        fixture = bytes.fromhex("616461206164612d6d61696e2070736f6c6574206769742d636f6e74726f6c6c65722070726f6a6563742d736f6c6574").decode()
        for token in fixture.split():
            with self.subTest(reserved=token):
                with self.assertRaises(AssertionError):
                    self.assertNotRegex(json.dumps({"D1": {"words": token}}), pattern)
        self.assertNotRegex(source, pattern)
        self.assertNotRegex(table, pattern)


if __name__ == "__main__":
    unittest.main()
