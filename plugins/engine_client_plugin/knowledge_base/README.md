# Engine client plugin

`engine_client_plugin` is this solet's outbound REACH developer registration to its configured engine, protocol `reach.v1`. The solet opens one websocket to the engine and answers the engine's reverse calls locally. The plugin is optional: it does nothing unless its configuration is present.

## Configuration

The `reach_registration` object holds three values:

- `endpoint`: a `wss` URL for the engine's registration route.
- `supplier_id`: the logical supplier identity the solet registers as.
- `store_id`: the logical store identity the solet registers as.

When `reach_registration` is absent, the registration is disabled and no connection is opened.

The bearer token is not configured here. It is read from the vault entry `<solet name>.engine_client_plugin.reach_bearer_token`, and it is never written to a log or a result.

## Processes

- `read_developer_registration` reports the connection state, the protocol and the negotiated logical identities.
- `read_my_start_ownership` reports a local worker's start ownership, as the engine answers it over the same connection.

## Policy calls

The engine's policy reads are answered by `agent_messaging_plugin`. This plugin never imports that package. It finds the loaded messaging plugin through the plugin manager and calls only two of its published processes: `select_model_cell_for_kind` and `refresh_model_capability_catalog`. When messaging is not loaded, a policy read raises a named RuntimeError, and nothing falls back to a default.

## Smoke

`plugins/engine_client_plugin/tests/reach_registration_smoke.py` runs the developer service against an authenticated, effect-free REACH diagnostic peer. It covers a refused credential, a wrong registration echo, policy diagnostics, pinned provenance, the local catalog refresh, and the private-field and reverse-ownership refusals. Its gate registration is `quality_gates/gate_smokes.d/engine_client_reach_registration.txt`.
