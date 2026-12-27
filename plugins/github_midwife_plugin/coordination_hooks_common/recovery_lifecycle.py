"""Recovery lifecycle: canonical stdlib Python 3.11 recovery component.

Part of one shared engine; working_tree_recovery is its public facade.
"""

from __future__ import annotations

import sys
import time

import custody_store as store
from recovery_metadata import content_key
from recovery_packets import Recovery
from recovery_types import Json, RecoveryError


def correct(recovery: Recovery, save_id: str, note: str) -> str:
    parts, manifest, state = recovery.find(save_id)
    if state != "present":
        raise RecoveryError("recovery_stale_state", f"packet is {state}; reread show before correction")
    successor = {**manifest, "predecessor": parts[-1], "note": note}
    payloads = {entry["sha256"]: store.Payload.from_path(recovery.root, "/".join((*parts, "payload", entry["sha256"])), manifest["binding"]["object_format"], sha256=entry["sha256"], oid=entry["oid"]) for entry in manifest["entries"] if entry["sha256"]}
    result = recovery.publish(successor, payloads)
    recovery.log("correct", result.packet_id, predecessor=parts[-1], note=note, folder_key=manifest["folder_key"], trigger=manifest["trigger"], session_key=content_key([manifest["tool"], manifest["session_id"]]), copied_payloads=result.copied_payloads)
    return result.packet_id


def _transition(recovery: Recovery, save_id: str, expected_state: str, action: str) -> str:
    parts, manifest, state = recovery.find(save_id)
    if expected_state != state:
        raise RecoveryError("recovery_stale_state", f"packet is {state}; reread show before {action}")
    original = ("packets", manifest["folder_key"], parts[-1])
    observation = store.observe_packet(recovery.root, original)
    if observation.state != state:
        raise RecoveryError("recovery_stale_state", "packet changed after read")
    _check_grace(recovery, parts[-1], manifest["folder_key"], action)
    # The row precedes the move to trash, so the grace never counts from an older one.
    if action == "forget":
        recovery.log(action, parts[-1], folder_key=manifest["folder_key"])
    operation = {"forget": store.trash, "unforget": store.untrash, "purge": store.purge}[action]
    operation(recovery.root, original, expected=observation)
    if action != "forget":
        recovery.log(action, parts[-1], folder_key=manifest["folder_key"])
    return parts[-1]


def _check_grace(recovery: Recovery, packet_id: str, folder_key: str, action: str) -> None:
    """A trashed packet with no retirement row counts as retired now."""
    retired = _retirements(recovery.history()).get(packet_id)
    age = time.time() - retired[0] if retired else 0.0
    if action == "unforget" and retired and age >= recovery.limits.trash_seconds:
        raise RecoveryError("trash_grace_expired", "bytes remain readable until purge")
    if action == "purge" and (not retired or age < recovery.limits.trash_seconds):
        if not retired:
            recovery.log("prune", packet_id, folder_key=folder_key)
        raise RecoveryError("trash_grace_active")


def _retirements(history: list[Json]) -> dict[str, tuple[float, str]]:
    """The latest forget or prune row of each packet: its time and folder."""
    latest: dict[str, tuple[float, str]] = {}
    for row in history:
        if row.get("action") in {"forget", "prune"} and float(row["at"]) >= latest.get(row["save_id"], (0.0, ""))[0]:
            latest[row["save_id"]] = float(row["at"]), row.get("folder_key", "")
    return latest


def forget(recovery: Recovery, save_id: str, expected_state: str) -> str:
    return _transition(recovery, save_id, expected_state, "forget")


def unforget(recovery: Recovery, save_id: str, expected_state: str) -> str:
    return _transition(recovery, save_id, expected_state, "unforget")


def _purge_aged(recovery: Recovery, parts: tuple[str, ...], retired: tuple[float, str] | None) -> bool:
    """Purge one trashed packet past its grace; one with no row starts its grace now."""
    folder_key = retired[1] if retired else ""
    if not folder_key:
        try:
            folder_key = recovery.read_manifest(parts)["folder_key"]
        except (OSError, ValueError, KeyError, TypeError, RecoveryError, store.CustodyStoreError) as exc:
            print(f"[recovery] trashed packet kept, unreadable: {parts[-1]}: {exc}", file=sys.stderr)
            return False
    if not retired:
        recovery.log("prune", parts[-1], folder_key=folder_key)
        return False
    if time.time() - retired[0] < recovery.limits.trash_seconds:
        return False
    original = ("packets", folder_key, parts[-1])
    try:
        observation = store.observe_packet(recovery.root, original)
        if observation.state != "trashed":
            return False
        store.purge(recovery.root, original, expected=observation)
    except store.CustodyStoreError as exc:
        # The same save published again after retirement: keep both, go on.
        print(f"[recovery] trashed packet kept: {parts[-1]}: {exc}", file=sys.stderr)
        return False
    recovery.log("purge", parts[-1], folder_key=folder_key)
    return True


def _purge_all(recovery: Recovery, deadline: float | None) -> list[str]:
    rows = _retirements(recovery.history())
    purged: list[str] = []
    for parts in recovery.packet_paths(include_trash=True):
        if deadline is not None and time.monotonic() >= deadline:
            break
        if parts[0] == "trash" and _purge_aged(recovery, parts, rows.get(parts[-1])):
            purged.append(parts[-1])
    return purged


def purge(recovery: Recovery, save_id: str | None = None, *, deadline: float | None = None) -> list[str]:
    """Purge one trashed save, or every aged one; present packets are never read."""
    purged: list[str] = []
    if save_id:
        parts, _manifest, state = recovery.find(save_id)
        if state == "trashed":
            purged.append(_transition(recovery, parts[-1], "trashed", "purge"))
    else:
        purged = _purge_all(recovery, deadline)
    if (recovery.root / "pool").exists() and (purged or deadline is None):
        store.sweep_pool(recovery.root)
    return purged
