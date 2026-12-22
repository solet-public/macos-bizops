#!/usr/bin/env python3
"""Exercise the public census failure counts with stub ledger rows."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "ananta" / "src"))

from ananta.services.session_ledger_service.service import SessionLedgerService  # noqa: E402


def _row(source_id: str, failed_sessions: str, failed_batches: str) -> dict[str, object]:
    return {
        "source_id": source_id,
        "source_kind": "codex_local",
        "root_uri": f"/census/{source_id}",
        "session_count": 0,
        "canonical_count": 0,
        "sibling_count": 0,
        "event_count": 0,
        "tool_call_count": 0,
        "owned_running_batches": 0,
        "unclaimed_route_batches": 0,
        "failed_session_count": failed_sessions,
        "failed_batch_count": failed_batches,
    }


def main() -> int:
    rows = [_row("a", "2", "3"), _row("b", "1", "4")]
    service = SessionLedgerService.__new__(SessionLedgerService)
    object.__setattr__(service, "_repository", SimpleNamespace(census_source_rows=lambda: rows))
    result = service.census()
    counts = [(row["failed_session_count"], row["failed_batch_count"]) for row in result["sources"]]
    assert counts == [(2, 3), (1, 4)], counts
    assert all(type(value) is int for pair in counts for value in pair), counts
    assert result["total_failed_sessions"] == 3, result
    assert result["total_failed_batches"] == 7, result
    del rows[0]["failed_session_count"]
    try:
        service.census()
    except KeyError as exc:
        assert exc.args == ("failed_session_count",), exc
    else:
        raise AssertionError("census accepted a row missing failed_session_count")
    print("PASS: census failure counts, totals, and missing field")
    return 0


if __name__ == "__main__":
    sys.exit(main())
