# System Slots — Reserved Keyspace, Declaration Registry, and the §6.1 Claim Gate

Article Layer: 1

Article Role: plugin_reference

Tags: knowledge:tag:plugin_reference, knowledge:tag:agent_messaging, knowledge:tag:role_model, knowledge:tag:system_slots, knowledge:tag:authorization

Article Tags: planning-stage:agent-to-agent-coordination, planning-stage:server-side-internals, evidence-category:identity-model, evidence-category:authorization-contract, domain:agent-messaging, domain:inter-agent-routing

Embedding Description: The role-model v4 system-slot substrate — the reserved sys: keyspace that keeps platform capability slots disjoint from operator-chosen user role names, the slot-declaration registry (plugin-owned vs session-filled), and the peer_claim_role claim gate that rejects sys:* from user-facing callers, verifies a plugin-owned slot against the server-built CallContext principal, and reserves sys:autonomic for existing system-slot identities.

## Purpose

A SYSTEM slot is a capability slot the *platform* declares — as opposed to a USER
role name ("Coordinator-Day", "Architect"), which is operator-chosen and arbitrary.
The platform keeps `sys:autonomic` declared and reserved for existing binding
records. The messaging plugin has no assignment or serve lifecycle for this
slot. The claim gate protects the platform keyspace from ordinary role claims.

## The reserved `sys:` keyspace (why a prefix, not just an origin column)

System-slot identities live behind a reserved prefix, `SYSTEM_ROLE_PREFIX = "sys:"`
(so `sys:autonomic`). The prefix is collision-proofing chosen over an `origin`
column alone: a column records provenance but does not *prevent* a user from
choosing a colliding name. Because the general claim verb rejects any name in the
reserved prefix, user identities and system identities occupy **disjoint
`external_id` keyspaces** — a collision is structurally impossible. The
no-role-name-literal rule (roles are never hardcoded in code) scopes to USER names
only; a system slot's identity is deliberately a platform CODE CONSTANT
(`SYS_AUTONOMIC_SLOT`).

`is_system_role(name)` is the one-line predicate (`name.startswith("sys:")`).

## The declaration registry

Each system slot is declared as `SystemSlotDeclaration(slot_name, owner_plugin,
holder_kind)` in a platform registry fixed at import (startup). The registry key is
the `slot_name`, so a duplicate declaration is structurally impossible.
`validate_system_slot_declarations()` runs at plugin readiness and fails loud on a
malformed declaration (key ≠ slot_name, a non-`sys:` name, an unknown
`holder_kind`) — a declaration bug is a startup-blocking error, never a silently
tolerated state.

The declaration's `owner_plugin` + `holder_kind` are the **claim-gate
discriminator** — no separate `fill_kind` field is needed:

- **plugin-owned** (`owner_plugin` set) — a future capability slot owned by a
  specific plugin. Only that plugin may claim it. (No production plugin-owned slot
  exists yet; the gate machinery is complete and smoke-covered via a fixture.)
- **session-filled** (`owner_plugin=None`, e.g. `sys:autonomic`) — reserved
  for a session holder. The general claim verb rejects these slots.

## The §6.1 claim gate (on `peer_claim_role`)

`peer_claim_role` is the general, bridge-facing claim verb (`/rename` runs it). Its
gate, evaluated before any claim work, is `evaluate_system_slot_claim(name,
call_context)`:

- **not a `sys:` name** → the claim proceeds normally (an ordinary user role).
- **a `sys:` name not in the registry** → rejected (`system_slot_claim_denied`).
- **session-filled** (`sys:autonomic`) → rejected (`system_slot_claim_denied`).
- **plugin-owned** → allowed ONLY when the principal is the declared owner
  (`principal_kind == 'plugin'` AND `calling_plugin == owner_plugin`); any other
  principal (a different plugin, an operator, or a missing context) is rejected —
  the gate FAILS CLOSED.

### The principal is server-built, never caller-supplied

The gate's authority to allow a plugin-owned claim rests entirely on the
`CallContext`, and that context must be **unspoofable**. It is not read from the
caller's `params`; it is the SERVER-BUILT context the action processor lifts into
`state`:

`PluginCalls.execute_plugin_method` builds a fresh `state` dict server-side and puts
into it, under `call_context`, what `ActionCallContext.build_call_context` returns for
the action. That is the same vault-hardened method that derives the principal from the
routing-table-resolved `source_plugin` (a plugin caller → `for_plugin`) or the
authenticated bridge principal (else operator/external). The verb reads
`state.get("call_context")`, never `params`, so a caller cannot forge ownership of
another plugin's slot.

This is the EDGE realization of the ratified "opt into `requires_call_context`"
intent. `requires_call_context` is a `@service_interface_process` mechanism that
injects `call_context` as a kwarg on the service path; EDGE `@platform_process`
verbs use the `(params, state)` convention with server-side state-lifts, so the
same server-built-principal property is realized by the state-lift above (the same
shape as the sibling inference-vertex identity lift on that path). The security
property is identical; the mechanism matches the path it lives in.

## No-vacant-release

`peer_release_role` rejects any `sys:` name (`system_slot_release_denied`).

## Bound session inference

The `/api/v1/bridge/{bridge_id}/peer/register` body accepts
`provides_inference` (default `false`). When true, the route populates the
per-instance `SessionInferenceProvider` sidecar for flows bound to the session.

The stdio MCP bridge declares the capability on initial registration,
reconnect, and manual `peer_register` relabel. The server uses the declaration
to rebuild its sidecar on reconnect and retain the capability on relabel.

Claude Code advertises this capability because its bridge renders vertex
events in-session. Codex leaves it disabled.
