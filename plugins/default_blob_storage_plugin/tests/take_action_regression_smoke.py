#!/usr/bin/env python3
"""Regression smoke for Task #29 — DefaultBlobStoragePlugin.take_action restoration.

Run:

    .venv/bin/python3 plugins/default_blob_storage_plugin/tests/take_action_regression_smoke.py

Context
-------

The §9.H plugin god-class decomposition (commit ``aba7c7dc``) removed the
public ``take_action`` method on :class:`DefaultBlobStoragePlugin`,
folding its body into the framework-required private ``_execute_action``
hook. That broke every caller that goes through ``BlobStorageService``
(``ananta/src/ananta/services/blob_storage_service/__init__.py``), which
publishes ``BlobStoragePluginProtocol.take_action`` and calls
``plugin.take_action(params=..., state={})`` at line 180. The protocol
declared the method but the concrete plugin no longer implemented it
→ ``AttributeError`` → ``blob_storage_service.action_failed`` →
upstream callers (including ``SessionLedgerBlobAdapter._store``) saw
``BlobAdapterError`` and silently skipped every >4KB event.

Symptom in the wild (2026-05-31): every Architect / peer report >4KB
in today's LLM session ledger ingest was dropped; ``today_events`` count
in ``session_ledger__event`` was 15 with zero ``content_blob_id``
populated. Claude-C's pass-2 resilience kept the ledger alive past
the per-session failure but did NOT fix the upstream contract bug —
that's THIS regression.

What this smoke verifies
------------------------

1. ``take_action`` is a public, callable attribute on the plugin (the
   contract that ``BlobStoragePluginProtocol`` publishes; the
   ``hasattr`` check that ``BlobStorageService`` implicitly relies on).
2. Calling ``plugin.take_action(params={"action": {"name": "store_file"}, ...}, state={})``
   with the exact param shape ``BlobStorageService._execute_blob_storage_action``
   constructs at line 177 does NOT raise ``AttributeError`` and dispatches
   to the typed ``store_blob`` path under the hood.
3. The end-to-end path through ``BlobStorageService.store_blob`` with
   >4KB content (the exact case the ledger importer hit today) returns
   ``action_status='completed'`` and surfaces a non-empty ``blob_id``.
4. ``_execute_action`` (the framework hook) still works as a thin
   delegate — it's how ``PluginBase.execute(...)`` reaches us.

The smoke uses an in-memory stub provider so it doesn't need Postgres or
a real filesystem. The ``DefaultBlobStoragePlugin``'s normal provider
construction is bypassed via direct attribute injection; what we're
proving is the dispatcher contract, not the storage backend.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(
    0,
    str(REPO_ROOT / "plugins" / "default_blob_storage_plugin" / "src"),
)

from ananta.services.blob_storage_service import BlobStorageService  # noqa: E402

from default_blob_storage_plugin.plugin import DefaultBlobStoragePlugin  # noqa: E402
from default_blob_storage_plugin.providers.filesystem_provider import FilesystemProvider  # noqa: E402

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


# ─── Fixtures ────────────────────────────────────────────────────────────────


class _StubProvider:
    """Minimal stand-in for FilesystemProvider that records calls.

    Only implements the methods :meth:`DefaultBlobStoragePlugin._dispatch_action`
    actually touches for ``store_blob``. We're proving the dispatcher contract,
    not the underlying storage; an in-memory dict suffices.
    """

    def __init__(self) -> None:
        self._counter = 0
        self.stored: dict[str, dict[str, Any]] = {}

    def store_blob(
        self,
        namespace: str,
        content: bytes,
        metadata: dict[str, object],
    ) -> dict[str, Any]:
        self._counter += 1
        blob_id = f"blob_stub_{self._counter:04d}"
        self.stored[blob_id] = {
            "namespace": namespace,
            "content_len": len(content),
            "metadata": dict(metadata),
        }
        return {
            "action_status": "completed",
            "data": {"blob_id": blob_id},
            "actions": [],
            "error": None,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    def retrieve_blob(self, blob_id: str) -> dict[str, Any]:  # pragma: no cover (not exercised)
        _ = blob_id
        return {
            "action_status": "error",
            "data": {},
            "actions": [],
            "error": "stub",
            "timestamp": "",
        }

    def set_state_service(self, _state_service: object) -> None:
        return None


class _StubPluginManager:
    """Minimal PluginManagerProtocol implementation for BlobStorageService."""

    def __init__(self, plugin: DefaultBlobStoragePlugin) -> None:
        self._plugin = plugin

    def get_plugin(self, plugin_name: str) -> object:
        _ = plugin_name
        return self._plugin


def _build_plugin_with_stub_provider() -> DefaultBlobStoragePlugin:
    """Bypass the heavy FilesystemProvider construction."""
    plugin = DefaultBlobStoragePlugin()
    plugin.provider = cast(Any, _StubProvider())
    plugin.set_ready()  # mark plugin as ready so BlobStorageService.is_ready() passes
    return plugin


def _build_oversize_payload() -> bytes:
    """A >4KB payload — the exact case the ledger importer hit today.

    The CONTENT_INLINE_TEXT_MAX_BYTES threshold lives at
    ``ananta/src/ananta/llm/session_ledger/schema.py``; the ledger
    importer staged anything above it through ``store_blob``. Six KB is
    comfortably over the threshold and small enough to keep the smoke
    in-memory.
    """
    return ("x" * 6144).encode("utf-8")


# ─── Cases ───────────────────────────────────────────────────────────────────


def test_take_action_is_public_callable() -> None:
    """Contract #1: BlobStoragePluginProtocol declares it; the plugin must publish it."""
    plugin = _build_plugin_with_stub_provider()
    _check(
        hasattr(plugin, "take_action"),
        "DefaultBlobStoragePlugin has a public 'take_action' attribute",
    )
    _check(
        callable(getattr(plugin, "take_action", None)),
        "'take_action' is a callable on the plugin instance",
    )


