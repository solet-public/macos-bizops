#!/usr/bin/env python3
"""The solet's walk of its own work roots (no pytest).

Drives :mod:`work_root_walk` and the ``walk_work_roots`` verb over the
schema-enforced real-shape state fake and real temporary directories. Pins, by
case id of the plan:

* W1  one root holding a kept, an ended, a not-yet-ended, an adoptable and an
      unresolved directory, plus a file, a symlink and ``.work_folders`` that are
      not listed; exact bytes and age; the writes of an applying pass;
* W2  the dry run answers the same classes and writes no row and no event;
* W3  a process bound ends only for this host with a dead or restarted pid;
* W4  a second applying pass adopts and ends nothing and writes nothing;
* W5  a budget that runs out gives ``complete`` false and a position, passes
      that follow it visit every directory once and add up to one unbounded
      pass, and a complete ``resume`` starts a new cycle;
* W6  a pass always records its first directory, and a tree walk stops at its
      entry cap with ``bytes_unmeasured``;
* W7  the walk never deletes: nothing on disk is gone after any applying pass,
      and its source has no removal call and no record operation but
      ``list_folders``, ``open_folder`` and ``close``;
* W8  walk then sweep: the sweep removes exactly the folder the walk ended when
      it is regenerable, keeps an evidence copy for its receipt, and the next
      walk finds nothing for what it removed;
* W9  a changed directory identity is unresolved and never closed; relative,
      missing, symlinked and ``/`` roots; a root given twice; a child that is a
      root;
* W10 the 60-entry cap keeps the totals exact; the 500-directory cap counts
      the rest;
* W11 the producer label of a directory name;
* W12 the verb: apply defaults to false, every refusal answers
      ``invalid_field`` before any read, no store is
      ``state_service_unavailable`` and the answer holds the declared keys.

Run from repo root (the environment of the gate smokes):
    env -u SOLET_NAME -u AGENT_SESSION_ID ... .venv/bin/python3 ananta/tests/lifecycle_management_service/work_root_walk_smoke.py
"""

from __future__ import annotations

import ast
import json
import os
import socket
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "tests"))

import ananta.services.lifecycle_management_service.work_root_walk as work_root_walk  # noqa: E402
from _real_state_fake import _STANDARDIZER_COLUMNS, RealShapeState  # noqa: E402
from ananta.services.lifecycle_management_service import work_folder_records as records  # noqa: E402
from ananta.services.lifecycle_management_service import work_folder_sweep  # noqa: E402
from ananta.services.lifecycle_management_service.interfaces.public import LifecycleManagementAPI  # noqa: E402
from ananta.services.lifecycle_management_service.service import LifecycleManagementService  # noqa: E402
from ananta.services.lifecycle_management_service.work_folder_schema import (  # noqa: E402
    TABLE_WORK_FOLDER,
    TABLE_WORK_FOLDER_EVENT,
    WORK_FOLDER_NAMESPACE,
    get_work_folder_schema,
)

NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=UTC)
HOST = socket.gethostname()
PAST = (NOW - timedelta(hours=1)).isoformat(timespec="seconds")
FUTURE = (NOW + timedelta(hours=1)).isoformat(timespec="seconds")
FAMILY = {"fam-a-": {"owner": "fam-a-owner", "ttl_seconds": 7200}}
CLASSES = ("kept", "ended", "adopted", "unresolved")
FORBIDDEN_ATTRIBUTES = {"rmtree", "remove", "unlink", "rmdir", "removedirs", "rename", "replace"}
FORBIDDEN_NAMES = {"mark_deleted", "harvest_record", "retire"}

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


class _StepClock:
    """A clock that moves ``step`` on every read, so a budget is spent after an exact number of reads."""

    def __init__(self, step: float) -> None:
        self._now = 0.0
        self._step = step

    def __call__(self) -> float:
        value = self._now
        self._now += self._step
        return value


class _Ps:
    """The process-start reader: a pid maps to its start text, ``""`` for a dead pid, absent for unknown."""

    def __init__(self, table: dict[int, str]) -> None:
        self._table = table
        self.calls: list[int] = []

    def __call__(self, pid: int) -> str | None:
        self.calls.append(pid)
        return self._table.get(pid)


