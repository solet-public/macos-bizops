"""Read advisory provider windows from a managed Codex session's own rollout."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal, cast

from .provider_window_readings import record_provider_window_reading
from .session_hosts import AGENT_RUNTIME_CODEX

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from datetime import date
    from pathlib import Path

    from ananta.interfaces.state_management_interface import StateManagementInterface

RolloutAdvisory = Literal["rollout_absent", "rollout_ambiguous"]
ReadingAdvisory = Literal[
    "rollout_absent",
    "rollout_ambiguous",
    "rollout_unreadable",
    "telemetry_unavailable",
    "reset_unavailable",
    "state_write_failed",
]
_WINDOW_SLOTS = ("primary", "secondary")
_WINDOW_NAMES = {300: "five-hour", 10080: "weekly"}
_READING_LIFETIME = timedelta(minutes=15)


@dataclass(frozen=True)
class Window:
    slot: str
    name: str
    used_percent: float
    resets_at: datetime | None


@dataclass(frozen=True)
class WindowSnapshot:
    session_id: str
    as_of: datetime
    ordinal: int
    windows: tuple[Window, ...]
    credits: bool | None
    later_usage: bool
    usage: bool


def _object(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _line(raw: bytes) -> dict[str, object]:
    try:
        return _object(json.loads(raw))
    except (ValueError, RecursionError):
        return {}


def _instant(value: object) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
        if isinstance(stamp, datetime) and stamp.utcoffset() is not None:
            return stamp.astimezone(UTC)
    except (ValueError, OverflowError):
        return None
    return None


def _meta(raw: bytes) -> tuple[dict[str, object], datetime | None]:
    line = _line(raw)
    if line.get("type") != "session_meta":
        return {}, None
    payload = _object(line.get("payload"))
    return payload, _instant(payload.get("timestamp"))


def _bucket_matches(directory: Path, workspace: str, created_at: datetime) -> Iterator[Path]:
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return
    for path in entries:
        if not (path.name.startswith("rollout-") and path.suffix == ".jsonl") or path.is_symlink():
            continue
        with path.open("rb") as stream:
            payload, started_at = _meta(stream.readline())
        if payload.get("cwd") == workspace and started_at is not None and started_at >= created_at:
            yield path


def find_rollout(sessions_root: Path, workspace: str, created_at: datetime, local_date: date) -> Path | RolloutAdvisory:
    """Resolve by exact workspace and session start within three local date buckets."""
    match = None
    try:
        for offset in (-1, 0, 1):
            directory = sessions_root / (local_date + timedelta(days=offset)).strftime("%Y/%m/%d")
            for path in _bucket_matches(directory, workspace, created_at):
                if match is not None:
                    return "rollout_ambiguous"
                match = path
    except OSError:
        return "rollout_absent"
    return match if match is not None else "rollout_absent"


def _reset(value: object, as_of: datetime) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        stamp = datetime.fromtimestamp(value, UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return stamp if stamp > as_of else None


def _windows(limits: dict[str, object], as_of: datetime) -> tuple[Window, ...]:
    windows: list[Window] = []
    for slot in _WINDOW_SLOTS:
        value = limits.get(slot)
        if value is None:
            continue
        fields = _object(value)
        percent = fields.get("used_percent")
        if isinstance(percent, bool) or not isinstance(percent, (int, float)) or not 0 <= percent <= 100:
            return ()
        minutes = fields.get("window_minutes")
        name = _WINDOW_NAMES.get(minutes, slot) if type(minutes) is int else slot
        if windows and windows[0].name == name:
            name = slot
        windows.append(Window(slot, name, float(percent), _reset(fields.get("resets_at"), as_of)))
    return tuple(windows)


def _has_usage(payload: dict[str, object]) -> bool:
    info = _object(payload.get("info"))
    total = _object(info.get("last_token_usage")).get("total_tokens")
    return type(total) is int and total > 0


def _token_counts(stream: Iterator[bytes], started_at: datetime, ended_at: datetime | None) -> Iterator[tuple[datetime, int, dict[str, object]]]:
    for ordinal, raw in enumerate(stream, start=2):
        event = _line(raw)
        if event.get("type") != "event_msg":
            continue
        payload = _object(event.get("payload"))
        if payload.get("type") != "token_count":
            continue
        stamp = _instant(event.get("timestamp"))
        if stamp is not None and stamp >= started_at and (ended_at is None or stamp <= ended_at):
            yield stamp, ordinal, payload


def _select_snapshot(session_id: str, counts: Iterator[tuple[datetime, int, dict[str, object]]]) -> WindowSnapshot | None:
    latest: WindowSnapshot | None = None
    last_usage = (datetime.min.replace(tzinfo=UTC), 0)
    for stamp, ordinal, payload in counts:
        order = (stamp, ordinal)
        usage = _has_usage(payload)
        if usage:
            last_usage = max(last_usage, order)
        if latest is not None and order <= (latest.as_of, latest.ordinal):
            continue
        limits = _object(payload.get("rate_limits"))
        windows = _windows(limits, stamp)
        if windows:
            credits = _object(limits.get("credits")).get("has_credits")
            latest = WindowSnapshot(session_id, stamp, ordinal, windows, credits if isinstance(credits, bool) else None, False, usage)
    if latest is not None and last_usage > (latest.as_of, latest.ordinal):
        return replace(latest, later_usage=True)
    return latest


def latest_window_snapshot(path: Path, *, ended_at: datetime | None = None) -> WindowSnapshot | None:
    """Select the latest complete provider snapshot inside the rollout's lifetime."""
    with path.open("rb") as stream:
        meta, started_at = _meta(stream.readline())
        session_id = meta.get("id")
        if not isinstance(session_id, str) or not session_id.strip() or started_at is None:
            return None
        return _select_snapshot(session_id, _token_counts(stream, started_at, ended_at))


