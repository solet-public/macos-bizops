"""LED-01 event-content embedding policy layer.

Three operations live here, mirroring :mod:`summarization` (the M6 summary
policy layer) against the EVENT corpus instead of the summary corpus:

* :meth:`EventEmbeddingWriter.embed_event` — chunk one embeddable
  ``__event`` row's ``content_text``, generate embeddings via
  :meth:`EmbeddingServiceInterface.generate_embeddings`, and store them via
  :meth:`VectorServiceInterface.store_vectors` under
  ``EVENT_VECTOR_NAMESPACE`` with the deterministic
  ``external_id = f"{event_id}:{chunk_index}"``.
* :meth:`EventEmbeddingWriter.embed_missing_events` — the drain primitive:
  page not-yet-embedded candidates newest-first and embed up to a bounded
  batch. Serves the operator subset backfill NOW and the Lane-1 scheduled
  drain later (same primitive, cron-driven).
* :meth:`EventEmbeddingWriter.search` — embed the query, run ANN over the
  event namespace, and join back to ``session_ledger__event`` rows.

Scope filter (operator ruling 2026-07-06, Option B): embed ONLY content
intended for the user — ``event_type == MESSAGE`` AND ``role`` in
{user, assistant} AND NOT internal thinking. Claude ``thinking`` blocks are
already dropped at ingest (``vendor/claude_code.py`` ``_SKIP_BLOCK_KINDS``),
but Codex ``reasoning`` IS stored as an ASSISTANT MESSAGE with
``content_json={"subtype": "reasoning"}`` — the state-interface filter
grammar cannot reach a JSON subfield, so that exclusion happens here in
Python (:func:`is_embeddable_event`). Codex ``worklog`` messages share the
same storage shape but are user-visible activity narration, not internal
thinking, so they stay embeddable.

Injected boilerplate stays out of the index (prb_9046eec0). A Claude
user line the vendor itself declares injected is stored with
``content_json={"subtype": "vendor_injected", ...}`` (``vendor/claude_code.py``)
and is excluded like ``reasoning``. Claude delivery notices carry the
``platform_notice`` subtype and are excluded the same way. An event whose text is on the exclusion map
the operator records (:mod:`event_embedding_exclusions`) is not embedded, except the
one copy an entry keeps. The writer reads that map once per drain fire, once per
``embed_missing_events`` call and once per direct ``embed_event`` call; a failed
read halts the drain fire rather than embed a text a clean-up removed.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ananta.llm.session_ledger.event_embedding_checkpoint import (
    SweepCheckpoint,
    checkpoint_page,
    finish_sweep,
    prepare_sweep,
)
from ananta.llm.session_ledger.event_embedding_exclusions import EventEmbeddingExclusions
from ananta.llm.session_ledger.event_embedding_pacing import DutyCycle, PacingSettings
from ananta.llm.session_ledger.history_health import build_history_health
from ananta.llm.session_ledger.schema import EVENT_VECTOR_NAMESPACE
from ananta.llm.session_ledger.search import project_event_window_row
from ananta.llm.session_ledger.types import EventType, MessageRole
from ananta.services.embedding_service.input_budget import split_to_fit

if TYPE_CHECKING:
    from ananta.interfaces.embedding_service_interface import EmbeddingServiceInterface, TokenBudget
    from ananta.interfaces.vector_service_interface import VectorServiceInterface
    from ananta.llm.session_ledger.repository import SessionLedgerRepository

logger = logging.getLogger(__name__)

# Per-chunk character window. 99% of the live corpus fits in ONE window
# (p99 content_text length ≈ 7.3K chars, measured 2026-07-06); anything
# longer is chunked with overlap below. New ingest inlines only
# ≤ CONTENT_INLINE_TEXT_MAX_BYTES (4 KB) so multi-chunk events are almost
# exclusively legacy pre-blob-offload rows reached by the backfill.
EVENT_CHUNK_MAX_CHARS = 8192

# Overlap between consecutive chunks so a phrase straddling a window
# boundary still lands whole in at least one chunk.
EVENT_CHUNK_OVERLAP_CHARS = 512

# Upper bound on chunks per event (~123K chars of coverage). The corpus max
# is a 310K-char legacy blob; embedding its full tail is index pollution,
# not signal. Truncation is NEVER silent — ``embed_event`` logs it and
# reports it in its return envelope.
EVENT_MAX_CHUNKS = 16

# ``content_json.subtype`` values excluded from embedding: internal
# thinking that happens to share the ASSISTANT-MESSAGE storage shape
# (Codex ``reasoning``), Claude vendor-injected lines, and platform delivery
# notices (the latter two set by ``vendor/claude_code.py``; prb_9046eec0).
# Codex ``worklog`` (same shape) is deliberately NOT here — it is
# user-visible activity narration.
EXCLUDED_MESSAGE_SUBTYPES = frozenset({"reasoning", "vendor_injected", "platform_notice"})

# Every Nth drain fire is a RECONCILIATION full-sweep (cursor ignored, whole
# corpus re-checked) rather than an incremental forward pass. This is the
# guarantee that closes the imported_at visibility race: imported_at is
# assigned before the autocommit insert, so a row can commit into visibility
# BELOW the already-advanced fast cursor; a periodic full find-missing sweep
# re-reads it and embeds it. At the boot cadence (a drain every 10 min) 144
# fires ≈ one full reconciliation per day — cheap amortized (the sweep only
# EMBEDS the rare straggler; already-embedded rows are find_missing-skipped),
# and it bounds a race-skipped event's un-searchable window to ~a day.
_RECONCILE_EVERY_FIRES = 144

# Embedded after an event fails: if even this fails the embedder is down, not the event (iss_6aa96266).
_EMBEDDER_PROBE_TEXT = "embedder health probe"

# What the page path's per-event embed re-checks against: nothing, because ``_embed_missing_in_page`` already applied
# the map read once for the fire or call. Reading the map again per event would cost a KV read each and, inside
# ``_embed_event_or_skip``'s handler, turn a failed read into a skipped event instead of a halted fire (prb_9046eec0).
_MAP_APPLIED_BY_PAGE = EventEmbeddingExclusions()

# The user-facing message roles (operator scope ruling 2026-07-06).
EMBEDDABLE_EVENT_ROLES = frozenset(
    {MessageRole.USER.value, MessageRole.ASSISTANT.value},
)


class EventEmbeddingServicesUnavailableError(Exception):
    """Raised when event embedding is invoked without embedding+vector bindings.

    Cloud profiles can ship without these bindings; the ledger service still
    loads so the M1-M5 surface remains available, but event-content
    embedding fails closed (same posture as M6's
    ``SummaryServicesUnavailableError``).
    """


def _content_json_subtype(content_json: object) -> str | None:
    """Extract ``content_json.subtype`` from a read-back ``__event`` row.

    The column is JSONB; psycopg returns it as a ``dict`` (or ``None``).
    Any other shape carries no subtype by definition.
    """
    if isinstance(content_json, dict):
        subtype = content_json.get("subtype")
        return subtype if isinstance(subtype, str) else None
    return None


def is_embeddable_event(row: dict[str, Any], exclusions: EventEmbeddingExclusions | None = None) -> bool:
    """Apply the operator scope filter, and the recorded exclusion map when given, to one raw ``__event`` row.

    MESSAGE events from user/assistant with non-blank inline content, minus
    the excluded subtypes (see module docstring) and minus the texts the
    ``exclusions`` map excludes. Omitting the map EMBEDS excluded texts: every
    path that stores vectors passes the map it read. The event_type +
    role + content-presence legs are ALSO expressed in the candidate read's
    SQL filter; this predicate re-checks them so a caller holding an
    arbitrary row (e.g. ``embed_event`` invoked directly) gets the same
    scope, and adds the JSON-subfield and map legs SQL cannot express.
    """
    if row.get("event_type") != EventType.MESSAGE.value:
        return False
    if row.get("role") not in EMBEDDABLE_EVENT_ROLES:
        return False
    content = row.get("content_text")
    if not isinstance(content, str) or not content.strip():
        return False
    if _content_json_subtype(row.get("content_json")) in EXCLUDED_MESSAGE_SUBTYPES:
        return False
    return exclusions is None or not exclusions.excludes(row)


def chunk_event_content(text: str, budget: TokenBudget | None = None) -> list[str]:
    """Split ``content_text`` into embedding-sized chunks.

    With a provider ``budget`` (iss_9166af93) every chunk fits BOTH the
    ``EVENT_CHUNK_MAX_CHARS`` window and the provider's token ceiling, cut at
    natural boundaries with ``EVENT_CHUNK_OVERLAP_CHARS`` of overlap: Core AI
    refuses any input over 2048 tokens, and ~10% of 4-8K-char messages exceed
    that inside one 8192-char window.  Without a budget (a provider that
    declares none) the fixed character windows below apply unchanged.

    Whole text when it fits one window; otherwise windows advancing by
    ``window - overlap`` so consecutive chunks share
    ``EVENT_CHUNK_OVERLAP_CHARS``. The final window ends exactly at the text
    end (no pure-overlap tail chunk is emitted). The per-event chunk BOUND is
    applied by :meth:`EventEmbeddingWriter.embed_event`, which has the event
    context to log a truncation loudly; this function is pure.
    """
    if budget is not None:
        return split_to_fit(
            text,
            lambda window: len(window) <= EVENT_CHUNK_MAX_CHARS and budget.fits(window),
            overlap_chars=EVENT_CHUNK_OVERLAP_CHARS,
        )
    if len(text) <= EVENT_CHUNK_MAX_CHARS:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + EVENT_CHUNK_MAX_CHARS, len(text))
        chunks.append(text[start:end])
        if end == len(text):
            break
        start = end - EVENT_CHUNK_OVERLAP_CHARS
    return chunks


def chunk_policy(budget: TokenBudget | None) -> str:
    """The chunking policy identity: which window every stored chunk was cut to (iss_9166af93).

    The first drain under a new policy (a provider with a different budget,
    e.g. LM Studio -> Core AI) is a full reconciliation sweep -- the backfill
    for every event the old policy failed to embed or embedded truncated
    (:func:`policy_backfill_chunks`).  The policy is recorded only after a
    clean sweep. Interrupted sweeps resume their checkpoint; exhausted failures
    wait for the existing periodic reconciliation retry.
    """
    if budget is None:
        return f"chars:{EVENT_CHUNK_MAX_CHARS}"
    return f"tokens:{budget.max_input_tokens}+chars:{EVENT_CHUNK_MAX_CHARS}"


@dataclass(frozen=True, slots=True)
class PolicyBackfill:
    """One chunking-policy backfill sweep: the new budget and the policy the stored vectors were cut to.

    ``previous`` is the recorded policy, ``None`` for a ledger embedded before
    policies were recorded -- which only ever cut fixed character windows.
    """

    budget: TokenBudget | None
    previous: str | None


def policy_backfill_chunks(text: str, backfill: PolicyBackfill) -> int | None:
    """How many old-policy chunks ``text`` must replace, or ``None`` when its stored vectors already match.

    An event is re-embedded when its stored chunks differ from what the new
    policy cuts -- compared as text, both capped at ``EVENT_MAX_CHUNKS`` --
    not when one chunk id happens to be absent: an over-budget old chunk can
    share its id with a fitting new one, and at the cap the counts coincide
    (iss_50df7f10).  Core AI refused such chunks, and LM Studio silently
    embedded only their first 2048 tokens (iss_a6fffbb6).  A previous policy
    this code cannot reproduce counts every event as stale: the sweep then
    re-embeds everything once rather than guess which vectors survived.
    """
    new = chunk_event_content(text, backfill.budget)[:EVENT_MAX_CHUNKS]
    if backfill.previous not in (None, chunk_policy(None)):
        return EVENT_MAX_CHUNKS
    old = chunk_event_content(text, None)[:EVENT_MAX_CHUNKS]
    return None if old == new else len(old)


def _chunks_to_replace(row: dict[str, object], missing: bool, backfill: PolicyBackfill | None) -> int | None:
    """Old chunk ids to clear when ``row`` must be (re-)embedded; ``None`` when it is embedded and current."""
    stale = None if backfill is None else policy_backfill_chunks(str(row["content_text"]), backfill)
    if stale is not None:
        return stale
    return 0 if missing else None


def _current_policy_probe(text: str, backfill: PolicyBackfill, old_count: int) -> tuple[int, bool] | None:
    """``(chunk index, current when present)`` showing the new cut already landed, else ``None`` (prb_f6964132).

    Re-embedding deletes the old ids past the new count and stores the new ones, so the last id of the
    longer cut tells the two apart: a new cut with more chunks is current when its last id exists, one
    with fewer is current when the old last id is gone.  Only a reproducible previous policy has a real
    ``old_count``; equal counts cannot be told apart and are re-embedded.
    """
    if backfill.previous not in (None, chunk_policy(None)):
        return None
    new_count = len(chunk_event_content(text, backfill.budget)[:EVENT_MAX_CHUNKS])
    if new_count > old_count:
        return new_count - 1, True
    if new_count < old_count:
        return old_count - 1, False
    return None


def require_query_fits(query: str, budget: TokenBudget | None) -> None:
    """Refuse, naming both counts, a search query the provider would refuse; never truncate it."""
    if budget is not None and not budget.fits(query):
        raise ValueError(
            f"search_event_content query has {budget.count(query)} tokens; the embedding provider accepts at most {budget.max_input_tokens} -- shorten the query",
        )


def event_chunk_external_id(event_id: str, chunk_index: int) -> str:
    """The deterministic vector-store ``external_id`` for one event chunk.

    Chunk 0 doubles as the "event is embedded" presence discriminator used
    by :meth:`EventEmbeddingWriter.embed_missing_events` — every embedded
    event has a ``:0`` row, whatever its chunk count.
    """
    return f"{event_id}:{chunk_index}"


def event_embedding_frontier(repository: SessionLedgerRepository) -> tuple[bool, str | None, str | None]:
    """Whether the drain's cursor has reached the newest in-scope message, the cursor, and that message's arrival. Two index reads, no count."""
    cursor = repository.get_event_embed_cursor()
    newest_rows = repository.list_event_embedding_candidates(
        limit=1,
        order_column="imported_at",
        ascending=False,
    )
    newest_imported_at = str(newest_rows[0]["imported_at"]) if newest_rows else None
    if newest_imported_at is None:
        caught_up = True
    elif cursor is None:
        caught_up = False
    else:
        caught_up = cursor >= newest_imported_at
    return caught_up, cursor, newest_imported_at


def build_event_embedding_coverage(
    *,
    repository: SessionLedgerRepository,
    vector_service: VectorServiceInterface | None,
) -> dict[str, Any]:
    """Read-only LED-01 embedding coverage: drain frontier + embedded-chunk count.

    Answers "is the event-content backfill caught up?" deterministically with NO
    O(N) corpus scan. ``caught_up`` compares the durable arrival-order drain
    cursor against the newest in-scope (SQL-leg) candidate's ``imported_at``,
    coerced through the SAME ``str(...)`` the drain applies when it persists the
    cursor, so the string frontier compares byte-for-byte. ``caught_up=True``
    means the arrival frontier has reached the newest in-scope event; a straggler
    that committed BELOW the advanced cursor (the ``imported_at`` pre-assign
    visibility race) is the periodic reconciliation sweep's job — that full
    ``find_missing`` sweep, not this read, is the completeness backstop.
    ``embedded_chunk_count`` is the live vector count in the event namespace
    (CHUNKS, not distinct events — an event spans 1..N chunks).
    """
    caught_up, cursor, newest_imported_at = event_embedding_frontier(repository)
    return {
        "caught_up": caught_up,
        "cursor_imported_at": cursor,
        "newest_in_scope_imported_at": newest_imported_at,
        "embedded_chunk_count": _embedded_chunk_count(vector_service),
        **_sweep_health(repository, cursor),
    }


def _sweep_health(repository: SessionLedgerRepository, cursor: str | None) -> dict[str, Any]:
    """Remaining work and measured rate, so completion is a read, not a guess (prb_f6964132, ord 64 check 2).

    Remaining is counted in candidate EVENTS (SQL scope legs): how many chunks they hold is only
    known after tokenizing them.  A sweep re-walks every candidate past its checkpoint, most of
    them skipped as already embedded, so its ETA uses the measured candidate scan rate.
    """
    checkpoint = repository.get_event_embed_checkpoint()
    sweep_after = checkpoint.after[0] if checkpoint is not None and checkpoint.after is not None else None
    past_sweep = None if checkpoint is None else repository.count_event_embedding_candidates_after(sweep_after)
    past_cursor = repository.count_event_embedding_candidates_after(cursor)
    progress = repository.get_event_embed_progress()
    return {
        "sweep_checkpoint": checkpoint.payload() if checkpoint is not None else None,
        "remaining_candidate_events_past_cursor": past_cursor,
        "remaining_candidate_events_past_sweep": past_sweep,
        "drain_progress": progress,
        **_measured_rates(progress or {}, past_sweep if past_sweep is not None else past_cursor),
    }


def _measured_rates(progress: dict[str, object], remaining: int) -> dict[str, float | None]:
    """Per-hour rates of the recorded fire and the ETA for ``remaining`` candidates; ``None`` before a page completes."""
    hours = _number(progress.get("elapsed_seconds")) / 3600
    if not hours:
        return {"candidates_scanned_per_hour": None, "events_embedded_per_hour": None, "estimated_hours_remaining": None}
    scanned = _number(progress.get("candidates_scanned")) / hours
    return {
        "candidates_scanned_per_hour": scanned,
        "events_embedded_per_hour": _number(progress.get("events_embedded")) / hours,
        "estimated_hours_remaining": remaining / scanned if scanned else None,
    }


def _number(raw: object) -> float:
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else 0.0


def _embedded_chunk_count(vector_service: VectorServiceInterface | None) -> int:
    """Live vector (chunk) count in the event namespace; 0 when empty/unbound.

    ``get_namespace_stats`` raises ``ValueError`` on an empty-or-absent namespace
    (nothing embedded yet); the honest coverage value there is 0, not an error. A
    non-completed envelope and an unbound ``vector_service`` are treated the same.
    """
    if vector_service is None:
        return 0
    try:
        result = vector_service.get_namespace_stats(namespace=EVENT_VECTOR_NAMESPACE)
    except ValueError:
        return 0
    if result.get("action_status") != "completed":
        return 0
    inner = _as_dict(_as_dict(result.get("data")).get("result"))
    raw = inner.get("vector_count")
    return int(raw) if isinstance(raw, int) else 0


class EventEmbeddingWriter:
    """All policy for event-content embeddings; the repository persists rows.

    Created by :class:`SessionLedgerService` once per construction and
    reused across calls — holds no per-call state (mirrors
    :class:`summarization.SummaryWriter`).
    """

    __slots__ = ("_repository", "_embedding_service", "_vector_service")

    def __init__(
        self,
        *,
        repository: SessionLedgerRepository,
        embedding_service: EmbeddingServiceInterface | None,
        vector_service: VectorServiceInterface | None,
    ) -> None:
        self._repository = repository
        self._embedding_service = embedding_service
        self._vector_service = vector_service

    # ------------------------------------------------------------------
    # Write — one event
    # ------------------------------------------------------------------

    def embed_event(self, event_row: dict[str, Any], *, replaces_chunks: int = 0, exclusions: EventEmbeddingExclusions | None = None) -> dict[str, Any]:
        """Chunk + embed + store one embeddable ``__event`` row.

        Idempotent under retry: events are append-only immutable, so the
        chunking is deterministic per event — the same-id delete before the
        store clears any partial residue from a previous failed attempt
        without needing to know its extent. Chunk 0 is stored FIRST so the
        presence discriminator only exists once at least one chunk landed.
        ``replaces_chunks`` (a chunking-policy backfill) also deletes the old
        policy's chunk ids past the new count, so no stale tail survives.
        Without ``exclusions`` the recorded exclusion map is read once here.
        """
        self._require_services()
        event_id = str(event_row["id"])
        exclusions = self._repository.get_event_embedding_exclusions() if exclusions is None else exclusions
        if not is_embeddable_event(event_row, exclusions):
            raise ValueError(
                f"event {event_id} is outside the embeddable scope (MESSAGE + user/assistant + non-blank content, minus excluded subtypes {sorted(EXCLUDED_MESSAGE_SUBTYPES)} and texts on the recorded exclusion map)",
            )
        phase = "generation"
        try:
            content = str(event_row["content_text"])
            chunks = chunk_event_content(content, self._input_budget())
            truncated = len(chunks) > EVENT_MAX_CHUNKS
            if truncated:
                # Coverage is reported in chunks and characters actually kept: under token
                # windows a chunk's length varies, so no character constant describes it.
                kept_chars = content.find(chunks[EVENT_MAX_CHUNKS - 1]) + len(chunks[EVENT_MAX_CHUNKS - 1])
                logger.warning(
                    "embed_event: event %s produced %d chunks; embedding the first %d (%d of %d chars) and dropping the last %d",
                    event_id,
                    len(chunks),
                    EVENT_MAX_CHUNKS,
                    kept_chars,
                    len(content),
                    len(chunks) - EVENT_MAX_CHUNKS,
                )
                chunks = chunks[:EVENT_MAX_CHUNKS]
            vectors = self._generate_embeddings(chunks)
            external_ids = [event_chunk_external_id(event_id, index) for index in range(len(chunks))]
            phase = "delete"
            self._delete_existing_vectors(
                [event_chunk_external_id(event_id, index) for index in range(max(len(chunks), replaces_chunks))],
            )
            records = self._build_vector_records(
                event_row=event_row,
                event_id=event_id,
                vectors=vectors,
                external_ids=external_ids,
            )
            phase = "store"
            self._store_vectors(records)
        except Exception as exc:
            exc.add_note(f"event_embedding_phase={phase}")
            raise
        return {
            "event_id": event_id,
            "chunks_stored": len(chunks),
            "external_ids": external_ids,
            "truncated": truncated,
        }

    # ------------------------------------------------------------------
    # Write — drain the not-yet-embedded backlog (bounded batch)
    # ------------------------------------------------------------------

    def embed_missing_events(
        self,
        *,
        batch_limit: int,
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Embed up to ``batch_limit`` not-yet-embedded events, newest first.

        Pages the candidate read (SQL legs of the scope filter), applies the
        Python legs (:func:`is_embeddable_event` — the excluded subtypes and
        the exclusion map, read once per call), asks the vector store which chunk-0 external_ids are
        missing, and embeds those events. Newest-first so fresh conversation
        content becomes searchable before the historical backlog. Bounded
        per call — the caller (operator backfill now, the Lane-1 drain
        later) loops while ``exhausted`` is false.
        """
        self._require_services()
        if batch_limit < 1:
            raise ValueError("embed_missing_events batch_limit must be >= 1")
        exclusions = self._repository.get_event_embedding_exclusions()
        tally = {
            "candidates_scanned": 0,
            "events_embedded": 0,
            "chunks_stored": 0,
            "events_skipped_existing": 0,
            "events_skipped_duplicate": 0,
            "events_skipped_filtered": 0,
            "events_truncated": 0,
            "events_failed": 0,
        }
        cursor: tuple[object, object] | None = None
        exhausted = False
        while tally["events_embedded"] < batch_limit:
            rows = self._repository.list_event_embedding_candidates(
                limit=page_size,
                after=cursor,
            )
            if not rows:
                exhausted = True
                break
            tally["candidates_scanned"] += len(rows)
            cursor = (rows[-1]["event_at"], rows[-1]["id"])
            self._embed_missing_in_page(rows, batch_limit=batch_limit, tally=tally, exclusions=exclusions)
            if len(rows) < page_size:
                exhausted = True
                break
        return {**tally, "exhausted": exhausted, "batch_limit": batch_limit}

    def _embed_missing_in_page(
        self,
        rows: list[dict[str, object]],
        *,
        batch_limit: int | None,
        tally: dict[str, int],
        exclusions: EventEmbeddingExclusions,
        backfill: PolicyBackfill | None = None,
        fire: DrainFire | None = None,
    ) -> None:
        """Embed the not-yet-embedded embeddable events of one candidate page; ``exclusions`` is the map the caller read.

        ``batch_limit=None`` embeds every missing event in the page with no cap
        — the drain path (:meth:`drain_missing_events`), which bounds work by
        the durable cursor, not a per-call count.  ``backfill`` is set on a
        chunking-policy backfill sweep: an event whose stored chunks differ
        from the new policy's is re-embedded too (see
        :func:`policy_backfill_chunks`).  ``fire.fresh`` holds the events this fire already embedded under
        the current policy; they are never embedded twice, and a successful embed joins it.
        """
        embeddable = [row for row in rows if is_embeddable_event(dict(row), exclusions)]
        tally["events_skipped_filtered"] += len(rows) - len(embeddable)
        if not embeddable:
            return
        plan, current = _plan_page(self, embeddable, backfill)
        for row, replaces in plan:
            if batch_limit is not None and tally["events_embedded"] >= batch_limit:
                return
            _embed_planned(self, row, replaces, current, tally, fire)

    # ------------------------------------------------------------------
    # Write — Lane-1 heartbeat drain (durable cursor, drain-until-caught-up)
    # ------------------------------------------------------------------

    def drain_missing_events(self, *, page_size: int = 100) -> dict[str, Any]:
        """Embed every not-yet-embedded event in ARRIVAL order from the cursor.

        The Lane-1 steady-state drainer, distinct from
        :meth:`embed_missing_events` (the bounded, newest-first-by-vendor-time,
        restart-from-head operator/manual primitive). This walks the durable
        ``imported_at`` (arrival-time) frontier ASCending and persists it per
        page, giving five properties the manual primitive cannot:

        * **Reconciliation — hard completeness under concurrency.** Every
          ``_RECONCILE_EVERY_FIRES``-th fire (a durable KV counter) IGNORES the
          cursor and re-checks the whole corpus. This closes the visibility
          race: ``imported_at`` is assigned in Python before the autocommit
          insert, so it is not commit-visibility-monotonic — a row can become
          visible BELOW the already-advanced cursor and the incremental pass
          would never re-read it. The periodic full ``find_missing`` sweep
          re-reads it and embeds it, so completeness is a hard EVENTUAL
          guarantee (bound: one reconcile interval), not a probabilistic one.
        * **Arrival-order — correct under out-of-order imports.** Keying on
          ``imported_at`` (platform receive time, per-row ``now()`` at append),
          NOT vendor ``event_at``, means a historical session imported after the
          cursor advanced (a cloud/export/history backfill — the ledger's
          routine load) still sorts AFTER the cursor and is embedded. An
          ``event_at`` frontier would strand it in a permanent silent gap.
        * **O(N) backfill, O(new) steady state.** A caught-up fire reads only
          arrivals past the cursor, not a full-corpus rescan every fire.
        * **Restart-resumable + tie-safe.** The persisted cursor is a single
          arrival timestamp; the drain restarts INCLUSIVELY at it (the
          empty-string id sentinel sorts before every uuid, so ``> (cursor, "")``
          re-reads every row sharing the boundary ``imported_at`` and
          ``find_missing`` skips the embedded ones — closing the same-arrival
          uuid-tiebreak gap that a strict ``(imported_at, id)`` cursor leaves).
        * **Transient-safe / poison-loud.** Generation outages, delete/store
          failures and unknown errors do NOT advance the page cursor — the fire halts and the
          next heartbeat retries the same page once it recovers (idempotent
          skip-existing means no double work). A lone un-embeddable event is
          instead skipped with a WARNING naming its event_id and counted in
          ``events_failed`` so it cannot stall the cursor for its whole page
          (iss_6aa96266); it stays un-embedded, so the reconciliation sweep
          retries it rather than the gap being silent.

        Runs on the single-slot drain thread (see
        ``SessionLedgerService.drain_event_embeddings``) so its synchronous
        embedder/vector calls cannot park the action queue. Returns the
        Policy sweeps checkpoint each completed page in existing KV, retaining
        the original previous policy. Exhausted failures remain pending until
        the next 144-fire reconciliation; ordinary fires continue incrementally.
        Results include pending checkpoint and retry timing. Returns the
        drain-wide tally plus ``halted_on_error`` and ``reconcile`` (True when
        this fire was a full-corpus reconciliation sweep).
        """
        self._require_services()
        if page_size < 1:
            raise ValueError("drain_missing_events page_size must be >= 1")
        policy = chunk_policy(self._input_budget())
        tally: dict[str, int] = dict.fromkeys(
            (
                "candidates_scanned",
                "events_embedded",
                "chunks_stored",
                "events_skipped_existing",
                "events_skipped_current",
                "events_skipped_duplicate",
                "events_skipped_filtered",
                "events_truncated",
                "events_failed",
                "events_deferred",
                "pages",
                "paused_ms",
            ),
            0,
        )
        active: SweepCheckpoint | None = None
        pending: SweepCheckpoint | None = None
        reconcile = False
        fire = 0
        halted_on_error = False
        pending_readback_available = True
        try:
            exclusions = self._repository.get_event_embedding_exclusions()
            fire = self._repository.bump_event_embed_drain_counter()
            active, pending = prepare_sweep(self._repository, policy, scheduled=fire % _RECONCILE_EVERY_FIRES == 0)
            reconcile = active is not None
            active, pending = _walk_fire(self, page_size, policy, (active, pending), tally, exclusions)
        except Exception as exc:
            halted_on_error = True
            tally["events_deferred"] += 1
            logger.exception("drain_missing_events: deferred page=%d (%s); durable progress retained; next heartbeat retries", tally["pages"] + 1, exc)
            try:
                pending = self._repository.get_event_embed_checkpoint()
            except Exception:
                pending_readback_available = False
                logger.warning("pending checkpoint readback unavailable; last known state only", exc_info=True)
        return {
            **tally,
            "halted_on_error": halted_on_error,
            "reconcile": reconcile,
            "chunk_policy": policy,
            "policy_backfill": bool(active and active.previous != policy),
            "pending_checkpoint": pending.payload() if pending else None,
            "pending_readback_available": pending_readback_available,
            "next_reconciliation_in_fires": _RECONCILE_EVERY_FIRES - fire % _RECONCILE_EVERY_FIRES,
        }

    def _input_budget(self) -> TokenBudget | None:
        if self._embedding_service is None:
            raise EventEmbeddingServicesUnavailableError("event-content embedding requires embedding_service")
        return self._embedding_service.input_token_budget()

    # ------------------------------------------------------------------
    # Read — semantic search over event content
    # ------------------------------------------------------------------

    def search(self, *, query: str, limit: int) -> list[dict[str, Any]]:
        """Top-k event chunks joined back to their ``__event`` rows.

        Embeds the query, runs ANN over ``EVENT_VECTOR_NAMESPACE``, parses
        each hit's ``external_id`` back to ``(event_id, chunk_index)``, and
        joins to the event rows. Results carry the same event envelope as
        ``list_events_by_source_window`` plus ``chunk_index`` + ``score``
        (cosine similarity, descending).
        """
        self._require_services()
        if limit < 1:
            raise ValueError("search_event_content limit must be >= 1")
        require_query_fits(query, self._input_budget())
        query_vector = self._generate_embeddings([query])[0]
        ann_rows = self._vector_search(query_vector=query_vector, top_k=limit)
        hits = self._parse_ann_hits(ann_rows)
        if not hits:
            return []
        event_ids = list({event_id for event_id, _, _ in hits})
        rows_by_id = {str(row["id"]): row for row in self._repository.list_events_by_ids(event_ids)}
        envelopes = [
            {
                **project_event_window_row(rows_by_id[event_id]),
                "chunk_index": chunk_index,
                "score": score,
            }
            for event_id, chunk_index, score in hits
            if event_id in rows_by_id
        ]
        envelopes.sort(key=lambda envelope: float(envelope["score"]), reverse=True)
        return envelopes

    @staticmethod
    def _parse_ann_hits(
        ann_rows: list[dict[str, Any]],
    ) -> list[tuple[str, int, float]]:
        """Convert pgvector ANN rows into ``(event_id, chunk_index, similarity)``.

        pgvector returns cosine ``distance`` in [0, 2]; converted to
        similarity (``1 - distance``) to match the ledger search-score
        contract (same conversion as ``SummaryWriter._build_score_map``).
        Rows missing ``external_id``/``distance`` or with a malformed
        external_id are skipped — an ANN row that cannot be joined back
        carries no renderable result.
        """
        hits: list[tuple[str, int, float]] = []
        for row in ann_rows:
            external_id = row.get("external_id")
            distance = row.get("distance")
            if not isinstance(external_id, str) or distance is None:
                continue
            event_id, separator, chunk_part = external_id.rpartition(":")
            if not separator or not event_id or not chunk_part.isdigit():
                continue
            hits.append((event_id, int(chunk_part), 1.0 - float(distance)))
        return hits

    # ------------------------------------------------------------------
    # Internals — service-envelope seams
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Read — embedding coverage (LED-01 backfill frontier)
    # ------------------------------------------------------------------

    def coverage(self) -> dict[str, Any]:
        """Read-only LED-01 embedding coverage (frontier + chunk count).

        Thin delegator to the module-level fold
        :func:`build_event_embedding_coverage` (mirrors census's
        ``census_source_rows`` → ``build_census`` shape — the read logic lives
        outside the writer's write-focused surface).
        """
        coverage = build_event_embedding_coverage(repository=self._repository, vector_service=self._vector_service)
        return {**coverage, "history_health": self.history_health()}

    def history_health(self) -> dict[str, Any]:
        """Whether the index still moves and every session was readable; cheap enough for the operator health read."""
        return build_history_health(self._repository, index_bound=self._embedding_service is not None and self._vector_service is not None)

    def _require_services(self) -> None:
        if self._embedding_service is None or self._vector_service is None:
            raise EventEmbeddingServicesUnavailableError(
                "event-content embedding requires both embedding_service and vector_service bindings; this profile has not bound at least one of them.",
            )

    def _generate_embeddings(self, texts: list[str]) -> list[list[float]]:
        """One batched ``generate_embeddings`` call; one vector per input.

        Envelope reads follow the real provider shape
        ``data.result.embeddings`` — see the 2026-06-01 wrong-shape lesson
        pinned in ``summarization._generate_embedding``.
        """
        if self._embedding_service is None:  # pragma: no cover - guarded above
            raise EventEmbeddingServicesUnavailableError("embedding_service is None")
        result = self._embedding_service.generate_embeddings(
            inputs=texts,
            input_type="text",
        )
        if result.get("action_status") != "completed":
            raise RuntimeError(
                f"embedding_service.generate_embeddings failed: {result.get('error')!r}",
            )
        data = _as_dict(result.get("data"))
        inner = _as_dict(data.get("result"))
        embeddings = inner.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(texts):
            raise RuntimeError(
                f"embedding_service returned {len(embeddings) if isinstance(embeddings, list) else 'no'} embeddings for {len(texts)} inputs; refusing a partial store",
            )
        vectors: list[list[float]] = []
        for embedding in embeddings:
            if not isinstance(embedding, list) or not embedding:
                raise RuntimeError(
                    "embedding_service returned a malformed embedding entry",
                )
            vectors.append([float(value) for value in embedding])
        return vectors

    @staticmethod
    def _build_vector_records(
        *,
        event_row: dict[str, Any],
        event_id: str,
        vectors: list[list[float]],
        external_ids: list[str],
    ) -> list[dict[str, object]]:
        """Assemble the ``store_vectors`` records (chunk 0 first)."""
        event_at = event_row.get("event_at")
        return [
            {
                "external_id": external_ids[index],
                "vector": vector,
                "dimension": len(vector),
                "metadata": {
                    "event_id": event_id,
                    "session_id": str(event_row.get("session_id")),
                    "event_at": str(event_at) if event_at is not None else None,
                    "chunk_index": index,
                },
            }
            for index, vector in enumerate(vectors)
        ]

    def _store_vectors(self, records: list[dict[str, object]]) -> None:
        if self._vector_service is None:  # pragma: no cover - guarded above
            raise EventEmbeddingServicesUnavailableError("vector_service is None")
        result = self._vector_service.store_vectors(
            namespace=EVENT_VECTOR_NAMESPACE,
            vectors=records,
        )
        if result.get("action_status") != "completed":
            raise RuntimeError(
                f"vector_service.store_vectors failed: {result.get('error')!r}",
            )

    def _delete_existing_vectors(self, external_ids: list[str]) -> None:
        if self._vector_service is None:  # pragma: no cover - guarded above
            raise EventEmbeddingServicesUnavailableError("vector_service is None")
        result = self._vector_service.delete_by_external_ids(
            namespace=EVENT_VECTOR_NAMESPACE,
            external_ids=external_ids,
        )
        if result.get("action_status") != "completed":
            raise RuntimeError(
                f"vector_service.delete_by_external_ids failed: {result.get('error')!r}",
            )

    def _find_missing_external_ids(self, candidates: list[str]) -> set[str]:
        if self._vector_service is None:  # pragma: no cover - guarded above
            raise EventEmbeddingServicesUnavailableError("vector_service is None")
        result = self._vector_service.find_missing_external_ids(
            namespace=EVENT_VECTOR_NAMESPACE,
            candidate_external_ids=candidates,
        )
        if result.get("action_status") != "completed":
            raise RuntimeError(
                f"vector_service.find_missing_external_ids failed: {result.get('error')!r}",
            )
        data = _as_dict(result.get("data"))
        inner = _as_dict(data.get("result"))
        missing = inner.get("missing")
        if not isinstance(missing, list):
            raise RuntimeError(
                "vector_service.find_missing_external_ids returned no 'missing' list; refusing to guess the embedded set",
            )
        return {str(external_id) for external_id in missing}

    def _vector_search(
        self,
        *,
        query_vector: list[float],
        top_k: int,
    ) -> list[dict[str, Any]]:
        """ANN read with the real provider envelope shape (``data.result.results``)."""
        if self._vector_service is None:  # pragma: no cover - guarded above
            raise EventEmbeddingServicesUnavailableError("vector_service is None")
        result = self._vector_service.search_similar(
            namespace=EVENT_VECTOR_NAMESPACE,
            query_vector=query_vector,
            top_k=top_k,
        )
        if result.get("action_status") != "completed":
            raise RuntimeError(
                f"vector_service.search_similar failed: {result.get('error')!r}",
            )
        data = _as_dict(result.get("data"))
        inner = _as_dict(data.get("result"))
        rows = inner.get("results")
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]


