#!/usr/bin/env python3
"""T1: the lane workspace journal against a real HTTPS Git source on 127.0.0.1.

One host, no installed release: a temporary bare repository with one commit C is served
by ``git http-backend`` over HTTPS with a throwaway CA passed in GIT_SSL_CAINFO, the
allocation store D is a temporary directory, and grants E carry reach.v1 identifiers.
No PostgreSQL is needed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import ssl
import stat
import subprocess
import sys
import threading
import time
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, ClassVar, cast
from unittest.mock import patch
from uuid import uuid4

from engine_client_plugin import lane_workspace, reach_registration
from engine_client_plugin.lane_workspace import LaneJournal, LaneWorkspaceError
from engine_client_plugin.plugin import EngineClientPlugin


class Interrupted(BaseException):
    """Stands in for the death of the process mid-operation: nothing catches it."""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class _GitBackend(BaseHTTPRequestHandler):
    """CGI bridge to git http-backend; the project root is set on the server."""

    def do_GET(self) -> None:
        self._cgi()

    def do_POST(self) -> None:
        self._cgi()

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def _cgi(self) -> None:
        server = cast(_GitServer, self.server)
        path, _, query = self.path.partition("?")
        if path.startswith("/moved.git/"):
            # A repository that moved: the fetch must not follow this to another URL.
            self.send_response(301)
            self.send_header("Location", f"https://127.0.0.1:{server.server_address[1]}/source.git/{path.removeprefix('/moved.git/')}?{query}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        env = {
            "PATH": os.environ["PATH"],
            "GIT_PROJECT_ROOT": str(server.project_root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_ADDR": "127.0.0.1",
        }
        for header, name in (("Git-Protocol", "GIT_PROTOCOL"), ("Content-Encoding", "HTTP_CONTENT_ENCODING")):
            if self.headers.get(header):
                env[name] = self.headers[header]
        output = subprocess.run([server.backend], input=body, env=env, capture_output=True, check=False).stdout
        if not re.search(rb"\r?\n\r?\n", output):
            # A refused want ends the backend without a CGI header block.
            output = b"Status: 500 Internal Server Error\r\n\r\n"
        head, payload = re.split(rb"\r?\n\r?\n", output, maxsplit=1)
        status, headers = 200, []
        for line in head.decode().splitlines():
            key, _, value = line.partition(":")
            if key.lower() == "status":
                status = int(value.split()[0])
            else:
                headers.append((key, value.strip()))
        server.requests += 1
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class _GitServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, project_root: Path, backend: str) -> None:
        super().__init__(("127.0.0.1", 0), _GitBackend)
        self.project_root = project_root
        self.backend = backend
        self.requests = 0


class _JournalCase(unittest.TestCase):
    """Fixture: commit C served over HTTPS on 127.0.0.1, a fresh store D and workspace root per test."""

    root: ClassVar[Path]
    url: ClassVar[str]
    commit: ClassVar[str]
    server: ClassVar[_GitServer]

    @classmethod
    def setUpClass(cls) -> None:
        cls.root = Path(cls.enterClassContext(TemporaryDirectory()))
        cert, key, config = cls.root / "ca.crt", cls.root / "ca.key", cls.root / "tls.cnf"
        config.write_text("[req]\ndistinguished_name=dn\nx509_extensions=server\n[dn]\n[server]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n", encoding="utf-8")
        subprocess.run(
            ["openssl", "req", "-config", str(config), "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=lane-journal-smoke", "-keyout", str(key), "-out", str(cert)],
            check=True,
            capture_output=True,
        )
        gitconfig = cls.root / "gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        cls.enterClassContext(patch.dict(os.environ, {"GIT_SSL_CAINFO": str(cert), "GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_CONFIG_NOSYSTEM": "1"}))
        work = cls.root / "work"
        work.mkdir()
        _git(work, "init", "-q", "-b", "main")
        (work / "README.md").write_text("lane journal fixture\n", encoding="utf-8")
        _git(work, "add", "README.md")
        _git(work, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-q", "-m", "C")
        cls.commit = _git(work, "rev-parse", "HEAD")
        projects = cls.root / "projects"
        projects.mkdir()
        _git(cls.root, "clone", "-q", "--bare", str(work), str(projects / "source.git"))
        cls.server = _GitServer(projects, str(Path(_git(cls.root, "--exec-path")) / "git-http-backend"))
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        cls.server.socket = tls.wrap_socket(cls.server.socket, server_side=True)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)
        cls.url = f"https://127.0.0.1:{cls.server.server_address[1]}/source.git"

    def setUp(self) -> None:
        self.case = case = Path(self.enterContext(TemporaryDirectory()))
        self.store_root, self.workspaces = case / "D", case / "workspaces"
        self.generation = uuid4().hex
        self.journal = LaneJournal(self.store_root, self.workspaces, supplier_id="S1", store_id="D1")
        self.spawned: list[list[str]] = []
        self.real_spawn = real_spawn = lane_workspace._spawn

        def counting_spawn(argv: list[str], cwd: Path) -> subprocess.Popen[bytes]:
            self.spawned.append(argv)
            return real_spawn(argv, cwd)

        self.enterContext(patch.object(lane_workspace, "_spawn", side_effect=counting_spawn))

    def _grant(self, **changes: object) -> dict[str, Any]:
        """A grant E whose identifiers are reach.v1 identifiers (reach_registration.reach_id)."""
        fields: dict[str, Any] = {
            "request_id": f"R{uuid4().hex[:12]}",
            "grant_id": f"E{uuid4().hex[:12]}",
            "transmission_id": f"T{uuid4().hex[:12]}",
            "supplier_id": "S1",
            "store_id": "D1",
            "generation": self.generation,
            "repository_id": "rep_lane_fixture",
            "approved_https": self.url,
            "commit": self.commit,
            "wire_pin": lane_workspace.wire_pin(),
        }
        for name in ("request_id", "grant_id", "transmission_id", "supplier_id", "store_id", "generation", "repository_id"):
            reach_registration.reach_id(fields[name])
        fields.update(changes)
        return fields

    def _route(self, grant: dict[str, Any]) -> dict[str, Any]:
        return {name: grant[name] for name in ("request_id", "grant_id", "supplier_id", "store_id", "generation")}

    def _workspace_dirs(self) -> list[Path]:
        return sorted(self.workspaces.iterdir()) if self.workspaces.exists() else []

    def _residue(self) -> list[Path]:
        """Every file the journal left anywhere: store and workspaces."""
        return [path for base in (self.store_root, self.workspaces) if base.exists() for path in base.rglob("*")]

    def _assert_refused(self, code: str, call: Callable[[], object], leaked: str | None = None) -> None:
        before, spawned = self._residue(), len(self.spawned)
        with self.assertRaises(LaneWorkspaceError) as caught:
            call()
        self.assertEqual(str(caught.exception), code)
        if leaked is not None:
            self.assertNotIn(leaked, repr(caught.exception))
        self.assertEqual(self._residue(), before)
        self.assertEqual(len(self.spawned), spawned)

    def _interrupt_on(self, operation: str) -> Callable[[list[str], Path], subprocess.Popen[bytes]]:
        real_spawn = self.real_spawn

        def spawn(argv: list[str], cwd: Path) -> subprocess.Popen[bytes]:
            self.spawned.append(argv)
            if operation in argv:
                raise Interrupted
            return real_spawn(argv, cwd)

        return spawn

    def _settled_after_user_git(self, *commands: tuple[str, ...]) -> dict[str, Any]:
        """Apply, run the user's Git commands in W, then settle with no open claim."""
        grant = self._grant()
        path = Path(self.journal.apply(grant, self.generation)["workspace_path"])
        for command in commands:
            _git(path, "-c", "user.name=someone", "-c", "user.email=someone@example.invalid", *command)
        return self.journal.settle(self._route(grant), self.generation)

    def _journal_entry(self, grant_id: str) -> Path:
        return self.store_root / "grants" / f"{grant_id}.json"


