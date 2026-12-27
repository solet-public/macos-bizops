"""Recovery retention: canonical stdlib Python 3.11 recovery component.

Part of one shared engine; working_tree_recovery is its public facade.

A prune is one slice of a cycle over the folders of the store. It keeps its
place in prune_state.json, so a slice that is cut off loses at most the last
two seconds. A packet goes only when its own content is proven delivered. A
packet that stays has its plain file list compressed once it is a day old.
"""

from __future__ import annotations

import fcntl
import os
import stat
import sys
import time
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import custody_store as store
from recovery_git import Git
from recovery_lifecycle import purge
from recovery_metadata import read_json, write_json
from recovery_packets import Recovery
from recovery_types import _DIGEST, Json, RecoveryError

_STATE = "prune_state.json"
_SAVE_EVERY = 2.0
# A session still on an older version reads its own last save, and only a plain one.
_COMPRESS_AFTER = 86400.0
_UNREADABLE = (OSError, ValueError, KeyError, TypeError, RecoveryError, store.CustodyStoreError)


def _spent(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _file_size(path: Path) -> int:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    return info.st_size if stat.S_ISREG(info.st_mode) else 0


def _copied_bytes(recovery: Recovery, history: list[Json]) -> int:
    """Payloads that could not be linked to the pool are extra bytes of their own."""
    copies: set[tuple[str, str, str]] = set()
    for row in history:
        copies.update((row.get("folder_key", ""), row["save_id"], digest) for digest in row.get("copied_payloads") or ())
    root = recovery.root
    return sum(_file_size(root / "packets" / folder / save_id / "payload" / digest) + _file_size(root / "trash" / save_id / "payload" / digest) for folder, save_id, digest in copies)


def storage_bytes(recovery: Recovery, deadline: float | None = None) -> int | None:
    """Stored bytes without walking the hard links in payload folders.

    Answers None when the deadline passes first.
    """
    size = 0
    for directory, subdirs, files in os.walk(recovery.root, followlinks=False):
        subdirs[:] = [name for name in subdirs if name != "payload" and not (Path(directory) / name).is_symlink()]
        for index, name in enumerate(files):
            if index % 256 == 0 and _spent(deadline):
                return None
            size += _file_size(Path(directory) / name)
        if _spent(deadline):
            return None
    return size + _copied_bytes(recovery, recovery.history())


def _delivery_git(manifest: Json, deadline: float) -> Git | None:
    binding = manifest["binding"]
    folder = Path(binding["folder"])
    if folder.exists():
        return Git(folder, deadline)
    common = Path(binding["common_dir"])
    if not binding["common_dir"] or not common.is_dir():
        return None
    return Git(common, deadline, {"GIT_DIR": str(common)})


def _refs_delivered(git: Git, refs: list[Json]) -> bool:
    if not refs:
        return True
    stashes = set(git.text(["stash", "list", "--format=%H"]).splitlines())
    for reference in refs:
        if reference["kind"] == "stash" and reference["tip"] not in stashes:
            return False
        if reference["kind"] == "branch":
            tip = git.text(["rev-parse", "--verify", "-q", f"refs/heads/{reference['name']}"], allow=(0, 1, 128))
            if tip != reference["tip"]:
                return False
    return True


def _entry_delivered(entry: Json, answer: bytes) -> bool:
    if entry["mode"] is None:
        return answer.endswith(b" missing")
    fields = answer.split()
    return len(fields) == 3 and fields[:1] == [str(entry["oid"]).encode()]


def _tips(git: Git) -> list[str]:
    """The commits of HEAD and of every local branch, each once."""
    names = [git.text(["rev-parse", "--verify", "-q", "HEAD"], allow=(0, 1, 128)), *git.text(["for-each-ref", "--format=%(objectname)", "refs/heads/"]).splitlines()]
    return [tip for tip in dict.fromkeys(names) if tip]


def _paths_delivered(recovery: Recovery, git: Git, entries: list[Json]) -> bool:
    tips = _tips(git)
    # Too long a question is never asked, so the save stays: compare before building it.
    if not tips or len(entries) * len(tips) > recovery.limits.cap_files:
        return False
    requests = [(entry, tip) for entry in entries for tip in tips]
    request = b"".join(os.fsencode(f"{tip}:{entry['path']}") + b"\0" for entry, tip in requests)
    result = git.read(["cat-file", "--batch-check", "-Z"], request=request).split(b"\0")
    if len(result) != len(requests) + 1:
        return False
    satisfied = {id(entry) for (entry, _tip), raw in zip(requests, result[:-1], strict=True) if _entry_delivered(entry, raw)}
    return all(id(entry) in satisfied for entry in entries)


def delivered(recovery: Recovery, manifest: Json, deadline: float) -> bool:
    git = _delivery_git(manifest, deadline)
    if git is None:
        return False
    try:
        if not _refs_delivered(git, manifest["refs"]):
            return False
        entries = [entry for entry in manifest["entries"] if entry["layer"] in {"index", "worktree"}]
        return _paths_delivered(recovery, git, entries) if entries else True
    except (OSError, RecoveryError):
        return False


@dataclass(slots=True)
class _Rows:
    """What events.jsonl says about each packet."""

    saved: dict[str, float] = field(default_factory=dict)
    observed: dict[str, float] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)
    turns: dict[tuple[str, str], list[tuple[float, str]]] = field(default_factory=dict)

    def add(self, row: Json) -> None:
        action = row["action"]
        if action in {"save", "correct"}:
            packet_id, at = row["save_id"], float(row["at"])
            self.saved[packet_id] = max(at, self.saved.get(packet_id, 0.0))
            if row.get("trigger", "turn_end") == "turn_end":
                # A row with no session stands alone, so its packet stays protected.
                session = (row.get("folder_key", ""), row.get("session_key") or packet_id)
                self.turns.setdefault(session, []).append((at, packet_id))
        elif action == "delivered":
            self.observed[row["save_id"]] = float(row["at"])
        elif action == "unreadable":
            self.unreadable.add(row["save_id"])

    def protected(self, recovery: Recovery) -> set[str]:
        """The newest turn still present of every session, per folder."""
        protected: set[str] = set()
        for (folder, _session), turns in self.turns.items():
            for _at, packet_id in sorted(turns, reverse=True):
                if (recovery.root / "packets" / folder / packet_id).is_dir():
                    protected.add(packet_id)
                    break
        return protected


