"""Tests for production-readiness upgrades:
1. Real SessionStart hooks calling `session-start --auto-index` (Claude + Gemini) & silent empty-dir behavior
2. `ae doctor`: Top-10 heaviest skills with paths, safe `--prune` / `--restore` archive workflow, zero ASCII box overflow
3. `ae audit`: token-weighted cache-hit trend, unique vs repeat read counts, zero ASCII box overflow
4. `ae install-status` / `ae status --setup`, `ae uninstall` (non-destructive user-rule/hook preservation + `--purge-repo-state`), `SECURITY.md`, `CHANGELOG.md`, `release.yml`
5. Semantic code resolution: explicit `resolution_mode` labels + optional stdio LSP bridge (`idx_lsp.py` / `callgraph --lsp`)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _rel in (
    "skills/local-context-index/scripts",
    "skills/adaptive-orchestration-handoff/scripts",
    "scripts",
):
    _p = str(ROOT / _rel)
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ae_init  # noqa: E402
import ae_manage  # noqa: E402
import context_doctor  # noqa: E402
import context_index  # noqa: E402
import idx_lsp  # noqa: E402
import setup_hooks  # noqa: E402
import transcript_audit  # noqa: E402


class TestProductionReadiness(unittest.TestCase):
    def _assert_box_aligned(self, card: str) -> None:
        box_lines = [ln for ln in card.splitlines() if ln.startswith(("┌", "├", "│", "└"))]
        self.assertTrue(box_lines, "Expected ASCII box lines")
        widths = {len(ln) for ln in box_lines}
        self.assertEqual(len(widths), 1, f"ASCII box width mismatch across lines: {widths}\n{card}")

    def test_1_session_start_hooks_inject_ae_resume_automatically(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "service.py").write_text("def handle():\n    return 'ok'\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: bootstrap service"], cwd=repo, check=True)

            # Claude & Gemini SessionStart commands invoke `session-start --auto-index`
            for client in ("claude", "gemini"):
                cfg = setup_hooks.generate_runtime_hooks(client, repo)["config"]["hooks"]
                cmd = cfg["SessionStart"][0]["hooks"][0]["command"]
                self.assertIn("session-start", cmd)
                self.assertIn("--auto-index", cmd)
                proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, encoding="utf-8", check=True)
                payload = json.loads(proc.stdout)
                self.assertIn("hookSpecificOutput", payload)
                ctx = payload["hookSpecificOutput"]["additionalContext"]
                self.assertIn("feat: bootstrap service", ctx)
                self.assertIn("Project Map", ctx)

            # Empty non-git uninitialized dir emits `{}` cleanly
            empty_dir = base / "empty_scratch"
            empty_dir.mkdir()
            r_empty = subprocess.run(
                [sys.executable, str(ROOT / "skills/adaptive-orchestration-handoff/scripts/agent_state.py"), "session-start", str(empty_dir), "--format", "claude-hook"],
                capture_output=True, text=True, encoding="utf-8", check=True,
            )
            self.assertEqual(json.loads(r_empty.stdout), {})

    def test_2_doctor_top10_skills_prune_restore_and_no_box_overflow(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            repo = base / "very-long-enterprise-repository-name-that-used-to-overflow"
            (fake_home / ".claude" / "skills").mkdir(parents=True)
            repo.mkdir()

            # Install 1 protected AE skill + 12 heavy third-party skills
            ae_sk = fake_home / ".claude" / "skills" / "local-context-index"
            ae_sk.mkdir()
            (ae_sk / "SKILL.md").write_text("---\nname: local-context-index\ndescription: Use when slicing code.\n---\n", encoding="utf-8")

            for i in range(12):
                sk = fake_home / ".claude" / "skills" / f"heavy-skill-{i:02d}"
                sk.mkdir()
                desc = f"Use when automating verbose workflow {i} " + ("extra detail " * (i + 2))
                (sk / "SKILL.md").write_text(f"---\nname: heavy-skill-{i:02d}\ndescription: {desc}\n---\n# S\n", encoding="utf-8")

            rep = context_doctor.run_doctor(repo, home=fake_home, include_global=True)
            heaviest = rep["skills"]["heaviest_skills"]
            self.assertEqual(len(heaviest), 10)
            self.assertEqual(heaviest[0]["name"], "heavy-skill-11")
            self.assertIn("heavy-skill-11/SKILL.md", heaviest[0]["display_path"])

            card = context_doctor.format_doctor_card(rep)
            self._assert_box_aligned(card)
            self.assertIn("Top 10 Skill Token Consumers", card)
            self.assertIn("heavy-skill-11", card)
            self.assertIn("~/.claude/skills/heavy-skill-11/SKILL.md", card)

            compact = context_doctor.format_doctor_compact(rep)
            self.assertIn("Top Skill Token Consumers", compact)
            self.assertIn("heavy-skill-11", compact)

            # Dry-run prune leaves all skills untouched
            dry = context_doctor.prune_skills(home=fake_home, top_n=3, apply=False)
            self.assertFalse(dry["apply"])
            self.assertEqual(dry["selected_skills"], 3)
            self.assertTrue((fake_home / ".claude" / "skills" / "heavy-skill-11").is_dir())

            # Apply prune archives top-3 non-AE skills (never AE skills!)
            applied = context_doctor.prune_skills(home=fake_home, top_n=3, apply=True)
            self.assertTrue(applied["apply"])
            self.assertEqual(applied["directories_affected"], 3)
            self.assertFalse((fake_home / ".claude" / "skills" / "heavy-skill-11").exists())
            self.assertTrue((fake_home / ".agent-efficiency" / "archived-skills" / "claude" / "heavy-skill-11").is_dir())
            self.assertTrue(ae_sk.is_dir())

            # Restore archived skill cleanly
            rest = context_doctor.prune_skills(home=fake_home, restore=["heavy-skill-11"], apply=True)
            self.assertEqual(rest["count"], 1)
            self.assertTrue((fake_home / ".claude" / "skills" / "heavy-skill-11").is_dir())

    def test_3_audit_weighted_cache_trend_unique_reads_and_box_alignment(self):
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            # Older window: small 1k session @ 0% cache + huge 99k session @ 90% cache -> weighted = 89.1% (NOT 45%!)
            s1 = log_dir / "01_old_small.jsonl"
            s2 = log_dir / "02_old_big.jsonl"
            s3 = log_dir / "03_new_a.jsonl"
            s4 = log_dir / "04_new_b.jsonl"

            s1.write_text(
                json.dumps({"model": "claude-sonnet-4", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 50, "tool_calls": [{"name": "Read", "args": {"file_path": "/repo/a.py"}}]}) + "\n",
                encoding="utf-8",
            )
            s2.write_text(
                json.dumps({"model": "claude-sonnet-4", "input_tokens": 10000, "cache_read_tokens": 90000, "output_tokens": 200, "tool_calls": [{"name": "Read", "args": {"file_path": "/repo/a.py"}}]}) + "\n"
                + json.dumps({"tool": "Read", "output": "x=1\n" * 100}) + "\n"
                + json.dumps({"tool_calls": [{"name": "Read", "args": {"file_path": "/repo/a.py"}}]}) + "\n"
                + json.dumps({"tool": "Read", "output": "x=1\n" * 100}) + "\n"
                + json.dumps({"tool_calls": [{"name": "Read", "args": {"file_path": "/repo/b.py"}}]}) + "\n"
                + json.dumps({"tool": "Read", "output": "y=2\n" * 50}) + "\n",
                encoding="utf-8",
            )
            s3.write_text(
                json.dumps({"model": "claude-sonnet-4", "input_tokens": 5000, "cache_read_tokens": 95000, "output_tokens": 100}) + "\n",
                encoding="utf-8",
            )
            s4.write_text(
                json.dumps({"model": "claude-sonnet-4", "input_tokens": 500, "cache_read_tokens": 4500, "output_tokens": 50}) + "\n",
                encoding="utf-8",
            )
            now = time.time()
            for idx, p in enumerate((s1, s2, s3, s4)):
                t = now - (4 - idx) * 600
                os.utime(p, (t, t))

            rep = transcript_audit.audit_sessions(source="path", explicit_path=log_dir, limit=6)
            tr = rep["trend"]
            self.assertEqual(tr["cache_hit_basis"], "token_weighted")
            # Older weighted: 90,000 / 101,000 = 89.11% (NOT unweighted avg 44.55%!)
            self.assertGreater(tr["metrics"]["avg_cache_hit_rate_pct"]["before"], 85.0)
            self.assertGreater(tr["metrics"]["avg_cache_hit_rate_pct"]["after"], 94.0)
            # Unique vs total vs repeated reads tracked explicitly
            self.assertEqual(rep["totals"]["unique_files_read"], 3)
            self.assertEqual(rep["totals"]["total_read_calls"], 4)
            self.assertEqual(rep["totals"]["repeated_files_count"], 1)

            card = transcript_audit.format_card_audit(rep)
            self._assert_box_aligned(card)
            self.assertIn("Tool Outputs (raw)", card)
            self.assertIn("cumul. in", card)
            self.assertIn("Cache (wtd)", card)

    def test_4_install_status_uninstall_rollback_and_trust_docs(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".cursor").mkdir(parents=True)

            repo = base / "demo-rollback-repo-with-long-name"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "app.py").write_text("def ok(): return True\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            # Seed pre-existing user files that uninstall MUST preserve!
            user_rules = fake_home / ".claude" / "CLAUDE.md"
            user_rules.write_text("# My Personal Rules\n- Keep functions pure.\n", encoding="utf-8")
            claude_cfg = repo / ".claude" / "settings.local.json"
            claude_cfg.parent.mkdir(parents=True)
            claude_cfg.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo keep-user-hook"}]}]}}), encoding="utf-8")
            user_git_hook = repo / ".git" / "hooks" / "post-commit"
            user_git_hook.parent.mkdir(parents=True, exist_ok=True)
            user_git_hook.write_text("#!/bin/sh\necho user-post-commit\n", encoding="utf-8")

            ae_init.run_init(
                repo,
                home=fake_home,
                profile="ide",
                setup_runtime_hooks=True,
                setup_git_hooks=True,
                install_mcp=True,
                mcp_profile="core",
            )
            # Also save MCP config into repo/.mcp.json to test cleanup
            (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"agent-efficiency": {"command": "python3", "args": ["server.py", "--profile", "core"]}, "other": {"command": "npx", "args": ["x"]}}}), encoding="utf-8")

            st = ae_manage.collect_install_status(repo, home=fake_home)
            self.assertIsNotNone(st["cli"]["installed_user_bin"])
            self.assertIsNotNone(st["cli"]["standalone_manage"])
            self.assertEqual(st["runtime_hooks"][0]["session_start_target"], "session-start (ae resume)")
            self.assertEqual(len(st["git_hooks_active"]), 3)
            self.assertEqual(st["mcp_configs"][0]["profile"], "core")
            status_card = ae_manage.format_status_card(st)
            self._assert_box_aligned(status_card)

            # Test standalone installed CLI `ae status --setup` and `ae uninstall --dry-run`!
            cli_bin = fake_home / ".local" / "bin" / "ae"
            ae_cmd = [sys.executable, str(cli_bin)] if os.name == "nt" else [str(cli_bin)]
            r_st = subprocess.run([*ae_cmd, "-C", str(repo), "status", "--setup", "--home", str(fake_home), "--format", "json"], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(r_st.stdout)["mcp_configs"][0]["profile"], "core")

            dry = ae_manage.run_uninstall(repo, home=fake_home, purge_repo_state=True, dry_run=True)
            self.assertTrue(dry["dry_run"])
            self.assertGreater(dry["actions_count"], 5)
            self.assertTrue(cli_bin.is_file())

            # Full rollback via `ae uninstall --purge-repo-state`
            un = ae_manage.run_uninstall(repo, home=fake_home, purge_repo_state=True, dry_run=False)
            self.assertFalse(un["dry_run"])
            self.assertFalse(cli_bin.exists())
            self.assertFalse((fake_home / ".claude" / "skills" / "local-context-index").exists())
            self.assertFalse((fake_home / ".cursor" / "rules" / "agent-efficiency.mdc").exists())
            self.assertFalse((repo / ".agent-index").exists())
            # User content 100% preserved!
            self.assertIn("# My Personal Rules", user_rules.read_text(encoding="utf-8"))
            self.assertNotIn("agent-efficiency:start", user_rules.read_text(encoding="utf-8"))
            self.assertIn("echo keep-user-hook", claude_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("agent_state.py", claude_cfg.read_text(encoding="utf-8"))
            self.assertIn("echo user-post-commit", user_git_hook.read_text(encoding="utf-8"))
            self.assertNotIn("AgentEfficiency", user_git_hook.read_text(encoding="utf-8"))
            mcp_after = json.loads((repo / ".mcp.json").read_text(encoding="utf-8"))
            self.assertIn("other", mcp_after["mcpServers"])
            self.assertNotIn("agent-efficiency", mcp_after["mcpServers"])

            # Trust & distribution files present
            self.assertTrue((ROOT / "SECURITY.md").is_file())
            self.assertTrue((ROOT / "CHANGELOG.md").is_file())
            self.assertTrue((ROOT / ".github" / "workflows" / "release.yml").is_file())

    def test_5_honest_callgraph_resolution_mode_and_lsp_stdio_bridge(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "token.ts").write_text(
                "export interface Verifier { check(t: string): boolean; }\n"
                "export function verifyToken(t: string): boolean {\n"
                "  return t.length > 0;\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "src" / "handler.ts").write_text(
                "import { verifyToken } from './token';\n"
                "export function handleAuth(t: string): boolean {\n"
                "  return verifyToken(t);\n"
                "}\n",
                encoding="utf-8",
            )
            context_index.index(repo)

            # Default callgraph distinguishes syntax/name-matching from type-checked LSP!
            cg_default = context_index.call_graph(repo, "verifyToken", direction="callers")
            self.assertIn(cg_default["resolution_mode"], ("ast-syntax-name-matched", "heuristic-regex-name-matched"))
            compact_default = context_index._format_compact_callgraph(cg_default)
            self.assertIn("not type-checked", compact_default)

            # Mock stdio LSP server verifying full `initialize -> didOpen -> references -> shutdown -> exit` JSON-RPC roundtrip
            mock_lsp = repo / "mock_lsp.py"
            handler_uri = (repo / "src" / "handler.ts").resolve().as_uri()
            mock_lsp.write_text(
                "import json, sys\n"
                "def read_msg():\n"
                "    hdr = {}\n"
                "    while True:\n"
                "        ln = sys.stdin.buffer.readline()\n"
                "        if not ln: return None\n"
                "        s = ln.decode('ascii', errors='replace').strip()\n"
                "        if not s:\n"
                "            if hdr: break\n"
                "            continue\n"
                "        k, v = s.split(':', 1)\n"
                "        hdr[k.strip().lower()] = v.strip()\n"
                "    return json.loads(sys.stdin.buffer.read(int(hdr['content-length'])).decode('utf-8'))\n"
                "def send_msg(obj):\n"
                "    b = json.dumps(obj).encode('utf-8')\n"
                "    sys.stdout.buffer.write(f'Content-Length: {len(b)}\\r\\n\\r\\n'.encode('ascii') + b)\n"
                "    sys.stdout.buffer.flush()\n"
                "while True:\n"
                "    msg = read_msg()\n"
                "    if msg is None: break\n"
                "    m = msg.get('method')\n"
                "    if m == 'initialize':\n"
                "        send_msg({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'capabilities': {'referencesProvider': True}}})\n"
                "    elif m == 'textDocument/references':\n"
                f"        send_msg({{'jsonrpc': '2.0', 'id': msg['id'], 'result': [{{'uri': {handler_uri!r}, 'range': {{'start': {{'line': 2, 'character': 9}}, 'end': {{'line': 2, 'character': 20}}}}}}]}})\n"
                "    elif m == 'shutdown':\n"
                "        send_msg({'jsonrpc': '2.0', 'id': msg['id'], 'result': None})\n"
                "    elif m == 'exit':\n"
                "        break\n",
                encoding="utf-8",
            )

            cg_lsp = context_index.call_graph(
                repo,
                "verifyToken",
                direction="callers",
                use_lsp=True,
                lsp_server_cmd=[sys.executable, str(mock_lsp)],
            )
            self.assertEqual(cg_lsp["analysis_confidence"], "lsp")
            self.assertEqual(cg_lsp["resolution_mode"], "type-checked-lsp")
            self.assertTrue(cg_lsp["lsp"]["used"])
            self.assertEqual(cg_lsp["callers"][0]["caller_path"], "src/handler.ts")
            self.assertEqual(cg_lsp["callers"][0]["line"], 3)
            self.assertEqual(cg_lsp["callers"][0]["caller_symbol"], "handleAuth")
            compact_lsp = context_index._format_compact_callgraph(cg_lsp)
            self.assertIn("type-checked semantic references", compact_lsp)

            # Graceful fallback when LSP server is unavailable
            cg_fb = context_index.call_graph(repo, "verifyToken", direction="callers", use_lsp=True, lsp_server_cmd=["nonexistent-lsp-binary-xyz"])
            self.assertIn(cg_fb["analysis_confidence"], ("ast", "heuristic"))
            self.assertFalse(cg_fb["lsp"]["used"])
            self.assertIn("LSP fallback", context_index._format_compact_callgraph(cg_fb))


if __name__ == "__main__":
    unittest.main()
