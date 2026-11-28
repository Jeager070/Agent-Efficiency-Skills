"""End-to-end tests for the adoption, DX & telemetry upgrades:
1. Persistent local savings tracker (`_ae_core.savings`) + `ae savings --statusline`
2. Non-blocking PreToolUse/BeforeTool hook (safe `hint` default, opt-in `rewrite` with strict pipe/interactive guards, duplicate full-read nudge)
3. Lean MCP server tool profiles (`core` 7 tools, `ide` 14 tools, `full` 39 tools) & default `core` config generation
4. Read-only Context Doctor (`context_doctor.py` / `ae doctor`) for rules/skills/MCP bloat, cache-busters & secret leaks
5. Visual shareable `ae audit` card & expanded client discovery (Cursor, OpenCode, Cline)
6. 1-command `ae init` wizard (multi-client auto-detect, Cursor `.mdc` frontmatter, hooks, git hooks, index, lean MCP), packaging & real-repo benchmark fidelity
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
for rel in (
    "skills/local-context-index/scripts",
    "skills/adaptive-orchestration-handoff/scripts",
    "scripts",
    "benchmarks",
):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

import ae_cli  # noqa: E402
import ae_init  # noqa: E402
import benchmark_efficiency  # noqa: E402
import compact_run  # noqa: E402
import context_doctor  # noqa: E402
import context_index  # noqa: E402
import pretool_hook  # noqa: E402
import setup_hooks  # noqa: E402
import transcript_audit  # noqa: E402
from _ae_core import savings  # noqa: E402


class TestSchlagerUpgrades(unittest.TestCase):
    def test_1_savings_tracker_and_statusline_without_double_counting(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "demo_repo"
            repo.mkdir()
            sfile = base / "savings.jsonl"
            (repo / "mod.py").write_text(
                "def target_fn(x: int) -> int:\n    return x * 2\n\n"
                + "\n".join(f"def filler_{i}(v):\n    return v + {i}\n" for i in range(45)),
                encoding="utf-8",
            )
            context_index.index(repo)

            old_env = os.environ.get("AGENT_EFFICIENCY_SAVINGS_FILE")
            os.environ["AGENT_EFFICIENCY_SAVINGS_FILE"] = str(sfile)
            try:
                context_index.file_outline(repo, "mod.py")
                context_index.slice_many(repo, ["mod.py:target_fn", "mod.py:1-5"])
                noisy = repo / "noisy.py"
                noisy.write_text("for i in range(120): print(f'✓ case_{i} ... ok')\nprint('Ran 120 tests')\nprint('OK')\n", encoding="utf-8")
                compact_run.run_compact(repo, [sys.executable, str(noisy)], budget_tokens=150)

                summ = savings.summarize_savings(days=7, savings_path=sfile)
                # Exactly 3 events (1 outline + 1 slice_many without double counting + 1 run)
                self.assertEqual(summ["events"], 3)
                self.assertGreater(summ["saved_tokens_est"], 500)
                self.assertGreater(summ["savings_pct"], 50.0)
                card = savings.format_savings_card(summ)
                self.assertIn("AgentEfficiency Savings Receipt", card)
                st_line = savings.format_statusline(summ)
                self.assertTrue(st_line.startswith("ae: -"))

                # CLI `ae savings --statusline` works end-to-end
                r_cli = subprocess.run(
                    [sys.executable, str(ROOT / "scripts" / "ae_cli.py"), "savings", "--statusline"],
                    capture_output=True, text=True, encoding="utf-8", check=True, env={**os.environ, "AGENT_EFFICIENCY_SAVINGS_FILE": str(sfile)},
                )
                self.assertIn("saved / 7d", r_cli.stdout)
            finally:
                if old_env is None:
                    os.environ.pop("AGENT_EFFICIENCY_SAVINGS_FILE", None)
                else:
                    os.environ["AGENT_EFFICIENCY_SAVINGS_FILE"] = old_env

    def test_2_pretool_hook_hint_default_opt_in_rewrite_and_safety_guards(self):
        # Safety guards: simple commands allowed; pipes/redirects/chains/interactive/watch/complex-env REJECTED
        for safe_cmd in ("pytest -q", "python3 -m unittest discover -s tests", "CI=1 npm test", "cargo test --lib", "go test ./...", "npx vitest run"):
            self.assertTrue(pretool_hook.should_wrap_command(safe_cmd), f"Expected wrappable: {safe_cmd}")
        for unsafe_cmd in (
            "pytest | grep FAIL",
            "pytest > out.log",
            "pytest && echo done",
            "pytest $(cat targets.txt)",
            "pytest --pdb",
            "vitest --watch",
            "npm test -i",
            "jest -w",
            "ae run -- pytest -q",
            "ls -la",
            "git status",
            "FOO='a b' pytest",
            "A=1 B=2 C=3 pytest",
        ):
            self.assertFalse(pretool_hook.should_wrap_command(unsafe_cmd), f"Expected NOT wrappable: {unsafe_cmd}")

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            big_file = repo / "big.py"
            big_file.write_text("\n".join(f"def fn_{i}(): return {i} * 123456789" for i in range(200)) + "\n", encoding="utf-8")

            # Default mode="hint" NEVER mutates command!
            ev_bash = {"tool_name": "Bash", "tool_input": {"command": "pytest -q"}}
            resp_hint = pretool_hook.process_hook_event(ev_bash, client="claude", mode="hint", repo=repo, ae_bin="ae")
            out_hint = resp_hint["hookSpecificOutput"]
            self.assertEqual(out_hint["permissionDecision"], "allow")
            self.assertNotIn("updatedInput", out_hint)
            self.assertIn("ae run", out_hint["additionalContext"])

            # Opt-in mode="rewrite" transparently wraps simple test command
            resp_rw = pretool_hook.process_hook_event(ev_bash, client="claude", mode="rewrite", repo=repo, ae_bin="ae")
            out_rw = resp_rw["hookSpecificOutput"]
            self.assertEqual(out_rw["permissionDecision"], "allow")
            self.assertIn("ae ", out_rw["updatedInput"]["command"])
            self.assertIn("run --budget-tokens 800 -- pytest -q", out_rw["updatedInput"]["command"])

            # Gemini BeforeTool stays non-blocking JSON
            resp_gem = pretool_hook.process_hook_event(
                {"tool_name": "run_shell_command", "tool_input": {"command": "pytest -q"}},
                client="gemini", mode="hint", repo=repo, ae_bin="ae",
            )
            self.assertEqual(resp_gem["decision"], "allow")

            # Duplicate unchanged full-file read detector (isolated cache dir)
            cache_dir = repo / "_rcache"
            old_rc = os.environ.get("AGENT_EFFICIENCY_READ_CACHE_DIR")
            os.environ["AGENT_EFFICIENCY_READ_CACHE_DIR"] = str(cache_dir)
            try:
                ev_read = {"tool_name": "Read", "session_id": "s1", "tool_input": {"file_path": str(big_file)}}
                # 1st read -> silent {}
                self.assertEqual(pretool_hook.process_hook_event(ev_read, client="claude", repo=repo), {})
                # 2nd unchanged full read -> non-blocking nudge!
                r2 = pretool_hook.process_hook_event(ev_read, client="claude", repo=repo)
                self.assertEqual(r2["hookSpecificOutput"]["permissionDecision"], "allow")
                self.assertIn("already read unchanged", r2["hookSpecificOutput"]["additionalContext"])
                # Ranged read (`offset` + `limit`) -> NEVER nudges!
                ev_ranged = {"tool_name": "Read", "session_id": "s1", "tool_input": {"file_path": str(big_file), "offset": 10, "limit": 30}}
                self.assertEqual(pretool_hook.process_hook_event(ev_ranged, client="claude", repo=repo), {})
            finally:
                if old_rc is None:
                    os.environ.pop("AGENT_EFFICIENCY_READ_CACHE_DIR", None)
                else:
                    os.environ["AGENT_EFFICIENCY_READ_CACHE_DIR"] = old_rc

    def test_3_mcp_lean_core_ide_and_full_profiles(self):
        # CLI --list-tools shows profile + schema token reduction (>75% smaller in core vs full!)
        r_core = json.loads(subprocess.run([sys.executable, str(ROOT / "mcp" / "server.py"), "--profile", "core", "--list-tools"], capture_output=True, text=True, check=True).stdout)
        r_ide = json.loads(subprocess.run([sys.executable, str(ROOT / "mcp" / "server.py"), "--profile", "ide", "--list-tools"], capture_output=True, text=True, check=True).stdout)
        r_full = json.loads(subprocess.run([sys.executable, str(ROOT / "mcp" / "server.py"), "--profile", "full", "--list-tools"], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(r_core["tool_count"], 8)
        self.assertEqual(r_ide["tool_count"], 15)
        self.assertEqual(r_full["tool_count"], 40)
        self.assertLess(r_core["schema_tokens_est"], r_full["schema_tokens_est"] * 0.25)

        # Live JSON-RPC stdio roundtrip under `--profile core`
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "mcp" / "server.py"), "--profile", "core"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        assert proc.stdin and proc.stdout
        try:
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}) + "\n").encode("utf-8"))
            proc.stdin.flush()
            resp = json.loads(proc.stdout.readline().decode("utf-8"))
            names = [t["name"] for t in resp["result"]["tools"]]
            self.assertEqual(len(names), 8)
            self.assertIn("ae_inspect", names)
            self.assertIn("ae_slice", names)
            self.assertIn("ae_run_compact", names)
            self.assertNotIn("ae_cache_register", names)
        finally:
            proc.stdin.close()
            proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.wait(timeout=5)

        # setup_hooks.generate_mcp_config defaults to lean `core` profile; runtime hooks default to `hint`
        mcfg = setup_hooks.generate_mcp_config("claude")
        self.assertEqual(mcfg["profile"], "core")
        self.assertIn("--profile", mcfg["mcpServers"]["agent-efficiency"]["args"])
        self.assertIn("core", mcfg["mcpServers"]["agent-efficiency"]["args"])

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            ch_hint = setup_hooks.generate_runtime_hooks("claude", repo)["config"]["hooks"]
            self.assertIn("PreToolUse", ch_hint)
            self.assertIn("--mode hint", ch_hint["PreToolUse"][0]["hooks"][0]["command"])
            ch_rw = setup_hooks.generate_runtime_hooks("claude", repo, auto_wrap=True)["config"]["hooks"]
            self.assertIn("--mode rewrite", ch_rw["PreToolUse"][0]["hooks"][0]["command"])

    def test_4_context_doctor_detects_bloat_mcp_full_cache_busters_and_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            repo = base / "repo"
            fake_home.mkdir()
            repo.mkdir()
            # Create 20 TS files so repo triggers missing-index & tree-sitter hints
            (repo / "src").mkdir()
            for i in range(20):
                (repo / "src" / f"mod_{i}.ts").write_text(f"export function f{i}() {{ return {i}; }}\n", encoding="utf-8")
            # CLAUDE.md with a UUID cache-buster AND a hardcoded secret literal
            secret_tok = "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
            (repo / "CLAUDE.md").write_text(
                f"# Rules\nSession UUID: 123e4567-e89b-12d3-a456-426614174000\nAPI_KEY={secret_tok}\n"
                + ("- Always write concise tests.\n" * 120),
                encoding="utf-8",
            )
            # .mcp.json configuring agent-efficiency in heavy `full` mode + extra servers
            (repo / ".mcp.json").write_text(
                json.dumps({
                    "mcpServers": {
                        "agent-efficiency": {"command": "python3", "args": ["mcp/server.py"]},
                        "github": {"command": "npx", "args": ["github-mcp"]},
                        "postgres": {"command": "npx", "args": ["pg-mcp"]},
                    }
                }),
                encoding="utf-8",
            )
            # Installed skill in fake_home
            sk = fake_home / ".claude" / "skills" / "demo-skill"
            sk.mkdir(parents=True)
            (sk / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Use when testing doctor overhead.\n---\n# Demo\n", encoding="utf-8")

            rep = context_doctor.run_doctor(repo, home=fake_home, include_global=True)
            self.assertLess(rep["health_score"], 75)
            self.assertTrue(rep["mcp"]["ae_full_profile_detected"])
            self.assertGreater(rep["always_on_tokens_per_turn"]["total"], 4500)
            areas = {f["area"] for f in rep["findings"]}
            self.assertIn("secrets", areas)
            self.assertIn("prompt-cache", areas)
            self.assertIn("mcp", areas)
            self.assertIn("index", areas)
            # Never leak raw secret into doctor output!
            card = context_doctor.format_doctor_card(rep)
            self.assertNotIn(secret_tok, json.dumps(rep))
            self.assertNotIn(secret_tok, card)
            self.assertIn("AgentEfficiency Doctor", card)
            self.assertIn("--profile core", card)

    def test_5_visual_audit_card_and_expanded_client_specs(self):
        for client in ("cursor", "opencode", "cline", "claude", "antigravity", "codex", "gemini"):
            self.assertIn(client, transcript_audit._DISCOVERY_SPECS)

        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            old_p = log_dir / "01.jsonl"
            new_p = log_dir / "02.jsonl"
            old_p.write_text(
                json.dumps({"model": "claude-sonnet-4", "input_tokens": 15000, "cache_read_tokens": 5000, "output_tokens": 800, "tool_calls": [{"name": "Read", "args": {"file_path": "/work/app.py"}}]}) + "\n"
                + json.dumps({"tool": "Read", "output": "x = 1\n" * 400}) + "\n"
                + json.dumps({"model": "claude-sonnet-4", "input_tokens": 15000, "cache_read_tokens": 5000, "output_tokens": 800, "tool_calls": [{"name": "Read", "args": {"file_path": "/work/app.py"}}]}) + "\n"
                + json.dumps({"tool": "Read", "output": "x = 1\n" * 400}) + "\n"
                + json.dumps({"tool": "Bash", "output": "PASS\n" * 600}) + "\n",
                encoding="utf-8",
            )
            t0 = time.time() - 7200
            os.utime(old_p, (t0, t0))
            new_p.write_text(
                json.dumps({"model": "claude-sonnet-4", "input_tokens": 2000, "cache_read_tokens": 18000, "output_tokens": 400}) + "\n"
                + json.dumps({"tool": "Bash", "output": "OK 50 passed\n"}) + "\n",
                encoding="utf-8",
            )

            rep = transcript_audit.audit_sessions(source="path", explicit_path=log_dir, limit=6)
            card = transcript_audit.format_card_audit(rep)
            self.assertIn("AgentEfficiency Session Audit", card)
            self.assertIn("Cache Hit", card)
            self.assertIn("Top Repeated File Reads", card)
            self.assertIn("Trend", card)
            self.assertIn("ae init", card)

            # `ae audit` CLI defaults to visual card format
            r_cli = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "ae_cli.py"), "audit", "--source", "path", "--path", str(log_dir)],
                capture_output=True, text=True, encoding="utf-8", check=True,
            )
            self.assertIn("┌──", r_cli.stdout)
            self.assertIn("AgentEfficiency Session Audit", r_cli.stdout)

    def test_6_ae_init_multi_client_cursor_mdc_packaging_and_real_benchmark(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / "home"
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".cursor").mkdir(parents=True)
            (fake_home / ".codex").mkdir(parents=True)

            repo = base / "my_proj"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "app.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            res = ae_init.run_init(
                repo,
                home=fake_home,
                profile="ide",
                setup_runtime_hooks=True,
                auto_wrap=False,
                setup_git_hooks=True,
                install_mcp=True,
                mcp_profile="core",
            )
            self.assertEqual(res["runtimes"], ["claude", "codex", "cursor"])
            self.assertTrue((fake_home / ".claude" / "skills" / "local-context-index" / "SKILL.md").is_file())
            self.assertTrue((fake_home / ".cursor" / "skills" / "local-context-index" / "SKILL.md").is_file())
            self.assertTrue((fake_home / ".codex" / "skills" / "adaptive-orchestration-handoff" / "SKILL.md").is_file())
            # Cursor rules get valid `.mdc` frontmatter!
            mdc = (fake_home / ".cursor" / "rules" / "agent-efficiency.mdc").read_text(encoding="utf-8")
            self.assertIn("alwaysApply: true", mdc)
            self.assertIn("<!-- agent-efficiency:start -->", mdc)
            # Claude runtime hooks default to safe hint-only PreToolUse!
            claude_settings = json.loads((repo / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
            self.assertIn("PreToolUse", claude_settings["hooks"])
            self.assertIn("--mode hint", claude_settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
            # MCP config uses lean core profile
            self.assertEqual(res["mcp_config"]["profile"], "core")
            # Initial index + git hooks created
            self.assertTrue((repo / ".agent-index" / "index.sqlite3").is_file())
            self.assertTrue((repo / ".git" / "hooks" / "post-commit").is_file())

            # Opt-in `--auto-wrap` switches PreToolUse to `--mode rewrite`
            ae_init.run_init(repo, home=fake_home, runtimes=["claude"], setup_runtime_hooks=True, auto_wrap=True, run_index=False)
            claude_settings_rw = json.loads((repo / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
            self.assertIn("--mode rewrite", claude_settings_rw["hooks"]["PreToolUse"][0]["hooks"][0]["command"])

        # Packaging, plugin manifests, SVGs & real-repo benchmark fidelity
        self.assertTrue((ROOT / "pyproject.toml").is_file())
        pjson = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        mjson = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(pjson["name"], "agent-efficiency")
        self.assertEqual(mjson["plugins"][0]["name"], "agent-efficiency")
        self.assertTrue((ROOT / "docs" / "assets" / "before-after-run.svg").is_file())
        self.assertTrue((ROOT / "docs" / "assets" / "audit-doctor-card.svg").is_file())

        # Python package entrypoint (`python3 -m agent_efficiency.cli --version`)
        r_pkg = subprocess.run([sys.executable, "-m", "agent_efficiency.cli", "--version"], cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertIn("ae 2.2.0", r_pkg.stdout)

        # Real-repo benchmark fidelity checks pass on this repo
        rb = benchmark_efficiency.run_real_repo_benchmark(ROOT)
        self.assertTrue(rb["fidelity_checks"]["all_passed"])
        md = benchmark_efficiency.format_real_repo_markdown([rb])
        self.assertIn("| PASS |", md)

    def test_7_ae_resume_auto_index_map_git_and_checkpoint_gemini_hook(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "handoff_proj"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "src").mkdir()
            (repo / "src" / "auth.py").write_text("def verify_jwt(token: str) -> bool:\n    return len(token) > 4\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: add jwt check"], cwd=repo, check=True)
            # Dirty edit in workspace WITHOUT any manual checkpoint or index yet
            (repo / "src" / "auth.py").write_text("def verify_jwt(token: str) -> bool:\n    return len(token) > 8\n", encoding="utf-8")

            # 1. `ae resume` on cold repo auto-builds index + includes PROJECT_MAP + recent git commit + dirty file!
            r_res = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "ae_cli.py"), "-C", str(repo), "resume"],
                capture_output=True, text=True, encoding="utf-8", check=True,
            )
            self.assertTrue((repo / ".agent-index" / "index.sqlite3").is_file())
            self.assertIn("feat: add jwt check", r_res.stdout)
            self.assertIn("src/auth.py", r_res.stdout)
            self.assertIn("Project Map", r_res.stdout)
            self.assertIn("Skip repo re-exploration", r_res.stdout)

            # 2. Checkpoint WITHOUT formal `start` surfaces in BOTH `ae resume` AND `brief --format gemini-hook`!
            subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "ae_cli.py"), "-C", str(repo), "checkpoint", "--note", "Next: add unit test for verify_jwt"],
                capture_output=True, text=True, encoding="utf-8", check=True,
            )
            r_res2 = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "ae_cli.py"), "-C", str(repo), "resume"],
                capture_output=True, text=True, encoding="utf-8", check=True,
            )
            self.assertIn("Next: add unit test for verify_jwt", r_res2.stdout)

            r_gh = subprocess.run(
                [sys.executable, str(ROOT / "skills" / "adaptive-orchestration-handoff" / "scripts" / "agent_state.py"), "brief", str(repo), "--format", "gemini-hook"],
                capture_output=True, text=True, encoding="utf-8", check=True,
            )
            gh_payload = json.loads(r_gh.stdout)
            self.assertIn("hookSpecificOutput", gh_payload)
            self.assertIn("Next: add unit test for verify_jwt", gh_payload["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()
