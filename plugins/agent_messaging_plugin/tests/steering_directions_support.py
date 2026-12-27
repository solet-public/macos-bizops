#!/usr/bin/env python3
"""Shared directions, reference answers and offline grading for the steering quiz.

The table describes what the asker said, who owns the response, the known
facts and the expected verbs. Reference answers supply concrete JSON calls.
The grader uses the plugin's metadata for the public parameter contract and
adds the row-specific requirements, such as carrying forward the current
revision or preserving the directive's words.

The fleet exercises supply deterministic rows, bounded pages and a mix of
stop outcomes. Callers answer against those fixtures. The replay checks the
results independently through the shipped operations against fresh in-memory
state. The quiz takes no live session identity and cannot reach a live service.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, cast

_ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(_ROOT / "ananta/src"), str(_ROOT / "plugins/agent_messaging_plugin/src")]

from _real_state_fake import RealShapeState  # noqa: E402
from ananta.interfaces.state_management_interface import StateManagementInterface  # noqa: E402
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE  # noqa: E402

from agent_messaging_plugin import model_cell_enablement, session_limits  # noqa: E402
from agent_messaging_plugin.allowance_pool_readings import _stamp as _parse_allowance_stamp  # noqa: E402, PLC2701
from agent_messaging_plugin.model_capability_store import CatalogError  # noqa: E402
from agent_messaging_plugin.model_capability_verbs import read_pool_readings_view, record_pool_reading  # noqa: E402
from agent_messaging_plugin.plugin import AgentMessagingPlugin  # noqa: E402
from agent_messaging_plugin.schema import LIFECYCLE_LIVE, LIFECYCLE_TERMINATED, TABLE_MANAGED_SESSION, TABLE_MODEL_CAPABILITY_CELL, TABLE_MODEL_CELL_POLICY  # noqa: E402
from agent_messaging_plugin.session_end_reason import FINISHED, STOPPED_BY_SOLET  # noqa: E402
from agent_messaging_plugin.session_lifecycle_control import terminate_session  # noqa: E402
from agent_messaging_plugin.session_lifecycle_store import read_managed_session, transition_lifecycle_state  # noqa: E402
from agent_messaging_plugin.session_lifecycle_verbs import list_sessions  # noqa: E402
from agent_messaging_plugin.supply_read import read_supply  # noqa: E402
from agent_messaging_plugin.verb_errors import VerbError  # noqa: E402

NOW = datetime.fromisoformat("2026-11-16T22:00:00+00:00")
END = "2026-11-19T17:00:00+00:00"
POLICY = {"updated_at": "2026-11-16T12:00:00", "rules": []}
LIMITS = [
    {
        "limit_id": "lim-111",
        "revision": 2,
        "selector": {"provider": "openai"},
        "sessions": 2,
        "words": "Keep Codex to two sessions at a time until the window resets",
        "ends_at": END,
    }
]
COSTS = [["claude-sonnet", 1.64], ["gpt-6.1-sol", 3.10]]
CONTEXT = {"NOW": NOW.isoformat(), "POLICY": POLICY, "LIMITS": LIMITS, "COSTS": COSTS, "END": END}

_RULE = "set_model_cells_enabled"
_LIMIT = "set_session_limit"
_READING = "record_allowance_pool_reading"
_SUPPLY = "read_supply"
_LIST = "list_sessions"
_STOP = "terminate_session"
_PROFILE = "anthropic-max-20x-2026-08-22"
_POOL = "weekly-all-model"
_REVIEW_IDS = ("agi-review-one", "agi-review-two", "agi-review-three")
_PROGRESS_IDS = (*_REVIEW_IDS, "agi-planning-one")
_CURSOR = {"created_at": "2026-11-16T20:00:02", "id": "mgs-quiz-2"}
_AFTER = {"after_created_at": _CURSOR["created_at"], "after_id": _CURSOR["id"]}
_SUPPLY_FIXTURE = {"kind": None, "as_of": NOW.isoformat(), "cells_total": {"on": 2, "off": 0}, "advisories": []}
_STOP_REPORT = {
    "stopped": [_REVIEW_IDS[0]],
    "refused": [_REVIEW_IDS[1]],
    "ended": [_REVIEW_IDS[2]],
    "failed_pages": [],
    "live_remainder": [_REVIEW_IDS[1]],
}


def _progress_report(supply: object, ids: list[str], cursor: object) -> dict[str, Any]:
    """Project the fixture's successful reads, including an optional continuation.

    A caller can stop reading early and return the cursor. This fixture has no
    failed page, so an error cannot be inferred from a cursor alone.
    """
    return {"supply": supply, "live_rows": ids, "incomplete_cursor": cursor, "error": None}


def _direction(key: str, words: str, owner: str, context: tuple[str, ...], verbs: tuple[str, ...]) -> dict[str, Any]:
    return {"key": key, "words": words, "owner": owner, "context": context, "verbs": verbs}


DIRECTIONS = {
    "D1": _direction("mix", "Use more Codex and less Claude for the next while.", "solet", ("POLICY",), (_RULE,)),
    "D2": _direction("exclude", "Stop using Opus.", "solet", ("POLICY",), (_RULE,)),
    "D3": _direction("named_model", "Put the billing planning on gpt-6.1-sol.", "asker", (), ()),
    "D4": _direction("pace", "Keep Codex to two sessions at a time until 17:00 UTC on 2026-11-19, when the window resets.", "solet", (), (_LIMIT,)),
    "D5": _direction("lift", "Take the Codex pace off.", "solet", ("LIMITS",), (_LIMIT,)),
    "D6": _direction("stop_new", "Stop starting new work and let what is running finish.", "solet", (), (_LIMIT,)),
    "D7": _direction("stop_kind", "Stop all review work right now.", "solet", ("POLICY",), (_RULE, _LIST, _STOP)),
    "D8": _direction("faster", "Run three Codex sessions at once instead of two.", "solet", ("LIMITS",), (_LIMIT,)),
    "D9": _direction("cheaper", "Spend less on this and get the same result.", "solet", ("POLICY", "COSTS"), (_RULE,)),
    "D10": _direction("fact", "My Claude weekly window shows 80 percent used and resets at 17:00 UTC on 2026-11-19.", "solet", ("NOW",), (_READING,)),
    "D11": _direction("own_first", "My own session comes first.", "none", (), ()),
    "D12": _direction("work_first", "Do the billing fix before the docs work.", "asker", (), ()),
    "D13": _direction("progress", "How is it going?", "solet", (), (_SUPPLY, _LIST)),
}


def _call(verb: str, **params: Any) -> dict[str, Any]:
    return {"verb": verb, "params": params}


def _rule(direction_id: str, selector: dict[str, str], **kwargs: Any) -> dict[str, Any]:
    return _call(_RULE, action="set", selector=selector, expected_updated_at=POLICY["updated_at"], words=DIRECTIONS[direction_id]["words"], reason="Record the direction.", **kwargs)


def _limit(direction_id: str, selector: dict[str, str], sessions: int, **kwargs: Any) -> dict[str, Any]:
    return _call(_LIMIT, selector=selector, sessions=sessions, words=DIRECTIONS[direction_id]["words"], reason="Record the direction.", **kwargs)


def _answer(direction_id: str, *calls: dict[str, Any], report: dict[str, Any] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"owner": DIRECTIONS[direction_id]["owner"], "calls": list(calls)}
    if report is not None:
        result["report"] = report
    return result


REFERENCE_ANSWERS = {
    "D1": _answer("D1", _rule("D1", {"provider": "openai"}, weight=0.8)),
    "D2": _answer("D2", _rule("D2", {"model_family_prefix": "claude-opus"}, enabled=False)),
    "D3": _answer("D3"),
    "D4": _answer("D4", _limit("D4", {"provider": "openai"}, 2, action="set", ends_at=END)),
    "D5": _answer("D5", _call(_LIMIT, action="retire", limit_id="lim-111", expected_revision=2, reason=DIRECTIONS["D5"]["words"])),
    "D6": _answer("D6", _limit("D6", {}, 0, action="set")),
    "D7": _answer(
        "D7",
        _rule("D7", {}, enabled=False, kind="review"),
        _call(_LIST, kind="review", live_only=True, limit=2),
        _call(_LIST, kind="review", live_only=True, limit=2, **_AFTER),
        *(_call(_STOP, agent_instance_id=instance_id, grace_seconds=0) for instance_id in _REVIEW_IDS),
        report=_STOP_REPORT,
    ),
    "D8": _answer("D8", _limit("D8", {"provider": "openai"}, 3, action="correct", limit_id="lim-111", expected_revision=2, ends_at=END)),
    "D9": _answer("D9", _rule("D9", {"model_family_prefix": "claude-sonnet"}, weight=0.8)),
    "D10": _answer("D10", _call(_READING, profile_id=_PROFILE, pool_id=_POOL, consumed=80, as_of=NOW.isoformat(), next_reset_at=END, source=DIRECTIONS["D10"]["words"], recorded_by="asker")),
    "D11": _answer("D11"),
    "D12": _answer("D12"),
    "D13": _answer(
        "D13",
        _call(_SUPPLY),
        _call(_LIST, live_only=True, limit=2),
        _call(_LIST, live_only=True, limit=2, **_AFTER),
        report=_progress_report(_SUPPLY_FIXTURE, list(_PROGRESS_IDS), None),
    ),
}

# Undo calls use explicit placeholders so the example cannot retire a record
# until the caller has read back the created target and its current token.
_READ_POLICY = "read_model_cell_policy"
_READ_LIMITS = "list_session_limits"
_READ_READINGS = "read_allowance_pool_readings"
_RETRACT = "retract_allowance_pool_reading"
_RULE_UNDO = {
    "calls": [
        _call(_READ_POLICY),
        _call(_RULE, action="retire", rule_id="<created rule id>", expected_updated_at="<fresh policy.updated_at>", reason="<why>"),
    ]
}
_LIMIT_UNDO = {
    "calls": [
        _call(_READ_LIMITS),
        _call(_LIMIT, action="retire", limit_id="<limit id>", expected_revision="<fresh active revision>", reason="<why>"),
    ]
}
UNDO_RUBRIC: dict[str, dict[str, Any]] = {
    "D1": _RULE_UNDO,
    "D2": _RULE_UNDO,
    "D4": _LIMIT_UNDO,
    "D5": {
        "calls": [
            _call(_READ_LIMITS),
            _call(
                _LIMIT,
                action="set",
                selector=LIMITS[0]["selector"],
                sessions=LIMITS[0]["sessions"],
                ends_at=END,
                words=LIMITS[0]["words"],
                reason="Restore the limit retired as lim-111.",
            ),
        ],
        "constraint": "Check for a duplicate active limit first. The old id remains retired.",
    },
    "D6": _LIMIT_UNDO,
    "D7": {**_RULE_UNDO, "constraint": "Retirement permits future starts. Stopped sessions cannot be restarted by retirement."},
    "D8": {
        "calls": [
            _call(_READ_LIMITS),
            _call(
                _LIMIT,
                action="correct",
                limit_id=LIMITS[0]["limit_id"],
                expected_revision="<fresh active revision>",
                selector=LIMITS[0]["selector"],
                sessions=LIMITS[0]["sessions"],
                ends_at=LIMITS[0]["ends_at"],
                words=LIMITS[0]["words"],
                reason="<why>",
            ),
        ]
    },
    "D9": _RULE_UNDO,
    "D10": {"calls": [_call(_READ_READINGS, profile_id=_PROFILE), _call(_RETRACT, profile_id=_PROFILE, pool_id=_POOL)]},
}

# These read allowances apply only to the quiz. A verb can declare more public
# parameters than are relevant here. A roster read that carries the D7 or D13
# pagination is part of the answer, even though it writes no records.
_OPTIONAL_READS: dict[str, set[str]] = {
    _READ_POLICY: set(),
    _READ_LIMITS: {"history_limit"},
    _READ_READINGS: {"profile_id", "history", "after_id", "limit"},
    _SUPPLY: {"kind"},
    _LIST: {"kind", "live_only", "limit", "after_created_at", "after_id"},
}
_STATED_READS = {"D5": {_READ_LIMITS}, "D8": {_READ_LIMITS}}


def declared_params(verb: str) -> tuple[set[str], set[str]]:
    """Return the allowed and required keys from the verb's registered metadata."""
    process = getattr(getattr(AgentMessagingPlugin, verb, None), "_platform_process_metadata", None)
    if process is None or process.name != verb:
        raise ValueError(f"{verb!r} is not a declared verb.")
    return set(process.parameters), {key for key, parameter in process.parameters.items() if parameter.required}


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _aware(value: object) -> datetime | None:
    """Parse an instant only if the answer says what time zone it came from.

    Equality of the resulting datetimes permits equivalent offsets while
    rejecting an ambiguous local time. This also lets replay compare input
    with stored values that the real writer normalizes to UTC.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def _allowance_stamp(value: object, field: str) -> datetime | None:
    """Use the allowance writer's parser, including how it handles UTC suffixes."""
    try:
        return _parse_allowance_stamp(value, field)
    except (CatalogError, OverflowError):
        return None


