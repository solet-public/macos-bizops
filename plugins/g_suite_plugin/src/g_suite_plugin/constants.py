"""Google Workspace plugin constants.

Single source of truth for every magic value: OAuth endpoints + scopes, vault
keys, address-book field identifiers, error codes, and HTTP defaults.

Auth model (operator-decided 2026-06-20 / narrowed 2026-07-08): enterprise-only,
single-account, full read/write. The OAuth app is configured "Internal" (one
Workspace org). `gmail.modify` and `drive` are Google restricted/sensitive
scopes — a Workspace admin may need to allow them for the app even though it is
Internal (see knowledge_base/01_g_suite_overview.md runbook).
"""

import os
from typing import Final


def _solet_or_fail() -> str:
    """Resolve SOLET_NAME at import-time for scoped vault keys.

    Vault keys follow the ``<solet>.<plugin>.<credential>`` convention.
    Mirrors the fast-fail helper in schwab_market_data_plugin.constants +
    soundcloud_artist_studio_plugin.constants.
    """
    name = os.environ.get("SOLET_NAME", "").strip()
    if not name:
        raise RuntimeError(
            "g_suite_plugin.constants: SOLET_NAME env var is required to resolve scoped vault keys.",
        )
    return name


_SOLET = _solet_or_fail()

# ---------------------------------------------------------------------------
# Plugin identity
# ---------------------------------------------------------------------------
PLUGIN_NAME: Final[str] = "g_suite_plugin"
PLUGIN_VERSION: Final[str] = "1.0.0"

# D0.3 deferred-completion shape: every migrated verb enqueues under this ONE
# action_name (the specific verb travels in the job's request_data["verb"]
# instead) so a single serial worker thread's list_jobs(provider_name=...)
# filter covers all of them — modeled on cosyvoice2_tts_plugin's
# _JOB_ACTION_NAME convention.
JOB_ACTION_NAME: Final[str] = "workspace_job"

# ---------------------------------------------------------------------------
# Blob storage namespace (downloads/exports/attachments)
# ---------------------------------------------------------------------------
BLOB_NAMESPACE: Final[str] = "g_suite_plugin"

# ---------------------------------------------------------------------------
# OAuth endpoints + scopes
# ---------------------------------------------------------------------------
GOOGLE_AUTH_URI: Final[str] = "https://accounts.google.com/o/oauth2/auth"
GOOGLE_TOKEN_URI: Final[str] = "https://oauth2.googleapis.com/token"

OAUTH_CALLBACK_PATH: Final[str] = "/oauth/google/callback"

# Narrowest-scope rule (Operator ord 89, 2026-11-07): gmail.modify covers every
# Gmail verb this plugin ships EXCEPT permanent delete; gmail.readonly, labels,
# compose and send are strict subsets of it, so requesting them as well would
# only lengthen the consent screen. Permanent delete (users.messages.delete,
# users.messages.batchDelete, users.threads.delete) accepts ONLY the full
# mailbox scope, so it is requested only when connect_account is called with
# gmail_permanent_delete=true; without it those three verbs return
# gsuite.missing_scope and every other verb works.
GMAIL_MODIFY_SCOPE: Final[str] = "https://www.googleapis.com/auth/gmail.modify"
GMAIL_FULL_MAILBOX_SCOPE: Final[str] = "https://mail.google.com/"
# Gmail build 2: settings writes (vacation, filters, IMAP, POP, language,
# send-as signatures, S/MIME, CSE) accept only gmail.settings.basic.
GMAIL_SETTINGS_BASIC_SCOPE: Final[str] = "https://www.googleapis.com/auth/gmail.settings.basic"

# Consumer Gmail addresses; any other Gmail address belongs to a Workspace domain.
CONSUMER_GMAIL_DOMAINS: Final[frozenset[str]] = frozenset({"gmail.com", "googlemail.com"})
ACCOUNT_TIER_CONSUMER: Final[str] = "consumer"
ACCOUNT_TIER_WORKSPACE_USER: Final[str] = "workspace_user"
ACCOUNT_TIER_UNKNOWN: Final[str] = "unknown"

