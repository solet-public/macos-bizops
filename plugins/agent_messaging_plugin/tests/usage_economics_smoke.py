#!/usr/bin/env python3
"""Contract for the versioned usage-economics profile data."""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC = REPO_ROOT / "plugins" / "agent_messaging_plugin" / "src"
DATA = REPO_ROOT / "plugins" / "agent_messaging_plugin" / "model_profiles"
sys.path.insert(0, str(SRC))

from agent_messaging_plugin.usage_economics_profiles import (  # noqa: E402
    MeteredApiProfile,
    UsageEconomicsProfileValidationError,
    load_usage_economics_profile_catalog,
)

AS_OF = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)


class UsageEconomicsSmoke(unittest.TestCase):
    def setUp(self) -> None:
        self.path = DATA / "usage_economics.v1.json"
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        newer_rows = [f"{row['profile_id']} effective_at={row['effective_at']}" for row in raw["profiles"] if datetime.fromisoformat(row["effective_at"].replace("Z", "+00:00")) > AS_OF]
        try:
            self.catalog = load_usage_economics_profile_catalog(self.path, as_of=AS_OF)
        except UsageEconomicsProfileValidationError as exc:
            self.fail(
                f"usage economics test AS_OF={AS_OF.isoformat()} is older than catalog row(s): {newer_rows or ['none identified']}; catalog error: {exc}",
            )

    def test_current_metered_prices_are_fetched_profile_data(self) -> None:
        sol = self.catalog.resolve("openai-metered-gpt-5.6-sol-2026-08-22")
        self.assertEqual(sol.input_per_mtok, 4.0)
        self.assertEqual(sol.cached_input_per_mtok, 0.4)
        self.assertEqual(sol.cache_write_per_mtok, 5.0)
        self.assertEqual(sol.output_per_mtok, 20.0)
        self.assertEqual(sol.refresh_status, "current")
        self.assertIn("developers.openai.com", sol.source_ref)

        sonnet = self.catalog.resolve("anthropic-metered-sonnet-5-2026-08-22")
        self.assertEqual(sonnet.input_per_mtok, 2.0)
        self.assertEqual(sonnet.cached_input_per_mtok, 0.2)
        self.assertEqual(sonnet.cache_write_per_mtok, 2.5)
        self.assertEqual(sonnet.output_per_mtok, 10.0)

    def test_gpt61_metered_prices_and_provenance(self) -> None:
        profile = self.catalog.resolve("openai-metered-gpt-6.1-sol-2026-10-03")
        self.assertIsInstance(profile, MeteredApiProfile)
        assert isinstance(profile, MeteredApiProfile)
        self.assertEqual((profile.provider, profile.runtime, profile.model), ("openai", "codex", "gpt-6.1-sol"))
        self.assertEqual((profile.input_per_mtok, profile.cached_input_per_mtok, profile.cache_write_per_mtok, profile.output_per_mtok, profile.reasoning_output_per_mtok), (2.0, 0.1, 2.5, 10.0, 10.0))
        self.assertEqual((profile.currency, profile.price_unit, profile.refresh_status), ("USD", "per_million_tokens", "current"))
        self.assertEqual(profile.source_ref, "https://developers.openai.com/api/docs/models/gpt-6.1-sol")
        self.assertEqual(profile.effective_at, datetime(2026, 10, 3, tzinfo=UTC))
        self.assertEqual(profile.fetched_at.date(), profile.effective_at.date())

    def test_search_snippet_price_is_a_rejected_stale_fixture(self) -> None:
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        stale = next(row for row in raw["profiles"] if row["profile_id"].endswith("stale-snippet"))
        self.assertEqual(stale["refresh_status"], "stale")
        with self.assertRaisesRegex(UsageEconomicsProfileValidationError, "refresh_status"):
            self.catalog.resolve(stale["profile_id"])

    def test_terra_metered_prices_and_provenance(self) -> None:
        profile = self.catalog.resolve("openai-metered-gpt-5.6-terra-2026-10-03")
        self.assertIsInstance(profile, MeteredApiProfile)
        assert isinstance(profile, MeteredApiProfile)
        self.assertEqual((profile.provider, profile.runtime, profile.model), ("openai", "codex", "gpt-5.6-terra"))
        self.assertEqual((profile.input_per_mtok, profile.cached_input_per_mtok, profile.cache_write_per_mtok, profile.output_per_mtok, profile.reasoning_output_per_mtok), (2.0, 0.2, 2.5, 12.0, 12.0))
        self.assertEqual((profile.currency, profile.price_unit, profile.refresh_status), ("USD", "per_million_tokens", "current"))
        self.assertEqual(profile.source_ref, "https://developers.openai.com/api/docs/models/gpt-5.6-terra")
        self.assertEqual(profile.effective_at, datetime(2026, 10, 3, tzinfo=UTC))
        self.assertEqual(profile.fetched_at.date(), profile.effective_at.date())

    def test_invented_conversion_stale_reset_and_missing_reading_are_refused(self) -> None:
        base = json.loads(self.path.read_text(encoding="utf-8"))
        max_row = next(row for row in base["profiles"] if row["profile_id"] == "anthropic-max-20x-2026-08-22")
        mutations = {
            "token conversion": lambda row: row["allowance_pools"][0].update(
                {"token_conversion": 1000},
            ),
            "stale reset": lambda row: row["allowance_pools"][0].update(
                {
                    "reading_status": "current",
                    "remaining": 10,
                    "next_reset_at": "2026-08-22T20:00:00+00:00",
                },
            ),
        }
        for expected, mutate in mutations.items():
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                row = copy.deepcopy(max_row)
                mutate(row)
                path = Path(tmp) / "bad.json"
                path.write_text(
                    json.dumps({"schema_version": 1, "profiles": [row]}),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(UsageEconomicsProfileValidationError, expected):
                    load_usage_economics_profile_catalog(path, as_of=AS_OF)

    def test_stale_future_or_provenance_free_profiles_fail_loud(self) -> None:
        base = json.loads(self.path.read_text(encoding="utf-8"))
        current = next(row for row in base["profiles"] if row["profile_id"] == "openai-metered-gpt-5.6-sol-2026-08-22")
        mutations = {
            "refresh_status": lambda row: row.update({"refresh_status": "stale"}),
            "source_ref": lambda row: row.update({"source_ref": ""}),
            "not effective": lambda row: row.update(
                {"effective_at": (AS_OF + timedelta(seconds=1)).isoformat()},
            ),
        }
        for expected, mutate in mutations.items():
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                raw: dict[str, Any] = {"schema_version": 1, "profiles": [copy.deepcopy(current)]}
                mutate(raw["profiles"][0])
                path = Path(tmp) / "bad.json"
                path.write_text(json.dumps(raw), encoding="utf-8")
                with self.assertRaisesRegex(UsageEconomicsProfileValidationError, expected):
                    load_usage_economics_profile_catalog(path, as_of=AS_OF)


if __name__ == "__main__":
    unittest.main(verbosity=2)
