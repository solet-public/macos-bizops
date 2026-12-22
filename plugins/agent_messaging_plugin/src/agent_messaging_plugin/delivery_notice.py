"""Recognize the shared delivery notice in an empty Claude pane composer."""

from __future__ import annotations

from collections.abc import Sequence

from ananta.llm.session_ledger.delivery_notice_shape import (
    NOTICE_PREFIX as NOTICE_PREFIX,
)
from ananta.llm.session_ledger.delivery_notice_shape import (
    NOTICE_SUFFIX as NOTICE_SUFFIX,
)
from ananta.llm.session_ledger.delivery_notice_shape import (
    delivery_notice as delivery_notice,
)
from ananta.llm.session_ledger.delivery_notice_shape import (
    is_own_notice as is_own_notice,
)
from ananta.llm.session_ledger.delivery_notice_shape import (
    sanitize_notice_label as sanitize_notice_label,
)

from .composer_faint import _SGR_RE

_RUNNING_TURN_MARKER = "esc to interrupt"
"""The status text of a turn in progress. Provenance: unmeasured here for a Claude pane (the repo's fixtures
show it only in Codex panes); a pane that shows it is never read as an idle composer."""

_BOTTOM_RULE = "─" * 3
"""A row starting with this is the rule under the composer. Measured: workbench/2026-08-06_leg_d_wake_proof_
evidence/pane_capture_final.txt rows 46-50 (rule, glyph row, rule, footer)."""


def _plain(line: str) -> str:
    return _SGR_RE.sub("", line.replace("\x00", ""))


def _rule_follows_blank_rows(rows: Sequence[str]) -> bool:
    """Whether ``rows`` are blank up to the first bottom-rule row; no rule row at all is not."""
    for row in rows:
        if row.strip().startswith(_BOTTOM_RULE):
            return True
        if row.strip():
            return False
    return False


def _composer_index(rows: Sequence[str], signature: str) -> int | None:
    """The index of the LAST row starting with ``signature``: the composer sits below earlier prompt echoes."""
    glyph_rows = [index for index, row in enumerate(rows) if row.strip().startswith(signature)]
    return glyph_rows[-1] if glyph_rows else None


def _shows_running_turn(rows: Sequence[str]) -> bool:
    return any(_RUNNING_TURN_MARKER in row for row in rows)


def own_notice_row(lines: Sequence[str], signature: str) -> str | None:
    """The composer row of a captured pane when it shows exactly the system's own notice, else ``None``.

    Claude Code draws the last submitted notice back into an EMPTY composer as a ghost: the buffer holds
    nothing, the row is only a rendering. Fails closed: the composer is the LAST row whose SGR-stripped text
    starts with ``signature`` (same rule as ``faint_suggestion_row``); the text after the glyph must satisfy
    :func:`is_own_notice`; every row below it up to the first bottom-rule row must be blank, and a capture
    with no bottom-rule row is an unknown layout; a capture that shows a running turn is never idle. The
    row is returned as captured, SGR escapes kept, so the caller can read its style."""
    rows = [_plain(line) for line in lines]
    composer = _composer_index(rows, signature)
    if composer is None or _shows_running_turn(rows):
        return None
    if not is_own_notice(rows[composer].strip()[len(signature) :].strip()):
        return None
    return lines[composer] if _rule_follows_blank_rows(rows[composer + 1 :]) else None
