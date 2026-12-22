"""The lane workspace journal: apply or settle an engine grant E in this solet's allocation store D.

For each request R and grant E on supplier S, store D and connection generation J the journal
serializes apply and settle under a per-E grant lock (an ``flock`` in D, so it holds across
threads and processes). Apply records the logical workspace W, its intended and pre-existing
resources and every Git child before any effect, then fetches commit C from the approved HTTPS
source with this developer's own Git and verifies HEAD=C. Settlement fences later effects,
waits for the effect owner's report on every claim Q, and removes only what the starter
created and left unchanged. The receipt carries portable typed fields only; local paths, raw
Git output and credentials stay in the journal file on this host.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

from ananta.core.config.environment_config import EnvironmentConfig

from . import reach_registration
from .reach_registration import ReachWireError, reach_id

JOURNAL_VERSION: Final = "lane-workspace.v1"
CLAIM_STATES: Final = ("open", "retained", "reconciled")
_GRANT_FIELDS: Final = ("request_id", "grant_id", "transmission_id", "supplier_id", "store_id", "generation", "repository_id", "approved_https", "commit", "wire_pin")
_ROUTE_FIELDS: Final = ("request_id", "grant_id", "supplier_id", "store_id", "generation")
_IDENTIFIERS: Final = ("request_id", "grant_id", "transmission_id", "supplier_id", "store_id", "generation", "repository_id")
_GIT_TIMEOUT_SECONDS: Final = 300
_CLAIM_MOVES: Final = {"reserved": CLAIM_STATES, "open": ("retained", "reconciled"), "retained": ("reconciled",)}
# Variables that would point a child at another repository, index or trust setting.
_DROPPED_GIT_ENV: Final = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_SSL_NO_VERIFY")
_DROPPED_GIT_ENV_PREFIXES: Final = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")

logger = logging.getLogger(__name__)


class LaneWorkspaceError(ValueError):
    """A portable reason code; the rejected value stays local."""


def wire_pin() -> str:
    """The Git blob id of the reach.v1 wire module this journal was built with."""
    data = Path(reach_registration.__file__).read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _new_workspace_id() -> str:
    return f"w_{uuid4().hex}"


def _spawn(argv: list[str], cwd: Path) -> subprocess.Popen[bytes]:
    """Start one developer Git child in its own process group, confined to W and never prompting.

    Variables that would point Git at another repository, index or trust setting are dropped,
    and the workspaces root is a ceiling, so a W that lost its .git cannot reach an enclosing
    checkout. The developer's own credentials, CA bundle and config still apply.
    """
    env = {key: value for key, value in os.environ.items() if key not in _DROPPED_GIT_ENV and not key.startswith(_DROPPED_GIT_ENV_PREFIXES)}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CEILING_DIRECTORIES=str(cwd.parent))
    return subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)


def _wait(process: subprocess.Popen[bytes]) -> tuple[int, str]:
    """Wait for a child; on timeout kill its whole group, so no remote helper keeps writing W."""
    try:
        out, _ = process.communicate(timeout=_GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        # A group whose leader already exited cannot be signalled (EPERM on macOS); nothing is left to kill.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        out, _ = process.communicate()
    return process.returncode, out.decode(errors="replace").strip()


def _process_started(pid: int) -> str | None:
    """The start time ps reports for pid, or None when there is no such process."""
    probe = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"}, check=False, timeout=30)
    return probe.stdout.strip() or None if probe.returncode == 0 else None


def _write_durably(path: Path, text: str) -> None:
    """Replace path atomically and durably: fsync the file, then its directory."""
    staging = path.with_suffix(f".{uuid4().hex}.tmp")
    with staging.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        _sync(handle.fileno())
    os.replace(staging, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        _sync(directory)
    finally:
        os.close(directory)


def _step_failure(operation: str, code: int, out: str, url: str) -> str | None:
    """The portable reason a Git step failed, or None.

    git applies url.<base>.insteadOf before it looks up http.<url>.* settings, so a rewrite in
    the developer's config would move the fetch around the URL-scoped pins. ls-remote --get-url
    expands that rewrite without opening a connection; anything but the approved URL itself
    refuses the source before any request is made.
    """
    if code != 0:
        return f"{operation}_failed"
    return "unapproved_source" if operation == "resolve" and out != url else None


def _fetch_pins(url: str) -> list[str]:
    """-c pins for TLS verification on and redirects off, also scoped to the URL, since http.<url>.* outranks http.*."""
    pins: list[str] = []
    for scope in ("http", f"http.{url}"):
        pins += ["-c", f"{scope}.sslVerify=true", "-c", f"{scope}.followRedirects=false"]
    return pins


def _sync(fd: int) -> None:
    """fsync, and on macOS also F_FULLFSYNC, since its fsync leaves data in the drive cache."""
    os.fsync(fd)
    if sys.platform == "darwin":
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _identifier(value: object) -> str:
    try:
        return reach_id(value)
    except ReachWireError as exc:
        raise LaneWorkspaceError("invalid_identifier") from exc


def _hex(value: object, code: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise LaneWorkspaceError(code)
    return value


def _approved_https(value: object) -> str:
    """A credential-free HTTPS clone URL: no user, password, query or fragment."""
    try:
        return reach_registration.approved_https(value)
    except ReachWireError as exc:
        raise LaneWorkspaceError(str(exc)) from exc


def validate_grant(params: Mapping[str, object]) -> dict[str, str]:
    """Exactly the typed grant fields: no extra field, nested value, path or credential."""
    if set(params) != set(_GRANT_FIELDS):
        raise LaneWorkspaceError("unexpected_fields")
    grant = {name: _identifier(params[name]) for name in _IDENTIFIERS}
    grant["approved_https"] = _approved_https(params["approved_https"])
    grant["commit"] = _hex(params["commit"], "invalid_commit")
    grant["wire_pin"] = _hex(params["wire_pin"], "changed_pin")
    return grant


def validate_route(params: Mapping[str, object]) -> dict[str, str]:
    if set(params) != set(_ROUTE_FIELDS):
        raise LaneWorkspaceError("unexpected_fields")
    return {name: _identifier(params[name]) for name in _ROUTE_FIELDS}


class _Record:
    """One grant's journal entry; every change is written before the effect it announces."""

    def __init__(self, path: Path, data: dict[str, Any]) -> None:
        self.path = path
        self.data = data

    def save(self) -> None:
        """Write the entry atomically, so a crash leaves the previous or the next state, never a torn one."""
        self.data["updated_at"] = _now()
        _write_durably(self.path, json.dumps(self.data, sort_keys=True))

    @property
    def workspace(self) -> dict[str, Any] | None:
        resources: list[dict[str, Any]] = self.data["resources"]
        return resources[0] if resources else None

    def receipt(self) -> dict[str, Any]:
        """The portable receipt: typed fields only, no local path or child output."""
        portable = {name: self.data["grant"].get(name) for name in _GRANT_FIELDS if name != "wire_pin"}
        return {
            "journal_version": JOURNAL_VERSION,
            **portable,
            "workspace_id": self.data["workspace_id"],
            "state": self.data["state"],
            "reason": self.data["reason"],
            "claims": [{"claim_id": claim, "state": state} for claim, state in sorted(self.data["claims"].items())],
            "resources": [{"kind": item["kind"], "origin": item["origin"], "state": item["state"]} for item in self.data["resources"]],
        }


