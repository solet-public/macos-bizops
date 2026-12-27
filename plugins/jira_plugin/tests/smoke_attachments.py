#!/usr/bin/env python3
"""JIR-D attachment blob-bridge smoke tests (no pytest, no live Jira).

Hermetic — a faked JIRA client (Attachment resource with .raw + .get()) and a
fake blob writer / attachment loader. Red-first: each check asserts real
blob-bridge behavior + the blob-only ingest invariant (§2.1).

Exercises:
  1. download_attachment — attachment(id).get() bytes -> blob writer -> blob_key + meta
  2. download_attachment — non-bytes content raises ValueError
  3. download_attachment — missing attachment_id raises ValueError
  4. add_attachment      — loader(blob_key) bytes -> BytesIO upload; returns id+filename
  5. add_attachment      — filename override honored
  6. BLOB-ONLY (red-first) — the verb schema exposes NO path/file param, only blob_key
  7. BLOB-ONLY (red-first) — a path-only call (no blob_key) is REFUSED and the loader
     (the only byte source) is never invoked, so no local file is read

Run:
    SOLET_NAME=<name> .venv/bin/python3 plugins/jira_plugin/tests/smoke_attachments.py

Exits 0 on success, 1 on first failure.
"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "plugins" / "jira_plugin" / "src"))

from jira_plugin import async_jobs  # noqa: E402
from jira_plugin.attachment_actions import (  # noqa: E402
    OutgoingAttachment,
    add_attachment,
    download_attachment,
)
from jira_plugin.plugin import JiraPlugin  # noqa: E402

_passed = 0
_failed: list[str] = []


def _assert(label: str, cond: bool, msg: str = "") -> None:
    global _passed
    if cond:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}: {msg or 'assertion failed'}")


def _unused_loader(blob_key: str) -> OutgoingAttachment:  # pragma: no cover
    raise AssertionError("attachment loader must not be called on the refusal / no-blob path")


def _unused_writer(content: bytes, filename: str, mime_type: str) -> str:  # pragma: no cover
    raise AssertionError("blob writer must not be called on the rejection path")


def _blob_saver(params: dict[str, Any], download: Any, store_blob: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    return {**store_blob(), "saved_by": "blob"}


@contextmanager
def _download_world(*kinds: str) -> Generator[SimpleNamespace]:
    """Real folders: one saved per kind, the session's start folder, a solet home and one outside."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(os.path.realpath(temporary))
        for name in ("repo/profile", "user", "launch", "home", "outside", *kinds):
            (root / name).mkdir(parents=True)
        entries = [*((kind, kind, f"file_kind:{kind}") for kind in kinds), ("solet_home", "home", "home")]
        addresses = [{"name": name, "entries": [{"field_type": "path", "value": str(root / folder)}], "tags": [tag], "updated_at": "2026-12-01T00:00:00+00:00"} for name, folder, tag in entries]
        book = SimpleNamespace(list_path_addresses=lambda: {"action_status": "completed", "data": {"addresses": addresses}})
        surface = SimpleNamespace(launch_directory_for_session=lambda session: {"path": str(root / "launch")} if session == "s1" else None)
        manager = SimpleNamespace(get_plugin=lambda _name: SimpleNamespace(_platform_surface=surface))
        orchestrator = SimpleNamespace(APP_HOME=str(root / "repo/profile"), get_service=lambda _name: book, plugin_manager=manager)
        with patch.dict(os.environ, {"HOME": str(root / "user"), "SOLET_NAME": "fixture"}):
            yield SimpleNamespace(root=root, orchestrator=orchestrator)


