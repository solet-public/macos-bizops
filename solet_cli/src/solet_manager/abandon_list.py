"""The list of what an unfinished installation left, in the order it goes, and the fingerprint over it.

It has three parts: ``removed``, ``kept aside`` and ``stays``.  Nothing here changes anything.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from solet_setup_contracts import canonical_sha256

from .abandon_host import AbandonHost, file_identity, keychain_item, loaded_job, plist_points_into, postgres_presence
from .models import JsonValue
from .paths import ManagerPaths
from .registry import InstanceRegistry
from .state_io import load_json_object
from .target_git import run_target_git

__all__ = ["NAME", "Case", "Entry", "STAYS", "ASIDE", "REMOVED", "current_generation", "digest", "generation_of", "generation_path", "list_case", "registry", "zshrc_split"]

type Entry = dict[str, JsonValue]

NAME = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
REMOVED, ASIDE, STAYS = "removed", "kept aside", "stays"
#: Every Keychain item an installation can make, by service suffix (after ``<name>``) and account.
_KEYCHAIN_ITEMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (".postgres_server_login", ("password",)),
    ("-vault", ("master-key", "recovery-key")),
    (".postgres_state_management_plugin", ("db_password", "password")),
    (".pgvector_service_plugin", ("password",)),
    (".macos_vault_plugin", ("identity__encryption_private_key", "identity__encryption_public_key")),
    (".default_vault_plugin", ("identity__encryption_private_key", "identity__encryption_public_key")),
    (
        ".default_address_book_plugin",
        ("google_client_secret", "jira_api_token", "marketo_client_secret", "schwab_client_secret", "snowflake_private_key", "soundcloud_client_secret", "zuora_client_secret"),
    ),
    (".g_suite_plugin", ("accounts_index", "refresh_token")),
    (".salesforce_plugin", ("orgs_index",)),
    (".jira_plugin", ("oauth_code",)),
)


@dataclass(frozen=True, slots=True)
class Case:
    """What one run is about."""

    paths: ManagerPaths
    host: AbandonHost
    name: str
    target: Path
    #: Both come from the journal and serve the list only; a resumed run works from its approved list.
    created_at: str = ""
    seed_commit: str = ""


def registry(paths: ManagerPaths) -> InstanceRegistry:
    return InstanceRegistry(paths.registry_path, maintenance_inventory_path=paths.maintenance_inventory_path, registry_lock_path=paths.registry_lock_path)


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def generation_path(paths: ManagerPaths, name: str) -> Path:
    return paths.lock_path(name).with_suffix(".generation")


def current_generation(paths: ManagerPaths, name: str) -> str | None:
    value = load_json_object(generation_path(paths, name), missing_ok=True)
    return None if value is None else str(value["generation"])


def generation_of(paths: ManagerPaths, name: str, journal_sha256: str) -> str:
    """The journal's generation; a journal made before generations is named by its own bytes until a create rotates."""
    return current_generation(paths, name) or f"legacy-{journal_sha256[:32]}"


# -- the list -------------------------------------------------------------------------------------------------------


def _entry(part: str, kind: str, name: str, **facts: JsonValue) -> Entry:
    return {"part": part, "kind": kind, "name": name, **facts}


def _stays(kind: str, name: str, reason: str, **facts: JsonValue) -> Entry:
    return _entry(STAYS, kind, name, reason=reason, **facts)


def _launchd_entries(case: Case) -> list[Entry]:
    entries: list[Entry] = []
    for label in (f"local.solet.{case.name}", f"local.solet.{case.name}.router"):
        path = case.host.home / "Library" / "LaunchAgents" / f"{label}.plist"
        job = loaded_job(case.host, label)
        identity = file_identity(path)
        owned = plist_points_into(path, case.target) if identity is not None else f"{case.target}/" in job.definition
        if job.loaded:
            entries.append(_entry(REMOVED, "job", label, identity=job.definition) if owned else _stays("job", label, "the launchd job does not point into this solet's folder"))
        if identity is not None:
            entries.append(_entry(REMOVED, "plist", str(path), identity=identity) if owned else _stays("plist", str(path), "the start file does not point into this solet's folder"))
    return entries


def _postgres_entries(case: Case) -> list[Entry]:
    facts = postgres_presence(case.host, case.name)
    where = f"on {facts['host']}:{facts['port']} (admin {facts['admin']})"
    entries: list[Entry] = []
    for kind, word in (("role", "role"), ("database", "database")):
        if facts[kind] is None:
            why = f"not verified, so it is kept: whether it exists could not be read. {facts.get('reason', '')}".rstrip()
            entries.append(_stays("postgres", f'PostgreSQL {word} "{case.name}" {where}', f"{why} Abandon never writes to PostgreSQL; how to look and remove is under the warnings.", facts=facts))
        elif facts[kind]:
            entries.append(_stays("postgres", f'PostgreSQL {word} "{case.name}" {where}', "abandon never writes to PostgreSQL", facts=facts, object=kind))
    return entries