def _plan_page(
    writer: EventEmbeddingWriter,
    embeddable: list[dict[str, object]],
    backfill: PolicyBackfill | None,
) -> tuple[list[tuple[dict[str, object], int | None]], set[str]]:
    """Each event's chunks to replace (``None``: embedded and current) and the ids already holding the new cut."""
    keys = {str(row["id"]): event_chunk_external_id(str(row["id"]), 0) for row in embeddable}
    missing = writer._find_missing_external_ids(list(keys.values()))
    plan = [(row, _chunks_to_replace(row, keys[str(row["id"])] in missing, backfill)) for row in embeddable]
    return plan, _already_current(writer, plan, missing={key for key in keys if keys[key] in missing}, backfill=backfill)


def _already_current(
    writer: EventEmbeddingWriter,
    plan: list[tuple[dict[str, object], int | None]],
    *,
    missing: set[str],
    backfill: PolicyBackfill | None,
) -> set[str]:
    """Event ids a backfill would re-embed although their new-policy vectors already exist (prb_f6964132)."""
    if backfill is None:
        return set()
    probes: dict[str, tuple[str, bool]] = {}
    for row, replaces in plan:
        event_id = str(row["id"])
        if not replaces or event_id in missing:
            continue
        probe = _current_policy_probe(str(row["content_text"]), backfill, replaces)
        if probe is not None:
            probes[event_id] = (event_chunk_external_id(event_id, probe[0]), probe[1])
    if not probes:
        return set()
    absent = writer._find_missing_external_ids([external_id for external_id, _ in probes.values()])
    return {event_id for event_id, (external_id, when_present) in probes.items() if (external_id not in absent) == when_present}


