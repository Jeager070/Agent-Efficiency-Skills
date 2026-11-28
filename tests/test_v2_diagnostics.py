#!/usr/bin/env python3
"""v2.0 Phase 5 tests: Honest Diagnostics (`ae doctor`, `ae audit`) and v2.0.0 version consistency."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORCH_SCRIPTS = ROOT / "skills" / "adaptive-orchestration-handoff" / "scripts"
SCRIPTS = ROOT / "scripts"
for p in (str(ORCH_SCRIPTS), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import ae_init  # noqa: E402
import context_doctor  # noqa: E402
import transcript_audit  # noqa: E402


class TestV2DiagnosticsAndRelease(unittest.TestCase):
    def test_doctor_detects_and_archives_loose_skill_files_and_shows_enforcement(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            repo = base / "repo"
            skills_root = fake_home / ".gemini" / "config" / "skills"
            skills_root.mkdir(parents=True)
            repo.mkdir()

            # Create loose orphan files in skill root
            loose1 = skills_root / "notes.md"
            loose2 = skills_root / "orphan.txt"
            loose1.write_text("stray note", encoding="utf-8")
            loose2.write_text("stray txt", encoding="utf-8")

            ae_init.run_init(repo, home=fake_home, runtimes=["gemini"], enforce=True, run_index=False)

            rep = context_doctor.run_doctor(repo, home=fake_home, include_global=True)
            self.assertTrue(rep["enforcement"]["gate_active"])
            self.assertGreaterEqual(len(rep["skills"]["loose_files"]), 2)
            self.assertTrue(any("loose file(s)" in f["message"] for f in rep["findings"]))

            card = context_doctor.format_doctor_card(rep)
            self.assertIn("ACTIVE (ae_gate)", card)
            self.assertIn("agent-efficiency(profile=core)", card)

            # Dry-run prune previews without moving
            dry = context_doctor.prune_skills(home=fake_home, apply=False)
            self.assertGreaterEqual(dry["loose_files_count"], 2)
            self.assertTrue(loose1.is_file())

            # Apply prune archives loose files into ~/.agent-efficiency/archived-skills/loose-files/
            applied = context_doctor.prune_skills(home=fake_home, apply=True)
            self.assertFalse(loose1.exists())
            self.assertFalse(loose2.exists())
            archived_loose = [a for a in applied["actions"] if a.get("kind") == "loose_file"]
            self.assertEqual(len(archived_loose), 2)
            self.assertTrue(Path(archived_loose[0]["to"]).is_file())

    def test_audit_long_session_net_turn_warning(self):
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "long_session.jsonl"
            records = []
            for i in range(40):
                records.append(json.dumps({
                    "role": "assistant",
                    "usage": {"input_tokens": 1000, "cache_read_input_tokens": 500, "output_tokens": 50},
                    "content": f"Turn {i}",
                }))
            log_path.write_text("\n".join(records) + "\n", encoding="utf-8")

            rep = transcript_audit.audit_sessions(source="path", explicit_path=log_path, limit=1)
            self.assertEqual(rep["totals"]["long_sessions_count"], 1)
            self.assertEqual(rep["totals"]["max_turn_count"], 40)
            self.assertTrue(any("ae checkpoint" in r and "ae resume" in r for r in rep["recommendations"]))

            compact = transcript_audit.format_compact_audit(rep)
            self.assertIn(">35 turns", compact)
            card = transcript_audit.format_card_audit(rep)
            self.assertIn(">35 turns", card)

    def test_release_version_2_0_0_synchronized(self):
        pyproject_txt = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        init_txt = (ROOT / "agent_efficiency" / "__init__.py").read_text(encoding="utf-8")
        cli_txt = (ROOT / "scripts" / "ae_cli.py").read_text(encoding="utf-8")
        mcp_txt = (ROOT / "mcp" / "server.py").read_text(encoding="utf-8")
        plugin_json = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        changelog_txt = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

        self.assertIn('version = "2.1.0"', pyproject_txt)
        self.assertIn('__version__ = "2.1.0"', init_txt)
        self.assertIn('AE_VERSION = "2.1.0"', cli_txt)
        self.assertIn('SERVER_VERSION = "2.1.0"', mcp_txt)
        self.assertEqual(plugin_json["version"], "2.1.0")
        self.assertIn("## [2.1.0]", changelog_txt)


if __name__ == "__main__":
    unittest.main()
