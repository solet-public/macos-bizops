# Old Conversations and Their Deletion

Article Layer: 1

Article Role: operations_reference
Tags: knowledge:tag:platform_operations, knowledge:tag:database

Embedding Description: How the owner of a solet deletes old conversation history on request, such as chats and coding sessions nobody has continued for a chosen number of days. By default every conversation is kept.

## What happens by itself

Nothing. A solet keeps every conversation it has read, because they are what it knows of past work. No schedule deletes any.

## Look first

`solet-bridge call service_interface::session_ledger_service::delete_old_conversations '{"older_than_days": 365}'` deletes nothing. The job's result says how many conversations, and how many events in them, have had nothing new for 365 days. Without `older_than_days` the answer is `keeps_everything`.

## Delete

Add `"confirm": true`. The oldest go first. A call stops after about a minute; with the status `goes_on` there is more, so call again until it says `done`. `goes_on` also means that a source was just being read: its conversations are left, counted as `being_read`. Do not delete while an uploaded export is being read, because that import cannot be seen. The rows are gone for good. The database uses the freed space again; its file does not get smaller.

A conversation goes as a whole: its messages, long texts, tool calls, summaries, search entries, and the token usage counted from it, so usage totals for that time get smaller. If anything in it is younger than the chosen age, all of it stays.

## What stays

- The files of the coding tools themselves, and exports you uploaded. The solet deletes only its own copy.
- Memories made from a conversation.
- The mark of how far each file was read, so an unchanged file is not read again. After `reset_source_cursor` or `reset_ingest_state`, or when a file was replaced, its old conversations come back; delete them again.
- Long texts less than an hour old in the store. `reclaim_orphan_event_text_blobs` removes them later.
- Everything, on a solet that keeps an archive of its action history under `<app_home>/data/history/action-history`: that archive holds no conversations. The answer is `kept_by_archive`.

A conversation continued after its deletion starts with the new messages only.

## Delete regularly

Only if you want your solet to forget: create a cron schedule whose action is `service_interface::session_ledger_service::delete_old_conversations` with the arguments `{"older_than_days": 365, "confirm": true}`.
