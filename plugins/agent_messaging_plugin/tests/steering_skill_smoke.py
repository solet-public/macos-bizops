#!/usr/bin/env python3
"""Check the steering skill against the shared directions and hydration roster."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from steering_directions_support import DIRECTIONS, REFERENCE_ANSWERS, UNDO_RUBRIC

_ROOT = Path(__file__).resolve().parents[3]
_KB = _ROOT / "plugins/github_midwife_plugin/knowledge_base"
_NAME = "steering_skill_SKILL.md.template"
_TEMPLATE = _KB / "hydration_templates" / _NAME
_VARS = _TEMPLATE.with_name("TEMPLATE_VARS.md")
_RUNBOOK = _KB / "01_hydration_runbook.md"
_RENDER = _ROOT / ".claude/skills/steering/SKILL.md"
_DEST = "~/.claude/skills/steering/SKILL.md"
_TOKEN = "{{SOLET_NAME}}"
_SECTIONS = (
    "Before you write anything",
    "What each direction becomes",
    "How is it going",
    "When a write is refused",
)


def _sections(text: str) -> dict[str, str]:
    return dict(re.findall(r"^### (D\d+) [^\n]+\n(.*?)(?=^#{2,3} |\Z)", text, re.M | re.S))


def _fences(text: str, label: str) -> list[str]:
    return re.findall(rf"^```json {re.escape(label)}\n(.*?)^```$", text, re.M | re.S)


def _rows(path: Path) -> list[str]:
    return re.findall(rf"^\| `{re.escape(_NAME)}` \|.*$", path.read_text(encoding="utf-8"), re.M)


class SteeringSkillSmoke(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(_TEMPLATE.is_file(), "steering template is absent")
        self.text = _TEMPLATE.read_text(encoding="utf-8")

    def test_header(self) -> None:
        lines = self.text.splitlines()
        self.assertEqual(lines[:2], ["---", "name: steering"])
        self.assertTrue(lines[2].startswith("description: "))
        self.assertLessEqual(len(lines[2]), 600)
        self.assertEqual(lines[3], "---")
        self.assertEqual(set(re.findall(r"\{\{.*?\}\}", self.text)), {_TOKEN})
        for line in lines:
            if _TOKEN in line:
                self.assertIn(f"{_TOKEN} call plugin::agent_messaging_plugin::", line)

    def test_each_example_equals_the_reference(self) -> None:
        sections = _sections(self.text)
        self.assertEqual(list(sections), list(DIRECTIONS))
        self.assertEqual(re.findall(r"^```json (D\d+)$", self.text, re.M), list(DIRECTIONS))
        for key, answer in REFERENCE_ANSWERS.items():
            with self.subTest(direction=key):
                section = sections[key]
                (body,) = _fences(section, key)
                self.assertEqual(json.loads(body), answer)
                self.assertIn(f'A person says: "{DIRECTIONS[key]["words"]}"', section)
        self.assertIn("add ends_at to the set_model_cells_enabled params", sections["D1"])

    def test_each_section_ends_as_its_owner_says(self) -> None:
        sections = _sections(self.text)
        for key, answer in UNDO_RUBRIC.items():
            with self.subTest(direction=key):
                before, undo = sections[key].split("\nUndo:", 1)
                self.assertNotIn("```json undo", before)
                (body,) = _fences(undo, "undo")
                self.assertEqual(json.loads(body), answer)
        for key in ("D4", "D6", "D8"):
            with self.subTest(direction=key):
                self.assertIn("substitute the fresh expected_revision as an unquoted JSON integer", sections[key])
        for key in ("D3", "D11", "D12"):
            self.assertTrue(sections[key].rstrip().splitlines()[-1].startswith("Belongs to:"))
        self.assertTrue(sections["D13"].rstrip().splitlines()[-1].startswith("Read:"))

    def test_sections(self) -> None:
        self.assertEqual(tuple(re.findall(r"^## (.*)$", self.text, re.M)), _SECTIONS)
        before = self.text.split(f"## {_SECTIONS[0]}", 1)[1].split(f"## {_SECTIONS[1]}", 1)[0]
        self.assertIn("verbatim", before)
        self.assertIn("ask", before)

    def test_dev_render_equals_template(self) -> None:
        if not (_ROOT / ".claude").exists():
            print("SKIP dev render: no .claude")
            return
        self.assertEqual(_RENDER.read_bytes(), _TEMPLATE.read_bytes().replace(_TOKEN.encode(), b"solet-bridge"))

    def test_registered(self) -> None:
        file_map, refresh = _rows(_VARS)
        self.assertIn(f"`{_DEST}`", file_map)
        self.assertIn("| `refresh-safe-manual` |", refresh)
        self.assertEqual(_rows(_RUNBOOK), [f"| `{_NAME}` | `{_DEST}` | 0644 |"])

    def test_no_project_name(self) -> None:
        origin = bytes.fromhex("616461").decode()
        register = bytes.fromhex("70736f6c6574").decode()
        pattern = re.compile(rf"\b{origin}\b|{register}|project[-_ ]?solet|git-controller", re.I)
        texts = [self.text, *_rows(_VARS), *_rows(_RUNBOOK)]
        if _RENDER.is_file():
            texts.append(_RENDER.read_text(encoding="utf-8"))
        for text in texts:
            self.assertNotRegex(text, pattern)

    def test_description_names_the_situations(self) -> None:
        description = self.text.splitlines()[2]
        self.assertIn("limit how many sessions run", description)
        self.assertIn("how is it going", description)


if __name__ == "__main__":
    unittest.main()
