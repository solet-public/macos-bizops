#!/usr/bin/env python3
"""Unit smoke for model ceilings and transcript cache classification.

Run:
    .venv/bin/python3 \
        plugins/agent_messaging_plugin/tests/rotation_thresholds_smoke.py
"""

from __future__ import annotations

import sys
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))

from agent_messaging_plugin import rotation_thresholds as rt  # noqa: E402

_passed = 0
_failed: list[str] = []


def _check(condition: object, label: str) -> None:
    global _passed
    if condition:
        _passed += 1
        print(f"  PASS  {label}")
    else:
        _failed.append(label)
        print(f"  FAIL  {label}")


def test_table_carries_exactly_the_seat_confirmed_keys() -> None:
    _check(
        set(rt.MODEL_CONTEXT_CEILINGS.keys())
        == {
            "claude-fable-5",
            "claude-sonnet-5",
            "claude-opus-5",
            "claude-haiku-4-5",
            "claude-haiku-4-5-20251001",
        },
        "MODEL_CONTEXT_CEILINGS carries exactly the seat-confirmed alias set, no silent additions or removals",
    )


def test_real_aliases_resolve_to_their_measured_ceilings() -> None:
    """Distinct from the fixture-injection test below (which proves the
    MECHANISM works) -- this proves the PRODUCTION DATA itself is correct,
    a direct assertion against the real table, not a stubbed value."""
    _check(
        rt.resolve_ceiling("claude-sonnet-5") == 1_000_000,
        "claude-sonnet-5 resolves to its measured 1M ceiling, not the fallback",
    )
    _check(
        rt.resolve_ceiling("claude-fable-5") == 1_000_000,
        "claude-fable-5 resolves to its measured 1M ceiling",
    )
    _check(
        rt.resolve_ceiling("claude-opus-5") == 1_000_000,
        "claude-opus-5 resolves to its measured 1M ceiling",
    )
    _check(
        rt.resolve_ceiling("claude-haiku-4-5") == 200_000,
        "claude-haiku-4-5 resolves to its measured 200K ceiling",
    )
    _check(
        rt.resolve_ceiling("claude-haiku-4-5-20251001") == 200_000,
        "the dated full-ID form also resolves to 200K, defensively",
    )


def test_plausible_future_model_still_falls_back_conservative() -> None:
    """RED-FIRST regression against silent scope-creep exemptions: a
    plausible-looking future model name (not an obviously-fake fixture
    string) must still fall back to the conservative ceiling -- kills a
    mutation that special-cases "looks like a claude model" instead of
    exact-key lookup."""
    _check(
        rt.resolve_ceiling("claude-opus-6") == rt.DEFAULT_CONSERVATIVE_CEILING,
        "a plausible-but-not-yet-added future model name still falls back to the conservative ceiling, never silently exempted",
    )


def test_unknown_model_resolves_to_conservative_fallback() -> None:
    _check(
        rt.resolve_ceiling("some-model-nobody-populated-yet") == rt.DEFAULT_CONSERVATIVE_CEILING,
        "unknown model resolves to DEFAULT_CONSERVATIVE_CEILING, never a guess or KeyError",
    )


def test_fable_51_is_recognized_but_its_window_is_unverified() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", rt.UnverifiedModelWindowWarning)
        ceiling = rt.resolve_ceiling("claude-fable-5-1")
    _check(
        ceiling == rt.DEFAULT_CONSERVATIVE_CEILING,
        "unverified Fable 5.1 ceiling uses conservative value, not Fable 5 data",
    )
    _check(
        rt.resolve_ceiling_with_provenance("claude-fable-5-1") == (rt.DEFAULT_CONSERVATIVE_CEILING, "unverified-model-window"),
        "ceiling resolver returns an explicit unverified provenance marker",
    )
    _check(
        rt.resolve_ceiling_with_provenance("some-future-model") == (rt.DEFAULT_CONSERVATIVE_CEILING, "unknown-model-conservative-fallback"),
        "unknown models retain a distinct conservative-fallback provenance",
    )
    _check(
        len(caught) == 1 and isinstance(caught[0].message, rt.UnverifiedModelWindowWarning),
        "unverified Fable 5.1 ceiling emits its named warning",
    )


def test_known_model_resolves_to_its_own_ceiling_not_the_fallback() -> None:
    original = dict(rt.MODEL_CONTEXT_CEILINGS)
    try:
        rt.MODEL_CONTEXT_CEILINGS["test-model-x"] = 250_000
        _check(
            rt.resolve_ceiling("test-model-x") == 250_000,
            "a populated model resolves to its own ceiling, not DEFAULT_CONSERVATIVE_CEILING",
        )
    finally:
        rt.MODEL_CONTEXT_CEILINGS.clear()
        rt.MODEL_CONTEXT_CEILINGS.update(original)


