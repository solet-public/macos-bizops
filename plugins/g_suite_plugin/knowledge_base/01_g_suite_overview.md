# Google Workspace Plugin (`g_suite_plugin`)

Article Layer: 1

Article Role: plugin_reference

Article Tags: planning-stage:execution, evidence-category:capability-reference, domain:google-workspace, domain:local-solet, domain:cloud-solet

Embedding Description: Google Workspace plugin reference — the one-time operator setup for connecting Gmail, Calendar, Drive, Sheets, Docs, and Slides to one or more Google accounts, Workspace or personal Gmail (Desktop-app loopback flow for local solets, Web-application redirect flow for cloud), where the client ID, client secret, and account tokens live (address book vs vault), the account verbs and the optional account argument, the Gmail and Workspace verbs with argument shapes, typed gsuite.* errors, recovery for a failed Google token exchange, where created sheets, docs, and slides land in Drive (My Drive root of the connected account) with how to build their URLs from returned ids, and how to create multi-tab spreadsheets from csv/tsv files and apply tab renames or cell formatting via the Sheets batch-update verb.

Solet-native access to Google Workspace — **Gmail, Calendar, Drive, Sheets, Docs,
Slides** — for the solet, peers, and plans. It is the platform
capability, distinct from the operator's claude.ai-side
`mcp__claude_ai_Gmail`/`Drive`/`Calendar` connectors: this one lets the
solet itself act on Workspace, including on cloud solets.

## Security posture (why these libraries)

- **Official Google client libraries only** — `google-api-python-client`,
  `google-auth`, `google-auth-oauthlib`. No CLI wrapping, no third-party OAuth
  wrappers, and explicitly **not** the deprecated `oauth2client`. Library-first
  per the platform's development guidelines.
- **The library owns the token transport.** The authorization-code exchange
  runs through `google_auth_oauthlib.flow.Flow` (PKCE S256 + the confidential
  client secret); refresh runs through `google.oauth2.credentials.Credentials`.
  Nothing hand-rolls a token POST. `google-auth`'s crypto rides the
  actively-audited `cryptography` package.
- **Transitive footprint** (13 packages, all Google-official or standard auth
  primitives): `google-api-core`, `google-auth-httplib2`,
  `googleapis-common-protos`, `httplib2`, `oauthlib`, `proto-plus`, `pyasn1(+
  modules)`, `requests-oauthlib`, `uritemplate`. The two with historical CVEs
  (`httplib2`, `oauthlib`) resolve to versions well past those fixes, and the
  notable `oauthlib` CVE is provider-side (we are purely a client).

## Auth model (operator-decided)

- **Several accounts, full read/write (Operator ord 89/90, 2026-11-07).** Any
  number of Google accounts can be connected (for example work and home), each
  a Workspace account or a personal `@gmail.com` account. A Workspace-only
  deployment can keep the OAuth app at **user type = Internal**; personal Gmail
  accounts, or accounts in more than one org, need **External**. An External app
  in **Testing** mode must list each account as a test user, and Google expires
  its refresh tokens **7 days** after consent (the plugin then returns
  `gsuite.auth_expired` naming that cause); set the consent screen to **In
  production** to stop the weekly expiry.
- Each account's refresh/access tokens live in **vault** under per-account keys
  (`<solet>.g_suite_plugin.account__<slug>_<hash>__refresh_token` /
  `__access_token`), indexed by `<solet>.g_suite_plugin.accounts_index` (email,
  alias, default flag). The access entry also records the scopes Google granted
  and the account tier (`consumer` or `workspace_user`, read from the Gmail
  profile address; `unknown` when Gmail was not granted and the account was
  identified by its Drive user email instead). The pre-multi-account pair
  `<solet>.g_suite_plugin.refresh_token` / `.access_token` is copied to its
  account on first use, or by `connect_account` before it adds another
  account, so it stays the default unless `set_default=true` is passed. It is
  kept until that account is disconnected. If the copy fails, nothing is
  deleted, the result says so, and the next call retries it.
  Google refresh tokens are durable and are **not** rotated on each refresh
  (unlike Schwab), and refresh never re-sends scopes, so adding a scope never
  breaks an existing account.
