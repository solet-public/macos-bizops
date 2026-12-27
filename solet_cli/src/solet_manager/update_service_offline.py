"""Guidance for updating a solet whose service is offline."""

import shlex
import subprocess
from dataclasses import replace
from pathlib import Path

from .errors import ManagerError
from .existing_install_adapters import ExistingInstallAdapterRegistry
from .launch_topology import launchagent_plist_path
from .models import CommandResult, InstanceInventoryRecordV2
from .update_preview import VERIFY_PREVIEW_STATUS
from .update_runtime_plan import RuntimeSeams


def disclose_offline(result: CommandResult, seams: RuntimeSeams, record: InstanceInventoryRecordV2) -> CommandResult:
    registry = ExistingInstallAdapterRegistry(record.name, Path(record.target.canonical_path), Path(record.service_identity.bridge_cli_path), None)
    try:
        healthy = seams.read_health(registry, 30).get("status") == "healthy"
    except ManagerError:
        healthy = False
    if healthy:
        return result
    name = record.name
    repair = recovery_advice(registry, seams, record)
    effect = "leaves the source as it is" if result.status == VERIFY_PREVIEW_STATUS else "changes the source"
    return replace(
        result,
        message=result.message + f"\nThe solet {name} is not running, or does not answer yet. If you approve now, the update {effect} and then stops until the solet runs. {repair}",
    )


def recovery_advice(registry: ExistingInstallAdapterRegistry, seams: RuntimeSeams, record: InstanceInventoryRecordV2) -> str:
    identity = record.service_identity
    labels = [label for label in (effective_router_label(seams, record), identity.launchagent_label) if label is not None]
    states = [_job_status(registry, seams, label) for label in labels]
    plists = [shlex.quote(str(launchagent_plist_path(seams.home, label))) for label in labels]
    action = _recovery_action(seams.uid, identity.launchagent_label, states, plists)
    home = record.service_identity.app_home or str(Path(record.target.canonical_path) / "profile")
    return f"{action} Check `{record.name} health` until healthy, then run `solet-manager update {record.name} --dry-run` again. If the solet does not start, read its logs in {home}/data/logs."


def effective_router_label(seams: RuntimeSeams, record: InstanceInventoryRecordV2) -> str | None:
    identity = record.service_identity
    if identity.router_label is not None:
        return identity.router_label
    if not identity.launchagent_label:
        return None
    label = f"{identity.launchagent_label}.router"
    try:
        return label if launchagent_plist_path(seams.home, label).is_file() else None
    except OSError:
        return None


def _job_status(registry: ExistingInstallAdapterRegistry, seams: RuntimeSeams, label: str) -> int | None:
    try:
        return seams.launchctl(registry, "print", (f"gui/{seams.uid}/{label}",), 30).returncode
    except (OSError, subprocess.SubprocessError, ManagerError):
        return None


def _recovery_action(uid: int, service: str, states: list[int | None], plists: list[str]) -> str:
    if any(state not in (0, 113) for state in states):
        return f"Launchd state is uncertain for {', '.join(plists)}. Log out and log in again or restart the Mac."
    commands = [f"launchctl bootstrap gui/{uid} {plist}" for state, plist in zip(states, plists, strict=True) if state == 113]
    if not commands:
        commands = [f"launchctl kickstart -k gui/{uid}/{service}"]
    return "Run " + " then ".join(f"`{command}`" for command in commands) + "."


def offline_guidance(registry: ExistingInstallAdapterRegistry, seams: RuntimeSeams, record: InstanceInventoryRecordV2) -> tuple[str, str]:
    return (f"The solet {record.name} is not running. The new source is in place and the update waits for the solet to run.", recovery_advice(registry, seams, record))
