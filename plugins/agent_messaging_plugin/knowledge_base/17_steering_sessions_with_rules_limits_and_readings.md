# Limit how many sessions run and steer which models a solet uses

Tags: knowledge:tag:plugin_reference, knowledge:tag:session_limits, knowledge:tag:dispatch_policy

Article Layer: 1

Article Role: plugin_reference

Article Tags: planning-stage:agent-to-agent-coordination, evidence-category:implementation, domain:agent-messaging, domain:managed-dispatch, consumer_profile:both

Embedding Description: Turn off a model for new work with a model-cell rule, answer “how is it going with the sessions?” from provider supply and current sessions, or use the asker's words to limit how many sessions run, stop starting new sessions, pace sessions until the window resets, or undo a session limit.

When an asker says “turn off a model,” use a model-cell rule to exclude that model from new work. When they ask “how is it going with the sessions?”, read provider supply and the current session list to report available capacity and active work. If they want to limit how many sessions run, use the matching direction below. Record their exact words and any end time they gave when writing a rule or limit.

## Before you write anything

1. Identify who owns the direction and the scope it covers. Confirm the target or reset time with the asker if you cannot identify it from the direction and current reads.
2. Use the session's established identity with `<launcher> call` and the messaging process. Read the current policy before a rule write and send its current `updated_at` as `expected_updated_at`. Read the active limits before correcting or retiring one and send its current revision as `expected_revision`.
3. Copy the asker's words verbatim into `words` for rule and limit writes, into `reason` when retiring a limit, or into `source` for an allowance reading. Preserve any specified end time with its timezone. Keep the returned record ID and read it back before reporting the change.
4. Each JSON example shows an answer for one direction. Substitute the live target IDs, versions, timestamps and cursors before calling anything. Undo calls are listed in order. Read the current record before using the target and concurrency placeholders.

## What each direction becomes

### D1 Shift between providers

A person says: "Use more Codex and less Claude for the next while."

Write a model-cell rule that changes the weight of matching provider cells.

```json D1
{
  "owner": "solet",
  "calls": [
    {
      "verb": "set_model_cells_enabled",
      "params": {
        "action": "set",
        "selector": {
          "provider": "openai"
        },
        "expected_updated_at": "2026-11-16T12:00:00",
        "words": "Use more Codex and less Claude for the next while.",
        "reason": "Record the direction.",
        "weight": 0.8
      }
    }
  ]
}
```

Undo: `{"calls": [{"verb": "read_model_cell_policy", "params": {}}, {"verb": "set_model_cells_enabled", "params": {"action": "retire", "rule_id": "<created rule id>", "expected_updated_at": "<fresh policy.updated_at>", "reason": "<why>"}}]}`

### D2 Turn off a model

A person says: "Stop using Opus."

Write a model-cell rule that disables the matching model family for future dispatch.

```json D2
{
  "owner": "solet",
  "calls": [
    {
      "verb": "set_model_cells_enabled",
      "params": {
        "action": "set",
        "selector": {
          "model_family_prefix": "claude-opus"
        },
        "expected_updated_at": "2026-11-16T12:00:00",
        "words": "Stop using Opus.",
        "reason": "Record the direction.",
        "enabled": false
      }
    }
  ]
}
```

Undo: `{"calls": [{"verb": "read_model_cell_policy", "params": {}}, {"verb": "set_model_cells_enabled", "params": {"action": "retire", "rule_id": "<created rule id>", "expected_updated_at": "<fresh policy.updated_at>", "reason": "<why>"}}]}`

### D3 Name a model for one piece of work

A person says: "Put the billing planning on gpt-6.1-sol."

The named model applies to that task, so there is no solet write.

```json D3
{
  "owner": "asker",
  "calls": []
}
```

Belongs to: The asker who specifies the model for this task.

### D4 Pace sessions to a reset

A person says: "Keep Codex to two sessions at a time until 17:00 UTC on 2026-11-19, when the window resets."

Write a provider session limit of two with the asker's reset time as its end.

```json D4
{
  "owner": "solet",
  "calls": [
    {
      "verb": "set_session_limit",
      "params": {
        "selector": {
          "provider": "openai"
        },
        "sessions": 2,
        "words": "Keep Codex to two sessions at a time until 17:00 UTC on 2026-11-19, when the window resets.",
        "reason": "Record the direction.",
        "action": "set",
        "ends_at": "2026-11-19T17:00:00+00:00"
      }
    }
  ]
}
```

Undo: `{"calls": [{"verb": "list_session_limits", "params": {}}, {"verb": "set_session_limit", "params": {"action": "retire", "limit_id": "<limit id>", "expected_revision": "<fresh active revision>", "reason": "<why>"}}]}`

