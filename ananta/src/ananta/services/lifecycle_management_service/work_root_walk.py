"""The solet's walk of its own work roots.

The hourly sweep acts on ``work_folder`` rows only, so a directory nobody
registered has no owner and no end. One pass of this walk lists the child
directories (depth 1) of each configured root, in path order and then name
order, and puts every one in exactly one class:

- ``kept``: a live row exists and is not due to end (the sweep owns a due,
  harvested or retired row; an open row whose bound has not ended is its
  creator's), or any other bound kind, which its creator ends;
- ``ended``: an open row of this very directory (same dev and ino) whose bound
  has ended: an ``until`` instant that is not after now, or a ``process`` bound
  naming this host whose pid is gone or has another start time. An applying
  pass closes it (open to due) and nothing else; the sweep removes it later;
- ``adopted``: no live row, and a family prefix configured for the root matches
  the name (longest prefix wins). An applying pass opens a row for it with the
  family's owner and an ``until`` bound of now plus the family's ttl, so the
  directory has an owner and an end;
- ``unresolved``: everything else, counted per producer (the lane-family label
  of the name) and never written.

Deletion is not here. The module has no removal call and no import of
``shutil``; of the record operations it uses ``list_folders``, ``open_folder``
and ``close`` only, so a directory leaves the disk only after it is a
registered folder of this solet whose end has passed, through the sweep and its
own checks. A dry run (``apply`` false) classes the same and writes nothing.

Lifecycle: the walk creates a row (adopt) and moves one (close) through the
store's own compare-and-set operations, each with its event; it adds no object
of its own. Reversal of either is the store's ``reopen``, ``retire`` and
``correct`` through ``transition_work_folder``. The only state the walk keeps is
the ``resume`` text it answers, which the duty stores on its append-only pass row.

A pass is bounded in time. When the budget is spent it stops and answers its
position (root, name) with ``complete`` false: an advisory state, never a
refusal. The next pass continues after that position, and the cycle (the sum of
the passes since a complete one) is carried in the ``resume`` text. Every pass
records at least its first directory, so every pass moves forward.
"""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypedDict, cast

from ananta.services.lifecycle_management_service import work_folder_records as records
from ananta.services.lifecycle_management_service.work_folder_schema import (
    COL_BOUND_KIND,
    COL_BOUND_REF,
    COL_DEV,
    COL_FOLDER_ID,
    COL_INO,
    COL_OWNER,
    COL_PATH,
    COL_PURPOSE,
    COL_STATE,
    COL_VERSION,
    HARVEST_EVIDENCE_COPY,
    HARVEST_KINDS,
    STATE_DUE,
    STATE_HARVESTED,
    STATE_OPEN,
    STATE_RETIRED,
)

DEFAULT_BUDGET_SECONDS = 30
MIN_BUDGET_SECONDS = 1
MAX_BUDGET_SECONDS = 300
MIN_TTL_SECONDS = 3600
MAX_TREE_ENTRIES = 200_000
ENTRY_CAP = 60
DIRECTORY_CAP = 500
OTHER_PRODUCER = "(other)"
ADOPTED_PREFIX = "adopted:"
RESUME_VERSION = 1
WALK_ACTOR = records.Actor(instance="work-root-walk")

CLASS_KEPT = "kept"
CLASS_ENDED = "ended"
CLASS_ADOPTED = "adopted"
CLASS_UNRESOLVED = "unresolved"
CLASSES = (CLASS_KEPT, CLASS_ENDED, CLASS_ADOPTED, CLASS_UNRESOLVED)

_CLOCK_EVERY = 256
_LIVE_STATES = (STATE_OPEN, STATE_DUE, STATE_HARVESTED, STATE_RETIRED)
_LANE_SEPARATOR = re.compile(r"--(?:lsn|agi)-")
_FAMILY_WORDS = 3
_NOT_RESUME = "resume must be empty or the text this verb answered"
_STOPPED = {
    "budget": "the time budget ran out while measuring; the bytes are those reached",
    "entries": f"the tree holds more than {MAX_TREE_ENTRIES} entries; the bytes are those of the entries reached",
    "unreadable": "some entries could not be read; the bytes are those reached",
}

Entry = TypedDict("Entry", {"root": str, "producer": str, "class": str, "count": int, "bytes": int, "oldest_age_seconds": int})
Advisory = dict[str, str]
Position = tuple[str, str]
_Key = tuple[str, str, str]