class _CountingStore(RealShapeState):
    """The store fake that counts reads, so a refusal can be shown to come before any."""

    reads = 0

    def query_state(self, *args: Any, **kwargs: Any) -> Any:
        self.reads += 1
        return super().query_state(*args, **kwargs)

    def query_ordered(self, *args: Any, **kwargs: Any) -> Any:
        self.reads += 1
        return super().query_ordered(*args, **kwargs)


class _Orchestrator:
    def __init__(self, state: object | None) -> None:
        self._state = state

    def get_service(self, name: str) -> object | None:
        return self._state if name == "state_service" else None


def _store(kind: type[RealShapeState] = RealShapeState) -> Any:
    fake = kind()
    schema = get_work_folder_schema()
    for table in (TABLE_WORK_FOLDER, TABLE_WORK_FOLDER_EVENT):
        fake._enforced_columns[table] = frozenset(schema.tables[table].columns) | _STANDARDIZER_COLUMNS  # noqa: SLF001 — smoke wiring
    return fake


def _service(state: object | None) -> LifecycleManagementService:
    return LifecycleManagementService(_Orchestrator(state))


def _make(parent: Path, name: str, files: tuple[int, ...] = (), *, age: int = 0) -> Path:
    path = parent / name
    path.mkdir(parents=True)
    for index, size in enumerate(files):
        (path / f"f{index}.bin").write_bytes(b"x" * size)
    stamp = NOW.timestamp() - age
    os.utime(path, (stamp, stamp))
    return path


def _register(store: RealShapeState, path: Path, *, purpose: str, bound_kind: str, bound_ref: str, harvest: str = "regenerable") -> dict[str, object]:
    row, _ = records.open_folder(store, path=str(path), purpose=purpose, bound_kind=bound_kind, bound_ref=bound_ref, harvest_kind=harvest, owner="owner-x", actor=records.Actor(instance="smoke"))
    return row


def _pass(store: RealShapeState, raw_roots: list[dict[str, Any]], *, apply: bool = False, resume: str = "", now: datetime = NOW, budget: int = 300, **extra: Any) -> dict[str, Any]:
    parsed = work_root_walk.parse_input(raw_roots, budget, resume)
    return dict(work_root_walk.walk(store, parsed.roots, apply=apply, now=now, budget_seconds=budget, resume=parsed.resume, **extra))


def _classes(result: dict[str, Any]) -> dict[str, str]:
    return {Path(entry["path"]).name: entry["class"] for entry in result["directories"]}


def _directory(result: dict[str, Any], name: str) -> dict[str, Any]:
    return next(entry for entry in result["directories"] if Path(entry["path"]).name == name)


def _rows(store: RealShapeState) -> dict[str, dict[str, Any]]:
    return {Path(row["path"]).name: row for row in store.rows(WORK_FOLDER_NAMESPACE, TABLE_WORK_FOLDER)}


def _written(store: RealShapeState) -> tuple[int, int]:
    return len(store.rows(WORK_FOLDER_NAMESPACE, TABLE_WORK_FOLDER)), len(store.rows(WORK_FOLDER_NAMESPACE, TABLE_WORK_FOLDER_EVENT))


def _tree(base: Path) -> set[str]:
    found: set[str] = set()
    for directory, names, files in os.walk(base):
        found.update(str(Path(directory) / name) for name in (*names, *files))
    return found


def _w1_root(base: Path, store: RealShapeState, name: str = "w1") -> Path:
    root = base / name
    root.mkdir()
    _register(store, _make(root, "reg-release", (10,), age=100), purpose="release_run", bound_kind="release_run", bound_ref="r1", harvest="evidence_copy")
    _register(store, _make(root, "reg-ended", (100, 250), age=7200), purpose="regen-scratch", bound_kind="until", bound_ref=PAST)
    _register(store, _make(root, "reg-future", (5,), age=50), purpose="future-scratch", bound_kind="until", bound_ref=FUTURE)
    _make(root, "fam-a-1", (100, 250), age=3600)
    _make(root, "stray-20261101-x", (7,), age=86400)
    (root / "afile.txt").write_text("not a directory", encoding="utf-8")
    outside = _make(base, f"{name}-outside", (9,))
    (root / "link-to-outside").symlink_to(outside, target_is_directory=True)
    (root / ".work_folders").mkdir()
    return root