def _rows(history: list[Json]) -> _Rows:
    rows = _Rows()
    for row in history:
        rows.add(row)
    return rows


def _new_state() -> Json:
    return {"cycle_started": 0.0, "folder": "", "done": True, "after": None, "eligible": [], "trying": "", "tries": 0, "size": None, "size_at": 0.0, "cycle_ended": 0.0, "cycle_bytes": None}


def _optional_int(value: object) -> bool:
    return value is None or isinstance(value, int)


def _place(value: object) -> bool:
    return value is None or isinstance(value, list) and len(value) == 2


def _id_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


_SHAPE: dict[str, Callable[[object], bool]] = {
    "folder": lambda value: isinstance(value, str),
    "done": lambda value: isinstance(value, bool),
    "after": _place,
    "eligible": _id_list,
    "tries": lambda value: isinstance(value, int),
    "size": _optional_int,
    "cycle_bytes": _optional_int,
}


def load_state(recovery: Recovery) -> tuple[Json, str]:
    """The stored place of the cycle, or a new cycle with an advisory."""
    try:
        state = {**_new_state(), **read_json(recovery.root, _STATE)}
        if not all(fits(state[name]) for name, fits in _SHAPE.items()):
            raise RecoveryError("prune_state_invalid")
        return state, ""
    except (OSError, ValueError, RecoveryError, store.CustodyStoreError) as exc:
        print(f"[recovery] prune state unreadable; starting a new cycle: {exc}", file=sys.stderr)
        return _new_state(), "prune_state_unreadable"


def _names(recovery: Recovery, parts: tuple[str, ...]) -> list[str]:
    try:
        with ExitStack() as stack:
            return sorted(name for name in os.listdir(store.open_store_directory(recovery.root, parts, stack)) if _DIGEST.fullmatch(name))
    except store.CustodyStoreError as exc:
        if exc.code != "custody_packet_missing":
            raise
        return []


