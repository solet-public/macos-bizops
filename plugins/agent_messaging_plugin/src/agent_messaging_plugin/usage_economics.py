"""Observable usage counts shared by usage readings and pricing."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class UsageVector:
    """Projected observable usage for one candidate action and work horizon."""

    input_tokens: int | None
    cached_input_tokens: int | None
    cache_write_input_tokens: int | None
    output_tokens: int | None
    reasoning_output_tokens: int | None
    tool_calls: int | None


__all__ = [
    "UsageVector",
]
