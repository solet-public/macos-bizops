"""Log compaction, LM Studio server-log retention and the cron that fires them."""

from __future__ import annotations

import gzip
import logging
import os
import re
import shutil
import stat as stat_modes
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Final

from ananta.logging_setup import purge_old_logs

from platform_health_plugin.guard_support import _unwrap_response

ENSURE_SCHEDULE_PROCESS_NAME: Final[str] = "ensure_log_compaction_schedule"
SCHEDULE_CRON: Final[str] = "30 */6 * * *"
SCHEDULE_TAG: Final[str] = "log_compaction"
LM_RETENTION_DAYS: Final[int] = 30
LSOF: str = "/usr/sbin/lsof"
_LM_MONTH: Final[re.Pattern[str]] = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
_LM_LOG: Final[re.Pattern[str]] = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.[0-9]+\.log")
_LM_BATCH: Final[int] = 64  # Pinned files per lsof call, well under the open-file limit.
_DIRECTORY: Final[int] = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

logger = logging.getLogger(__name__)


def _began_before_today(log: Path) -> bool:
    with log.open("rb") as stream:
        first = stream.readline(10).decode("ascii", "replace")
    try:
        return date.fromisoformat(first) < date.today()
    except ValueError:
        return bool(first)  # No date to go by: close it, unless it is empty.


def _roll_over_running_logs(root: Path) -> set[str]:
    """Close each running log under ``root`` that began before today; return all running paths."""
    running: set[str] = set()
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).is_relative_to(root):
            running.add(handler.baseFilename)
            if isinstance(handler, RotatingFileHandler) and _began_before_today(Path(handler.baseFilename)):
                with handler.lock or handler:  # type: ignore[attr-defined]
                    handler.doRollover()
    return running


def _is_finished(path: Path, running: set[str]) -> bool:
    """A dated main log nobody writes; other files may be held open, so they only age out."""
    if path.is_symlink() or not path.is_file() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}_.*\.log(\.\d+)?", path.name) or str(path) in running:
        return False
    # Another process may still be writing a file it changed today.
    return re.sub(r"\.\d+$", "", str(path)) in running or path.stat().st_mtime <= time.time() - 86400


def compact_logs(log_dir: Path, retention_days: int) -> dict[str, int]:
    """Close each day's running log once, delete old files, archive finished main logs."""
    root = Path(os.path.abspath(log_dir))
    archive = root / "archive"
    running = _roll_over_running_logs(root)
    deleted, _ = purge_old_logs(str(root), retention_days)  # First, so a full disk is freed.
    archived = bytes_before = bytes_after = 0
    for path in sorted(root.iterdir()):
        if not _is_finished(path, running):
            continue
        stat = path.stat()
        stamp = datetime.fromtimestamp(stat.st_mtime, UTC).strftime("%Y%m%dT%H%M%S%f")
        target = archive / f"{path.name}.{stamp}.gz"
        archive.mkdir(exist_ok=True)
        partial = target.with_name(f"{target.name}.tmp")
        try:
            with path.open("rb") as source, gzip.open(partial, "wb") as packed:
                shutil.copyfileobj(source, packed)
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        path.unlink()
        archived += 1
        bytes_before += stat.st_size
        bytes_after += target.stat().st_size
    return {"files_archived": archived, "bytes_before": bytes_before, "bytes_after": bytes_after, "files_deleted": deleted}


def _identity(found: os.stat_result) -> tuple[int, int, int, int]:
    return found.st_dev, found.st_ino, found.st_mtime_ns, found.st_size


@dataclass(frozen=True)
class _LmLog:
    month: str
    name: str
    day: date
    found: os.stat_result


def _lm_day(month: str, name: str) -> date | None:
    matched = _LM_LOG.fullmatch(name)
    if matched is None or not matched[1].startswith(f"{month}-"):
        return None
    try:
        return date.fromisoformat(matched[1])
    except ValueError:
        return None


def _lm_logs(root_fd: int, report: dict[str, int]) -> list[_LmLog]:
    logs: list[_LmLog] = []
    for month in sorted(os.listdir(root_fd)):
        if not _LM_MONTH.fullmatch(month):
            continue
        try:
            if not stat_modes.S_ISDIR(os.stat(month, dir_fd=root_fd, follow_symlinks=False).st_mode):
                continue
            month_fd = os.open(month, _DIRECTORY, dir_fd=root_fd)
            try:
                for name in sorted(os.listdir(month_fd)):
                    day = _lm_day(month, name)
                    if day is None:
                        continue
                    found = os.stat(name, dir_fd=month_fd, follow_symlinks=False)
                    if stat_modes.S_ISREG(found.st_mode):
                        logs.append(_LmLog(month, name, day, found))
            finally:
                os.close(month_fd)
        except OSError as error:
            report["lm_errors"] += 1
            logger.warning("LM Studio log folder %s was not read: %s", month, error)
    return logs