@dataclass(slots=True)
class DrainFire:
    """One drain fire's state: its duty-cycle pacer, the exclusion map read for it, and the events it embedded under the current policy."""

    pacer: DutyCycle
    exclusions: EventEmbeddingExclusions
    fresh: set[str] = field(default_factory=set)
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    started: float = field(default_factory=time.monotonic)

    def record(self, repository: SessionLedgerRepository, tally: dict[str, int]) -> None:
        """Persist this fire's progress after a page; a failed write is an advisory, never a halt."""
        progress: dict[str, object] = {
            "fire_started_at": self.started_at,
            "updated_at": datetime.now(UTC).isoformat(),
            "elapsed_seconds": round(time.monotonic() - self.started, 3),
            "paused_ms": round(self.pacer.paused_seconds * 1000),
            **{key: tally[key] for key in ("pages", "candidates_scanned", "events_embedded", "events_skipped_existing", "events_failed")},
        }
        try:
            repository.set_event_embed_progress(progress)
        except Exception:  # noqa: BLE001 - progress is telemetry; the page itself already completed safely
            logger.warning("event embedding progress record not written; coverage rate will lag", exc_info=True)


def _make_pacer(writer: EventEmbeddingWriter) -> DutyCycle:
    """The fire's pacer; idle is read from the newest in-scope arrival (prb_f6964132)."""
    return DutyCycle(PacingSettings.from_environment(), newest_arrival=lambda: _newest_arrival(writer))


