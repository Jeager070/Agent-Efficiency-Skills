#!/usr/bin/env python3
"""v2.2.0 tests: compact MCP output, git-diff tip, duplicate-rule doctor & honest hook status."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / "mcp"
CTX_SCRIPTS = ROOT / "skills" / "local-context-index" / "scripts"
ORCH_SCRIPTS = ROOT / "skills" / "adaptive-orchestration-handoff" / "scripts"
for p in (str(MCP_DIR), str(CTX_SCRIPTS), str(ORCH_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import compact_run  # noqa: E402
import context_doctor  # noqa: E402
import server  # noqa: E402


class TestV22FieldFixes(unittest.TestCase):
    def test_mcp_compact_output_smaller_than_json(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "mod.py").write_text(
                "def alpha(x: int) -> int:\n    return x + 1\n\n"
                "def beta(y: int) -> int:\n    return y + 2\n",
                encoding="utf-8",
            )
            res_slice = server._call_tool("ae_slice", {"repo": str(repo), "targets": ["mod.py:alpha", "mod.py:beta"]})
            txt_json = server._format_tool_output("ae_slice", res_slice, output_format="json")
            txt_compact = server._format_tool_output("ae_slice", res_slice, output_format="compact")
            self.assertNotIn("\n", txt_json)  # minified single-line JSON
            self.assertIn("Multi-Slice", txt_compact)
            self.assertLess(len(txt_compact), len(txt_json))

            res_insp = server._call_tool("ae_inspect", {"repo": str(repo), "query": "alpha"})
            txt_insp = server._format_tool_output("ae_inspect", res_insp, output_format="compact")
            self.assertIn("# Inspect: alpha", txt_insp)

            # Live stdio server with --output-format compact
            proc = subprocess.Popen(
                [sys.executable, str(MCP_DIR / "server.py"), "--profile", "core", "--output-format", "compact"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdin and proc.stdout
            try:
                req = json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "ae_run_compact", "arguments": {"repo": str(repo), "command": f"{sys.executable} -c \"print('ok')\""}},
                }) + "\n"
                proc.stdin.write(req.encode("utf-8"))
                proc.stdin.flush()
                resp = json.loads(proc.stdout.readline().decode("utf-8"))
                out_txt = resp["result"]["content"][0]["text"]
                self.assertIn("-> exit 0", out_txt)
                self.assertFalse(out_txt.lstrip().startswith("{"))
            finally:
                proc.stdin.close()
                proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                proc.wait(timeout=5)

    def test_git_diff_truncated_appends_ae_diff_pack_tip(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            f = repo / "big.txt"
            f.write_text("\n".join(f"line_{i}" for i in range(400)) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            f.write_text("\n".join(f"changed_{i}" for i in range(400)) + "\n", encoding="utf-8")

            res = compact_run.run_compact(repo, ["git", "diff"], budget_tokens=200)
            self.assertEqual(res["exit_code"], 0)
            self.assertIn("ae_diff_pack", res["output"])

    def test_doctor_flags_duplicate_ae_rules_and_honest_hook_status(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            repo = base / "repo"
            (fake_home / ".gemini" / "config").mkdir(parents=True)
            repo.mkdir()

            # Duplicate manual rules outside managed markers
            (fake_home / ".gemini" / "GEMINI.md").write_text(
                "# MANDATORY TOOL POLICY\n- Use ae_slice and ae_run_compact and ae_resume.\n\n"
                "<!-- agent-efficiency:start -->\n## Agent Efficiency Workflow (`ae`)\n<!-- agent-efficiency:end -->\n",
                encoding="utf-8",
            )
            (fake_home / ".gemini" / "config" / "hooks.json").write_text(
                json.dumps({"hooks": {"PreToolUse": [{"matcher": ".*", "hooks": [{"type": "command", "command": "python3 /tmp/ae_gate.py"}]}]}}),
                encoding="utf-8",
            )

            rep = context_doctor.run_doctor(repo, home=fake_home, include_global=True)
            self.assertTrue(any("Duplicate manual `ae` rules" in f["message"] for f in rep["findings"]))
            card = context_doctor.format_doctor_card(rep)
            self.assertIn("configured (hooks.json", card)
            compact = context_doctor.format_doctor_compact(rep)
            self.assertIn("configured (hooks.json; client-dependent)", compact)


if __name__ == "__main__":
    unittest.main()
