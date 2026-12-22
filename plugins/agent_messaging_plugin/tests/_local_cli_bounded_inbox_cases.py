"""Bounded ordinary ``solet-bridge inbox`` cases for the registered local CLI smoke.

iss_25088d8b: the ordinary merged read re-emitted the instance's whole direct
history on every call, with no total bound (measured 153 direct rows, 273,791
bytes, 5,053 lines for one seat). These cases drive the real click command
against ``_InboxWorld``, an in-memory bridge that serves the two
``peer/inbox_for_session`` sections with their real paging contracts: a
forward, tie-safe direct read (``since`` then the opaque ``since_cursor``,
encoded with the server's own codec), a backward direct read (``after``) for
the observer path, and a newest-first role section with read receipts, a
200,000-byte page ceiling and one ``role_read_page_token`` per non-observer
page, acknowledged through ``peer_ack_role_read_page``.

``local_cli_smoke`` imports the ``test_bounded_inbox_*`` routines and its
``main()`` collects them.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import httpx
from ananta.llm.agent_messaging.peer_inbox_cursor import (
    decode_peer_inbox_since_cursor,
    encode_peer_inbox_since_cursor,
)
from click.testing import Result

import agent_messaging_plugin.local_cli.cli as cli_mod

# The stated emission contract of one ordinary read (iss_25088d8b).
_ROW_BUDGET = 50
_BYTE_BUDGET = 200_000
_ROLE_PAGE_BYTE_CEILING = 200_000
_START = datetime(2026, 12, 2, 12, 7, 35)

_Key = tuple[datetime, str]


def _compact_bytes(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8"))


@dataclass
class _InboxWorld:
    """In-memory bridge for one session: both inbox sections and the page ack."""

    direct: list[dict[str, Any]] = field(default_factory=lambda: [])
    role: list[dict[str, Any]] = field(default_factory=lambda: [])
    receipts: set[str] = field(default_factory=lambda: set())
    tokens: dict[str, list[str]] = field(default_factory=lambda: {})
    acked: list[str] = field(default_factory=lambda: [])
    queries: list[dict[str, str]] = field(default_factory=lambda: [])
    actions: dict[str, str] = field(default_factory=lambda: {})

    def add_direct(self, msg_id: str, created_at: datetime, *, text: str, label: str = "Peer-Lane") -> dict[str, Any]:
        entry = _entry(msg_id, created_at, text=text, label=label)
        self.direct.append(entry)
        return entry

    def add_role(self, msg_id: str, created_at: datetime, *, text: str, label: str) -> dict[str, Any]:
        entry = _entry(msg_id, created_at, text=text, label=label)
        entry["thread_id"] = "role:Main-Seat"
        entry["sender_principal_kind"] = "system" if label.startswith("System") else "session"
        entry["identity_trust"] = "registered_binding"
        entry["transport_principal"] = f"principal-{label}"
        self.role.append(entry)
        return entry

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/bridge/open":
            return httpx.Response(200, json={"bridge_id": "agc-bounded", "session_id": "s"})
        if path.endswith("/close"):
            return httpx.Response(200, json={"status": "closed"})
        if path.endswith("/peer/inbox_for_session"):
            params = dict(request.url.params)
            self.queries.append(params)
            return httpx.Response(200, json=self._page(params))
        if path.endswith("/process/call"):
            token = str(json.loads(request.content)["arguments"]["page_token"])
            self.acked.append(token)
            self.receipts.update(self.tokens[token])
            action = f"ae-{len(self.actions)}"
            self.actions[action] = token
            return httpx.Response(200, json={"status": "queued", "action_id": action})
        if "/process/result/" in path:
            return httpx.Response(200, json={"status": "completed", "result": {"action_status": "completed", "data": {"status": "acked"}}})
        return httpx.Response(404, json={"detail": f"unmapped {path}"})

    def _page(self, params: dict[str, str]) -> dict[str, Any]:
        limit = max(1, min(100, int(params["limit"])))
        observer = params.get("observer") == "true"
        page: dict[str, Any] = {"recipient_agent_id": "claude_code", "recipient_agent_instance_id": "agi-bounded"}
        horizon = self._direct_section(params, limit, page)
        self._role_section(params, limit, observer, horizon, page)
        return page

    def _direct_section(self, params: dict[str, str], limit: int, page: dict[str, Any]) -> datetime | None:
        ordered = sorted(self.direct, key=_key)
        if "since_cursor" in params or "since" in params:
            return _forward_direct(ordered, params, limit, page)
        newest_first = list(reversed(ordered))
        if "after" in params:
            after_ts = datetime.fromisoformat(params["after"])
            newest_first = [row for row in newest_first if _created(row) < after_ts]
        chosen = newest_first[:limit]
        page["entries"] = chosen
        page["instance_exhausted"] = len(newest_first) <= limit
        page["next_after_created_at"] = chosen[-1]["message"]["created_at"] if chosen else None
        page["next_since_cursor"] = None
        return None

    def _role_section(self, params: dict[str, str], limit: int, observer: bool, horizon: datetime | None, page: dict[str, Any]) -> None:
        rows = self._visible_role_rows(params, observer, horizon)
        chosen = _ceiling_page(rows[:limit])
        page["role_entries"] = chosen
        page["next_role_cursor"] = f"{chosen[-1]['message']['created_at']}|{_id(chosen[-1])}" if len(chosen) < len(rows) else None
        page.update(role_section_status="ok", role_section_error=None, role_floor_applied=False, role_history_cursor=None)
        page["role_since_created_at"] = horizon.isoformat() if horizon is not None else None
        if not observer and chosen:
            token = f"tok-{len(self.tokens)}"
            self.tokens[token] = [_id(row) for row in chosen]
            page["role_read_page_token"] = token

    def _visible_role_rows(self, params: dict[str, str], observer: bool, horizon: datetime | None) -> list[dict[str, Any]]:
        """Newest first; receipts hide rows from a non-observer read only."""
        rows = sorted(self.role, key=_key, reverse=True)
        if not observer:
            rows = [row for row in rows if _id(row) not in self.receipts]
        if horizon is not None:
            rows = [row for row in rows if _created(row) > horizon]
        if "role_after" in params:
            created, msg_id = params["role_after"].split("|", 1)
            boundary: _Key = (datetime.fromisoformat(created), msg_id)
            rows = [row for row in rows if _key(row) < boundary]
        return rows


def _forward_direct(ordered: list[dict[str, Any]], params: dict[str, str], limit: int, page: dict[str, Any]) -> datetime:
    """The server's forward read: ``since`` on page one, then the opaque cursor."""
    if "since_cursor" in params:
        decoded = decode_peer_inbox_since_cursor(params["since_cursor"])
        horizon, after = decoded.horizon, (decoded.after_created_at, decoded.after_id)
        rows = [row for row in ordered if _key(row) > after]
    else:
        horizon = datetime.fromisoformat(params["since"])
        rows = [row for row in ordered if _created(row) > horizon]
    chosen = rows[:limit]
    page["entries"] = chosen
    page["instance_exhausted"] = len(rows) <= limit
    page["next_since_cursor"] = encode_peer_inbox_since_cursor(horizon=horizon, after_created_at=_created(chosen[-1]), after_id=_id(chosen[-1])) if chosen else params.get("since_cursor")
    page["next_after_created_at"] = None
    return horizon