def _newest_arrival(writer: EventEmbeddingWriter) -> object:
    rows = writer._repository.list_event_embedding_candidates(limit=1, order_column="imported_at", ascending=False)
    return rows[0]["imported_at"] if rows else None


def _walk_fire(
    writer: EventEmbeddingWriter,
    page_size: int,
    policy: str,
    checkpoints: tuple[SweepCheckpoint | None, SweepCheckpoint | None],
    tally: dict[str, int],
    exclusions: EventEmbeddingExclusions,
) -> tuple[SweepCheckpoint | None, SweepCheckpoint | None]:
    """One fire's walk: new arrivals past the cursor first, then the active sweep or the incremental pass.

    A corpus re-walk must not hold new conversation content back (prb_f6964132); ``fire.fresh`` keeps an
    arrival embedded by the first pass from being embedded again by the sweep in the same fire. Both passes
    apply the exclusion map the fire read once (prb_9046eec0).
    """
    active, pending = checkpoints
    cursor = writer._repository.get_event_embed_cursor()
    fire = DrainFire(_make_pacer(writer), exclusions)
    try:
        if active is not None and cursor is not None:
            _drain_sweep_pages(writer, page_size, policy, (None, pending), (cursor, ""), None, tally, fire)
        page_after = active.after if active else ((cursor, "") if cursor is not None else None)
        backfill = PolicyBackfill(writer._input_budget(), active.previous) if active and active.previous != policy else None
        return _drain_sweep_pages(writer, page_size, policy, (active, pending), page_after, backfill, tally, fire)
    finally:
        tally["paused_ms"] += round(fire.pacer.paused_seconds * 1000)