- **Every verb** takes an optional `account` (email or alias). One account: no
  argument needed. Several: the default is used (the first connected, or the
  one set by `set_default_account` / `connect_account set_default=true`), and
  every result names the account it used. An unknown account returns
  `gsuite.unknown_account` listing the connected accounts. No unified inbox,
  cross-account search or sync.
- **Scopes:** the consent requests `gmail.modify` (covers every Gmail verb
  except permanent delete and the settings writes), `gmail.settings.basic`
  (Gmail settings writes: vacation, filters, IMAP, POP, language, send-as
  signatures, S/MIME, client-side encryption), `drive`, `documents`,
  `spreadsheets`, `presentations`, and `openid` (Google adds it to a userinfo
  grant; an account connected without it needs no reconnect). An account connected before
  `gmail.settings.basic` was added keeps working for every other verb and
  reconnects once for settings writes (`test_connection` lists it under
  `missing_default_scopes`). `connect_account gmail_permanent_delete=true` also requests
  `https://mail.google.com/`, the only scope Gmail accepts for permanent
  delete. A call the grant does not cover returns `gsuite.missing_scope`
  naming the scope and the reconnect step.
- App identity (client_id, redirect_uri, and a `vault::` client-secret
  reference) lives in the **address book** entry `google_oauth_app`. The secret
  is chain-consumed by the address book under its own identity — the plugin
  never declares or reads it directly.

## One-time operator setup (runbook)

**This is not the flow for personal Google accounts.** The OAuth app is
Internal-only, which requires a Google Workspace org (see "Auth model" above).

The whole flow hands the solet two things from one Google Cloud OAuth
app: a **client ID** (public — it appears in every consent URL; lives in the
address book) and a **client secret** (confidential — moves by file into the
vault, never through an agent conversation). A one-time browser approval then
vaults the durable account tokens. Local solets use a Desktop-app client
with a loopback redirect (proven live 2026-07-13, origin); cloud solets use a
Web-application client behind the ALB.

### Stage 1 — Google Cloud console (browser)

This stage creates the project, enables the five product APIs, and mints the
OAuth client.

1. Log in: https://console.cloud.google.com
2. Project picker (top bar) → **New project** → name it → **Create** → select it
3. Open each link → click **Enable**:
   - https://console.cloud.google.com/apis/library/gmail.googleapis.com
   - https://console.cloud.google.com/apis/library/drive.googleapis.com
   - https://console.cloud.google.com/apis/library/docs.googleapis.com
   - https://console.cloud.google.com/apis/library/sheets.googleapis.com
   - https://console.cloud.google.com/apis/library/slides.googleapis.com
4. Go to: https://console.cloud.google.com/auth/overview → **Get started** →
   app name + support email → Audience: **Internal** → **Create**
5. Left nav: **Data access** → **Add or remove scopes** → check these six →
   **Update** → **Save**:
   - `/auth/gmail.modify`
   - `/auth/gmail.settings.basic`
   - `/auth/drive`
   - `/auth/documents`
   - `/auth/spreadsheets`
   - `/auth/presentations`
   (`gmail.modify` and `drive` are Google restricted/sensitive scopes — a
   Workspace admin may need to allow them even for an Internal app)
6. Go to: https://console.cloud.google.com/auth/clients → **Create client** →
   pick the type by deployment:
   - **Local solet:** type **Desktop app** → **Create**. No redirect URI
     registration — Google accepts loopback redirects from Desktop clients on
     any port.
   - **Cloud solet:** type **Web application** → redirect URI exactly
     `https://<solet-fqdn>/oauth/google/callback` (the ALB path-routes
     `/oauth/google/*` to the callback port).

### Stage 2 — hand over the app identity

