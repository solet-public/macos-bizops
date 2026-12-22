"""Durable full-battery requests and linked attempt history.

This store shares the proof journal's owner/CAS/locking implementation, in a
distinct namespace. A running record is never a PASS. Only a worker holding
the run exclusion may append its interruption and start a linked attempt.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import shutil
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quality_gates.smoke_budgets import load_budgets
from quality_gates.smoke_identity import digest
from quality_gates.smoke_pass_store import CAP_SECONDS, SmokePassStore, default_store_root

_CALIBRATION_ROWS = Path(__file__).with_name("smoke_budgets.json")
_CAMPAIGN_KEY = re.compile(r"[0-9a-f]{64}\Z")


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def full_clean(result: Mapping[str, Any]) -> bool:
    """A whole-battery result with every registered smoke passed first time: the one meaning of clean.

    The worker reads the newest clean campaign as its last success and ``CampaignStore.prune`` keeps it,
    so both use this one definition and cannot disagree about which campaign that is.
    """
    summary = result.get("summary", {})
    return result.get("result") == "passed" and result.get("exit_code") == 0 and summary.get("total", 0) > 0 and summary.get("total") == summary.get("passed") and not summary.get("retried_count") and not result.get("timed_out")


class CampaignStore:
    """Append queued, running and closed campaign states."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or default_store_root().parent / "full-campaigns-v1"
        self.journal = SmokePassStore(self.root)

    def get(self, key: str) -> dict[str, Any] | None:
        history = self.journal.history(key)
        return {**history[-1]["payload"], "version": history[-1]["version"]} if history else None

    def all(self) -> list[dict[str, Any]]:
        return [value for path in sorted(self.root.glob("*")) if len(path.name) == 64 and (value := self.get(path.name)) is not None]

    def write(self, key: str, state: Mapping[str, Any], *, expected_version: int, reason: str) -> dict[str, Any]:
        self.journal._append(key, "campaign", state, expected_version=expected_version, principal=f"local-uid:{os.getuid()}", reason=reason)
        return self.get(key) or {}

    def enqueue(self, request: Mapping[str, Any]) -> dict[str, Any]:
        key = digest(request)
        existing = self.get(key)
        if existing:
            return existing
        return self.write(key, {"campaign_id": key, "request": dict(request), "state": "queued", "queued_at": utc_now(), "attempts": []}, expected_version=0, reason="accepted full battery request")

    def prune(self, now: float | None = None, *, cap_seconds: int = CAP_SECONDS) -> dict[str, int]:
        """End every closed campaign that closed more than ``cap_seconds`` ago, with the results files it wrote beside it.

        Kept: a queued or running campaign, the newest clean closed campaign (the worker reads it as its last
        success), a campaign whose failure notice is still due, and anything that is not a campaign folder: a name
        that is not 64 hex characters, a symlink, ``worker.lock``. A campaign is dated by its own ``finished_at``.
        A folder whose record cannot be read is counted and kept until its own age passes the cap. Only the worker
        holding ``exclusion`` calls this; a campaign that vanishes meanwhile is already ended.
        """
        cutoff = (time.time() if now is None else now) - cap_seconds
        folders = self._records()
        newest_clean = _newest_clean(folders)
        kept = removed = unreadable = 0
        for path, row in folders.items():
            ended, unread = _has_ended(path, row, cutoff, keep=path == newest_clean)
            unreadable += unread
            if ended:
                self._end(path)
                removed += 1
            else:
                kept += 1
        return {"kept": kept, "removed": removed, "unreadable": unreadable}

    def _records(self) -> dict[Path, dict[str, Any] | None]:
        """Every campaign folder (a 64-hex name, not a symlink) with its current record, or None where it cannot be read."""
        folders = (path for path in self.root.iterdir() if _CAMPAIGN_KEY.fullmatch(path.name) and not path.is_symlink() and path.is_dir())
        return {path: self._record(path.name) for path in folders}

    def _end(self, folder: Path) -> None:
        """Remove a campaign's results files, then its folder: a failure part-way leaves the folder, so the next pass retries."""
        for results in self.root.glob(f"{folder.name}.*"):
            results.unlink(missing_ok=True)
        try:
            shutil.rmtree(folder)
        except FileNotFoundError:
            pass

    def _record(self, key: str) -> dict[str, Any] | None:
        """The campaign's current record, or None when its journal is empty or cannot be read."""
        try:
            return self.get(key)
        except (ValueError, OSError, KeyError, TypeError):
            return None

    @contextmanager
    def exclusion(self) -> Generator[bool]:
        """Host-external single worker; never inspect or terminate processes."""
        self.journal._authorize(f"local-uid:{os.getuid()}")
        descriptor = os.open(self.root / "worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "a+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                try:
                    yield True
                finally:
                    fcntl.flock(handle, fcntl.LOCK_UN)


def _newest_clean(folders: Mapping[Path, Mapping[str, Any] | None]) -> Path | None:
    """The closed campaign with the latest finish whose result is clean: the one the worker reads as its last success."""
    clean = [(str(row.get("finished_at", "")), path) for path, row in folders.items() if row is not None and row.get("state") == "closed" and full_clean(row.get("result", {}))]
    return max(clean)[1] if clean else None


def _has_ended(folder: Path, row: Mapping[str, Any] | None, cutoff: float, *, keep: bool) -> tuple[bool, bool]:
    """(ended, unreadable) for one campaign folder; ``cutoff`` is the oldest time a campaign may still be kept from."""
    if row is not None:
        if keep or row.get("state") != "closed" or (row.get("notice") or {}).get("status") == "due":
            return False, False
        try:
            return datetime.fromisoformat(row["finished_at"]).timestamp() < cutoff, False
        except (KeyError, ValueError, TypeError):
            pass
    return folder.stat().st_mtime < cutoff, True


def campaign_budget(directory: Path, *, registered_count: int, per_smoke_seconds: int = 120, entries: Sequence[str] = ()) -> dict[str, Any]:
    """Use physical whole-battery timings, or disclose a conservative bound.

    Three times a measured maximum matches the existing smoke-budget policy.
    An uncalibrated initial run sums per-entry historical estimates: an
    entry's retained calibration row in smoke_budgets.json, else the runner's
    retained historical row, else ``per_smoke_seconds``. Those rows are
    evidence for this advisory estimate only; the runner applies no execution
    deadline. The bound is not mislabeled a measured duration or limited by
    the obsolete 900s suite cap.
    """
    measurements: list[tuple[float, str]] = []
    for path in sorted(directory.glob("*.json"))[-100:]:
        try:
            row = json.loads(path.read_bytes())
            start, end = datetime.fromisoformat(row["started_at"]), datetime.fromisoformat(row["finished_at"])
            seconds = (end - start).total_seconds()
            if seconds > 0 and row.get("result") == "passed" and row.get("summary", {}).get("total") == registered_count:
                measurements.append((seconds, str(path)))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if measurements:
        seconds, path = max(measurements)
        return {"seconds": math.ceil(seconds * 3), "basis": "3x measured full battery wall", "evidence": path, "advisory": None}
    from quality_gates.run_smokes import _HISTORICAL_ENTRY_BUDGETS_SECONDS

    estimates = {**_HISTORICAL_ENTRY_BUDGETS_SECONDS, **load_budgets(_CALIBRATION_ROWS)}
    bound = sum(max(per_smoke_seconds, estimates.get(entry, per_smoke_seconds)) for entry in entries) if entries else max(1, registered_count) * max([per_smoke_seconds, *estimates.values()])
    return {"seconds": bound * 3, "basis": "conservative serial per-entry bounds plus setup headroom", "evidence": None, "advisory": "whole-battery timing UNKNOWN; calibrate after first physical campaign"}
