"""The supply read: what a solet will supply for a kind of work, in one bounded answer.

An asker gets, for an optional kind of work: each model and effort with its capability and cost and whether the rules leave
it on, and for a cell that is off the rule and words that turned it off; each session limit with its number, the places in use
and its words; the rules and limits that lapsed in the last day; and the live allowance readings with their age. The read
needs no session identity, changes nothing, runs no clock of its own and nothing depends on it having been read.

The answer is bounded. Cells that are on come first, then the cells that are off, in catalog order, cut at a shortlist; every
section reports how many rows it left out. The whole data object stays within ``SIZE_BUDGET`` less a reserve for the wrapper
the verb puts around it, serialized as the platform does (ASCII-escaped JSON), so a row cut for size is counted in its
section's not-shown figure. Every echoed free-text field is cut to ``WORDS_MAX`` UTF-8 bytes with an explicit marker.

A caller's mistake (a kind that is not a nonblank string) is refused, because the caller can correct it. A gap in what the
solet holds is not: the section that cannot be read answers empty, says so in ``advisories`` and the others are still answered.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from .allowance_pool_readings import read_pool_readings
from .model_capability_store import CatalogError, read_cells_page
from .model_cell_enablement import CellRule, decision, matches, read_policy, rule_words
from .session_limits import SessionLimit, active_limits, counted_session_views

if TYPE_CHECKING:
    from collections.abc import Callable

    from ananta.interfaces.state_management_interface import StateManagementInterface

CELLS_SHOWN: Final = 30
OFF_RULES_SHOWN: Final = 6
LIMITS_SHOWN: Final = 8
LAPSED_SHOWN: Final = 4
READINGS_SHOWN: Final = 8
WORDS_MAX: Final = 256
SIZE_BUDGET: Final = 16384
WRAPPER_RESERVE: Final = 256
DATA_BUDGET: Final = SIZE_BUDGET - WRAPPER_RESERVE
LAPSED_WINDOW: Final = timedelta(hours=24)
FULL_TABLE: Final = "read_model_cell_policy"
TRUNCATED: Final = " [truncated]"
_NO_WORDS: Final = "no words were recorded for this rule"


def _short(text: str) -> tuple[str, bool]:
    """The text cut to ``WORDS_MAX`` UTF-8 bytes on a character boundary, ending in the marker when it was cut."""
    raw = text.encode("utf-8")
    if len(raw) <= WORDS_MAX:
        return text, False
    room = WORDS_MAX - len(TRUNCATED.encode("utf-8"))
    return raw[:room].decode("utf-8", errors="ignore") + TRUNCATED, True


def _put_text(row: dict[str, Any], key: str, text: str) -> None:
    """Set a bounded free-text field on a row; a row that holds a cut field says ``truncated: true``."""
    row[key], cut = _short(text)
    if cut:
        row["truncated"] = True


def _kind(raw: object) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip():
        return raw
    raise CatalogError("parameter_invalid", "kind must be a nonblank string, or omitted.")


def _iso(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)


def _in_window(end: datetime, now: datetime) -> bool:
    """Lapsed in the last day: the window is open at its old end and closed at now."""
    return now - LAPSED_WINDOW < end <= now


def _rule_row(row: dict[str, Any], rule: CellRule, words: str) -> dict[str, Any]:
    _put_text(row, "words", words)
    if rule.kind is not None:
        _put_text(row, "kind", rule.kind)
    if rule.ends_at is not None:
        row["ends_at"] = _iso(rule.ends_at).isoformat()
    return row


def _cell_row(cell: dict[str, Any], deciding: str | None, words: dict[str, str]) -> dict[str, Any]:
    row: dict[str, Any] = {key: cell[key] for key in ("runtime", "model", "effort")}
    row.update({key: cell.get(key) for key in ("provider", "capability_score", "cost_per_task_usd")})
    row["on"] = deciding is None
    if deciding is not None:
        row["off_by"] = deciding
        _put_text(row, "off_words", words[deciding])
    return row


def _empty_cells() -> dict[str, Any]:
    return {"cells": [], "cells_total": {"on": 0, "off": 0}, "cells_not_shown": {"on": 0, "off": 0}, "off_rules": [], "off_rules_not_shown": 0, "lapsed_rules": [], "lapsed_rules_not_shown": 0}


def _empty_limits() -> dict[str, Any]:
    return {"limits": [], "limits_not_shown": 0, "lapsed_limits": [], "lapsed_limits_not_shown": 0}


def _empty_readings() -> dict[str, Any]:
    return {"readings": [], "readings_not_shown": 0, "readings_expired": 0}


def _off_rules(rules: tuple[CellRule, ...], words: dict[str, str], deciders: Counter[str]) -> tuple[list[dict[str, Any]], int]:
    """One row per rule that turned a cell off, the rule that turned off most first, then in policy order."""
    by_id = {rule.id: (position, rule) for position, rule in enumerate(rules)}
    ranked = sorted(deciders, key=lambda rule_id: (-deciders[rule_id], by_id[rule_id][0]))
    rows = [_rule_row({"rule_id": rule_id, "cells_off": deciders[rule_id]}, by_id[rule_id][1], words[rule_id]) for rule_id in ranked[:OFF_RULES_SHOWN]]
    return rows, max(0, len(ranked) - OFF_RULES_SHOWN)


def _lapsed_rules(rules: tuple[CellRule, ...], words: dict[str, str], now: datetime) -> tuple[list[dict[str, Any]], int]:
    ended = [(_iso(rule.ends_at), rule) for rule in rules if rule.ends_at is not None and _in_window(_iso(rule.ends_at), now)]
    ended.sort(key=lambda pair: pair[0], reverse=True)
    rows = [_rule_row({"rule_id": rule.id}, rule, words[rule.id]) for _, rule in ended[:LAPSED_SHOWN]]
    return rows, max(0, len(ended) - LAPSED_SHOWN)


def _cells_section(state: StateManagementInterface, kind: str | None, now: datetime) -> dict[str, Any]:
    """The cells the rules leave on for the kind (never the stored flag), the rules that turned the others off, the lapsed rules."""
    policy = read_policy(state)
    recovered = rule_words(state, policy.rules)
    words = {rule.id: rule.words or recovered.get(rule.id, _NO_WORDS) for rule in policy.rules}
    on_cells: list[dict[str, Any]] = []
    off_cells: list[tuple[dict[str, Any], str]] = []
    for cell in read_cells_page(state, ceiling=None).rows:
        enabled, deciding = decision(policy, cell, kind, now)
        if enabled:
            on_cells.append(cell)
        else:
            off_cells.append((cell, deciding))
    ordered: list[tuple[dict[str, Any], str | None]] = [*((cell, None) for cell in on_cells), *off_cells]
    shown = ordered[:CELLS_SHOWN]
    shown_on = min(len(on_cells), CELLS_SHOWN)
    off_rules, off_rules_not_shown = _off_rules(policy.rules, words, Counter(deciding for _, deciding in off_cells))
    lapsed, lapsed_not_shown = _lapsed_rules(policy.rules, words, now)
    return {
        "cells": [_cell_row(cell, deciding, words) for cell, deciding in shown],
        "cells_total": {"on": len(on_cells), "off": len(off_cells)},
        "cells_not_shown": {"on": len(on_cells) - shown_on, "off": len(off_cells) - (len(shown) - shown_on)},
        "off_rules": off_rules,
        "off_rules_not_shown": off_rules_not_shown,
        "lapsed_rules": lapsed,
        "lapsed_rules_not_shown": lapsed_not_shown,
    }


def _limit_row(limit: SessionLimit, views: list[dict[str, str]]) -> dict[str, Any]:
    row: dict[str, Any] = {"limit_id": limit.limit_id, "selector": dict(limit.selector), "sessions": limit.sessions, "in_use": sum(matches(limit.selector, view) for view in views)}
    _put_text(row, "words", limit.words)
    if limit.ends_at is not None:
        row["ends_at"] = limit.ends_at.isoformat()
    return row


def _lapsed_limit_row(limit: SessionLimit, end: datetime) -> dict[str, Any]:
    row: dict[str, Any] = {"limit_id": limit.limit_id}
    _put_text(row, "words", limit.words)
    row["ends_at"] = end.isoformat()
    return row


def _lapsed_limits(limits: list[SessionLimit], now: datetime) -> list[tuple[datetime, SessionLimit]]:
    """The limits whose end fell in the last day, newest first."""
    ended = [(limit.ends_at, limit) for limit in limits if limit.ends_at is not None and _in_window(limit.ends_at, now)]
    return sorted(ended, key=lambda pair: pair[0], reverse=True)


def _limits_section(state: StateManagementInterface, now: datetime) -> dict[str, Any]:
    """Each live limit with the places in use, counted as the room function counts them; the limits that lapsed in the last day."""
    limits = active_limits(state)
    if not limits:
        return _empty_limits()
    live = [limit for limit in limits if not limit.lapsed(now)]
    ended = _lapsed_limits(limits, now)
    views = counted_session_views(state) if live else []
    return {
        "limits": [_limit_row(limit, views) for limit in live[:LIMITS_SHOWN]],
        "limits_not_shown": max(0, len(live) - LIMITS_SHOWN),
        "lapsed_limits": [_lapsed_limit_row(limit, end) for end, limit in ended[:LAPSED_SHOWN]],
        "lapsed_limits_not_shown": max(0, len(ended) - LAPSED_SHOWN),
    }


def _readings_section(state: StateManagementInterface, now: datetime) -> dict[str, Any]:
    """The readings that are current now with their age; expired ones are only counted, and a reading from after now is neither."""
    readings = read_pool_readings(state)
    current = [reading for reading in readings if reading.is_current(now)]
    rows = [
        {
            "profile_id": reading.profile_id,
            "pool_id": reading.pool_id,
            "consumed": reading.consumed,
            "remaining": reading.remaining,
            "age_seconds": max(0, int((now - reading.as_of).total_seconds())),
            "expires_at": reading.effective_expiry.isoformat(),
        }
        for reading in current[:READINGS_SHOWN]
    ]
    return {"readings": rows, "readings_not_shown": max(0, len(current) - READINGS_SHOWN), "readings_expired": sum(reading.effective_expiry <= now for reading in readings)}


def _advice(section: str, exc: Exception) -> str:
    """One advisory naming the section, the error's code (its class when it has none) and its message, bounded."""
    code = getattr(exc, "code", None) or type(exc).__name__
    return _short(f"{section}: {code}: {exc}")[0]


