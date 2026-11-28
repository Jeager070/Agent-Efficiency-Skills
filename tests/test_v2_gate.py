#!/usr/bin/env python3
"""v2.0 Phase 2 tests: Universal Deterministic Gate Engine (`ae_gate.py`) and `ae init --enforce`."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import ae_gate  # noqa: E402
import ae_init  # noqa: E402


class TestV2GateEngine(unittest.TestCase):
    def test_explicit_allow_and_passthrough_tools(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.json"
            for tool in ("write_file", "edit_file", "delete_file", "replace_file_content", "Edit", "Write", "ae_slice", "ae_inspect"):
                res = ae_gate.evaluate_event({"tool_name": tool, "tool_input": {"Path": "/tmp/any.py"}}, state_path=state)
                self.assertEqual(res, {"decision": "allow"})

            # IsSkillFile & SKILL.md bypass
            self.assertEqual(
                ae_gate.evaluate_event(
                    {"tool_name": "read_file", "tool_input": {"Path": "/tmp/foo/big.md", "IsSkillFile": True}},
                    state_path=state,
                ),
                {"decision": "allow"},
            )
            self.assertEqual(
                ae_gate.evaluate_event(
                    {"tool_name": "read_file", "tool_input": {"Path": "/tmp/foo/SKILL.md"}},
                    state_path=state,
                ),
                {"decision": "allow"},
            )

    def test_shell_build_and_test_enforcement(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.json"
            raw_cmds = [
                "cmake --build build",
                "ninja -C build",
                "make -j8",
                "ctest --output-on-failure",
                "pytest -q tests/",
                "python3 -m unittest discover -s tests",
                "cargo test --workspace",
                "npm test",
                "pnpm run build",
                "npx vitest run",
                "tsc --noEmit",
                "go test ./...",
                "swift build",
                "dotnet test",
                "CI=1 pytest -v",
            ]
            for cmd in raw_cmds:
                res = ae_gate.evaluate_event({"tool_name": "run_command", "tool_input": {"CommandLine": cmd}}, state_path=state)
                self.assertEqual(res["decision"], "deny", f"Expected deny for {cmd!r}")
                self.assertIn("ae run --", res["reason"])

            allowed_cmds = [
                "ae run -- pytest -q",
                "python3 scripts/ae_cli.py run -- python3 -m unittest discover -s tests",
                "python3 skills/local-context-index/scripts/compact_run.py -- cargo test",
                "git status --short",
                "ls -la",
            ]
            for cmd in allowed_cmds:
                res = ae_gate.evaluate_event({"tool_name": "Bash", "tool_input": {"command": cmd}}, state_path=state)
                self.assertEqual(res, {"decision": "allow"}, f"Expected allow for {cmd!r}")

    def test_context_traps_and_large_file_read_blocking(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            state = base / "state.json"
            for name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock", "app.min.js", "app.js.map"):
                f = base / name
                f.write_text("x\n", encoding="utf-8")
                res = ae_gate.evaluate_event({"tool_name": "read_file", "tool_input": {"Path": str(f)}}, state_path=state)
                self.assertEqual(res["decision"], "deny", f"Expected deny for trap {name}")

            # >150KB JSON dump blocked without narrow <=80-line range
            big_json = base / "dump.json"
            big_json.write_text('{"k": "v"}\n' * 16000, encoding="utf-8")
            self.assertGreater(big_json.stat().st_size, 150 * 1024)
            res_json_full = ae_gate.evaluate_event({"tool_name": "read_file", "tool_input": {"Path": str(big_json)}}, state_path=state)
            self.assertEqual(res_json_full["decision"], "deny")
            res_json_slice = ae_gate.evaluate_event(
                {"tool_name": "read_file", "tool_input": {"Path": str(big_json), "StartLine": 1, "EndLine": 40}},
                state_path=state,
            )
            self.assertEqual(res_json_slice, {"decision": "allow"})

            # >300-line source file blocked without <=150-line range
            big_py = base / "big.py"
            big_py.write_text("x = 1\n" * 350, encoding="utf-8")
            res_py_full = ae_gate.evaluate_event({"tool_name": "Read", "tool_input": {"file_path": str(big_py)}}, state_path=state)
            self.assertEqual(res_py_full["decision"], "deny")
            res_py_range = ae_gate.evaluate_event(
                {"tool_name": "Read", "tool_input": {"file_path": str(big_py), "offset": 10, "limit": 80}},
                state_path=state,
            )
            self.assertEqual(res_py_range, {"decision": "allow"})

    def test_repeat_read_blocker_and_mtime_reset(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            state = base / "state.json"
            target = base / "mod.py"
            target.write_text("def foo():\n    return 1\n", encoding="utf-8")
            ev = {"tool_name": "read_file", "tool_input": {"Path": str(target), "StartLine": 1, "EndLine": 2}}

            self.assertEqual(ae_gate.evaluate_event(ev, state_path=state, now=1000.0), {"decision": "allow"})
            self.assertEqual(ae_gate.evaluate_event(ev, state_path=state, now=1010.0), {"decision": "allow"})
            r3 = ae_gate.evaluate_event(ev, state_path=state, now=1020.0)
            self.assertEqual(r3["decision"], "deny")
            self.assertIn("ae_slice", r3["reason"])

            # Edit file -> mtime changes -> counter resets!
            target.write_text("def foo():\n    return 2\n", encoding="utf-8")
            st = target.stat()
            os.utime(target, (st.st_atime, st.st_mtime + 5.0))
            self.assertEqual(ae_gate.evaluate_event(ev, state_path=state, now=1030.0), {"decision": "allow"})

            # CLI stdio roundtrip via subprocess
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "ae_gate.py")],
                input=json.dumps({"tool_name": "run_command", "tool_input": {"CommandLine": "git status"}}),
                text=True,
                capture_output=True,
                check=True,
                env={**os.environ, "AE_GATE_STATE_FILE": str(state)},
            )
            self.assertEqual(json.loads(proc.stdout), {"decision": "allow"})

    def test_ae_init_enforce_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            repo = base / "repo"
            (fake_home / ".gemini" / "config").mkdir(parents=True)
            (fake_home / ".claude").mkdir(parents=True)
            repo.mkdir()

            # Pre-existing user hook in ~/.gemini/config/hooks.json
            g_hooks = fake_home / ".gemini" / "config" / "hooks.json"
            g_hooks.write_text(
                json.dumps({"hooks": {"PreToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "echo keep"}]}]}}),
                encoding="utf-8",
            )

            ae_init.run_init(repo, home=fake_home, runtimes=["gemini", "claude"], enforce=True, run_index=False)
            ae_init.run_init(repo, home=fake_home, runtimes=["gemini", "claude"], enforce=True, run_index=False)

            hooks_data = json.loads(g_hooks.read_text(encoding="utf-8"))
            pre_entries = hooks_data["hooks"]["PreToolUse"]
            self.assertEqual(len(pre_entries), 2)
            self.assertIn("echo keep", json.dumps(pre_entries))
            gate_entries = [e for e in pre_entries if "ae_gate.py" in json.dumps(e)]
            self.assertEqual(len(gate_entries), 1)
            self.assertEqual(gate_entries[0]["matcher"], ".*")

            claude_hooks = json.loads((repo / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
            self.assertEqual(len(claude_hooks["hooks"]["PreToolUse"]), 1)
            self.assertIn("ae_gate.py", json.dumps(claude_hooks["hooks"]["PreToolUse"]))

            mcp_data = json.loads((fake_home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertEqual(mcp_data["mcpServers"]["agent-efficiency"]["args"], ["mcp", "--profile", "core", "--output-format", "compact"])

            gemini_md = (fake_home / ".gemini" / "GEMINI.md").read_text(encoding="utf-8")
            self.assertEqual(gemini_md.count("<!-- agent-efficiency:start -->"), 1)
            self.assertIn("BATCH READS", gemini_md)


if __name__ == "__main__":
    unittest.main()
