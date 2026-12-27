"""The bridge read behind ``session_history`` in ``solet-bridge health``.

Apart from ``/health``: that endpoint does no I/O, so that it still answers when
the platform hangs, and this verdict comes from the database.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .bridge_sessions import run_bridge_work
from .http_routes import API_PREFIX

if TYPE_CHECKING:
    from fastapi import FastAPI


def register_session_history_route(app: FastAPI, get_ledger: Callable[[], Any | None]) -> None:
    """Attach ``GET /health/session-history``; the ledger is looked up per read, since it starts beside the bridge."""

    def read() -> dict[str, Any]:
        ledger = get_ledger()
        if ledger is None:
            return {"healthy": None, "error": "the session ledger is not running in this profile"}
        return dict(ledger.history_health())

    async def session_history() -> dict[str, Any]:
        return await run_bridge_work(read)

    app.add_api_route(f"{API_PREFIX}/health/session-history", session_history, methods=["GET"])