class GrantOrderSmoke(_JournalCase):
    """One W at C under concurrency; settle-first and apply-first orders; the guarded hand-off."""

    def test_status_reads_an_atomic_receipt_without_creating_store_or_lock(self) -> None:
        grant = self._grant()
        grant_id = grant["grant_id"]
        self._assert_refused("grant_unknown", lambda: self.journal.receipt(grant_id))
        self.assertFalse(self.store_root.exists())
        old = self.journal.apply(grant, self.generation)["receipt"]
        entry = self._journal_entry(grant_id)
        names, written = self._residue(), entry.stat().st_mtime_ns
        self._assert_refused("grant_unknown", lambda: self.journal.receipt("Eunknown"))
        self.assertEqual(self.journal.receipt(grant_id), old)
        self.assertEqual((self._residue(), entry.stat().st_mtime_ns), (names, written))

        # Keep the writer under the actual per-grant lock, paused at atomic publish.
        replacing = threading.Event()
        reader_done = threading.Event()
        durable = lane_workspace._write_durably

        def replace(path: Path, content: str) -> None:
            replacing.set()
            if not reader_done.wait(5):
                raise AssertionError("status waited for the writer's grant lock")
            durable(path, content)

        with patch.object(lane_workspace, "_write_durably", side_effect=replace), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.journal.reserve, grant_id, "Q1")
            try:
                self.assertTrue(replacing.wait(5))
                self.assertEqual(self.journal.receipt(grant_id), old)
            finally:
                reader_done.set()
            new = pending.result(timeout=5)
        self.assertEqual(self.journal.receipt(grant_id), new)
        self.assertEqual(new["claims"], [{"claim_id": "Q1", "state": "reserved"}])
        self.assertEqual(self._residue(), names)

        entry.write_bytes(b"{")
        address = {**self._route(grant), "state": "registered"}
        with patch.object(lane_workspace, "_journal", return_value=self.journal), self.assertLogs(lane_workspace.logger, "ERROR"):
            corrupt = lane_workspace.lane_process("read_lane_receipt", {"grant_id": grant_id}, address)
        self.assertEqual(corrupt["error"]["code"], "journal_unavailable")
        self.assertEqual(entry.read_bytes(), b"{")

    def test_grant_conflict_preserves_original_transmission_and_tombstone_owner(self) -> None:
        grant = self._grant()
        route = self._route(grant)
        grant_id = grant["grant_id"]
        reconnect = uuid4().hex
        foreign = {**route, "request_id": "Rforeign", "generation": reconnect}
        entry = self._journal_entry(grant_id)
        tombstone = self.journal.settle(route, self.generation)
        original = entry.read_bytes()

        with ThreadPoolExecutor(2) as pool:
            rightful = pool.submit(self.journal.settle, {**route, "generation": reconnect}, reconnect)
            losing = pool.submit(self.journal.apply, {**grant, **foreign}, reconnect)
            self.assertEqual(rightful.result(timeout=10), tombstone)
            with self.assertRaisesRegex(LaneWorkspaceError, "^request_binding_conflict$"):
                losing.result(timeout=10)
        self._assert_refused("request_binding_conflict", lambda: self.journal.settle(foreign, reconnect))
        self.assertEqual(self.journal.receipt(grant_id), tombstone)
        self.assertEqual(entry.read_bytes(), original)
        self.assertEqual(self.spawned, [])
        self.assertEqual(self._workspace_dirs(), [])
        replay = self.journal.apply({**grant, "generation": reconnect}, reconnect)
        self.assertEqual(replay, {"receipt": tombstone, "workspace_path": None})

        grant = self._grant()
        route = self._route(grant)
        grant_id = grant["grant_id"]
        applied = self.journal.apply(grant, self.generation)
        entry = self._journal_entry(grant_id)
        original = entry.read_bytes()
        socket_retry = {**grant, "generation": reconnect}
        self._assert_refused("stale_generation", lambda: self.journal.settle(route, reconnect))
        self._assert_refused("wrong_store", lambda: self.journal.settle({**route, "store_id": "Dforeign"}, self.generation))
        self._assert_refused("grant_conflict", lambda: self.journal.apply({**socket_retry, "transmission_id": "Tnew"}, reconnect))
        self.assertEqual(self.journal.apply(socket_retry, reconnect), applied)
        self._assert_refused("request_binding_conflict", lambda: self.journal.settle({**route, "request_id": "Rforeign"}, self.generation))
        self.assertEqual(entry.read_bytes(), original)
        settled = self.journal.settle({**route, "generation": reconnect}, reconnect)
        self.assertEqual((settled["transmission_id"], settled["generation"], settled["state"]), (grant["transmission_id"], self.generation, "settled"))
        self.assertEqual(self.journal.receipt(grant_id), settled)
        self.assertEqual(self._workspace_dirs(), [])

    def test_concurrent_duplicates_give_one_workspace_at_the_commit(self) -> None:
        grant = self._grant()
        minted: list[str] = []
        real_mint = lane_workspace._new_workspace_id

        def slow_mint() -> str:
            # Widen the window between reading and writing the journal, so a missing
            # grant lock lets every duplicate mint its own workspace.
            time.sleep(0.3)
            minted.append(real_mint())
            return minted[-1]

        with patch.object(lane_workspace, "_new_workspace_id", side_effect=slow_mint), ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.journal.apply(grant, self.generation), range(4)))
        workspace_ids = {result["receipt"]["workspace_id"] for result in results}
        self.assertEqual(len(workspace_ids), 1, f"one E gave {len(workspace_ids)} workspaces")
        self.assertEqual(len(minted), 1)
        self.assertEqual({result["receipt"]["state"] for result in results}, {"applied"})
        (path,) = self._workspace_dirs()
        self.assertEqual(Path(results[0]["workspace_path"]), path)
        self.assertEqual(_git(path, "rev-parse", "HEAD"), self.commit)
        self.assertEqual(_git(path, "remote", "get-url", "origin"), self.url)
        self.assertEqual(sum("fetch" in argv for argv in self.spawned), 1)
        spawned = len(self.spawned)
        retry = self.journal.apply(grant, self.generation)
        self.assertEqual(retry["receipt"]["workspace_id"], workspace_ids.pop())
        self.assertEqual(len(self.spawned), spawned, "a same-key retry of an applied grant ran Git again")

    def test_settle_first_records_a_tombstone_and_the_late_apply_has_no_effect(self) -> None:
        grant = self._grant()
        tombstone = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual((tombstone["state"], tombstone["reason"]), ("settled", "settled_before_apply"))
        late = self.journal.apply(grant, self.generation)
        self.assertEqual(late["receipt"]["state"], "settled")
        self.assertIsNone(late["workspace_path"])
        self.assertEqual(self.spawned, [])
        self.assertEqual(self._workspace_dirs(), [])
        self._assert_refused("grant_settled", lambda: self.journal.reserve(grant["grant_id"], "Q1"))

    def test_apply_first_fences_admissions_and_settles_when_custody_permits(self) -> None:
        grant = self._grant()
        self.journal.apply(grant, self.generation)
        self.assertEqual(self.journal.reserve(grant["grant_id"], "Q1")["claims"], [{"claim_id": "Q1", "state": "reserved"}])
        pending = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual((pending["state"], pending["reason"]), ("settling", "claim_unreconciled"))
        self.assertEqual(len(self._workspace_dirs()), 1, "an unreconciled claim must hold W")
        self._assert_refused("grant_settled", lambda: self.journal.reserve(grant["grant_id"], "Q2"))
        self._assert_refused("grant_settled", lambda: self.journal.apply(self._grant(grant_id=grant["grant_id"], request_id=grant["request_id"], transmission_id=grant["transmission_id"]), self.generation))
        self.journal.report(grant["grant_id"], "Q1", "open")
        self.assertEqual(self.journal.settle(self._route(grant), self.generation)["state"], "settling")
        self.journal.report(grant["grant_id"], "Q1", "reconciled")
        settled = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual((settled["state"], settled["reason"]), ("settled", None))
        self.assertEqual(self._workspace_dirs(), [])
        receipt = self.journal.receipt(grant["grant_id"])
        portable = {"journal_version", "supplier_id", "store_id", "generation", "request_id", "transmission_id", "grant_id", "repository_id", "approved_https", "commit", "workspace_id"}
        self.assertLessEqual(portable, set(receipt))
        self.assertEqual(receipt["commit"], self.commit)
        self.assertEqual(receipt["resources"], [{"kind": "workspace", "origin": "created", "state": "removed"}])
        self.assertNotIn(str(self.workspaces), repr(receipt))
        self.assertNotIn(str(self.store_root), repr(receipt))

    def test_a_retained_claim_holds_the_workspace_through_settlement(self) -> None:
        grant = self._grant()
        self.journal.apply(grant, self.generation)
        self.journal.reserve(grant["grant_id"], "Q1")
        self.journal.report(grant["grant_id"], "Q1", "retained")
        settled = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual((settled["state"], settled["reason"]), ("settled", "claim_retained"))
        self.assertEqual(settled["resources"], [{"kind": "workspace", "origin": "created", "state": "retained"}])
        self.assertEqual(len(self._workspace_dirs()), 1)

    def test_guarded_handoff_raced_against_settlement_never_removes_a_claimed_workspace(self) -> None:
        orders: set[str] = set()
        for _ in range(6):
            grant = self._grant()
            self.journal.apply(grant, self.generation)
            outcome = self._race_reserve_and_settle(grant)
            receipt = self.journal.receipt(grant["grant_id"])
            if outcome[0] == "reserved":
                self.assertEqual(outcome[1], "settling")
                self.assertEqual(receipt["resources"][0]["state"], "created")
                orders.add("reserve-first")
            else:
                self.assertEqual(outcome, ("grant_settled", "settled"))
                self.assertEqual(receipt["claims"], [])
                self.assertEqual(receipt["resources"][0]["state"], "removed")
                orders.add("settle-first")
        self.assertTrue(orders)

    def _race_reserve_and_settle(self, grant: dict[str, Any]) -> tuple[str, str]:
        start = threading.Barrier(2)

        def reserve() -> str:
            start.wait()
            try:
                self.journal.reserve(grant["grant_id"], "Q1")
            except LaneWorkspaceError as exc:
                return str(exc)
            return "reserved"

        def settle() -> str:
            start.wait()
            return str(self.journal.settle(self._route(grant), self.generation)["state"])

        with ThreadPoolExecutor(2) as pool:
            reserved, settled = pool.submit(reserve), pool.submit(settle)
            return reserved.result(), settled.result()


