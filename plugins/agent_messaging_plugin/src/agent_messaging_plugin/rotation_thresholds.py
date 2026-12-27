"""Declared context-window ceilings and transcript cache classification.

The ceiling table and conservative fallback came from the closing code slice in
`workbench/2026-08-07_rotation_systematization_findings_rotation-impl.md`.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass
from datetime import datetime


# Model identifier -> total context-window token ceiling. Populated 2026-08-07
# (seat-supplied, ruling 3 review). Citable sources:
#   1. Anthropic model catalog: platform.claude.com/docs/en/about-claude/models/overview.md
#   2. claude-api reference skill's catalog, cached 2026-06-24
#   3. Runtime-confirmable via the Models API's `max_input_tokens` field
# Key format: the transcript `message.model` field carries the BARE ALIAS (not a
# dated full-ID) on this fleet today -- seat-measured directly against 4 recent
# transcripts (2 seat-class sessions on claude-fable-5, 2 worker-class sessions on
# claude-sonnet-5), all exact on the alias with no dated suffix. A dated full-ID
# form is included defensively for claude-haiku-4-5, whose alias can also resolve
# that way. These are the verified ceiling entries. A known model with an
# unverified window is represented separately in NOTICE_MODEL_WINDOWS and uses
# DEFAULT_CONSERVATIVE_CEILING with an explicit provenance marker and warning.
# Unknown models also fall through to that conservative floor -- never a guess.
# Corroborating field evidence: the 2026-08-04 operator-flagged "774k ≈ 77% context"
# catch is arithmetically consistent with a 1,000,000-token window -- the live
# fleet was already operating against these exact ceilings before this table
# existed to name them.
@dataclass(frozen=True)
class NoticeModelWindow:
    """One declared window state, with its source kept beside the value."""

    window_tokens: int | None
    provenance: str


# These rows are static fallbacks or explicit unverified markers; they deliberately
# contain no Codex entry because its catalog maximum and effective runtime
# window are different quantities. The key reserves the second slot for a
# future effort-specific override.
NOTICE_MODEL_WINDOWS: dict[tuple[str, str | None], NoticeModelWindow] = {
    ("claude-fable-5", None): NoticeModelWindow(
        1_000_000,
        "Anthropic model catalog; tracked 2026-08-07",
    ),
    ("claude-fable-5-1", None): NoticeModelWindow(
        None,
        "unverified-model-window",
    ),
    ("claude-sonnet-5", None): NoticeModelWindow(
        1_000_000,
        "Anthropic model catalog; tracked 2026-08-07",
    ),
    ("claude-opus-5", None): NoticeModelWindow(
        1_000_000,
        "Anthropic model catalog; tracked 2026-08-07",
    ),
    ("claude-haiku-4-5", None): NoticeModelWindow(
        200_000,
        "Anthropic model catalog; tracked 2026-08-07",
    ),
    ("claude-haiku-4-5-20251001", None): NoticeModelWindow(
        200_000,
        "Anthropic model catalog; tracked 2026-08-07",
    ),
}

# Known catalog IDs whose context window is not verified remain in the notice
# table with a None value and an explicit source marker. They are excluded from
# the integer ceiling map but remain distinguishable from unknown models.
UNVERIFIED_MODEL_IDS: frozenset[str] = frozenset(model for (model, effort), entry in NOTICE_MODEL_WINDOWS.items() if effort is None and entry.window_tokens is None)


class UnverifiedModelWindowWarning(UserWarning):
    """A recognized model has no verified context-window ceiling."""


# Legacy capacity callers retain this public map, derived from the declarative
# notice table so a static window is never defined twice.
MODEL_CONTEXT_CEILINGS: dict[str, int] = {model: entry.window_tokens for (model, effort), entry in NOTICE_MODEL_WINDOWS.items() if effort is None and entry.window_tokens is not None}

# Conservative fallback for any model NOT present in MODEL_CONTEXT_CEILINGS
# above (e.g. a future release not yet added).
DEFAULT_CONSERVATIVE_CEILING: int = 100_000

# Prompt-cache lifetimes. The policy's words are "idle" and "in usage overage";
# the code measures CACHE EXPIRY, because overage MANIFESTS as cache expiry and
# the account state itself is not observable to this platform (searched
# 2026-08-16: no signal found -- which is not the same claim as none existing).
CACHE_TTL_SECONDS: int = 3_600  # nominal 1-hour prompt-cache TTL
OVERAGE_TTL_SECONDS: int = 300  # TTL collapses to ~5 min while in overage
OVERAGE_MIN_COLD_CALLS: int = 2  # "repeated", never a single cold call


def resolve_ceiling(model: str) -> int:
    """The declared ceiling for ``model``, or the conservative fallback when
    ``model`` has no entry in :data:`MODEL_CONTEXT_CEILINGS` -- e.g. a future
    model release not yet added here. Recognized models with unverified windows
    use the conservative value and emit :class:`UnverifiedModelWindowWarning`.
    """
    ceiling, provenance = resolve_ceiling_with_provenance(model)
    if provenance == "unverified-model-window":
        warnings.warn(
            f"context window for recognized model {model!r} is unverified; using conservative ceiling {ceiling}",
            UnverifiedModelWindowWarning,
            stacklevel=2,
        )
    return ceiling


def resolve_ceiling_with_provenance(model: str) -> tuple[int, str]:
    """Return a conservative ceiling and the model-window provenance state.

    The explicit state lets callers preserve the distinction between a known
    but unverified model and an unknown model without assigning either a
    guessed window.
    """
    ceiling = MODEL_CONTEXT_CEILINGS.get(model)
    if ceiling is not None:
        return ceiling, "declared-static-window"
    if model in UNVERIFIED_MODEL_IDS:
        return DEFAULT_CONSERVATIVE_CEILING, "unverified-model-window"
    return DEFAULT_CONSERVATIVE_CEILING, "unknown-model-conservative-fallback"


__all__ = [
    "DEFAULT_CONSERVATIVE_CEILING",
    "UNVERIFIED_MODEL_IDS",
    "UnverifiedModelWindowWarning",
    "MODEL_CONTEXT_CEILINGS",
    "resolve_ceiling",
    "resolve_ceiling_with_provenance",
]


class TimestampAwarenessError(ValueError):
    """A transcript timestamp arrived naive. Refuse rather than assume UTC.

    The peer registry's ``updated_at`` IS naive-UTC and the rotation hook
    deliberately attaches UTC to it. Doing the same here would be a coincidence
    of behaviour rather than a shared rule, and the next person to reuse one
    helper for the other pays the whole UTC offset -- 25,200s on a PDT host,
    two orders of magnitude larger than any bound either side compares against.
    So each parser states its own contract and refuses input that does not meet
    it.
    """


def parse_transcript_timestamp(raw: str) -> datetime:
    """Parse a transcript timestamp, which is tz-AWARE (``...Z``)."""
    stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise TimestampAwarenessError(f"transcript timestamp is naive: {raw!r}")
    return stamp


@dataclass(frozen=True)
class AssistantCall:
    """One assistant usage block, reduced to what the cache decision needs."""

    at: datetime
    cache_read_tokens: int

    @property
    def was_cold(self) -> bool:
        """True when this call read NOTHING from cache -- it paid full price."""
        return self.cache_read_tokens == 0


@dataclass(frozen=True)
class CacheState:
    cold: bool
    overage_signature: bool
    reason: str


def _scored_calls(
    calls: list[AssistantCall],
    cleared_at: datetime | None,
) -> list[AssistantCall]:
    """Calls that count as evidence of cache behaviour.

    THE FIRST CALL AFTER A CLEAR IS COLD BY CONSTRUCTION -- the clear rewrites
    the prefix -- so counting it would make every rotation immediately
    recommend another rotation. This exclusion is coupled to the counting in
    :func:`classify_cache_state`: drop it and the excluded rewrite becomes the
    second cold call that trips the overage threshold. Proven by mutation, so
    it lives in its own function with its own assertion rather than inline.
    """
    scored = [c for c in calls if cleared_at is None or c.at > cleared_at]
    if cleared_at is not None and scored:
        return scored[1:]
    return scored


def _short_gap_cold_count(scored: list[AssistantCall]) -> int:
    """Cold calls that follow their predecessor by LESS than a full TTL.

    A cold call after a long gap is ordinary expiry. A cold call soon after
    another call means the cache did not survive its nominal window, which is
    what usage overage looks like from outside -- the account state is not
    observable to this platform, but its consequence is.
    """
    return sum(1 for older, newer in zip(scored, scored[1:], strict=False) if newer.was_cold and (newer.at - older.at).total_seconds() <= CACHE_TTL_SECONDS)


def classify_cache_state(
    calls: list[AssistantCall],
    now: datetime,
    *,
    cleared_at: datetime | None,
) -> CacheState:
    """Prompt-cache state, from the transcript's own usage blocks.

    An ISOLATED cold call after a long gap is the idle case, already resolved:
    the rewrite happened and the cache is warm again. REPEATED cold calls
    across short gaps are the overage signature.
    """
    scored = _scored_calls(calls, cleared_at)
    if not scored:
        return CacheState(False, False, "no scoreable assistant calls -- nothing measured")
    idle_seconds = (now - scored[-1].at).total_seconds()
    if idle_seconds > CACHE_TTL_SECONDS:
        return CacheState(
            True,
            False,
            f"last call {idle_seconds:.0f}s ago, past the {CACHE_TTL_SECONDS}s TTL",
        )
    short_gap_colds = _short_gap_cold_count(scored)
    if short_gap_colds >= OVERAGE_MIN_COLD_CALLS:
        return CacheState(
            True,
            True,
            f"{short_gap_colds} cold calls across sub-TTL gaps -- the cache is not surviving its nominal window (the overage signature)",
        )
    if scored[-1].was_cold:
        return CacheState(False, False, "one cold call, cache re-warmed since -- warm bands apply")
    return CacheState(False, False, "cache is warm")