# Google Calendar (build 2, 2026-11-07): the narrowest Calendar scope each verb
# needs (per-verb table: calendar_operations.OPERATIONS; enumeration recorded on
# iss_3d1db44e). Read and write variants are both requested so a user who
# unticks a write scope on Google's granular consent screen keeps the read verbs.
# The broad .../auth/calendar scope is not requested.
CALENDAR_SCOPE_CALENDARLIST_READONLY: Final[str] = "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
CALENDAR_SCOPE_CALENDARLIST: Final[str] = "https://www.googleapis.com/auth/calendar.calendarlist"
CALENDAR_SCOPE_CALENDARS_READONLY: Final[str] = "https://www.googleapis.com/auth/calendar.calendars.readonly"
CALENDAR_SCOPE_CALENDARS: Final[str] = "https://www.googleapis.com/auth/calendar.calendars"
CALENDAR_SCOPE_EVENTS_READONLY: Final[str] = "https://www.googleapis.com/auth/calendar.events.readonly"
CALENDAR_SCOPE_EVENTS: Final[str] = "https://www.googleapis.com/auth/calendar.events"
CALENDAR_SCOPE_ACLS_READONLY: Final[str] = "https://www.googleapis.com/auth/calendar.acls.readonly"
CALENDAR_SCOPE_ACLS: Final[str] = "https://www.googleapis.com/auth/calendar.acls"
CALENDAR_SCOPE_SETTINGS_READONLY: Final[str] = "https://www.googleapis.com/auth/calendar.settings.readonly"
CALENDAR_SCOPE_EVENTS_FREEBUSY: Final[str] = "https://www.googleapis.com/auth/calendar.events.freebusy"
CALENDAR_OAUTH_SCOPES: Final[tuple[str, ...]] = (
    CALENDAR_SCOPE_CALENDARLIST_READONLY,
    CALENDAR_SCOPE_CALENDARLIST,
    CALENDAR_SCOPE_CALENDARS_READONLY,
    CALENDAR_SCOPE_CALENDARS,
    CALENDAR_SCOPE_EVENTS_READONLY,
    CALENDAR_SCOPE_EVENTS,
    CALENDAR_SCOPE_ACLS_READONLY,
    CALENDAR_SCOPE_ACLS,
    CALENDAR_SCOPE_SETTINGS_READONLY,
    CALENDAR_SCOPE_EVENTS_FREEBUSY,
)

# One consent set for the whole plugin, granted once at
# connect time. Full read/write per operator decision (2026-07-08). Docs +
# Slides scopes are included now so Phase 2 needs no re-consent.
OAUTH_SCOPES: Final[tuple[str, ...]] = (
    # Google adds openid to a userinfo grant, and oauthlib refuses a grant that differs from the request.
    "openid",
    GMAIL_MODIFY_SCOPE,
    "https://www.googleapis.com/auth/drive.apps.readonly",
    "https://www.googleapis.com/auth/contacts",
    "https://www.googleapis.com/auth/contacts.other.readonly",
    "https://www.googleapis.com/auth/user.addresses.read",
    "https://www.googleapis.com/auth/user.birthday.read",
    "https://www.googleapis.com/auth/user.emails.read",
    "https://www.googleapis.com/auth/user.gender.read",
    "https://www.googleapis.com/auth/user.organization.read",
    "https://www.googleapis.com/auth/user.phonenumbers.read",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/directory.readonly",
    "https://www.googleapis.com/auth/tasks",
    GMAIL_SETTINGS_BASIC_SCOPE,
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/presentations",
    *CALENDAR_OAUTH_SCOPES,
)