class CustodySmoke(_JournalCase):
    """Interrupted fetch and cleanup, failed fetch, changed and pre-existing resources."""

    def test_an_interrupted_fetch_resumes_the_recorded_workspace(self) -> None:
        grant = self._grant()
        with patch.object(lane_workspace, "_spawn", side_effect=self._interrupt_on("fetch")), self.assertRaises(Interrupted):
            self.journal.apply(grant, self.generation)
        (path,) = self._workspace_dirs()
        resumed = self.journal.apply(grant, self.generation)
        self.assertEqual(Path(resumed["workspace_path"]), path)
        self.assertEqual(resumed["receipt"]["state"], "applied")
        self.assertEqual(_git(path, "rev-parse", "HEAD"), self.commit)

    def test_an_interrupted_fetch_preserves_changed_contents_at_settlement(self) -> None:
        grant = self._grant()
        with patch.object(lane_workspace, "_spawn", side_effect=self._interrupt_on("fetch")), self.assertRaises(Interrupted):
            self.journal.apply(grant, self.generation)
        (path,) = self._workspace_dirs()
        (path / "notes.txt").write_text("someone else's work\n", encoding="utf-8")
        settled = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual((settled["state"], settled["reason"]), ("settled", "fetch_interrupted"))
        self.assertEqual(settled["resources"], [{"kind": "workspace", "origin": "created", "state": "retained"}])
        self.assertEqual((path / "notes.txt").read_text(encoding="utf-8"), "someone else's work\n")

    def test_a_failed_fetch_records_failure_and_settlement_removes_only_the_starters_creation(self) -> None:
        grant = self._grant(commit="0" * 40)
        failed = self.journal.apply(grant, self.generation)
        self.assertEqual((failed["receipt"]["state"], failed["receipt"]["reason"]), ("failed", "fetch_failed"))
        replay = self.journal.apply(grant, self.generation)
        self.assertEqual(replay["receipt"], failed["receipt"])
        self.assertEqual(sum("fetch" in argv for argv in self.spawned), 1, "a stored failure replays; it does not fetch again")
        settled = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual((settled["state"], settled["reason"]), ("settled", "fetch_failed"))
        self.assertEqual(self._workspace_dirs(), [])

    def test_an_interrupted_cleanup_resumes_from_its_recorded_intent(self) -> None:
        grant = self._grant()
        self.journal.apply(grant, self.generation)
        with patch.object(lane_workspace.shutil, "rmtree", side_effect=Interrupted), self.assertRaises(Interrupted):
            self.journal.settle(self._route(grant), self.generation)
        self.assertEqual(self._workspace_dirs(), [])
        self.assertEqual(self.journal.receipt(grant["grant_id"])["resources"][0]["state"], "removing")
        settled = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual(settled["resources"], [{"kind": "workspace", "origin": "created", "state": "removed"}])
        self.assertEqual(list((self.store_root / "trash").iterdir()), [])

    def test_changed_contents_after_apply_are_retained_at_settlement(self) -> None:
        grant = self._grant()
        path = Path(self.journal.apply(grant, self.generation)["workspace_path"])
        (path / "README.md").write_text("edited\n", encoding="utf-8")
        settled = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual((settled["state"], settled["reason"]), ("settled", "changed_contents"))
        self.assertEqual((path / "README.md").read_text(encoding="utf-8"), "edited\n")

    def test_a_pre_existing_workspace_is_preserved_with_zero_git_effects(self) -> None:
        grant = self._grant()
        occupied = self.workspaces / "w_occupied"
        occupied.mkdir(parents=True)
        (occupied / "work.txt").write_text("pre-existing\n", encoding="utf-8")
        with patch.object(lane_workspace, "_new_workspace_id", return_value="w_occupied"):
            refused = self.journal.apply(grant, self.generation)
        self.assertEqual((refused["receipt"]["state"], refused["receipt"]["reason"]), ("failed", "workspace_occupied"))
        self.assertEqual(self.spawned, [])
        settled = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual(settled["resources"], [{"kind": "workspace", "origin": "pre_existing", "state": "retained"}])
        self.assertEqual((occupied / "work.txt").read_text(encoding="utf-8"), "pre-existing\n")


