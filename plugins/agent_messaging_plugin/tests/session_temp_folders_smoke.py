#!/usr/bin/env python3
"""A Claude session's temp folders end with the session (chg_d68cb66c, Disk A5, plan disk-a5-a1).

Claude Code keeps a session's scratch (``scratchpad``, ``tasks``, ``started``) in
``<root>/<project>/<claude session id>``, and nothing removed it. The module under
test removes a session's folders when every instance its mapping rows name has ended
and none holds a watch lock. Each case drives one part of that against a temporary
root and a temporary runtime folder (``XDG_RUNTIME_DIR`` redirected). The production
root is patched to the temporary one in every case, so no case reads or changes the
real folder:

* (a)-(c) the module: one instance's folders, a live second instance, a held watcher;
* (d) the sweep: only ended, mapped, real session folders go, and the root itself is judged;
* (e) the solet's start check, which sweeps only when asked;
* (f) the session's own terminal event, on each path that fires it;
* (g) containment: a fault is counted and logged, and raises nothing.

Run::

    .venv/bin/python3 plugins/agent_messaging_plugin/tests/session_temp_folders_smoke.py
"""

from __future__ import annotations

import fcntl
import logging
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "ananta" / "src"))
sys.path.insert(0, str(ROOT / "plugins" / "agent_messaging_plugin" / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("SOLET_NAME", "temp-folders-smoke")

if TYPE_CHECKING:
    from collections.abc import Generator

    from ananta.interfaces.state_management_interface import StateManagementInterface

from _real_state_fake import RealShapeState  # noqa: E402

from agent_messaging_plugin import session_end, session_lifecycle_control, session_temp_folders  # noqa: E402
from agent_messaging_plugin.local_cli.spool import watch_singleton_lock_path  # noqa: E402
from agent_messaging_plugin.schema import LIFECYCLE_LIVE, LIFECYCLE_SPAWNING, LIFECYCLE_TERMINATED  # noqa: E402
from agent_messaging_plugin.session_claude_mapping_store import upsert_session_claude_mapping  # noqa: E402
from agent_messaging_plugin.session_lifecycle_control import terminate_session  # noqa: E402
from agent_messaging_plugin.session_lifecycle_store import (  # noqa: E402
    ManagedSessionSpec,
    insert_managed_session,
    transition_lifecycle_state,
)
from agent_messaging_plugin.session_temp_folders import (  # noqa: E402
    TempFoldersRemoval,
    end_session_temp_folders,
    sweep_ended_session_temp_folders,
)

_A = "agi-" + "a" * 32
_B = "agi-" + "b" * 32
_Z = "agi-" + "c" * 32
_W = "agi-" + "d" * 32
_S1 = "11111111-1111-4111-8111-111111111111"
_S2 = "22222222-2222-4222-8222-222222222222"
_S3 = "33333333-3333-4333-8333-333333333333"
_S4 = "44444444-4444-4444-8444-444444444444"
_S5 = "55555555-5555-4555-8555-555555555555"
_S6 = "66666666-6666-4666-8666-666666666666"
_S7 = "77777777-7777-4777-8777-777777777777"
_S8 = "88888888-8888-4888-8888-888888888888"

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str, detail: str = "") -> bool:
    global _passed
    text = f"temp-folders: {label}"
    if condition:
        _passed += 1
        print(f"  PASS  {text}")
        return True
    _failed.append(f"{text}: {detail}" if detail else text)
    print(f"  FAIL  {_failed[-1]}")
    return False


@contextmanager
def _scratch() -> Generator[Path]:
    """A root and a runtime folder of this case's own; the production root is patched to the root."""
    previous = os.environ.get("XDG_RUNTIME_DIR")
    with tempfile.TemporaryDirectory() as root_tmp, tempfile.TemporaryDirectory() as runtime_tmp:
        os.environ["XDG_RUNTIME_DIR"] = runtime_tmp
        root = Path(root_tmp)
        try:
            with mock.patch.object(session_temp_folders, "claude_temp_root", return_value=root):
                yield root
        finally:
            if previous is None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
            else:
                os.environ["XDG_RUNTIME_DIR"] = previous


def _folder(root: Path, project: str, session: str, *files: str) -> Path:
    """``<root>/<project>/<session>`` holding the named files (parents made)."""
    folder = root / project / session
    folder.mkdir(parents=True)
    for name in files:
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    return folder


def _real_shape(root: Path, project: str, session: str) -> Path:
    """A session folder shaped like the real ones: scratchpad, tasks and a start marker."""
    return _folder(root, project, session, "scratchpad/x", "tasks/y.output", "started/z")


@contextmanager
def _lock_held(path: Path) -> Generator[None]:
    """Hold the exclusive flock a running watcher holds, on a file description of its own."""
    descriptor = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


def _record(state: StateManagementInterface, key: str, *, terminated: bool = False) -> None:
    insert_managed_session(
        state,
        ManagedSessionSpec(agent_instance_id=key, label="temp-folders-fixture", session_origin="registered", host="operator"),
    )
    transition_lifecycle_state(state, agent_instance_id=key, from_state=LIFECYCLE_SPAWNING, to_state=LIFECYCLE_LIVE, directed_by="fixture")
    if terminated:
        transition_lifecycle_state(state, agent_instance_id=key, from_state=LIFECYCLE_LIVE, to_state=LIFECYCLE_TERMINATED, directed_by="fixture")


def _map(state: StateManagementInterface, instance: str, session: str) -> None:
    upsert_session_claude_mapping(
        state,
        agent_instance_id=instance,
        claude_session_id=session,
        captured_at="2026-11-21T00:00:00+00:00",
        capture_source="hook:startup",
    )


def _ledger() -> StateManagementInterface:
    return cast("StateManagementInterface", RealShapeState())


class _Warnings(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@contextmanager
def _warnings_logged() -> Generator[list[str]]:
    """The module's warnings, kept for the case to read instead of printed."""
    handler = _Warnings()
    session_temp_folders.logger.addHandler(handler)
    propagate = session_temp_folders.logger.propagate
    session_temp_folders.logger.propagate = False
    try:
        yield handler.messages
    finally:
        session_temp_folders.logger.propagate = propagate
        session_temp_folders.logger.removeHandler(handler)


def case_module_and_root() -> None:
    """The modules under test are this checkout's, and the production root is this user's folder under the private temp folder."""
    for module in (session_temp_folders, session_lifecycle_control, session_end):
        _check(Path(str(module.__file__)).resolve().is_relative_to(ROOT), f"{module.__name__} loads from this checkout")
    _check(session_temp_folders.claude_temp_root() == Path("/private/tmp") / f"claude-{os.getuid()}", "the production root is /private/tmp/claude-<uid>")


def case_an_ended_instance_loses_its_folders() -> None:
    """(a) Terminated A, mapped to S1, loses S1 under every project; an emptied project goes, one holding anything else stays."""
    with _scratch() as root:
        state = _ledger()
        _record(state, _A, terminated=True)
        _map(state, _A, _S1)
        first = _real_shape(root, "p1", _S1)
        _folder(root, "p2", _S1)
        other = _real_shape(root, "p1", _S3)
        removal = end_session_temp_folders(state, _A, root=root)
        _check(not first.exists() and not (root / "p2" / _S1).exists(), "(a) S1 is removed under both projects")
        _check(not (root / "p2").exists(), "(a) the project left empty is removed")
        _check((root / "p1").is_dir() and other.is_dir(), "(a) the project that holds another folder stays, and so does that folder")
        _check(removal.removed == (f"p1/{_S1}", f"p2/{_S1}"), "(a) removed names both folders", f"got {removal}")
        _check(removal.kept_live == () and removal.unmapped == () and removal.failed == (), "(a) nothing kept live, unmapped or failed")
        _check(end_session_temp_folders(state, _A, root=root) == TempFoldersRemoval(), "(a) a second call finds nothing and changes nothing")


def case_a_live_instance_keeps_the_folder() -> None:
    """(b) A folder mapped to a terminated instance and a live one stays, and goes once the live one ends."""
    with _scratch() as root:
        state = _ledger()
        _record(state, _A, terminated=True)
        _record(state, _B)
        _map(state, _A, _S2)
        _map(state, _B, _S2)
        folder = _real_shape(root, "q", _S2)
        kept = end_session_temp_folders(state, _A, root=root)
        _check(folder.is_dir() and kept.removed == (), "(b) the folder stays while a mapped instance is live")
        _check(kept.kept_live == (f"q/{_S2}",), "(b) kept_live names it", f"got {kept}")
        transition_lifecycle_state(state, agent_instance_id=_B, from_state=LIFECYCLE_LIVE, to_state=LIFECYCLE_TERMINATED, directed_by="fixture")
        after = end_session_temp_folders(state, _A, root=root)
        _check(not folder.exists() and after.removed == (f"q/{_S2}",), "(b) it is removed once every mapped instance has ended")


def case_a_held_watcher_keeps_the_folder() -> None:
    """(c) A terminated instance whose watcher still holds its lock keeps its folder, on both entry points."""
    with _scratch() as root:
        state = _ledger()
        _record(state, _A, terminated=True)
        _map(state, _A, _S1)
        folder = _real_shape(root, "p", _S1)
        lock = watch_singleton_lock_path("a", _A)
        lock.write_text("x\n", encoding="utf-8")
        with _lock_held(lock):
            ended = end_session_temp_folders(state, _A, root=root)
            swept = sweep_ended_session_temp_folders(state, set(), root=root)
        _check(folder.is_dir(), "(c) the folder stays while the watcher holds the lock")
        _check(ended.kept_live == (f"p/{_S1}",) and swept.kept_live == (f"p/{_S1}",), "(c) kept_live names it for the end call and the sweep", f"got {ended} / {swept}")
        after = sweep_ended_session_temp_folders(state, set(), root=root)
        _check(not folder.exists() and after.removed == (f"p/{_S1}",), "(c) the sweep removes it once the lock is free")


def case_the_sweep_touches_only_ended_mapped_session_folders() -> None:
    """(d) Unmapped, non-session, symlinked, non-directory, other-owner folders and loose files are all left."""
    with _scratch() as root, tempfile.TemporaryDirectory() as elsewhere_tmp:
        elsewhere = Path(elsewhere_tmp)
        state = _ledger()
        _record(state, _A, terminated=True)
        for session in (_S1, _S4, _S5, _S6, _S7):
            _map(state, _A, session)
        ended = _real_shape(root, "p", _S1)
        unmapped = _real_shape(root, "p", _S3)
        non_session = _folder(root, "p", "not-a-session", "scratchpad/x")
        (elsewhere / "kept.txt").write_text("x\n", encoding="utf-8")
        link = root / "p" / _S4
        link.symlink_to(elsewhere, target_is_directory=True)
        not_a_directory = root / "p" / _S5
        not_a_directory.write_text("x\n", encoding="utf-8")
        behind_link = elsewhere / _S6
        behind_link.mkdir()
        (behind_link / "x").write_text("x\n", encoding="utf-8")
        project_link = root / "linked"
        project_link.symlink_to(elsewhere, target_is_directory=True)
        loose = root / "loose.txt"
        loose.write_text("x\n", encoding="utf-8")
        foreign = _real_shape(root, "p", _S7)
        with mock.patch.object(session_temp_folders.os, "getuid", return_value=os.getuid() + 1):
            as_other_user = sweep_ended_session_temp_folders(state, set(), root=root)
        _check(foreign.is_dir() and as_other_user.removed == (), "(d) a folder the running user does not own is left, though its session ended")
        removal = sweep_ended_session_temp_folders(state, set(), root=root)
        _check(not ended.exists() and not foreign.exists(), "(d) the ended, mapped session folders are removed")
        _check(unmapped.is_dir() and removal.unmapped == (f"p/{_S3}",), "(d) an unmapped session folder is kept and counted once", f"got {removal.unmapped}")
        _check(non_session.is_dir(), "(d) a folder whose name is not a session id is left")
        _check(link.is_symlink() and (elsewhere / "kept.txt").is_file(), "(d) a symlink named like a session id is left, and so is its target")
        _check(not_a_directory.is_file(), "(d) a file named like a session id is left")
        _check(project_link.is_symlink() and (behind_link / "x").is_file(), "(d) a symlinked project folder is not entered")
        _check(loose.is_file() and (root / "p").is_dir(), "(d) a loose file at the root is left, and so is the project that still holds folders")
        _check(removal.removed == (f"p/{_S1}", f"p/{_S7}") and removal.failed == (), "(d) removed names exactly the two ended folders", f"got {removal}")


def case_the_root_is_judged() -> None:
    """(d) A root that is absent is nothing to do; a root that is a symlink is not entered, and is reported."""
    with _scratch() as root, tempfile.TemporaryDirectory() as elsewhere_tmp:
        state = _ledger()
        _record(state, _A, terminated=True)
        _map(state, _A, _S1)
        _check(sweep_ended_session_temp_folders(state, set(), root=root / "absent") == TempFoldersRemoval(), "(d) an absent root is nothing to do, not a failure")
        real = _real_shape(Path(elsewhere_tmp), "p", _S1)
        link = root / "link"
        link.symlink_to(elsewhere_tmp, target_is_directory=True)
        with _warnings_logged() as warnings:
            removal = sweep_ended_session_temp_folders(state, set(), root=link)
        _check(real.is_dir() and removal.removed == (), "(d) a symlinked root is not entered")
        _check(removal.failed == (str(link),) and len(warnings) == 1, "(d) it is one reported failure, and it is logged", f"got {removal} / {warnings}")


def case_start_check_sweeps_only_when_asked() -> None:
    """(e) check_session_records leaves the folders alone by default and sweeps them with sweep_session_files."""
    with _scratch() as root:
        state = _ledger()
        _record(state, _A, terminated=True)
        _record(state, _B)
        _map(state, _A, _S1)
        _map(state, _B, _S2)
        ended, live, unmapped = _real_shape(root, "p1", _S1), _real_shape(root, "p2", _S2), _real_shape(root, "p3", _S3)
        default = session_end.check_session_records(state, directed_by="fixture")
        _check(ended.is_dir() and live.is_dir() and unmapped.is_dir(), "(e) the default call removes nothing")
        _check("session_files" not in default, "(e) the default call reports no session_files")
        swept = session_end.check_session_records(state, directed_by="fixture", sweep_session_files=True)
        _check(not ended.exists() and not (root / "p1").exists(), "(e) the sweep removes the ended session's folder, and its emptied project")
        _check(live.is_dir() and unmapped.is_dir(), "(e) the sweep keeps the live session's folder and the unmapped one")
        counts = swept["session_files"].get("temp_folders")
        _check(counts == {"removed": 1, "unmapped": 1, "kept_live": 1, "failed": 0}, "(e) result['session_files']['temp_folders'] counts them", f"got {counts}")
        _check(swept["counts"]["unknown"] == 1, "(e) the host-gone half of the check still ran")


def case_terminal_events_remove_the_folders() -> None:
    """(f) Ending a session removes its folders in the same act, on every path that fires its terminal edges."""
    with _scratch() as root:
        state = _ledger()
        _record(state, _A, terminated=True)
        _record(state, _Z)
        _record(state, _W)
        _record(state, _B)
        for instance, session in ((_A, _S1), (_Z, _S2), (_W, _S3), (_B, _S4)):
            _map(state, instance, session)
        catch_up, dying, reported, bystander = (_real_shape(root, "p", session) for session in (_S1, _S2, _S3, _S4))
        repeat = terminate_session(state, agent_instance_id=_A, directed_by="fixture")
        _check(repeat["already_terminal"] is True and not catch_up.exists(), "(f) terminate_session on an already-terminal session removes its folders")
        _check(dying.is_dir(), "(f) a session that has not ended keeps its folders")
        first = terminate_session(state, agent_instance_id=_Z, directed_by="fixture")
        _check(first["already_terminal"] is False and not dying.exists(), "(f) terminate_session on a live session removes its folders")
        ended = session_end.end_reported_session(state, agent_instance_id=_W, reason="smoke", directed_by="fixture")
        _check(ended["ended"] is True and not reported.exists(), "(f) a session that reports its own end has its folders removed")
        _check(bystander.is_dir() and (root / "p").is_dir(), "(f) another live session's folders are untouched")


def case_a_fault_never_raises() -> None:
    """(g) A raising ledger or a folder that will not go is counted and logged, keeps the folder, and raises nothing."""
    with _scratch() as root:
        state = _ledger()
        _record(state, _A, terminated=True)
        _map(state, _A, _S1)
        folder = _real_shape(root, "p", _S1)
        with _warnings_logged() as warnings, mock.patch.object(state, "query_state", side_effect=RuntimeError("ledger unavailable")):
            ended = end_session_temp_folders(state, _A, root=root)
            swept = sweep_ended_session_temp_folders(state, set(), root=root)
        _check(ended.failed == (_A,) and ended.removed == (), "(g) end_session_temp_folders counts a raising ledger as one failure", f"got {ended}")
        _check(swept.failed == (f"p/{_S1}",) and swept.removed == (), "(g) the sweep counts it against the folder it was judging", f"got {swept}")
        _check(folder.is_dir(), "(g) the folder is kept")
        _check(sum("ledger unavailable" in message for message in warnings) == 2, "(g) each fault is logged", f"got {warnings}")
        with _warnings_logged() as busy_warnings, mock.patch.object(session_temp_folders.shutil, "rmtree", side_effect=OSError("busy")):
            stuck = end_session_temp_folders(state, _A, root=root)
        _check(stuck.failed == (f"p/{_S1}",) and stuck.removed == () and folder.is_dir() and (root / "p").is_dir(), "(g) a folder that cannot be removed is one failure, and its project stays", f"got {stuck}")
        _check(sum("busy" in message for message in busy_warnings) == 1, "(g) and it is logged", f"got {busy_warnings}")
        retry = end_session_temp_folders(state, _A, root=root)
        _check(retry.removed == (f"p/{_S1}",) and not folder.exists(), "(g) the next call removes what the failure left")


def main() -> int:
    print("agent_messaging — a Claude session's temp folders end with the session")
    print("=" * 72)
    cases: tuple[Any, ...] = (
        case_module_and_root,
        case_an_ended_instance_loses_its_folders,
        case_a_live_instance_keeps_the_folder,
        case_a_held_watcher_keeps_the_folder,
        case_the_sweep_touches_only_ended_mapped_session_folders,
        case_the_root_is_judged,
        case_start_check_sweeps_only_when_asked,
        case_terminal_events_remove_the_folders,
        case_a_fault_never_raises,
    )
    for case in cases:
        print(case.__name__)
        case()
    print("-" * 72)
    if _failed:
        print(f"{_passed} passed, {len(_failed)} FAILED")
        return 1
    print(f"{_passed} passed, 0 failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