def _embed_planned(
    writer: EventEmbeddingWriter,
    row: dict[str, object],
    replaces: int | None,
    current: set[str],
    tally: dict[str, int],
    fire: DrainFire | None,
) -> None:
    """Embed one planned event unless it is embedded and current, or already holds this fire's cut."""
    event_id = str(row["id"])
    if replaces is None:
        tally["events_skipped_existing"] += 1
    elif event_id in current or (fire is not None and event_id in fire.fresh):
        tally["events_skipped_current"] = tally.get("events_skipped_current", 0) + 1
    elif _embed_event_or_skip(writer, writer._generate_embeddings, row, replaces, tally) and fire is not None:
        fire.fresh.add(event_id)
        fire.pacer.pace()


def _drain_sweep_pages(
    writer: EventEmbeddingWriter,
    page_size: int,
    policy: str,
    checkpoints: tuple[SweepCheckpoint | None, SweepCheckpoint | None],
    page_after: tuple[str, str] | None,
    backfill: PolicyBackfill | None,
    tally: dict[str, int],
    fire: DrainFire,
) -> tuple[SweepCheckpoint | None, SweepCheckpoint | None]:
    """Walk safely completed pages; a failed page remains at its prior checkpoint.

    ``checkpoints`` is ``(active, pending)``; an incremental pass has no active sweep.
    """
    active, pending = checkpoints
    if active is not None and active.after is not None:
        writer._repository.set_event_embed_cursor(active.after[0])
    while True:
        rows = writer._repository.list_event_embedding_candidates(
            limit=page_size,
            after=page_after,
            order_column="imported_at",
            ascending=True,
        )
        if not rows:
            break
        tally["candidates_scanned"] += len(rows)
        _log_drain_page("start", tally, page_after, active is not None, pending)
        failures = tally["events_failed"]
        writer._embed_missing_in_page(rows, batch_limit=None, tally=tally, exclusions=fire.exclusions, backfill=backfill, fire=fire)
        after = (str(rows[-1]["imported_at"]), str(rows[-1]["id"]))
        if chunk_policy(writer._input_budget()) != policy:
            raise RuntimeError("event embedding policy changed during sweep; stale generation refused")
        if active is not None:
            active = checkpoint_page(writer._repository, active, after, tally["events_failed"] - failures)
            pending = active
        writer._repository.set_event_embed_cursor(after[0])
        page_after = after
        tally["pages"] += 1
        _log_drain_page("complete", tally, page_after, active is not None, pending)
        fire.record(writer._repository, tally)
        fire.pacer.pace()
    if active is not None:
        pending = finish_sweep(writer._repository, active)
    return active, pending


