#!/usr/bin/env python3
"""A seeded title that does not fit the embedding limit is not used as a summary.

No database, no model, no network: a real ``SummaryWriter`` over an embedding
fake that REFUSES an input over its token budget (the provider's own error
shape), a repository fake that models the done-exclusion the real pending read
enforces, and an inference fake.

The behaviour under test:

  * ``SummaryWriter.fits_embedding(text)`` answers from the provider's token
    budget, or from the fixed event window when the provider declares none.
  * Branch 0 of the drain (a session's seeded title) uses the seed only when it
    fits. A seed that does not fit logs one INFO line and falls through to the
    extracted and inferred branches, which describe the session. A fitting seed
    behaves exactly as before.
  * A drain examines at most ``_AUTO_SUMMARIZE_MAX_SESSIONS_PER_DRAIN`` sessions
    and ends cleanly; the next fire takes the next ones.

Run:

    .venv/bin/python3 ananta/tests/llm/session_ledger/summary_seed_fit_smoke.py
"""

from __future__ import annotations

import logging
import math
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))

from ananta.interfaces.embedding_service_interface import TokenBudget  # noqa: E402
from ananta.llm.session_ledger.summarization import (  # noqa: E402
    SummaryServicesUnavailableError,
    SummaryWriter,
)
from ananta.services.session_ledger_service import summarize as svc_mod  # noqa: E402
from ananta.services.session_ledger_service.service import (  # noqa: E402
    SessionLedgerService,
)
from ananta.services.session_ledger_service.summarize import (  # noqa: E402
    _AUTO_SUMMARIZE_CLIENT_ID_CUSTOM_TITLE,
    _AUTO_SUMMARIZE_TRIVIAL_SENTINEL,
)

_passed = 0
_failed: list[str] = []

_MAX_TOKENS = 2048
_CHARS_PER_TOKEN = 3.3
_FIXED_WINDOW_CHARS = 8192
_OVERSIZE_CHARS = 11_508
_SUMMARIZE_LOGGER = "ananta.services.session_ledger_service.summarize"


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def _count(text: str) -> int:
    return math.ceil(len(text) / _CHARS_PER_TOKEN)


_BUDGET = TokenBudget(max_input_tokens=_MAX_TOKENS, count=_count)