class _Slice:
    """One budgeted stretch of a cycle, folder by folder, newest packet first."""

    def __init__(self, recovery: Recovery, state: Json, apply: bool, deadline: float) -> None:
        self.recovery, self.state, self.apply, self.deadline = recovery, state, apply, deadline
        self.now = time.time()
        self.saved_at = time.monotonic()
        self.rows = _rows(recovery.history())
        self.protected = self.rows.protected(recovery)
        self.over = False
        self.moved = 0
        self.pruned: list[str] = []
        self.counts = dict.fromkeys(("judged", "eligible", "no_save_row", "undecided", "unreadable", "compressed"), 0)

    def save(self, *, force: bool = False) -> None:
        if self.apply and (force or time.monotonic() - self.saved_at >= _SAVE_EVERY):
            write_json(self.recovery.root, (_STATE,), self.state)
            self.saved_at = time.monotonic()

    def run(self) -> bool:
        """Work until the cycle ends (True) or the deadline passes (False)."""
        folders = _names(self.recovery, ("packets",))
        while not _spent(self.deadline):
            if self.state["done"]:
                following = next((name for name in folders if name > self.state["folder"]), "")
                if not following:
                    return True
                self.state.update(folder=following, done=False, after=None, eligible=[])
            if not self._judge_folder() or not self._retire_folder():
                return False
            self.state["done"] = True
            self.save()
        return False

    def _judge_folder(self) -> bool:
        folder, after = self.state["folder"], self.state["after"]
        keys = sorted((-self.rows.saved.get(name, 0.0), name) for name in _names(self.recovery, ("packets", folder)))
        for key in keys:
            if after is not None and key <= tuple(after):
                continue
            if _spent(self.deadline) or not self._judge(folder, key[1]) or not self._compress(folder, key[1]):
                return False
            self.moved += 1
            self.state["after"] = list(key)
            self.save()
        return True

    def _judge(self, folder: str, packet_id: str) -> bool:
        """Decide one packet; False leaves it for the next slice."""
        try:
            manifest = self.recovery.read_manifest(("packets", folder, packet_id))
            if packet_id not in self.rows.saved:
                self.counts["no_save_row"] += 1
                return True
            answer = self._proven(manifest)
        except _UNREADABLE as exc:
            self._unreadable(packet_id, exc)
            return True
        if answer is None:
            # No answer. Only a packet that had this whole slice is passed by.
            self.counts["undecided"] += not self.moved
            return not self.moved
        self.counts["judged"] += 1
        if answer:
            self._observe_delivery(packet_id)
            if packet_id not in self.protected:
                self.state["eligible"].append(packet_id)
                self.counts["eligible"] += 1
        return True

    def _compress(self, folder: str, packet_id: str) -> bool:
        """Compress the list of a save older than a day; False leaves it for the next slice."""
        if not self.apply or self.now - self.rows.saved.get(packet_id, 0.0) < _COMPRESS_AFTER:
            return True
        if _spent(self.deadline) and self.moved:
            return False
        try:
            self.counts["compressed"] += store.compress_manifest(self.recovery.root, ("packets", folder, packet_id))
        except (OSError, store.CustodyStoreError) as exc:
            # The save stays as it is, and the next cycle tries again.
            print(f"[recovery] file list not compressed: {packet_id}: {exc}", file=sys.stderr)
        return True

    def _proven(self, manifest: Json) -> bool | None:
        """The one proof of delivery, asked when judging and again before removal.

        None: the deadline passed first, so there is no answer.
        """
        is_delivered = delivered(self.recovery, manifest, self.deadline)
        if not is_delivered:
            return None if _spent(self.deadline) else False
        return True

    def _observe_delivery(self, packet_id: str) -> None:
        if packet_id not in self.rows.observed:
            self.rows.observed[packet_id] = self.now
            if self.apply:
                self.recovery.log("delivered", packet_id)

    def _unreadable(self, packet_id: str, exc: Exception) -> None:
        self.counts["unreadable"] += 1
        print(f"[recovery] packet kept, unreadable: {packet_id}: {exc}", file=sys.stderr)
        if self.apply and packet_id not in self.rows.unreadable:
            self.rows.unreadable.add(packet_id)
            self.recovery.log("unreadable", packet_id, error=str(exc))

    def _retire_folder(self) -> bool:
        queue: list[str] = self.state["eligible"]
        queue.sort(key=lambda name: self.rows.saved.get(name, 0.0))
        while queue:
            if _spent(self.deadline):
                return False
            packet_id = queue[0]
            self.state["tries"] = self.state["tries"] + 1 if self.state["trying"] == packet_id else 1
            self.state["trying"] = packet_id
            if self.state["tries"] > 3:
                # Three slices were cut while reading it: keep it and go on.
                self.counts["undecided"] += 1
            else:
                # Stored before the read, so a cut during it is counted.
                self.save(force=True)
                if not self._retire(self.state["folder"], packet_id):
                    if self.moved:
                        return False
                    self.counts["undecided"] += 1
            queue.pop(0)
            self.state["trying"] = ""
            self.moved += 1
            self.save()
        return True

    def _retire(self, folder: str, packet_id: str) -> bool:
        """Recheck one eligible packet and retire it; False when time ran out."""
        parts = ("packets", folder, packet_id)
        try:
            observation = store.observe_packet(self.recovery.root, parts)
            if observation.state != "present":
                return True
            manifest = self.recovery.read(parts)
            answer = self._proven(manifest)
        except _UNREADABLE as exc:
            self._unreadable(packet_id, exc)
            return True
        if not answer:
            return answer is not None
        rows = _rows(self.recovery.history())
        if packet_id not in rows.saved or packet_id in rows.protected(self.recovery):
            return True
        if self.now - rows.observed.get(packet_id, self.now) < self.recovery.limits.grace_seconds and not self.over:
            return True
        if self.apply:
            # The row precedes the move, so the trash grace counts from this retirement.
            self.recovery.log("prune", packet_id, folder_key=folder)
            store.trash(self.recovery.root, parts, expected=observation)
        self.pruned.append(packet_id)
        return True