class WalkResult(TypedDict):
    """What one pass found and did."""

    applied: bool
    complete: bool
    resume: str
    counts: dict[str, int]
    entries: list[Entry]
    directories: list[dict[str, object]]
    directories_omitted: int
    advisories: list[Advisory]
    elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class Family:
    """What a directory of one name prefix is adopted as."""

    owner: str
    ttl_seconds: int
    harvest: str


@dataclass(frozen=True, slots=True)
class Root:
    """One configured root; ``families`` is ordered longest prefix first."""

    path: str
    families: tuple[tuple[str, Family], ...]


@dataclass(frozen=True, slots=True)
class Cycle:
    """The walk so far: where it started, where it stopped and what it counted."""

    started_at: str
    after: Position | None
    entries: tuple[Entry, ...]


@dataclass(frozen=True, slots=True)
class WalkInput:
    """The parsed arguments of a pass; ``resume`` is None when a new cycle starts."""

    roots: tuple[Root, ...]
    resume: Cycle | None


@dataclass(frozen=True, slots=True)
class _Verdict:
    cls: str
    producer: str
    folder_id: str = ""
    owner: str = ""
    reason: str = ""


def _refuse(message: str) -> records.InvalidFieldError:
    return records.InvalidFieldError(message)


def _family(prefix: object, raw: object) -> tuple[str, Family]:
    if not isinstance(prefix, str) or not prefix.strip():
        raise _refuse("a family prefix must be non-blank text")
    if not isinstance(raw, Mapping):
        raise _refuse(f"family {prefix!r} must be an object with owner, ttl_seconds and optional harvest")
    item = cast("Mapping[str, object]", raw)
    owner, ttl, harvest = item.get("owner"), item.get("ttl_seconds"), item.get("harvest", HARVEST_EVIDENCE_COPY)
    if not isinstance(owner, str) or not owner.strip():
        raise _refuse(f"family {prefix!r} needs a non-blank owner")
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < MIN_TTL_SECONDS:
        raise _refuse(f"family {prefix!r} needs an integer ttl_seconds of at least {MIN_TTL_SECONDS}")
    if harvest not in HARVEST_KINDS:
        raise _refuse(f"family {prefix!r} harvest must be one of {HARVEST_KINDS}, got {harvest!r}")
    return prefix, Family(owner=owner, ttl_seconds=ttl, harvest=str(harvest))


def _root(raw: object) -> Root:
    if not isinstance(raw, Mapping):
        raise _refuse("each root must be an object with an absolute path and optional families")
    item = cast("Mapping[str, object]", raw)
    path, families = item.get("path"), item.get("families", {})
    if not isinstance(path, str) or not os.path.isabs(path):
        raise _refuse(f"a root path must be absolute, got {path!r}")
    if not isinstance(families, Mapping):
        raise _refuse(f"families of {path} must be an object of prefix to family")
    parsed = [_family(prefix, value) for prefix, value in cast("Mapping[object, object]", families).items()]
    return Root(path=path, families=tuple(sorted(parsed, key=lambda pair: (-len(pair[0]), pair[0]))))


def parse_roots(raw: object) -> tuple[Root, ...]:
    """The roots in sorted path order; a root named twice is kept once (its first spelling of families)."""
    if not isinstance(raw, list):
        raise _refuse("roots must be a list of objects")
    unique: dict[str, Root] = {}
    for item in cast("list[object]", raw):
        parsed = _root(item)
        unique.setdefault(parsed.path, parsed)
    return tuple(sorted(unique.values(), key=lambda root: root.path))


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _refuse(_NOT_RESUME)
    return value


def _entry(raw: object) -> Entry:
    if not isinstance(raw, Mapping):
        raise _refuse(_NOT_RESUME)
    item = cast("Mapping[str, object]", raw)
    root, producer, cls = item.get("root"), item.get("producer"), item.get("class")
    if not isinstance(root, str) or not isinstance(producer, str) or cls not in CLASSES:
        raise _refuse(_NOT_RESUME)
    return {"root": root, "producer": producer, "class": str(cls), "count": _count(item.get("count")), "bytes": _count(item.get("bytes")), "oldest_age_seconds": _count(item.get("oldest_age_seconds"))}