def _embed_event_or_skip(
    writer: EventEmbeddingWriter,
    embed_texts: Callable[[list[str]], list[list[float]]],
    row: dict[str, object],
    replaces: int,
    tally: dict[str, int],
) -> bool:
    """Skip only a generation/input refusal with a successful generation probe; True when the event landed.

    Exception notes preserve causal stage without changing direct exception
    types. Store/delete/unknown failures propagate and leave the page retryable.
    """
    try:
        outcome = writer.embed_event(dict(row), replaces_chunks=replaces, exclusions=_MAP_APPLIED_BY_PAGE)
    except Exception as exc:
        tally["events_failed"] += 1
        phase = next((note.split("=", 1)[1] for note in getattr(exc, "__notes__", []) if note.startswith("event_embedding_phase=")), "unknown")
        if phase == "store" and _is_duplicate_external_id_error(exc):
            tally["events_failed"] -= 1
            tally["events_skipped_duplicate"] = tally.get("events_skipped_duplicate", 0) + 1
            logger.warning(
                "embed_event: event %s skipped duplicate external_id during store (events_skipped_duplicate=%d); drain continues",
                row["id"],
                tally["events_skipped_duplicate"],
            )
            return False
        try:
            if phase != "generation":
                raise
            embed_texts([_EMBEDDER_PROBE_TEXT])
        except Exception:
            logger.warning(
                "embed_event: deferred phase=%s event=%s; cursor retained; next heartbeat retries",
                phase,
                row["id"],
                exc_info=True,
            )
            raise
        logger.warning(
            "embed_event: event %s failed generation; skipping after successful probe (events_failed=%d); reconciliation retries it",
            row["id"],
            tally["events_failed"],
            exc_info=True,
        )
        return False
    tally["events_embedded"] += 1
    tally["chunks_stored"] += int(outcome["chunks_stored"])
    tally["events_truncated"] += 1 if outcome["truncated"] else 0
    return True