def _case_w1_classes(base: Path) -> None:
    print("W1: the classes of one root")
    store = _store()
    root = _w1_root(base, store)
    result = _pass(store, [{"path": str(root), "families": FAMILY}], apply=True)
    expected = {"reg-release": "kept", "reg-ended": "ended", "reg-future": "kept", "fam-a-1": "adopted", "stray-20261101-x": "unresolved"}
    _check(_classes(result) == expected, "a file, a symlink and .work_folders are not listed; each directory has its one class")
    counts = result["counts"]
    _check((counts["listed"], counts["kept"], counts["ended"], counts["adopted"], counts["unresolved"]) == (5, 2, 1, 1, 1), "the counts add up to the five listed directories")
    _check(_directory(result, "fam-a-1")["bytes"] == 350 and counts["bytes"] == 10 + 350 + 5 + 350 + 7, "bytes are the exact sizes of the regular files, 100 and 250 giving 350")
    _check(_directory(result, "reg-ended")["age_seconds"] == 7200, "age is now minus the directory's own mtime")
    _check(_directory(result, "stray-20261101-x")["producer"] == "stray", "an unresolved directory is counted under its name's family label")
    _check(_directory(result, "reg-release")["producer"] == "release_run", "a registered directory's producer is its row's purpose")
    _check(_directory(result, "fam-a-1")["producer"] == "adopted:fam-a-", "an adopted directory's producer is adopted:<prefix>")
    _check(_directory(result, "reg-ended")["owner"] == "owner-x" and _directory(result, "reg-ended")["folder_id"].startswith("wkf-"), "a registered directory shows its folder id and owner")
    _check((root / "link-to-outside" / "f0.bin").exists(), "the symlink's target is untouched")
    _w1_writes(store, result)


def _w1_writes(store: RealShapeState, result: dict[str, Any]) -> None:
    rows = _rows(store)
    _check(result["applied"] is True and rows["reg-ended"]["state"] == "due", "applying closes the ended folder: open to due")
    adopted = rows["fam-a-1"]
    _check((adopted["purpose"], adopted["owner"], adopted["bound_kind"], adopted["harvest_kind"], adopted["state"]) == ("adopted:fam-a-", "fam-a-owner", "until", "evidence_copy", "open"), "applying adopts the family directory with its owner and the default harvest")
    _check(adopted["bound_ref"] == "2026-11-23T14:00:00+00:00", "the adopted end is now plus the ttl as an aware ISO-8601 instant")
    _check("stray-20261101-x" not in rows, "an unresolved directory gets no row")
    _check(rows["reg-release"]["state"] == "open" and rows["reg-future"]["state"] == "open", "a kept folder is not touched")


def _case_w2_dry_run(base: Path) -> None:
    print("W2: the dry run")
    store = _store()
    root = _w1_root(base, store, "dry")
    before = _written(store)
    result = _pass(store, [{"path": str(root), "families": FAMILY}])
    expected = {"reg-release": "kept", "reg-ended": "ended", "reg-future": "kept", "fam-a-1": "adopted", "stray-20261101-x": "unresolved"}
    _check(_classes(result) == expected and result["applied"] is False, "a dry run answers the same classes and says it applied nothing")
    _check(_written(store) == before and "fam-a-1" not in _rows(store), "a dry run writes no row and no event")
    _check(_rows(store)["reg-ended"]["state"] == "open", "a dry run leaves the ended folder open")


def _process_ref(pid: int, start: str, host: str) -> str:
    return json.dumps({"pid": pid, "start_time": start, "host": host}, sort_keys=True)