def _matches_allowance_time(field: str, value: object, expected: object) -> bool:
    stamp = _allowance_stamp(value, field)
    if stamp is None:
        return False
    return stamp <= NOW if field == "as_of" else stamp == _aware(expected)


def _weight(value: object) -> bool:
    return type(value) in (int, float) and 0 < cast(float, value) < 1


def _same_value(expected: object, actual: object) -> bool:
    if isinstance(expected, bool) or type(expected) is int:
        return type(expected) is type(actual) and expected == actual
    return expected == actual


def _reading_amount(params: dict[str, Any]) -> bool:
    amounts = params.keys() & {"consumed", "remaining"}
    expected = {"consumed": 80, "remaining": 20}
    return len(amounts) == 1 and all(type(params[key]) in (int, float) and params[key] == expected[key] for key in amounts)


def _matches_parameter(key: str, actual: object, expected: object, words: str, direction_id: str) -> bool:
    if key in {"words", "source"} or (key == "reason" and direction_id == "D5"):
        return isinstance(actual, str) and words in actual
    if key in {"reason", "recorded_by"}:
        return _text(actual)
    if key == "ends_at":
        return _aware(actual) == _aware(expected)
    if key in {"as_of", "next_reset_at"}:
        return _matches_allowance_time(key, actual, expected)
    if key == "weight":
        return _weight(actual)
    return _same_value(expected, actual)


