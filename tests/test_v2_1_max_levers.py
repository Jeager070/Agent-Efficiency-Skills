#!/usr/bin/env python3
"""v2.1.0 tests: CLI-only `--enforce --no-mcp`, IDE ignore-file hygiene, 60k-turn audit & MCP-diet doctor."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
ORCH_SCRIPTS = ROOT / "skills" / "adaptive-orchestration-handoff" / "scripts"
for p in (str(SCRIPTS), str(ORCH_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import ae_init  # noqa: E402
import ae_manage  # noqa: E402
import context_doctor  # noqa: E402
import setup_hooks  # noqa: E402
import transcript_audit  # noqa: E402


class TestV21MaxLevers(unittest.TestCase):
    def test_enforce_no_mcp_and_ide_ignore_files_idempotent_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            repo = base / "repo"
            (fake_home / ".gemini" / "config").mkdir(parents=True)
            repo.mkdir()
            (repo / ".geminiignore").write_text("custom-user-secret/\n", encoding="utf-8")

            res = ae_init.run_init(repo, home=fake_home, runtimes=["gemini"], enforce=True, no_mcp=True, run_index=False)
            self.assertIsNone(res["mcp_config"])
            self.assertFalse((fake_home / ".gemini" / "config" / "mcp_config.json").exists())
            self.assertTrue((fake_home / ".gemini" / "config" / "hooks.json").is_file())
            self.assertIn("SUBAGENT ISOLATION", (fake_home / ".gemini" / "GEMINI.md").read_text(encoding="utf-8"))

            for fn in (".geminiignore", ".claudeignore", ".cursorignore"):
                txt = (repo / fn).read_text(encoding="utf-8")
                self.assertIn("package-lock.json", txt)
                self.assertIn("node_modules/", txt)

            # Second run stays idempotent and keeps user pattern
            ae_init.run_init(repo, home=fake_home, runtimes=["gemini"], enforce=True, no_mcp=True, run_index=False)
            gem_ign = (repo / ".geminiignore").read_text(encoding="utf-8")
            self.assertEqual(gem_ign.count(setup_hooks.MARKER_START), 1)
            self.assertIn("custom-user-secret/", gem_ign)

            st = ae_manage.collect_install_status(repo, home=fake_home)
            self.assertEqual(sorted(st["repo_artifacts"]["ide_ignore_files"]), [".claudeignore", ".cursorignore", ".geminiignore"])

            # Uninstall strips managed blocks cleanly, preserves custom-user-secret/, removes empty files
            ae_manage.run_uninstall(repo, home=fake_home, runtimes=["gemini"])
            self.assertTrue((repo / ".geminiignore").is_file())
            self.assertEqual((repo / ".geminiignore").read_text(encoding="utf-8").strip(), "custom-user-secret/")
            self.assertFalse((repo / ".claudeignore").exists())
            self.assertFalse((repo / ".cursorignore").exists())

    def test_audit_peak_turn_60k_warning_and_doctor_cli_diet_and_ignore_tips(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            repo = base / "repo"
            (fake_home / ".gemini" / "config").mkdir(parents=True)
            repo.mkdir()

            # Session with 65k single-turn input tokens
            log_path = base / "heavy_turn.jsonl"
            log_path.write_text(
                "\n".join([
                    json.dumps({"role": "assistant", "usage": {"input_tokens": 12000, "cache_read_input_tokens": 8000, "output_tokens": 100}}),
                    json.dumps({"role": "assistant", "usage": {"input_tokens": 65000, "cache_read_input_tokens": 40000, "output_tokens": 150}}),
                ]) + "\n",
                encoding="utf-8",
            )
            audit_rep = transcript_audit.audit_sessions(source="path", explicit_path=log_path, limit=1)
            self.assertEqual(audit_rep["totals"]["peak_turn_input_tokens"], 105000)
            self.assertTrue(any("60k" in r and "ae checkpoint" in r for r in audit_rep["recommendations"]))
            self.assertIn("60k", transcript_audit.format_compact_audit(audit_rep))
            self.assertIn("60k", transcript_audit.format_card_audit(audit_rep))

            # Doctor detects >=2 MCP servers + large file without IDE ignore files
            (repo / "big.json").write_text('{"x": 1}\n' * 8000, encoding="utf-8")
            (fake_home / ".gemini" / "config" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"github": {"command": "npx"}, "postgres": {"command": "npx"}}}),
                encoding="utf-8",
            )
            doc = context_doctor.run_doctor(repo, home=fake_home, include_global=True)
            fixes_blob = " ".join(f["fix"] for f in doc["findings"])
            self.assertIn("--no-mcp", fixes_blob)
            self.assertIn("--ignore-files", fixes_blob)

    def test_version_2_2_0_synchronized(self):
        self.assertIn('version = "2.3.0"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn('__version__ = "2.3.0"', (ROOT / "agent_efficiency" / "__init__.py").read_text(encoding="utf-8"))
        self.assertIn('AE_VERSION = "2.3.0"', (ROOT / "scripts" / "ae_cli.py").read_text(encoding="utf-8"))
        self.assertIn('SERVER_VERSION = "2.3.0"', (ROOT / "mcp" / "server.py").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"], "2.3.0")
        self.assertIn("## [2.3.0]", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
