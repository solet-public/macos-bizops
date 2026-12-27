# Use the solet from a session

Tags: knowledge:tag:plugin_reference, knowledge:tag:agent_messaging, knowledge:tag:local_cli

Article Layer: 1

Article Role: plugin_reference

Article Tags: planning-stage:tool-discovery, evidence-category:peer-messaging-contracts, domain:agent-messaging, domain:local-solet, consumer_profile:both

Embedding Description: How do I use the solet from the command line to call processes, read messages, and understand delivery and session status?

## The local CLI

A solet is a running local platform that gives sessions access to services and coordination. It holds knowledge and session records and routes messages between sessions.

`solet-bridge` talks to a running solet; `<name>` below is its deployment-named shortcut. The separate `solet` manager creates and manages instances and has no `call` command. `<name> clone-root` prints the solet's folder from anywhere, without a running solet.

## Identity

The launcher exports `AGENT_SESSION_ID` for the session and `AGENT_INSTANCE_ID` for its managed instance. Desktop and VS Code sessions derive their session identity from the Claude session id; see `03_inter_agent_messaging.md`. A session label identifies a role name but is not itself a claim to that role.

## Discover and call

```sh
<name> --help
<name> search 'list peers'
<name> schema plugin::agent_messaging_plugin::peer_list
<name> call plugin::agent_messaging_plugin::peer_list '{}'
```

`search` discovers process keys; `schema` shows the arguments and CLI projection. `call` waits for a born-async job by default, including in pipes; `--no-wait` returns its queued handle. `result` reads an action result; retrieve a timed-out job by its durable job id rather than submitting the operation again. Consult each verb's `--help` for options.

## Read and receive

```sh
<name> inbox
<name> inbox --observer
```

`inbox` merges instance and role messages. If `complete` is false, run it again; `--observer` reads without acknowledgement. A direct send to a watch identity may not be reachable through the ledger session identity; see `03_inter_agent_messaging.md`.

`<name> watch` holds registered presence and streams messages; its options govern role claiming. `<name> wake` is the Stop-hook half of that path, not a command a session runs by hand.

## Send and check the outcome

For a durable role, `<name> send-by-name --content-file <file> <role>` sends through the direct route. A send receipt's `delivery` describes transport, not recipient uptake:

| delivery | Meaning |
| --- | --- |
| `queued_notification` | Notification queued on a bridge. |
| `queued_wake` | Wake queued on a bridge. |
| `queued_watcher` | Event queued for a watcher. |
| `queued_for_replay` | Role envelope stored for replay when the holder attaches. |

A receipt may also carry `send_status` and `sender_notice`. `stored_not_delivered_yet` means the message is stored and its wake only queued; `outcome_read` names `peer_send_outcome`. `stored_no_wake` means the message is stored and this send scheduled no turn. Neither is uptake; a receipt without `send_status` does not prove a wake or a read. Do not resend a stored message to compensate for a missing wake or answer. If the addressed instance is gone, resolve the current instance for a new send.

Read `plugin::agent_messaging_plugin::peer_send_outcome` with the receipt's `message_id`. Its `delivery_state` means:

| delivery_state | Meaning |
| --- | --- |
| `read_by_recipient` | The recipient's inbox read returned it; this proves a read, not work done. |
| `wake_typed` | A wake notice was typed; the message has not yet been read. |
| `wake_attempt_running` | The wake attempt is unfinished; read again shortly. |
| `not_delivered` | Nothing reached the pane; the stored message awaits an inbox read. |
| `no_driver_wake` | The driver does not wake this recipient. |
| `channel_queued` | Queued on the live channel; delivery to the model is not observed. |
| `not_confirmed` | No wake-attempt record is available; delivery is not confirmed. |

## Liveness

Managed session lifecycle states are `spawning` (starting), `live` (working), `idle`, `overdue` (a report was overdue), `parked`, `terminated`, and `retired`. `session_status` separately reports `host_liveness` as `alive`, `dead`, or `unknown`; unknown is not a verdict.

`fleet_status` classifies recorded facts as `no-contract` (no report deadline), `holding` (armed dependency), `idle` (idle or parked), or `active` (other contracted rows). It computes no verdict from silence. A role can be held while no delivery route is attached: `holds` and `delivery_route_attached` answer different questions. An empty `peer_list` alone proves nothing about a session's existence or health.

`<name> health` checks bridge reachability and the action path; `action_path_stalled` identifies a stalled action path.

## Find past work

Use `service_interface::session_ledger_service::search_event_content` for indexed conversation message content. Its result's `recency` reports the searchable horizon and messages waiting for indexing: recent absence is not evidence an event never happened. The local Claude Code filesystem session source walks project folders under `~/.claude/projects/`, not just one project.

See `03_inter_agent_messaging.md` for identity, routing, and delivery details.