def _case_w3_process_bound(base: Path) -> None:
    print("W3: a process bound")
    store = _store()
    root = base / "w3"
    root.mkdir()
    started = "Mon Nov 23 09:00:00 2026"
    cases = {"reg-dead": (111, started, HOST), "reg-live": (222, started, HOST), "reg-remote": (333, started, "another-host"), "reg-unknown": (444, "unknown", HOST)}
    for name, (pid, start, host) in cases.items():
        _register(store, _make(root, name, (1,)), purpose="process-scratch", bound_kind="process", bound_ref=_process_ref(pid, start, host))
    ps = _Ps({111: "", 222: started})
    result = _pass(store, [{"path": str(root)}], process_start=ps)
    _check(_classes(result) == {"reg-dead": "ended", "reg-live": "kept", "reg-remote": "kept", "reg-unknown": "kept"}, "only this host with a dead pid is ended; a live pid, another host and an unknown start are kept")
    _check(ps.calls == [111, 222], "the process reader is asked only for this host's pids with a known start")
    restarted = _Ps({111: "Tue Nov 24 01:00:00 2026", 222: started})
    again = _pass(store, [{"path": str(root)}], process_start=restarted)
    _check(_classes(again)["reg-dead"] == "ended", "a pid that now has another start time is ended")


def _case_w3_unreadable_bound(base: Path) -> None:
    print("W3b: a bound that cannot be read is kept with an advisory")
    store = _store()
    root = base / "w3b"
    root.mkdir()
    refs = {"reg-garbage": ("until", "not-a-date"), "reg-naive": ("until", "2026-11-23T10:00:00"), "reg-badjson": ("process", "{nope"), "reg-other": ("release_run", "r9")}
    for name, (kind, ref) in refs.items():
        _register(store, _make(root, name, (1,)), purpose="p", bound_kind=kind, bound_ref=ref)
    result = _pass(store, [{"path": str(root)}], process_start=_Ps({}))
    _check(set(_classes(result).values()) == {"kept"}, "an unreadable or unknown bound is kept, never ended")
    codes = sorted(advisory["code"] for advisory in result["advisories"])
    _check(codes == ["bound_unreadable", "bound_unreadable", "bound_unreadable"], "each unreadable bound is one advisory; a release_run bound needs none")


def _case_w4_idempotence(base: Path) -> None:
    print("W4: a second pass finds nothing new")
    store = _store()
    root = _w1_root(base, store, "again")
    roots = [{"path": str(root), "families": FAMILY}]
    _pass(store, roots, apply=True)
    after_first = _written(store)
    second = _pass(store, roots, apply=True)
    _check((second["counts"]["adopted"], second["counts"]["ended"]) == (0, 0), "a second applying pass adopts 0 and ends 0")
    _check(_written(store) == after_first, "a second pass writes no row and no event")
    _check((_classes(second)["fam-a-1"], _directory(second, "fam-a-1")["producer"]) == ("kept", "adopted:fam-a-"), "the adopted directory is now kept under adopted:<prefix>")
    _check(_classes(second)["reg-ended"] == "kept", "the closed folder is kept: the sweep owns it")


def _five_dirs(base: Path, name: str, names: tuple[str, ...]) -> Path:
    root = base / name
    root.mkdir()
    for directory in names:
        _make(root, directory, (10,), age=60)
    return root


def _entry_key(entry: dict[str, Any]) -> tuple[str, str, str]:
    return entry["root"], entry["class"], entry["producer"]