def _keychain_entries(case: Case) -> list[Entry]:
    entries: list[Entry] = []
    for suffix, accounts in _KEYCHAIN_ITEMS:
        service = f"{case.name}{suffix}"
        for account in accounts:
            dates = keychain_item(case.host, service, account)
            if dates is not None:
                entries.append(_entry(REMOVED, "keychain", f"Keychain {service} / {account}", service=service, account=account, identity=dates))
    return entries


def _launcher_entries(case: Case) -> list[Entry]:
    path = case.host.home / ".local" / "bin" / case.name
    identity = file_identity(path)
    if identity is None:
        return []
    link = identity.get("link")
    if isinstance(link, str) and Path(link).is_relative_to(case.target):
        return [_entry(REMOVED, "launcher", str(path), identity=identity)]
    return [_stays("launcher", str(path), "it is not a link into this solet's folder")]


def _zshrc_spans(lines: list[str], name: str) -> list[tuple[int, int]] | None:
    """``(first, after last)`` of every block of exactly this name; ``None`` when a block has no end line."""
    begin = re.compile(rf"# BEGIN SOLET {re.escape(name)}( v[0-9a-f]{{8}})?")
    end = f"# END SOLET {name}"
    spans: list[tuple[int, int]] = []
    index = 0
    while index < len(lines):
        if begin.fullmatch(lines[index].rstrip("\r\n")):
            close = next((at for at in range(index + 1, len(lines)) if lines[at].rstrip("\r\n") == end), None)
            if close is None:
                return None
            spans.append((index, close + 1))
            index = close
        index += 1
    return spans


def zshrc_split(path: Path, name: str) -> tuple[bytes, bytes] | None:
    """``(this name's blocks, the rest)``; ``None`` when a block has no end line."""
    lines = path.read_bytes().decode("utf-8", "surrogateescape").splitlines(keepends=True)
    spans = _zshrc_spans(lines, name)
    if spans is None:
        return None
    inside = {at for first, after in spans for at in range(first, after)}
    blocks = "".join(line for at, line in enumerate(lines) if at in inside)
    rest = "".join(line for at, line in enumerate(lines) if at not in inside)
    return blocks.encode("utf-8", "surrogateescape"), rest.encode("utf-8", "surrogateescape")


def _zshrc_entries(case: Case, stamp: str) -> list[Entry]:
    path = case.host.home / ".zshrc"
    if not path.is_file():
        return []
    split = zshrc_split(path, case.name)
    if split is not None and not split[0]:
        return []
    if path.is_symlink():
        return [_stays("zshrc", str(path), "it is a link to another place; remove the solet's block there")]
    if split is None:
        return [_stays("zshrc", str(path), "the solet's block has no end line; remove it by hand")]
    copy = str(path.parent / f".zshrc.abandoned-{case.name}-{stamp}")
    block = digest(split[0])
    return [
        _entry(ASIDE, "backup", str(path), destination=copy, identity=block),
        _entry(REMOVED, "zshrc", str(path), identity=block),
    ]


def _made_here(case: Case) -> str | None:
    """Why the folder is not this installation's, or ``None`` when it is."""
    target = case.target
    if target.is_symlink() or not target.is_dir():
        return "it is not a real folder"
    if not any(target.iterdir()):
        return None
    commit = f"{case.seed_commit}^{{commit}}"
    if (target / ".git").is_dir() and run_target_git(("-C", str(target), "cat-file", "-e", commit), timeout=30).returncode == 0:
        return None
    return "it is not a checkout of the release this installation recorded"


def _ambiguous_parent(name: str) -> str | None:
    """The solet that may own ``<name>.*``: a name ending in ``-blue`` or ``-green`` reads as a colour of its parent."""
    for colour in ("-blue", "-green"):
        parent = name.removesuffix(colour)
        if parent != name and NAME.fullmatch(parent):
            return parent
    return None


def _host_state(case: Case) -> tuple[list[tuple[Path, str]], list[Entry]]:
    """``(what moves, as (source, place inside the folder))`` and what stays of the runtime and release folders."""
    root = case.host.home / ".ananta"
    moves: list[tuple[Path, str]] = []
    stays: list[Entry] = []
    parent = _ambiguous_parent(case.name)
    for path in sorted((root / "runtime").glob(f"{case.name}*")):
        if path.name.startswith((f"{case.name}-blue.", f"{case.name}-green.")):
            stays.append(_stays("runtime", str(path), f"it may belong to another solet ({path.name.split('.')[0]!r}); nothing in it says whose it is"))
        elif path.name.startswith(f"{case.name}.") and parent is not None:
            stays.append(_stays("runtime", str(path), f"it may belong to the solet {parent!r} as its colour; nothing in it says whose it is"))
        elif path.name == case.name or path.name.startswith(f"{case.name}."):
            moves.append((path, f"host-state/runtime/{path.name}"))
    release = root / "releases" / case.name
    if release.exists() or release.is_symlink():
        moves.append((release, f"host-state/releases/{case.name}"))
    return moves, stays


