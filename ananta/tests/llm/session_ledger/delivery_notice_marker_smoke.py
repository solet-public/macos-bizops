#!/usr/bin/env python3
"""Offline smoke for Claude delivery notice recognition and ledger embedding scope."""

from __future__ import annotations

import json
import sys
import unittest
from importlib import import_module
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO_ROOT / "ananta" / "src"))
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"))

from ananta.llm.session_ledger.event_embeddings import is_embeddable_event  # noqa: E402
from ananta.llm.session_ledger.vendor.claude_code import parse_line  # noqa: E402

from agent_messaging_plugin import delivery_notice as pane_notice  # noqa: E402

_NOTICE = "delivery waiting from Fixture Sender — drain peer_inbox"
_DOUBLED_LABEL = "delivery waiting from Fixture  Sender — drain peer_inbox"
_SHAPE_MODULE = "ananta.llm.session_ledger.delivery_notice_shape"


class DeliveryNoticeMarkerSmoke(unittest.TestCase):
    def test_t1_shape_and_reexports(self) -> None:
        shape = import_module(_SHAPE_MODULE)
        for name in ("NOTICE_PREFIX", "NOTICE_SUFFIX", "sanitize_notice_label", "delivery_notice", "is_own_notice"):
            self.assertIs(getattr(pane_notice, name), getattr(shape, name))
        self.assertEqual(pane_notice.delivery_notice("Fixture Sender"), _NOTICE)
        self.assertTrue(pane_notice.is_own_notice(_NOTICE))
        for text in (f"{_NOTICE} extra", _DOUBLED_LABEL, _NOTICE.replace("Fixture Sender", "Fixture\nSender"), pane_notice.delivery_notice("")):
            with self.subTest(text=text):
                self.assertFalse(pane_notice.is_own_notice(text))

    def test_t2_parser_marker(self) -> None:
        cases = (
            ("user", _NOTICE, "platform_notice"),
            ("user", f" \t{_NOTICE} \n", "platform_notice"),
            ("user", f"quoted: {_NOTICE} and more", None),
            ("assistant", _NOTICE, None),
            ("user", _DOUBLED_LABEL, None),
            ("user", _NOTICE.replace("Fixture Sender", "Fixture\nSender"), None),
        )
        for role, text, subtype in cases:
            with self.subTest(role=role, text=text):
                (event,) = parse_line(
                    json.dumps(
                        {
                            "type": role,
                            "sessionId": "delivery-notice-smoke",
                            "uuid": "delivery-notice-line",
                            "timestamp": "2026-12-02T12:00:00Z",
                            "message": {"role": role, "content": [{"type": "text", "text": text}]},
                        }
                    )
                )
                self.assertEqual(event.payload["text"], text)
                self.assertEqual(event.payload.get("subtype"), subtype)
                self.assertEqual(event.payload.get("notice_kind"), "delivery" if subtype else None)

    def test_t3_embedding_scope(self) -> None:
        row = {"event_type": "MESSAGE", "role": "user", "content_text": _NOTICE}
        self.assertTrue(is_embeddable_event(row))
        self.assertFalse(is_embeddable_event({**row, "content_json": {"subtype": "platform_notice", "notice_kind": "delivery"}}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
