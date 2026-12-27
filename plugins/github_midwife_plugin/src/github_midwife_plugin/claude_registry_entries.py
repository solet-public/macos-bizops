"""The coordination plugin's entries in Claude's installed-plugin registry, and what the update says about them (public #107).

``claude plugin uninstall`` and ``install`` without a scope act on the user
entry.  An entry an earlier release made for one folder therefore stays beside
the new user entry, and the receipt publish, which accepts one existing folder,
refuses after the restart.  The update removes no entry itself: these texts name
the command.  Paths under HOME read ``~/...`` so that a repair stays short.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from .setup_adapter_contract import JsonObject, JsonValue

_REMOVABLE_SCOPES = ("user", "project", "local")


@dataclass(frozen=True, slots=True)
class RegistryEntry:
    scope: str
    version: str
    folder: str
    project: str | None
    #: The folder exists; the receipt publish counts only these.
    present: bool


def registry_entries(registry: JsonObject | None, selector: str) -> tuple[RegistryEntry, ...]:
    plugins = (registry or {}).get("plugins")
    rows = cast(JsonObject, plugins).get(selector) if isinstance(plugins, dict) else None
    if not isinstance(rows, list):
        return ()
    return tuple(_entry(cast(JsonObject, row)) for row in cast(list[JsonValue], rows) if isinstance(row, dict))


def _entry(row: JsonObject) -> RegistryEntry:
    folder = row.get("installPath")
    project = row.get("projectPath")
    return RegistryEntry(
        # An entry without a scope is the older shape of a user entry.
        scope=str(row.get("scope") or "user"),
        version=str(row.get("version") or "(no version)"),
        folder=folder if isinstance(folder, str) else "(no folder)",
        project=project if isinstance(project, str) else None,
        present=isinstance(folder, str) and Path(folder).is_dir(),
    )


def blocking_entries(entries: tuple[RegistryEntry, ...], *, installs: bool, uninstalls: bool) -> tuple[RegistryEntry, ...]:
    """The entries to name when the update must refuse, else none.

    Two or more existing folders refuse.  So does a planned install beside one
    entry that is not a user entry; before an uninstall that holds for an entry
    whose folder is gone too, when no user entry is listed.
    """
    present = tuple(entry for entry in entries if entry.present)
    if len(present) >= 2:
        return present
    if not installs:
        return ()
    candidates = present or (_left_to_uninstall(entries) if uninstalls else ())
    return tuple(entry for entry in candidates if entry.scope != "user")


def _left_to_uninstall(entries: tuple[RegistryEntry, ...]) -> tuple[RegistryEntry, ...]:
    """With no existing folder, the listed entries still refuse an uninstall unless one is a user entry."""
    return () if any(entry.scope == "user" for entry in entries) else entries


def ambiguity_repair(blocking: tuple[RegistryEntry, ...], selector: str, *, home: Path, target: Path, name: str) -> str:
    """The preview's refusal: every entry, the command for each one to remove, then the preview again."""
    steps = _removal_steps(blocking, selector, home=home, target=target)
    return f"Claude has {selector} as {_listing(blocking, home)}; the update would end with two entries. {steps}Then run `solet-manager update {name} --dry-run` again."


def receipt_repair(entries: tuple[RegistryEntry, ...], selector: str, *, home: Path, target: Path, name: str) -> str:
    """The end-of-update refusal when two or more entries are there."""
    steps = _removal_steps(entries, selector, home=home, target=target)
    return f"No coordination receipt: {selector} is there as {_listing(entries, home)}. {steps}Then run `solet-manager reconcile {name} --dry-run`."


def _listing(entries: tuple[RegistryEntry, ...], home: Path) -> str:
    return " and ".join(f"{entry.scope} {entry.version} in {_shown(entry.folder, home)}" for entry in entries)


def _removal_steps(entries: tuple[RegistryEntry, ...], selector: str, *, home: Path, target: Path) -> str:
    """One sentence per entry to remove.  A user entry stays; with none, one entry stays (two or more) or goes (one)."""
    keeper = _keeper(entries)
    steps: list[str] = []
    for index, entry in enumerate(entries):
        if index == keeper:
            continue
        if entry.scope not in _REMOVABLE_SCOPES:
            steps.append(f"`claude plugin uninstall` cannot remove the {entry.scope} entry. ")
            continue
        folder = _shown(entry.project or str(target), home)
        steps.append(f"In {folder} run `claude plugin uninstall {shlex.quote(selector)} --scope {entry.scope}`. ")
    if keeper is not None and entries[keeper].scope != "user":
        steps.append(f"The {entries[keeper].scope} entry stays; if the preview still plans a reinstall, it asks you to remove it too. ")
    return "".join(steps)


def _keeper(entries: tuple[RegistryEntry, ...]) -> int | None:
    """The index of the entry that stays: a user entry, else one no command removes, else the last of several."""
    for index, entry in enumerate(entries):
        if entry.scope == "user":
            return index
    if len(entries) < 2:
        return None
    return next((index for index, entry in enumerate(entries) if entry.scope not in _REMOVABLE_SCOPES), len(entries) - 1)


def _shown(path: str, home: Path) -> str:
    candidate = Path(path)
    if candidate.is_relative_to(home):
        return f"~/{shlex.quote(str(candidate.relative_to(home)))}"
    return shlex.quote(path)


__all__ = ["RegistryEntry", "ambiguity_repair", "blocking_entries", "receipt_repair", "registry_entries"]
