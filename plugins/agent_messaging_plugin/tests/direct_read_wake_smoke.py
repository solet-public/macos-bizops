#!/usr/bin/env python3
"""A direct message the session has read is not named again at its turn end."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import local_cli_smoke as fixtures  # noqa: E402

from agent_messaging_plugin.local_cli import cli as cli_mod  # noqa: E402
from agent_messaging_plugin.local_cli import inbox_bound, wake_role_receipts  # noqa: E402
from agent_messaging_plugin.local_cli import wake as wake_mod  # noqa: E402
from agent_messaging_plugin.local_cli.cli import _note_inbox_call  # noqa: E402  # pyright: ignore[reportPrivateUsage]
from agent_messaging_plugin.local_cli.client import resolve_solet_name  # noqa: E402

_SESSION = "ases-direct-read"
_INBOX = "plugin::agent_messaging_plugin::peer_inbox"


def _event(message_id: str) -> str:
    return json.dumps(
        {
            "watch": "event",
            "event": {"event_type": "peer_message", "meta": {"message_id": message_id}},
        }
    )


def _catch_up(message_id: str) -> str:
    return json.dumps({"watch": "inbox", "section": "entries", "entry": _entry(message_id)})


def _entry(message_id: str) -> dict[str, object]:
    return {"message": {"id": message_id, "created_at": "2026-12-25T10:00:00"}}


def _left(lines: list[str]) -> list[str]:
    left, warning = wake_role_receipts.reconcile_role_receipts(agent_session_id=_SESSION, agent_instance_id="agi-x", lines=lines)
    assert warning is None, warning
    return left


def _cli_boundary(root: str) -> None:
    page = fixtures._role_addressed_inbox_page()  # pyright: ignore[reportPrivateUsage]
    page["entries"] = [fixtures._entry("shown-1", "2026-09-12T00:00:01")]  # pyright: ignore[reportPrivateUsage]
    handler = fixtures._process_result_handler(page)  # pyright: ignore[reportPrivateUsage]
    spool = Path(root) / "spool"
    spool.write_text(_event("shown-1") + "\n" + _event("unread-2") + "\n", encoding="utf-8")
    with patch.dict(os.environ, {"AGENT_SESSION_LABEL": "controlled", "AGENT_INSTANCE_ID": "agi-controlled"}):
        observed = fixtures._invoke(["inbox", "--observer"], handler)  # pyright: ignore[reportPrivateUsage]
        assert observed.exit_code == 0 and "shown-1" in observed.output
        path = inbox_bound.direct_shown_path(resolve_solet_name(), _SESSION)
        assert not path.exists()
        with patch.object(cli_mod, "_flush_inbox_output", side_effect=RuntimeError("flush failed")):
            failed = fixtures._invoke(["inbox"], handler)  # pyright: ignore[reportPrivateUsage]
        assert failed.exit_code != 0 and not path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff")
        read = fixtures._invoke(["inbox"], handler)  # pyright: ignore[reportPrivateUsage]
        assert read.exit_code == 0 and "shown-1" in read.output and "unreadable ids" in read.output
        wake = CliRunner().invoke(cli_mod.cli, ["wake", "--spool", str(spool), "--max-wait", "0"])
        assert wake.exit_code == 2 and "shown-1" not in wake.output and "unread-2" in wake.output, wake.output
        assert Path(str(spool) + ".offset").read_text(encoding="utf-8").strip() == str(spool.stat().st_size)
        print(f"reader={_SESSION} displayed=shown-1 wake=unread-2 offset=0->{spool.stat().st_size}")


def _failure_cases(path: Path, lines: list[str]) -> None:
    uncertain = json.dumps({"watch": "event", "event": {"event_type": "other", "meta": {"message_id": "n-1199"}}})
    assert _left([uncertain]) == [uncertain]
    with patch.object(wake_role_receipts, "load_direct_shown", side_effect=PermissionError("denied")):
        left, warning = wake_role_receipts.reconcile_role_receipts(agent_session_id=_SESSION, agent_instance_id="agi-x", lines=lines)
        assert left == lines and warning and "denied" in warning
    path.write_bytes(b"\xff")
    left, warning = wake_role_receipts.reconcile_role_receipts(agent_session_id=_SESSION, agent_instance_id="agi-x", lines=lines)
    assert left == lines and warning
    inbox_bound.save_direct_shown(path, [_entry("recovered")])
    assert inbox_bound.load_direct_shown(path) == {"recovered"}


def _call_boundary() -> None:
    base, _ = fixtures._make_handler(["completed"])  # pyright: ignore[reportPrivateUsage]

    def handler(request: httpx.Request) -> httpx.Response:
        if "/process/result/" in request.url.path:
            return httpx.Response(200, json={"status": "completed", "result": {"data": {"entries": [_entry("call-shown")]}}})
        return base(request)

    result = fixtures._invoke(["call", _INBOX, json.dumps({"agent_session_id": _SESSION})], handler)  # pyright: ignore[reportPrivateUsage]
    assert result.exit_code == 0 and "call-shown" in result.output
    path = inbox_bound.direct_shown_path(resolve_solet_name(), _SESSION)
    assert "call-shown" in inbox_bound.load_direct_shown(path)


def _waits_past_read_mail(root: str) -> None:
    spool = Path(root) / "spool"
    spool.write_text(_event("read-1") + "\n", encoding="utf-8")
    inbox_bound.save_direct_shown(inbox_bound.direct_shown_path(resolve_solet_name(), _SESSION), [_entry("read-1")])

    def arrive(_seconds: float) -> None:
        with spool.open("a", encoding="utf-8") as handle:
            handle.write(_event("new-2") + "\n")

    with (
        patch.dict(os.environ, {"AGENT_SESSION_LABEL": "controlled", "AGENT_INSTANCE_ID": "agi-controlled"}),
        patch.object(wake_mod.time, "sleep", arrive),
    ):
        wake = CliRunner().invoke(cli_mod.cli, ["wake", "--spool", str(spool), "--max-wait", "20"])
    assert wake.exit_code == 2 and "new-2" in wake.output and "read-1" not in wake.output, (wake.exit_code, wake.output)
    assert Path(str(spool) + ".offset").read_text(encoding="utf-8").strip() == str(spool.stat().st_size)


def main() -> int:
    with (
        tempfile.TemporaryDirectory() as root,
        patch.dict(os.environ, {"XDG_RUNTIME_DIR": root, "AGENT_SESSION_ID": _SESSION}),
    ):
        lines = [_event("m-1"), _catch_up("m-2"), _event("m-3"), "not json"]
        assert _left(lines) == lines, "nothing read yet: every line stays"
        path = inbox_bound.direct_shown_path(resolve_solet_name(), _SESSION)
        inbox_bound.save_direct_shown(path, [_entry("m-1"), _entry("m-2")])
        assert _left(lines) == lines[2:], "both forms of a read message go, the unread one stays"
        job = {"result": {"data": {"entries": [_entry("m-3")]}}}
        _note_inbox_call(_INBOX, {"agent_session_id": _SESSION, "observer": True}, job)
        _note_inbox_call(_INBOX, {"agent_session_id": "ases-other"}, job)
        assert _left(lines) == lines[2:], "an observing read and a read of another session mark nothing"
        _note_inbox_call(_INBOX, {"agent_session_id": _SESSION}, job)
        assert _left(lines) == ["not json"], "a read through call marks too"
        inbox_bound.save_direct_shown(path, [_entry(f"n-{i}") for i in range(1200)])
        assert len(inbox_bound.load_direct_shown(path)) == 1000, "the file stays bounded"
        _failure_cases(path, lines)
    with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"XDG_RUNTIME_DIR": root, "AGENT_SESSION_ID": _SESSION}):
        _cli_boundary(root)
        _call_boundary()
    with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"XDG_RUNTIME_DIR": root, "AGENT_SESSION_ID": _SESSION}):
        _waits_past_read_mail(root)
    print("direct_read_wake_smoke OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