def _case_w5_budget_and_resume(base: Path) -> None:
    print("W5: budget and resume")
    first = _five_dirs(base, "w5a", ("alpha-1", "bravo-2", "charlie-3"))
    second = _five_dirs(base, "w5b", ("delta-4", "echo-5"))
    roots = [{"path": str(second)}, {"path": str(first)}]
    store = _store()
    unbounded = _pass(store, roots)
    visited: list[str] = []
    resume = ""
    result: dict[str, Any] = {}
    for _ in range(10):
        result = _pass(store, roots, resume=resume, budget=4, clock=_StepClock(1.0))
        visited.extend(Path(entry["path"]).name for entry in result["directories"])
        resume = result["resume"]
        if result["complete"]:
            break
    _check(visited == ["alpha-1", "bravo-2", "charlie-3", "delta-4", "echo-5"], "the passes visit every directory exactly once, roots in sorted path order")
    _check(json.loads(_pass(store, roots, budget=4, clock=_StepClock(1.0))["resume"])["after"] == [str(first), "bravo-2"], "a spent budget answers the position of the last directory it finished")
    _check(result["complete"] is True and sorted(result["entries"], key=_entry_key) == sorted(unbounded["entries"], key=_entry_key), "the last pass's entries equal those of one unbounded pass")
    restarted = _pass(store, roots, resume=result["resume"])
    _check(restarted["counts"]["listed"] == 5 and restarted["entries"] == unbounded["entries"], "a pass given a complete resume starts a new cycle: nothing is doubled")
    text = json.loads(result["resume"])
    _check((text["v"], text["after"], text["complete"]) == (1, None, True), "the resume text is v1 and a complete cycle has no position")


def _case_w5_partial_pass(base: Path) -> None:
    print("W5b: a partial pass answers its own state")
    root = _five_dirs(base, "w5c", ("alpha-1", "bravo-2", "charlie-3"))
    store = _store()
    result = _pass(store, [{"path": str(root)}], budget=4, clock=_StepClock(1.0))
    _check((result["complete"], result["counts"]["listed"]) == (False, 2), "a budget spent after two directories lists two and is not complete")
    _check(not [a for a in result["advisories"] if a["code"] != "bytes_unmeasured"], "an unfinished pass is an advisory state, not a refusal")
    cut = _pass(store, [{"path": str(root)}], budget=3, clock=_StepClock(1.0))
    _check(list(_classes(cut)) == ["alpha-1"] and json.loads(cut["resume"])["after"] == [str(root), "alpha-1"], "a directory whose bytes walk is cut by the budget is not recorded: the next pass starts with it")
    cycle = json.loads(result["resume"])
    _check([entry["count"] for entry in cycle["cycle"]] == [1, 1] and cycle["cycle_started_at"] == NOW.isoformat(), "the cycle so far is in the resume text with its start")


def _case_w6_progress(base: Path) -> None:
    print("W6: every pass moves forward")
    root = _five_dirs(base, "w6", ("alpha-1", "bravo-2", "charlie-3"))
    store = _store()
    resume = ""
    seen: list[str] = []
    result: dict[str, Any] = {}
    for _ in range(5):
        result = _pass(store, [{"path": str(root)}], resume=resume, budget=1, clock=_StepClock(100.0))
        seen.extend(Path(entry["path"]).name for entry in result["directories"])
        _check(result["counts"]["listed"] == 1, "a clock already past the budget still records exactly one directory")
        resume = result["resume"]
        if result["complete"]:
            break
    _check(seen == ["alpha-1", "bravo-2", "charlie-3"], "each pass moves the position, so the walk finishes")
    _check(result["directories"][0]["bytes"] == 0 and [a["code"] for a in result["advisories"]] == ["bytes_unmeasured"], "the first directory is recorded with the bytes it reached and an advisory")
    big = _make(base / "w6big", "big-1", (10,) * 8)
    capped = _pass(store, [{"path": str(big.parent)}], max_entries=3)
    _check(capped["directories"][0]["bytes"] == 30, "a tree larger than max_entries gives the bytes of the entries it reached")
    _check([(a["code"], a["path"]) for a in capped["advisories"]] == [("bytes_unmeasured", str(big))], "and the advisory bytes_unmeasured names the directory")
    exact = _pass(store, [{"path": str(big.parent)}], max_entries=8)
    _check(exact["directories"][0]["bytes"] == 80 and not exact["advisories"], "a tree of exactly max_entries entries is measured whole")