class UserWorkCustodySmoke(_JournalCase):
    """Work kept only in refs, a change between check and removal, and custody returned later."""

    def test_a_stash_in_the_workspace_is_retained_at_settlement(self) -> None:
        grant = self._grant()
        path = Path(self.journal.apply(grant, self.generation)["workspace_path"])
        (path / "README.md").write_text("stashed edit\n", encoding="utf-8")
        _git(path, "-c", "user.name=someone", "-c", "user.email=someone@example.invalid", "stash", "-q")
        settled = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual((settled["reason"], settled["resources"][0]["state"]), ("changed_contents", "retained"))
        self.assertTrue(_git(path, "stash", "list"))

    def test_a_commit_on_another_branch_is_retained_at_settlement(self) -> None:
        settled = self._settled_after_user_git(("checkout", "-q", "-b", "work"), ("commit", "-q", "--allow-empty", "-m", "user work"), ("checkout", "-q", "--detach", self.commit))
        self.assertEqual((settled["reason"], settled["resources"][0]["state"]), ("changed_contents", "retained"))
        self.assertEqual(len(self._workspace_dirs()), 1)

    def test_a_detached_commit_left_only_in_the_reflog_is_retained_at_settlement(self) -> None:
        settled = self._settled_after_user_git(("commit", "-q", "--allow-empty", "-m", "user work"), ("checkout", "-q", "--detach", self.commit))
        self.assertEqual((settled["reason"], settled["resources"][0]["state"]), ("changed_contents", "retained"))

    def test_a_resumed_cleanup_rechecks_the_workspace_before_removing(self) -> None:
        grant = self._grant()
        path = Path(self.journal.apply(grant, self.generation)["workspace_path"])
        with patch.object(Path, "rename", side_effect=Interrupted), self.assertRaises(Interrupted):
            self.journal.settle(self._route(grant), self.generation)
        (path / "late.txt").write_text("written after the removal intent\n", encoding="utf-8")
        settled = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual((settled["reason"], settled["resources"][0]["state"]), ("changed_contents", "retained"))
        self.assertTrue((path / "late.txt").exists())

    def test_a_retained_claim_reconciled_later_lets_the_next_settle_remove_the_workspace(self) -> None:
        grant = self._grant()
        self.journal.apply(grant, self.generation)
        self.journal.reserve(grant["grant_id"], "Q1")
        self.journal.report(grant["grant_id"], "Q1", "retained")
        self.assertEqual(self.journal.settle(self._route(grant), self.generation)["reason"], "claim_retained")
        self.journal.report(grant["grant_id"], "Q1", "reconciled")
        settled = self.journal.settle(self._route(grant), self.generation)
        self.assertEqual((settled["state"], settled["reason"], settled["resources"][0]["state"]), ("settled", None, "removed"))
        self.assertEqual(self._workspace_dirs(), [])

    def test_a_workspaces_root_named_with_worktree_does_not_keep_a_clean_workspace(self) -> None:
        journal = LaneJournal(self.store_root, self.case / "my worktree root" / "workspaces", supplier_id="S1", store_id="D1")
        grant = self._grant()
        journal.apply(grant, self.generation)
        settled = journal.settle(self._route(grant), self.generation)
        self.assertEqual((settled["reason"], settled["resources"][0]["state"]), (None, "removed"))