def test_take_action_dispatch_matches_service_call_shape() -> None:
    """Contract #2: the exact param shape BlobStorageService constructs at line 177
    must dispatch without raising AttributeError and return an ActionResult-shaped
    dict carrying ``blob_id`` on success."""
    plugin = _build_plugin_with_stub_provider()
    content = _build_oversize_payload()
    action_params = {
        "action": {"name": "store_file"},
        "namespace": "session_ledger",
        "content": content,
        "metadata": {"kind": "event_content_text", "session_id": "les-test-001"},
    }

    raised_attr_error = False
    try:
        result = plugin.take_action(params=action_params, state={})
    except AttributeError:
        raised_attr_error = True
        result = {}

    _check(
        not raised_attr_error,
        "plugin.take_action(...) does NOT raise AttributeError (Task #29 root regression)",
    )
    _check(
        result.get("action_status") == "completed",
        f"action_status='completed' (got {result.get('action_status')!r})",
    )
    data = result.get("data", {})
    _check(
        isinstance(data, dict) and isinstance(data.get("blob_id"), str) and data["blob_id"],
        f"result.data carries a non-empty blob_id string (got {data!r})",
    )


def test_execute_action_still_works_via_framework_hook() -> None:
    """Contract #4: PluginBase routes through _execute_action; the new shape must keep working.

    The framework hook signature is (action_params, state, APP_HOME, plugin_config).
    """
    plugin = _build_plugin_with_stub_provider()
    action_params = {
        "action": {"name": "store_file"},
        "namespace": "session_ledger",
        "content": b"small payload",
        "metadata": {},
    }
    result = plugin._execute_action(action_params, {}, "/tmp/fake-app-home", {})  # noqa: SLF001
    _check(
        result.get("action_status") == "completed",
        f"_execute_action delegates cleanly via take_action (got {result.get('action_status')!r})",
    )


def test_end_to_end_through_blob_storage_service() -> None:
    """Contract #3: the exact upstream path the ledger importer hit today."""
    plugin = _build_plugin_with_stub_provider()
    plugin_manager = _StubPluginManager(plugin)
    service = BlobStorageService(
        plugin_manager=cast(Any, plugin_manager),
        blob_storage_plugin_name="default_blob_storage_plugin",
        app_home="/tmp/fake-app-home",
    )
    # Mark service as out of bootstrap mode so the plugin path is exercised.
    service.bootstrap_mode = False

    large_content = _build_oversize_payload()
    metadata: dict[str, object] = {
        "kind": "event_content_text",
        "session_id": "les-test-002",
        "external_session_id": "ext-001",
        "sequence": 42,
        "mime_type": "text/plain",
    }
    result = service.store_blob(
        namespace="session_ledger",
        content=large_content,
        metadata=metadata,
    )
    _check(
        result.get("action_status") == "completed",
        f"BlobStorageService.store_blob → completed for >4KB payload (got {result.get('action_status')!r})",
    )
    data = result.get("data") or {}
    blob_id = data.get("blob_id", "")
    _check(
        isinstance(blob_id, str) and bool(blob_id),
        f"end-to-end store returns a blob_id (got {data!r})",
    )
    # Surface error details if the test failed — these are exactly the strings
    # that surfaced in the 2026-05-31 ledger log lines before the fix.
    if result.get("action_status") != "completed":
        err = result.get("error")
        print(f"    error envelope: {err!r}")