class _Jobs:
    """The job ledger one download passes through."""

    def __init__(self) -> None:
        self.request: dict[str, Any] = {}
        self.metadata: dict[str, Any] = {}
        self.row: dict[str, Any] = {}

    def create_job(self, **kwargs: Any) -> dict[str, Any]:
        self.request, self.metadata = kwargs["request_data"], kwargs["job_metadata"]
        return {"action_status": "completed", "data": {"job_id": "job-1", "status": "queued"}}

    def get_job(self, job_id: str) -> dict[str, Any]:
        return {"action_status": "completed", "data": {"job": {"metadata": self.metadata}}}

    def get_job_payload(self, job_id: str, payload_type: str = "request") -> dict[str, Any]:
        return {"action_status": "completed", "data": {"payload": self.request}}

    def update_job(self, job_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        self.row.update(updates)
        return {"action_status": "completed", "data": {}}


def _run_download(world: SimpleNamespace, params: dict[str, Any]) -> dict[str, Any]:
    """Dispatch download_attachment and run its job in the worker's own function."""
    plugin = JiraPlugin()
    jobs = _Jobs()
    client = MagicMock()
    client.attachment.return_value.raw = {"filename": "log.txt", "mimeType": "text/plain"}
    client.attachment.return_value.get.return_value = b"bytes"
    plugin._require_client = lambda: client  # type: ignore[method-assign]
    plugin._async_job_manager = jobs
    plugin._blob_storage_service = SimpleNamespace(store_blob=lambda *_args: {"action_status": "completed", "data": {"blob_id": "blob-1"}})
    plugin.orchestrator_ref = world.orchestrator
    with patch.object(async_jobs, "ensure_worker_started"):
        plugin.download_attachment({"attachment_id": "att-1", **params}, {"session_id": "s1", "flow_id": "f1"})
    async_jobs._process_job(plugin, jobs, "job-1", "download_attachment")
    return jobs.row


# ---------------------------------------------------------------------------
# download_attachment
# ---------------------------------------------------------------------------


def test_download_lands_in_the_saved_folder() -> None:
    with _download_world("jira_attachment") as world:
        row = _run_download(world, {})
        reply = row["result"]["data"]
        _assert("saved folder wins over the start folder", reply["saved_by"] == "project" and reply["path"] == str(world.root / "jira_attachment/log.txt"), str(row))
        _assert("bytes stand there", Path(reply["path"]).read_bytes() == b"bytes")
        _assert("name, mime and size stay", (reply["filename"], reply["mime"], reply["size"]) == ("log.txt", "text/plain", 5))


def test_worker_hands_on_the_session_start_folder() -> None:
    with _download_world() as world:
        reply = _run_download(world, {})["result"]["data"]
        _assert("start folder used", reply["saved_by"] == "launch_directory" and reply["path"] == str(world.root / "launch/log.txt"), str(reply))


def test_download_blob_on_request_and_when_nothing_is_writable() -> None:
    with _download_world("jira_attachment") as world:
        reply = _run_download(world, {"as_blob": True})["result"]["data"]
        _assert("blob on request", (reply["saved_by"], reply["attachment_blob_key"]) == ("blob", "blob-1"), str(reply))
        _assert("no file written", list((world.root / "jira_attachment").iterdir()) == [])
    with _download_world() as world:
        (world.root / "launch").rmdir()
        (world.root / "home/Exports.nosync").write_bytes(b"a file where the folder should be")
        reply = _run_download(world, {})["result"]["data"]
        _assert("blob when nothing is writable", (reply["saved_by"], reply["attachment_blob_key"]) == ("blob", "blob-1"), str(reply))
        _assert("with the reason", "Cannot write to" in reply["advisories"][-1], str(reply))


def test_download_path_outside_allowed_folders_is_refused() -> None:
    with _download_world() as world:
        target = world.root / "outside/log.txt"
        row = _run_download(world, {"path": str(target)})
        error = row["error"]
        _assert("refused with its own code", row["status"] == "error" and error["code"] == "jira.path_refused", str(row))
        _assert("the user reads why", "outside the allowed folders" in error["message"], str(error))
        _assert("nothing written", not target.exists())


def test_download_writes_blob() -> None:
    client = MagicMock()
    att = MagicMock()
    att.raw = {"filename": "log.txt", "mimeType": "text/plain", "size": 12}
    att.get.return_value = b"hello bytes!"
    client.attachment.return_value = att
    captured: dict[str, Any] = {}

    def writer(content: bytes, filename: str, mime_type: str) -> str:
        captured["content"] = content
        captured["filename"] = filename
        captured["mime"] = mime_type
        return "bl-att-1"

    result = download_attachment(client, {"attachment_id": "att-1"}, writer, _blob_saver)
    _assert("returns attachment_blob_key", result["attachment_blob_key"] == "bl-att-1")
    _assert("filename from raw", result["filename"] == "log.txt")
    _assert("mime from raw", result["mime"] == "text/plain")
    _assert("size is actual byte length", result["size"] == len(b"hello bytes!"))
    _assert("writer got the bytes", captured.get("content") == b"hello bytes!")
    _assert("writer got the mime", captured.get("mime") == "text/plain")


def test_download_non_bytes_rejected() -> None:
    client = MagicMock()
    att = MagicMock()
    att.raw = {"filename": "x", "mimeType": "text/plain"}
    att.get.return_value = "not bytes"
    client.attachment.return_value = att
    raised = False
    try:
        download_attachment(client, {"attachment_id": "att-1"}, _unused_writer, _blob_saver)
    except ValueError:
        raised = True
    _assert("non-bytes content raises ValueError", raised)


def test_download_requires_id() -> None:
    raised = False
    try:
        download_attachment(MagicMock(), {}, _unused_writer, _blob_saver)
    except ValueError:
        raised = True
    _assert("missing attachment_id raises ValueError", raised)


# ---------------------------------------------------------------------------
# add_attachment (blob-only ingest)
# ---------------------------------------------------------------------------


def test_add_attachment_from_blob() -> None:
    client = MagicMock()
    client.add_attachment.return_value.id = "att-99"

    def loader(blob_key: str) -> OutgoingAttachment:
        _assert("loader receives blob_key", blob_key == "blob-7")
        return OutgoingAttachment(filename="data.csv", mime_type="text/csv", content=b"x,y\n1,2\n")

    result = add_attachment(client, {"key": "EXAMPLE-1", "blob_key": "blob-7"}, loader)
    _assert("returns attachment_id", result["attachment_id"] == "att-99")
    _assert("returns filename from blob", result["filename"] == "data.csv")
    kwargs = client.add_attachment.call_args.kwargs
    _assert("issue passed", kwargs.get("issue") == "EXAMPLE-1")
    _assert("attachment is a BytesIO (not a path)", isinstance(kwargs.get("attachment"), BytesIO))
    _assert("BytesIO carries the loader bytes", kwargs["attachment"].getvalue() == b"x,y\n1,2\n")


def test_add_attachment_filename_override() -> None:
    client = MagicMock()
    client.add_attachment.return_value.id = "att-100"

    def loader(blob_key: str) -> OutgoingAttachment:
        return OutgoingAttachment(filename="original.bin", mime_type="application/octet-stream", content=b"\x00")

    result = add_attachment(client, {"key": "EXAMPLE-1", "blob_key": "b1", "filename": "renamed.bin"}, loader)
    _assert("filename override honored", result["filename"] == "renamed.bin")
    _assert("override passed to api", client.add_attachment.call_args.kwargs.get("filename") == "renamed.bin")


def test_add_attachment_schema_has_no_path_param() -> None:
    params = vars(JiraPlugin.add_attachment)["_platform_process_metadata"].parameters
    keys = set(params.keys())
    _assert("no 'path' param on the verb schema", "path" not in keys)
    _assert("no 'file' param on the verb schema", "file" not in keys)
    _assert("blob_key is the byte source param", "blob_key" in keys)
    _assert("schema includes site/key/blob_key/filename", keys == {"site", "key", "blob_key", "filename"})


def test_add_attachment_path_only_refused_no_local_read() -> None:
    # RED-FIRST blob-only: a caller passing a local `path` and NO blob_key must be
    # refused (blob_key required), and the loader — the ONLY byte source — must
    # never fire, so no local file is ever read. To see red, add a path fallback
    # to add_attachment and this refusal disappears.
    client = MagicMock()
    raised = False
    try:
        add_attachment(client, {"key": "EXAMPLE-1", "path": "/etc/passwd"}, _unused_loader)
    except ValueError:
        raised = True
    _assert("path-only call refused (blob_key required)", raised)
    _assert("client.add_attachment never called", not client.add_attachment.called)


def main() -> int:
    print("\njira_plugin JIR-D attachment blob-bridge smoke tests")
    print("=" * 40)
    test_download_lands_in_the_saved_folder()
    test_worker_hands_on_the_session_start_folder()
    test_download_blob_on_request_and_when_nothing_is_writable()
    test_download_path_outside_allowed_folders_is_refused()
    test_download_writes_blob()
    test_download_non_bytes_rejected()
    test_download_requires_id()
    test_add_attachment_from_blob()
    test_add_attachment_filename_override()
    test_add_attachment_schema_has_no_path_param()
    test_add_attachment_path_only_refused_no_local_read()
    print()
    print(f"Results: {_passed} passed, {len(_failed)} failed")
    if _failed:
        print("FAILED:", _failed)
        return 1
    print("All JIR-D attachment smoke tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
