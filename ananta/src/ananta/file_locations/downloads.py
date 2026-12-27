"""Save bytes a connector downloaded where the user keeps that kind of file.

Order: blob storage on request, the caller's path, then the folder rules of
resolution.py; blob storage again when no resolved folder can be written.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from ananta.core.actions.action_metadata import ParameterMetadata, ParameterType
from ananta.core.plugins.plugin_base import OrchestratorProtocol
from ananta.interfaces.address_book_service_interface import AddressBookServiceInterface

from .addresses import path_addresses
from .containment import Located, PathRefusedError, assert_path_allowed, derive_allowed_roots, location_session_id
from .documents import default_solet_home, documents_folder
from .resolution import LocationRequest, PathAddress, Purpose, Rung, SoletTree, resolve_location, solet_tree_from_app_home

BLOB_RUNG = "blob"
_UNSAFE_NAME = re.compile(r"[/\\:\x00-\x1f\x7f]+")
_MAX_NAME_BYTES = 200
# Coding agents read a file of one of these names in their folder as instructions.
_AGENT_INSTRUCTION_NAMES = frozenset({"claude.md", "claude.local.md", "agents.md", "agents.override.md"})


def _parameter(kind: ParameterType, description: str) -> ParameterMetadata:
    return ParameterMetadata(type=kind, required=False, description=description)


# The arguments every download verb takes on top of its own.
DOWNLOAD_PARAMETERS: dict[str, ParameterMetadata] = {
    "path": _parameter(ParameterType.STRING, "Absolute path of the file to write, or of an existing folder; it must lie inside an allowed folder. Omit to use the folder saved for this kind of file."),
    "overwrite": _parameter(ParameterType.BOOLEAN, "Replace the existing file named by path (default false)."),
    "project": _parameter(ParameterType.STRING, "Use the folder saved with the tag project:<name>."),
    "file_kind": _parameter(ParameterType.STRING, "Use the folder saved with the tag file_kind:<kind> in place of the verb's own kind."),
    "as_blob": _parameter(ParameterType.BOOLEAN, "Store in blob storage and return the blob key instead of writing a file, for example to feed an upload."),
}


@dataclass(frozen=True, slots=True)
class Download:
    """The bytes and what the service calls them."""

    content: bytes
    filename: str
    file_kind: str


# (the verb's arguments, the download, the verb's own blob store) -> what the reply says about where it went
Saver = Callable[[dict[str, Any], Download, Callable[[], dict[str, Any]]], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class _Folders:
    tree: SoletTree
    home: Path
    addresses: tuple[PathAddress, ...]
    launch_directory: str | None
    advisories: tuple[str, ...]
    home_advisories: tuple[str, ...]


def save_download(orchestrator: OrchestratorProtocol, params: dict[str, Any], download: Download, store_blob: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Write the bytes and say where: ``path`` and ``saved_by``, or store_blob's own fields.

    Raises PathRefusedError when the caller's path cannot be written.
    """
    if params.get("as_blob") is True:
        return {**store_blob(), "saved_by": BLOB_RUNG}
    folders = _read_folders(orchestrator)
    kind = str(params.get("file_kind") or download.file_kind)
    if params.get("path"):
        return _save_explicit(folders, Path(str(params["path"])), download, kind, overwrite=params.get("overwrite") is True)
    found = resolve_location(LocationRequest(None, params.get("project"), kind, Purpose.EXPORT, folders.launch_directory), folders.addresses, folders.tree, folders.home)
    computed_home = found.rung is Rung.SOLET_HOME and found.address_name is None
    advisories = [*folders.advisories, *(folders.home_advisories if computed_home else ()), *found.advisories]
    try:
        found.directory.mkdir(parents=True, exist_ok=True)
        path = _write(folders, _free_name(found.directory / _safe_name(download.filename)), download.content, overwrite=False)
    except OSError as exc:
        return {**store_blob(), "saved_by": BLOB_RUNG, "file_kind": kind, "advisories": [*advisories, f"Cannot write to {found.directory}: {exc.strerror}. The file is in blob storage."]}
    return {"path": path, "saved_by": found.rung.value, "address_name": found.address_name, "file_kind": kind, "advisories": advisories}