def _is_duplicate_external_id_error(error: BaseException) -> bool:
    """Identify the vector-store duplicate race without hiding other failures."""
    messages: list[str] = []
    current: BaseException | None = error
    while current is not None:
        messages.append(str(current).lower())
        current = current.__cause__
    message = " ".join(messages)
    return "external_id" in message and any(marker in message for marker in ("duplicate", "unique constraint", "uniqueviolation", "already exists"))


def _log_drain_page(
    stage: str,
    tally: dict[str, int],
    cursor: tuple[str, str] | None,
    sweep: bool,
    pending: SweepCheckpoint | None,
) -> None:
    logger.info(
        "event embedding page-%s page=%d cursor=%s embedded=%d failed=%d deferred=%d sweep=%s pending=%s",
        stage,
        tally["pages"] + (stage == "start"),
        cursor,
        tally["events_embedded"],
        tally["events_failed"],
        tally["events_deferred"],
        sweep,
        pending is not None,
    )


def _as_dict(value: object) -> dict[str, Any]:
    """Coerce an unknown-shaped envelope layer into a dict (empty on miss)."""
    if isinstance(value, dict):
        return value
    return {}


__all__ = [
    "EMBEDDABLE_EVENT_ROLES",
    "EVENT_CHUNK_MAX_CHARS",
    "EVENT_CHUNK_OVERLAP_CHARS",
    "EVENT_MAX_CHUNKS",
    "EXCLUDED_MESSAGE_SUBTYPES",
    "EventEmbeddingServicesUnavailableError",
    "EventEmbeddingWriter",
    "PolicyBackfill",
    "chunk_event_content",
    "event_chunk_external_id",
    "is_embeddable_event",
    "policy_backfill_chunks",
]