def _expires_at(snapshot: WindowSnapshot, window: Window) -> datetime:
    expiry = snapshot.as_of + _READING_LIFETIME
    return min(expiry, window.resets_at) if window.resets_at is not None else expiry


def _reading(snapshot: WindowSnapshot, window: Window, expiry: datetime) -> dict[str, object]:
    spent = window.used_percent == 100
    working = snapshot.later_usage or (snapshot.usage and not (spent and snapshot.credits is True))
    funding = {True: "credits_available", False: "credits_unavailable", None: "unknown"}[snapshot.credits]
    return {
        "runtime": AGENT_RUNTIME_CODEX,
        "provider": "openai",
        "source_session_id": snapshot.session_id,
        "source_event_key": f"codex:{snapshot.session_id}:{snapshot.ordinal}:{window.slot}",
        "window_name": window.name,
        "used_percent": window.used_percent,
        "window_status": "spent" if spent else "remaining",
        "funding_status": funding,
        "call_status": "working" if working else "unknown",
        "as_of": snapshot.as_of.isoformat(),
        "resets_at": window.resets_at.isoformat() if window.resets_at is not None else None,
        "expires_at": expiry.isoformat(),
    }


def _ended_snapshot(row: Mapping[str, object], sessions_root: Path, now: datetime) -> WindowSnapshot | ReadingAdvisory:
    workspace = row.get("workspace")
    created_at = _instant(row.get("created_at"))
    if not isinstance(workspace, str) or not workspace or created_at is None:
        return "rollout_absent"
    ended_at = _instant(row.get("last_transition_at")) if "last_transition_at" in row else now
    if ended_at is None:
        return "telemetry_unavailable"
    try:
        rollout = find_rollout(sessions_root, workspace, created_at, ended_at.astimezone().date())
        if isinstance(rollout, str):
            return rollout
        snapshot = latest_window_snapshot(rollout, ended_at=ended_at)
    except OSError:
        return "rollout_unreadable"
    return snapshot if snapshot is not None else "telemetry_unavailable"


def record_ended_codex_window(
    state: StateManagementInterface,
    row: Mapping[str, object],
    sessions_root: Path,
    now: datetime,
) -> ReadingAdvisory | None:
    """Record advisory telemetry, leaving the completed end independent of its outcome."""
    snapshot = _ended_snapshot(row, sessions_root, now)
    if isinstance(snapshot, str):
        return snapshot
    write_failed = False
    for window in snapshot.windows:
        expiry = _expires_at(snapshot, window)
        # The writer validates freshness at its supplied clock and uses that
        # clock for recorded_at. Use observation time for expired telemetry
        # so readback shows the original lifetime and marks the reading stale.
        write_at = now if now < expiry else snapshot.as_of
        try:
            record_provider_window_reading(state, _reading(snapshot, window, expiry), write_at)
        except Exception:  # noqa: BLE001 — one window's write fault leaves the others eligible
            write_failed = True
    if write_failed:
        return "state_write_failed"
    return "reset_unavailable" if any(window.resets_at is None for window in snapshot.windows) else None
