"""The end of a Claude session's temp folders.

Claude Code keeps a session's scratch (its scratchpad, its task output and its start
marker) in ``<root>/<project>/<claude session id>``, where the root is this user's
folder under the private temp folder and ``<project>`` is the working directory the
session started in. Nothing removed them, so the root held one folder per session ever
started. This module is the one place that removes them, at the two moments a session's
folders stop being needed: its terminal event (``_fire_session_terminal_dependencies``
in ``session_lifecycle_control``) and the solet's start check (``check_session_records``
in ``session_end``).

The session start hook records which instance ran each Claude session id in
``session_claude_mapping``; that row is the registration. A folder is removable when at
least one row names its session id and every instance the rows name has ended: it is
outside the live states and no watcher holds its lock (``instance_watch_held``). A
folder no row names is ``unmapped`` and is kept, because nothing here guesses an owner.
A folder with a live or watched instance is ``kept_live`` and is picked up by a later
start check.

Only a real directory whose name is a session id, that the running user owns, directly
inside a real directory directly inside the root, is ever judged; the root must itself be
a real directory. A project folder emptied by a removal is removed too. Nothing else is
touched: no other entry of the private temp folder, no file at the root, and nothing in
the user's home folder, where Claude Code keeps its transcripts.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from ananta.core.runtime.port_manager import get_runtime_dir
from ananta.llm.agent_messaging.role_binding import AGENT_ROLE_BINDING_NAMESPACE
from ananta.llm.agent_messaging.state_results import require_records

from .schema import TABLE_SESSION_CLAUDE_MAPPING
from .session_claude_mapping_store import list_session_claude_mappings
from .session_lifecycle_store import list_managed_sessions
from .session_list import _LIVE_STATES  # pyright: ignore[reportPrivateUsage]  # noqa: PLC2701
from .session_runtime_files import instance_watch_held

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from ananta.interfaces.state_management_interface import StateManagementInterface

logger = logging.getLogger(__name__)

SESSION_ID: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_Verdict = Literal["ended", "unmapped", "kept_live"]


@dataclass(frozen=True)
class TempFoldersRemoval:
    """What one call did, each entry named ``<project>/<claude session id>``.

    ``removed`` went. ``unmapped`` (no mapping row) and ``kept_live`` (a mapped instance is
    live or watched) stay. ``failed`` stay too: a folder that could not be judged or removed,
    a project folder or the root that could not be read, or the instance whose end call hit a
    fault.
    """

    removed: tuple[str, ...] = ()
    unmapped: tuple[str, ...] = ()
    kept_live: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


def claude_temp_root() -> Path:
    """This user's Claude Code temp folder under the private temp folder."""
    return Path("/private/tmp") / f"claude-{os.getuid()}"