def _case_w7_never_deletes(base: Path) -> None:
    print("W7: the walk never deletes")
    store = _store()
    root = _w1_root(base, store, "keep")
    before = _tree(base)
    for apply in (False, True, True):
        _pass(store, [{"path": str(root), "families": FAMILY}], apply=apply, now=NOW + timedelta(days=30))
    _check(_tree(base) == before, "after every pass everything that existed still exists")
    _check_w7_source()


def _source_names() -> tuple[set[str], set[str]]:
    """The attribute and plain names the walk module uses, and the top-level packages it imports."""
    tree = ast.parse(Path(work_root_walk.__file__).read_text(encoding="utf-8"))
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)} | {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    return attributes, _imported_packages(tree)


def _imported_packages(tree: ast.AST) -> set[str]:
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    return imported | {(node.module or "").split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}


def _check_w7_source() -> None:
    attributes, imported = _source_names()
    _check(not attributes & FORBIDDEN_ATTRIBUTES, "the module has no removal, rename or replace call")
    _check("shutil" not in imported and not attributes & FORBIDDEN_NAMES, "it imports no shutil and names no deleting or harvesting record operation")
    used = {name for name in attributes if name in {"list_folders", "open_folder", "close", "correct", "reopen", "restore", "history"}}
    _check(used == {"list_folders", "open_folder", "close"}, "of the record operations it uses list_folders, open_folder and close only")


def _case_w8_walk_then_sweep(base: Path) -> None:
    print("W8: walk then sweep")
    store = _store()
    root = _w1_root(base, store, "sweep")
    regen = _make(root, "fam-r-1", (20,), age=10)
    roots = [{"path": str(root), "families": {**FAMILY, "fam-r-": {"owner": "regen-owner", "ttl_seconds": 3600, "harvest": "regenerable"}}}]
    _pass(store, roots, apply=True)
    later = NOW + timedelta(seconds=7201)
    _pass(store, roots, apply=True, now=later)
    result = work_folder_sweep.sweep(store, apply=True, now=later)
    removed = sorted(Path(entry["path"]).name for entry in result["candidates"] if entry["outcome"] == "deleted")
    _check(removed == ["fam-r-1", "reg-ended", "reg-future"], "the sweep removes exactly the regenerable folders the walk ended")
    _check(not regen.exists() and not (root / "reg-ended").exists(), "those directories are gone")
    _check_w8_after(store, root, roots, result, later)


def _check_w8_after(store: Any, root: Path, roots: list[dict[str, Any]], result: work_folder_sweep.SweepResult, later: datetime) -> None:
    survivors = sorted(child.name for child in root.iterdir() if child.is_dir() and not child.is_symlink() and child.name != ".work_folders")
    _check(survivors == ["fam-a-1", "reg-release", "stray-20261101-x"], "no other directory was removed")
    _check((root / "fam-a-1").exists() and any(a["code"] == "awaiting_harvest_receipt" and a["path"].endswith("fam-a-1") for a in result["advisories"]), "an adopted evidence_copy folder is closed and kept awaiting its harvest receipt")
    third = _pass(store, roots, apply=True, now=later)
    _check((third["counts"]["adopted"], third["counts"]["ended"]) == (0, 0) and "fam-r-1" not in _classes(third), "the next walk lists nothing for the removed folder and adopts nothing")


def _case_w9_identity(base: Path) -> None:
    print("W9: identity")
    store = _store()
    root = base / "w9id"
    root.mkdir()
    path = _make(root, "reused-1", (5,), age=10)
    row = _register(store, path, purpose="p", bound_kind="until", bound_ref=PAST)
    os.rename(path, base / "w9-moved")
    path.mkdir()
    written = _written(store)
    result = _pass(store, [{"path": str(root)}], apply=True)
    entry = _directory(result, "reused-1")
    _check((entry["class"], entry["reason"], entry["producer"]) == ("unresolved", "identity_changed", "reused"), "a registered path whose directory changed is unresolved with reason identity_changed")
    _check(_written(store) == written and _rows(store)["reused-1"]["version"] == row["version"], "and its row is never closed")


def _case_w9_roots(base: Path) -> None:
    print("W9: roots")
    good = _five_dirs(base, "w9good", ("alpha-1",))
    real = base / "w9real"
    real.mkdir()
    link = base / "w9link"
    link.symlink_to(real, target_is_directory=True)
    store = _store()
    relative = ""
    try:
        work_root_walk.parse_input([{"path": "relative/root"}], 30, "")
    except records.InvalidFieldError as error:
        relative = error.code
    _check(relative == "invalid_field", "a root that is relative is refused")
    roots = [{"path": str(base / "w9-missing")}, {"path": str(link)}, {"path": "/"}, {"path": str(good)}, {"path": str(good)}]
    result = _pass(store, roots)
    invalid = sorted(a["path"] for a in result["advisories"] if a["code"] == "root_invalid")
    _check(invalid == sorted([str(base / "w9-missing"), str(link), "/"]), "a missing root, a symlink and / are the advisory root_invalid")
    _check(_classes(result) == {"alpha-1": "unresolved"} and result["counts"]["listed"] == 1, "the other root is still walked, and a root given twice is walked once")
    nested = base / "w9nest"
    nested.mkdir()
    _make(nested, "outer-1", (1,))
    inner = _make(nested, "inner-root", ())
    _make(inner, "deep-2", (2,))
    both = _pass(store, [{"path": str(nested)}, {"path": str(inner)}])
    _check(sorted(_classes(both)) == ["deep-2", "outer-1"], "a child that is itself a configured root is not listed under its parent")


def _case_w10_cap(base: Path) -> None:
    print("W10: the caps")
    root = base / "w10"
    root.mkdir()
    for number in range(70):
        _make(root, f"prod{number:02d}-1", (number + 1,))
    store = _store()
    result = _pass(store, [{"path": str(root)}])
    entries = result["entries"]
    other = [entry for entry in entries if entry["producer"] == "(other)"]
    _check(len(entries) <= 60 and len(other) == 1, "70 distinct producers give at most 60 entries with one (other)")
    _check(sum(entry["count"] for entry in entries) == 70 and sum(entry["bytes"] for entry in entries) == sum(range(1, 71)), "the summed counts and bytes equal the uncapped sums")
    _check(other[0]["count"] == 11 and other[0]["bytes"] == sum(range(1, 12)), "the entries with the fewest bytes are the ones folded")
    _check(entries == sorted(entries, key=_entry_key), "entries are sorted by root, class and producer")
    many = base / "w10many"
    many.mkdir()
    for number in range(505):
        (many / f"d{number:03d}-1").mkdir()
    listed = _pass(store, [{"path": str(many)}])
    _check((len(listed["directories"]), listed["directories_omitted"], listed["counts"]["listed"]) == (500, 5, 505), "directories holds at most 500 and counts the rest")
    _check(len(result["resume"]) < 12000, "a 60-entry receipt fits one action line")


def _case_w11_label() -> None:
    print("W11: the producer label")
    label = work_root_walk.producer_label
    _check(label("Seat-Main-Review-R74D1P5Actor-20261120-17c1efac") == "Seat-Main-Review", "a run id and a date are cut off")
    _check(label("campaign-store-prune") == "campaign-store-prune", "a name with no digit stays whole")
    _check(label("roots-walk--lsn-8e73c28aaa2c") == "roots-walk" and label("x-y--agi-123abc") == "x-y", "a name with --lsn- or --agi- is cut there")
    _check(label("a-b-c-d-e") == "a-b-c", "at most three segments")
    _check(label("stray-20261101-x") == "stray", "a date segment ends the label after the name before it")


def _verb_roots(base: Path, name: str = "w12") -> Path:
    root = base / name
    root.mkdir()
    _make(root, "stray-20261101-x", (3,))
    _make(root, "fam-a-1", (4,))
    return root


def _refused(answer: dict[str, Any], code: str) -> bool:
    return (answer.get("action_status"), (answer.get("data") or {}).get("error_code"), str(answer.get("error", "")).startswith(code)) == ("error", code, True)


def _case_w12_verb(base: Path) -> None:
    print("W12: the verb")
    store = _store()
    service = _service(store)
    root = _verb_roots(base)
    answer = service.walk_work_roots(roots=[{"path": str(root), "families": FAMILY}])
    declared = set(LifecycleManagementAPI.walk_work_roots._service_interface_metadata.return_value_schema.properties)  # type: ignore[attr-defined]  # noqa: SLF001
    _check(answer["action_status"] == "completed" and set(answer["data"]) == declared, "the answer's keys are exactly the declared return keys")
    _check(answer["data"]["applied"] is False and _written(store) == (0, 0), "apply defaults to false and writes nothing")
    _check(answer["data"]["counts"]["adopted"] == 1 and answer["data"]["counts"]["unresolved"] == 1, "a default pass classes the directories")
    applied = service.walk_work_roots(roots=[{"path": str(root), "families": FAMILY}], apply=True, budget_seconds=10)
    _check(applied["data"]["applied"] is True and "fam-a-1" in _rows(store), "apply true writes the adoption")
    _check(_resume_round_trips(service, root), "the answered resume is accepted back")


def _resume_round_trips(service: LifecycleManagementService, root: Path) -> bool:
    first = service.walk_work_roots(roots=[{"path": str(root)}])["data"]["resume"]
    return service.walk_work_roots(roots=[{"path": str(root)}], resume=first)["action_status"] == "completed"


def _case_w12_refusals(base: Path) -> None:
    print("W12: refusals come first and are invalid_field")
    store = _store(_CountingStore)
    service = _service(store)
    root = _verb_roots(base, "w12-refusals")
    good: dict[str, Any] = {"path": str(root)}
    family: Callable[..., dict[str, Any]] = lambda **change: {"path": str(root), "families": {"p-": {"owner": "o", "ttl_seconds": 3600, **change}}}  # noqa: E731
    bad_resume = json.dumps({"v": 2, "after": None, "complete": True, "cycle_started_at": NOW.isoformat(), "cycle": []})
    cases: list[tuple[str, dict[str, Any]]] = [
        ("roots not a list", {"roots": "x"}),
        ("a root that is not an object", {"roots": ["x"]}),
        ("a root without a path", {"roots": [{"families": {}}]}),
        ("a path that is not absolute", {"roots": [{"path": "rel/x"}]}),
        ("a blank prefix", {"roots": [{"path": str(root), "families": {" ": {"owner": "o", "ttl_seconds": 3600}}}]}),
        ("a blank owner", {"roots": [family(owner=" ")]}),
        ("a ttl below 3600", {"roots": [family(ttl_seconds=3599)]}),
        ("a ttl that is not an integer", {"roots": [family(ttl_seconds="3600")]}),
        ("an unknown harvest", {"roots": [family(harvest="shred")]}),
        ("budget 0", {"roots": [good], "budget_seconds": 0}),
        ("budget 301", {"roots": [good], "budget_seconds": 301}),
        ("a resume that is not JSON", {"roots": [good], "resume": "garbage"}),
        ("a resume that is not this verb's text", {"roots": [good], "resume": bad_resume}),
    ]
    for label, arguments in cases:
        _check(_refused(service.walk_work_roots(**arguments), "invalid_field"), f"{label} is refused invalid_field")
    _check(store.reads == 0 and _written(store) == (0, 0), "no refusal read or wrote the store")
    _check(_refused(_service(None).walk_work_roots(roots=[good]), "state_service_unavailable"), "no store is state_service_unavailable, not an empty answer")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="work-root-walk-smoke-") as raw:
        base = Path(raw).resolve()
        _case_w1_classes(base)
        _case_w2_dry_run(base)
        _case_w3_process_bound(base)
        _case_w3_unreadable_bound(base)
        _case_w4_idempotence(base)
        _case_w5_budget_and_resume(base)
        _case_w5_partial_pass(base)
        _case_w6_progress(base)
        _case_w7_never_deletes(base)
        _case_w8_walk_then_sweep(base)
        _case_w9_identity(base)
        _case_w9_roots(base)
        _case_w10_cap(base)
        _case_w11_label()
        _case_w12_verb(base)
        _case_w12_refusals(base)
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