def _position(raw: object) -> Position | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or len(cast("list[object]", raw)) != 2:
        raise _refuse(_NOT_RESUME)
    root, name = cast("list[object]", raw)
    if not isinstance(root, str) or not isinstance(name, str):
        raise _refuse(_NOT_RESUME)
    return root, name


def _json_object(text: str) -> dict[str, object] | None:
    try:
        data: object = json.loads(text)
    except ValueError:
        return None
    return cast("dict[str, object]", data) if isinstance(data, dict) else None


def _started_at(value: object) -> str:
    if not isinstance(value, str):
        raise _refuse(_NOT_RESUME)
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise _refuse(_NOT_RESUME) from None
    return value


def parse_resume(text: object) -> Cycle | None:
    """The cycle an earlier pass answered, or None for an empty or complete one (a new cycle starts)."""
    if text == "":
        return None
    item = _json_object(text) if isinstance(text, str) else None
    if item is None:
        raise _refuse(_NOT_RESUME)
    cycle, complete = item.get("cycle"), item.get("complete")
    if item.get("v") != RESUME_VERSION or not isinstance(complete, bool) or not isinstance(cycle, list):
        raise _refuse(_NOT_RESUME)
    parsed = Cycle(started_at=_started_at(item.get("cycle_started_at")), after=_position(item.get("after")), entries=tuple(_entry(entry) for entry in cast("list[object]", cycle)))
    return None if complete else parsed


def parse_input(roots: object, budget_seconds: object, resume: object) -> WalkInput:
    """Check every argument before anything is read; a bad one raises ``invalid_field``."""
    if isinstance(budget_seconds, bool) or not isinstance(budget_seconds, int) or not MIN_BUDGET_SECONDS <= budget_seconds <= MAX_BUDGET_SECONDS:
        raise _refuse(f"budget_seconds must be an integer from {MIN_BUDGET_SECONDS} to {MAX_BUDGET_SECONDS}, got {budget_seconds!r}")
    return WalkInput(roots=parse_roots(roots), resume=parse_resume(resume))


def producer_label(name: str) -> str:
    """The producer a directory name belongs to: the name up to the first ``--lsn-`` or ``--agi-``, cut at the
    first dash-separated segment after the first that holds a digit (a run, round or date), at most three
    words. This is the lane-family rule of the worktree duty, restated because a service cannot import a
    plugin: ``Seat-Main-Review-R74D1P5Actor-20261120-17c1efac`` is ``Seat-Main-Review`` and
    ``campaign-store-prune`` stays whole."""
    segments = _LANE_SEPARATOR.split(name)[0].split("-")
    for index, segment in enumerate(segments):
        if index and any(char.isdigit() for char in segment):
            segments = segments[:index]
            break
    return "-".join(segments[:_FAMILY_WORDS]) or name


def process_start_text(pid: int) -> str | None:
    """What ``ps`` prints as the start of a process: empty when there is none, None when it could not be asked."""
    try:
        done = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, check=False, timeout=5)  # noqa: S607 — the same call the creators use to bind a process
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip()


def _root_problem(path: str) -> str:
    """Why a root cannot be walked, or empty text when it can."""
    if os.path.dirname(path) == path:
        return "is the filesystem root"
    if os.path.realpath(path) != path:
        return "is not its own real path (a symlink, or a spelling that differs)"
    try:
        info = os.lstat(path)
    except OSError as error:
        return f"cannot be read: {error}"
    return "" if stat.S_ISDIR(info.st_mode) else "is not a directory"


class _Meter:
    """Bytes of the regular files below one directory by lstat, following no symlink."""

    def __init__(self, spent: Callable[[], bool], max_entries: int) -> None:
        self._spent = spent
        self._max = max_entries
        self._size = 0
        self._seen = 0
        self._unreadable = False

    def measure(self, path: str) -> tuple[int, str]:
        """``(bytes, stopped)``: ``stopped`` is empty when the whole tree was read."""
        pending = [path]
        while pending:
            stop = self._scan(pending.pop(), pending)
            if stop:
                return self._size, stop
        return self._size, "unreadable" if self._unreadable else ""

    def _scan(self, directory: str, pending: list[str]) -> str:
        try:
            with os.scandir(directory) as scan:
                for entry in scan:
                    stop = self._stop()
                    if stop:
                        return stop
                    self._seen += 1
                    self._take(entry, pending)
        except OSError:
            self._unreadable = True
        return ""

    def _stop(self) -> str:
        if self._seen >= self._max:
            return "entries"
        return "budget" if self._seen % _CLOCK_EVERY == 0 and self._spent() else ""

    def _take(self, entry: os.DirEntry[str], pending: list[str]) -> None:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            self._unreadable = True
            return
        if stat.S_ISREG(info.st_mode):
            self._size += info.st_size
        elif stat.S_ISDIR(info.st_mode):
            pending.append(entry.path)