def _is_session_folder(entry: os.DirEntry[str], uid: int, wanted: Callable[[str], bool]) -> bool:
    """A real directory, owned by ``uid``, named like a session id that ``wanted`` accepts."""
    return SESSION_ID.fullmatch(entry.name) is not None and wanted(entry.name) and entry.is_dir(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_uid == uid


def _scan(root: Path, wanted: Callable[[str], bool]) -> tuple[list[tuple[Path, str]], list[str]]:
    """The session folders ``wanted`` accepts inside the root's real project folders, and the projects that could not be read."""
    uid = os.getuid()
    folders: list[tuple[Path, str]] = []
    unreadable: list[str] = []
    with os.scandir(root) as projects:
        for project in projects:
            if not project.is_dir(follow_symlinks=False):
                continue
            try:
                with os.scandir(project.path) as entries:
                    folders.extend((Path(project.path), entry.name) for entry in entries if _is_session_folder(entry, uid, wanted))
            except OSError:
                logger.warning("temp folders: could not read %s", project.path, exc_info=True)
                unreadable.append(project.name)
    return folders, unreadable


def _judge(state: StateManagementInterface, live_instance_ids: Collection[str]) -> Callable[[str], _Verdict]:
    """A verdict for a Claude session id; the ledger and the runtime folder are asked once per id and per instance in one call."""
    verdicts: dict[str, _Verdict] = {}
    held: dict[str, bool] = {}

    def instance_live(instance: str) -> bool:
        if instance in live_instance_ids:
            return True
        if instance not in held:
            held[instance] = instance_watch_held(get_runtime_dir(), instance)
        return held[instance]

    def verdict(session_id: str) -> _Verdict:
        if session_id not in verdicts:
            rows = require_records(
                state.query_state(
                    AGENT_ROLE_BINDING_NAMESPACE,
                    {"table": TABLE_SESSION_CLAUDE_MAPPING, "filters": {"claude_session_id": session_id, "is_deleted": 0}},
                ),
            )
            instances = {str(row["agent_instance_id"]) for row in rows}
            if not instances:
                verdicts[session_id] = "unmapped"
            else:
                verdicts[session_id] = "kept_live" if any(instance_live(instance) for instance in instances) else "ended"
        return verdicts[session_id]

    return verdict


def _remove_folder(project: Path, name: str) -> None:
    """Remove one session folder, then its project folder if that left it empty."""
    shutil.rmtree(project / name)
    with contextlib.suppress(OSError):
        project.rmdir()


def _remove_ended(state: StateManagementInterface, live_instance_ids: Collection[str], wanted: Callable[[str], bool], root: Path) -> TempFoldersRemoval:
    """Judge every session folder of the root that ``wanted`` accepts and remove those whose sessions have ended."""
    if root.is_symlink():
        logger.warning("temp folders: %s is a symlink; nothing in it is judged", root)
        return TempFoldersRemoval(failed=(str(root),))
    if not root.is_dir():
        return TempFoldersRemoval()
    folders, unreadable = _scan(root, wanted)
    verdicts = _judge(state, live_instance_ids)
    outcomes: dict[_Verdict, list[str]] = {"ended": [], "unmapped": [], "kept_live": []}
    failed = list(unreadable)
    for project, name in folders:
        label = f"{project.name}/{name}"
        try:
            verdict = verdicts(name)
            if verdict == "ended":
                _remove_folder(project, name)
        except Exception as exc:  # noqa: BLE001 — one folder's fault never stops the rest
            logger.warning("temp folders: could not judge or remove %s: %s", label, exc, exc_info=True)
            failed.append(label)
        else:
            outcomes[verdict].append(label)
    return TempFoldersRemoval(tuple(sorted(outcomes["ended"])), tuple(sorted(outcomes["unmapped"])), tuple(sorted(outcomes["kept_live"])), tuple(sorted(failed)))


def end_session_temp_folders(state: StateManagementInterface, agent_instance_id: str, *, root: Path | None = None) -> TempFoldersRemoval:
    """Remove the folders of the Claude sessions this instance ran, as its terminal event passes.

    A session id that another mapped instance still runs, or whose watcher holds its lock,
    is kept for the solet's next start check. Never raises: a terminal event is not failed
    by a folder that could not be removed, and the next start check removes what this left.
    """
    try:
        session_ids = {str(row["claude_session_id"]) for row in list_session_claude_mappings(state, agent_instance_id)}
        if not session_ids:
            return TempFoldersRemoval()
        live = {str(row["agent_instance_id"]) for row in list_managed_sessions(state, {"lifecycle_state": list(_LIVE_STATES)})}
        return _remove_ended(state, live, lambda name: name in session_ids, claude_temp_root() if root is None else root)
    except Exception as exc:  # noqa: BLE001 — a temp-folder fault never fails a terminal event
        logger.warning("temp folders: could not end the folders of %s: %s", agent_instance_id, exc, exc_info=True)
        return TempFoldersRemoval(failed=(agent_instance_id,))


def sweep_ended_session_temp_folders(state: StateManagementInterface, live_instance_ids: Collection[str], *, root: Path | None = None) -> TempFoldersRemoval:
    """Remove the folders of every session whose mapped instances have all ended; count the unmapped ones, which stay.

    ``live_instance_ids`` are the instances with a record still live. Never raises.
    """
    top = claude_temp_root() if root is None else root
    try:
        return _remove_ended(state, live_instance_ids, lambda _name: True, top)
    except Exception as exc:  # noqa: BLE001 — a temp-folder fault never fails the start check
        logger.warning("temp folders: could not sweep %s: %s", top, exc, exc_info=True)
        return TempFoldersRemoval(failed=(str(top),))
