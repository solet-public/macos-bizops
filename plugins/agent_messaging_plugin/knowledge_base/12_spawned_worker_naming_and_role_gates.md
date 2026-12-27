# Spawned-Worker Naming and the Three Role Gates

Article Layer: 1

Article Role: plugin_reference

Tags: knowledge:tag:plugin_reference, knowledge:tag:agent_messaging, knowledge:tag:session_lifecycle, knowledge:tag:role_model, knowledge:tag:host_driver

Article Tags: planning-stage:agent-to-agent-coordination, planning-stage:server-side-internals, evidence-category:identity-model, evidence-category:invariant-contract, domain:agent-messaging, domain:fleet-session-lifecycle

Embedding Description: What a spawned fleet worker is NAMED on its own machine and what that name does and does not buy — the local_name spawn field feeding both host drivers' --name, why a role-named worker answers to that name on its first turn but is still unreachable by role-addressed peer_send_by_name until it claims explicitly, why no git gate reads that name any more, and the three separate gates that govern role collisions (spawn refuses a second live local name, peer_claim_role refuses a live different-session holder, a dead holder stays cheaply claimable on purpose), and that none of them reads a role class: only the sys: keyspace is reserved.

## Purpose

Three behaviours in this plugin all look like "the platform stops you taking
someone else's role", and they are NOT the same gate. Reading any one of them
in isolation teaches a wrong general rule. This article states all three in one
place, plus the naming mechanism underneath them, so the shape is legible.

Companion: `09_role_model_act_time_recheck.md` is the CONTRACT for role
resolution and the claim/displace mechanic. This article is about the SPAWN
path and the machine-local name — a different question that happens to touch
the same vocabulary.

## `local_name` — the name the worker answers to on its own machine

`spawn_session` carries `local_name`: the name the spawned process is launched
under. Both host drivers consume it — the headless driver's `--name`, and the
tmux driver's `--name` plus the label its tmux session name derives from.

When the caller omits `local_name`, the spawn uses the session label, falling
back to the agent instance ID if the label is empty.

## What the local name buys: the session's own name, immediately

A worker answers to its `local_name` from its FIRST turn: it is the name the
coding tool records for the session and the label its host shows. Nothing has
to claim it first.

No git gate reads that name. The platform ships no git gate and no git
controller role, and each repository owns its own git rules.

Removed in coordination-hooks `0.9.0` (2026-10-10, operator ruling
`rul_e71e43be`): a Git-Controller `PreToolUse` gate that read the session name
from `~/.claude/sessions/<parent_pid>.json` and compared it exactly to a
configured controller name. While it existed, a role-named spawn passed it on
its first turn and a suffixed name such as `<Role>-2` could not run git at all.
Neither is true now. The spawn-time refusal below still exists, and its error
text still cites that removed guard.

## What the local name does NOT buy: routing

Having a local name and being reachable by role are different mechanisms, and
conflating them is the easy mistake here.

**Spawning does not claim the durable role binding.** This is deliberate
(operator ruling, 2026-08-14). Claiming a role adds a name and never releases
the incumbent's, so an automatic claim at spawn would EVICT whoever currently
holds that role — a destructive act triggered by a routine one.

So a freshly spawned worker named `<Role>`:

- answers to `<Role>` immediately (local name), **and**
- is NOT yet a `peer_send_by_name` destination for `<Role>` (no claim).

The worker claims its role explicitly once it is up; only then does
role-addressed routing reach it. `role_name` is recorded on the
`managed_session` row as the spawn's stated INTENT, never as a claim.

## The three gates

### 1. `spawn_session` — refuses a second LIVE local name

A spawn whose resolved `local_name` matches a NON-TERMINAL `managed_session`
row is refused with `local_name_already_held`, naming the incumbent's
`agent_instance_id`, `lifecycle_state`, `host`, `host_ref` and `label`, plus
the `terminate_session` call that frees the name. Never a silent suffix (see
above), never a silent eviction.

The ordering is **terminate the holder, then spawn the replacement.**

The gate keys on the session LEDGER rather than the role binding because the
collision it prevents is two local PROCESSES answering to one name on one
machine, which nothing else would tell apart by name.

### 2. `peer_claim_role` — refuses a LIVE different-session holder

Independent of the above, and **already shipped** — it is not new, and a second
gate must not be built on top of it. A claim against a live holder from a
different session returns `role_held_live`, naming the incumbent, unless an
explicit `takeover` is passed after operator confirmation.

### 3. A DEAD holder stays cheaply claimable — on purpose

This one reads like an oversight to anyone who did not watch it get decided, so
the reason matters more than the behaviour:

A session that crashed can no longer release its own role. A gate that also
refused dead holders would strand that role permanently behind a session that
no longer exists — a worse failure than the collision gates 1 and 2 prevent.
So crash succession stays cheap by design: a holder that reads dead by the
liveness window is claimable with no explicit terminate.

The same posture arrives at gate 1 by construction rather than by coordination:
a crashed worker's row is swept to `terminated`, and the spawn refusal only
looks at non-terminal rows, so a replacement spawns with no operator in the
loop.

**The general rule, stated once:** the platform refuses collisions between LIVE
holders and never refuses succession from a dead one.

### What no gate reads: a role class

A role has no class, and no act stamps or grants authority onto one. A
`<solet>-Main` name is minted, claimed, displaced, released and retired exactly
like any other name. The one reserved keyspace is `sys:`: a general claim of a
`sys:` name is refused `system_slot_claim_denied`. Retiring a role
(`retire_role`) is open to any registered caller, refuses a role a live session
holds, and appends an entry naming who retired it; see
`15_retired_role_registry_interface.md`.

## Spawning onto a host where hooks cannot run

`degraded_hooks_acknowledged` (default false) is the explicit opt-in to spawn
onto a host whose preflight can PROVE the worker's hooks will not run — a
managed Claude Code policy listing `hooks` in `strictPluginOnlyCustomization`
strips hooks from every non-plugin source, including the `--settings` blob both
drivers inject worker hooks through.

The flag is not needed where Claude loads the `coordination-hooks` plugin, which
carries the same hooks: the solet's own copy, or a copy from an allowed
marketplace that the ownership receipt records. The driver reads
`claude plugin list --json`, enables that plugin in the worker's own settings
(a worker reads project settings only, so it does not see a plugin the person
installed for themselves), and points the gauge path at the copy that runs. One
hook has no plugin twin: `ends_when_done` does not end the worker under such a
policy, and the start logs that.

Without the plugin and without the flag, such a spawn is refused
(`host_cannot_spawn`) naming the policy file, the offending key and the plugin
to install. With it, the spawn proceeds, the choice is
recorded on the ledger row, and it is logged loudly — so "running degraded" is
a stated decision rather than something discovered later from the silence.

Note the two gates in this path fail in OPPOSITE directions, which is correct
and worth understanding rather than "fixing":

- The spawn refusal fails **closed**: a policy we can read and understand,
  with no loaded plugin that carries the hooks, proves the worker will be deaf, so
  we refuse by name.
- The policy READER fails **open**: an unreadable or malformed policy file is
  not evidence that hooks are stripped, so refusing on it would be a refusal we
  cannot justify.

The registration watchdog is the backstop under both: any row still `spawning`
past its registration bound is marked `registration_overdue_at` with an
attribution, whatever the cause — a policy shape nobody has reported yet, a
crashed hook, a read-only spool. The preflight is a narrow prover; the watchdog
is mechanism-independent.
