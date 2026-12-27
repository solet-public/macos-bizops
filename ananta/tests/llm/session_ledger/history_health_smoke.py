#!/usr/bin/env python3
"""The history's verdict: a stalled search index and an unreadable session are named, a busy or quiet one is healthy."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _stub_state_service import StubStateService  # noqa: E402
from ananta.interfaces.state_management_interface import StateManagementInterface  # noqa: E402
from ananta.llm.session_ledger import history_health as module  # noqa: E402
from ananta.llm.session_ledger.event_embeddings import EventEmbeddingWriter  # noqa: E402
from ananta.llm.session_ledger.repository import SessionLedgerRepository  # noqa: E402
from ananta.llm.session_ledger.session_failures import TABLE_SESSION_FAILURE  # noqa: E402

_NOW = datetime(2026, 10, 20, 12, tzinfo=UTC)
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    print(f"{'PASS' if condition else 'FAIL'} {label}")
    if not condition:
        _failed.append(label)


def _hours_ago(hours: float) -> str:
    """An arrival time as the ledger stores it: naive UTC."""
    return (_NOW - timedelta(hours=hours)).replace(tzinfo=None).isoformat()


class _Repo(SessionLedgerRepository):
    """The real repository; only the counts answer from the planted facts."""

    __slots__ = ("arrivals", "counted")

    def __init__(self, arrivals: list[str], *, failed_sessions: int = 0, failed_batches: int = 0) -> None:
        state = StubStateService()
        super().__init__(cast(StateManagementInterface, state))
        self.arrivals = arrivals
        self.counted: list[dict[str, Any]] = []
        answers = {TABLE_SESSION_FAILURE: failed_sessions, "import_batch": failed_batches}

        def count(_namespace: str, data: dict[str, Any]) -> dict[str, Any]:
            self.counted.append(data)
            return {"action_status": "completed", "data": {"result": {"value": answers[data["table"]]}}}

        state.count = count  # type: ignore[method-assign]

    def count_event_embedding_candidates_after(self, imported_at: str | None) -> int:
        raise AssertionError("the verdict must not count candidates")

    def list_event_embedding_candidates(self, *, limit: int, after: tuple[object, object] | None = None, order_column: str = "event_at", ascending: bool = False) -> list[dict[str, object]]:
        assert limit == 1 and order_column == "imported_at" and ascending
        arrivals = sorted(value for value in self.arrivals if after is None or value >= str(after[0]))
        return [{"imported_at": arrivals[0]}] if arrivals else []


def _verdict(repo: _Repo, *, cursor: float | None = None, progress: float | None = None, bound: bool = True) -> dict[str, Any]:
    if cursor is not None:
        repo.set_event_embed_cursor(_hours_ago(cursor))
    if progress is not None:
        repo.set_event_embed_progress({"updated_at": (_NOW - timedelta(hours=progress)).isoformat()})
    return module.build_history_health(repo, index_bound=bound, now=_NOW)


def index_cases() -> None:
    stalled = _verdict(_Repo([_hours_ago(400), _hours_ago(300), _hours_ago(1)]), cursor=400, progress=336)
    _check(stalled["index_stalled"] is True and stalled["healthy"] is False, "two weeks without a page while messages wait is a stalled index")
    _check(len(stalled["problems"]) == 1 and f"messages that arrived since {_hours_ago(300)} are waiting" in stalled["problems"][0] and "no progress since 2026-10-06" in stalled["problems"][0], f"the sentence names progress and arrival times: {stalled['problems']}")
    _check(_verdict(_Repo([_hours_ago(300)]))["index_stalled"] is True, "an index that never ran while messages wait is stalled")
    _check(_verdict(_Repo([_hours_ago(300)] * 5), cursor=400, progress=0.5)["healthy"] is True, "a long backlog that moves is healthy")
    _check(_verdict(_Repo([_hours_ago(400)]), cursor=400, progress=336)["healthy"] is True, "nothing waiting is healthy, however old the last page is")
    _check(_verdict(_Repo([_hours_ago(400), _hours_ago(2)]), cursor=400, progress=336)["healthy"] is True, "a first message after a long pause has not waited a day")
    unbound = _verdict(_Repo([_hours_ago(300)]), bound=False)
    _check(unbound["index_stalled"] is None and unbound["healthy"] is True, "a profile without an index has none to stall")


def session_cases() -> None:
    repo = _Repo([], failed_sessions=2, failed_batches=7)
    verdict = _verdict(repo)
    _check(verdict["healthy"] is False and verdict["failed_sessions"] == 2 and "2 session file(s) could not be read" in verdict["problems"][0], "sessions that could not be read are a problem with their number")
    _check(any(data["filters"] == {"status": "failed", "is_current": True, "is_deleted": 0} for data in repo.counted), "only current failures count, so a repaired file leaves the verdict")
    batches = _verdict(_Repo([], failed_batches=7))
    _check(batches["failed_import_batches"] == 7 and batches["healthy"] is True, "failed import batches are counted, not judged")


def coverage_case() -> None:
    writer = EventEmbeddingWriter(repository=SessionLedgerRepository(cast(StateManagementInterface, StubStateService())), embedding_service=None, vector_service=None)
    _check(writer.coverage()["history_health"] == writer.history_health(), "the coverage read carries the same verdict")


def main() -> int:
    index_cases()
    session_cases()
    coverage_case()
    print(f"history_health_smoke: {len(_failed)} failure(s)")
    return 1 if _failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