def _rows_by_path(store: records.WorkFolderStore, root_path: str) -> dict[str, records.Row]:
    """The live rows whose parent is the root, one paged read."""
    rows: dict[str, records.Row] = {}
    after: records.Cursor | None = None
    while True:
        page = records.list_folders(store, parent_dir=root_path, state=_LIVE_STATES, limit=records.MAX_PAGE_LIMIT, after=after)
        rows.update({str(row[COL_PATH]): row for row in page.rows})
        if page.next_after is None:
            return rows
        after = page.next_after


def _family_for(root: Root, name: str) -> tuple[str, Family] | None:
    return next(((prefix, family) for prefix, family in root.families if name.startswith(prefix)), None)


def _until_ended(reference: str, now: datetime) -> bool | None:
    try:
        instant = datetime.fromisoformat(reference)
    except ValueError:
        return None
    return None if instant.tzinfo is None else instant <= now


def _process_binding(reference: str) -> tuple[int, str, str] | None:
    """``(pid, start_time, host)`` of a process bound, or None when the text is not one."""
    item = _json_object(reference)
    if item is None:
        return None
    pid, start, host = item.get("pid"), item.get("start_time"), item.get("host")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1:
        return None
    return (pid, start, host) if isinstance(start, str) and isinstance(host, str) else None


def _verdict_of(row: records.Row, cls: str, reason: str = "") -> _Verdict:
    return _Verdict(cls, str(row[COL_PURPOSE]) or "unattributed", str(row[COL_FOLDER_ID]), str(row[COL_OWNER]), reason)