def _device(path: Path) -> int:
    existing = next(item for item in (path, *path.parents) if item.exists())
    return existing.stat().st_dev


def _cannot_move(source: Path, beside: Path) -> str | None:
    if source.is_symlink():
        return "it is a link to another place"
    if source.lstat().st_dev != _device(beside):
        return "it is on another disk than the solet's folder"
    return None


def _move(source: Path, destination: Path, *, rewritten: bool = False) -> Entry:
    identity = file_identity(source) or {}
    identity.pop("sha256", None)  # A moved file is kept: only its being the same file matters.
    if rewritten:
        identity.pop("inode", None)  # A loaded router replaces its port files every few seconds.
    return _entry(ASIDE, "move", str(source), destination=str(destination), identity=identity)


def _own_folder(case: Case, aside: Path) -> tuple[list[Entry], bool]:
    """What happens to the solet's folder, and whether it is renamed to ``aside``."""
    target = case.target
    if not target.exists() and not target.is_symlink():
        return [], False
    reason = _made_here(case)
    if reason is not None:
        return [_stays("folder", str(target), reason)], False
    return [_move(target, aside)], True


def _folder_entries(case: Case, stamp: str) -> list[Entry]:
    target = case.target
    aside = target.with_name(f"{target.name}.abandoned-{stamp}")
    entries, renamed = _own_folder(case, aside)
    moves, stays = _host_state(case)
    fixed = [(source, place, _cannot_move(source, target.parent)) for source, place in moves]
    stays.extend(_stays("runtime", str(source), why) for source, _place, why in fixed if why is not None)
    ports = {case.host.home / ".ananta" / "runtime" / f"{case.name}.{kind}.port" for kind in ("router", "bridge")}
    host_entries = [_move(source, aside / place, rewritten=source in ports) for source, place, why in fixed if why is None]
    if host_entries and not renamed:
        entries.append(_entry(ASIDE, "folder", str(aside), destination=str(aside)))
    return [*entries, *host_entries, *stays]


def _toml(path: Path) -> dict[str, object] | None:
    try:
        return cast(dict[str, object], tomllib.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _addon_entries(case: Case) -> list[Entry]:
    market = case.name.replace("_", "-")
    selector = f"coordination-hooks@{market}"
    later = "a new installation under the same name and folder takes it over"
    entries: list[Entry] = []
    claude = case.host.home / ".claude" / "plugins" / "known_marketplaces.json"
    if claude.is_file() and json.dumps(market).encode() in claude.read_bytes():
        entries.append(_stays("addon", f"Claude add-on {selector}", f"remove with `claude plugin uninstall {selector}` and `claude plugin marketplace remove {market}`; {later}"))
    codex = case.host.home / ".codex" / "config.toml"
    settings = _toml(codex)
    if settings is None:
        return [*entries, _stays("addon", str(codex), "it could not be read; look there for this solet's add-on and table")]
    if market in cast(dict[str, object], settings.get("marketplaces", {})) or selector in cast(dict[str, object], settings.get("plugins", {})):
        entries.append(_stays("addon", f"Codex add-on {selector}", f"remove with `codex plugin remove {selector}` and `codex plugin marketplace remove {market}`; {later}"))
    if case.name in cast(dict[str, object], settings.get("mcp_servers", {})):
        entries.append(_stays("addon", f"[mcp_servers.{case.name}] in {codex}", f"delete that table by hand; {later}"))
    return entries


def list_case(case: Case) -> tuple[list[Entry], str]:
    """Every entry in the order it is worked, and the fingerprint over all of them."""
    journal = case.paths.transaction_path(case.name)
    identity = file_identity(journal)
    assert identity is not None  # noqa: S101 - _admit loaded it
    stamp = f"{re.sub(r'[^0-9]', '', case.created_at)[:14]}-{str(identity['sha256'])[:8]}"
    row = registry(case.paths).get(case.name)
    entries = [
        *_launchd_entries(case),
        *_postgres_entries(case),
        *_keychain_entries(case),
        *_launcher_entries(case),
        *_zshrc_entries(case, stamp),
        *_folder_entries(case, stamp),
        *_addon_entries(case),
    ]
    if row is not None:
        entries.append(_entry(REMOVED, "row", f"the row {case.name!r} in the list of solets", identity=row.to_dict()))
    entries.append(_entry(ASIDE, "journal", str(journal), identity=identity))
    generation = generation_of(case.paths, case.name, str(identity["sha256"]))
    fingerprint = canonical_sha256({"name": case.name, "generation": generation, "entries": cast(JsonValue, entries)})
    return entries, fingerprint
