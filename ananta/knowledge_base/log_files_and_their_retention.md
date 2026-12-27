# Log Files and Their Retention

Article Layer: 1

Article Role: operations_reference
Tags: knowledge:tag:platform_operations, knowledge:tag:logs

Embedding Description: Where a solet's log files and service logs are, how they are compressed into an archive and deleted after 30 days, how to turn the clean-up schedule off, how to change the retention, read an archived log, or compact logs by hand.

## Where the logs are

The solet's own logs are under `<app_home>/data/logs/`. The main log is `<start date>_<app name>.log`; the date is when the process started, not the day of its lines. The service logs, which the router and the autostart service hold open, are `router.log`, `router.err` and `<solet name>_autostart.log` in `~/.ananta/logs/`.

## What happens

`plugin::platform_health_plugin::compact_logs` is tried every six hours. It closes each day's log once: the running log is closed (it goes on under its name) when its first line is dated before today. It deletes every file under `data/logs/` older than the retention, except `faulthandler_stacks.log`. Then it gzips each finished dated main log (`YYYY-MM-DD_*.log` and its rotated `.log.N` parts) into `data/logs/archive/`, named `<old name>.<time of last write>.gz`. Another process's main log changed in the last 24 hours is left alone. All other files (spawn, probe and seat logs, subfolders) are never compressed, because a process may hold them open; they are only deleted by age. A solet start only deletes by age.

The same job looks after the three service logs. One that is not empty and has no pack from the last seven days is copied, gzipped, into `~/.ananta/logs/archive/` as `<name>.<time>.gz` and then emptied in place, so its writer goes on in the same file; a line written between the copy and the emptying is lost. Packs of these three files older than the retention are deleted. No other file in `~/.ananta/logs/` is touched.

## The schedule

Every solet makes the schedule `Log compaction` (tag `log_compaction`) at its start, whether or not its start file names it. A schedule that already carries the tag is left as it is, also when it was changed. To turn it off, put `{"cleanup_schedules_off": ["log_compaction"]}` into `<app_home>/config/plugins/ananta.json` and clear the schedule with `solet-bridge call service_interface::scheduling_service::clear_scheduled_actions_by_tag '{"tag": "log_compaction"}'`. Clearing it alone brings it back at the next start. A start file that names `ensure_log_compaction_schedule` asks for it whatever the setting says, so remove that entry too.

## Settings

- `log_retention_days` (default 30): days a file is kept, counted from its last write. Set it in `<app_home>/config/plugins/ananta.json`, for example `{"log_retention_days": 14}`, or with the environment variable `ANANTA_ANANTA_LOG_RETENTION_DAYS`. The job reads it after a restart, and so does the start.
- `log_max_size` (500 MB) and `log_backup_count` (5): size rotation of a running log. A settings file does not reach the main log for these two, so it uses these built-in values.

A `<app_home>/config/plugins/ananta.json` that is there and cannot be read (bad JSON, or a wrong value of `cleanup_schedules_off` or `log_retention_days`, among others) means that no log is deleted or rotated away and the clean-ups delete nothing until the file is repaired and the solet restarted; `solet-bridge health` says why in `deletion_held`.

## Read an archived log

`gzcat data/logs/archive/<file>.gz | less`

## Run it by hand

`solet-bridge call plugin::platform_health_plugin::compact_logs '{}'` answers with a job whose result holds `files_archived`, `bytes_before`, `bytes_after`, `files_deleted`, `service_logs_packed` and `service_packs_deleted`.

## When a solet does not come up

- A start that failed writes one `FATAL` header with the step and the cause, and one traceback, that of the first cause.
- A start that is stuck writes a `START STUCK` line that names the step, after 15 minutes in it. Every thread's stack is then in `data/logs/faulthandler_stacks.log`. After 60 minutes in the same step the solet stops with exit code 1, so that it is started again.
- A step stuck in C code that holds Python's lock can write no line: a minute after the second stage was due, the stacks are written to the same file and the process exits.