# ---------------------------------------------------------------------------
# Token lifecycle
# ---------------------------------------------------------------------------
# Google access tokens live ~1h. Treat as stale when <2min remain.
ACCESS_TOKEN_EARLY_REFRESH_SECONDS: Final[int] = 120
# Fallback access-token TTL when Google omits an explicit expiry.
DEFAULT_ACCESS_TTL_SECONDS: Final[int] = 3600
ACCESS_TOKEN_VALUE_KEY_TOKEN: Final[str] = "token"
ACCESS_TOKEN_VALUE_KEY_EXPIRES_AT: Final[str] = "expires_at"
# Credential-recording seam (2026-11-07): what Google granted at the code
# exchange and which account tier signed in, carried across every refresh.
# Absent on envelopes written before the seam = "unknown", never a refusal.
ACCESS_TOKEN_VALUE_KEY_GRANTED_SCOPES: Final[str] = "granted_scopes"
ACCESS_TOKEN_VALUE_KEY_ACCOUNT_EMAIL: Final[str] = "account_email"
ACCESS_TOKEN_VALUE_KEY_ACCOUNT_TIER: Final[str] = "account_tier"

# ---------------------------------------------------------------------------
# Vault keys — scoped ``<solet>.<plugin>.<credential>`` (single-account)
# ---------------------------------------------------------------------------
VAULT_KEY_REFRESH_TOKEN: Final[str] = f"{_SOLET}.g_suite_plugin.refresh_token"
VAULT_KEY_ACCESS_TOKEN: Final[str] = f"{_SOLET}.g_suite_plugin.access_token"

# Multiple accounts (Operator ord 90, 2026-11-07): one key pair per connected
# Google account under this prefix, plus one index entry naming the accounts,
# their aliases and the default. The two legacy keys above are the pre-ord-90
# single-account pair, migrated to the first account on first use and kept
# until that account is disconnected.
VAULT_KEY_ACCOUNT_PREFIX: Final[str] = f"{_SOLET}.g_suite_plugin.account__"
VAULT_KEY_ACCOUNTS_INDEX: Final[str] = f"{_SOLET}.g_suite_plugin.accounts_index"
VAULT_TAG_ACCOUNTS_INDEX: Final[str] = "g_suite_accounts_index"
GOOGLE_REVOKE_URI: Final[str] = "https://oauth2.googleapis.com/revoke"

VAULT_TAG_REFRESH_TOKEN: Final[str] = "g_suite_refresh_token"
VAULT_TAG_ACCESS_TOKEN: Final[str] = "g_suite_access_token"

# Vault key the address book's ``google_oauth_app`` client_secret field
# references. CHAIN-CONSUMED via ``resolve_with_secrets`` (never read directly
# under this plugin's identity), so it lives in the RESOLVER's namespace
# (``default_address_book_plugin``) — post-2026-06-07 vault namespace
# enforcement requires the key's ``<plugin>`` segment to equal the retrieving
# caller. Therefore NOT declared in get_required_vault_keys /
# get_declared_vault_keys. Canonical convention: VAULT_AND_ADDRESS_BOOK.md
# §"Pattern: Plugin Configuration via Address Book + Vault".
VAULT_KEY_CLIENT_SECRET: Final[str] = f"{_SOLET}.default_address_book_plugin.google_client_secret"

# ---------------------------------------------------------------------------
# Address book entry — OAuth identity (client_id, client_secret, redirect_uri)
# ---------------------------------------------------------------------------
ADDRESS_BOOK_ENTRY_NAME: Final[str] = "google_oauth_app"
ADDRESS_BOOK_ENTRY_TYPE: Final[str] = "api"
ADDRESS_BOOK_ENTRY_DESCRIPTION: Final[str] = "Google Workspace OAuth 2.0 application identity (client_id, client_secret, redirect_uri) for g_suite_plugin."
ADDRESS_BOOK_FIELD_CLIENT_ID: Final[str] = "client_id"
ADDRESS_BOOK_FIELD_CLIENT_SECRET: Final[str] = "client_secret"
ADDRESS_BOOK_FIELD_REDIRECT_URI: Final[str] = "redirect_uri"