def _section(name: str, read: Callable[[], dict[str, Any]], empty: Callable[[], dict[str, Any]], advisories: list[str]) -> dict[str, Any]:
    try:
        return read()
    except Exception as exc:  # noqa: BLE001 - an unreadable section is an advisory; the others are still answered
        advisories.append(_advice(name, exc))
        return empty()


def _assemble(kind: str | None, now: datetime, cells: dict[str, Any], limits: dict[str, Any], readings: dict[str, Any], advisories: list[str]) -> dict[str, Any]:
    return {
        "kind": None if kind is None else _short(kind)[0],
        "as_of": now.astimezone(UTC).isoformat(),
        "cells": cells["cells"],
        "cells_total": cells["cells_total"],
        "cells_not_shown": cells["cells_not_shown"],
        "off_rules": cells["off_rules"],
        "off_rules_not_shown": cells["off_rules_not_shown"],
        "limits": limits["limits"],
        "limits_not_shown": limits["limits_not_shown"],
        "lapsed": {
            "rules": cells["lapsed_rules"],
            "limits": limits["lapsed_limits"],
            "rules_not_shown": cells["lapsed_rules_not_shown"],
            "limits_not_shown": limits["lapsed_limits_not_shown"],
        },
        "readings": readings["readings"],
        "readings_not_shown": readings["readings_not_shown"],
        "readings_expired": readings["readings_expired"],
        "full_table": FULL_TABLE,
        "advisories": advisories,
    }