class RefusalAndProcessSmoke(_JournalCase):
    """Refusals with zero effects, the wire pin and the five process declarations."""

    def test_an_approved_url_holding_an_equals_sign_is_refused_without_effect(self) -> None:
        grant = self._grant(approved_https=self.url.replace("/source.git", "/a=b.git"))
        self._assert_refused("unapproved_source", lambda: self.journal.apply(grant, self.generation))

    def test_every_process_document_interprets_journal_unavailable(self) -> None:
        processes = Path(__file__).resolve().parents[1] / "knowledge_base" / "processes"
        for name in ("apply_lane_grant", "settle_lane_grant", "reserve_lane_effect", "report_lane_effect", "read_lane_receipt"):
            with self.subTest(process=name):
                document = json.loads((processes / f"{name}.json").read_text(encoding="utf-8"))
                self.assertIn("journal_unavailable", document["error_processor_customizations"]["error_interpretation"])

    def test_wrong_store_changed_generation_nested_leak_and_changed_pin_are_refused_with_zero_effects(self) -> None:
        secret = "/Users/someone/engine/checkout"
        cases: list[tuple[str, dict[str, Any], str | None]] = [
            ("wrong_store", self._grant(store_id="D2"), None),
            ("stale_generation", self._grant(generation=uuid4().hex), None),
            ("unexpected_fields", {**self._grant(), "workspace_path": secret}, secret),
            ("invalid_identifier", self._grant(repository_id={"path": secret}), secret),
            ("unapproved_source", self._grant(approved_https="https://user:tok3n-value@127.0.0.1/source.git"), "tok3n-value"),
            ("unapproved_source", self._grant(approved_https=f"file://{secret}"), secret),
            ("changed_pin", self._grant(wire_pin="f" * 40), None),
        ]
        for code, grant, leaked in cases:
            with self.subTest(code=code):
                self._assert_refused(code, lambda grant=grant: self.journal.apply(grant, self.generation), leaked)
        other = LaneJournal(self.store_root, self.workspaces, supplier_id="S1", store_id="D2")
        self.journal.settle(self._route(self._grant()), self.generation)
        self._assert_refused("wrong_store", lambda: other.receipt("Eabsent"))
        self._assert_refused("stale_generation", lambda: self.journal.settle(self._route(self._grant()), uuid4().hex))

    def test_the_wire_pin_is_the_git_blob_of_the_reach_registration_module(self) -> None:
        module = Path(reach_registration.__file__)
        self.assertEqual(lane_workspace.wire_pin(), _git(module.parent, "hash-object", "--no-filters", str(module)))

    def test_the_five_processes_delegate_to_the_journal(self) -> None:
        plugin = EngineClientPlugin()
        home = Path(self.enterContext(TemporaryDirectory()))
        address = {"protocol": "reach.v1", "state": "registered", "reason": None, "supplier_id": "S1", "store_id": "D1", "generation": self.generation}
        self.enterContext(patch.dict(os.environ, {"APP_HOME": str(home)}))
        self.enterContext(patch.object(plugin._developer_registration, "snapshot", return_value=address))
        grant = self._grant()
        applied = plugin.apply_lane_grant(grant, {})
        self.assertEqual(applied["action_status"], "completed", applied)
        self.assertTrue(Path(applied["data"]["workspace_path"]).is_relative_to(home))
        self.assertEqual(plugin.reserve_lane_effect({"grant_id": grant["grant_id"], "claim_id": "Q1"}, {})["action_status"], "completed")
        self.assertEqual(plugin.report_lane_effect({"grant_id": grant["grant_id"], "claim_id": "Q1", "state": "reconciled"}, {})["action_status"], "completed")
        settled = plugin.settle_lane_grant(self._route(grant), {})
        self.assertEqual(settled["data"]["receipt"]["state"], "settled")
        read = plugin.read_lane_receipt({"grant_id": grant["grant_id"]}, {})
        self.assertEqual(read["data"]["receipt"], settled["data"]["receipt"])
        unknown = plugin.read_lane_receipt({"grant_id": "Eunknown"}, {})
        self.assertEqual((unknown["action_status"], unknown["error"]["code"]), ("failed", "grant_unknown"))
        with patch.object(plugin._developer_registration, "snapshot", return_value={"protocol": "reach.v1", "state": "disabled", "reason": None}):
            pending = plugin.apply_lane_grant(self._grant(), {})
        self.assertEqual(pending["error"]["code"], "registration_pending")


