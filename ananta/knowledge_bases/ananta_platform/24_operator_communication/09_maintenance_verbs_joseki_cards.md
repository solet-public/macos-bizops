# Operations Joseki Cards: Handover, Restart, Memory Sync, KB Refresh, Context Gauge

Tags: knowledge:tag:maintenance_verbs, knowledge:tag:joseki, knowledge:tag:session_lifecycle, knowledge:tag:memory_passthrough, knowledge:tag:context_gauge

Article Layer: 2

Article Role: operations_runbook

Article Tags: planning-stage:solet-lifecycle, evidence-category:operations-runbook, domain:local-solet, domain:agent-messaging, consumer_profile:both

Embedding Description: Ordered-call joseki cards for recurring session and maintenance operations — hand over a full session to a new one, restart a dead worker, sync the local memory-passthrough projection, curate the ambient MEMORY.md head at a handover, refresh a plugin's KB/process registry, check how full a session's context window is — each with its verify step and known traps. Follow the card, don't re-derive the sequence.

**When you need this**: a session is full and hands over, or is about to restart or check on another session; a session needs to hydrate or drain its local memory-passthrough projection; a seat is handing over or just hit a hydrate budget failure and needs to curate the ambient MEMORY.md head back under budget; a session is editing a plugin's KB process JSON or config and needs to refresh the live registry; a session needs to know how close it is to its context-window ceiling. Session lifecycle design record: `workbench/2026-08-09_maintenance_verbs_m0_design_mverbs-impl.md`.

---

## Card: Handing over when a session is full

A session that is full records where it stands and what is next, ends, and a new session starts on the same step and reads that record. The steps are in the joseki card `rotate_own_context_by_delegated_drive`; the replacement is started with "Card: Worker restart" below.

## Card: Worker restart

Replaces a dead or hung worker with a fresh session.

1. Call `plugin::agent_messaging_plugin::list_sessions` with the previous session's label and host. Identify the previous session in the results and pass its ledger `agent_instance_id` to `plugin::agent_messaging_plugin::session_status`. Recover the launch settings from the caller's original request.
2. If the old session is still running, use `plugin::agent_messaging_plugin::terminate_session` with its ledger `agent_instance_id` and verify that it has stopped.
3. The caller submits `plugin::agent_messaging_plugin::spawn_session` with the runtime, model, effort, workspace directory, permissions, and label. Supply a first message that tells the replacement where to resume and includes any outstanding handoff.
4. Read the exact launch job with `service_interface::job_service::get_job`. Once it succeeds, use the new instance ID from `job.result.data` and verify that the first turn ran. If it fails or is cancelled, read the terminal result before attempting another launch.

## Card: Memory-passthrough sync (hydrate or drain)

Syncs the local `.md`-per-fact memory projection with the canonical `memory_service` store. As of the maintenance-verbs M1 slice, `.claude/hooks/memory_passthrough/sync.py {hydrate|drain}` composes the steps below into one Bash invocation each — prefer it over the manual sequence unless debugging a step in isolation.

**Hydrate** (regenerate the local projection from canonical truth):
1. `service_interface::memory_service::export_memories` with `tags=["agent_memory", "agent_memory:origin:<this checkout's origin tag>"]` and `file_path` inside the configured agent-memory spool roots (the internal spool allowlist still applies).
2. `python3 .claude/hooks/memory_passthrough/hydrate_render.py <that file_path>`.
3. On solet-down (the export call fails): **stop, do nothing else.** The last projection stays untouched — never a partial write.

**Drain** (flush local edits back to canonical):
1. `python3 .claude/hooks/memory_passthrough/drain.py` — prints `{pending, upserts, skipped_deleted}`.
2. For each entry in `upserts`: `service_interface::memory_service::upsert_memory_by_tag` with that entry's `arguments` verbatim.
3. Only after every upsert in step 2 succeeds: `python3 .claude/hooks/memory_passthrough/drain.py --advance`.

**Traps:**
- *Deleting a local memory file is a cache clear, not a forget.* A deleted file is silently skipped at drain (never upserted empty) and hydrate will simply regenerate it next time. To forget a fact canonically, call `service_interface::memory_service::delete_memories_by_tag` on the fact's own slot tag directly.
- *A partial drain must not advance the watermark.* If any upsert in the loop fails, do not call `drain.py --advance` — every pending entry (including ones that already succeeded this pass) is retried next run, since the upsert is idempotent on the slot tag.

## Card: Memory head curation

Curates the ambient index — `MEMORY.md`'s curated head, injected once per
session context and carried on every subsequent stateless request — so it
stays inside `index_render.py`'s `DEFAULT_BYTE_BUDGET`/`DEFAULT_LINE_BUDGET`
with headroom, instead of accumulating hooks forever until a hydrate hard-
fails. **Decay here governs PLACEMENT (ambient → retrievable demotion),
never EXISTENCE** — the `agent_memory` store-level ACT-R consolidation
exemption (design v2 §4.2: similarity recall never reinforces, so store-
level decay would archive weekly-used facts wrongly) is untouched by this
card; a demoted hook's fact file and canonical record remain, and Step Zero
retrieval covers them from then on. Run this card at every handover
of a seat, and immediately on any hydrate budget failure (do not wait for
the next scheduled boundary once the ceiling has already been hit once).

1. Measure the current head: `index_render.split_head(existing)` on the
   live `MEMORY.md`, then byte- and line-count it. The budgets themselves
   (`DEFAULT_BYTE_BUDGET`/`DEFAULT_LINE_BUDGET` in `index_render.py`) are
   the fence — read them from the module, never re-type them, and never
   raise them to make a curation pass unnecessary (the budget is the
   point: an always-present, ever-growing index competes for model
   attention on every decision, regardless of whether it technically
   fits).