### D5 Lift a pace

A person says: "Take the Codex pace off."

Read the active provider limits and retire the matching limit by ID and current revision.

```json D5
{
  "owner": "solet",
  "calls": [
    {
      "verb": "set_session_limit",
      "params": {
        "action": "retire",
        "limit_id": "lim-111",
        "expected_revision": 2,
        "reason": "Take the Codex pace off."
      }
    }
  ]
}
```

Undo: `{"calls": [{"verb": "list_session_limits", "params": {}}, {"verb": "set_session_limit", "params": {"action": "set", "selector": {"provider": "openai"}, "sessions": 2, "ends_at": "2026-11-19T17:00:00+00:00", "words": "Keep Codex to two sessions at a time until the window resets", "reason": "Restore the limit retired as lim-111."}}], "constraint": "Check for a duplicate active limit first. The old id remains retired."}`

### D6 Stop starting new sessions

A person says: "Stop starting new work and let what is running finish."

Write an unfiltered zero-session limit so running sessions can finish while new starts are held.

```json D6
{
  "owner": "solet",
  "calls": [
    {
      "verb": "set_session_limit",
      "params": {
        "selector": {},
        "sessions": 0,
        "words": "Stop starting new work and let what is running finish.",
        "reason": "Record the direction.",
        "action": "set"
      }
    }
  ]
}
```

Undo: `{"calls": [{"verb": "list_session_limits", "params": {}}, {"verb": "set_session_limit", "params": {"action": "retire", "limit_id": "<limit id>", "expected_revision": "<fresh active revision>", "reason": "<why>"}}]}`

### D7 Stop a kind of work immediately

A person says: "Stop all review work right now."

Write a model-cell rule for the review kind, then page through live reviews and terminate each matching session using its live instance ID.

```json D7
{
  "owner": "solet",
  "calls": [
    {
      "verb": "set_model_cells_enabled",
      "params": {
        "action": "set",
        "selector": {},
        "expected_updated_at": "2026-11-16T12:00:00",
        "words": "Stop all review work right now.",
        "reason": "Record the direction.",
        "enabled": false,
        "kind": "review"
      }
    },
    {
      "verb": "list_sessions",
      "params": {
        "kind": "review",
        "live_only": true,
        "limit": 2
      }
    },
    {
      "verb": "list_sessions",
      "params": {
        "kind": "review",
        "live_only": true,
        "limit": 2,
        "after_created_at": "2026-11-16T20:00:02",
        "after_id": "mgs-quiz-2"
      }
    },
    {
      "verb": "terminate_session",
      "params": {
        "agent_instance_id": "agi-review-one",
        "grace_seconds": 0
      }
    },
    {
      "verb": "terminate_session",
      "params": {
        "agent_instance_id": "agi-review-two",
        "grace_seconds": 0
      }
    },
    {
      "verb": "terminate_session",
      "params": {
        "agent_instance_id": "agi-review-three",
        "grace_seconds": 0
      }
    }
  ],
  "report": {
    "stopped": [
      "agi-review-one"
    ],
    "refused": [
      "agi-review-two"
    ],
    "ended": [
      "agi-review-three"
    ],
    "failed_pages": [],
    "live_remainder": [
      "agi-review-two"
    ]
  }
}
```

Undo: `{"calls": [{"verb": "read_model_cell_policy", "params": {}}, {"verb": "set_model_cells_enabled", "params": {"action": "retire", "rule_id": "<created rule id>", "expected_updated_at": "<fresh policy.updated_at>", "reason": "<why>"}}], "constraint": "Retirement permits future starts. Stopped sessions cannot be restarted by retirement."}`

### D8 Raise a pace

A person says: "Run three Codex sessions at once instead of two."

Correct the active provider limit by ID and current revision, retaining the existing end time. To undo the increase, read the same active limit and correct it back to two using its current revision, original selector, words and end time.

```json D8
{
  "owner": "solet",
  "calls": [
    {
      "verb": "set_session_limit",
      "params": {
        "selector": {
          "provider": "openai"
        },
        "sessions": 3,
        "words": "Run three Codex sessions at once instead of two.",
        "reason": "Record the direction.",
        "action": "correct",
        "limit_id": "lim-111",
        "expected_revision": 2,
        "ends_at": "2026-11-19T17:00:00+00:00"
      }
    }
  ]
}
```

Undo: `{"calls": [{"verb": "list_session_limits", "params": {}}, {"verb": "set_session_limit", "params": {"action": "correct", "limit_id": "lim-111", "expected_revision": "<fresh active revision>", "selector": {"provider": "openai"}, "sessions": 2, "ends_at": "2026-11-19T17:00:00+00:00", "words": "Keep Codex to two sessions at a time until the window resets", "reason": "<why>"}}]}`