class ChildAndDurabilitySmoke(_JournalCase):
    """Child identity, portable failures, durable writes, a confined environment and a hardened fetch."""

    def test_a_recorded_child_pid_that_is_not_ours_does_not_stall_apply(self) -> None:
        grant = self._grant()
        with patch.object(lane_workspace, "_spawn", side_effect=self._interrupt_on("fetch")), self.assertRaises(Interrupted):
            self.journal.apply(grant, self.generation)
        entry = self._journal_entry(grant["grant_id"])
        data = json.loads(entry.read_text(encoding="utf-8"))
        fetch = next(child for child in data["children"] if child["operation"] == "fetch")
        fetch.update(state="started", pid=1, started="Thu Jan  1 00:00:00 1970")
        entry.write_text(json.dumps(data), encoding="utf-8")
        resumed = self.journal.apply(grant, self.generation)
        self.assertEqual(resumed["receipt"]["state"], "applied")

    def test_an_unreadable_journal_returns_a_portable_code_without_local_paths(self) -> None:
        plugin = EngineClientPlugin()
        home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"APP_HOME": str(home)}))
        address = {"protocol": "reach.v1", "state": "registered", "reason": None, "supplier_id": "S1", "store_id": "D1", "generation": self.generation}
        self.enterContext(patch.object(plugin._developer_registration, "snapshot", return_value=address))
        grant = self._grant()
        self.assertEqual(plugin.apply_lane_grant(grant, {})["action_status"], "completed")
        (entry,) = home.rglob(f"{grant['grant_id']}.json")
        entry.write_text("", encoding="utf-8")
        with self.assertLogs("engine_client_plugin.lane_workspace", "ERROR"):
            read = plugin.read_lane_receipt({"grant_id": grant["grant_id"]}, {})
        self.assertEqual((read["action_status"], read["error"]["code"]), ("failed", "journal_unavailable"))
        self.assertNotIn(str(home), repr(read))

    def test_every_journal_write_is_fsynced_with_its_directory(self) -> None:
        kinds: list[str] = []
        real_fsync = os.fsync

        def recording_fsync(fd: int) -> None:
            kinds.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            real_fsync(fd)

        with patch.object(lane_workspace.os, "fsync", side_effect=recording_fsync):
            self.journal.settle(self._route(self._grant()), self.generation)
        self.assertEqual(kinds, ["file", "directory", "file", "directory"])

    def test_inherited_git_variables_do_not_redirect_the_children(self) -> None:
        other = self.case / "other"
        other.mkdir()
        _git(other, "init", "-q", "-b", "main")
        before = sorted(path.name for path in (other / ".git").iterdir())
        with patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
            applied = self.journal.apply(self._grant(), self.generation)
        (path,) = self._workspace_dirs()
        self.assertTrue((path / ".git").is_dir(), "the children wrote into the repository GIT_DIR named")
        self.assertEqual(applied["receipt"]["state"], "applied")
        self.assertEqual(_git(path, "rev-parse", "HEAD"), self.commit)
        self.assertEqual(sorted(path.name for path in (other / ".git").iterdir()), before)
        self.assertEqual(_git(other, "symbolic-ref", "HEAD"), "refs/heads/main")

    def test_a_workspace_without_git_metadata_cannot_reach_an_enclosing_repository(self) -> None:
        outer = self.case / "outer"
        outer.mkdir()
        _git(outer, "init", "-q", "-b", "main")
        _git(outer, "-c", "user.name=someone", "-c", "user.email=someone@example.invalid", "commit", "-q", "--allow-empty", "-m", "outer")
        outer_head = _git(outer, "rev-parse", "HEAD")
        journal = LaneJournal(self.store_root, outer / "workspaces", supplier_id="S1", store_id="D1")
        grant = self._grant()
        with patch.object(lane_workspace, "_spawn", side_effect=self._interrupt_on("fetch")), self.assertRaises(Interrupted):
            journal.apply(grant, self.generation)
        (path,) = (outer / "workspaces").iterdir()
        shutil.rmtree(path / ".git")
        resumed = journal.apply(grant, self.generation)
        self.assertEqual((resumed["receipt"]["state"], resumed["receipt"]["reason"]), ("failed", "fetch_failed"))
        self.assertEqual(_git(outer, "rev-parse", "HEAD"), outer_head)
        self.assertEqual(_git(outer, "symbolic-ref", "HEAD"), "refs/heads/main")

    def test_tls_verification_cannot_be_turned_off_by_the_environment(self) -> None:
        environment = {key: value for key, value in os.environ.items() if key != "GIT_SSL_CAINFO"}
        with patch.dict(os.environ, {**environment, "GIT_SSL_NO_VERIFY": "1"}, clear=True):
            refused = self.journal.apply(self._grant(), self.generation)
        self.assertEqual((refused["receipt"]["state"], refused["receipt"]["reason"]), ("failed", "fetch_failed"))

    def test_the_fetch_does_not_follow_a_redirect(self) -> None:
        moved = self.journal.apply(self._grant(approved_https=self.url.replace("/source.git", "/moved.git")), self.generation)
        self.assertEqual((moved["receipt"]["state"], moved["receipt"]["reason"]), ("failed", "fetch_failed"))

    def _without_ca(self, **extra: str) -> dict[str, str]:
        """The environment with no trust for the fixture CA, plus extra variables."""
        return {**{key: value for key, value in os.environ.items() if key != "GIT_SSL_CAINFO"}, **extra}

    def _global_config(self, text: str) -> str:
        config = self.case / "developer.gitconfig"
        config.write_text(text, encoding="utf-8")
        return str(config)

    def test_a_url_scoped_verify_off_in_the_environment_is_overridden(self) -> None:
        prefix = self.url.removesuffix("source.git")
        environment = self._without_ca(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"http.{prefix}.sslVerify", GIT_CONFIG_VALUE_0="false")
        with patch.dict(os.environ, environment, clear=True):
            refused = self.journal.apply(self._grant(), self.generation)
        self.assertEqual((refused["receipt"]["state"], refused["receipt"]["reason"]), ("failed", "fetch_failed"))

    def test_a_url_scoped_verify_off_in_the_developer_global_config_is_overridden(self) -> None:
        prefix = self.url.removesuffix("source.git")
        environment = self._without_ca(GIT_CONFIG_GLOBAL=self._global_config(f'[http "{prefix}"]\n\tsslVerify = false\n'))
        with patch.dict(os.environ, environment, clear=True):
            refused = self.journal.apply(self._grant(), self.generation)
        self.assertEqual((refused["receipt"]["state"], refused["receipt"]["reason"]), ("failed", "fetch_failed"))

    def test_a_url_scoped_follow_redirects_in_the_developer_global_config_is_overridden(self) -> None:
        prefix = self.url.removesuffix("source.git")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": self._global_config(f'[http "{prefix}"]\n\tfollowRedirects = true\n')}):
            moved = self.journal.apply(self._grant(approved_https=self.url.replace("/source.git", "/moved.git")), self.generation)
        self.assertEqual((moved["receipt"]["state"], moved["receipt"]["reason"]), ("failed", "fetch_failed"))

    def test_a_timed_out_child_whose_group_cannot_be_signalled_does_not_raise(self) -> None:
        process = self.real_spawn(["sleep", "1"], self.case)
        with patch.object(lane_workspace, "_GIT_TIMEOUT_SECONDS", 0.1), patch.object(lane_workspace.os, "killpg", side_effect=PermissionError):
            code, _ = lane_workspace._wait(process)
        self.assertEqual(code, 0)

    def test_a_child_start_time_reads_the_same_in_every_time_zone(self) -> None:
        readings = []
        for zone in ("UTC", "America/Denver"):
            with patch.dict(os.environ, {"TZ": zone}):
                readings.append(lane_workspace._process_started(os.getpid()))
        self.assertIsNotNone(readings[0])
        self.assertEqual(readings[0], readings[1])

    def test_journal_writes_are_fully_synced_on_macos(self) -> None:
        full: list[int] = []
        real_fcntl = lane_workspace.fcntl.fcntl

        def recording_fcntl(fd: int, command: int, *args: int) -> int:
            if command == getattr(lane_workspace.fcntl, "F_FULLFSYNC", None):
                full.append(fd)
            return real_fcntl(fd, command, *args)

        with patch.object(lane_workspace.fcntl, "fcntl", side_effect=recording_fcntl):
            self.journal.settle(self._route(self._grant()), self.generation)
        self.assertEqual(len(full), 4 if sys.platform == "darwin" else 0)