class _Walk:
    """One pass: its clock, its tallies and its writes."""

    def __init__(self, store: records.WorkFolderStore, *, apply: bool, now: datetime, deadline: float, clock: Callable[[], float], process_start: Callable[[int], str | None], max_entries: int, configured: frozenset[str]) -> None:
        self._store = store
        self._apply = apply
        self._now = now
        self._deadline = deadline
        self._clock = clock
        self._process_start = process_start
        self._max_entries = max_entries
        self._configured = configured
        self._rows: dict[str, dict[str, records.Row]] = {}
        self.tally: dict[_Key, Entry] = {}
        self.directories: list[dict[str, object]] = []
        self.counts: dict[str, int] = dict.fromkeys(("listed", *CLASSES, "bytes"), 0)
        self.advisories: list[Advisory] = []
        self.last: Position | None = None

    def spent(self) -> bool:
        return self._clock() >= self._deadline

    def advise(self, code: str, message: str, path: str) -> None:
        self.advisories.append({"code": code, "message": message, "path": path})

    def plan(self, roots: Sequence[Root], after: Position | None) -> list[tuple[Root, str]]:
        """The directories to visit, roots in path order and names in name order, after the resume position."""
        work: list[tuple[Root, str]] = []
        for root in roots:
            problem = _root_problem(root.path)
            if problem:
                self.advise("root_invalid", f"{root.path} {problem}; it was not walked", root.path)
            elif after is None or root.path >= after[0]:
                names = self._child_names(root)
                work.extend((root, name) for name in names if after is None or root.path != after[0] or name > after[1])
        return work

    def _child_names(self, root: Root) -> list[str]:
        try:
            with os.scandir(root.path) as scan:
                return sorted(entry.name for entry in scan if self._listable(entry))
        except OSError as error:
            self.advise("root_unreadable", f"{root.path} cannot be listed: {error}", root.path)
            return []

    def _listable(self, entry: os.DirEntry[str]) -> bool:
        try:
            return not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False) and entry.path not in self._configured
        except OSError:
            return False

    def run(self, work: Sequence[tuple[Root, str]]) -> bool:
        """Visit the directories until the budget is spent; True when every one was visited."""
        for index, (root, name) in enumerate(work):
            if not self._step(root, name, first=index == 0):
                return False
            self.last = (root.path, name)
            if index + 1 < len(work) and self.spent():
                return False
        return True

    def _step(self, root: Root, name: str, *, first: bool) -> bool:
        """Record one directory; False when the budget cut its bytes walk and it is left for the next pass."""
        path = os.path.join(root.path, name)
        try:
            info = os.lstat(path)
        except OSError as error:
            self.advise("directory_unreadable", f"{path} cannot be read: {error}", path)
            return True
        if not stat.S_ISDIR(info.st_mode):
            return True
        size, stopped = _Meter(self.spent, self._max_entries).measure(path)
        if stopped == "budget" and not first:
            return False
        if stopped:
            self.advise("bytes_unmeasured", _STOPPED[stopped], path)
        verdict = self._verdict(root, name, path, info)
        self._record(root.path, path, verdict, size, max(0, int(self._now.timestamp() - info.st_mtime)))
        return True

    def _verdict(self, root: Root, name: str, path: str, info: os.stat_result) -> _Verdict:
        if root.path not in self._rows:
            self._rows[root.path] = _rows_by_path(self._store, root.path)
        row = self._rows[root.path].get(path)
        return self._unregistered(root, name, path) if row is None else self._registered(row, name, info)

    def _registered(self, row: records.Row, name: str, info: os.stat_result) -> _Verdict:
        if (str(info.st_dev), str(info.st_ino)) != (str(row[COL_DEV]), str(row[COL_INO])):
            return _Verdict(CLASS_UNRESOLVED, producer_label(name), str(row[COL_FOLDER_ID]), str(row[COL_OWNER]), "identity_changed")
        if row[COL_STATE] == STATE_OPEN and self._bound_ended(row):
            return self._end(row)
        return _verdict_of(row, CLASS_KEPT)

    def _end(self, row: records.Row) -> _Verdict:
        if self._apply:
            try:
                records.close(self._store, folder_id=str(row[COL_FOLDER_ID]), expected_version=int(str(row[COL_VERSION])), actor=WALK_ACTOR, reason="the bound ended", recorded_at=self._now)
            except records.WorkFolderError as error:
                self.advise("row_moved", f"{error}; left for the next pass", str(row[COL_PATH]))
                return _verdict_of(row, CLASS_KEPT, "row_moved")
        return _verdict_of(row, CLASS_ENDED)

    def _bound_ended(self, row: records.Row) -> bool:
        kind, reference = str(row[COL_BOUND_KIND]), str(row[COL_BOUND_REF])
        if kind == "until":
            ended = _until_ended(reference, self._now)
        elif kind == "process":
            ended = self._process_ended(reference)
        else:
            return False
        if ended is None:
            self.advise("bound_unreadable", f"the {kind} bound {reference!r} cannot be read; the folder is kept", str(row[COL_PATH]))
            return False
        return ended

    def _process_ended(self, reference: str) -> bool | None:
        binding = _process_binding(reference)
        if binding is None:
            return None
        pid, start, host = binding
        if host != socket.gethostname() or start == "unknown":
            return False
        current = self._process_start(pid)
        return None if current is None else current != start

    def _unregistered(self, root: Root, name: str, path: str) -> _Verdict:
        match = _family_for(root, name)
        if match is None:
            return _Verdict(CLASS_UNRESOLVED, producer_label(name), reason="no_family")
        if os.path.realpath(path) != path:
            return _Verdict(CLASS_UNRESOLVED, producer_label(name), reason="not_canonical")
        prefix, family = match
        if not self._apply:
            return _Verdict(CLASS_ADOPTED, ADOPTED_PREFIX + prefix, owner=family.owner)
        return self._adopt(path, ADOPTED_PREFIX + prefix, family)

    def _adopt(self, path: str, purpose: str, family: Family) -> _Verdict:
        end = (self._now + timedelta(seconds=family.ttl_seconds)).astimezone(UTC).isoformat(timespec="seconds")
        try:
            row, created = records.open_folder(self._store, path=path, purpose=purpose, bound_kind="until", bound_ref=end, harvest_kind=family.harvest, owner=family.owner, actor=WALK_ACTOR, recorded_at=self._now)
        except records.InvalidPathError as error:
            self.advise("not_canonical", str(error), path)
            return _Verdict(CLASS_UNRESOLVED, producer_label(os.path.basename(path)), reason="not_canonical")
        return _verdict_of(row, CLASS_ADOPTED if created else CLASS_KEPT)

    def _record(self, root: str, path: str, verdict: _Verdict, size: int, age: int) -> None:
        self.counts["listed"] += 1
        self.counts[verdict.cls] += 1
        self.counts["bytes"] += size
        entry = self.tally.setdefault((root, verdict.cls, verdict.producer), _blank(root, verdict.cls, verdict.producer))
        _add(entry, 1, size, age)
        if len(self.directories) < DIRECTORY_CAP:
            self.directories.append({"path": path, "bytes": size, "age_seconds": age, "class": verdict.cls, "producer": verdict.producer, "folder_id": verdict.folder_id, "owner": verdict.owner, "reason": verdict.reason})


