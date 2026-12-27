"""The approval records of an abandon, and the effects in their order.

An approval is written under the Manager's state folder before the first effect, outside everything that is moved, so the
same command finishes an interrupted run.  Each effect is compared with what was approved just before it happens: a thing
that is already gone or already moved counts as done, and a thing that is no longer what was approved stops the run.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import cast

from .abandon_host import file_identity, keychain_item, loaded_job, running_reason
from .abandon_list import STAYS, Case, Entry, digest, generation_path, registry, zshrc_split
from .errors import StateConflictError
from .models import InstanceRecord, JsonValue
from .paths import ManagerPaths
from .state_io import atomic_replace_bytes, atomic_write_json, load_json_object

__all__ = ["abandoned_dir", "checkpoint", "pending", "records", "refuse_pending_abandon", "refuse_running", "rotate_generation", "save", "work"]

_UNLOAD_POLLS = 50
_UNLOAD_POLL_SECONDS = 0.2


def checkpoint(point: str) -> None:
    """A named point between two durable steps; a test replaces it to end the process there."""


def rotate_generation(paths: ManagerPaths, name: str) -> str:
    """Give the journal about to be published its own generation; the caller holds the instance lock."""
    generation = uuid.uuid4().hex
    atomic_write_json(generation_path(paths, name), {"generation": generation})
    return generation


def abandoned_dir(paths: ManagerPaths, name: str) -> Path:
    return paths.transactions_dir / "abandoned" / name


def records(paths: ManagerPaths, name: str) -> list[Entry]:
    found = sorted(abandoned_dir(paths, name).glob("*/approval.json"))
    return [cast(Entry, load_json_object(path)) for path in found]


def pending(paths: ManagerPaths, name: str) -> Entry | None:
    """The approval that has started its effects and not finished them."""
    return next((item for item in records(paths, name) if item["status"] == "active" and (item["done"] or item["intent"] is not None)), None)


def refuse_pending_abandon(paths: ManagerPaths, name: str) -> None:
    """``create`` must not start or resume while an abandon of this name is half done."""
    if pending(paths, name) is not None:
        raise StateConflictError(f"an abandon of {name!r} was approved and is not finished", repair=f"Finish it first: `solet abandon {name} --dry-run` shows the fingerprint to approve.")


def save(paths: ManagerPaths, record: Entry) -> None:
    atomic_write_json(abandoned_dir(paths, str(record["name"])) / str(record["generation"]) / "approval.json", record)


def refuse_running(case: Case) -> None:
    reason = running_reason(case.host, case.name, case.target)
    if reason is not None:
        raise StateConflictError(reason[0], repair=reason[1])


# -- the work ---------------------------------------------------------------------------------------------------------


def _changed(item: Entry) -> StateConflictError:
    return StateConflictError(f"{item['name']} is no longer what was approved; stopped before changing it", repair="Look at it. If it may go, remove it by hand, then run the same command again.")


def _compare(item: Entry, present: object, approved: object) -> bool:
    """``True`` when the effect already happened, ``False`` when its approved starting point stands."""
    if present is None:
        return True
    if present != approved:
        raise _changed(item)
    return False


def _job_done(case: Case, item: Entry) -> bool:
    job = loaded_job(case.host, str(item["name"]))
    return _compare(item, job.definition if job.loaded else None, item["identity"])


def _file_done(_case: Case, item: Entry) -> bool:
    return _compare(item, file_identity(Path(str(item["name"]))), item["identity"])


def _keychain_done(case: Case, item: Entry) -> bool:
    return _compare(item, keychain_item(case.host, str(item["service"]), str(item["account"])), item["identity"])


def _block_digest(case: Case, item: Entry, path: Path) -> str | None:
    if not path.is_file():
        return None
    split = zshrc_split(path, case.name)
    if split is None or (path.name == ".zshrc" and path.is_symlink()):
        raise _changed(item)
    return digest(split[0]) if split[0] else None


def _zshrc_done(case: Case, item: Entry) -> bool:
    return _compare(item, _block_digest(case, item, Path(str(item["name"]))), item["identity"])


def _backup_done(case: Case, item: Entry) -> bool:
    copy = Path(str(item["destination"]))
    if copy.exists():
        if _block_digest(case, item, copy) != item["identity"]:
            raise _changed(item)
        return True
    return _zshrc_done(case, item)


def _folder_done(_case: Case, item: Entry) -> bool:
    return Path(str(item["destination"])).is_dir()


def _same_file(path: Path, approved: Entry) -> bool:
    present = file_identity(path)
    return present is not None and all(present.get(key) == value for key, value in approved.items())


def _move_done(_case: Case, item: Entry) -> bool:
    source, destination = Path(str(item["name"])), Path(str(item["destination"]))
    if file_identity(source) is None:
        return True
    if _same_file(source, cast(Entry, item["identity"])) and file_identity(destination) is None:
        return False
    raise _changed(item)


def _row_done(case: Case, item: Entry) -> bool:
    row = registry(case.paths).get(case.name)
    return _compare(item, None if row is None else row.to_dict(), item["identity"])


def _bootout(case: Case, item: Entry) -> None:
    label = str(item["name"])
    _ = case.host.launchctl(("bootout", f"gui/{case.host.uid}/{label}"))
    for _poll in range(_UNLOAD_POLLS):
        if not loaded_job(case.host, label).loaded:
            return
        case.host.sleep(_UNLOAD_POLL_SECONDS)
    raise StateConflictError(f"the launchd job {label} is still loaded", repair="Wait a moment, then run the same command again.")


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _unlink(_case: Case, item: Entry) -> None:
    path = Path(str(item["name"]))
    path.unlink()
    _sync_directory(path.parent)


def _delete_keychain(case: Case, item: Entry) -> None:
    completed = case.host.delete_keychain(str(item["service"]), str(item["account"]))
    if completed.returncode != 0:
        raise StateConflictError(f"{item['name']} could not be deleted: exit {completed.returncode}", repair="Unlock the Keychain, then run the same command again.")


def _copy_zshrc(_case: Case, item: Entry) -> None:
    source, copy = Path(str(item["name"])), Path(str(item["destination"]))
    staging = copy.with_name(f"{copy.name}.staging")
    staging.unlink(missing_ok=True)
    descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(source.read_bytes())
        handle.flush()
        os.fsync(handle.fileno())
    if staging.read_bytes() != source.read_bytes():
        raise StateConflictError(f"the copy of {source} differs from it", repair="Run the same command again.")
    os.replace(staging, copy)
    _sync_directory(copy.parent)


def _cut_zshrc(case: Case, item: Entry) -> None:
    path = Path(str(item["name"]))
    split = zshrc_split(path, case.name)
    assert split is not None  # noqa: S101 - _zshrc_done just read it
    atomic_replace_bytes(path, split[1], mode=path.stat().st_mode & 0o777)


def _make_folder(_case: Case, item: Entry) -> None:
    Path(str(item["destination"])).mkdir(mode=0o700, parents=True)


def _rename(_case: Case, item: Entry) -> None:
    source, destination = Path(str(item["name"])), Path(str(item["destination"]))
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.rename(source, destination)
    _sync_directory(destination.parent)
    _sync_directory(source.parent)


def _remove_row(case: Case, item: Entry) -> None:
    registry(case.paths).discard_orphan(InstanceRecord.from_dict(cast(Entry, item["identity"])))


type _Check = Callable[[Case, Entry], bool]
type _Apply = Callable[[Case, Entry], None]

_EFFECTS: dict[str, tuple[_Check, _Apply]] = {
    "job": (_job_done, _bootout),
    "plist": (_file_done, _unlink),
    "keychain": (_keychain_done, _delete_keychain),
    "launcher": (_file_done, _unlink),
    "backup": (_backup_done, _copy_zshrc),
    "zshrc": (_zshrc_done, _cut_zshrc),
    "folder": (_folder_done, _make_folder),
    "move": (_move_done, _rename),
    "row": (_row_done, _remove_row),
    "journal": (_move_done, _rename),
}


def work(case: Case, record: Entry) -> None:
    """Do what the approval lists and has not been done; the caller holds the instance lock."""
    done = cast(list[JsonValue], record["done"])
    folder = abandoned_dir(case.paths, case.name) / str(record["generation"])
    for index, item in enumerate(cast(list[Entry], record["entries"])):
        if item["part"] == STAYS or index in done:
            continue
        kind = str(item["kind"])
        if kind == "journal":
            item = {**item, "destination": str(folder / "journal.json")}
        check, apply = _EFFECTS[kind]
        refuse_running(case)
        if not check(case, item):
            record["intent"] = index
            save(case.paths, record)
            checkpoint(f"intent:{kind}")
            apply(case, item)
            checkpoint(f"effect:{kind}")
        done.append(index)
        record["intent"] = None
        save(case.paths, record)
        checkpoint(f"done:{kind}")
    record["status"] = "complete"
    save(case.paths, record)
    checkpoint("complete")