def _oversize_seed() -> str:
    unit = "This is the first turn of a start message that carries a long brief. "
    return (unit * (_OVERSIZE_CHARS // len(unit) + 1))[:_OVERSIZE_CHARS]


# ─── Fakes ─────────────────────────────────────────────────────────────────────


class _Embeddings:
    """Refuses any input over the token limit, as the provider does (never truncates)."""

    def __init__(self, budget: TokenBudget | None) -> None:
        self._budget = budget
        self.calls: list[list[str]] = []

    def input_token_budget(self) -> TokenBudget | None:
        return self._budget

    def generate_embeddings(
        self,
        inputs: list[str],
        model: str | None = None,
        input_type: str = "text",
    ) -> dict[str, Any]:
        del model, input_type
        self.calls.append(list(inputs))
        refused = [text for text in inputs if _count(text) > _MAX_TOKENS]
        if refused:
            return {
                "action_status": "error",
                "error": {
                    "code": "coreai_embeddings.input_too_long",
                    "message": f"Input has {_count(refused[0])} tokens including special tokens; maximum is {_MAX_TOKENS}",
                },
            }
        return {
            "action_status": "completed",
            "data": {"result": {"embeddings": [[float(len(text)), 1.0, 0.0] for text in inputs]}},
        }


class _Vectors:
    def store_vectors(self, *, namespace: str, vectors: list[dict[str, Any]]) -> dict[str, Any]:
        del namespace, vectors
        return {"action_status": "completed", "data": {"result": {"inserted_ids": ["v"]}}}


class _Repo:
    """Repository fake: the pending read excludes a session once it has a summary row or the trivial mark."""

    def __init__(
        self,
        sessions: list[dict[str, Any]],
        *,
        timelines: dict[str, list[dict[str, object]]] | None = None,
        away: dict[str, str] | None = None,
    ) -> None:
        self._sessions = [dict(s) for s in sessions]
        self._timelines = dict(timelines or {})
        self._away = dict(away or {})
        self.done: set[str] = set()
        self.parked: set[str] = set()
        self.rows: dict[str, dict[str, Any]] = {}
        self.marked: dict[str, str] = {}

    def list_pending_summary_sessions(self, *, cutoff: datetime, limit: int) -> list[dict[str, object]]:
        del cutoff
        return [dict(s) for s in self._sessions if str(s["id"]) not in self.done | self.parked][:limit]

    def reset_errored_summary_states(self) -> int:
        return 0

    def park_session_summary_error(self, session_id: str) -> int:
        self.parked.add(session_id)
        return 1

    def get_session_timeline(self, *, session_id: str, after_sequence: int, limit: int) -> list[dict[str, object]]:
        del after_sequence, limit
        if session_id in self._timelines:
            return [dict(e) for e in self._timelines[session_id]]
        return _timeline(session_id)

    def find_latest_away_summary_for_session(self, session_id: str) -> str | None:
        return self._away.get(session_id)

    def mark_session_summary_text(self, *, session_id: str, summary_text: str, summary_state: str | None = None) -> None:
        del summary_state
        self.marked[session_id] = summary_text
        self.done.add(session_id)

    def persist_summary(
        self,
        *,
        session_id: str,
        chunk_index: int,
        summary_text: str,
        embedding_vector_id: str,
        generated_by_client_id: str,
        generated_at: datetime,
    ) -> str:
        del embedding_vector_id, generated_at
        self.rows[session_id] = {
            "chunk_index": chunk_index,
            "summary_text": summary_text,
            "generated_by_client_id": generated_by_client_id,
        }
        self.done.add(session_id)
        return f"sum-{session_id}"


class _Inference:
    def generate_completion(self, request: Any) -> dict[str, Any]:
        messages = list(getattr(request, "messages", []) or [])
        last = messages[-1]["content"] if messages else ""
        return {
            "action_status": "completed",
            "data": {"result": {"completion": f"Described from the transcript: {last[-40:]}"}},
        }


def _timeline(session_id: str) -> list[dict[str, object]]:
    return [
        {"event_type": "message", "role": "user", "content_text": f"question {session_id}"},
        {"event_type": "message", "role": "assistant", "content_text": f"answer {session_id}"},
        {"event_type": "message", "role": "user", "content_text": f"follow-up {session_id}"},
        {"event_type": "message", "role": "assistant", "content_text": f"done {session_id}"},
    ]


def _seed_row(session_id: str, summary_text: str | None = None) -> dict[str, Any]:
    return {"id": session_id, "source_id": "src-1", "summary_text": summary_text}


def _writer(repo: _Repo, budget: TokenBudget | None) -> tuple[SummaryWriter, _Embeddings]:
    embeddings = _Embeddings(budget)
    writer = SummaryWriter(
        repository=repo,  # type: ignore[arg-type]
        embedding_service=embeddings,  # type: ignore[arg-type]
        vector_service=_Vectors(),  # type: ignore[arg-type]
    )
    return writer, embeddings


def _service(repo: _Repo, writer: SummaryWriter) -> SessionLedgerService:
    """A service stand-in that bypasses the heavy constructor."""
    instance = SessionLedgerService.__new__(SessionLedgerService)
    fields: Any = instance
    fields._repository = repo
    fields._summary_writer = writer
    fields._inference_service = _Inference()
    fields._summary_executor = None
    return instance


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def messages(self, level: int | None = None) -> list[str]:
        return [r.getMessage() for r in self.records if level is None or r.levelno == level]


@contextmanager
def _captured() -> Generator[_Lines]:
    log = logging.getLogger(_SUMMARIZE_LOGGER)
    handler = _Lines()
    prior = (log.level, log.propagate)
    log.setLevel(logging.INFO)
    log.propagate = False
    log.addHandler(handler)
    try:
        yield handler
    finally:
        log.removeHandler(handler)
        log.setLevel(prior[0])
        log.propagate = prior[1]


def _never_embedded(embeddings: _Embeddings, seed: str) -> bool:
    return all(seed not in batch for batch in embeddings.calls)


# ─── Cases ─────────────────────────────────────────────────────────────────────


def t1_fits_embedding() -> None:
    print("T1 fits_embedding")
    writer, _ = _writer(_Repo([]), _BUDGET)
    _check(writer.fits_embedding("x" * 400) is True, "a 400-character text fits the 2048-token budget")
    _check(writer.fits_embedding("x" * 11_500) is False, "an 11,500-character text does not fit")
    writer_fixed, _ = _writer(_Repo([]), None)
    _check(
        writer_fixed.fits_embedding("x" * _FIXED_WINDOW_CHARS) is True,
        "no budget declared: 8,192 characters fit the fixed window",
    )
    _check(
        writer_fixed.fits_embedding("x" * (_FIXED_WINDOW_CHARS + 1)) is False,
        "no budget declared: 8,193 characters do not fit",
    )
    unbound = SummaryWriter(repository=_Repo([]), embedding_service=None, vector_service=None)  # type: ignore[arg-type]
    try:
        unbound.fits_embedding("x")
        raised = False
    except SummaryServicesUnavailableError:
        raised = True
    _check(raised, "an unbound embedding service fails loudly, like the other writer calls")


def t2_oversize_seed_falls_through() -> None:
    print("T2 an oversize seed is not embedded; the session is described from its transcript")
    seed = _oversize_seed()
    repo = _Repo([_seed_row("les-big", seed)])
    writer, embeddings = _writer(repo, _BUDGET)
    service = _service(repo, writer)
    with _captured() as lines:
        outcome = service._summarize_one_session("les-big", existing_summary_text=seed, source_kind="codex_state")
    _check(outcome == "inferred", f"the outcome is 'inferred' (got {outcome!r})")
    _check(_never_embedded(embeddings, seed), "the embedding service never received the seed")
    notes = [m for m in lines.messages(logging.INFO) if "les-big" in m and "does not fit" in m]
    _check(
        len(notes) == 1 and str(_OVERSIZE_CHARS) in notes[0] and "summarizing from the transcript" in notes[0],
        f"one INFO line names the session and the seed length (got {notes})",
    )
    row = repo.rows.get("les-big", {})
    _check(
        row.get("summary_text", "").startswith("Described from the transcript") and row.get("summary_text") != seed,
        "the summary row holds the inferred text, not the seed",
    )

    repo_away = _Repo([_seed_row("les-away", seed)], away={"les-away": "Recap of what happened."})
    writer_away, embeddings_away = _writer(repo_away, _BUDGET)
    outcome_away = _service(repo_away, writer_away)._summarize_one_session(
        "les-away",
        existing_summary_text=seed,
    )
    _check(outcome_away == "extracted", f"with an away summary the outcome is 'extracted' (got {outcome_away!r})")
    _check(
        repo_away.rows.get("les-away", {}).get("summary_text") == "Recap of what happened." and _never_embedded(embeddings_away, seed),
        "the away summary is the row; the seed is never embedded",
    )


def t3_fitting_seed_unchanged() -> None:
    print("T3 a fitting seed behaves as before")
    seed = "Fix the loader cache eviction"
    repo = _Repo([_seed_row("les-short", seed)])
    writer, embeddings = _writer(repo, _BUDGET)
    service = _service(repo, writer)
    _check(writer.fits_embedding(seed) is True, "the short seed fits")
    with _captured() as lines:
        outcome = service._summarize_one_session("les-short", existing_summary_text=seed)
    _check(outcome == "seeded", f"the outcome is 'seeded' (got {outcome!r})")
    _check(embeddings.calls == [[seed]], f"the seed is embedded exactly once, whole (got {embeddings.calls})")
    row = repo.rows.get("les-short", {})
    _check(
        row.get("summary_text") == seed and row.get("generated_by_client_id") == _AUTO_SUMMARIZE_CLIENT_ID_CUSTOM_TITLE,
        "the row holds the seed under the custom-title discriminator",
    )
    _check(not [m for m in lines.messages() if "does not fit" in m], "no fit line is logged for a fitting seed")


def t4_drain_with_oversize_seeds() -> None:
    print("T4 a drain over oversize seeds summarizes every session and does not stall")
    seed = _oversize_seed()
    sessions = [_seed_row(f"les-{i:02d}", seed if i < 40 else None) for i in range(45)]
    repo = _Repo(sessions)
    writer, embeddings = _writer(repo, _BUDGET)
    service = _service(repo, writer)
    with _captured() as lines:
        result = service._drain_all_quiescent(quiescence_minutes=10, batch_size=50)
    _check(result["sessions_examined"] == 45, f"all 45 examined (got {result})")
    _check(result["sessions_errored"] == 0, f"errored is 0 (got {result['sessions_errored']})")
    _check(result["sessions_inferred"] == 45, f"all 45 inferred from their transcripts (got {result})")
    _check(len(repo.rows) == 45, f"every session has a summary row (got {len(repo.rows)})")
    _check(
        all(row["summary_text"] != seed for row in repo.rows.values()) and _never_embedded(embeddings, seed),
        "no row holds a seed and no seed reached the embedding service",
    )
    _check(
        not [m for m in lines.messages() if "STALLED" in m],
        "the drain logs no STALLED line",
    )
    skipped = [m for m in lines.messages(logging.INFO) if "does not fit" in m]
    _check(len(skipped) == 40, f"one INFO line per skipped seed (got {len(skipped)})")


def t5_oversize_seed_and_empty_timeline() -> None:
    print("T5 an oversize seed over an empty timeline is marked trivial and not picked again")
    seed = _oversize_seed()
    repo = _Repo([_seed_row("les-empty", seed)], timelines={"les-empty": []})
    writer, embeddings = _writer(repo, _BUDGET)
    service = _service(repo, writer)
    outcome = service._summarize_one_session("les-empty", existing_summary_text=seed)
    _check(outcome == "marked_trivial", f"the outcome is 'marked_trivial' (got {outcome!r})")
    _check(
        repo.marked.get("les-empty") == _AUTO_SUMMARIZE_TRIVIAL_SENTINEL and not repo.rows,
        "the sentinel is written and no summary row exists",
    )
    _check(embeddings.calls == [], "nothing was embedded")
    result = service._drain_all_quiescent(quiescence_minutes=10, batch_size=50)
    _check(result["sessions_examined"] == 0, f"the next drain does not pick it again (got {result})")


def t6_per_drain_cap() -> None:
    print("T6 a drain examines at most the per-drain cap and the next fire takes the rest")
    cap = getattr(svc_mod, "_AUTO_SUMMARIZE_MAX_SESSIONS_PER_DRAIN", None)
    _check(cap == 50, f"the cap constant is 50 (got {cap!r})")

    repo = _Repo([_seed_row(f"les-{i:03d}") for i in range(130)])
    writer, _ = _writer(repo, _BUDGET)
    service = _service(repo, writer)
    examined: list[int] = []
    cap_lines: list[int] = []
    for _ in range(3):
        with _captured() as lines:
            result = service._drain_all_quiescent(quiescence_minutes=10, batch_size=50)
        examined.append(result["sessions_examined"])
        cap_lines.append(len([m for m in lines.messages(logging.INFO) if "drain cap reached" in m]))
    _check(examined == [50, 50, 30], f"the drains examine 50, 50, then the last 30 (got {examined})")
    _check(cap_lines == [1, 1, 0], f"one cap line per capped drain, none when all fit (got {cap_lines})")
    _check(len(repo.rows) == 130, f"all 130 sessions end with a summary row (got {len(repo.rows)})")

    repo_exact = _Repo([_seed_row(f"les-{i:03d}") for i in range(50)])
    writer_exact, _ = _writer(repo_exact, _BUDGET)
    with _captured() as lines:
        result_exact = _service(repo_exact, writer_exact)._drain_all_quiescent(quiescence_minutes=10, batch_size=50)
    _check(
        result_exact["sessions_examined"] == 50 and not [m for m in lines.messages() if "drain cap reached" in m],
        "exactly 50 eligible: all examined and no cap line, since nothing waits",
    )


def _run(label: str, case: Callable[[], None]) -> None:
    try:
        case()
    except Exception as exc:  # noqa: BLE001 - a failing case is reported, the rest still run
        _failed.append(f"{label} raised {type(exc).__name__}: {exc}")
        print(f"  FAIL  {label} raised {type(exc).__name__}: {exc}")


def main() -> int:
    print("=== summary_seed_fit_smoke ===")
    _run("T1", t1_fits_embedding)
    _run("T2", t2_oversize_seed_falls_through)
    _run("T3", t3_fitting_seed_unchanged)
    _run("T4", t4_drain_with_oversize_seeds)
    _run("T5", t5_oversize_seed_and_empty_timeline)
    _run("T6", t6_per_drain_cap)
    print(f"\n{_passed} passed, {len(_failed)} failed")
    for label in _failed:
        print(f"  FAILED: {label}")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