def _blank(root: str, cls: str, producer: str) -> Entry:
    return {"root": root, "producer": producer, "class": cls, "count": 0, "bytes": 0, "oldest_age_seconds": 0}


def _add(into: Entry, count: int, size: int, age: int) -> None:
    into["count"] += count
    into["bytes"] += size
    into["oldest_age_seconds"] = max(into["oldest_age_seconds"], age)


def _absorb(into: Entry, other: Entry) -> None:
    _add(into, other["count"], other["bytes"], other["oldest_age_seconds"])


def _entry_key(entry: Entry) -> _Key:
    return entry["root"], entry["class"], entry["producer"]


def _merge(prior: Sequence[Entry], tally: Mapping[_Key, Entry]) -> dict[_Key, Entry]:
    merged: dict[_Key, Entry] = {_entry_key(entry): cast("Entry", dict(entry)) for entry in prior}
    for key, entry in tally.items():
        _absorb(merged.setdefault(key, _blank(*key)), entry)
    return merged


def _smallest_foldable(entries: Mapping[_Key, Entry]) -> _Key | None:
    """The entry with the fewest bytes among those that share a (root, class) with another."""
    sizes = Counter(key[:2] for key in entries)
    candidates = [key for key in entries if key[2] != OTHER_PRODUCER and sizes[key[:2]] >= 2]
    return min(candidates, key=lambda key: (entries[key]["bytes"], entries[key]["count"], key), default=None)


def _capped(entries: dict[_Key, Entry]) -> list[Entry]:
    """At most ``ENTRY_CAP`` entries: the smallest of one (root, class) are summed into ``(other)``, totals exact."""
    while len(entries) > ENTRY_CAP:
        key = _smallest_foldable(entries)
        if key is None:
            break
        folded = entries.pop(key)
        other = (key[0], key[1], OTHER_PRODUCER)
        _absorb(entries.setdefault(other, _blank(*other)), folded)
    return sorted(entries.values(), key=_entry_key)


def _resume_text(after: Position | None, started_at: str, entries: list[Entry]) -> str:
    complete = after is None
    return json.dumps({"v": RESUME_VERSION, "after": None if after is None else list(after), "complete": complete, "cycle_started_at": started_at, "cycle": entries}, sort_keys=True, separators=(",", ":"))


def walk(
    store: records.WorkFolderStore,
    roots: Sequence[Root],
    *,
    apply: bool,
    now: datetime,
    budget_seconds: int,
    resume: Cycle | None,
    clock: Callable[[], float] = time.monotonic,
    process_start: Callable[[int], str | None] = process_start_text,
    max_entries: int = MAX_TREE_ENTRIES,
) -> WalkResult:
    """One pass over the roots; a dry run (``apply`` False) classes the same and writes nothing.

    ``clock`` and ``process_start`` are arguments so a test can set them exactly.
    """
    started = clock()
    run = _Walk(store, apply=apply, now=now, deadline=started + budget_seconds, clock=clock, process_start=process_start, max_entries=max_entries, configured=frozenset(root.path for root in roots))
    complete = run.run(run.plan(roots, None if resume is None else resume.after))
    entries = _capped(_merge(() if resume is None else resume.entries, run.tally))
    after = None if complete else run.last
    cycle_started = now.astimezone(UTC).isoformat() if resume is None else resume.started_at
    return {
        "applied": apply,
        "complete": complete,
        "resume": _resume_text(after, cycle_started, entries),
        "counts": run.counts,
        "entries": entries,
        "directories": run.directories,
        "directories_omitted": run.counts["listed"] - len(run.directories),
        "advisories": run.advisories,
        "elapsed_seconds": round(clock() - started, 3),
    }