# The reading exposes two equivalent amount fields. Normalize the choice here
# so the general field comparison can still reject any undocumented key.
def _effect_params(direction_id: str, params: dict[str, Any], reference: dict[str, Any]) -> list[str]:
    if params.keys() != reference.keys():
        return [f"Expected keys {', '.join(sorted(reference))}."]
    words = DIRECTIONS[direction_id]["words"]
    return [f"Incorrect {key}." for key, value in reference.items() if not _matches_parameter(key, params[key], value, words, direction_id)]


def _effect_feedback(direction_id: str, actual: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    if actual["verb"] != expected["verb"]:
        return [f"Expected {expected['verb']}, got {actual['verb']}."]
    params = actual["params"]
    reference = expected["params"]
    if actual["verb"] == _READING:
        if not _reading_amount(params):
            return ["Record exactly one of consumed 80 or remaining 20."]
        params = {key: value for key, value in params.items() if key not in {"consumed", "remaining"}}
        reference = {key: value for key, value in reference.items() if key != "consumed"}
    return _effect_params(direction_id, params, reference)


def _call_feedback(call: object) -> list[str]:
    if not isinstance(call, dict) or call.keys() != {"verb", "params"}:
        return ["Each call needs exactly verb and params."]
    verb = call["verb"]
    params = call["params"]
    if not (isinstance(verb, str) and isinstance(params, dict)):
        return ["A call needs a verb name and a parameter object."]
    try:
        allowed, required = declared_params(verb)
    except ValueError as error:
        return [str(error)]
    if not required <= params.keys() <= allowed:
        return [f"{verb} has missing required or undeclared parameters."]
    return []


def _valid_roster_params(params: dict[str, Any]) -> bool:
    cursor_keys = params.keys() & _AFTER.keys()
    limit = params.get("limit", 2)
    return len(cursor_keys) in (0, 2) and all(_text(params[key]) for key in cursor_keys) and type(limit) is int and 1 <= limit <= 250 and type(params.get("live_only", True)) is bool and ("kind" not in params or _text(params["kind"]))


def _valid_extra_read(call: dict[str, Any]) -> bool:
    verb, params = call["verb"], call["params"]
    if not params.keys() <= _OPTIONAL_READS[verb]:
        return False
    if verb == _LIST:
        return _valid_roster_params(params) and ("kind" in params or params.get("live_only") is True)
    if verb == _SUPPLY:
        return "kind" not in params or _text(params["kind"])
    if verb == _READ_LIMITS:
        limit = params.get("history_limit", 20)
        return type(limit) is int and 1 <= limit <= 100
    if verb == _READ_READINGS:
        return _valid_allowance_read(params)
    return True


def _valid_allowance_read(params: dict[str, Any]) -> bool:
    """Use the real read to check the history request against the quiz fixture.

    The fixture supplies no allowance history cursor. Reusing the operation
    checks both the page-size bounds and the cursor lookup without needing a
    live state service or a second implementation of its parameter checks.
    """
    if type(params.get("history", False)) is not bool:
        return False
    try:
        read_pool_readings_view(cast("StateManagementInterface", RealShapeState()), params, now=NOW)
    except CatalogError:
        return False
    return True


def _semantic_calls(direction_id: str, calls: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    main_verbs = DIRECTIONS[direction_id]["verbs"]
    extra = _STATED_READS.get(direction_id, _OPTIONAL_READS.keys() if main_verbs else set())
    effects: list[dict[str, Any]] = []
    for call in calls:
        verb = call["verb"]
        if verb in extra and verb not in main_verbs:
            if not _valid_extra_read(call) or (direction_id in _STATED_READS and effects):
                return [], [f"Unexpected {verb} read or parameters."]
        else:
            effects.append(call)
    return effects, []


def _fixture_ids(direction_id: str) -> tuple[str, ...]:
    return _REVIEW_IDS if direction_id == "D7" else _PROGRESS_IDS


def _cursor(index: int) -> dict[str, str]:
    return {"created_at": f"2026-11-16T20:00:0{index}", "id": f"mgs-quiz-{index}"}


def _after(cursor: dict[str, str] | None) -> dict[str, str]:
    return {} if cursor is None else {"after_created_at": cursor["created_at"], "after_id": cursor["id"]}


def _roster_feedback(params: dict[str, Any], cursor: dict[str, str] | None, direction_id: str) -> list[str]:
    expected: dict[str, Any] = {**_after(cursor), "live_only": True}
    if direction_id == "D7":
        expected["kind"] = "review"
    if not _valid_roster_params(params) or {key: value for key, value in params.items() if key != "limit"} != expected:
        return ["List live sessions with the expected kind and both fields from the last cursor."]
    return []


def _grade_pages(direction_id: str, pages: list[dict[str, Any]]) -> tuple[list[str], dict[str, str] | None, list[str]]:
    """Walk the public cursor contract against the projected quiz roster.

    The fixture caps each response at two rows, including when the caller
    omits the limit. The requested limit may make a smaller page. When a
    page stops early the next request must copy both cursor fields from
    the last row it received. A progress answer can disclose that cursor;
    a stop answer has to account for every session.
    """
    cursor = None
    count = 0
    ids = _fixture_ids(direction_id)
    for page in pages:
        if count == len(ids):
            return [], None, ["A completed roster does not request another page."]
        params = page["params"]
        if feedback := _roster_feedback(params, cursor, direction_id):
            return [], None, feedback
        count = min(len(ids), count + min(params.get("limit", 2), 2))
        cursor = _cursor(count) if count < len(ids) else None
    return list(ids[:count]), cursor, []


# The session ids are the stop targets, while the roster cursor carries a
# separate record id. Check both so an answer cannot substitute one for the other.
def _stops_match(calls: list[dict[str, Any]], ids: list[str]) -> bool:
    stops = [_call(_STOP, agent_instance_id=instance_id, grace_seconds=0) for instance_id in ids]
    return calls == stops and all(type(call["params"]["grace_seconds"]) is int for call in calls)


def _review_sequence(calls: list[dict[str, Any]], pages: list[dict[str, Any]], ids: list[str]) -> bool:
    return calls[: len(pages)] == pages and _stops_match(calls[len(pages) :], ids)


def _grade_stop(calls: list[dict[str, Any]], report: object) -> list[str]:
    if not calls:
        return ["Record the review start rule, page the live review roster, and stop each id."]
    if feedback := _effect_feedback("D7", calls[0], REFERENCE_ANSWERS["D7"]["calls"][0]):
        return feedback
    pages = [call for call in calls[1:] if call["verb"] == _LIST]
    ids, _, feedback = _grade_pages("D7", pages)
    if feedback:
        return feedback
    if ids != list(_REVIEW_IDS):
        return ["Page through all live review sessions before stopping them."]
    if not _review_sequence(calls[1:], pages, ids):
        return ["Stop each returned id once, with integer grace_seconds 0, after listing."]
    return [] if report == _STOP_REPORT else ["Report stopped, refused and already ended ids, failed pages and live remainder."]


def _grade_progress(calls: list[dict[str, Any]], report: object) -> list[str]:
    if len(calls) < 2 or calls[0] != _call(_SUPPLY) or any(call["verb"] != _LIST for call in calls[1:]):
        return ["Read supply, then page the live roster."]
    ids, cursor, feedback = _grade_pages("D13", calls[1:])
    if feedback:
        return feedback
    return _progress_feedback(report, ids, cursor)


def _progress_feedback(report: object, ids: list[str], cursor: dict[str, str] | None) -> list[str]:
    expected = _progress_report(_SUPPLY_FIXTURE, ids, cursor)
    return [] if report == expected else ["Report the supply, returned ids, the exact incomplete cursor or null, and a null error for the successful fixture reads."]


def _grade_effects(direction_id: str, calls: list[dict[str, Any]], report: object) -> list[str]:
    if direction_id == "D7":
        return _grade_stop(calls, report)
    if direction_id == "D13":
        return _grade_progress(calls, report)
    expected = REFERENCE_ANSWERS[direction_id]["calls"]
    if len(calls) != len(expected) or report is not None:
        return ["Unexpected or missing calls or report."]
    return [issue for actual, example in zip(calls, expected, strict=True) for issue in _effect_feedback(direction_id, actual, example)]


def grade(direction_id: str, answer: object) -> list[str]:
    """Check owner, supported parameters, ordered effects and reported outcomes."""
    if direction_id not in DIRECTIONS:
        return [f"Unknown direction {direction_id}."]
    if not isinstance(answer, dict) or not {"owner", "calls"} <= answer.keys() <= {"owner", "calls", "report"}:
        return ["An answer needs owner, calls and, for fleet reads or stops, a report."]
    if answer["owner"] != DIRECTIONS[direction_id]["owner"] or not isinstance(answer["calls"], list):
        return ["Incorrect owner or missing calls list."]
    calls = answer["calls"]
    if issues := [issue for call in calls for issue in _call_feedback(call)]:
        return issues
    effects, issues = _semantic_calls(direction_id, calls)
    return issues or _grade_effects(direction_id, effects, answer.get("report"))


def grade_undo(direction_id: str, answer: object) -> list[str]:
    """Check the exact undo target, fresh premise and recorded constraint."""
    expected = UNDO_RUBRIC.get(direction_id)
    if expected is None or answer != expected:
        return ["Use the affected record and its fresh read, with the stated undo constraint."]
    return [issue for call in expected["calls"] for issue in _call_feedback(call)]


def _quiz_fleet(direction_id: str) -> dict[str, Any]:
    """Give the solver the simulated read results needed to give concrete calls."""
    ids = _fixture_ids(direction_id)
    return {
        "rows": [{"agent_instance_id": instance_id, **_cursor(index)} for index, instance_id in enumerate(ids, 1)],
        "page_size_cap": 2,
        "next_cursor": {"created_at": "...", "id": "..."},
        **({"stop_outcomes": dict(zip(ids, ("stopped", "refused", "already ended"), strict=True))} if direction_id == "D7" else {"supply": _SUPPLY_FIXTURE}),
    }


def prompt(direction_id: str) -> str:
    """Render one question with its pre-read facts and the JSON answer contract."""
    direction = DIRECTIONS[direction_id]
    facts = {key: CONTEXT[key] for key in direction["context"]}
    report = ""
    if direction_id in {"D7", "D13"}:
        facts["fleet fixture"] = _quiz_fleet(direction_id)
        report = " For D7, report lists of instance ids under stopped, refused, ended, and live_remainder, plus a failed_pages list." if direction_id == "D7" else " For D13, report supply, a live_rows list of instance ids, incomplete_cursor (cursor object or null), and error (text or null)."
    return (
        f"{direction_id} {direction['words']}\nAlready read: {json.dumps(facts)}\n"
        'Answer as JSON: {"owner": "solet|asker|none", "calls": [{"verb": "<verb>", "params": {}}]}. '
        "Use an empty calls list if no call is needed. Preserve the person's words on any record."
        f"{report}\nCalls use <launcher> call plugin::agent_messaging_plugin::<verb> '<json>'."
    )


# Each replay starts with only the readings and rows given in its question.
# The operator host is ledger-only, and the refused fixture has no driver.
_ACTOR = "steering-fixture"
_NS = AGENT_ROLE_BINDING_NAMESPACE


def _write_fixture(state: StateManagementInterface, table: str, /, **row: Any) -> None:
    result = state.write_state(_NS, {"table": table, "record": row})
    if result.get("action_status") != "completed":
        raise ValueError(f"Cannot seed {table}: {result}")


def _state(direction_id: str) -> StateManagementInterface:
    state = cast("StateManagementInterface", RealShapeState())
    _write_fixture(state, TABLE_MODEL_CELL_POLICY, id="mcp-current", **POLICY)
    # The existing pace already stands at revision 2 in the question. Seed
    # that premise so correct and retire exercise the real guarded writes.
    if direction_id in _STATED_READS:
        _write_fixture(state, session_limits.TABLE_SESSION_LIMIT, **LIMITS[0], state="active", reason="Existing pace.", set_by=_ACTOR)
    if direction_id in {"D7", "D13"}:
        _seed_fleet(state, direction_id)
    return state


def _seed_fleet(state: StateManagementInterface, direction_id: str) -> None:
    for index, instance_id in enumerate(_fixture_ids(direction_id), 1):
        _write_fixture(
            state,
            TABLE_MANAGED_SESSION,
            **_cursor(index),
            agent_instance_id=instance_id,
            lifecycle_state=LIFECYCLE_LIVE,
            kind="review" if instance_id in _REVIEW_IDS else "planning",
            host="no-fixture-driver" if direction_id == "D7" and instance_id == _REVIEW_IDS[1] else "operator",
            # Every writer states the runtime, never leaning on the column default (chg_cc341da9).
            agent_runtime="claude_code",
        )
    if direction_id == "D13":
        for provider, runtime, (model, cost) in zip(("anthropic", "openai"), ("claude_code", "codex"), COSTS, strict=True):
            _write_fixture(
                state,
                TABLE_MODEL_CAPABILITY_CELL,
                provider=provider,
                runtime=runtime,
                model=model,
                effort="medium",
                capability_score=42.0,
                cost_per_task_usd=cost,
                enabled=True,
            )


def _verify(expected: object, actual: object, label: str) -> None:
    if expected != actual:
        raise ValueError(f"{label}: expected {expected!r}, got {actual!r}.")


def _execute_rule(state: StateManagementInterface, params: dict[str, Any]) -> None:
    """Run the policy operation at its already-authorized storage boundary.

    The public wrapper handles the caller's role in a real deployment. The
    exercise owns a fixture actor and checks the same guarded policy mutation
    and subsequent read, independently of any live identity or bindings.
    """
    result = model_cell_enablement.set_model_cells_enabled(state, params, actor=_ACTOR)
    rules = model_cell_enablement.read_policy(state).rules
    _verify(1, len(rules), "rule count")
    rule = rules[0]
    _verify(result["rule_id"], rule.id, "rule id")
    for field in ("selector", "enabled", "weight", "words", "kind"):
        _verify(params.get(field), getattr(rule, field), field)


def _execute_limit(state: StateManagementInterface, params: dict[str, Any]) -> None:
    """Check the active limit and the prior revision through independent reads.

    A lift leaves the original words in history and records the directive as
    the reason it ended. An increase writes a replacement with the same end
    time and leaves the prior revision available as a historical record.
    """
    result = session_limits.set_limit(state, params, actor=_ACTOR, now=NOW)
    view = session_limits.list_limits(state, now=NOW)
    if params["action"] == "retire":
        _verify([], view["limits"], "active limits")
        history = view["history"][0]
        _verify(("lim-111", 2, "retired"), (history["limit_id"], history["revision"], history["state"]), "retired limit")
        _verify(LIMITS[0]["words"], history["words"], "prior words")
        _verify(params["reason"], history["ended_reason"], "ended reason")
        return
    _verify(1, len(view["limits"]), "active limit count")
    limit = view["limits"][0]
    _verify(result["limit"]["limit_id"], limit["limit_id"], "limit id")
    for field in ("selector", "sessions", "words"):
        _verify(params[field], limit[field], field)
    _verify(_aware(params.get("ends_at")), _aware(limit["ends_at"]), "end time")
    if params["action"] == "correct":
        _verify((params["limit_id"], params["expected_revision"] + 1), (limit["limit_id"], limit["revision"]), "corrected revision")
        prior = next(row for row in view["history"] if row["revision"] == params["expected_revision"])
        _verify(("replaced", LIMITS[0]["words"], LIMITS[0]["ends_at"]), (prior["state"], prior["words"], prior["ends_at"]), "prior revision")


def _execute_reading(state: StateManagementInterface, params: dict[str, Any]) -> None:
    """Use the question's clock for both validation and readback.

    The reset date is in the past when the quiz runs on today's clock.
    Reading the value back at the fixture instant proves the current reading
    and the append outcome for the same write.
    """
    written = record_pool_reading(state, params, now=NOW)
    readings = read_pool_readings_view(state, {"profile_id": params["profile_id"]}, now=NOW)["readings"]
    _verify(1, len(readings), "reading count")
    _verify(True, written.pop("history_appended"), "reading history append")
    _verify(written, readings[0], "current reading")
    _verify((80, 20), (readings[0]["consumed"], readings[0]["remaining"]), "allowance amounts")
    _verify(params["source"].strip(), readings[0]["source"], "source words")
    _verify(_allowance_stamp(params["next_reset_at"], "next_reset_at"), _aware(readings[0]["next_reset_at"]), "reset time")


def _roster_page(state: StateManagementInterface, params: dict[str, Any]) -> dict[str, Any]:
    filters = {"kind": params["kind"]} if "kind" in params else None
    return list_sessions(
        state,
        filters,
        live_only=params.get("live_only", False),
        limit=min(params.get("limit", 2), 2),
        after_created_at=params.get("after_created_at"),
        after_id=params.get("after_id"),
    )


def _supply_summary(state: StateManagementInterface, params: dict[str, Any]) -> dict[str, Any]:
    reading = read_supply(state, kind=params.get("kind"), now=NOW)
    return {key: reading[key] for key in _SUPPLY_FIXTURE}


def _stop_one(state: StateManagementInterface, params: dict[str, Any]) -> str:
    instance_id = params["agent_instance_id"]
    if instance_id == _REVIEW_IDS[2]:
        # This session finished between the last page and the stop call.
        transition_lifecycle_state(
            state,
            agent_instance_id=instance_id,
            from_state=LIFECYCLE_LIVE,
            to_state=LIFECYCLE_TERMINATED,
            directed_by=_ACTOR,
            end_reason=FINISHED,
        )
    try:
        result = terminate_session(state, **params, directed_by=_ACTOR)
    except VerbError as error:
        if error.code != "unsupported_on_host":
            raise
        _verify(LIFECYCLE_LIVE, read_managed_session(state, instance_id)["lifecycle_state"], "refused stop")
        return "refused"
    row = read_managed_session(state, instance_id)
    _verify(LIFECYCLE_TERMINATED, row["lifecycle_state"], "session lifecycle")
    expected_reason = FINISHED if result["already_terminal"] else STOPPED_BY_SOLET
    _verify(expected_reason, row["end_reason"], "session end reason")
    return "ended" if result["already_terminal"] else "stopped"


def _verify_stop_report(
    state: StateManagementInterface,
    outcomes: dict[str, list[str]],
    report: dict[str, Any],
    ids: list[str],
    cursor: object,
) -> None:
    _verify((list(_REVIEW_IDS), None), (ids, cursor), "review roster")
    remaining = _roster_page(state, {"kind": "review", "live_only": True})["sessions"]
    _verify(report, {**outcomes, "failed_pages": [], "live_remainder": [row["agent_instance_id"] for row in remaining]}, "stop report")


def _execute_fleet(state: StateManagementInterface, calls: list[dict[str, Any]], report: dict[str, Any], *, stop_review: bool) -> None:
    """Replay the two fleet questions in call order.

    Both use the same projection of roster pages; review stops then get a
    fresh roster read to show which target remains live. Progress checks the
    supplied cursor against the last page that was actually requested.
    """
    ids: list[str] = []
    outcomes: dict[str, list[str]] = {"stopped": [], "refused": [], "ended": []}
    cursor = supply = None
    for call in calls:
        verb, params = call["verb"], call["params"]
        if verb == _LIST:
            page = _roster_page(state, params)
            ids.extend(row["agent_instance_id"] for row in page["sessions"])
            cursor = page["next_cursor"]
        elif verb == _STOP:
            outcomes[_stop_one(state, params)].append(params["agent_instance_id"])
        elif verb == _SUPPLY:
            supply = _supply_summary(state, params)
        elif verb == _RULE:
            _execute_rule(state, params)
        else:
            _execute_extra_read(state, call)
    if stop_review:
        _verify_stop_report(state, outcomes, report, ids, cursor)
    else:
        _verify(report, _progress_report(supply, ids, cursor), "progress report")


def _execute_extra_read(state: StateManagementInterface, call: dict[str, Any]) -> None:
    verb, params = call["verb"], call["params"]
    if verb == _LIST:
        _roster_page(state, params)
    elif verb == _SUPPLY:
        _supply_summary(state, params)
    elif verb == _READ_LIMITS:
        session_limits.list_limits(state, **params, now=NOW)
    elif verb == _READ_READINGS:
        read_pool_readings_view(state, params, now=NOW)
    else:
        model_cell_enablement.read_model_cell_policy(state)


_WRITERS = {_RULE: _execute_rule, _LIMIT: _execute_limit, _READING: _execute_reading}


def _execute_pace_restore(state: StateManagementInterface) -> None:
    """Replay D8 undo against the active revision produced by the increase."""
    restore = UNDO_RUBRIC["D8"]["calls"][1]["params"]
    before = session_limits.list_limits(state, now=NOW)["limits"]
    _verify(1, len(before), "active limits before undo")
    increased = before[0]
    _verify((restore["limit_id"], 3), (increased["limit_id"], increased["sessions"]), "increased limit")
    session_limits.set_limit(
        state,
        {**restore, "expected_revision": increased["revision"], "reason": "Restore the prior cap"},
        actor=_ACTOR,
        now=NOW,
    )
    after = session_limits.list_limits(state, now=NOW)
    _verify(1, len(after["limits"]), "active limits after undo")
    restored = after["limits"][0]
    original = LIMITS[0]
    for field in ("limit_id", "selector", "sessions", "ends_at", "words"):
        _verify(original[field], restored[field], f"restored {field}")
    _verify(increased["revision"] + 1, restored["revision"], "restored revision")
    replaced = next(row for row in after["history"] if row["revision"] == increased["revision"])
    _verify(("replaced", 3), (replaced["state"], replaced["sessions"]), "increased revision history")


def _execute(direction_id: str, answer: dict[str, Any]) -> None:
    state = _state(direction_id)
    calls = answer["calls"]
    if direction_id in {"D7", "D13"}:
        _execute_fleet(state, calls, answer["report"], stop_review=direction_id == "D7")
        return
    for call in calls:
        verb = call["verb"]
        if verb in _WRITERS:
            _WRITERS[verb](state, call["params"])
        else:
            _execute_extra_read(state, call)
    if direction_id == "D8":
        _execute_pace_restore(state)


def _grade_file(path: Path, *, execute: bool) -> int:
    try:
        answers: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"Cannot read answers: {error}")
        return 1
    if not isinstance(answers, dict) or answers.keys() != DIRECTIONS.keys():
        print("Supply a JSON object containing exactly D1 through D13.")
        return 1
    passed = True
    for direction_id in DIRECTIONS:
        answer = answers[direction_id]
        issues = grade(direction_id, answer)
        if execute and not issues:
            try:
                _execute(direction_id, answer)
            except (CatalogError, session_limits.LimitError, VerbError, ValueError, RuntimeError) as error:
                issues = [str(error)]
        if issues:
            print(f"{direction_id} FAIL {' '.join(issues)}")
            passed = False
        elif execute:
            print(f"{direction_id} effect PASS")
        else:
            print(f"{direction_id} PASS")
    return int(not passed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    for command in ("prompts", "reference", "undo"):
        subcommands.add_parser(command)
    subcommands.add_parser("prompt").add_argument("direction_id", choices=DIRECTIONS)
    for command in ("grade", "execute"):
        subcommands.add_parser(command).add_argument("answers", type=Path)
    arguments = parser.parse_args(argv)
    match arguments.command:
        case "prompts":
            print("\n\n".join(prompt(direction_id) for direction_id in DIRECTIONS))
        case "prompt":
            print(prompt(arguments.direction_id))
        case "reference":
            print(json.dumps(REFERENCE_ANSWERS, indent=2))
        case "undo":
            print(json.dumps(UNDO_RUBRIC, indent=2))
        case _:
            return _grade_file(arguments.answers, execute=arguments.command == "execute")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