@contextmanager
def _slice_lock(recovery: Recovery, apply: bool) -> Generator[bool]:
    """One applying pass at a time; a second one is told, not queued."""
    if not apply:
        yield True
        return
    with ExitStack() as stack:
        parent = store.open_store_directory(recovery.root, (), stack)
        descriptor = os.open("prune.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        stack.callback(os.close, descriptor)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def _measure(recovery: Recovery, work: _Slice, deadline: float) -> None:
    size = storage_bytes(recovery, deadline)
    if size is not None:
        work.state.update(size=size, size_at=time.time())
    known = work.state["size"]
    work.over = known is not None and known > recovery.limits.store_bytes


def _run_slice(recovery: Recovery, apply: bool, end: float) -> Json:
    state, advisory = load_state(recovery)
    if not state["folder"]:
        state["cycle_started"] = time.time()
    middle = time.monotonic() + max(0.0, end - time.monotonic()) / 2
    if apply:
        purge(recovery, deadline=middle)
    work = _Slice(recovery, state, apply, end)
    _measure(recovery, work, middle)
    work.save(force=True)
    complete = work.run()
    if apply:
        purge(recovery, deadline=end)
    if complete:
        if apply and (recovery.root / "pool").exists():
            store.sweep_pool(recovery.root)
        _measure(recovery, work, end)
        state.update(folder="", done=True, after=None, eligible=[], cycle_ended=time.time(), cycle_bytes=state["size"])
    work.save(force=True)
    size = state["size"]
    if apply:
        recovery.log("prune_slice", **work.counts, retired=len(work.pruned), bytes=size, limit=recovery.limits.store_bytes, complete=complete)
    result: Json = {"pruned": work.pruned, "bytes": size, "over_cap": work.over, "protected_newest_turn": sorted(work.protected), "apply": apply, "complete": complete, **work.counts}
    if advisory:
        result["advisory"] = advisory
    return result


def prune(recovery: Recovery, *, apply: bool = False, hourly: bool = False, deadline: float | None = None) -> Json:
    """Run one slice; a slice counts for the hour from its start."""
    limit = deadline if deadline is not None else time.monotonic() + 60.0
    end = limit - min(1.0, max(0.0, limit - time.monotonic()) / 10)
    with _slice_lock(recovery, apply) as held:
        if not held:
            return {"pruned": [], "complete": False, "advisory": "another prune pass is running"}
        previous = max((float(row["at"]) for row in recovery.history() if row["action"] == "prune_pass"), default=0.0)
        if hourly and time.time() - previous < 3600:
            return {"pruned": [], "complete": False, "advisory": "prune already ran within the hour"}
        if apply:
            recovery.log("prune_pass")
        return _run_slice(recovery, apply, end)
