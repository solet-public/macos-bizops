#!/usr/bin/env python3
"""``solet-bridge health`` shows the history's verdict beside ``status`` and never fails or changes because of it."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from local_cli_smoke import _invoke  # noqa: E402

from agent_messaging_plugin.session_history_route import register_session_history_route  # noqa: E402

_PATH = "/api/v1/bridge/health/session-history"
_PROBLEM = "the search index has made no progress since 2026-10-06"


def _check(condition: object, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    print(f"PASS {label}")


class _Ledger:
    def history_health(self) -> dict[str, Any]:
        return {"healthy": False, "problems": [_PROBLEM]}


def _route_answers(ledger: _Ledger | None, expected: dict[str, Any]) -> None:
    app = FastAPI()
    register_session_history_route(app, lambda: ledger)
    with TestClient(app) as client:
        answer = client.get(_PATH)
    _check(answer.status_code == 200 and answer.json() == expected, f"the route answers {expected}")


def _health(history: httpx.Response | Exception) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == _PATH:
            if isinstance(history, Exception):
                raise history
            return history
        return httpx.Response(200, json={"status": "healthy"})

    return _invoke(["health"], handler)


def _command_cases() -> None:
    told = _health(httpx.Response(200, json=_Ledger().history_health()))
    payload = json.loads(told.stdout)
    _check(told.exit_code == 0 and payload["status"] == "healthy" and payload["session_history"]["healthy"] is False, "a history problem stands beside the status, which setup waits for")
    _check(f"session history: {_PROBLEM}" in told.stderr, "and a person reads it on its own line")
    for name, history in (("an older platform", httpx.Response(404, text="Not Found")), ("a slow database", httpx.ReadTimeout("slow"))):
        result = _health(history)
        block = json.loads(result.stdout)["session_history"]
        _check(result.exit_code == 0 and block["healthy"] is None and block["error"], f"{name} leaves the command working and names the failed read")


def main() -> int:
    _route_answers(_Ledger(), {"healthy": False, "problems": [_PROBLEM]})
    _route_answers(None, {"healthy": None, "error": "the session ledger is not running in this profile"})
    _command_cases()
    print("session_history_health_smoke OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