# ---------------------------------------------------------------------------
# Business-data limits (2026-08-02 —
# workbench/2026-08-02_business_data_limits_and_spill_floor_design_coordinator_day.md,
# operator scope refinement arm-4f6174762777dfe2fa66b8d409bb373b: g_suite is
# LIMITS-ONLY, a resource guard against exhausting vendor rate limits / an
# unbounded response size — NOT the data-export requirement (no containment gate, no
# caller-supplied-path requirement, no inline-branch deletion; the operator's
# mass-exposure concern does not apply to g_suite). Gmail keeps a 500 default
# explicitly per the operator, matching Gmail's own real single-call vendor
# maximum (Reviewer-D's census, Part 1) — default equals the reachable
# ceiling, so there is nothing an override could raise to without building
# pageToken pagination (explicitly not in this slice's scope, §7.2), the same
# "nothing to raise to" shape as jira/marketo's §5.3 vendor-sub-500-ceiling
# verbs, just reached because the ceiling equals rather than sits below 500.
# Drive's real single-call vendor maximum (1,000) sits above the 500 default,
# so its override IS meaningful and gets the full acknowledge_default_limit_
# override/row_limit mechanism.
# ---------------------------------------------------------------------------
GMAIL_DEFAULT_MAX_RESULTS: Final[int] = 500
GMAIL_MAX_RESULTS_CAP: Final[int] = 500
# Since Gmail build 1 (2026-11-07) every Gmail list verb pages with
# page_token / next_page_token, so a caller walks a whole mailbox 500 per call.
# users.messages.batchModify / batchDelete take at most 1,000 ids per call, and
# a modify add or remove list at most 100 label ids.
GMAIL_BATCH_IDS_CAP: Final[int] = 1000
GMAIL_LABEL_IDS_CAP: Final[int] = 100

PARAM_ACKNOWLEDGE_OVERRIDE: Final[str] = "acknowledge_default_limit_override"
PARAM_ROW_LIMIT: Final[str] = "row_limit"

# ---------------------------------------------------------------------------
# Drive defaults
# ---------------------------------------------------------------------------
DRIVE_DEFAULT_PAGE_SIZE: Final[int] = 500
DRIVE_PAGE_SIZE_CAP: Final[int] = 1000
DRIVE_FOLDER_MIME_TYPE: Final[str] = "application/vnd.google-apps.folder"
DRIVE_UPLOAD_DEFAULT_MIME: Final[str] = "application/octet-stream"
DRIVE_SHARE_ROLE_READER: Final[str] = "reader"
DRIVE_SHARE_ROLE_COMMENTER: Final[str] = "commenter"
DRIVE_SHARE_ROLE_WRITER: Final[str] = "writer"
DRIVE_SHARE_ALLOWED_ROLES: Final[frozenset[str]] = frozenset({DRIVE_SHARE_ROLE_READER, DRIVE_SHARE_ROLE_COMMENTER, DRIVE_SHARE_ROLE_WRITER})

# ---------------------------------------------------------------------------
# Export mime types — Google-native docs export via Drive's export_media, not
# get_media (see drive_actions.save_export). One format->mime map per
# product; each map's keys are the only accepted `format` values for that verb.
# ---------------------------------------------------------------------------
MIME_CSV: Final[str] = "text/csv"
MIME_XLSX: Final[str] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MIME_PDF: Final[str] = "application/pdf"
MIME_DOCX: Final[str] = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MIME_TXT: Final[str] = "text/plain"
MIME_PPTX: Final[str] = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

# Tab-source files for sheets_create_from_files — delimiter is derived from the
# file extension; any other extension is rejected (fail-loud, no sniffing).
SHEETS_TAB_FILE_DELIMITERS: Final[dict[str, str]] = {
    ".csv": ",",
    ".tsv": "\t",
}

SHEETS_EXPORT_FORMAT_CSV: Final[str] = "csv"
SHEETS_EXPORT_FORMAT_XLSX: Final[str] = "xlsx"
SHEETS_EXPORT_MIME_BY_FORMAT: Final[dict[str, str]] = {
    SHEETS_EXPORT_FORMAT_CSV: MIME_CSV,
    SHEETS_EXPORT_FORMAT_XLSX: MIME_XLSX,
}
SHEETS_DEFAULT_EXPORT_FORMAT: Final[str] = SHEETS_EXPORT_FORMAT_CSV
SHEETS_VALUE_INPUT_OPTION_USER_ENTERED: Final[str] = "USER_ENTERED"

