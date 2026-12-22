#!/usr/bin/env python3
"""Smoke: the operator verbs that read and replace the ledger's event-embedding exclusion map.

prb_9046eec0 (Change chg_f713a8f5, iss_6784c702): plan A1's drain reads the exclusion map under the KV key
``event_embedding_text_exclusions_v1`` but no registered verb wrote or read it. ``get_event_embedding_exclusions``
returns the stored map; ``set_event_embedding_exclusions`` replaces the whole map after a strict check, as a dry run
unless ``confirm`` is true. Setting the smaller map is the delete of entries and setting the empty map is the delete
of the map, so there is no third verb.

T1  dry run: counts and the added/removed difference come back, nothing is written.
T2  confirm then get: the entries, ``recorded_at`` and ``reason`` come back and the read-back is equal.
T3  refusals name the offending key or field and write nothing: a 63-character key, an upper-case key, a value of 5,
    an empty-string value, entries that is a list, a blank reason.
T4  get on an absent key: present false, entries empty.
T5  a failed read raises from get and from set; it is never answered as absent.
T6  a call without an operator principal is refused before any read or write.
T7  a kept id that names no live event is listed as unknown; the dry run still succeeds; the id read pages by 100.
T8  undo: the smaller map replaces the larger and ``previous`` holds the larger with its sha256; the empty map reads
    back as no exclusions at all.
T9  the map the verb stored is accepted by the drain's own reader (``decode_exclusions``).
T10 stale write: an ``expected_recorded_at`` that differs from the stored one is refused, naming both values, by the
    dry run and the write alike; the matching value, and null on an absent key, succeed.

Offline: the stub state service of the ledger smokes and a repository whose event read serves a fixed set of ids.

Run:
    .venv/bin/python3 ananta/tests/session_ledger_service/event_embedding_exclusion_verbs_smoke.py
"""

from __future__ import annotations

import hashlib
import json
import sys
import unittest
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "ananta" / "tests" / "llm" / "session_ledger"))

from _stub_state_service import StubStateService  # noqa: E402  # pyright: ignore[reportMissingImports]
from ananta.core.process_registry.invocation_schema_generator import InvocationSchemaGenerator  # noqa: E402
from ananta.core.validation.validation import validate_action  # noqa: E402
from ananta.error_handling import FrameworkError  # noqa: E402
from ananta.llm.session_ledger.event_embedding_exclusions import decode_exclusions  # noqa: E402
from ananta.llm.session_ledger.repository import SessionLedgerRepository  # noqa: E402
from ananta.services.session_ledger_service.enforcement import LedgerAuthorizationError  # noqa: E402
from ananta.services.session_ledger_service.interfaces.public import SessionLedgerIngestAPI  # noqa: E402
from ananta.services.session_ledger_service.service import SessionLedgerService  # noqa: E402