def test_blob_cleanup() -> None:
    """Exercise the real provider and public dispatcher against isolated dependencies."""

    def ok(**values: Any) -> dict[str, Any]:
        return {"action_status": "completed", "data": values, "error": None}

    plugin = DefaultBlobStoragePlugin()
    plugin.set_ready()
    service = BlobStorageService(
        plugin_manager=cast(Any, _StubPluginManager(plugin)),
        blob_storage_plugin_name=plugin.name,
        app_home="/tmp/fake-app-home",
    )
    service.bootstrap_mode = False
    manager = Mock()
    scheduler = Mock()
    plugin.set_orchestrator_ref(cast(Any, SimpleNamespace(async_job_manager=manager, get_service=lambda name: scheduler)))
    done = Event()
    terminal: dict[str, Any] = {}

    def update(job_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        if fields.get("status") in ("completed", "error"):
            terminal.update(fields)
            done.set()
        return ok(job_id=job_id)

    manager.create_job.return_value = ok(job_id="fixture")
    manager.get_job.return_value = ok(job={"status": "queued"})
    manager.update_job.side_effect = update

    def run(**params: Any) -> dict[str, Any]:
        terminal.clear()
        done.clear()
        receipt = service.cleanup_orphaned_files({"session_id": "test", "flow_id": "fixture"}, **params)
        assert receipt.get("data", {}).get("job_id") == "fixture", receipt
        assert manager.create_job.call_args.kwargs["job_metadata"] == {
            "session_id": "test",
            "flow_id": "fixture",
        }
        assert done.wait(10), "cleanup did not terminate"
        return terminal["result"]["data"]

    check_provider(plugin, manager, terminal, run, ok)
    plugin._cleanup_pool.shutdown()
    check_schedule(service, scheduler, ok)


def check_provider(plugin: DefaultBlobStoragePlugin, manager: Any, terminal: dict[str, Any], run: Any, ok: Any) -> None:
    with tempfile.TemporaryDirectory() as home:
        provider = FilesystemProvider(home, {})
        plugin.provider = provider
        state = Mock(bootstrap_mode=False)
        provider.set_state_service(state)
        root = provider.blobs_dir
        refused, malformed, truncated, changed, denied, stray, records = cleanup_fixtures(root)
        state.query_ordered.side_effect = metadata_probe(plugin.name, records, refused, malformed, truncated, changed, ok)

        _check(run()["eligible"] == 2 and stray.exists(), "preview retains eligible files")
        unlink = os.unlink

        def remove(name: str, *, dir_fd: int) -> None:
            if name == denied.name:
                raise PermissionError("denied")
            unlink(name, dir_fd=dir_fd)

        with patch("os.unlink", side_effect=remove):
            report = run(apply=True)
            _check(
                report["removed"] == 1 and report["failed"] == 4 and terminal["status"] == "error" and not stray.exists(),
                "partial failures and removal totals",
            )
            _check(run(apply=True)["removed"] == 0, "repeat does not remove another file")
        _check(
            all((root / f"bmd-{i:013d}").exists() for i in range(10)) and (root / "bmd-1111111111111").is_symlink(),
            "pending, deleted, late reference, young, links, replacements and uncertain files survive",
        )
        _check(
            any("status_reason" in call.args[1] for call in manager.update_job.call_args_list),
            "multi-batch progress",
        )
        check_store_roundtrip(provider, state, ok)
        state.bootstrap_mode = True
        run(apply=True)
        _check(
            terminal["status"] == "error" and denied.exists(),
            "bootstrap empty reads cannot authorize removal",
        )


def cleanup_fixtures(root: Path) -> tuple[Path, Path, Path, Path, Path, Path, list[dict[str, object]]]:
    """Place live and pending references beyond the former listing limit."""
    old = time.time() - 90000

    def make(index: int) -> Path:
        file = root / f"bmd-{index:013d}"
        file.write_bytes(b"fixture")
        os.utime(file, (old, old))
        return file

    pending, deleted, owned, young, linked, changed, refused, malformed, truncated, denied = [make(i) for i in range(10)]
    os.utime(young, None)
    os.link(linked, root / "second-link")
    (root / "bmd-1111111111111").symlink_to(owned)
    for i in range(260):
        (root / f"unknown-{i}").touch()
    stray = make(99)
    records: list[dict[str, object]] = [{"id": str(i), "blob_id": str(i)} for i in range(10001)]
    records.extend(
        [
            {"id": pending.name},
            {"id": "deleted", "blob_id": deleted.name, "is_deleted": True},
            {"id": "live", "blob_id": owned.name},
        ]
    )

    return refused, malformed, truncated, changed, denied, stray, records


def check_store_roundtrip(provider: FilesystemProvider, state: Any, ok: Any) -> None:
    """Check publication and retrieval after a scan."""
    state.write_state.return_value = ok(result={"generated_id": "bmd-2222222222222"})
    state.update_state.return_value = ok(updated=1)
    state.read_state.return_value = ok(records=[])
    stored = provider.store_blob("fixture", b"sample", {"filename": "sample.txt"})
    assert stored.get("action_status") == "completed", stored
    blob_id = stored.get("data", {}).get("blob_id")
    assert isinstance(blob_id, str)
    state.read_state.return_value = ok(records=[{"id": blob_id, "blob_id": blob_id, "plugin_namespace": "fixture"}])
    _check(
        provider.retrieve_blob(blob_id).get("data", {}).get("content") == b"sample".hex(),
        "normal store and read",
    )


def check_schedule(service: BlobStorageService, scheduler: Any, ok: Any) -> None:
    def ensure() -> dict[str, Any]:
        return dict(service.ensure_blob_cleanup_schedule({}))

    scheduler.get_schedules_by_tag.return_value = ok(complete=True, schedules=[], count=0)
    scheduler.create_cron_schedule.return_value = ok(schedule_id="weekly")
    assert ensure()["action_status"] == "completed"
    request = scheduler.create_cron_schedule.call_args.kwargs
    assert request["actions"][0]["arguments"] == {"apply": True} and request["cron_expression"] == "17 3 * * 0"
    row = {
        "schedule_id": "weekly",
        "status": "scheduled",
        "cron_expression": request["cron_expression"],
        "action_definitions": request["actions"],
    }
    scheduler.get_schedules_by_tag.return_value = ok(complete=True, schedules=[row], count=1)
    _check(
        ensure()["data"]["status"] == "present" and scheduler.create_cron_schedule.call_count == 1,
        "weekly apply schedule is stable",
    )
    row["status"] = "paused"
    _check(
        ensure()["data"]["status"] == "disabled" and not scheduler.clear_scheduled_action.called,
        "owner pause survives",
    )
    row["status"] = "scheduled"
    row["cron_expression"] = "* * * * *"
    scheduler.clear_scheduled_action.return_value = ok()
    _check(
        ensure()["data"]["status"] == "created" and scheduler.clear_scheduled_action.call_count == 1,
        "drift repaired",
    )
    scheduler.get_schedules_by_tag.return_value = {"action_status": "error", "error": "refused"}
    _check(ensure()["action_status"] == "error", "registry refusal is visible")
    from ananta.core.process_registry.invocation_schema_generator import InvocationSchemaGenerator
    from ananta.core.process_registry.service_interface_scanner import ServiceInterfaceScanner

    registry: dict[str, Any] = {"processes": {}}
    ServiceInterfaceScanner(InvocationSchemaGenerator()).scan(registry)
    for name in ("cleanup_orphaned_files", "ensure_blob_cleanup_schedule"):
        artifact = REPO_ROOT / "ananta/knowledge_base/processes/blob_storage_service" / f"{name}.json"
        key = f"service_interface::blob_storage_service::{name}"
        _check(
            json.loads(artifact.read_text())["process_key"] == key and key in registry["processes"] and callable(getattr(BlobStorageService, name)),
            name,
        )
    assert request["actions"][0]["process_key"] == "service_interface::blob_storage_service::cleanup_orphaned_files"


def main() -> int:
    print("=== take_action_regression_smoke (Task #29) ===")
    test_blob_cleanup()
    test_take_action_is_public_callable()
    test_take_action_dispatch_matches_service_call_shape()
    test_execute_action_still_works_via_framework_hook()
    test_end_to_end_through_blob_storage_service()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    if _failed:
        for label in _failed:
            print(f"  FAILED: {label}")
        return 1
    return 0


def metadata_probe(
    plugin_name: str,
    records: list[dict[str, object]],
    refused: Path,
    malformed: Path,
    truncated: Path,
    changed: Path,
    ok: Any,
) -> Any:
    def query(namespace: str, data: dict[str, Any]) -> dict[str, Any]:
        from ananta.services.state_service.ordered_query import parse_ordered_query

        parse_ordered_query(data)
        assert namespace == plugin_name and data["include_deleted"] is True and data["limit"] == 1
        key, name = next(iter(data["filters"].items()))
        if name == refused.name:
            return {"action_status": "error", "error": "refused"}
        if name == malformed.name:
            return ok(records=None)
        if name == truncated.name:
            return ok(records=[], truncated=True)
        if name == changed.name and key == "blob_id" and changed.read_bytes() == b"fixture":
            changed.unlink()
            changed.write_bytes(b"replacement")
        return ok(records=[row for row in records if row.get(key) == name][:1])

    return query


if __name__ == "__main__":
    sys.exit(main())