2. Apply the demotion rules below to head lines whose backing fact(s) are
   candidates — **seat-ratified, never automatic.** A demotion is a
   judgment call, not a script's decision:
   - a trap superseded by a LANDED structural fix (the bug class the hook
     warns about can no longer occur in code) → retire the hook;
   - a lesson fully absorbed into a skill, gate, joseki card, or KB
     article (this card's own existence is an example of the shape) →
     move the content to the KB via `author-kb-content`, then retire the
     hook — the lesson survives, just not as an ambient line;
   - an Active-Work line for work that has finished or paused → collapse
     it into the standing backlog-pointer line rather than carrying its
     own slot indefinitely.
   A fact tagged `agent_memory:pinned` is EXCLUDED from candidacy
   entirely, regardless of how low its measured activation reads (see the
   Traps below) — never demote a pinned fact even if it would otherwise
   qualify.
3. Target head ≤ ~15,000 bytes (roughly one seat-session's worth of
   headroom below the hard budget, so hydrate does not hard-fail again
   before the next scheduled curation).
4. Log every retired hook in the curation note: which fact, why it
   qualified, and where the lesson now lives (KB article path, superseding
   commit/joseki, or the backlog-pointer line it collapsed into). A
   demotion is an edit with provenance, not a deletion — the note is what
   lets a later reader (or the fact's own future self) reconstruct why an
   ambient line disappeared.
5. Re-render (`hydrate_render.py`) and re-measure. If still over budget
   after step 3's target, repeat step 2 rather than raising the budget.

**Traps:**
- *No auto-trim, ever.* Every demotion in step 2 is a seat decision, not a
  mechanism's. A quiet process that deletes judgment — picking demotion
  candidates by a formula alone, with no human ratification, and calling
  the result a control — is exactly the failure mode this card exists to
  avoid.
- *Placement, not existence.* Retiring a hook from the ambient head is
  never a `delete_memories_by_tag` call — the canonical record and its
  local `.md` fact file are untouched. Confusing "no longer in the
  every-turn index" with "forgotten" will make someone re-derive a lesson
  the platform never actually lost.
- *`agent_memory:pinned` is orthogonal to activation, by design.* A pinned
  fact's measured ACT-R strength may be genuinely low (rare-but-
  catastrophic traps are rare precisely because the failure they guard
  against is rare) — that is expected and must never be "corrected" by
  reinforcing the fact or routing it through the `memorize`/spaced-
  repetition queue. Doing so would inflate exactly the signal any
  activation-ranked curation tooling depends on to find genuine demotion
  candidates among the OTHER, unpinned facts.

## Card: KB / process refresh

Refreshing a plugin's KB process-definition JSON or config after editing it in the checkout.

1. `service_interface::knowledge_service::refresh_plugin_processes` with `plugin_name=<plugin>` — **plural, never singular.** The singular `refresh_plugin_process` trips a result-contract violation for every process except itself while still reporting synchronous success; the caller never learns the result was rejected.
2. Check the response's `updated_count`. A `0`-update success means every key already matched (or the process key was not found) — it re-embeds nothing.
3. To verify an edit actually went live: put a distinctive phrase in `description` (not only `embedding_description`) and probe via `process_search`. Some fields (e.g. `error_processor_customizations`) are structurally invisible to every available retrieval probe — a negative there is UNDETERMINED, not ABSENT.
4. Refreshing N plugins in one window costs N full index rebuilds (`refresh_plugin_processes` clears and rebuilds the ENTIRE vector index every call, even though the verb takes one `plugin_name`). Run a multi-plugin refresh back-to-back and take no retrieval measurement mid-sequence.
5. For a config VALUE change (not a process JSON edit): use `service_interface::lifecycle_management_service::reload_plugin_config`, then **re-run the call that was originally failing as the verdict** — never trust the response's `dirty_keys` field. The verb updates the config store; a plugin instance that cached its config at construction does not automatically re-read it. A restart is not a guaranteed fix either — check the plugin's config-binding order against the platform's `STARTUP_SEQUENCE` before assuming a restart will help.

**Traps:**
- *Singular refresh lies.* `refresh_plugin_process` (singular) returns `{"success": true}` synchronously while its result is rejected in the async result-processing path — the caller gets an unambiguous success and never learns otherwise.
- *`0` updates ≠ nothing to do; it can also mean nothing changed.* Assert `updated_count > 0` with empty `errors`, not just a bare success flag.
- *Store-updated ≠ behavior-changed.* `reload_plugin_config`'s green means the config row was written, not that any running instance is reading it differently.

## Card: Context gauge check

Checks a session's current context-window occupancy against its model's ceiling. Depends on `session_context_status` (maintenance-verbs M1) — a cached-read verb fed by an extension to the existing `rotation_due_watch.py` PostToolUse hook, landed alongside this card. Coverage today: any worker spawned via `spawn_session` (the hook rides its spawn-time settings). The operator-hosted seat is a known, disclosed gap pending a separate seat-wiring decision (see `workbench/2026-08-09_context_gauge_seat_wiring_design_note_mverbs-impl.md`) — a `resolved: false` result for a `host=operator` session is the expected shape, not a bug to route around.

1. `plugin::agent_messaging_plugin::session_context_status` with `agent_instance_id`.
2. If `resolved: false`: **stop, report the `resolution_error` verbatim.** Do not estimate a number in its place — this is the standing rule against silently promoting an unknown into a fact, applied to context measurement specifically.
3. Decide in words whether to go on or to hand over, and say why. To hand over, use "Card: Handing over when a session is full".
