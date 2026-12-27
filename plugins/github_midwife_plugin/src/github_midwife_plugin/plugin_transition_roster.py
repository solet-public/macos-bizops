"""Plan release removals and edit the manifest roster without re-rendering it."""

from __future__ import annotations

import re
from pathlib import Path
from typing import cast

import yaml

from .existing_install_migrations import NotTextError, read_text
from .plugin_transition_declaration import Observation
from .setup_adapter_contract import AdapterRequest, JsonObject, planned_action
from .setup_adapter_runtime import Runtime

_MANIFEST = Path("profile/config/manifest.yaml")
_RELEASE_REMOVED_PLUGINS = "release_removed_plugins"
_RELEASE_REMOVAL_ACTION = "release_plugin_removal."
_ROSTER_FORMAT_REPAIR = "List each plugin on its own line in profile/config/manifest.yaml, then re-preview."


class ObservationError(RuntimeError):
    def __init__(self, code: str, repair: str) -> None:
        super().__init__(repair)
        self.code = code
        self.repair = repair


def release_removed_plugins(request: AdapterRequest) -> frozenset[str]:
    raw = request.public_inputs.get(_RELEASE_REMOVED_PLUGINS, [])
    if not isinstance(raw, list) or not all(isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in raw):
        raise ObservationError(
            "adapter_protocol_error",
            "Re-preview with a Manager that can identify the names removed by the release.",
        )
    return frozenset(cast(list[str], raw))


def require_removed_plugins_unbound(
    removed: frozenset[str],
    observation: Observation,
) -> None:
    for service, plugin in sorted(observation.bindings.items()):
        if plugin in removed:
            raise ObservationError(
                "removed_plugin_service_bound",
                f"The new release no longer contains {plugin}, which serves {service}. Move {service} to a plugin the release ships, then re-preview.",
            )


def release_removal_actions(target: Path, plugins: list[str]) -> list[JsonObject]:
    return [
        planned_action(
            action_id=f"{_RELEASE_REMOVAL_ACTION}{plugin}",
            title=f"Remove {plugin} from the plugin roster because the new release no longer contains {plugin}",
            mutation_kind="file_write",
            target=str(target / _MANIFEST),
            evidence_ref=f"{_RELEASE_REMOVAL_ACTION}{plugin}",
        )
        for plugin in plugins
    ]


def require_regular(path: Path, code: str, *, preserve_newlines: bool = False) -> str:
    if path.is_symlink() or not path.is_file():
        raise ObservationError(code, f"{path} is missing or not a regular file; repair it, then re-preview.")
    if preserve_newlines:
        try:
            with path.open(encoding="utf-8", newline="") as handle:
                return handle.read()
        except FileNotFoundError as exc:
            raise ObservationError(code, f"{path} disappeared while it was read; re-preview.") from exc
        except UnicodeDecodeError as exc:
            raise NotTextError(path) from exc
    text = read_text(path)
    if text is None:
        raise ObservationError(code, f"{path} disappeared while it was read; re-preview.")
    return text


def _roster_lines(text: str, plugin: str) -> list[int]:
    pattern = re.compile(rf"^(\s*)-\s+{re.escape(plugin)}\s*$")
    return [index for index, line in enumerate(text.splitlines()) if pattern.match(line)]


def roster_insert(target: Path, runtime: Runtime, plugin: str, *, after: str | None) -> None:
    path = target / _MANIFEST
    text = require_regular(path, "profile_manifest_unreadable")
    if _roster_lines(text, plugin):
        return
    lines = text.splitlines(keepends=True)
    anchors = _roster_lines(text, after) if after is not None else _all_roster_lines(text)
    if not anchors or (after is not None and len(anchors) != 1):
        raise ObservationError("profile_manifest_unwritable", f"cannot locate the roster entry to place {plugin} after; repair profile/config/manifest.yaml")
    anchor = anchors[-1]
    indent = re.match(r"^(\s*)-", lines[anchor])
    entry = f"{indent.group(1) if indent else ''}- {plugin}\n"
    _write_manifest(path, runtime, [*lines[: anchor + 1], entry, *lines[anchor + 1 :]])


def roster_remove(target: Path, runtime: Runtime, plugin: str) -> None:
    path = target / _MANIFEST
    text = require_regular(path, "profile_manifest_unreadable", preserve_newlines=True)
    roster = _manifest_roster(text)
    matches = [item.start_mark.line for item in roster.value if item.value == plugin]
    if len(matches) > 1:
        raise ObservationError("profile_manifest_unwritable", f"{plugin} appears more than once in profile/config/manifest.yaml")
    _remove_roster_lines(path, runtime, text, roster.start_mark.line, set(matches))


def remove_release_roster_entries(target: Path, runtime: Runtime, *plugins: str) -> None:
    if not plugins:
        return
    path = target / _MANIFEST
    text = require_regular(path, "profile_manifest_unreadable", preserve_newlines=True)
    roster = _manifest_roster(text)
    matches = {item.start_mark.line for item in roster.value if item.value in plugins}
    _remove_roster_lines(path, runtime, text, roster.start_mark.line, matches)


def _remove_roster_lines(path: Path, runtime: Runtime, text: str, roster_start: int, matches: set[int]) -> None:
    if not matches:
        return
    lines = text.splitlines(keepends=True)
    if any(re.match(r"^\s*-\s+", lines[index]) is None or index < roster_start for index in matches):
        raise ObservationError("profile_manifest_unwritable", _ROSTER_FORMAT_REPAIR)
    _write_manifest(path, runtime, [line for index, line in enumerate(lines) if index not in matches])


def _manifest_roster(text: str) -> yaml.SequenceNode:
    manifest = yaml.compose(text, Loader=yaml.SafeLoader)
    if isinstance(manifest, yaml.MappingNode):
        for key, value in manifest.value:
            if key.value == "plugins" and isinstance(value, yaml.SequenceNode) and not value.flow_style:
                return value
    raise ObservationError("profile_manifest_unwritable", _ROSTER_FORMAT_REPAIR)


def _all_roster_lines(text: str) -> list[int]:
    return [index for index, line in enumerate(text.splitlines()) if re.match(r"^\s*-\s+[a-z][a-z0-9_]*\s*$", line)]


def _write_manifest(path: Path, runtime: Runtime, lines: list[str]) -> None:
    content = "".join(lines)
    if not isinstance(yaml.safe_load(content), dict):
        raise ObservationError("profile_manifest_unwritable", "the rewritten roster does not parse; nothing was written")
    runtime.atomic_write(path, content, mode=path.stat().st_mode & 0o777)
