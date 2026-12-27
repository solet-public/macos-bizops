# Old Records and Their Deletion

Article Layer: 1

Article Role: operations_reference
Tags: knowledge:tag:platform_operations, knowledge:tag:database

Embedding Description: How a solet deletes its finished action history, jobs, flows, sessions and read messages from the database once they are older than 30 days, what stays, how to look first, keep records longer, or turn the weekly deletion off.

## What happens

Everything a solet does is written to its database: each action, its result and a flow token. A job, a flow and a session are written for the work behind them, and messages between sessions are kept there too. A schedule named `Old records` deletes the finished records and the read messages once they are older than 30 days. It is made at every start of the solet when there is none.

The schedule tries every six hours. It takes up each kind when the oldest row of that kind that can go is a week past the 30 days, so it deletes about once a week. Actions go first, then finished jobs with all their payloads, finished flows, the sessions that are both idle and expired for that long, and last the read messages. A try stops after a minute; each kind has its share of it, and a later due try goes on with what is left. A read message is a role message that is `consumed`, or a thread message with a direct pickup that ended `inbox_returned` or with a consumed direct wake. It goes with its delivery pickups and their events, its direct wake and its read receipts. Role read pages older than 30 days go with their items, whatever their messages. The rows are gone for good. The database uses the freed space again; its file does not get smaller.

## What stays

- Actions that are queued or processing.
- Tokens that wait for a job, and unfinished tokens of a flow that has such an old unfinished action.
- Jobs that are queued or processing, jobs whose caller was released within the last 30 days, and jobs a launch, a waiting token or a running related job still needs.
- Flows with pending work, and any flow that an action, a token, a job, a schedule, a thread, a deferred inference or a plugin row still names.
- Sessions that a flow, a job, a schedule, a chat binding, a memory or another plugin row still names, and the session and flow the running solet holds.
- A job, flow or session without a date, and any whose naming table cannot be read. The job's result lists the latter under `unchecked`, as it does a message table that cannot be read; those rows stay too.
- Every message without proof that it was read, with its records: a role message that is not `consumed` (a silent one never is), and a thread message without such a pickup or wake, as one that only a live channel carried.
- Threads, covered marks and read watermarks.
- Conversations, logs and files. This command does not cover them.
- Everything, on a solet that keeps an archive of its action history under `<app_home>/data/history/action-history`. There `service_interface::flow_service::prune_archived_action_history` removes rows, and only archived ones. That archive holds no jobs, flows or sessions, so on such a solet they stay too.
- Everything, once `duties.action-history-archive.first_month` is set, from the next start of the solet (answer `kept_by_archive`), so `old_records` need not be turned off. Records deleted before that are gone and are in no archive.

## Look first

`<name> call plugin::platform_health_plugin::delete_old_records '{}'` deletes nothing; `<name>` is the name of the solet, here and below. Its job's result says how many finished rows of each table, and how many read messages and their records, are older than 30 days. Some of the jobs, flows and sessions counted there stay because something still names them; a run reports those under `kept`.

An `<app_home>/config/plugins/ananta.json` that is there and cannot be read (bad JSON, or a wrong value of `cleanup_schedules_off` or `log_retention_days`, among others) means that nothing is deleted by this command or the other clean-ups until the file is repaired and the solet restarted; `<name> health` says why in `deletion_held`.

## Keep records longer

Clear the schedule by its tag, then make your own schedule with the same tag `old_records`, whose action is `plugin::platform_health_plugin::delete_old_records` with the arguments `{"confirm": true, "days": 90}`. A schedule with that tag is left as it is. Fewer than 30 days is refused.

## Turn it off

Put the tag into `<app_home>/config/plugins/ananta.json`, `{"cleanup_schedules_off": ["old_records"]}`, and clear the schedule once: `<name> call service_interface::scheduling_service::clear_scheduled_actions_by_tag '{"tag": "old_records"}'`. Clearing alone is not enough: the next start makes it again.