# get_values row bound (2026-08-02, business-data limits, resource guard —
# see the block above). No vendor citation exists for a values.get row
# ceiling (Sheets' values.get has no server-side per-call size parameter at
# all, unlike Gmail's maxResults/Drive's pageSize — it returns whatever the
# requested A1 range contains). OURS-ARBITRARY, matching this design's other
# arbitrary-cap connectors (postgres: 200/1000). Enforced POST-FETCH,
# fail-loud over the effective limit — never a silent truncation of the
# returned grid, and disclosed in the process description that this does NOT
# reduce the underlying vendor call's size (narrowing the requested range is
# still the caller's job for that).
SHEETS_DEFAULT_ROW_LIMIT: Final[int] = 500
SHEETS_ROW_LIMIT_CAP: Final[int] = 1000

DOCS_EXPORT_FORMAT_PDF: Final[str] = "pdf"
DOCS_EXPORT_FORMAT_DOCX: Final[str] = "docx"
DOCS_EXPORT_FORMAT_TXT: Final[str] = "txt"
DOCS_EXPORT_MIME_BY_FORMAT: Final[dict[str, str]] = {
    DOCS_EXPORT_FORMAT_PDF: MIME_PDF,
    DOCS_EXPORT_FORMAT_DOCX: MIME_DOCX,
    DOCS_EXPORT_FORMAT_TXT: MIME_TXT,
}
DOCS_DEFAULT_EXPORT_FORMAT: Final[str] = DOCS_EXPORT_FORMAT_PDF

SLIDES_EXPORT_FORMAT_PDF: Final[str] = "pdf"
SLIDES_EXPORT_FORMAT_PPTX: Final[str] = "pptx"
SLIDES_EXPORT_MIME_BY_FORMAT: Final[dict[str, str]] = {
    SLIDES_EXPORT_FORMAT_PDF: MIME_PDF,
    SLIDES_EXPORT_FORMAT_PPTX: MIME_PPTX,
}
SLIDES_DEFAULT_EXPORT_FORMAT: Final[str] = SLIDES_EXPORT_FORMAT_PDF

# ---------------------------------------------------------------------------
# Error codes (API-facing use the gsuite.* prefix)
# ---------------------------------------------------------------------------
ERROR_VAULT_NOT_AVAILABLE: Final[str] = "vault_service_not_available"
ERROR_ADDRESS_BOOK_NOT_AVAILABLE: Final[str] = "address_book_service_not_available"
ERROR_BLOB_STORAGE_NOT_AVAILABLE: Final[str] = "blob_storage_service_not_available"
ERROR_ADDRESS_BOOK_ENTRY_MISSING: Final[str] = "address_book_entry_missing"
ERROR_ADDRESS_BOOK_ENTRY_INCOMPLETE: Final[str] = "address_book_entry_incomplete"
ERROR_TOKEN_EXCHANGE_FAILED: Final[str] = "token_exchange_failed"
ERROR_REFRESH_TOKEN_ROTATE_FAILED: Final[str] = "refresh_token_rotate_failed"
ERROR_TOKEN_STORE_FAILED: Final[str] = "token_store_failed"
ERROR_OAUTH_STATE_INVALID: Final[str] = "oauth_state_invalid"
ERROR_SERVER_NOT_STARTED: Final[str] = "callback_server_not_started"
ERROR_SERVER_START_FAILED: Final[str] = "callback_server_start_failed"