def _size(data: dict[str, Any]) -> int:
    return len(json.dumps(data, ensure_ascii=True).encode("utf-8"))


def _trim_one(data: dict[str, Any]) -> bool:
    """Drop the last row of the least important section that still has rows, and count it as not shown; False when none is left."""
    lapsed = data["lapsed"]
    for rows, counts, key in (
        (data["readings"], data, "readings_not_shown"),
        (lapsed["limits"], lapsed, "limits_not_shown"),
        (lapsed["rules"], lapsed, "rules_not_shown"),
        (data["off_rules"], data, "off_rules_not_shown"),
        (data["limits"], data, "limits_not_shown"),
    ):
        if rows:
            rows.pop()
            counts[key] += 1
            return True
    if data["cells"]:
        gone = data["cells"].pop()
        data["cells_not_shown"]["on" if gone["on"] else "off"] += 1
        return True
    return False


def _fit(data: dict[str, Any]) -> dict[str, Any]:
    """Trim tail rows in a fixed order until the serialized data fits; a displayed off cell keeps its words."""
    while _size(data) > DATA_BUDGET and _trim_one(data):
        pass
    return data


def read_supply(state: StateManagementInterface, *, kind: object = None, now: datetime | None = None) -> dict[str, Any]:
    """What the solet will supply now, for an optional kind of work; see the module docstring for the shape and the bound."""
    asked = _kind(kind)
    moment = datetime.now(UTC) if now is None else now
    advisories: list[str] = []
    cells = _section("cells", lambda: _cells_section(state, asked, moment), _empty_cells, advisories)
    limits = _section("limits", lambda: _limits_section(state, moment), _empty_limits, advisories)
    readings = _section("readings", lambda: _readings_section(state, moment), _empty_readings, advisories)
    return _fit(_assemble(asked, moment, cells, limits, readings, advisories))


def empty_supply_answer(kind: object, advisory: str, now: datetime | None = None) -> dict[str, Any]:
    """The answer with every section empty and one bounded advisory: for a caller that has no state to read, under the same bound."""
    moment = datetime.now(UTC) if now is None else now
    echoed = kind if isinstance(kind, str) else None
    return _fit(_assemble(echoed, moment, _empty_cells(), _empty_limits(), _empty_readings(), [_short(advisory)[0]]))