def _save_explicit(folders: _Folders, target: Path, download: Download, kind: str, *, overwrite: bool) -> dict[str, Any]:
    """A folder gets a free name: the sender chose the file name, so it replaces nothing."""
    try:
        if target.is_dir():
            target, overwrite = _free_name(target / _safe_name(download.filename)), False
        path = _write(folders, target, download.content, overwrite=overwrite)
    except OSError as exc:
        raise PathRefusedError(f"download: cannot write {target}: {exc.strerror}") from exc
    return {"path": path, "saved_by": Rung.EXPLICIT.value, "address_name": None, "file_kind": kind, "advisories": list(folders.advisories)}


def _write(folders: _Folders, target: Path, content: bytes, *, overwrite: bool) -> str:
    roots = derive_allowed_roots(folders.addresses, folders.launch_directory, folders.tree, folders.home)
    checked = Path(assert_path_allowed(str(target), roots, folders.tree, suffix=None, param_name="path", plugin_name="download").value)
    if not checked.parent.is_dir():
        raise PathRefusedError(f"download: path parent directory does not exist: {checked.parent}")
    try:
        with checked.open("wb" if overwrite else "xb") as handle:
            handle.write(content)
    except FileExistsError as exc:
        raise PathRefusedError(f"download: '{checked}' already exists; pass overwrite=true to replace it") from exc
    return str(checked)


def _safe_name(name: str) -> str:
    """One plain file name out of a name another person chose."""
    base = _UNSAFE_NAME.sub("_", name).strip().lstrip(".")
    stem, suffix = os.path.splitext(base)
    if len(suffix.encode()) >= _MAX_NAME_BYTES:
        stem, suffix = base, ""
    room = _MAX_NAME_BYTES - len(suffix.encode())
    plain = (stem.encode()[:room].decode(errors="ignore") + suffix) or "download"
    return f"downloaded-{plain}" if plain.casefold() in _AGENT_INSTRUCTION_NAMES else plain


def _free_name(target: Path) -> Path:
    number = 2
    free = target
    while free.exists() or free.is_symlink():
        free = target.with_name(f"{target.stem} ({number}){target.suffix}")
        number += 1
    return free


def _read_folders(orchestrator: OrchestratorProtocol) -> _Folders:
    tree = solet_tree_from_app_home(Path(orchestrator.APP_HOME))
    name = os.environ.get("SOLET_NAME", tree.repo_root.name)
    home = default_solet_home(name, documents_folder(sys.platform, os.environ, Path.home()), tree, Path.home() / "Library/Application Support" / name / "Files")
    addresses = _addresses(orchestrator)
    launch = _launch_directory(orchestrator)
    return _Folders(tree, home.value, addresses.value, launch.value, (*addresses.advisories, *launch.advisories), home.advisories)


def _addresses(orchestrator: OrchestratorProtocol) -> Located[tuple[PathAddress, ...]]:
    try:
        service = orchestrator.get_service("address_book_service")
        if service is not None:
            return path_addresses(cast(AddressBookServiceInterface, service))
    except Exception as exc:  # noqa: BLE001 — unreadable addresses must not block a download
        return Located((), (f"Path addresses could not be read: {exc}",))
    return Located((), ("Path address service is unavailable.",))


def _launch_directory(orchestrator: OrchestratorProtocol) -> Located[str | None]:
    session_id = location_session_id()
    manager = getattr(orchestrator, "plugin_manager", None)
    if not session_id or manager is None:
        return Located(None, ())
    try:
        surface = getattr(manager.get_plugin("agent_messaging_plugin"), "_platform_surface", None)
        capture = surface.launch_directory_for_session(session_id) if surface is not None else None
    except Exception as exc:  # noqa: BLE001 — a missing capture must not block a download
        return Located(None, (f"Session launch directory could not be read: {exc}",))
    path = capture.get("path") if isinstance(capture, dict) else None
    return Located(path if isinstance(path, str) else None, ())