# gsuite.* — surfaced to callers of the Workspace verbs
ERROR_NOT_CONNECTED: Final[str] = "gsuite.not_connected"
ERROR_AUTH_EXPIRED: Final[str] = "gsuite.auth_expired"
ERROR_PERMISSION_DENIED: Final[str] = "gsuite.permission_denied"
ERROR_RATE_LIMITED: Final[str] = "gsuite.rate_limited"
ERROR_NOT_FOUND: Final[str] = "gsuite.not_found"
ERROR_INVALID_PARAMS: Final[str] = "gsuite.invalid_params"
ERROR_API_ERROR: Final[str] = "gsuite.api_error"
ERROR_PATH_REFUSED: Final[str] = "gsuite.path_refused"
# 403 insufficientPermissions / ACCESS_TOKEN_SCOPE_INSUFFICIENT: the connected
# grant lacks a scope the call needs; the message names the scope and the
# connect_account step instead of an opaque 403.
ERROR_MISSING_SCOPE: Final[str] = "gsuite.missing_scope"
# The `account` argument named no connected account, or several accounts are
# connected and none is the default; the message lists the connected accounts.
ERROR_UNKNOWN_ACCOUNT: Final[str] = "gsuite.unknown_account"
# sheets_get_values' post-fetch fail-loud-over-cap (business-data limits,
# 2026-08-02): the effective row limit was exceeded, never silently truncated.
ERROR_RESULT_TOO_LARGE: Final[str] = "gsuite.result_too_large"

# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------
RESULT_TYPE_CONNECT: Final[str] = "g_suite_connect_account_result"
RESULT_TYPE_TEST_CONNECTION: Final[str] = "g_suite_test_connection_result"
RESULT_TYPE_LIST_ACCOUNTS: Final[str] = "g_suite_list_accounts_result"
RESULT_TYPE_DISCONNECT_ACCOUNT: Final[str] = "g_suite_disconnect_account_result"
RESULT_TYPE_SET_DEFAULT_ACCOUNT: Final[str] = "g_suite_set_default_account_result"
RESULT_TYPE_INTERFACE_START: Final[str] = "g_suite_interface_start_result"
RESULT_TYPE_INTERFACE_STOP: Final[str] = "g_suite_interface_stop_result"
RESULT_TYPE_GMAIL_LIST: Final[str] = "g_suite_gmail_list_result"
RESULT_TYPE_GMAIL_MESSAGE: Final[str] = "g_suite_gmail_message_result"
RESULT_TYPE_GMAIL_SEND: Final[str] = "g_suite_gmail_send_result"
RESULT_TYPE_DRIVE_LIST: Final[str] = "g_suite_drive_list_result"
RESULT_TYPE_DRIVE_DOWNLOAD: Final[str] = "g_suite_drive_download_result"
RESULT_TYPE_DRIVE_UPLOAD: Final[str] = "g_suite_drive_upload_result"
RESULT_TYPE_DRIVE_CREATE_FOLDER: Final[str] = "g_suite_drive_create_folder_result"
RESULT_TYPE_DRIVE_SHARE: Final[str] = "g_suite_drive_share_result"
RESULT_TYPE_SHEETS_CREATE: Final[str] = "g_suite_sheets_create_result"
RESULT_TYPE_SHEETS_GET_VALUES: Final[str] = "g_suite_sheets_get_values_result"
RESULT_TYPE_SHEETS_UPDATE_VALUES: Final[str] = "g_suite_sheets_update_values_result"
RESULT_TYPE_SHEETS_APPEND_VALUES: Final[str] = "g_suite_sheets_append_values_result"
RESULT_TYPE_SHEETS_BATCH_UPDATE: Final[str] = "g_suite_sheets_batch_update_result"
RESULT_TYPE_SHEETS_CREATE_FROM_FILES: Final[str] = "g_suite_sheets_create_from_files_result"
RESULT_TYPE_SHEETS_EXPORT: Final[str] = "g_suite_sheets_export_result"
RESULT_TYPE_DOCS_CREATE: Final[str] = "g_suite_docs_create_result"
RESULT_TYPE_DOCS_GET: Final[str] = "g_suite_docs_get_result"
RESULT_TYPE_DOCS_BATCH_UPDATE: Final[str] = "g_suite_docs_batch_update_result"
RESULT_TYPE_DOCS_EXPORT: Final[str] = "g_suite_docs_export_result"
RESULT_TYPE_SLIDES_CREATE: Final[str] = "g_suite_slides_create_result"
RESULT_TYPE_SLIDES_GET: Final[str] = "g_suite_slides_get_result"
RESULT_TYPE_SLIDES_BATCH_UPDATE: Final[str] = "g_suite_slides_batch_update_result"
RESULT_TYPE_SLIDES_EXPORT: Final[str] = "g_suite_slides_export_result"