def _run_lsof(paths: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run([LSOF, "-nP", "-FpfDi", "--", *paths], capture_output=True, text=True, timeout=60, check=False)


def _holders(paths: list[str]) -> dict[tuple[int, int], set[int]]:
    """Which processes hold each (device, inode); raises when lsof's answer cannot be trusted."""
    done = _run_lsof(paths)
    # This process holds every path asked about, so a complete answer exits 0 without a word on stderr.
    if done.returncode != 0 or done.stderr.strip():
        raise ValueError(f"lsof exit {done.returncode}: {done.stderr.strip()[:200]}")
    holders: dict[tuple[int, int], set[int]] = {}
    pid = device = None
    for line in done.stdout.splitlines():
        field, value = line[:1], line[1:]
        if field == "p":
            pid = int(value)
        elif field == "f":
            device = None
        elif field == "D":
            device = int(value, 16)
        elif field == "i" and pid is not None and device is not None:
            holders.setdefault((device, int(value)), set()).add(pid)
    return holders


def _pin(root_fd: int, log: _LmLog) -> tuple[int, int]:
    """Open the month folder and the file, and require the file that was listed."""
    month_fd = os.open(log.month, _DIRECTORY, dir_fd=root_fd)
    try:
        file_fd = os.open(log.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=month_fd)
    except OSError:
        os.close(month_fd)
        raise
    if _identity(os.fstat(file_fd)) != _identity(log.found):
        os.close(file_fd)
        os.close(month_fd)
        raise OSError("the file changed since it was listed")
    return month_fd, file_fd


def _unlink_pinned(root_fd: int, month_fd: int, log: _LmLog) -> None:
    pinned = os.fstat(month_fd)
    current = os.stat(log.month, dir_fd=root_fd, follow_symlinks=False)
    if (current.st_dev, current.st_ino) != (pinned.st_dev, pinned.st_ino) or _identity(os.stat(log.name, dir_fd=month_fd, follow_symlinks=False)) != _identity(log.found):
        raise OSError("the file or its folder was replaced")
    os.unlink(log.name, dir_fd=month_fd)


def _delete_unheld(root_fd: int, month_fd: int, log: _LmLog, holders: dict[tuple[int, int], set[int]], report: dict[str, int]) -> None:
    pids = holders.get((log.found.st_dev, log.found.st_ino), set())
    if os.getpid() not in pids:
        report["lm_errors"] += 1
        logger.warning("LM Studio log %s was kept: lsof did not see it", log.name)
        return
    if len(pids) > 1:
        report["lm_files_open"] += 1
        return
    try:
        _unlink_pinned(root_fd, month_fd, log)
        report["lm_files_deleted"] += 1
    except OSError as error:
        report["lm_errors"] += 1
        logger.warning("LM Studio log %s was kept: %s", log.name, error)


def _delete_batch(root_fd: int, root: Path, batch: list[_LmLog], report: dict[str, int]) -> None:
    pinned: list[tuple[_LmLog, int, int]] = []
    try:
        for log in batch:
            try:
                pinned.append((log, *_pin(root_fd, log)))
            except OSError as error:
                report["lm_errors"] += 1
                logger.warning("LM Studio log %s was kept: %s", log.name, error)
        if not pinned:
            return
        try:
            holders = _holders([str(root / log.month / log.name) for log, _, _ in pinned])
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            report["lm_errors"] += 1
            logger.warning("LM Studio logs were kept, open files are unknown: %s", error)
            return
        for log, month_fd, _ in pinned:
            _delete_unheld(root_fd, month_fd, log, holders, report)
    finally:
        for _, month_fd, file_fd in pinned:
            os.close(file_fd)
            os.close(month_fd)


def _open_lm_root(home: Path) -> int:
    """Open ``<home>/.lmstudio/server-logs`` without following a link below the home folder."""
    current = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    for part in (".lmstudio", "server-logs"):
        try:
            current, parent = os.open(part, _DIRECTORY, dir_fd=current), current
        except OSError:
            os.close(current)
            raise
        os.close(parent)
    return current


def purge_lm_server_logs(home: Path, now: float) -> dict[str, int]:
    """Delete LM Studio server logs whose name date and last write are both over 30 days old.

    The most recently written log and every log another process holds open stay.
    """
    report = {"lm_files_deleted": 0, "lm_files_open": 0, "lm_errors": 0}
    cutoff = now - LM_RETENTION_DAYS * 86400
    try:
        root_fd = _open_lm_root(home)
    except FileNotFoundError:
        return report
    except OSError as error:
        report["lm_errors"] += 1
        logger.warning("LM Studio server logs were not read: %s", error)
        return report
    try:
        logs = _lm_logs(root_fd, report)
        newest = max((log.found.st_mtime_ns for log in logs), default=0)
        oldest_kept = date.fromtimestamp(cutoff)
        expired = [log for log in logs if log.day < oldest_kept and log.found.st_mtime < cutoff and log.found.st_mtime_ns != newest]
        for start in range(0, len(expired), _LM_BATCH):
            _delete_batch(root_fd, home / ".lmstudio" / "server-logs", expired[start : start + _LM_BATCH], report)
    finally:
        os.close(root_fd)
    return report


def ensure_log_compaction_schedule(scheduling_service: object) -> dict[str, Any]:
    """Create the cron unless a schedule already carries its tag."""
    state = {"flow_id": "flow-log-compaction", "session_id": "sess-log-compaction"}
    existing = _unwrap_response(scheduling_service.get_schedules_by_tag(tag=SCHEDULE_TAG, state=state), action="get_schedules_by_tag")  # type: ignore[attr-defined]
    if existing.get("schedules"):
        return {"status": "already_present", "tag": SCHEDULE_TAG}
    # A literal actions list: gate C5.1 reads it to grant the EDGE_SINK exemption.
    response = scheduling_service.create_cron_schedule(cron_expression=SCHEDULE_CRON, actions=[{"process_key": "plugin::platform_health_plugin::compact_logs", "arguments": {}}], label="Log compaction", tags=[SCHEDULE_TAG], state=state)  # type: ignore[attr-defined]
    created = _unwrap_response(response, action="create_cron_schedule")
    return {"status": "created", "tag": SCHEDULE_TAG, "cron_expression": SCHEDULE_CRON, "schedule_id": created.get("schedule_id")}