The client ID is safe to paste to the agent driving setup; the secret is not —
it goes into a file, the vault verb reads the file server-side, and the value
never enters model context.

7. Copy **Client ID** → paste it to the agent (it goes in the address book)
8. Copy **Client secret** → in Terminal: `pbpaste > ~/.gsuite_client_secret.txt`
9. Store it: vault `store_from_file` with
   `key=<solet>.default_address_book_plugin.google_client_secret`,
   `file_path=/Users/<user>/.gsuite_client_secret.txt` → then delete the file.
   Sanity-check the file BEFORE storing (35 chars, `GOCSPX-` prefix; check via
   `wc -c` / `grep -c '^GOCSPX-'`, never by printing it) — a stale clipboard is
   the #1 failure in this flow.
10. Register the `google_oauth_app` address-book entry
    (`address_book_service::register`, address_type `api`) with three
    field_type/value entries:
    - `client_id` = the literal ID
    - `client_secret` = `vault::<solet>.default_address_book_plugin.google_client_secret`
    - `redirect_uri` — local: `http://127.0.0.1:<port>/oauth/google/callback`
      (any free port; it only has to match what `start_interface` binds —
      nothing is registered with Google) · cloud: the exact HTTPS URI from
      step 6

### Stage 3 — connect the account

The plugin runs a small callback server; the operator approves once in the
browser; the callback exchanges the code and vaults the tokens. Google refresh
tokens are durable (no rotation), so this never needs re-running.

11. Dispatch `start_interface` with the port from step 10 (local: host
    `127.0.0.1`). It is a background job: wait for its result (the bound
    `callback_url`) before the operator opens the consent page.
12. Dispatch `connect_account` (optional `alias`, `set_default`,
    `gmail_permanent_delete`) → open the returned `authorize_url` → sign in with
    the account to connect → approve. Repeat for each further account.
13. Verify: `list_accounts` shows each account with its tier and granted
    scopes, and `gmail_list_messages` with `{"max": 3}` (plus `account` when
    several are connected) returns real message ids.

Note for agent-driven setup: the connector verbs are export-denied on bridge
surfaces (RATIFY-3), so a bridge session cannot `process_call` them directly —
route dispatches through the solet (`submit`).

### Recovery — failures seen in the field

- Browser shows `{"detail":"Google token exchange failed."}` and the log shows
  `(invalid_client) The provided client secret is invalid` → the vaulted
  secret is wrong (usually clipboard drift at step 8). The vault is
  write-once: `delete` the key, re-run steps 8–9 with a verified file, then
  re-dispatch `connect_account` — every run mints a fresh state nonce, and a
  spent or stale nonce is harmless.
- `authorize_url` errors `redirect_uri_mismatch` immediately → Web-application
  client whose registered URI doesn't byte-for-byte match the address-book
  `redirect_uri`; align the two.
- Keychain note (macOS vault): the stored value is wrapped as an RFC 2397 data
  URI — comparing the raw Keychain string against the plaintext secret will
  always "mismatch"; decode before comparing.

## Verbs (built — 208 total: 4 setup, 3 account, 79 Gmail, 122 Drive, People, Tasks, Sheets, Docs and Slides)

