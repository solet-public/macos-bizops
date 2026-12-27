"""``solet abandon``: who may be abandoned, what the owner reads, the approval, and the run.

The list is :mod:`.abandon_list`, the effects in their order are :mod:`.abandon_work`, and every call to the host goes
through :mod:`.abandon_host`.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import cast

from . import abandon_work
from .abandon_host import AbandonHost
from .abandon_list import ASIDE, NAME, REMOVED, STAYS, Case, Entry, current_generation, digest, generation_of, generation_path, list_case, registry
from .abandon_work import abandoned_dir, pending, records, refuse_running, save, work
from .create_origin_enrollment import create_is_over
from .errors import StateConflictError
from .maintenance_inventory import read_maintenance_inventory_v2
from .models import CommandResult, ExitCode, JsonValue, TransactionStatus
from .operation_reconciliation import load_transaction_for_operation_reconciliation
from .paths import ManagerPaths
from .rendering import render_human
from .state_io import atomic_write_json, ensure_private_directory, instance_lock

__all__ = ["run_abandon"]


# -- who may be abandoned -------------------------------------------------------------------------------------------


def _unknown(name: str) -> StateConflictError:
    return StateConflictError(f"there is no unfinished installation named {name!r}; nothing was changed", repair="`solet list` shows the solets this Manager knows.")


def _refuse_maintained(paths: ManagerPaths, name: str) -> None:
    if any(row.name == name for row in read_maintenance_inventory_v2(paths.maintenance_inventory_path)):
        raise StateConflictError(f"{name!r} stands in the maintenance list; it is a finished solet and is not abandoned", repair=f"`solet status {name}` describes it.")


def _admit(paths: ManagerPaths, host: AbandonHost, name: str) -> Case:
    _refuse_maintained(paths, name)
    row = registry(paths).get(name)
    transaction, _mismatch = load_transaction_for_operation_reconciliation(paths.transaction_path(name))
    finished = row is not None and row.lifecycle_state == "verified"
    if transaction is not None:
        finished = finished or transaction.status is TransactionStatus.VERIFIED or create_is_over(transaction)
    if finished:
        raise StateConflictError(f"the creation of {name!r} is finished; only an unfinished installation is abandoned", repair=f"`solet status {name}` describes it.")
    if transaction is None:
        raise _unknown(name)
    case = Case(paths, host, name, Path(transaction.target), transaction.created_at, transaction.seed.commit)
    refuse_running(case)
    return case


# -- what the owner reads -------------------------------------------------------------------------------------------


_REMOVAL = (("database", "dropdb"), ("role", "dropuser"))


def _found(entries: list[Entry]) -> dict[str, Entry]:
    return {str(item["object"]): cast(Entry, item["facts"]) for item in entries if item["kind"] == "postgres" and "object" in item}


def _sibling(facts: Entry, program: str) -> Path | None:
    """``program`` beside the client that read the server, when it is there."""
    client = facts.get("client")
    if not isinstance(client, str):
        return None
    tool = Path(client).parent / program
    return tool if tool.is_file() else None


def _manual_commands(entries: list[Entry], name: str) -> list[JsonValue]:
    found = _found(entries)
    commands: list[JsonValue] = []
    for kind, program in _REMOVAL:
        if kind in found:
            facts = found[kind]
            tool = _sibling(facts, program)
            if tool is not None:
                commands.append(shlex.join((str(tool), "-h", str(facts["host"]), "-p", str(facts["port"]), "-U", str(facts["admin"]), "--", name)))
    return commands


def _by_hand(entries: list[Entry], name: str) -> list[str]:
    """How to look and remove where no command can be given."""
    found = _found(entries)
    lines = [f"No `{program}` was found beside the client, so no command is given for the {kind}: use the `{program}` of the server at {found[kind]['host']}:{found[kind]['port']} with that host and port and the name `{name}`." for kind, program in _REMOVAL if kind in found and _sibling(found[kind], program) is None]
    unread = next((cast(Entry, item["facts"]) for item in entries if item["kind"] == "postgres" and "object" not in item), None)
    if unread is not None:
        look = f"SELECT 'role' FROM pg_roles WHERE rolname='{name}' UNION ALL SELECT 'database' FROM pg_database WHERE datname='{name}'"
        lines.append(
            f"PostgreSQL could not be verified, so nothing there is known to be absent. With the `psql` in the bin folder of the server at {unread['host']}:{unread['port']}, run "
            f"`{shlex.join(('psql', '-h', str(unread['host']), '-p', str(unread['port']), '-d', 'postgres', '-c', look))}`. "
            f"Only for what it lists, and after the same checks, use `dropdb` (database) and then `dropuser` (role) from that folder with the same host and port and the name `{name}`."
        )
    return lines


def _warnings(entries: list[Entry], name: str) -> list[str]:
    kinds = {str(item["kind"]) for item in entries if item["part"] != STAYS}
    warnings: list[str] = []
    if "keychain" in kinds:
        warnings.append("Deleting the Keychain keys loses the encrypted sign-ins, also where the database that holds them is kept.")
    warnings.append(f"Sign-ins stored for one external account each are not listed; they are Keychain items whose service begins with `{name}.`.")
    if any(item["kind"] == "postgres" for item in entries):
        warnings.append(
            "PostgreSQL stays. A role without its database, or a database without its role, blocks a new installation "
            "(postgres_role_database_inconsistent); with both, a new installation sets a new password and can read the old contents. "
            "For a clean start, first confirm they are this solet's, keep the data you want and check that nothing else uses them; "
            "only then run the commands under postgresql_manual_commands, or those described in the next warnings where none is listed, database first, and stop at the first failure. "
            "Where they are shared or you are not sure, choose another name."
        )
        warnings.extend(_by_hand(entries, name))
    warnings.append("Each thing is compared just before it is changed; a replacement made after that, or one with identical details, can go unnoticed.")
    return warnings


def _data(name: str, entries: list[Entry], fingerprint: str) -> dict[str, JsonValue]:
    shown: dict[str, list[JsonValue]] = {REMOVED: [], ASIDE: [], STAYS: []}
    for item in entries:
        label = str(item["name"])
        if item["part"] == STAYS:
            label = f"{label}: {item['reason']}"
        elif item["kind"] == "backup":
            label = f"a copy of {label} -> {item['destination']}"
        elif item["kind"] == "move":
            label = f"{label} -> {item['destination']}"
        shown[str(item["part"])].append(label)
    return {
        "name": name,
        "removed": shown[REMOVED],
        "kept_aside": shown[ASIDE],
        "stays": shown[STAYS],
        "warnings": cast(list[JsonValue], _warnings(entries, name)),
        "postgresql_manual_commands": _manual_commands(entries, name),
        "approval_fingerprint": fingerprint,
    }


def _preview(name: str, entries: list[Entry], fingerprint: str) -> CommandResult:
    warnings = "\n".join(_warnings(entries, name))
    return CommandResult(kind="abandon_preview", status="preview_ready", message=f"Abandoning {name!r} would do what is listed below. Nothing has been changed.\n{warnings}", exit_code=ExitCode.OK, data=_data(name, entries, fingerprint))


def _done(record: Entry) -> CommandResult:
    name = str(record["name"])
    entries = cast(list[Entry], record["entries"])
    data = _data(name, entries, str(record["fingerprint"]))
    message = f"The unfinished installation {name!r} is abandoned and the name is free. What was kept aside is yours to delete."
    return CommandResult(kind="abandon", status="abandoned", message=message, exit_code=ExitCode.OK, data=data)


def _stop(preview: CommandResult, message: str, error_kind: str, repair: str) -> CommandResult:
    return CommandResult(kind="abandon_preview", status="awaiting_user", message=message, exit_code=ExitCode.HUMAN_ACTION, error_kind=error_kind, repair=repair, data=preview.data)


def _refusal(preview: CommandResult, *, supplied: str | None, as_json: bool) -> CommandResult | None:
    """``None`` when the owner approved exactly this list; otherwise why nothing is done."""
    name, fingerprint = str(preview.data["name"]), str(preview.data["approval_fingerprint"])
    if supplied is not None:
        if supplied == fingerprint:
            return None
        return _stop(preview, "The supplied approval fingerprint does not match the list as it is now; nothing was changed.", "probe_drift", f"Run `solet abandon {name} --dry-run`, read the list and use its fingerprint.")
    if not as_json and sys.stdin.isatty():
        print(render_human(preview))
        if input("Remove all this? [y/N] ").strip().lower() in {"y", "yes"}:
            return None
    return _stop(preview, "Abandoning was not approved; nothing was changed.", "approval_required", f"Review `solet abandon {name} --dry-run`, then add --yes --approval-fingerprint.")


def _approve(case: Case, fingerprint: str, preview: CommandResult) -> CommandResult:
    """Compare the whole list once more under the lock, write the approval, and work it."""
    with instance_lock(case.paths.lock_path(case.name)):
        fresh = _admit(case.paths, case.host, case.name)
        entries, current = list_case(fresh)
        if current != fingerprint:
            return _stop(_preview(case.name, entries, current), "What is there changed after the list was shown; nothing was changed.", "probe_drift", f"Run `solet abandon {case.name} --dry-run` again.")
        journal = digest(case.paths.transaction_path(case.name).read_bytes())
        generation = generation_of(case.paths, case.name, journal)
        ensure_private_directory(abandoned_dir(case.paths, case.name) / generation)
        atomic_write_json(generation_path(case.paths, case.name), {"generation": generation})
        record: Entry = {"name": case.name, "generation": generation, "fingerprint": fingerprint, "target": str(fresh.target), "status": "active", "intent": None, "done": [], "entries": cast(JsonValue, entries)}
        save(case.paths, record)
        abandon_work.checkpoint("approved")
        work(fresh, record)
        return _done(record)


def _resume(paths: ManagerPaths, host: AbandonHost, record: Entry) -> CommandResult:
    name = str(record["name"])
    with instance_lock(paths.lock_path(name)):
        current = pending(paths, name)
        if current is None:
            raise StateConflictError(f"the abandon of {name!r} is no longer open", repair=f"Run `solet abandon {name} --dry-run`.")
        _refuse_maintained(paths, name)
        work(Case(paths, host, name, Path(str(current["target"]))), current)
        return _done(current)


def _finished_receipt(paths: ManagerPaths, name: str, supplied: str | None) -> CommandResult | None:
    """A second approval of a finished abandon gets its receipt, until a new create takes the name."""
    if paths.transaction_path(name).exists():
        return None
    generation = current_generation(paths, name)
    for record in records(paths, name):
        if record["status"] == "complete" and record["generation"] == generation and record["fingerprint"] == supplied:
            return _done(record)
    return None


def run_abandon(paths: ManagerPaths, host: AbandonHost, name: str, *, dry_run: bool, supplied: str | None, as_json: bool) -> CommandResult:
    """List, ask, and do.  ``supplied`` is the approval fingerprint given with ``--yes``."""
    if NAME.fullmatch(name) is None:
        raise _unknown(name)
    opened = pending(paths, name)
    if opened is not None:
        preview = _preview(name, cast(list[Entry], opened["entries"]), str(opened["fingerprint"]))
        if dry_run:
            return preview
        return _refusal(preview, supplied=supplied, as_json=as_json) or _resume(paths, host, opened)
    receipt = _finished_receipt(paths, name, supplied)
    if receipt is not None:
        return receipt
    with instance_lock(paths.lock_path(name), create=False):
        case = _admit(paths, host, name)
        entries, fingerprint = list_case(case)
    preview = _preview(name, entries, fingerprint)
    if dry_run:
        return preview
    return _refusal(preview, supplied=supplied, as_json=as_json) or _approve(case, fingerprint, preview)
