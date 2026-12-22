"""The delivery notice text shared by the pane producer and Claude ledger ingest."""

from __future__ import annotations

NOTICE_PREFIX = "delivery waiting from "
NOTICE_SUFFIX = " — drain peer_inbox"


def sanitize_notice_label(label: str) -> str:
    """Collapse all whitespace (including newlines) to single spaces and strip the ends.

    The driver channel (tmux send-keys) is line-oriented: an interpolated sender label must not be able
    to smuggle a line break into the notice text."""
    return " ".join(label.split())


def delivery_notice(sender_label: str) -> str:
    """The doorbell text for ``sender_label``, sanitized."""
    return f"{NOTICE_PREFIX}{sanitize_notice_label(sender_label)}{NOTICE_SUFFIX}"


def is_own_notice(text: str) -> bool:
    """Whether ``text`` is exactly a notice this module could have produced.

    It starts with the prefix and ends with the suffix, and what lies between them is a non-empty label
    that is its own sanitized form (no leading, trailing or doubled whitespace, no line break), which is
    the only kind of label :func:`delivery_notice` emits. Anything else, a draft that merely starts with
    the notice included, is not."""
    if len(text) <= len(NOTICE_PREFIX) + len(NOTICE_SUFFIX):
        return False
    if not (text.startswith(NOTICE_PREFIX) and text.endswith(NOTICE_SUFFIX)):
        return False
    label = text[len(NOTICE_PREFIX) : len(text) - len(NOTICE_SUFFIX)]
    return bool(label) and label == sanitize_notice_label(label)