class SourceRewriteSmoke(_JournalCase):
    """A url.<base>.insteadOf rewrite in the developer's config cannot move the fetch: no request leaves."""

    def _rewritten_apply(self, config: str, **environment: str) -> dict[str, Any]:
        developer = self.case / "developer.gitconfig"
        developer.write_text(config, encoding="utf-8")
        with patch.dict(os.environ, {**environment, "GIT_CONFIG_GLOBAL": str(developer)}):
            return self.journal.apply(self._grant(), self.generation)

    def test_a_legacy_git_config_file_is_not_written_and_the_workspace_gets_its_origin(self) -> None:
        legacy = self.case / "legacy.gitconfig"
        legacy.write_text("[user]\n\tname = developer\n", encoding="utf-8")
        before = legacy.read_bytes()
        with patch.dict(os.environ, {"GIT_CONFIG": str(legacy)}):
            applied = self.journal.apply(self._grant(), self.generation)
        self.assertEqual(legacy.read_bytes(), before, "the remote step wrote outside W")
        self.assertEqual(applied["receipt"]["state"], "applied")
        self.assertEqual(_git(Path(applied["workspace_path"]), "remote", "get-url", "origin"), self.url)

    def test_an_insteadof_rewrite_to_plain_http_makes_no_request(self) -> None:
        plain = _GitServer(self.root / "projects", self.server.backend)
        threading.Thread(target=plain.serve_forever, daemon=True).start()
        self.addCleanup(plain.server_close)
        self.addCleanup(plain.shutdown)
        prefix = self.url.removesuffix("source.git")
        refused = self._rewritten_apply(f'[url "http://127.0.0.1:{plain.server_address[1]}/"]\n\tinsteadOf = {prefix}\n')
        self.assertEqual(plain.requests, 0, "the fetch reached the plain-HTTP server")
        self.assertEqual((refused["receipt"]["state"], refused["receipt"]["reason"]), ("failed", "unapproved_source"))

    def test_an_insteadof_rewrite_to_an_unverified_https_name_makes_no_request(self) -> None:
        port = self.server.server_address[1]
        prefix = self.url.removesuffix("source.git")
        before = self.server.requests
        config = f'[url "https://localhost:{port}/"]\n\tinsteadOf = {prefix}\n[http "https://localhost:{port}/"]\n\tsslVerify = false\n'
        with patch.dict(os.environ, {key: value for key, value in os.environ.items() if key != "GIT_SSL_CAINFO"}, clear=True):
            refused = self._rewritten_apply(config)
        self.assertEqual(self.server.requests - before, 0, "the fetch reached the TLS server with no CA trusted")
        self.assertEqual((refused["receipt"]["state"], refused["receipt"]["reason"]), ("failed", "unapproved_source"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