Rows marked *job* return `{job_id, status: queued}` at once and the payload
shown when the job finishes; an invalid argument (a missing or unknown
`account`, a missing `id`, an unsupported `format`, an unparseable `port`)
still fails at once with no job. `test_connection` is a job too: its finished
result is the bounded verdict `{account, account_identity, harmless_read_ok,
account_tier, granted_scopes, missing_default_scopes}`. Read any finished job
with `service_interface::job_service::get_job` (see "Retrieving a background
job's result without a live listener" below).

| Verb | Args | Returns |
|---|---|---|
| `connect_account` | — | `{authorize_url, state, redirect_uri, instructions}` |
| `start_interface` | `host?`, `port?` | *job* → `{host, port, callback_url, message}` |
| `stop_interface` | — | `{stopped}` |
| `list_accounts` | — | `{accounts:[{email, alias, tier, granted_scopes, default, token_health}], count}` |
| `set_default_account` | `account` | `{account, alias, default}` |
| `disconnect_account` | `account` | *job* → `{account, revoke_status, credentials_deleted, new_default}` |
| `gmail_list_messages` | `query?`, `label_ids?`, `page_token?`, `include_spam_trash?`, `max?` (default+cap 500 per page) | `{messages:[{id, thread_id}], count, next_page_token, result_size_estimate}` |
| `gmail_get_message` | `id`, `format?` (full, raw, metadata, minimal), `metadata_headers?` | full: `{id, thread_id, label_ids, snippet, headers, body_text, body_html, attachments, ...}`; raw: `{raw, raw_rfc822, ...}` |
| `gmail_send` | `to`, `cc?`, `bcc?`, `subject?`, `body?`, `html_body?`, `attachments?`, `thread_id?`, `in_reply_to?`, `references?` | `{id, thread_id, label_ids}` |
| 29 more Gmail verbs | messages (insert, import, modify, batch modify, trash, untrash, delete, batch delete), attachments, threads, labels, drafts, history, profile | see `vendor_api_coverage.md` in this knowledge base for the full table, scopes and tiers |
| 47 Gmail build-2 verbs | push (`gmail_watch` with an explicit Pub/Sub `topic_name`, `gmail_stop`), settings get/update (auto-forwarding, IMAP, POP, language, vacation), filters, forwarding addresses, delegates, send-as (signatures), S/MIME, client-side encryption identities and key pairs; optional `fields`, `pretty_print`, `quota_user`, `xgafv` (Google `$.xgafv`, `1` or `2`) and `alt=json` on every verb (non-JSON `alt=proto`/`media` is rejected); `chain_validation` (`all` or `none`) on key-pair create | resources in snake_case, as received; lists `{<rows>, count}` (CSE lists add `next_page_token`); see `vendor_api_coverage.md` |

Every verb above and below also takes the optional `account` argument.

Results are not scanned. The connector returns the vendor result as received;
bulk results go to disk through `output_path`. Audit and log lines are built
only from method, path without query values, status, duration and correlation
id, so they never carry headers, bodies or credential values.

| `drive_list_files` | `query?`, `max?`, `acknowledge_default_limit_override?`, `row_limit?` (default 500, cap 1000) | `{files:[{id, name, mime, modified, size}], count}` |
| `drive_download_file` | `id`, download arguments | `{path, saved_by, name, mime}` |
| `drive_upload_file` | `name`, `blob_key`, `parent?`, `mime?` | `{id, web_view_link}` |
| `drive_create_folder` | `name`, `parent?` | `{id}` |
| `drive_share` | `id`, `email`, `role` | `{ok, permission_id}` |
| `sheets_create` | `title` | `{id}` |
| `sheets_create_from_files` | `title`, `tabs` (`[{name, file_path}]`, absolute `.csv`/`.tsv` paths) | `{id, tabs:[{name, sheet_id}], updated_cells}` |
| `sheets_get_values` | `id`, `range`, `acknowledge_default_limit_override?`, `row_limit?` (default 500, cap 1000, post-fetch fail-loud) | `{values}` |
| `sheets_update_values` | `id`, `range`, `values` | `{updated_cells}` |
| `sheets_append_values` | `id`, `range`, `values` | `{updated_cells}` |
| `sheets_batch_update` | `id`, `requests` | `{replies}` |
| `sheets_export` | `id`, `format?` (csv\|xlsx), download arguments | *job* → `{path, saved_by, filename}` |
| `docs_create` | `title`, `content?` | `{id}` |
| `docs_get` | `id` | `{title, body_text}` |
| `docs_batch_update` | `id`, `requests` | `{replies}` |
| `docs_export` | `id`, `format?` (pdf\|docx\|txt), download arguments | *job* → `{path, saved_by, filename}` |
| `slides_create` | `title` | `{id}` |
| `slides_get` | `id` | `{slides:[{object_id, element_count}], count}` |
| `slides_batch_update` | `id`, `requests` | `{replies}` |
| `slides_export` | `id`, `format?` (pdf\|pptx), download arguments | *job* → `{path, saved_by, filename}` |

Errors are typed with the `gsuite.*` prefix: `gsuite.not_connected`,
`gsuite.auth_expired`, `gsuite.permission_denied`, `gsuite.rate_limited`,
`gsuite.not_found`, `gsuite.invalid_params`, `gsuite.result_too_large`
(`sheets_get_values` only, see below).

## Google Calendar (38 verbs, the whole Calendar API v3)

Every method of the Google Calendar API v3 (vendor reference revision
20261102) is one typed verb named `calendar_<resource>_<method>`: writes and
deletes included, with the Google scopes the account granted as the only
boundary. Arguments are the vendor's own path and query parameters in
snake_case (`calendar_id`, `time_min`, `single_events`, `send_updates`, ...),
`body` (the vendor request object, passed through unchanged) where the method
takes one, and an optional `account` (email or alias). The default account is used when omitted; every completed result names the account. Each verb is a background job (job_id at
once; Google's response on completion, with `next_page_token` /
`next_sync_token` lifted out and the account named). Arguments are checked
against Google's own API document at dispatch, so a wrong name, type, enum
value or missing required argument is `gsuite.invalid_params` before any job
exists. `calendar_id` `primary` is the account's main calendar.

Every verb also accepts the discovery document's API-wide query parameters:
`fields` (partial-response selector), `pretty_print` (boolean, sent as
`prettyPrint`), `alt` (`json`), `quota_user` (sent as `quotaUser`) and the
deprecated `user_ip` (sent as `userIp`). For example,
`calendar_events_list(calendar_id="primary", fields="items(id),nextPageToken", pretty_print=false)`
requests only event ids and the continuation token. Include `nextPageToken`
or `nextSyncToken` in `fields` when you need paging or incremental sync;
the plugin can lift only tokens Google returns. These options apply to one
request: correct them on the next call, or omit them to restore Google's
defaults. Vendor names with punctuation use the client-safe spelling before
snake case (`$.xgafv` becomes `x__xgafv` when declared by discovery).
`key`, `access_token` and `oauth_token` belong to the Google account contract
and are declared only as refused arguments so framework submission reaches
the named account-contract error before a job is created. Use `connect_account`
for consent and `account` to select a connected credential. Pagination, status
and job routing are read from the response itself, and a failure is returned as
a typed error. Results are not scanned. The connector returns the vendor result as received;
bulk results go to disk through `output_path`. Audit and log lines are built
only from method, path without query values, status, duration and correlation
id, so they never carry headers, bodies or credential values.

| Resource | Verbs | Narrowest scope requested |
|---|---|---|
| Calendar list (the user's subscriptions) | `calendar_calendarlist_list` / `_get` / `_watch`; `_insert` / `_update` / `_patch` / `_delete` | `calendar.calendarlist.readonly`; `calendar.calendarlist` |
| Calendars (owner metadata) | `calendar_calendars_get`; `_insert` / `_update` / `_patch` / `_delete` / `_clear` / `_transfer_ownership` | `calendar.calendars.readonly`; `calendar.calendars` |
| Events | `calendar_events_list` / `_get` / `_instances` / `_watch`; `_insert` / `_import` / `_quick_add` / `_update` / `_patch` / `_delete` / `_move` | `calendar.events.readonly`; `calendar.events` |
| Free/busy | `calendar_freebusy_query` | `calendar.events.freebusy` |
| Sharing rules (ACL) | `calendar_acl_list` / `_get` / `_watch`; `_insert` / `_update` / `_patch` / `_delete` | `calendar.acls.readonly`; `calendar.acls` |
| User settings (read-only at Google) | `calendar_settings_list` / `_get` / `_watch` | `calendar.settings.readonly` |
| Colours, watch channels | `calendar_colors_get`, `calendar_channels_stop` | `calendar.calendarlist.readonly`; any Calendar scope |

- **Meetings.** `calendar_events_insert` takes attendees (`send_updates`
  `all` / `externalOnly` / `none` decides who Google emails), `recurrence`
  rules and a Google Meet link via `conferenceData.createRequest` with
  `conference_data_version=1`. `update` is a full replace; `patch` changes
  only the fields sent.
- **Paging and sync.** List verbs return one page; pass `page_token` to
  continue. The last page carries `next_sync_token`; passing it as
  `sync_token` returns only what changed. Google refuses some filters
  together with a sync token (events: `q`, `time_min`/`time_max`,
  `order_by`, `i_cal_uid`, `updated_min`, extended-property filters;
  calendar list: `min_access_role`) and dispatch refuses them first. A
  `gsuite.sync_token_expired` (Google's 410) means: clear local copies, list
  again without `sync_token`, keep the new `next_sync_token`.
- **Watch channels.** The `_watch` verbs register a webhook at an HTTPS
  address you control; stop one with `calendar_channels_stop` using the id
  and `resourceId` from the watch response.
- **Scopes.** connect_account requests the ten narrow Calendar scopes above
  (never the broad `calendar` scope); read and write variants are separate,
  so unticking a write scope on Google's consent screen keeps the read verbs.
  An account connected before Calendar support lacks them: its Calendar
  verbs return `gsuite.missing_scope` naming the scope until it reconnects
  (`start_interface`, then `connect_account`).
- **What each account tier gets.** A consumer account (`@gmail.com` or
  another personal Google Account) gets 37 of the 38 verbs: everything
  except `calendar_calendars_transfer_ownership`, which needs a Google
  Workspace administrator with the Manage Calendars privilege, and except
  sharing rules for a whole domain (`scope.type` `domain`), which need a
  Workspace domain. Both are refused with one `gsuite.workspace_only`
  message naming the tier. A Workspace user gets the same 37; a Workspace
  administrator with Manage Calendars gets all 38. Status events
  (`focusTime`, `outOfOffice`, `workingLocation`) are, per Google, only on
  primary calendars and only for some users; Google's answer decides.
- **No public Google API** (so no verb): appointment schedules and booking
  pages, writing user settings, room and building resources (Admin SDK
  Directory, a later build), and Tasks shown in Calendar (Tasks API, a later
  build).
- **Errors** beyond the common ones: `gsuite.missing_scope`,
  `gsuite.unknown_account`, `gsuite.workspace_only`,
  `gsuite.sync_token_expired`, `gsuite.gone` (already deleted) and
  `gsuite.conflict` (duplicate id or a changed etag). Results and messages
  never carry the account's tokens, in raw, percent-encoded or base64 form.

## Retrieving a background job's result without a live listener

Every mutating or long-running verb here is born-async (the D0.3
deferred-completion shape): the dispatch call returns
`{"job_id": ..., "status": "queued"}` in milliseconds, the work runs on the
plugin's background thread, and the finished result is delivered as a message
to a live listening session. A session that invoked the verb through a plain
`<name> call` holds no listener, so the completion has nowhere to land — the
job still finishes; only the delivery is skipped.

From such a session, fetch the finished payload directly (measured 2026-08-14):

```bash
<name> call service_interface::job_service::get_latest_job '{"plugin_name": "g_suite_plugin", "action_name": "sheets_create_from_files"}'
```

- `status: completed` → the job's `result` field carries the verb's payload
  (for a sheet creation, the spreadsheet id/URL).
- `status: pending`/`processing` → poll again; the job has not finished.
- `status: failed` → the job's `error` field carries the failure.
- `job: null` → nothing matched the filters (no such job has been created —
  check `plugin_name`/`action_name` spelling; this is a normal empty answer,
  not an error).

One limit worth knowing: the verb returns the LATEST matching job only, so
two dispatches of the same verb from a no-listener session leave the earlier
job unreachable by THIS route. When the `job_id` from the dispatch envelope
is still in hand, fetch that exact job instead — it cannot be displaced by a
later dispatch:

```bash
<name> call service_interface::job_service::get_job '{"job_id": "<the dispatched job_id>"}'
```

Both verbs attach the job's stored `result` and `error` payloads to the row
they return (measured 2026-08-14 — the ledger row itself has no such
columns; the payloads live in a companion store and are read back for you).

## Business-data limits migration (2026-08-02) — g_suite is LIMITS-ONLY

Unlike jira_plugin/marketo_plugin/zuora_plugin's full data-export treatment
(`workbench/2026-08-02_business_data_limits_and_spill_floor_design_coordinator_day.md`),
g_suite's three previously-ungoverned list/read verbs
(`gmail_list_messages`, `drive_list_files`, `sheets_get_values`) got a
**resource guard only** — operator scope refinement, arm-4f6174762777dfe2fa66b8d409bb373b:
the mass-exposure/PII concern the data-export requirement exists for does not apply to
g_suite. So there is **no containment gate, no caller-supplied-path
requirement, and no inline-branch deletion** here — all three verbs still
return inline, same as before; only the row bound changed.

- **`gmail_list_messages`**: default AND cap both raised to 500 — Gmail's own
  real single-call maximum (Reviewer-D's census), kept explicitly by the
  operator. No `acknowledge_default_limit_override`/`row_limit` pair exists
  on this verb: the default already sits at the vendor's per-call ceiling,
  so there is nothing an override could raise to without building
  `pageToken` pagination across multiple calls (out of this slice's scope).
  A `max` above 500 clamps down silently — not the §5 flag-based friction,
  since there's no ceiling for a flag to unlock here.
- **`drive_list_files`**: default raised to 500 (the general policy number);
  cap raised to 1000 (Drive's own real single-call maximum) — genuinely
  reachable via `acknowledge_default_limit_override=true` + `row_limit`. An
  optional `max` still lets a caller request FEWER within whatever ceiling
  applies, without invoking the override.
- **`sheets_get_values`**: the riskiest of the three pre-migration (no bound
  of any kind). Default 500 / cap 1000 rows, but **OURS-ARBITRARY** — no
  vendor citation exists for a `values.get` row ceiling (Sheets has no
  server-side size parameter for this call at all, unlike `maxResults`/
  `pageSize`). Enforced **POST-FETCH**: a returned grid over the effective
  limit raises `ResultTooLargeError` (`gsuite.result_too_large`), never a
  silent truncation — but this does **not** reduce the underlying vendor
  call's size; narrowing the requested A1 range is still the caller's job
  for that, and the process description says so explicitly.

All three follow the same override-pair discipline as the full-floor
connectors where an override exists (`drive_list_files`): both-or-neither
fails loud, naming which half was missing; a `row_limit` above the hard cap
is refused, never silently clamped.

`drive_download_file` is the **worked blob-export example**: with a blob it
returns a `file_blob_key`, and its `get_edge_process_definitions()` entry declares
`("file_blob_key", 0.3)`. Every export/download verb (`sheets_export`,
`docs_export`, `slides_export`) replicates this: each declares
`field_sensitivities` for its `*_blob_key`, or the process registry fails to
build (`edge_process_mismatch`, a FATAL trap — see
`03_writing_plugins/PLUGIN_AUTHORING_TRAPS.md`).

Google-native docs (Sheets/Docs/Slides) cannot be fetched with
`drive_download_file`'s `get_media` — they are rejected with a pointer to the
matching export verb. All three export verbs share one implementation,
`drive_actions.save_export`, which calls Drive's `export_media` (not
the product-specific service) regardless of which API created the file.

## Where downloads go

`drive_download_file`, `drive_files_export`, `drive_files_get` and
`drive_revisions_get` with `alt=media`, `sheets_export`, `docs_export`,
`slides_export` and `gmail_get_attachment` write a file and reply with `path`,
`saved_by`, `address_name`, `file_kind` and `advisories`. The order:
`as_blob=true` stores a blob; then `path` (a file, or an existing folder, inside
an allowed folder); then the folder saved with the tag `project:<name>` or
`file_kind:<kind>`, the folder the session was started in, and the solet home's
`Exports.nosync`. A blob is also the result when no such folder can be written.
An existing file is replaced only when `path` names it and `overwrite=true`.
With a blob the reply carries the verb's blob key and `saved_by: blob`; pass
`as_blob=true` when an upload consumes the result.

The kinds are `drive_file`, `sheets_export`, `docs_export`, `slides_export` and
`gmail_attachment`. To save a folder for one, register a path address with
`default_address_book_plugin::register`:

```json
{"name": "mail_attachments", "address_type": "path",
 "description": "Where mail attachments are saved",
 "entries": [{"field_type": "path", "description": "folder", "value": "/absolute/folder"}],
 "tags": ["file_kind:gmail_attachment"]}
```

## Where created files land

Files minted by the create verbs land in the **root of "My Drive" of the
connected account** — the Workspace account that approved consent — owned by
that account, in no folder, shared with nobody. Set these expectations with
the operator whenever the solet creates a Workspace doc:

- **Look in the connected account.** A browser signed into a different Google
  account sees nothing in Drive, and the file's link shows "Request access"
  instead of the document. Switch accounts via the avatar menu on that page.
- **The create verbs return bare ids, not links.** Construct the URL:
  - sheet: `https://docs.google.com/spreadsheets/d/<id>`
  - doc: `https://docs.google.com/document/d/<id>`
  - deck: `https://docs.google.com/presentation/d/<id>`
  - uploaded file: `drive_upload_file` is the exception — it returns
    `web_view_link` directly.
- **Folder placement:** `drive_upload_file` accepts a `parent` folder id
  (mint one with `drive_create_folder`), but the Google-native create verbs
  (`sheets_create` / `docs_create` / `slides_create`) take no parent — those
  files always start in the My Drive root. If folder placement matters,
  move the file in the Drive UI afterward, or extend the verb surface with a
  parent argument (not built as of 2026-07-14).
- **Visibility to others:** nothing is shared by default; grant access with
  `drive_share` (`id`, `email`, `role`).

Default formatting preferences (operator-set 2026-07-14; per-request wishes
always override): hand over the document link immediately after creation;
money columns as Sheets Number → Financial (`#,##0.00;(#,##0.00)`);
percentages at 1 decimal (`0.0%`); auto-fit column widths bounded at roughly
2× the default width. Apply them via `sheets_batch_update` (repeatCell number
formats, updateDimensionProperties/autoResizeDimensions widths) after creating
the sheet, when the user hasn't asked for something else. Multi-tab
spreadsheets from prepared data files: `sheets_create_from_files` — it returns
each tab's Google-assigned `sheet_id`, which is exactly what those
`sheets_batch_update` formatting requests address, so create-then-format needs
no `addSheet`-reply lookup.

## Status

The connector includes Gmail, Calendar, Drive, Sheets, Docs and Slides.
Calendar covers all 38 methods of the Calendar API v3 at vendor revision
20261102, on the same per-account contract. Existing accounts reconnect to
approve the ten additional narrow Calendar scopes. Gmail build 1 covers the
32 core Gmail API methods; Gmail build 2 adds 47 settings and push-watch
methods, so all 79 Gmail v1 methods are typed verbs. `vendor_api_coverage.md`
tracks the Gmail inventory and the remaining surfaces.

## Drive, Contacts and Tasks

The complete Drive v3, People v1 and Tasks v1 surface is registered as 102
additional typed operations, including writes, deletes, media and paging. See
[Drive, People and Tasks API coverage](workspace_api_coverage.md) for the method
inventory, exact argument conventions, account/tier rules, scopes and lifecycle
examples. Existing accounts reconnect to grant the new scopes.