def _check_same_grant(record: _Record, grant: Mapping[str, str]) -> None:
    """A same-key retry must carry the recorded grant; only the connection generation may differ."""
    recorded = {key: value for key, value in record.data["grant"].items() if key != "generation"}
    if recorded != {key: value for key, value in grant.items() if key != "generation"}:
        raise LaneWorkspaceError("grant_conflict")
    if record.data["settled"]:
        raise LaneWorkspaceError("grant_settled")


def _check_binding(record: _Record, route: Mapping[str, str]) -> None:
    """Match the recorded owner before returning a tombstone or touching custody."""
    stored = record.data["grant"]
    for key, code in (
        ("supplier_id", "wrong_supplier"),
        ("store_id", "wrong_store"),
        ("request_id", "request_binding_conflict"),
        ("grant_id", "request_binding_conflict"),
    ):
        if stored[key] != route[key]:
            raise LaneWorkspaceError(code)


def _create_workspace(record: _Record, workspace: dict[str, Any]) -> bool:
    """Create the intended W; a non-empty directory already there is someone else's and is kept."""
    path = Path(workspace["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and any(path.iterdir()):
        workspace.update(origin="pre_existing", state="retained")
        record.data["state"], record.data["reason"] = "failed", "workspace_occupied"
        record.save()
        return False
    path.mkdir(exist_ok=True)
    workspace["state"] = "created"
    record.save()
    return True


def _release_reconciled_retention(record: _Record) -> None:
    """A W kept for a retained claim becomes removable once every claim reports reconciled."""
    workspace = record.workspace
    if record.data["reason"] == "claim_retained" and workspace is not None and "retained" not in record.data["claims"].values():
        workspace["state"], record.data["reason"] = "created", None


class LaneJournal:
    """The allocation store D of one supplier S. Grants for any other store are refused."""

    def __init__(self, store_root: Path, workspace_root: Path, *, supplier_id: str, store_id: str) -> None:
        self._root = store_root
        self._workspaces = workspace_root
        self._supplier = _identifier(supplier_id)
        self._store = _identifier(store_id)

    def apply(self, params: Mapping[str, object], generation: str) -> dict[str, Any]:
        """Apply grant E: one W at C, resumed by a same-key retry.

        The grant is validated and routed before anything is written, so a refusal has no
        effect. Under E's lock a first apply journals W and its intended resource, then creates
        W and runs the Git children; a retry with the same grant resumes the recorded W and
        skips children that already exited 0. A tombstone wins over a late apply. The result
        holds the portable receipt and, when applied, W's local path for this solet only.
        """
        grant = validate_grant(params)
        self._check_route(grant, generation)
        if grant["wire_pin"] != wire_pin():
            raise LaneWorkspaceError("changed_pin")
        with self._grant_lock(grant["grant_id"]):
            record = self._read(grant["grant_id"])
            if record is None:
                record = self._begin(grant)
            else:
                _check_binding(record, grant)
                if record.data["reason"] == "settled_before_apply":
                    return {"receipt": record.receipt(), "workspace_path": None}
                _check_same_grant(record, grant)
            if record.data["state"] == "journaled":
                self._materialize(record)
            workspace = record.workspace
            path = workspace["path"] if workspace is not None and record.data["state"] == "applied" else None
            return {"receipt": record.receipt(), "workspace_path": path}

    def settle(self, params: Mapping[str, object], generation: str) -> dict[str, Any]:
        """Settle E. Before apply this is a tombstone; after it, a fence and custody-checked cleanup.

        The fence (settled) is written first, so no reservation can follow it. Settlement then
        waits while a claim is reserved or open (state settling), keeps W while a claim is
        retained, and otherwise removes only W's unchanged creation. Every call is idempotent
        and resumes from the journal, including an interrupted removal.
        """
        route = validate_route(params)
        self._check_route(route, generation)
        with self._grant_lock(route["grant_id"]):
            record = self._read(route["grant_id"])
            if record is None:
                record = self._new_record(route, workspace_id=None, state="settled", reason="settled_before_apply")
                record.data["settled"] = True
                record.save()
                return record.receipt()
            _check_binding(record, route)
            if not record.data["settled"]:
                record.data["settled"] = True
                record.save()
            self._finalize(record)
            return record.receipt()

    def reserve(self, grant_id: str, claim_id: str) -> dict[str, Any]:
        """The guarded effect hand-off: reserve Q for E, refused once E is settled.

        Reservation and settlement take the same grant lock, so either Q is recorded before
        the fence and settlement waits for its report, or the fence came first and Q is refused
        with nothing launched.
        """
        with self._grant_lock(_identifier(grant_id)) as record_for:
            record = record_for()
            claim = _identifier(claim_id)
            if record.data["settled"]:
                raise LaneWorkspaceError("grant_settled")
            if record.data["state"] != "applied":
                raise LaneWorkspaceError("grant_not_applied")
            if claim not in record.data["claims"]:
                record.data["claims"][claim] = "reserved"
                record.save()
            return record.receipt()

    def report(self, grant_id: str, claim_id: str, state: str) -> dict[str, Any]:
        """The effect owner reports Q as open, retained or reconciled.

        Allowed moves: reserved to any of the three, open to retained or reconciled, retained
        to reconciled. Any other move is refused. A report after settlement is how custody
        returns: the next settle finishes once no claim is reserved, open or retained.
        """
        with self._grant_lock(_identifier(grant_id)) as record_for:
            record = record_for()
            claim = _identifier(claim_id)
            current = record.data["claims"].get(claim)
            if state not in CLAIM_STATES:
                raise LaneWorkspaceError("invalid_claim_state")
            if current is None:
                raise LaneWorkspaceError("claim_unknown")
            if state != current:
                if state not in _CLAIM_MOVES.get(current, ()):
                    raise LaneWorkspaceError("claim_state_conflict")
                record.data["claims"][claim] = state
                record.save()
            return record.receipt()

    def receipt(self, grant_id: str) -> dict[str, Any]:
        """Read one atomically published receipt without opening a mutation lock."""
        grant_id = _identifier(grant_id)
        if not self._has_store():
            raise LaneWorkspaceError("grant_unknown")
        return self._known(grant_id).receipt()

    def _check_route(self, fields: Mapping[str, str], generation: str) -> None:
        if fields["supplier_id"] != self._supplier:
            raise LaneWorkspaceError("wrong_supplier")
        if fields["store_id"] != self._store:
            raise LaneWorkspaceError("wrong_store")
        if fields["generation"] != generation:
            raise LaneWorkspaceError("stale_generation")

    @contextmanager
    def _grant_lock(self, grant_id: str) -> Generator[Callable[[], _Record]]:
        """Hold E's grant lock; yield a reader that refuses an unknown grant."""
        self._open_store()
        with (self._root / "locks" / f"{grant_id}.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield lambda: self._known(grant_id)
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _open_store(self) -> None:
        if self._has_store():
            return
        for name in ("grants", "locks", "trash"):
            (self._root / name).mkdir(parents=True, exist_ok=True)
        _write_durably(self._root / "store.json", json.dumps({"supplier_id": self._supplier, "store_id": self._store}))

    def _has_store(self) -> bool:
        try:
            marker = (self._root / "store.json").read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        if json.loads(marker) != {"supplier_id": self._supplier, "store_id": self._store}:
            raise LaneWorkspaceError("wrong_store")
        return True

    def _read(self, grant_id: str) -> _Record | None:
        path = self._root / "grants" / f"{grant_id}.json"
        try:
            contents = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return _Record(path, json.loads(contents))

    def _known(self, grant_id: str) -> _Record:
        record = self._read(grant_id)
        if record is None:
            raise LaneWorkspaceError("grant_unknown")
        return record

    def _new_record(self, grant: Mapping[str, str], *, workspace_id: str | None, state: str, reason: str | None) -> _Record:
        data: dict[str, Any] = {
            "journal_version": JOURNAL_VERSION,
            "grant": dict(grant),
            "workspace_id": workspace_id,
            "operation_id": uuid4().hex,
            "state": state,
            "reason": reason,
            "settled": False,
            "claims": {},
            "resources": [],
            "children": [],
            "created_at": _now(),
        }
        return _Record(self._root / "grants" / f"{grant['grant_id']}.json", data)

    def _begin(self, grant: dict[str, str]) -> _Record:
        workspace_id = _new_workspace_id()
        record = self._new_record(grant, workspace_id=workspace_id, state="journaled", reason=None)
        path = self._workspaces / workspace_id
        origin = "pre_existing" if path.exists() else "created"
        record.data["resources"] = [{"kind": "workspace", "path": str(path), "origin": origin, "state": "intended" if origin == "created" else "retained"}]
        if origin == "pre_existing":
            record.data["state"], record.data["reason"] = "failed", "workspace_occupied"
        record.save()
        return record

    def _materialize(self, record: _Record) -> None:
        """Create W if still intended, then run the Git children that have not yet succeeded."""
        workspace = record.workspace
        if workspace is None:
            raise LaneWorkspaceError("journal_incomplete")
        if self._child_running(record):
            record.data["reason"] = "child_running"
            record.save()
            return
        if workspace["state"] == "intended" and not _create_workspace(record, workspace):
            return
        self._fetch(record, Path(workspace["path"]))

    def _fetch(self, record: _Record, path: Path) -> None:
        """Fetch C from the approved source and verify HEAD=C and origin; each child is journaled first."""
        grant = record.data["grant"]
        steps: list[tuple[str, list[str]]] = [
            ("init", ["git", "init", "-q"]),
            ("resolve", ["git", "ls-remote", "--get-url", grant["approved_https"]]),
            ("fetch", ["git", *_fetch_pins(grant["approved_https"]), "fetch", "-q", "--no-tags", "--depth=1", grant["approved_https"], grant["commit"]]),
            ("checkout", ["git", "checkout", "-q", "--detach", grant["commit"]]),
            ("remote", ["git", "config", "remote.origin.url", grant["approved_https"]]),
        ]
        # The source check runs on every attempt: the developer's config may have changed since.
        done = {child["operation"] for child in record.data["children"] if child["state"] == "exited" and child["exit"] == 0} - {"resolve"}
        for operation, argv in steps:
            if operation in done:
                continue
            failure = _step_failure(operation, *self._run_child(record, path, operation, argv), grant["approved_https"])
            if failure is not None:
                record.data["state"], record.data["reason"] = "failed", failure
                record.save()
                return
        head = self._run_child(record, path, "verify", ["git", "rev-parse", "HEAD"])[1]
        origin = self._run_child(record, path, "verify_origin", ["git", "remote", "get-url", "origin"])[1]
        verified = head == grant["commit"] and origin == grant["approved_https"]
        record.data["state"], record.data["reason"] = ("applied", None) if verified else ("failed", "verify_failed")
        record.save()

    def _run_child(self, record: _Record, cwd: Path, operation: str, argv: list[str]) -> tuple[int, str]:
        child: dict[str, Any] = {"child_id": uuid4().hex, "operation": operation, "state": "intended", "pid": None, "exit": None}
        record.data["children"].append(child)
        record.save()
        process = _spawn(argv, cwd)
        child.update(state="started", pid=process.pid, started=_process_started(process.pid))
        record.save()
        code, out = _wait(process)
        child.update(state="exited", exit=code)
        record.save()
        return code, out

    def _child_running(self, record: _Record) -> bool:
        """A started child is running only while its pid still has the start time recorded for it.

        A pid alone proves nothing after a reboot or pid reuse, so the child's start time is
        recorded when it is spawned and compared here. A child with no recorded start time, or
        whose pid now names another process or none, is marked lost and its step runs again.
        """
        for child in record.data["children"]:
            if child["state"] != "started":
                continue
            started = child.get("started")
            if started is not None and _process_started(child["pid"]) == started:
                return True
            child["state"] = "lost"
            record.save()
        return False

    def _finalize(self, record: _Record) -> None:
        """After the fence: wait on open claims, keep retained ones, then clean up."""
        if record.data["state"] == "settled":
            _release_reconciled_retention(record)
            self._cleanup(record)
            return
        if record.data["state"] == "journaled" and not self._close_interrupted(record):
            return
        claims = record.data["claims"].values()
        if any(state in ("reserved", "open") for state in claims):
            record.data["reason"] = "claim_unreconciled"
            if record.data["state"] == "applied":
                record.data["state"] = "settling"
            record.save()
            return
        outcome = record.data["reason"] if record.data["state"] == "failed" else None
        record.data["state"], record.data["reason"] = "settled", "claim_retained" if "retained" in claims else outcome
        record.save()
        self._cleanup(record)

    def _close_interrupted(self, record: _Record) -> bool:
        """Close an apply that never finished, unless its Git child is still running."""
        if self._child_running(record):
            record.data["reason"] = "child_running"
            record.save()
            return False
        record.data["state"], record.data["reason"] = "failed", "fetch_interrupted"
        return True

    def _cleanup(self, record: _Record) -> None:
        """Remove only the starter's unchanged creation; resume an interrupted removal.

        Removal is recorded as an intent with its trash path, then W is checked again and
        renamed into the store's trash, then the trash is deleted. A resume repeats the check
        while W is still in place, so a change made in between keeps W; once W is in the trash
        only the trash is deleted.
        """
        workspace = record.workspace
        if workspace is None or workspace["state"] in ("removed", "retained"):
            return
        path = Path(workspace["path"])
        if workspace["state"] in ("intended", "created") and not self._mark_removing(record, workspace):
            return
        trash = Path(workspace["trash"])
        if path.exists() and not trash.exists():
            # Checked again right before the rename, also on a resume: W may have changed since.
            if not self._unchanged(record, path):
                workspace["state"] = "retained"
                record.data["reason"] = record.data["reason"] or "changed_contents"
                record.save()
                return
            path.rename(trash)
        if trash.exists():
            shutil.rmtree(trash)
        workspace["state"] = "removed"
        record.save()

    def _mark_removing(self, record: _Record, workspace: dict[str, Any]) -> bool:
        """Record the removal intent, or retain W while a claim holds it."""
        retain = record.data["reason"] == "claim_retained"
        if retain:
            workspace["state"] = "retained"
        else:
            workspace.update(state="removing", trash=str(self._root / "trash" / f"{record.data['operation_id']}-{record.data['workspace_id']}"))
        record.save()
        return not retain

    def _unchanged(self, record: _Record, path: Path) -> bool:
        """W holds only what the starter made, so removing it loses nothing of anyone else's.

        An empty W is the starter's. Otherwise Git must answer every read: a clean status
        (ignored and untracked files count as edits), no ref at all (the journal fetches C by id
        and creates none, so any branch, tag or stash is someone's work), one worktree (a linked
        worktree's metadata lives in W/.git), and either an unborn HEAD with nothing but .git, or
        HEAD at C with no other commit in HEAD's reflog. A read that fails counts as a change.
        """
        if record.data["reason"] == "workspace_occupied":
            return False
        entries = {entry.name for entry in path.iterdir()}
        if not entries:
            return True
        if not _no_foreign_state(path):
            return False
        head = _git_read(path, "rev-parse", "-q", "--verify", "HEAD")
        if head is None:
            return entries <= {".git"}
        reflog = _git_read(path, "reflog", "show", "--format=%H", "HEAD")
        return head == record.data["grant"]["commit"] and reflog is not None and set(reflog.split()) <= {head}


def _no_foreign_state(path: Path) -> bool:
    """Clean status, no ref and a single worktree, each read successfully."""
    status = _git_read(path, "status", "--porcelain", "--untracked-files=all", "--ignored")
    refs = _git_read(path, "for-each-ref", "--format=%(refname)")
    worktrees = _git_read(path, "worktree", "list", "--porcelain")
    if status is None or refs is None or worktrees is None:
        return False
    return not status and not refs and sum(line.startswith("worktree ") for line in worktrees.splitlines()) == 1


def _git_read(path: Path, *args: str) -> str | None:
    """Read-only Git query in W; a failure or timeout reads as unknown."""
    code, out = _wait(_spawn(["git", *args], path))
    return out if code == 0 else None


def _envelope(*, data: Mapping[str, object] | None = None, code: str | None = None) -> dict[str, Any]:
    error = None if code is None else {"type": "engine_client_error", "code": code, "message": "The lane workspace journal refused the call.", "details": {}, "severity": "error", "timestamp": _now()}
    return {"action_status": "completed" if code is None else "failed", "data": dict(data or {}), "actions": [], "error": error, "timestamp": _now()}


def _journal(address: Mapping[str, object]) -> LaneJournal:
    supplier, store = address.get("supplier_id"), address.get("store_id")
    home = EnvironmentConfig.app_home()
    if not isinstance(supplier, str) or not isinstance(store, str) or home is None:
        raise LaneWorkspaceError("registration_pending")
    base = Path(home) / "data" / "plugin_data" / "engine_client_plugin"
    return LaneJournal(base / "lane_store" / _identifier(store), base / "lane_workspaces", supplier_id=supplier, store_id=store)


_LOCAL_FIELDS: Final = {"reserve_lane_effect": ("grant_id", "claim_id"), "report_lane_effect": ("grant_id", "claim_id", "state"), "read_lane_receipt": ("grant_id",)}


def _call(name: str, params: dict[str, Any], address: Mapping[str, object]) -> dict[str, object]:
    """Engine calls (apply, settle) need the current generation J; the effect owner's calls do not."""
    journal = _journal(address)
    if name in _LOCAL_FIELDS:
        if set(params) != set(_LOCAL_FIELDS[name]):
            raise LaneWorkspaceError("unexpected_fields")
        local = {"reserve_lane_effect": journal.reserve, "report_lane_effect": journal.report, "read_lane_receipt": journal.receipt}[name]
        return {"receipt": local(*(params[field] for field in _LOCAL_FIELDS[name]))}
    generation = address.get("generation")
    if not isinstance(generation, str):
        raise LaneWorkspaceError("registration_pending")
    if name == "apply_lane_grant":
        return journal.apply(params, generation)
    return {"receipt": journal.settle(params, generation)}


def lane_process(name: str, params: Mapping[str, Any], address: Mapping[str, object]) -> dict[str, Any]:
    """Run one of the five journal processes against this solet's registered store.

    A refusal returns its portable code. Any other failure is logged on this host and returns
    journal_unavailable, because its text can carry local paths and Git command lines.
    """
    raw = params.get("parameters", params)
    if not isinstance(raw, dict):
        return _envelope(code="unexpected_fields")
    try:
        return _envelope(data=_call(name, raw, address))
    except LaneWorkspaceError as exc:
        return _envelope(code=str(exc))
    except Exception:
        # A raw error names host paths and Git command lines; it stays in this host's log.
        logger.exception("lane workspace journal %s failed", name)
        return _envelope(code="journal_unavailable")
