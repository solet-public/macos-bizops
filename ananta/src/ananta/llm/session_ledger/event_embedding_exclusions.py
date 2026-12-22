"""The recorded exclusion map of the ledger's event-embedding writer (prb_9046eec0).

The operator records, under one key in the ledger's embed KV namespace, the event texts the writer must not embed::

    {"entries": {"<sha256 hex of content_text>": null | "<kept event id>"}, "recorded_at": "...", "reason": "..."}

``null`` means never embed an event with that text; an event id means embed only that event, so one copy stays
searchable. The ledger's events are the canonical append-only record, so the exclusion lives beside them, not in
them; without it the drain would re-embed every copy a clean-up removed, because it embeds every embeddable event
that has no vector.

The map has three states, decided by its read (``SessionLedgerRepository.get_event_embedding_exclusions``):

* an ABSENT key is the empty map: nothing is excluded yet;
* a FAILED read raises: the drain fire halts through its own handler and the next fire retries the same page,
  because re-embedding a removed text is a data-integrity boundary (rul_becb4bed);
* a MALFORMED value is the empty map plus one warning naming the key; a bad entry (a key that is not 64
  lower-case hex, or a value neither null nor a string) is ignored with one warning per load, and the other
  entries still apply.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import cast

logger = logging.getLogger(__name__)

# The KV key the operator writes the map under, in the namespace of the drain cursor (``search._EVENT_EMBED_CURSOR_KV_NAMESPACE``).
EVENT_EMBEDDING_EXCLUSIONS_KV_KEY = "event_embedding_text_exclusions_v1"

_TEXT_HASH = re.compile(r"[0-9a-f]{64}")


def content_text_hash(text: str) -> str:
    """The map's key for one event: the SHA-256 of its ``content_text`` encoded as UTF-8, in lower-case hex."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class EventEmbeddingExclusions:
    """The parsed map: text hash to ``None`` (never embed) or the one event id that is embedded."""

    entries: Mapping[str, str | None] = field(default_factory=dict[str, str | None])

    def excludes(self, row: Mapping[str, object]) -> bool:
        """True when ``row``'s text is on the map and ``row`` is not the event its entry keeps.

        A kept id that names no row excludes every copy of the text (the operator who records the map checks each kept id exists).
        """
        content = row.get("content_text")
        if not self.entries or not isinstance(content, str):
            return False
        digest = content_text_hash(content)
        if digest not in self.entries:
            return False
        kept = self.entries[digest]
        return kept is None or kept != str(row.get("id"))


def decode_exclusions(raw: object) -> EventEmbeddingExclusions:
    """Parse the stored map; ``None`` (the absent key) is the empty map. A failed read never reaches here: it raises."""
    if raw is None:
        return EventEmbeddingExclusions()
    entries = cast("dict[object, object]", raw).get("entries") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        logger.warning("event embedding exclusion map %s is malformed (%s, not an object with an 'entries' object); nothing is excluded", EVENT_EMBEDDING_EXCLUSIONS_KV_KEY, type(raw).__name__)
        return EventEmbeddingExclusions()
    valid: dict[str, str | None] = {}
    ignored: list[str] = []
    for key, value in cast("dict[object, object]", entries).items():
        if isinstance(key, str) and _TEXT_HASH.fullmatch(key) and (value is None or isinstance(value, str)):
            valid[key] = value
        else:
            ignored.append(repr(key))
    if ignored:
        logger.warning("event embedding exclusion map %s: %d entries ignored (a key that is not 64 lower-case hex, or a value neither null nor an event id): %s", EVENT_EMBEDDING_EXCLUSIONS_KV_KEY, len(ignored), ", ".join(ignored[:5]))
    return EventEmbeddingExclusions(valid)


__all__ = [
    "EVENT_EMBEDDING_EXCLUSIONS_KV_KEY",
    "EventEmbeddingExclusions",
    "content_text_hash",
    "decode_exclusions",
]
