"""End-to-end tests for the 7 IDE power features:
1. compact_run (log compression)
2. Zero-friction auto-checkpointing & hooks
3. Local IDE transcript telemetry auditor
4. diff-pack (budgeted git diff + symbols + callers)
5. Monorepo workspace aliases (tsconfig/package.json/go.mod) + symbol call-graph + tree-sitter hook
6. IDE runtime model presets (--runtime antigravity|claude|codex|gemini)
7. Auto .git/info/exclude (standard repos & worktrees)
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for rel in (
    "skills/local-context-index/scripts",
    "skills/adaptive-orchestration-handoff/scripts",
    "scripts",
):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

import agent_state  # noqa: E402
import compact_run  # noqa: E402
import context_index  # noqa: E402
import route_task  # noqa: E402
import setup_hooks  # noqa: E402
import transcript_audit  # noqa: E402


def _state_cli(*args: str) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        agent_state.main(list(args))
    return buf.getvalue().strip()


class TestIDEPowerFeatures(unittest.TestCase):
    def test_1_compact_run_compresses_noisy_failing_and_passing_logs(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            # Generate noisy failing test script (>150 lines + ANSI + repeated lines + secret + AssertionError)
            noisy_script = repo / "run_tests.py"
            noisy_script.write_text(
                "import sys\n"
                "for i in range(120):\n"
                "    print(f'\\x1b[32m✓ test_passing_case_{i} ... ok\\x1b[0m')\n"
                "for _ in range(25):\n"
                "    print('DEBUG: noisy repeated heartbeat line')\n"
                "print('token=sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345')\n"
                "print('======================================================================')\n"
                "print('FAIL: test_refresh_rotation (tests.test_auth.TestAuth)')\n"
                "print('Traceback (most recent call last):')\n"
                "print('  File \"src/auth.py\", line 42, in rotate_token')\n"
                "print('AssertionError: expected revoked=True got False')\n"
                "print('Ran 121 tests in 0.42s')\n"
                "print('FAILED (failures=1)')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            res = compact_run.run_compact(repo, [sys.executable, str(noisy_script)], budget_tokens=400)
            self.assertEqual(res["exit_code"], 1)
            self.assertLessEqual(res["compact_tokens_est"], 400)
            self.assertGreaterEqual(res["token_savings_pct"], 55.0)
            self.assertIn("AssertionError: expected revoked=True got False", res["output"])
            self.assertIn("FAIL: test_refresh_rotation", res["output"])
            self.assertNotIn("sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ", res["output"])
            self.assertIsNotNone(res["full_log"])
            self.assertTrue((repo / res["full_log"]).is_file())

            # Passing noisy run
            pass_script = repo / "pass_tests.py"
            pass_script.write_text(
                "for i in range(150): print(f'test_{i} ... ok')\nprint('Ran 150 tests in 0.20s')\nprint('OK')\n",
                encoding="utf-8",
            )
            res_ok = compact_run.run_compact(repo, [sys.executable, str(pass_script)], budget_tokens=200)
            self.assertEqual(res_ok["exit_code"], 0)
            self.assertLessEqual(res_ok["compact_tokens_est"], 200)
            self.assertIn("Ran 150 tests", res_ok["output"])

    def test_2_and_7_auto_git_exclude_and_zero_friction_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "proj"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "app.py").write_text("def verify(x):\n    return x > 0\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            # Hook-mode checkpoint on clean uninitialized repo MUST stay silent and create nothing
            out_clean = _state_cli("checkpoint", str(repo), "--hook-format", "gemini")
            self.assertEqual(json.loads(out_clean), {})
            self.assertFalse((repo / ".agent-state").exists())

            # Index + init auto-exclude .agent-index/ and .agent-state/ in .git/info/exclude -> git status stays clean!
            idx = context_index.index(repo)
            self.assertTrue(idx["git_excluded"])
            _state_cli("init", str(repo))
            excl_txt = (repo / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertIn(".agent-index/", excl_txt)
            self.assertIn(".agent-state/", excl_txt)
            gs = subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True)
            self.assertEqual(gs.stdout.strip(), "")
            self.assertFalse((repo / ".gitignore").exists())

            # Modify file WITHOUT formal `start` -> checkpoint captures it and `brief` surfaces it!
            (repo / "app.py").write_text("def verify(x):\n    return x >= 0\n", encoding="utf-8")
            cp_out = json.loads(_state_cli("checkpoint", str(repo), "--note", "Adjusted boundary condition", "--cmd", "pytest", "--exit-code", "0"))
            self.assertTrue(cp_out["checkpointed"])
            self.assertTrue((repo / ".agent-state" / "CHECKPOINT.md").is_file())
            brief_cp = json.loads(_state_cli("brief", str(repo), "--format", "json"))
            self.assertTrue(brief_cp["has_checkpoint"])
            self.assertIn("Adjusted boundary condition", brief_cp["markdown"])
            self.assertIn("app.py", brief_cp["markdown"])

            # Runtime hooks include PreCompact/Stop (Claude) and PreCompress/AfterAgent (Gemini)
            c_hooks = setup_hooks.generate_runtime_hooks("claude", repo)["config"]["hooks"]
            self.assertIn("PreCompact", c_hooks)
            self.assertIn("Stop", c_hooks)
            g_hooks = setup_hooks.generate_runtime_hooks("gemini", repo)["config"]["hooks"]
            self.assertIn("PreCompress", g_hooks)
            self.assertIn("AfterAgent", g_hooks)
            r_g = subprocess.run(g_hooks["PreCompress"][0]["hooks"][0]["command"], shell=True, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(r_g.stdout), {})

    def test_3_transcript_audit_parses_claude_and_antigravity_logs(self):
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            claude_log = log_dir / "session_claude.jsonl"
            big_shell = "FAIL line\n" * 600 + "secret=sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345\n"
            records = [
                {"message": {"role": "assistant", "usage": {"input_tokens": 2000, "cache_read_input_tokens": 8000, "output_tokens": 400}, "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "/work/src/auth.py"}}]}},
                {"message": {"role": "user", "content": [{"type": "tool_result", "tool_name": "Read", "content": "def a(): pass\n" * 100}]}},
                {"message": {"role": "assistant", "usage": {"input_tokens": 1000, "cache_read_input_tokens": 9000, "output_tokens": 300}, "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "/work/src/auth.py"}}]}},
                {"step_index": 4, "type": "planner_response", "input_tokens": 5000, "cache_read_tokens": 4000, "output_tokens": 200, "tool_calls": [{"name": "read_file", "args": {"Path": "/work/src/auth.py"}}]},
                {"tool": "run_command", "arguments": {"CommandLine": "pytest"}, "output": big_shell},
            ]
            claude_log.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            rep = transcript_audit.audit_sessions(source="path", explicit_path=claude_log)
            self.assertEqual(rep["sessions_analyzed"], 1)
            # 10k + 10k + (5k uncached + 4k cache_read = 9k) = 29,000 total input tokens; 21,000 cache_read
            self.assertEqual(rep["totals"]["api_input_tokens"], 29000)
            self.assertEqual(rep["totals"]["api_cache_read_tokens"], 21000)
            self.assertLessEqual(rep["totals"]["overall_cache_hit_rate_pct"], 100.0)
            s0 = rep["sessions"][0]
            self.assertTrue(any(r["path"] == "/work/src/auth.py" and r["reads"] == 3 for r in s0["repeated_file_reads"]))
            self.assertTrue(any("context_index.py run" in rec for rec in rep["recommendations"]))
            self.assertNotIn("sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ", json.dumps(rep))

    def test_4_and_5_monorepo_workspaces_callgraph_and_diff_pack(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)

            # 1) TypeScript tsconfig.json with JSONC comments + @/* alias + @acme/shared workspace
            (repo / "tsconfig.json").write_text(
                '{\n  // JSONC comment\n  "compilerOptions": {\n    "baseUrl": ".",\n    "paths": {\n      "@/*": ["apps/web/src/*"],\n    },\n  }\n}\n',
                encoding="utf-8",
            )
            (repo / "packages" / "shared" / "src").mkdir(parents=True)
            (repo / "packages" / "shared" / "package.json").write_text('{"name": "@acme/shared", "main": "src/index.ts"}\n', encoding="utf-8")
            (repo / "packages" / "shared" / "src" / "index.ts").write_text(
                "export function formatToken(t: string): string {\n  return t.trim();\n}\n",
                encoding="utf-8",
            )
            (repo / "apps" / "web" / "src" / "utils").mkdir(parents=True)
            (repo / "apps" / "web" / "src" / "utils" / "session.ts").write_text(
                "import { formatToken } from '@acme/shared';\nexport function cleanSession(t: string): string {\n  return formatToken(t);\n}\n",
                encoding="utf-8",
            )
            (repo / "apps" / "web" / "src" / "App.tsx").write_text(
                "import { cleanSession } from '@/utils/session';\nexport function renderApp(tok: string): string {\n  return cleanSession(tok);\n}\n",
                encoding="utf-8",
            )

            # 2) Go module imports via go.mod
            (repo / "go.mod").write_text("module github.com/acme/demo\n\ngo 1.22\n", encoding="utf-8")
            (repo / "internal" / "auth").mkdir(parents=True)
            (repo / "internal" / "auth" / "verify.go").write_text(
                'package auth\nfunc VerifyToken(t string) bool {\n    return len(t) > 0\n}\n',
                encoding="utf-8",
            )
            (repo / "cmd").mkdir()
            (repo / "cmd" / "main.go").write_text(
                'package main\nimport "github.com/acme/demo/internal/auth"\nfunc main() {\n    auth.VerifyToken("abc")\n}\n',
                encoding="utf-8",
            )

            # 3) Python cross-file call graph for diff-pack
            (repo / "pypkg").mkdir()
            (repo / "pypkg" / "core.py").write_text("def compute_hash(val: str) -> str:\n    return val.strip()\n", encoding="utf-8")
            (repo / "pypkg" / "api.py").write_text(
                "from pypkg.core import compute_hash\n\ndef handle_login(raw: str) -> str:\n    return compute_hash(raw)\n",
                encoding="utf-8",
            )

            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            idx = context_index.index(repo)
            self.assertGreater(idx["resolved_calls"], 0)
            st = context_index.status(repo)
            self.assertEqual(st["schema_version"], 6)
            self.assertIn(st["parser_backend"], ("stdlib", "tree-sitter"))

            # Verify tsconfig `@/*`, workspace `@acme/shared`, and `go.mod` module imports all resolved!
            deps_app = context_index.file_deps(repo, "apps/web/src/App.tsx")
            self.assertTrue(any(i["path"] == "apps/web/src/utils/session.ts" and i["resolved"] for i in deps_app["imports"]))
            deps_sess = context_index.file_deps(repo, "apps/web/src/utils/session.ts")
            self.assertTrue(any(i["path"] == "packages/shared/src/index.ts" and i["resolved"] for i in deps_sess["imports"]))
            deps_go = context_index.file_deps(repo, "cmd/main.go")
            self.assertTrue(any(i["path"] == "internal/auth/verify.go" and i["resolved"] for i in deps_go["imports"]))

            # Verify symbol-level callgraph across Python AND TypeScript!
            cg_ts = context_index.call_graph(repo, "formatToken", direction="callers", depth=2)
            caller_syms_ts = {c["caller_symbol"] for c in cg_ts["callers"]}
            self.assertIn("cleanSession", caller_syms_ts)
            self.assertIn("renderApp", caller_syms_ts)

            cg_py = context_index.call_graph(repo, "compute_hash", direction="callers", depth=1)
            self.assertTrue(any(c["caller_symbol"] == "handle_login" for c in cg_py["callers"]))

            # Modify pypkg/core.py and verify diff-pack includes diff hunk + affected symbol + caller within budget!
            (repo / "pypkg" / "core.py").write_text("def compute_hash(val: str) -> str:\n    return val.strip().lower()\n", encoding="utf-8")
            dp = context_index.diff_pack(repo, base="HEAD", budget_tokens=1000)
            md = context_index._format_compact_diff_pack(dp)
            self.assertLessEqual(context_index.estimate_tokens(md), 1000)
            self.assertIn("compute_hash", md)
            self.assertIn("handle_login", md)
            self.assertIn(".lower()", md)

    def test_6_ide_runtime_presets_in_route_task(self):
        cfg = route_task.load_config()
        old = {k: os.environ.pop(k, None) for k in ("AGENT_MODEL_FAST", "AGENT_MODEL_BALANCED", "AGENT_MODEL_REASONING", "AGENT_EFFICIENCY_RUNTIME")}
        try:
            d_ag_low = route_task.choose("Fix typo in readme", "auto", "low", cfg, phase="docs", runtime="antigravity")
            d_ag_med = route_task.choose("Add pagination param", "auto", "medium", cfg, phase="implement", runtime="antigravity")
            d_ag_hi = route_task.choose("Audit auth security", "auto", "high", cfg, runtime="antigravity")
            self.assertEqual(d_ag_low["resolved_model"], "flash_lite")
            self.assertEqual(d_ag_med["resolved_model"], "flash")
            self.assertEqual(d_ag_hi["resolved_model"], "pro")

            d_cl = route_task.choose("Audit auth security", "auto", "high", cfg, runtime="claude")
            self.assertEqual(d_cl["resolved_model"], "opus")

            cm = route_task.check_models(cfg, runtime="claude")
            self.assertTrue(cm["all_primary_configured"])
            self.assertEqual(cm["aliases"]["fast"]["model"], "haiku")
            self.assertEqual(cm["aliases"]["balanced"]["model"], "sonnet")
            self.assertEqual(cm["aliases"]["reasoning"]["model"], "opus")
        finally:
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v

    def test_mcp_exposes_all_37_tools_and_executes_5_new_tools(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "a.py").write_text("def helper(): return 1\ndef caller(): return helper()\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            (repo / "a.py").write_text("def helper(): return 2\ndef caller(): return helper()\n", encoding="utf-8")

            proc = subprocess.Popen([sys.executable, str(ROOT / "mcp" / "server.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert proc.stdin and proc.stdout

            def call(rid, method, params):
                proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n").encode("utf-8"))
                proc.stdin.flush()
                return json.loads(proc.stdout.readline().decode("utf-8"))

            try:
                tl = call(1, "tools/list", {})
                names = {t["name"] for t in tl["result"]["tools"]}
                self.assertEqual(len(names), 40)
                for req in ("ae_inspect", "ae_callgraph", "ae_diff_pack", "ae_trace_pack", "ae_tests_for", "ae_run_compact", "ae_checkpoint", "ae_audit_sessions"):
                    self.assertIn(req, names)

                self.assertFalse(call(2, "tools/call", {"name": "ae_index", "arguments": {"repo": str(repo)}})["result"]["isError"])
                cg = call(3, "tools/call", {"name": "ae_callgraph", "arguments": {"repo": str(repo), "symbol": "helper"}})
                self.assertFalse(cg["result"]["isError"])
                self.assertGreaterEqual(json.loads(cg["result"]["content"][0]["text"])["callers_count"], 1)

                dp = call(4, "tools/call", {"name": "ae_diff_pack", "arguments": {"repo": str(repo), "budget_tokens": 800}})
                self.assertFalse(dp["result"]["isError"])

                rc = call(5, "tools/call", {"name": "ae_run_compact", "arguments": {"repo": str(repo), "command": f"{sys.executable} -c \"print('OK')\""}})
                self.assertFalse(rc["result"]["isError"])
                self.assertEqual(json.loads(rc["result"]["content"][0]["text"])["exit_code"], 0)

                cp = call(6, "tools/call", {"name": "ae_checkpoint", "arguments": {"repo": str(repo), "note": "MCP cp"}})
                self.assertFalse(cp["result"]["isError"])

                rt = call(7, "tools/call", {"name": "ae_route_task", "arguments": {"task": "Audit auth", "risk": "high", "runtime": "antigravity"}})
                self.assertEqual(json.loads(rt["result"]["content"][0]["text"])["resolved_model"], "pro")

                au = call(8, "tools/call", {"name": "ae_audit_sessions", "arguments": {"source": "path", "path": str(repo)}})
                self.assertFalse(au["result"]["isError"])
            finally:
                proc.stdin.close()
                proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
