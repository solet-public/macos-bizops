"""Check that the steering article matches the direction reference."""

import json
import re
import unittest
from pathlib import Path

import yaml
from steering_directions_support import DIRECTIONS, REFERENCE_ANSWERS, UNDO_RUBRIC, grade_undo

PLUGIN = Path(__file__).resolve().parents[1]
STEM = "17_steering_sessions_with_rules_limits_and_readings"
ARTICLE = PLUGIN / "knowledge_base" / f"{STEM}.md"
COMPANION = ARTICLE.with_suffix(".retrieval_test.yaml")
QUERY = "limit how many sessions run"
REFUSALS = {"stale_limit", "rule_not_found", "parameter_invalid", "state_service_unavailable"}


class SteeringArticleSmoke(unittest.TestCase):
    def article(self) -> str:
        self.assertTrue(ARTICLE.is_file(), f"Missing article: {ARTICLE.name}")
        return ARTICLE.read_text(encoding="utf-8")

    def directions(self) -> dict[str, str]:
        sections = re.split(r"^### (D\d+) [^\n]+\n", self.article(), flags=re.M)
        return dict(zip(sections[1::2], sections[2::2], strict=True))

    def test_header(self) -> None:
        lines = [line for line in self.article().splitlines() if line][:6]
        self.assertRegex(lines[0], r"^# ")
        for line, prefix in zip(
            lines[1:],
            (
                "Tags:",
                "Article Layer: 1",
                "Article Role: plugin_reference",
                "Article Tags:",
                "Embedding Description:",
            ),
            strict=True,
        ):
            self.assertTrue(line.startswith(prefix), line)
        description = lines[5].removeprefix("Embedding Description: ")
        self.assertIn(QUERY, description)
        self.assertRegex(description, r"^.{149,399}\.$")

    def test_each_example_equals_the_reference(self) -> None:
        sections = self.directions()
        self.assertEqual(set(sections), set(DIRECTIONS))
        for direction, expected in REFERENCE_ANSWERS.items():
            with self.subTest(direction=direction):
                section = sections[direction]
                fences = re.findall(rf"^```json {direction}\n(.*?)^```$", section, flags=re.M | re.S)
                self.assertEqual(len(fences), 1)
                self.assertEqual(json.loads(fences[0]), expected)
                self.assertIn(f'A person says: "{DIRECTIONS[direction]["words"]}"', section.splitlines())

    def test_each_section_ends_as_its_owner_says(self) -> None:
        for direction, section in self.directions().items():
            with self.subTest(direction=direction):
                body = re.split(r"^## ", section, maxsplit=1, flags=re.M)[0].rstrip()
                if direction in UNDO_RUBRIC:
                    undo_line = body.splitlines()[-1]
                    self.assertTrue(undo_line.startswith("Undo: "))
                    undo = json.loads(undo_line.removeprefix("Undo: `").removesuffix("`"))
                    self.assertEqual(grade_undo(direction, undo), [])
                else:
                    prefix = "Read:" if direction == "D13" else "Belongs to:"
                    self.assertTrue(body.splitlines()[-1].startswith(prefix))

    def test_opening_and_refusals(self) -> None:
        article = self.article()
        opening, remainder = article.split("\n## Before you write anything\n", 1)
        self.assertIn(QUERY, opening.rstrip().split("\n\n")[-1])
        refusals = remainder.split("\n## When a write is refused\n", 1)[1]
        self.assertEqual(set(re.findall(r"`([a-z_]+)`", refusals)), REFUSALS)
        source = PLUGIN / "src" / "agent_messaging_plugin"
        content = "\n".join((source / name).read_text(encoding="utf-8") for name in ("session_limits.py", "model_cell_enablement.py", "plugin.py"))
        for code in REFUSALS:
            self.assertRegex(content, rf"\b{code}\b")

    def test_progress_section(self) -> None:
        progress = self.article().split("\n## How is it going\n", 1)[1].split("\n## ", 1)[0]
        for verb in {call["verb"] for call in REFERENCE_ANSWERS["D13"]["calls"]}:
            self.assertIn(f"`{verb}`", progress)

    def test_no_project_name(self) -> None:
        article = self.article()
        origin = bytes.fromhex("616461").decode()
        manager = bytes.fromhex("70736f6c6574").decode()
        pattern = re.compile(rf"\b(?:{origin}|{manager}|project[-_ ]?solet|git[-]controller)\b", re.I)
        for content in (
            article,
            COMPANION.read_text(encoding="utf-8"),
            Path(__file__).read_text(encoding="utf-8"),
        ):
            self.assertNotRegex(content, pattern)

    def test_companion(self) -> None:
        article = self.article()
        companion = yaml.safe_load(COMPANION.read_text(encoding="utf-8"))
        self.assertEqual(companion["article_path"], f"knowledge_bases/agent_messaging_plugin/{STEM}.md")
        self.assertEqual(companion["consumer_profile"], "both")
        self.assertEqual(companion["min_rank"], 1)
        self.assertNotIn("forbidden_queries", companion)
        queries = companion["target_queries"]
        self.assertIn(len(queries), range(6, 11))
        self.assertEqual(queries.count(QUERY), 1)
        for query in queries:
            self.assertIn(query, article.lower())

    def test_chunks_fit(self) -> None:
        for chunk in re.split(r"(?=^#{2,3} )", self.article(), flags=re.M):
            self.assertLessEqual(len(chunk), 3000, chunk.split("\n", 1)[0])


if __name__ == "__main__":
    unittest.main()
