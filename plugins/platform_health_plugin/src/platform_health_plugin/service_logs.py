"""Pack the log files launchd keeps open for this solet's router and autostart service."""

from __future__ import annotations

import gzip
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

SERVICE_LOG_DIR: Final[Path] = Path.home() / ".ananta" / "logs"
PACK_EVERY_DAYS: Final[int] = 7


def _packs(archive: Path, name: str) -> list[Path]:
    return [path for path in archive.glob(f"{name}.*.gz") if path.is_file()]


def _pack(log: Path, target: Path) -> None:
    """Copy ``log`` into ``target``, then empty it in place: its writer holds it open for appending."""
    partial = target.with_name(f"{target.name}.tmp")
    try:
        with log.open("rb+") as source, gzip.open(partial, "wb") as packed:
            shutil.copyfileobj(source, packed)
            packed.close()
            partial.replace(target)
            source.truncate(0)
    finally:
        partial.unlink(missing_ok=True)


def compact_service_logs(log_dir: Path, solet_name: str, retention_days: int) -> dict[str, int]:
    """Once a week pack each service log of this solet; delete its packs older than the setting.

    The folder is shared with other programs, so only these three names are touched.
    """
    archive = log_dir / "archive"
    now = time.time()
    packed = deleted = 0
    for name in ("router.log", "router.err", f"{solet_name}_autostart.log"):
        for old in _packs(archive, name):
            if old.stat().st_mtime < now - retention_days * 86400:
                old.unlink(missing_ok=True)
                deleted += 1
        log = log_dir / name
        if log.is_symlink() or not log.is_file() or not log.stat().st_size:
            continue
        if any(pack.stat().st_mtime > now - PACK_EVERY_DAYS * 86400 for pack in _packs(archive, name)):
            continue
        archive.mkdir(exist_ok=True)
        _pack(log, archive / f"{name}.{datetime.now(UTC):%Y%m%dT%H%M%S%f}.gz")
        packed += 1
    return {"service_logs_packed": packed, "service_packs_deleted": deleted}
