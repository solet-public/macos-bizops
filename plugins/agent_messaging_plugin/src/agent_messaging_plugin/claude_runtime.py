"""What is particular to the Claude Code runtime, composed into its tmux and headless drivers.

The accepted-turn transcript and turn reader, the permission-prompt observation,
the end-of-session refusal read and the runtime's declared capabilities live here,
so shared code reaches each through a driver protocol or ``capability_report``.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from .accepted_turn_record import AcceptedTurnRecordMixin, launch_time, record_launch, transcript_rows
from .runtime_capabilities import (
    GENERATION_WITNESS_CAPABILITY,
    PICKUP_FIRST_DOORBELL,
    PICKUP_MODEL_CAPABILITY,
    PROVIDER_ENV_CAPABILITY,
    TURN_END_WORK_REPORT_CAPABILITY,
    WITNESS_SESSION_MAPPING,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from ananta.interfaces.state_management_interface import StateManagementInterface

    from .provider_refusal import IgnoredRefusal, RefusedProvider
    from .session_hosts import AcceptedUserTurn

logger = logging.getLogger(__name__)

CLAUDE_RUNTIME_CAPABILITIES: Final[Mapping[str, object]] = {
    PICKUP_MODEL_CAPABILITY: PICKUP_FIRST_DOORBELL,
    GENERATION_WITNESS_CAPABILITY: WITNESS_SESSION_MAPPING,
    PROVIDER_ENV_CAPABILITY: True,
    TURN_END_WORK_REPORT_CAPABILITY: True,
}
PROMPT_TAIL_LINES: Final = 15
PROMPT_QUESTION: Final = "Do you want to proceed?"
PROMPT_OPTION_ONE: Final = re.compile(r"^\s*(?:❯\s*)?1\.\s+Yes\b")


def supplier_workspace_env_pairs(spec: Mapping[str, object], cwd: Path) -> list[str]:
    """``-e`` args for a pane in a workspace the supplier removes after the session.

    Removal needs the folder unchanged, ignored files included, and the session
    hooks' imports would otherwise leave Python cache files in it.
    """
    return ["-e", "PYTHONDONTWRITEBYTECODE=1"] if spec.get("supplier_workspace") == cwd else []


def _matches(path: Path, workspace: str, launched_at: datetime) -> bool:
    for row in transcript_rows(path):
        if "cwd" in row:
            stamp = row.get("timestamp")
            if not isinstance(stamp, str):
                return False
            return row["cwd"] == workspace and datetime.fromisoformat(stamp.replace("Z", "+00:00")) >= launched_at
    return False


def claude_transcript(workspace: str, launched_at: datetime) -> Path | None:
    name = "".join(c if c.isascii() and c.isalnum() else "-" for c in workspace)
    folder = Path.home() / ".claude" / "projects" / name
    matches = [path for path in folder.glob("*.jsonl") if _matches(path, workspace, launched_at)]
    if len(matches) > 1:
        raise RuntimeError("ambiguous Claude transcripts")
    return matches[0] if matches else None


def _turn(row: dict[str, Any], sequence: int, instance: str) -> AcceptedUserTurn | None:
    from .session_hosts import AcceptedUserTurn  # noqa: PLC0415 -- session_hosts builds these drivers

    if row.get("type") != "user" or row.get("isMeta"):
        return None
    content = row.get("message", {}).get("content")
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict) and content[0].get("type") == "text":
        content = content[0].get("text")
    return AcceptedUserTurn(row["uuid"], sequence, content.encode("utf-8"), instance) if isinstance(content, str) else None


def claude_turns(rows: Iterable[dict[str, Any]], instance: str) -> Iterator[AcceptedUserTurn]:
    for sequence, row in enumerate(rows, start=1):
        if (turn := _turn(row, sequence, instance)) is not None:
            yield turn


def prompt_shape_visible(text: str) -> bool:
    """A live prompt is the question line, alone, in the pane tail, with option 1 after it."""
    tail = [line for line in text.splitlines() if line.strip()][-PROMPT_TAIL_LINES:]
    for index, line in enumerate(tail):
        if line.strip() == PROMPT_QUESTION:
            return any(PROMPT_OPTION_ONE.match(later) for later in tail[index + 1 :])
    return False


class ClaudeRuntimeMixin(AcceptedTurnRecordMixin):
    """The behaviour both Claude drivers share."""

    transcript_locator = staticmethod(claude_transcript)
    turn_reader = staticmethod(claude_turns)

    def read_end_refusal(self, state: StateManagementInterface, row: Mapping[str, object], now: datetime) -> RefusedProvider | IgnoredRefusal | None:
        """The provider's refusal in the session's final transcript.

        A headless worker's refusal is read by the headless driver's own exit
        notice, so this read answers nothing for it.
        """
        if row.get("host") == "headless":
            return None
        from .provider_refusal import IgnoredRefusal, final_refusal_for_session  # noqa: PLC0415 -- it imports the host registry
        from .session_claude_mapping_store import list_session_claude_mappings  # noqa: PLC0415

        home = Path(os.environ.get("HOME", ""))
        if not home.is_absolute():
            return IgnoredRefusal("transcript_home_unavailable")
        mappings = list_session_claude_mappings(state, str(row["agent_instance_id"]))
        if not mappings:
            return IgnoredRefusal("transcript_mapping_absent")
        latest = max(mappings, key=lambda mapping: datetime.fromisoformat(str(mapping["captured_at"])))
        return final_refusal_for_session(home / ".claude" / "projects", str(latest["claude_session_id"]), now)


class ClaudePanePermissionMixin:
    """Observe the permission prompt a Claude pane shows; unreadable never means clear."""

    def capture_pane_text(self, host_ref: str) -> str:
        raise NotImplementedError

    def permission_prompt_state(self, host_ref: str) -> str:
        try:
            text = self.capture_pane_text(host_ref)
        except Exception:  # noqa: BLE001 -- optional observation must not block ledger reads
            logger.warning("Permission prompt observation unavailable for %s", host_ref, exc_info=True)
            return "unknown"
        if not text.strip():
            return "unknown"
        return "blocked" if prompt_shape_visible(text) else "not_detected"


class ClaudeTmuxRuntime(ClaudeRuntimeMixin, ClaudePanePermissionMixin):
    """What the Claude tmux driver composes: the shared behaviour and the pane prompt observation."""


__all__ = [
    "CLAUDE_RUNTIME_CAPABILITIES",
    "ClaudePanePermissionMixin",
    "ClaudeRuntimeMixin",
    "ClaudeTmuxRuntime",
    "claude_transcript",
    "claude_turns",
    "launch_time",
    "prompt_shape_visible",
    "record_launch",
    "supplier_workspace_env_pairs",
]