def _ceiling_page(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The server's role page byte ceiling: stop before it, but keep one row."""
    chosen: list[dict[str, Any]] = []
    size = 0
    for row in rows:
        row_size = _compact_bytes(row)
        if chosen and size + row_size > _ROLE_PAGE_BYTE_CEILING:
            break
        chosen.append(row)
        size += row_size
    return chosen


def _entry(msg_id: str, created_at: datetime, *, text: str, label: str) -> dict[str, Any]:
    return {
        "thread_id": f"agt-{msg_id}",
        "sender_agent_id": "codex" if "codex" in label else "claude_code",
        "sender_agent_instance_id": f"agi-{label.lower()}",
        "sender_session_label": label,
        "message": {
            "id": msg_id,
            "cursor": 1,
            "role": "originator",
            "kind": "message",
            "content": [{"type": "text", "text": text}],
            "action_id": None,
            "backend_session_id": None,
            "error": None,
            "artifacts": [],
            "metadata": {"peer": True, "important": True, "sender_session_label": label},
            "created_at": created_at.isoformat(),
        },
    }


def _created(row: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(row["message"]["created_at"])


def _id(row: dict[str, Any]) -> str:
    return str(row["message"]["id"])


def _key(row: dict[str, Any]) -> _Key:
    return (_created(row), _id(row))


def _body(index: int, size: int) -> str:
    stem = f"message {index}: "
    return stem + "x" * max(0, size - len(stem))


_ROLE_SENDERS = ("System (Job Completion)", "Operator", "Main-Seat-codex", "Git-Controller")


def _seat_world(direct_rows: int, role_rows: int) -> _InboxWorld:
    """The measured seat: about 1.8 KB per direct row and 2.3 KB per role row."""
    world = _InboxWorld()
    for index in range(direct_rows):
        world.add_direct(f"d{index:03d}", _START + timedelta(minutes=index), text=_body(index, 1_400))
    for index in range(role_rows):
        world.add_role(f"r{index:03d}", _START + timedelta(minutes=index, seconds=30), text=_body(index, 1_900), label=_ROLE_SENDERS[index % len(_ROLE_SENDERS)])
    return world


def _invoke_inbox(world: _InboxWorld, session: str, *args: str) -> Result:
    from local_cli_smoke import _invoke

    with patch.dict(os.environ, {"AGENT_SESSION_ID": session}):
        return _invoke(["inbox", *args], world.handler)


@dataclass
class _Drain:
    """Every ordinary read made until one reported complete, in order."""

    payloads: list[dict[str, Any]]
    acked_per_call: list[list[str]]

    def ids(self, section: str) -> list[str]:
        return [str(m["message"]["id"]) for p in self.payloads for m in p["messages"] if m["section"] == section]


def _drain(world: _InboxWorld, session: str, *, max_calls: int = 20) -> _Drain:
    """Repeat the ordinary read until complete, asserting the bound on every call."""
    drain = _Drain(payloads=[], acked_per_call=[])
    for _ in range(max_calls):
        acked_before = len(world.acked)
        result = _invoke_inbox(world, session)
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        drain.payloads.append(payload)
        drain.acked_per_call.append(world.acked[acked_before:])
        _assert_within_bound(payload)
        _assert_acks_cover_emitted_role_rows(world, world.acked[acked_before:], payload)
        if payload["complete"]:
            assert payload["continuation"] is None, payload["continuation"]
            return drain
        assert payload["continuation"] is not None, "complete=false must carry an explicit continuation"
        assert "repeat solet-bridge inbox" in result.stderr, result.stderr
    raise AssertionError(f"ordinary reads never reported complete within {max_calls} calls")


def _assert_acks_cover_emitted_role_rows(world: _InboxWorld, acked: list[str], payload: dict[str, Any]) -> None:
    """The tokens a read acknowledged cover exactly the role rows it emitted."""
    emitted_role = {str(m["message"]["id"]) for m in payload["messages"] if m["section"] == "role"}
    acked_rows = {row for token in acked for row in world.tokens[token]}
    assert acked_rows == emitted_role, f"a role page token covered a row this call did not emit: acked {sorted(acked_rows - emitted_role)}, unacked emitted {sorted(emitted_role - acked_rows)}"


def _assert_within_bound(payload: dict[str, Any]) -> None:
    messages = payload["messages"]
    size = sum(_compact_bytes(m) for m in messages)
    bounded = payload.get("bounded")
    assert isinstance(bounded, dict), f"ordinary read states no emission bound; it emitted {len(messages)} rows and {size} bytes"
    assert (bounded["row_budget"], bounded["byte_budget"]) == (_ROW_BUDGET, _BYTE_BUDGET), bounded
    assert (bounded["emitted_rows"], bounded["emitted_bytes"]) == (len(messages), size), bounded
    if bounded["oversized"] is not None:
        assert len(messages) == 1, f"an oversized entry must be emitted alone: {len(messages)} entries"
        return
    assert len(messages) <= _ROW_BUDGET, f"ordinary read emitted {len(messages)} rows, over the {_ROW_BUDGET}-row bound"
    assert size <= _BYTE_BUDGET, f"ordinary read emitted {size} bytes, over the {_BYTE_BUDGET}-byte bound"


def _assert_exact(emitted: list[dict[str, Any]], world_rows: list[dict[str, Any]], section: str) -> None:
    """Every emitted entry is byte-equal to the stored row, authority fields included."""
    by_id = {_id(row): row for row in world_rows}
    for message in emitted:
        if message["section"] != section:
            continue
        stored = {**by_id[str(message["message"]["id"])], "section": section}
        assert json.dumps(message, sort_keys=True) == json.dumps(stored, sort_keys=True), f"entry {message['message']['id']} differs from the stored row"


def test_bounded_inbox_fresh_holder_reads_whole_history_once() -> None:
    """T3 (fresh holder): 153 direct and 120 role rows come back across bounded calls.

    Red before the fix: the first ordinary read emitted all 273 rows at once.
    Each call stays within 50 rows and 200,000 bytes, both sections appear
    under mixed pressure, the union is every row exactly once with exact body
    and authority, a repeat returns nothing, and an observer read still sees
    the whole history.
    """
    world = _seat_world(153, 120)
    drain = _drain(world, "ases-bounded-fresh")
    assert drain.payloads[0]["since_applied"] is None, "a session with no stored cursor reads the whole direct history"
    assert len(drain.payloads) >= 2, "a 273-row inbox cannot fit one bounded read"
    first_sections = {m["section"] for m in drain.payloads[0]["messages"]}
    assert first_sections == {"direct", "role"}, f"mixed-section pressure starved a section: {first_sections}"
    assert drain.ids("direct") == [_id(row) for row in world.direct], "direct rows lost, repeated or out of order"
    role_ids = drain.ids("role")
    assert len(role_ids) == len(set(role_ids)) and set(role_ids) == {_id(row) for row in world.role}, "role rows lost or repeated"
    for payload in drain.payloads:
        _assert_exact(payload["messages"], world.direct, "direct")
        _assert_exact(payload["messages"], world.role, "role")
    _assert_repeat_empty_and_history_observable(world, "ases-bounded-fresh", 153, 120)


def _assert_repeat_empty_and_history_observable(world: _InboxWorld, session: str, direct: int, role: int) -> None:
    """An ordinary repeat emits nothing; an observer read still sees all history."""
    again = _invoke_inbox(world, session)
    assert again.exit_code == 0, again.output
    repeat = json.loads(again.stdout)
    assert (repeat["messages"], repeat["complete"]) == ([], True), "an ordinary repeat re-emitted history"
    observed = _invoke_inbox(world, session, "--observer")
    assert observed.exit_code == 0, observed.output
    history = json.loads(observed.stdout)
    assert (history["direct_count"], history["role_count"], history["complete"]) == (direct, role, True), "observer history is no longer exhaustive"


def _arrive_after_history(world: _InboxWorld, later: datetime) -> None:
    """Seven direct rows (the fourth an Operator task) and 120 role rows."""
    for index in range(7):
        label = "Operator" if index == 3 else "Peer-Lane"
        world.add_direct(f"n{index}", later + timedelta(seconds=index), text=f"{label} task {index}: run the gate", label=label)
    for index in range(120):
        world.add_role(f"q{index:03d}", later + timedelta(seconds=10 + index), text=_body(index, 1_900), label=_ROLE_SENDERS[index % len(_ROLE_SENDERS)])


def test_bounded_inbox_marked_holder_gets_only_unshown_rows() -> None:
    """T3 (marked holder): after the 153-row history is shown, only new rows return.

    Seven new direct rows (one an Operator task) and 120 unreceipted role rows
    arrive. None of the 153 is emitted again, the union is exactly the new
    set, and the Operator task is byte-equal to the same row in an unbounded
    observer read.
    """
    world = _seat_world(153, 0)
    _drain(world, "ases-bounded-marked")
    _arrive_after_history(world, _START + timedelta(days=3))
    drain = _drain(world, "ases-bounded-marked")
    assert drain.ids("direct") == [f"n{index}" for index in range(7)], f"already-shown direct history re-emitted: {drain.ids('direct')[:5]}"
    shown_through = world.direct[152]["message"]["created_at"]
    assert drain.payloads[0]["since_applied"] == {"direct": shown_through, "role": None}, "an ordinary read hid shown direct rows without disclosing a horizon"
    assert sorted(drain.ids("role")) == [f"q{index:03d}" for index in range(120)]
    observed = json.loads(_invoke_inbox(world, "ases-bounded-marked", "--observer").stdout)
    operator = next(m for p in drain.payloads for m in p["messages"] if m["message"]["id"] == "n3")
    assert operator == next(m for m in observed["messages"] if m["message"]["id"] == "n3"), "Operator task authority differs from the observer read"
    assert operator["sender_session_label"] == "Operator"


def test_bounded_inbox_failed_output_commits_no_progress() -> None:
    """A killed or failed output marks no direct progress and acknowledges no role page."""
    world = _seat_world(60, 10)
    for attribute in ("_emit", "_flush_inbox_output"):
        with patch.object(cli_mod, attribute, side_effect=RuntimeError(attribute)):
            failed = _invoke_inbox(world, "ases-bounded-failed")
        assert failed.exit_code != 0, attribute
        assert (world.acked, world.receipts) == ([], set()), f"{attribute} failure acknowledged a role page"
    drain = _drain(world, "ases-bounded-failed")
    assert drain.ids("direct") == [_id(row) for row in world.direct], "a failed output advanced the direct cursor"
    assert sorted(drain.ids("role")) == sorted(_id(row) for row in world.role)


def test_bounded_inbox_oversized_entries_come_back_whole_and_alone() -> None:
    """A single entry larger than half the byte bound is returned whole, alone, and reported."""
    world = _seat_world(4, 3)
    big_direct = world.add_direct("d-big", _START + timedelta(minutes=1, seconds=10), text=_body(900, 250_000))
    big_role = world.add_role("r-big", _START + timedelta(minutes=2, seconds=50), text=_body(901, 150_000), label="Operator")
    drain = _drain(world, "ases-bounded-oversized")
    alone = {str(p["bounded"]["oversized"]["message_id"]): p for p in drain.payloads if p["bounded"]["oversized"] is not None}
    assert set(alone) == {"d-big", "r-big"}, f"oversized entries not reported alone: {sorted(alone)}"
    assert alone["d-big"]["messages"] == [{**big_direct, "section": "direct"}], "oversized direct entry not returned whole"
    assert alone["r-big"]["messages"] == [{**big_role, "section": "role"}], "oversized role entry not returned whole"
    assert drain.ids("direct") == [_id(row) for row in sorted(world.direct, key=_key)]
    assert sorted(drain.ids("role")) == sorted(_id(row) for row in world.role)


def test_bounded_inbox_identical_timestamps_split_without_loss() -> None:
    """Seventy direct rows sharing one created_at split across calls, none lost or repeated."""
    world = _InboxWorld()
    for index in range(70):
        world.add_direct(f"t{index:02d}", _START, text=f"tie {index}")
    drain = _drain(world, "ases-bounded-ties")
    assert len(drain.payloads) >= 2, "the tie group must be cut by the row bound"
    assert drain.ids("direct") == [f"t{index:02d}" for index in range(70)]


def test_bounded_inbox_later_delivery_after_complete() -> None:
    """After a complete read, a later delivery in each section is all the next read returns."""
    world = _seat_world(5, 5)
    _drain(world, "ases-bounded-later")
    world.add_direct("late-d", _START + timedelta(days=1), text="late direct")
    world.add_role("late-r", _START + timedelta(days=1, seconds=1), text="late role", label="Operator")
    drain = _drain(world, "ases-bounded-later")
    assert (drain.ids("direct"), drain.ids("role")) == (["late-d"], ["late-r"])


def test_bounded_inbox_overflowing_role_page_is_refetched_not_partly_acked() -> None:
    """A role page past the remaining bytes is refetched at the prefix that fits.

    Direct reserves 100,000 bytes; the first role page the server returns is
    near its 200,000-byte ceiling. Its token must never be acknowledged: only a
    page whose every row is emitted is.
    """
    world = _InboxWorld()
    for index in range(5):
        world.add_direct(f"big-d{index}", _START + timedelta(minutes=index), text=_body(index, 19_000))
    for index in range(30):
        world.add_role(f"big-r{index:02d}", _START + timedelta(hours=1, minutes=index), text=_body(index, 9_000), label="Operator")
    drain = _drain(world, "ases-bounded-overflow")
    first_tokens = [query for query in world.queries if "observer" not in query]
    assert first_tokens, "no non-observer role page was read"
    assert "tok-0" not in world.acked, "the overflowing first role page was acknowledged"
    assert sorted(drain.ids("role")) == sorted(_id(row) for row in world.role)
    assert drain.ids("direct") == [_id(row) for row in world.direct]


def test_bounded_inbox_concurrent_reads_never_rewind_the_direct_cursor() -> None:
    """A slower read that finishes last cannot move the direct cursor backward.

    Read A emits rows 0-49. Before A commits, read B runs twice and commits
    through row 99. A's older commit must not rewind B's, so the next read
    starts at row 100, and the union of all reads is every row.
    """
    world = _seat_world(120, 0)
    nested: list[dict[str, Any]] = []
    original_flush: Callable[[], None] = cli_mod._flush_inbox_output

    def slow_flush() -> None:
        original_flush()
        if not nested:
            with patch.object(cli_mod, "_flush_inbox_output", original_flush):
                for _ in range(2):
                    inner = _invoke_inbox(world, "ases-bounded-race")
                    nested.append(json.loads(inner.stdout))

    with patch.object(cli_mod, "_flush_inbox_output", slow_flush):
        outer = _invoke_inbox(world, "ases-bounded-race")
    assert outer.exit_code == 0, outer.output
    first = json.loads(outer.stdout)
    rest = _drain(world, "ases-bounded-race")
    ids = [str(m["message"]["id"]) for p in (first, *nested) for m in p["messages"]]
    assert rest.ids("direct")[0] == "d100", f"the direct cursor rewound: next read began at {rest.ids('direct')[:1]}"
    assert set(ids) | set(rest.ids("direct")) == {_id(row) for row in world.direct}
