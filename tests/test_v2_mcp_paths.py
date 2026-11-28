#!/usr/bin/env python3
"""v2.0 Phase 1 tests: built-in `ae mcp` subcommand and real client config paths."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
DOCTOR_DIR = ROOT / "skills" / "adaptive-orchestration-handoff" / "scripts"
for p in (str(SCRIPTS), str(DOCTOR_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import ae_init  # noqa: E402
import ae_manage  # noqa: E402
import context_doctor  # noqa: E402
import setup_hooks  # noqa: E402


class TestV2McpAndPaths(unittest.TestCase):
    def test_ae_mcp_help_and_default_core_profile(self):
        r_help = subprocess.run(
            [sys.executable, str(SCRIPTS / "ae_cli.py"), "mcp", "--help"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--profile", r_help.stdout)
        self.assertIn("core", r_help.stdout)

        r_tools = subprocess.run(
            [sys.executable, str(SCRIPTS / "ae_cli.py"), "mcp", "--list-tools"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(r_tools.stdout)
        self.assertEqual(payload["profile"], "core")
        self.assertIn("ae_slice", payload["tools"])
        self.assertNotIn("ae_cache_register", payload["tools"])

    def test_generate_mcp_config_uses_ae_mcp_core(self):
        cfg = setup_hooks.generate_mcp_config("gemini")
        entry = cfg["mcpServers"]["agent-efficiency"]
        self.assertTrue(Path(entry["command"]).is_absolute())
        self.assertEqual(Path(entry["command"]).name, "ae")
        self.assertEqual(entry["args"], ["mcp", "--profile", "core", "--output-format", "compact"])

    def test_gemini_config_paths_detection_doctor_and_idempotency(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            repo = base / "repo"
            (fake_home / ".gemini" / "config").mkdir(parents=True)
            repo.mkdir()

            mcp_path = fake_home / ".gemini" / "config" / "mcp_config.json"
            mcp_path.write_text(
                json.dumps({"mcpServers": {"other-tool": {"command": "npx", "args": ["-y", "other"]}}}, indent=2),
                encoding="utf-8",
            )

            # Idempotent ae init --mcp writes agent-efficiency without removing other-tool
            res1 = ae_init.run_init(repo, home=fake_home, runtimes=["gemini"], install_mcp=True, run_index=False)
            res2 = ae_init.run_init(repo, home=fake_home, runtimes=["gemini"], install_mcp=True, run_index=False)
            self.assertEqual(res1["mcp_config"]["written_file"], str(mcp_path.resolve()))
            self.assertEqual(res2["mcp_config"]["written_file"], str(mcp_path.resolve()))

            data = json.loads(mcp_path.read_text(encoding="utf-8"))
            self.assertIn("other-tool", data["mcpServers"])
            self.assertIn("agent-efficiency", data["mcpServers"])
            self.assertEqual(data["mcpServers"]["agent-efficiency"]["args"], ["mcp", "--profile", "core", "--output-format", "compact"])

            # Simulate ~/.gemini/config/hooks.json with ae_gate.py
            hooks_path = fake_home / ".gemini" / "config" / "hooks.json"
            hooks_path.write_text(
                json.dumps(
                    {
                        "hooks": {
                            "PreToolUse": [
                                {"matcher": ".*", "hooks": [{"type": "command", "command": "python3 /tmp/ae_gate.py"}]},
                                {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-hook"}]},
                            ]
                        }
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            st = ae_manage.collect_install_status(repo, home=fake_home)
            self.assertTrue(any(m["source"] == "~/.gemini/config/mcp_config.json" and m["profile"] == "core" for m in st["mcp_configs"]))
            self.assertTrue(any(h["file"] == "~/.gemini/config/hooks.json" and h["pretool_mode"] == "enforce (ae_gate)" for h in st["runtime_hooks"]))

            doc = context_doctor.run_doctor(repo, home=fake_home, include_global=True)
            sources = {s["source"] for s in doc["mcp"]["servers"]}
            self.assertIn("~/.gemini/config/mcp_config.json", sources)

            # Uninstall preserves other-tool in mcp_config.json and user-hook in hooks.json
            ae_manage.run_uninstall(repo, home=fake_home, runtimes=["gemini"])
            data_after = json.loads(mcp_path.read_text(encoding="utf-8"))
            self.assertIn("other-tool", data_after["mcpServers"])
            self.assertNotIn("agent-efficiency", data_after["mcpServers"])

            hooks_after = json.loads(hooks_path.read_text(encoding="utf-8"))
            self.assertEqual(len(hooks_after["hooks"]["PreToolUse"]), 1)
            self.assertIn("user-hook", json.dumps(hooks_after))


if __name__ == "__main__":
    unittest.main()