def test_the_seat_idle_watcher_surface_is_gone() -> None:
    """r74 W2 a09: the seat idle watcher polled a seat's pane and inbox on an
    interval and typed a fixed wake turn into it. It, its tunables and its
    driver text are deleted; nothing may bring the tunables or the text back.
    Absence is asserted against the production module and the production
    driver-text catalog, not a fixture."""
    from agent_messaging_plugin.driver_texts import render_driver_text

    for name in (
        "IDLE_POKE_THRESHOLD_SECONDS",
        "IDLE_ROTATE_THRESHOLD_SECONDS",
        "WATCH_POLL_INTERVAL_SECONDS",
        "POKE_COOLDOWN_SECONDS",
    ):
        _check(
            not hasattr(rt, name) and name not in rt.__all__,
            f"rotation_thresholds neither defines nor exports {name}",
        )
    try:
        render_driver_text("seat.poke")
    except RuntimeError as exc:
        _check(
            "cannot be loaded" in str(exc),
            "the driver text catalog has no text_key seat.poke (loader refuses it)",
        )
    else:
        _check(False, "the driver text catalog has no text_key seat.poke (loader refused nothing)")


def _call(offset_s: float, *, cold: bool, base: datetime) -> rt.AssistantCall:
    return rt.AssistantCall(
        at=base + timedelta(seconds=offset_s),
        cache_read_tokens=0 if cold else 150_000,
    )


def test_post_clear_rewrite_is_not_evidence_of_a_cold_cache() -> None:
    """The dangerous one. A clear rewrites the prefix, so the first call after
    it is cold BY CONSTRUCTION. Counting it makes every rotation immediately
    recommend another rotation."""
    base = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)
    st = rt.classify_cache_state([_call(1, cold=True, base=base)], base + timedelta(seconds=2), cleared_at=base)
    _check(not st.cold, "the post-clear rewrite alone is NOT a cold cache")
    st = rt.classify_cache_state([_call(1, cold=True, base=base), _call(2, cold=False, base=base)], base + timedelta(seconds=3), cleared_at=base)
    _check(not st.cold, "post-clear rewrite then a warm call -> warm")


def test_isolated_cold_call_is_the_resolved_idle_case() -> None:
    base = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)
    st = rt.classify_cache_state([_call(0, cold=False, base=base), _call(7200, cold=True, base=base)], base + timedelta(seconds=7210), cleared_at=None)
    _check(not st.cold and not st.overage_signature, "ONE cold call after a long gap = idle case resolved")


def test_repeated_cold_calls_across_short_gaps_are_the_overage_signature() -> None:
    base = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)
    st = rt.classify_cache_state([_call(0, cold=False, base=base), _call(60, cold=True, base=base), _call(120, cold=True, base=base)], base + timedelta(seconds=130), cleared_at=None)
    _check(st.cold and st.overage_signature, "TWO cold calls across sub-TTL gaps = overage signature")


def test_ttl_lapse_is_caught_even_when_the_last_call_read_cache() -> None:
    """The robustness half. cache_read==0 is structurally blind to a PARTIAL
    cache read after the TTL lapsed; the age comparison is not."""
    base = datetime(2026, 8, 16, 12, 0, tzinfo=UTC)
    st = rt.classify_cache_state([_call(0, cold=False, base=base)], base + timedelta(seconds=4000), cleared_at=None)
    _check(st.cold and not st.overage_signature, "past the TTL -> cold, even though that call read cache fine")


def test_transcript_parser_refuses_a_naive_timestamp() -> None:
    """Transcript stamps are AWARE (...Z); the peer registry's are NAIVE UTC.
    One helper for both is the 25,200-second failure, so this parser refuses
    rather than assuming."""
    try:
        rt.parse_transcript_timestamp("2026-08-16T19:12:13.529245")  # the REGISTRY shape
        _check(False, "a naive timestamp is REFUSED, never assumed to be UTC")
    except rt.TimestampAwarenessError:
        _check(True, "a naive timestamp is REFUSED, never assumed to be UTC")
    _check(rt.parse_transcript_timestamp("2026-08-16T20:04:13.422Z").tzinfo is not None, "an aware Z timestamp parses")


def main() -> int:
    print("=== rotation_thresholds smoke ===")
    test_table_carries_exactly_the_seat_confirmed_keys()
    test_real_aliases_resolve_to_their_measured_ceilings()
    test_plausible_future_model_still_falls_back_conservative()
    test_unknown_model_resolves_to_conservative_fallback()
    test_fable_51_is_recognized_but_its_window_is_unverified()
    test_known_model_resolves_to_its_own_ceiling_not_the_fallback()
    test_the_seat_idle_watcher_surface_is_gone()
    test_post_clear_rewrite_is_not_evidence_of_a_cold_cache()
    test_isolated_cold_call_is_the_resolved_idle_case()
    test_repeated_cold_calls_across_short_gaps_are_the_overage_signature()
    test_ttl_lapse_is_caught_even_when_the_last_call_read_cache()
    test_transcript_parser_refuses_a_naive_timestamp()
    print(f"\n{_passed} passed, {len(_failed)} failed")
    if _failed:
        for label in _failed:
            print(f"  FAILED: {label}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