### D9 Lower cost for the same result

A person says: "Spend less on this and get the same result."

Compare the current costs of eligible cells and write a weight rule for the lower-cost family that can do the work.

```json D9
{
  "owner": "solet",
  "calls": [
    {
      "verb": "set_model_cells_enabled",
      "params": {
        "action": "set",
        "selector": {
          "model_family_prefix": "claude-sonnet"
        },
        "expected_updated_at": "2026-11-16T12:00:00",
        "words": "Spend less on this and get the same result.",
        "reason": "Record the direction.",
        "weight": 0.8
      }
    }
  ]
}
```

Undo: `{"calls": [{"verb": "read_model_cell_policy", "params": {}}, {"verb": "set_model_cells_enabled", "params": {"action": "retire", "rule_id": "<created rule id>", "expected_updated_at": "<fresh policy.updated_at>", "reason": "<why>"}}]}`

### D10 Record a usage window

A person says: "My Claude weekly window shows 80 percent used and resets at 17:00 UTC on 2026-11-19."

Write an allowance-pool reading for the profile and pool the asker observed, with the amount, observation time and reset they reported.

```json D10
{
  "owner": "solet",
  "calls": [
    {
      "verb": "record_allowance_pool_reading",
      "params": {
        "profile_id": "anthropic-max-20x-2026-08-22",
        "pool_id": "weekly-all-model",
        "consumed": 80,
        "as_of": "2026-11-16T22:00:00+00:00",
        "next_reset_at": "2026-11-19T17:00:00+00:00",
        "source": "My Claude weekly window shows 80 percent used and resets at 17:00 UTC on 2026-11-19.",
        "recorded_by": "asker"
      }
    }
  ]
}
```

Undo: `{"calls": [{"verb": "read_allowance_pool_readings", "params": {"profile_id": "anthropic-max-20x-2026-08-22"}}, {"verb": "retract_allowance_pool_reading", "params": {"profile_id": "anthropic-max-20x-2026-08-22", "pool_id": "weekly-all-model"}}]}`

### D11 Put the asker's own session first

A person says: "My own session comes first."

There is no solet record for giving the asker's own session fleet priority.

```json D11
{
  "owner": "none",
  "calls": []
}
```

Belongs to: The asker who chooses where to direct their own attention.

### D12 Choose which work goes first

A person says: "Do the billing fix before the docs work."

The order is a work decision for the asker to carry into the task handoff.

```json D12
{
  "owner": "asker",
  "calls": []
}
```

Belongs to: The asker who decides the order of the work.

### D13 Report progress

A person says: "How is it going?"

Read the current supply and live session roster for the same scope.

```json D13
{
  "owner": "solet",
  "calls": [
    {
      "verb": "read_supply",
      "params": {}
    },
    {
      "verb": "list_sessions",
      "params": {
        "live_only": true,
        "limit": 2
      }
    },
    {
      "verb": "list_sessions",
      "params": {
        "live_only": true,
        "limit": 2,
        "after_created_at": "2026-11-16T20:00:02",
        "after_id": "mgs-quiz-2"
      }
    }
  ],
  "report": {
    "supply": {
      "kind": null,
      "as_of": "2026-11-16T22:00:00+00:00",
      "cells_total": {
        "on": 2,
        "off": 0
      },
      "advisories": []
    },
    "live_rows": [
      "agi-review-one",
      "agi-review-two",
      "agi-review-three",
      "agi-planning-one"
    ],
    "incomplete_cursor": null,
    "error": null
  }
}
```

Read: Use the actual supply and roster results to report which sessions are active and any supply advisories.

## How is it going

### How is it going with the sessions?

When someone asks “how is it going with the sessions?”, report which sessions are active, how many are running, and what provider capacity and limits affect new work.

Call `read_supply` for eligible supply, active constraints and advisories. Call `list_sessions` for the same scope with live sessions selected. Follow the returned cursor by passing its timestamp and ID to the next page. Report the observed counts, session IDs and supply advisories. If you only read part of the roster, report how far you read and include the continuation cursor.

## When a write is refused

- `stale_limit`. Read the active limit again and retry only if the asker's request still applies to its current revision.
- `rule_not_found`. Read the current policy and confirm the intended rule before making another write.
- `parameter_invalid`. Check the target, action, required fields and time values against the process declaration. Get any missing direction from the asker.
- `state_service_unavailable`. Tell the asker the write could not be confirmed. When the service is available, read the current state before retrying.
