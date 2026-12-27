#!/usr/bin/env python3
"""Smoke: the log compaction on real files in a scratch folder (no pytest).

Run:
    .venv/bin/python3 plugins/platform_health_plugin/tests/log_archive_smoke.py
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from datetime import date, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "platform_health_plugin" / "src"))

from ananta.core.config.config_manager import initialize_config  # noqa: E402
from ananta.logging_setup import configured_log_retention_days  # noqa: E402
from platform_health_plugin import log_archive, service_logs  # noqa: E402
from platform_health_plugin.plugin import PlatformHealthPlugin  # noqa: E402

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _write(path: Path, content: bytes, age_days: float = 0.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))


def _archived(log_dir: Path) -> dict[bytes, str]:
    return {gzip.decompress(p.read_bytes()): p.relative_to(log_dir / "archive").as_posix() for p in (log_dir / "archive").rglob("*.gz")}


def test_compaction(log_dir: Path) -> None:
    finished = log_dir / "2020-01-02_profile.log"
    nested = log_dir / "plugin_logs" / "p" / "p.log"
    backup = log_dir / "2020-01-02_profile.log.1"
    other_live = log_dir / "2020-01-04_profile.log"
    spawn = log_dir / "green_spawn_x.log"
    seat = log_dir / "seat-Main-x.debug.log"
    stacks = log_dir / "faulthandler_stacks.log"
    expired = log_dir / "expired.log"
    expired_archive = log_dir / "archive" / "expired.log.gz"
    running = log_dir / "2020-01-03_profile.log"
    _write(finished, b"finished\n" * 100, age_days=3)
    _write(nested, b"nested\n", age_days=3)
    _write(backup, b"backup\n", age_days=2)
    _write(other_live, b"other\n", age_days=0.5)
    _write(spawn, b"spawn\n", age_days=25 / 24)
    _write(seat, b"seat\n", age_days=25 / 24)
    _write(stacks, b"stacks\n", age_days=90)
    _write(expired, b"expired\n", age_days=40)
    _write(expired_archive, gzip.compress(b"ancient\n"), age_days=40)

    handler = RotatingFileHandler(running, maxBytes=0, backupCount=5)
    logging.getLogger().addHandler(handler)
    try:
        logging.getLogger().error("first day line")
        report = log_archive.compact_logs(log_dir, 30)
        logging.getLogger().error("second line")
        packed = _archived(log_dir)
        _check(b"finished\n" * 100 in packed and not finished.exists(), "finished file is a .gz with the same bytes and is gone")
        _check(nested.exists(), "a file in a subfolder is left alone")
        _check(spawn.exists() and seat.exists(), "a spawn log and a seat debug log quiet for 25 hours are left alone")
        _check(b"backup\n" in packed and not backup.exists(), "an old rotated backup is archived")
        _check(any(b"first day line" in body for body in packed), "the closed part of the running log is archived")
        _check(running.read_bytes().strip() == b"second line", "the running log goes on under its name")
        _check(other_live.read_bytes() == b"other\n", "another process's main log changed in the last 24 hours is left alone")
        _check(stacks.read_bytes() == b"stacks\n", "the faulthandler file is left alone, however old")
        _check(not expired.exists() and b"expired\n" not in packed, "a file older than the setting is deleted")
        _check(not expired_archive.exists(), "an old file in the archive is deleted")
        _check(report["files_archived"] == 3 and report["files_deleted"] == 2, f"report counts (got {report})")
        _check(report["bytes_before"] > 900 and 0 < report["bytes_after"] < report["bytes_before"], "report bytes before and after")

        second = log_archive.compact_logs(log_dir, 30)
        again = _archived(log_dir)
        _check(set(packed) < set(again) and second["files_archived"] == 1, "a second run the same day loses nothing")
        _check(any(b"second line" in body for body in again), "the second run archives the next closed part")
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()


def test_only_a_log_begun_before_today_is_closed(log_dir: Path) -> None:
    for days_ago, rolled in ((0, False), (1, True)):
        running = log_dir / f"2020-01-0{days_ago + 5}_running.log"
        line = f"{date.today() - timedelta(days=days_ago)} 08:00:00,000 - started\n"
        _write(running, line.encode())
        handler = RotatingFileHandler(running, maxBytes=0, backupCount=5)
        logging.getLogger().addHandler(handler)
        try:
            log_archive.compact_logs(log_dir, 30)
            closed = line.encode() in _archived(log_dir)
            kept = running.read_bytes() == line.encode()
        finally:
            logging.getLogger().removeHandler(handler)
            handler.close()
        _check((closed, kept) == (rolled, not rolled), f"a running log that began {days_ago} day(s) ago is rolled: {rolled}")


def test_failed_write_keeps_the_original(log_dir: Path) -> None:
    source = log_dir / "2020-01-02_keep.log"
    _write(source, b"precious\n", age_days=3)
    real_copy = log_archive.shutil.copyfileobj

    def refuse(*_args: Any) -> None:
        raise OSError("disk full")

    log_archive.shutil.copyfileobj = refuse
    try:
        log_archive.compact_logs(log_dir, 30)
        raised = False
    except OSError:
        raised = True
    finally:
        log_archive.shutil.copyfileobj = real_copy
    _check(raised and source.read_bytes() == b"precious\n", "a failed .gz write raises and leaves the original")
    _check(not list((log_dir / "archive").rglob("*.*")), "no partial file stays in the archive")


def test_service_logs_are_packed_once_a_week(log_dir: Path) -> None:
    def run() -> tuple[int, int]:
        report = service_logs.compact_service_logs(log_dir, "one", 30)
        return report["service_logs_packed"], report["service_packs_deleted"]

    others = [log_dir / "two_autostart.log", log_dir / "archive" / "other-program.log.gz"]
    for other in others:
        _write(other, b"not ours\n", age_days=90)
    with (log_dir / "router.err").open("ab", buffering=0) as writer:  # launchd holds it open like this
        writer.write(b"first\n")
        _check(run() == (1, 0), "a service log that was never packed is packed")
        writer.write(b"second\n")
        _check((log_dir / "router.err").read_bytes() == b"second\n", "its writer goes on in the emptied file")
        _check(run() == (0, 0), "it is not packed again in the same week")
        for pack in (log_dir / "archive").glob("router.err.*"):
            _check(gzip.decompress(pack.read_bytes()) == b"first\n", "the pack holds what the file held")
            _write(pack, pack.read_bytes(), age_days=8)
        _check(run() == (1, 0), "a week later it is packed again")
        for pack in (log_dir / "archive").glob("router.err.*"):
            _write(pack, pack.read_bytes(), age_days=31)
        _check(run() == (0, 2), "packs older than the setting are deleted, and an empty log is not packed")
    _check(all(other.read_bytes() == b"not ours\n" for other in others), "other programs' files in the folder stay, however old")


def test_one_setting(app_home: Path) -> None:
    initialize_config(str(app_home))
    _check(configured_log_retention_days() == 30, "default is 30 days")
    (app_home / "config" / "plugins" / "ananta.json").write_text(json.dumps({"log_retention_days": 3}))
    initialize_config(str(app_home))
    _check(configured_log_retention_days() == 3, "config/plugins/ananta.json sets the days")


class _Scheduler:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    def get_schedules_by_tag(self, tag: str, state: dict[str, str]) -> dict[str, Any]:
        found = [c for c in self.created if tag in c["tags"]]
        return {"action_status": "completed", "data": {"schedules": found}}

    def create_cron_schedule(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        return {"action_status": "completed", "data": {"schedule_id": "sch-1"}}


def test_schedule_installs_once() -> None:
    scheduler = _Scheduler()
    first = log_archive.ensure_log_compaction_schedule(scheduler)
    second = log_archive.ensure_log_compaction_schedule(scheduler)
    _check((first["status"], second["status"]) == ("created", "already_present"), "the cron installs once")
    _check(scheduler.created[0]["cron_expression"] == "30 */6 * * *", "tried every six hours")
    _check(scheduler.created[0]["actions"][0]["process_key"] == "plugin::platform_health_plugin::compact_logs", "the cron fires compact_logs")


def _lm_log(home: Path, name: str, age_days: float) -> Path:
    path = home / ".lmstudio" / "server-logs" / name[:7] / name
    _write(path, name.encode(), age_days=age_days)
    return path


def _day(days_ago: int) -> str:
    return (date.today() - timedelta(days=days_ago)).isoformat()


def test_lm_server_logs(home: Path) -> None:
    now = time.time()
    zero = {"lm_files_deleted": 0, "lm_files_open": 0, "lm_errors": 0}
    _check(log_archive.purge_lm_server_logs(home, now) == zero, "a home without LM Studio succeeds with zero")
    old = [_lm_log(home, f"{_day(90)}.{n}.log", 90) for n in (1, 2)]
    held = _lm_log(home, f"{_day(80)}.1.log", 80)
    recent_write = _lm_log(home, f"{_day(70)}.1.log", 1)
    boundary_date = _lm_log(home, f"{_day(30)}.1.log", 40)
    fresh_name = _lm_log(home, f"{_day(2)}.1.log", 40)
    root = home / ".lmstudio" / "server-logs"
    malformed = [root / _day(90)[:7] / name for name in ("notes.log", f"{_day(90)}.log", f"{_day(90)}.a.log", "2020-01-01.1.log", f"{_day(90)[:7]}-99.1.log")]
    malformed.append(root / "other" / f"{_day(90)}.9.log")
    for path in malformed:
        _write(path, b"keep", age_days=90)
    outside = home / "outside"
    _write(outside / "2020-02-01.1.log", b"outside", age_days=90)
    (root / "2020-02").symlink_to(outside)
    linked = root / _day(90)[:7] / f"{_day(90)}.7.log"
    linked.symlink_to(outside / "2020-02-01.1.log")
    holder = subprocess.Popen([sys.executable, "-c", "import sys; f = open(sys.argv[1]); print(1, flush=True); sys.stdin.read()", str(held)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert holder.stdout is not None
        holder.stdout.readline()
        report = log_archive.purge_lm_server_logs(home, now)
    finally:
        holder.communicate()
    _check(report == {"lm_files_deleted": 2, "lm_files_open": 1, "lm_errors": 0}, f"real lsof: two deleted, one open (got {report})")
    _check(not any(p.exists() for p in old), "expired rotations are gone")
    _check(all(p.exists() for p in (held, recent_write, boundary_date, fresh_name)), "open, recently written, boundary-date and recent-name logs stay")
    _check(all(p.exists() for p in malformed), "malformed names and other folders stay")
    _check(linked.is_symlink() and (outside / "2020-02-01.1.log").exists(), "nothing behind a symlink is deleted")
    second = log_archive.purge_lm_server_logs(home, now)
    _check(second == {**zero, "lm_files_deleted": 1} and not held.exists(), f"once closed it goes on the next run (got {second})")
    _check(log_archive.purge_lm_server_logs(home, now) == zero, "a repeat run finds nothing")


def test_lm_exact_write_time_and_newest(home: Path) -> None:
    now = float(int(time.time()))
    edge = _lm_log(home, f"{_day(60)}.1.log", 0)
    os.utime(edge, (now - 30 * 86400, now - 30 * 86400))
    _lm_log(home, f"{_day(2)}.1.log", 1)
    _check(log_archive.purge_lm_server_logs(home, now)["lm_files_deleted"] == 0 and edge.exists(), "a write exactly 30 days old stays")
    _check(log_archive.purge_lm_server_logs(home, now + 1)["lm_files_deleted"] == 1, "one second later it goes")


def test_lm_newest_ties_and_linked_root(home: Path) -> None:
    now = time.time()
    tied = [_lm_log(home, f"{_day(60)}.{n}.log", 60) for n in (1, 2)]
    for path in tied:
        os.utime(path, (now - 60 * 86400, now - 60 * 86400))
    _check(log_archive.purge_lm_server_logs(home, now)["lm_files_deleted"] == 0, "both logs tied for newest stay")
    elsewhere = home / "moved"
    (home / ".lmstudio").rename(elsewhere)
    (home / ".lmstudio").symlink_to(elsewhere)
    report = log_archive.purge_lm_server_logs(home, now)
    _check((report["lm_files_deleted"], report["lm_errors"]) == (0, 1), "a symlinked .lmstudio is refused and reported")


def test_lm_untrusted_lsof_keeps_files(home: Path) -> None:
    old = _lm_log(home, f"{_day(90)}.1.log", 90)
    _lm_log(home, f"{_day(1)}.1.log", 0)
    real_run, real_tool = log_archive._run_lsof, log_archive.LSOF
    answers = {"diagnostic": (0, "", "lsof: WARNING"), "failed": (1, "", ""), "blind": (0, "", ""), "other pid only": (0, f"p1\nf3\nD{old.stat().st_dev:#x}\ni{old.stat().st_ino}\n", "")}
    try:
        for label, (code, out, err) in answers.items():
            log_archive._run_lsof = lambda paths, c=code, o=out, e=err: subprocess.CompletedProcess(paths, c, o, e)
            report = log_archive.purge_lm_server_logs(home, time.time())
            _check(old.exists() and report["lm_errors"] == 1, f"lsof {label}: the file stays and is reported")
        log_archive._run_lsof, log_archive.LSOF = real_run, str(home / "no-lsof")
        report = log_archive.purge_lm_server_logs(home, time.time())
        _check(old.exists() and report["lm_errors"] == 1, "missing lsof: the file stays and is reported")
    finally:
        log_archive._run_lsof, log_archive.LSOF = real_run, real_tool


def test_lm_replaced_file_stays(home: Path) -> None:
    old = _lm_log(home, f"{_day(90)}.1.log", 90)
    _lm_log(home, f"{_day(1)}.1.log", 0)
    real_run = log_archive._run_lsof

    def replace_after_listing(paths: list[str]) -> subprocess.CompletedProcess[str]:
        done = real_run(paths)
        old.unlink()
        _write(old, b"replacement", age_days=90)
        return done

    log_archive._run_lsof = replace_after_listing
    try:
        report = log_archive.purge_lm_server_logs(home, time.time())
    finally:
        log_archive._run_lsof = real_run
    _check(old.read_bytes() == b"replacement" and report["lm_errors"] == 1, "a file replaced during the check stays")


class _InlineJobs:
    def submit(self, _plugin: object, _name: str, params: dict[str, Any], _state: object, work: Any) -> dict[str, Any]:
        return work(params)


def test_scheduled_job_runs_the_lm_pass(tmp: Path) -> None:
    home, app_home = tmp / "home", tmp / "app"
    (app_home / "data" / "logs").mkdir(parents=True)
    (app_home / "config" / "plugins").mkdir(parents=True)
    old = _lm_log(home, f"{_day(90)}.1.log", 90)
    _lm_log(home, f"{_day(1)}.1.log", 0)
    initialize_config(str(app_home))
    plugin = object.__new__(PlatformHealthPlugin)
    plugin._active = True
    plugin._operation_jobs = _InlineJobs()  # type: ignore[assignment]
    saved = {key: os.environ.get(key) for key in ("HOME", "SOLET_NAME")}
    real_service_dir = service_logs.SERVICE_LOG_DIR
    os.environ.update(HOME=str(home), SOLET_NAME="one")
    service_logs.SERVICE_LOG_DIR = home / "service-logs"
    try:
        data = plugin.compact_logs({}, {})["data"]
    finally:
        service_logs.SERVICE_LOG_DIR = real_service_dir
        for key, value in saved.items():
            os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
    _check(data["lm_files_deleted"] == 1 and not old.exists() and data["files_archived"] == 0, f"compact_logs runs both passes (got {data})")


def main() -> int:
    print("=== log_archive_smoke ===")
    for test in (
        test_compaction,
        test_only_a_log_begun_before_today_is_closed,
        test_failed_write_keeps_the_original,
        test_service_logs_are_packed_once_a_week,
        test_one_setting,
        test_lm_server_logs,
        test_lm_exact_write_time_and_newest,
        test_lm_newest_ties_and_linked_root,
        test_lm_untrusted_lsof_keeps_files,
        test_lm_replaced_file_stays,
        test_scheduled_job_runs_the_lm_pass,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            test(Path(tmp))
    test_schedule_installs_once()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