_KV_NAMESPACE = "session_ledger"
_MAP_KEY = "event_embedding_text_exclusions_v1"
_OPERATOR: Any = SimpleNamespace(is_operator_principal=True)
_NOT_OPERATOR: Any = SimpleNamespace(is_operator_principal=False)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _entries_sha(entries: Mapping[str, object]) -> str:
    return hashlib.sha256(json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


class _State(StubStateService):  # pyright: ignore[reportUntypedBaseClass]
    """The stub KV store, counting reads and writes of the exclusion map key and failing reads on demand."""

    def __init__(self) -> None:
        super().__init__()
        self.map_reads = 0
        self.map_writes = 0
        self.fail_reads = False

    def get_key_value(self, namespace: str, key: str, scope: str = "GLOBAL") -> dict[str, Any]:
        if key == _MAP_KEY:
            self.map_reads += 1
            if self.fail_reads:
                return {"action_status": "failed", "data": {}, "actions": [], "error": {"code": "kv.get_failed", "message": "stub KV outage"}, "timestamp": ""}
        return super().get_key_value(namespace, key, scope)

    def set_key_value(self, namespace: str, key: str, value: object, scope: str = "GLOBAL", ttl: int | None = None) -> dict[str, Any]:
        if key == _MAP_KEY:
            self.map_writes += 1
        return super().set_key_value(namespace, key, value, scope, ttl)

    def stored(self) -> object:
        return self.get_key_value(_KV_NAMESPACE, _MAP_KEY)["data"]["value"]


class _Repo(SessionLedgerRepository):
    """The real repository with only the event-by-id read replaced by a fixed set of live ids (signature-locked by subclassing)."""

    __slots__ = ("known_ids", "pages")

    def __init__(self, state_service: Any, known_ids: set[str]) -> None:
        super().__init__(state_service)
        self.known_ids = known_ids
        self.pages: list[int] = []

    def list_events_by_ids(self, event_ids: list[str]) -> list[dict[str, object]]:
        self.pages.append(len(event_ids))
        return [{"id": event_id} for event_id in event_ids if event_id in self.known_ids]


def _world(known_ids: set[str] | None = None) -> tuple[SessionLedgerService, _State, _Repo]:
    state = _State()
    repo = _Repo(state, known_ids or set())
    service = SessionLedgerService.__new__(SessionLedgerService)
    object.__setattr__(service, "_repository", repo)
    return service, state, repo


def _get(service: SessionLedgerService) -> dict[str, Any]:
    return service.get_event_embedding_exclusions(call_context=_OPERATOR)


def _set(service: SessionLedgerService, entries: Any, *, expected: str | None, confirm: bool = False, reason: str = "smoke") -> dict[str, Any]:
    return service.set_event_embedding_exclusions(entries, reason, expected, confirm, call_context=_OPERATOR)


class ExclusionVerbsSmoke(unittest.TestCase):
    def _exists(self, verb: str) -> None:
        self.assertIsNotNone(getattr(SessionLedgerService, verb, None), f"{verb} exists")

    def test_t01_dry_run_writes_nothing(self) -> None:
        self._exists("set_event_embedding_exclusions")
        service, state, _ = _world({"evt-1"})
        entries = {_sha("a"): None, _sha("b"): "evt-1"}
        result = _set(service, entries, expected=None)
        self.assertIs(result["confirmed"], False)
        self.assertEqual((result["entry_count"], result["null_count"], result["kept_count"], result["added"], result["removed"]), (2, 1, 1, 2, 0))
        self.assertEqual(result["unknown_kept_ids"], [])
        self.assertEqual(state.map_writes, 0)
        self.assertIsNone(state.stored())

    def test_t02_confirm_then_get(self) -> None:
        self._exists("set_event_embedding_exclusions")
        self._exists("get_event_embedding_exclusions")
        service, state, _ = _world({"evt-1"})
        entries = {_sha("a"): None, _sha("b"): "evt-1"}
        result = _set(service, entries, expected=None, confirm=True, reason="clean-up of 2026-12-02")
        self.assertIs(result["confirmed"], True)
        self.assertIs(result["read_back_equal"], True)
        self.assertIsNone(result["previous"])
        self.assertEqual(state.map_writes, 1)
        got = _get(service)
        self.assertIs(got["present"], True)
        self.assertEqual(got["entries"], entries)
        self.assertEqual((got["entry_count"], got["null_count"], got["kept_count"]), (2, 1, 1))
        self.assertEqual(got["reason"], "clean-up of 2026-12-02")
        self.assertEqual(got["recorded_at"], result["recorded_at"])
        self.assertIsInstance(got["recorded_at"], str)

    def test_t03_refusals(self) -> None:
        self._exists("set_event_embedding_exclusions")
        service, state, _ = _world()
        good_key = _sha("a")
        cases: list[tuple[str, Any, str, str]] = [
            ("63 hex characters", {good_key[:63]: None}, "smoke", good_key[:63]),
            ("upper case", {good_key.upper(): None}, "smoke", good_key.upper()),
            ("a value of 5", {good_key: 5}, "smoke", good_key),
            ("an empty-string value", {good_key: ""}, "smoke", good_key),
            ("entries is a list", [good_key], "smoke", "entries"),
            ("a blank reason", {good_key: None}, "  ", "reason"),
        ]
        for label, entries, reason, named in cases:
            for confirm in (False, True):
                with self.subTest(case=label, confirm=confirm):
                    with self.assertRaises(ValueError) as raised:
                        service.set_event_embedding_exclusions(entries, reason, None, confirm, call_context=_OPERATOR)
                    self.assertIn(named, str(raised.exception))
        self.assertEqual(state.map_writes, 0)
        self.assertIsNone(state.stored())

    def test_t04_get_absent(self) -> None:
        self._exists("get_event_embedding_exclusions")
        service, _, _ = _world()
        got = _get(service)
        self.assertIs(got["present"], False)
        self.assertEqual(got["entries"], {})
        self.assertEqual((got["entry_count"], got["null_count"], got["kept_count"]), (0, 0, 0))
        self.assertIsNone(got["recorded_at"])
        self.assertIsNone(got["reason"])

    def test_t05_failed_read_raises(self) -> None:
        self._exists("get_event_embedding_exclusions")
        self._exists("set_event_embedding_exclusions")
        service, state, _ = _world()
        state.fail_reads = True
        with self.assertRaises(RuntimeError) as raised:
            _get(service)
        self.assertIn(_MAP_KEY, str(raised.exception))
        with self.assertRaises(RuntimeError):
            _set(service, {_sha("a"): None}, expected=None, confirm=True)
        self.assertEqual(state.map_writes, 0)

    def test_t06_operator_principal_required(self) -> None:
        self._exists("get_event_embedding_exclusions")
        self._exists("set_event_embedding_exclusions")
        service, state, _ = _world()
        for context in (None, _NOT_OPERATOR):
            with self.subTest(context=context):
                with self.assertRaises(LedgerAuthorizationError):
                    service.get_event_embedding_exclusions(call_context=context)
                with self.assertRaises(LedgerAuthorizationError):
                    service.set_event_embedding_exclusions({_sha("a"): None}, "smoke", None, True, call_context=context)
        self.assertEqual((state.map_reads, state.map_writes), (0, 0))

    def test_t07_unknown_kept_ids_are_advisory(self) -> None:
        self._exists("set_event_embedding_exclusions")
        service, state, repo = _world({"evt-live"})
        result = _set(service, {_sha("a"): "evt-live", _sha("b"): "evt-gone"}, expected=None)
        self.assertEqual(result["unknown_kept_ids"], ["evt-gone"])
        self.assertEqual(state.map_writes, 0)
        many = {_sha(str(n)): f"evt-{n:03d}" for n in range(250)}
        repo.pages.clear()
        result = _set(service, many, expected=None)
        self.assertEqual(len(result["unknown_kept_ids"]), 250)
        self.assertEqual(repo.pages, [100, 100, 50])
        confirmed = _set(service, {_sha("b"): "evt-gone"}, expected=None, confirm=True)
        self.assertEqual(confirmed["unknown_kept_ids"], ["evt-gone"])
        self.assertEqual(state.map_writes, 1)

    def test_t08_undo_by_setting_the_smaller_and_the_empty_map(self) -> None:
        self._exists("set_event_embedding_exclusions")
        self._exists("get_event_embedding_exclusions")
        service, state, _ = _world({"evt-1"})
        three = {_sha("a"): None, _sha("b"): None, _sha("c"): "evt-1"}
        _set(service, three, expected=None, confirm=True)
        got = _get(service)
        two = {_sha("a"): None, _sha("c"): "evt-1"}
        result = _set(service, two, expected=got["recorded_at"], confirm=True)
        self.assertEqual((result["added"], result["removed"]), (0, 1))
        self.assertEqual(cast("dict[str, Any]", result["previous"])["entries"], three)
        self.assertEqual(result["previous_sha256"], _entries_sha(three))
        got = _get(service)
        self.assertEqual(got["entries"], two)
        self.assertEqual(got["entry_count"], 2)
        emptied = _set(service, {}, expected=got["recorded_at"], confirm=True)
        self.assertEqual(emptied["previous_sha256"], _entries_sha(two))
        got = _get(service)
        self.assertEqual(got["entry_count"], 0)
        self.assertIs(got["present"], True)
        exclusions = decode_exclusions(state.stored())
        for row in ({"id": "evt-1", "content_text": "c"}, {"id": "evt-2", "content_text": "a"}, {"id": "evt-3", "content_text": "b"}):
            self.assertFalse(exclusions.excludes(row), row)

    def test_t09_the_drain_reads_what_the_verb_stored(self) -> None:
        self._exists("set_event_embedding_exclusions")
        service, state, _ = _world({"evt-1"})
        _set(service, {_sha("boiler"): None, _sha("twin"): "evt-1"}, expected=None, confirm=True)
        exclusions = decode_exclusions(state.stored())
        self.assertTrue(exclusions.excludes({"id": "evt-9", "content_text": "boiler"}))
        self.assertFalse(exclusions.excludes({"id": "evt-1", "content_text": "twin"}))
        self.assertTrue(exclusions.excludes({"id": "evt-2", "content_text": "twin"}))
        self.assertFalse(exclusions.excludes({"id": "evt-3", "content_text": "other"}))

    def test_t10_stale_write_is_refused(self) -> None:
        self._exists("set_event_embedding_exclusions")
        service, state, _ = _world()
        entries = {_sha("a"): None}
        _set(service, entries, expected=None, confirm=True)
        stored = cast("dict[str, Any]", state.stored())["recorded_at"]
        writes = state.map_writes
        for label, expected in (("an old read", "2000-01-01T00:00:00+00:00"), ("null while a map exists", None)):
            for confirm in (False, True):
                with self.subTest(case=label, confirm=confirm):
                    with self.assertRaises(ValueError) as raised:
                        _set(service, {_sha("b"): None}, expected=expected, confirm=confirm)
                    self.assertIn(stored, str(raised.exception))
                    self.assertIn(repr(expected), str(raised.exception))
        self.assertEqual(state.map_writes, writes)
        self.assertEqual(cast("dict[str, Any]", state.stored())["entries"], entries)
        _set(service, {_sha("b"): None}, expected=stored, confirm=True)
        self.assertEqual(state.map_writes, writes + 1)
        fresh, fresh_state, _ = _world()
        _set(fresh, {_sha("a"): None}, expected=None, confirm=True)
        self.assertEqual(fresh_state.map_writes, 1)

    def test_t11_declared_schema_null(self) -> None:
        verb = cast("Any", SessionLedgerIngestAPI.set_event_embedding_exclusions)
        process = verb._service_interface_metadata.to_process_dict()  # noqa: SLF001
        invocation = InvocationSchemaGenerator().generate("service_interface::session_ledger_service::set_event_embedding_exclusions", process["parameters"])
        arguments = cast("dict[str, Any]", cast("dict[str, Any]", invocation["properties"])["arguments"])
        declared: dict[str, object] = {"parameters": arguments}
        self.assertIn("expected_recorded_at", arguments["required"], "the key stays required")
        base: dict[str, object] = {"entries": {}, "reason": "first write"}

        def refusal(**extra: object) -> str | None:
            try:
                validate_action({"name": "set_event_embedding_exclusions", "parameters": {**base, **extra}}, declared)
            except FrameworkError as error:
                return str(error)
            return None

        self.assertIsNone(refusal(expected_recorded_at=None), "the declared schema must admit null for the first write on an absent key")
        self.assertIsNone(refusal(expected_recorded_at="2026-12-02T00:00:00+00:00"), "a string recorded_at passes")
        self.assertIsNotNone(refusal(), "an omitted expected_recorded_at is still refused")


if __name__ == "__main__":
    unittest.main()
