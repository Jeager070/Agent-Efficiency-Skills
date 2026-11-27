"""End-to-end tests for the Top-5 efficiency upgrades:
1. FTS5 CamelCase/snake_case/kebab-case identifier splitting & search ranking
2. Multi-slice (`slice a.py:foo b.py:Bar.baz c.py:2-5 --max-tokens ...`)
3. Stacktrace -> code slices (`trace-pack` across Python/TS/Rust/Java + auto-attach in `run`)
4. Minimal affected test discovery (`tests-for` via imports, callgraph, naming, FTS5)
5. Transcript audit repeat-read waste, USD cost estimates & chronological before-vs-after trends
6. Global `ae` CLI wrapper (`scripts/ae_cli.py` & `install.py --install-cli`)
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
):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

import ae_cli  # noqa: E402
import compact_run  # noqa: E402
import context_index  # noqa: E402
import idx_db  # noqa: E402
import install as installer  # noqa: E402
import transcript_audit  # noqa: E402


class TestTop5Upgrades(unittest.TestCase):
    def test_1_fts5_identifier_splitting_matches_natural_queries(self):
        self.assertIn("refresh", idx_db.split_identifier_tokens("refreshAccessToken"))
        self.assertIn("access", idx_db.split_identifier_tokens("refreshAccessToken"))
        self.assertIn("token", idx_db.split_identifier_tokens("refreshAccessToken"))
        self.assertEqual(idx_db.split_identifier_tokens("HTTPResponseParser"), "http response parser")
        self.assertEqual(idx_db.split_identifier_tokens("jwt_exp_check"), "jwt exp check")
        self.assertEqual(idx_db.split_identifier_tokens("auth-middleware"), "auth middleware")

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "session.ts").write_text(
                "export function refreshAccessToken(jwt: string): string {\n"
                "  return jwt.trim();\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "src" / "http_client.py").write_text(
                "class HTTPResponseParser:\n"
                "    def parse_body(self, raw: bytes) -> str:\n"
                "        return raw.decode('utf-8')\n",
                encoding="utf-8",
            )
            (repo / "src" / "auth-middleware.ts").write_text(
                "export function jwt_exp_check(exp: number, now: number): boolean {\n"
                "  return exp > now;\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "src" / "noise.py").write_text("def unrelated_math(a, b):\n    return a + b\n", encoding="utf-8")

            context_index.index(repo)

            hits_tok = context_index.search(repo, "token refresh", limit=4)
            self.assertTrue(hits_tok)
            self.assertEqual(hits_tok[0]["path"], "src/session.ts")

            hits_http = context_index.search(repo, "http response parser", limit=4)
            self.assertTrue(hits_http)
            self.assertEqual(hits_http[0]["path"], "src/http_client.py")

            hits_jwt = context_index.search(repo, "jwt exp", limit=4)
            self.assertTrue(hits_jwt)
            self.assertEqual(hits_jwt[0]["path"], "src/auth-middleware.ts")

            # Compound query term also splits to find snake_case / words
            hits_camel_q = context_index.search(repo, "RefreshAccessToken", limit=4)
            self.assertEqual(hits_camel_q[0]["path"], "src/session.ts")

    def test_2_multi_slice_with_shared_budget_and_symbol_syntax(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "a.py").write_text(
                "def foo(x: int) -> int:\n"
                "    return x + 1\n\n"
                "def unused():\n"
                + "    x = 1\n" * 60,
                encoding="utf-8",
            )
            (repo / "b.py").write_text(
                "class Service:\n"
                "    def bar(self, name: str) -> str:\n"
                "        return name.upper()\n"
                + "    def pad(self):\n"
                + "        return 0\n" * 40,
                encoding="utf-8",
            )
            (repo / "c.py").write_text("\n".join(f"LINE_{i} = {i}" for i in range(1, 50)) + "\n", encoding="utf-8")
            context_index.index(repo)

            # Single-target `path:symbol` syntax works directly via slice_file too!
            sl1 = context_index.slice_file(repo, "a.py:foo", context=0)
            self.assertEqual(sl1["symbol"]["name"], "foo")
            self.assertIn("return x + 1", sl1["text"])

            # Multi-slice in 1 call across symbol, Class.method, line range, and missing symbol (partial error tolerance)
            ms = context_index.slice_many(
                repo,
                ["a.py:foo", "b.py:Service.bar", "c.py:10-14", "a.py:does_not_exist"],
                context=0,
                max_tokens=400,
            )
            self.assertEqual(ms["requested"], 4)
            self.assertEqual(ms["count"], 3)
            self.assertEqual(len(ms["errors"]), 1)
            self.assertLessEqual(ms["tokens_used_est"], 400)
            md = context_index._format_compact_multi_slice(ms)
            self.assertIn("return x + 1", md)
            self.assertIn("name.upper()", md)
            self.assertIn("LINE_12 = 12", md)
            self.assertIn("does_not_exist", md)

    def test_3_trace_pack_multi_language_and_auto_attach_in_run(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "auth.py").write_text(
                "def validate_expiry(exp: int, now: int) -> bool:\n"
                "    if exp <= now:\n"
                "        raise ValueError('token expired')\n"
                "    return True\n\n"
                "def handle_request(exp: int) -> bool:\n"
                "    return validate_expiry(exp, 100)\n",
                encoding="utf-8",
            )
            (repo / "src" / "client.ts").write_text(
                "export function fetchProfile(id: string): string {\n"
                "  if (!id) throw new Error('missing id');\n"
                "  return id;\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "src" / "lib.rs").write_text(
                "pub fn parse_port(s: &str) -> u16 {\n"
                "    s.parse().expect(\"bad port\")\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "com" / "acme").mkdir(parents=True)
            (repo / "com" / "acme" / "Auth.java").write_text(
                "class Auth {\n"
                "    static boolean check(String s) {\n"
                "        return s.length() > 0;\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / ".env").write_text("SECRET_KEY=supersecret\n", encoding="utf-8")
            context_index.index(repo)

            # Mixed traceback including external site-packages & secret .env (both must be filtered out!)
            raw_trace = (
                "Traceback (most recent call last):\n"
                '  File "/usr/lib/python3.9/unittest/case.py", line 59, in testPartExecutor\n'
                f'  File "{repo / "src" / "auth.py"}", line 7, in handle_request\n'
                f'  File "{repo / "src" / "auth.py"}", line 3, in validate_expiry\n'
                "ValueError: token expired\n"
                "    at fetchProfile (src/client.ts:2:12)\n"
                "    at Object.<anonymous> (/app/node_modules/jest/run.js:99:5)\n"
                "   --> src/lib.rs:2:15\n"
                "    at com.acme.Auth.check(Auth.java:3)\n"
                '  File ".env", line 1, in <module>\n'
            )
            tp = context_index.trace_pack(repo, raw_trace, budget_tokens=1200, max_frames=6)
            self.assertEqual(tp["frames_included"], 5)
            # Python deepest frame (`validate_expiry` line 3) MUST come FIRST!
            self.assertEqual(tp["frames"][0]["path"], "src/auth.py")
            self.assertEqual(tp["frames"][0]["line"], 3)
            self.assertEqual(tp["frames"][0]["symbol"], "validate_expiry")
            md = context_index._format_compact_trace_pack(tp)
            self.assertLessEqual(context_index.estimate_tokens(md), 1200)
            self.assertIn(">>> 3:         raise ValueError('token expired')", md)
            self.assertIn("fetchProfile", md)
            self.assertIn("parse_port", md)
            self.assertIn("Auth.java", md)
            self.assertNotIn("supersecret", md)
            self.assertNotIn("node_modules", md)

            # Direct integration inside `compact_run.run_compact` on failing Python script
            fail_runner = repo / "fail_test.py"
            fail_runner.write_text(
                "import sys\nsys.path.insert(0, 'src')\nimport auth\n"
                "for i in range(80): print(f'✓ passing_{i} ... ok')\n"
                "auth.handle_request(50)\n",
                encoding="utf-8",
            )
            res = compact_run.run_compact(repo, [sys.executable, str(fail_runner)], budget_tokens=300)
            self.assertNotEqual(res["exit_code"], 0)
            self.assertLessEqual(res["compact_tokens_est"], 300)
            self.assertIn("trace_pack", res)
            self.assertIn("trace_slices_md", res)
            self.assertIn(">>> 3:", res["trace_slices_md"])
            self.assertIn("validate_expiry", res["trace_slices_md"])

    def test_4_tests_for_discovers_minimal_affected_tests(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)

            (repo / "src").mkdir()
            (repo / "tests").mkdir()
            (repo / "src" / "token.py").write_text("def verify_jwt(t: str) -> bool:\n    return bool(t)\n", encoding="utf-8")
            (repo / "src" / "billing.py").write_text("def calc_tax(x: int) -> int:\n    return x // 10\n", encoding="utf-8")
            (repo / "src" / "auth_api.py").write_text(
                "from src.token import verify_jwt\n\ndef login(t: str) -> bool:\n    return verify_jwt(t)\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_token.py").write_text(
                "from src.token import verify_jwt\n\ndef test_ok():\n    assert verify_jwt('a')\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_auth_flow.py").write_text(
                "from src.auth_api import login\n\ndef test_login():\n    assert login('a')\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_billing.py").write_text(
                "from src.billing import calc_tax\n\ndef test_tax():\n    assert calc_tax(100) == 10\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            context_index.index(repo)

            # Edit only src/token.py -> should find test_token.py + test_auth_flow.py (depth 2), SKIP test_billing.py!
            (repo / "src" / "token.py").write_text("def verify_jwt(t: str) -> bool:\n    return len(t) > 2\n", encoding="utf-8")
            tf = context_index.find_affected_tests(repo, base="HEAD", depth=2)
            found_paths = [a["path"] for a in tf["affected_tests"]]
            self.assertIn("tests/test_token.py", found_paths)
            self.assertIn("tests/test_auth_flow.py", found_paths)
            self.assertNotIn("tests/test_billing.py", found_paths)
            self.assertEqual(tf["total_test_files_in_repo"], 3)
            self.assertEqual(tf["tests_skipped_count"], 1)
            self.assertIn("tests/test_token.py", tf["suggested_command"])

    def test_5_transcript_audit_repeat_read_waste_usd_cost_and_trends(self):
        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            # Older session: heavy shell noise, repeated full reads, low cache hit rate
            old_log = log_dir / "01_old.jsonl"
            big_file = "def line():\n    return 123456789\n" * 120
            old_records = [
                {"model": "claude-sonnet-4", "step_index": 1, "type": "planner_response", "input_tokens": 20000, "cache_read_tokens": 5000, "output_tokens": 1000, "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/app.py"}}]},
                {"type": "read_file", "content": big_file},
                {"model": "claude-sonnet-4", "step_index": 2, "type": "planner_response", "input_tokens": 20000, "cache_read_tokens": 5000, "output_tokens": 1000, "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/app.py"}}]},
                {"type": "read_file", "content": big_file},
                {"tool": "run_command", "arguments": {"CommandLine": "pytest"}, "output": "PASS\n" * 800},
            ]
            old_log.write_text("\n".join(json.dumps(r) for r in old_records) + "\n", encoding="utf-8")
            t_old = time.time() - 3600
            os.utime(old_log, (t_old, t_old))

            # Newer session: compact shell, no repeat reads, high cache hit rate
            new_log = log_dir / "02_new.jsonl"
            new_records = [
                {"model": "claude-sonnet-4", "step_index": 1, "type": "planner_response", "input_tokens": 2000, "cache_read_tokens": 23000, "output_tokens": 500, "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/app.py", "StartLine": 1, "EndLine": 20}}]},
                {"type": "read_file", "content": "def line():\n    return 1\n"},
                {"tool": "run_command", "arguments": {"CommandLine": "ae run -- pytest"}, "output": "OK 50 passed\n"},
            ]
            new_log.write_text("\n".join(json.dumps(r) for r in new_records) + "\n", encoding="utf-8")
            t_new = time.time()
            os.utime(new_log, (t_new, t_new))

            rep = transcript_audit.audit_sessions(source="path", explicit_path=log_dir, limit=6)
            self.assertEqual(rep["sessions_analyzed"], 2)
            # Repeat-read waste detected with non-zero wasted tokens!
            self.assertGreater(rep["totals"]["repeat_read_waste_tokens_est"], 300)
            self.assertEqual(rep["totals"]["repeated_full_reads_extra"], 1)
            # USD cost & cache savings estimated
            self.assertGreater(rep["totals"]["est_cost_usd"], 0.0)
            self.assertGreater(rep["totals"]["est_cache_savings_usd"], 0.0)
            # Before vs After trend shows shell & repeat-read drop and cache hit rate gain!
            tr = rep["trend"]
            self.assertIsNotNone(tr)
            self.assertLess(tr["metrics"]["avg_shell_tokens"]["delta_pct"], -80.0)
            self.assertLess(tr["metrics"]["avg_repeat_read_waste_tokens"]["delta_pct"], -90.0)
            self.assertGreater(tr["metrics"]["avg_cache_hit_rate_pct"]["delta_pp"], 50.0)
            compact = transcript_audit.format_compact_audit(rep)
            self.assertIn("Before vs After Trend", compact)
            self.assertIn("Repeated File Reads", compact)
            self.assertIn("Est. cost:", compact)

    def test_6_ae_cli_wrapper_and_installer_install_cli(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            skills_target = base / "installed_skills"
            cli_bin = base / "bin" / "ae"
            repo = base / "demo_repo"
            repo.mkdir()
            (repo / "app.py").write_text(
                "def refreshAccessToken(tok: str) -> str:\n    return tok.strip()\n\n"
                "def verifyToken(tok: str) -> bool:\n    return bool(refreshAccessToken(tok))\n",
                encoding="utf-8",
            )
            (repo / "test_app.py").write_text(
                "from app import verifyToken\ndef test_v():\n    assert verifyToken('abc')\n",
                encoding="utf-8",
            )

            inst = installer.install_skills(skills_target, force=True, verify=True, install_cli=True, cli_target=cli_bin)
            self.assertEqual(inst["cli_bin"], str(cli_bin.resolve()))
            self.assertTrue(cli_bin.is_file())
            self.assertTrue(os.access(cli_bin, os.X_OK))

            # Execute standalone installed `ae` CLI directly from repo cwd!
            env = {**os.environ}
            env.pop("AGENT_EFFICIENCY_SKILLS_DIR", None)
            ae_cmd = [sys.executable, str(cli_bin)] if os.name == "nt" else [str(cli_bin)]
            if os.name == "nt":
                self.assertTrue(cli_bin.with_suffix(".cmd").is_file())
            r_idx = subprocess.run([*ae_cmd, "index"], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True, env=env)
            self.assertEqual(json.loads(r_idx.stdout)["indexed"], 2)

            r_srch = subprocess.run([*ae_cmd, "search", "token refresh"], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True, env=env)
            self.assertIn("app.py", r_srch.stdout)

            r_sl = subprocess.run([*ae_cmd, "slice", "app.py:refreshAccessToken", "app.py:verifyToken", "--max-tokens", "300"], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True, env=env)
            self.assertIn("Multi-Slice", r_sl.stdout)
            self.assertIn("refreshAccessToken", r_sl.stdout)
            self.assertIn("verifyToken", r_sl.stdout)

            r_tf = subprocess.run([*ae_cmd, "tests-for", "app.py"], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True, env=env)
            self.assertIn("test_app.py", r_tf.stdout)

            r_run = subprocess.run([*ae_cmd, "run", "--", sys.executable, "-c", "print('OK 1 passed')"], cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True, env=env)
            self.assertIn("exit 0", r_run.stdout)

            # Verify `-C` flag works from outside repo
            r_st = subprocess.run([*ae_cmd, "-C", str(repo), "status"], cwd=base, capture_output=True, text=True, encoding="utf-8", check=True, env=env)
            self.assertEqual(json.loads(r_st.stdout)["schema_version"], 5)

            # Verify `ae rules-snippet` outputs marker-wrapped workflow rules
            r_rules = subprocess.run([*ae_cmd, "rules-snippet"], cwd=base, capture_output=True, text=True, encoding="utf-8", check=True, env=env)
            self.assertIn("<!-- agent-efficiency:start -->", r_rules.stdout)
            self.assertIn("ae run --", r_rules.stdout)

    def test_7_ide_profile_rules_install_dynamic_calls_and_confidence(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ide_dir = base / "ide_skills"
            rules_file = base / "GEMINI.md"
            rules_file.write_text("# My Existing Rules\n- Keep things clean.\n", encoding="utf-8")

            # `--profile ide` installs ONLY the 2 IDE skills (skips pipeline-only prompt-cache-manager) + merges rules non-destructively!
            res = installer.install_skills(ide_dir, profile="ide", force=True, verify=True, install_rules=True, rules_target=rules_file)
            self.assertTrue((ide_dir / "local-context-index" / "SKILL.md").is_file())
            self.assertTrue((ide_dir / "adaptive-orchestration-handoff" / "SKILL.md").is_file())
            self.assertFalse((ide_dir / "prompt-cache-manager").exists())
            rules_txt = rules_file.read_text(encoding="utf-8")
            self.assertIn("# My Existing Rules", rules_txt)
            self.assertIn("<!-- agent-efficiency:start -->", rules_txt)
            # Re-running updates idempotently without duplicating the block
            installer.install_skills(ide_dir, profile="ide", force=True, verify=True, install_rules=True, rules_target=rules_file)
            self.assertEqual(rules_file.read_text(encoding="utf-8").count("<!-- agent-efficiency:start -->"), 1)

            # Dynamic code detection: Python decorators, DI (`Depends(verify_token)`), TS dynamic import & JSX!
            repo = base / "dyn_repo"
            repo.mkdir()
            (repo / "auth.py").write_text("def verify_token():\n    return True\n\ndef require_auth(fn):\n    return fn\n", encoding="utf-8")
            (repo / "routes.py").write_text(
                "from auth import verify_token, require_auth\n\n"
                "def Depends(fn): return fn\n\n"
                "@require_auth\n"
                "def endpoint(dep=Depends(verify_token)):\n"
                "    return dep\n",
                encoding="utf-8",
            )
            (repo / "lazy.ts").write_text("export function loadHeavy() { return 1; }\n", encoding="utf-8")
            (repo / "App.tsx").write_text(
                "export function AuthModal() { return null; }\n"
                "export async function Page() {\n"
                "  const m = await import('./lazy');\n"
                "  return <AuthModal />;\n"
                "}\n",
                encoding="utf-8",
            )
            context_index.index(repo)

            # Python decorator + DI callback are both in AST callgraph with confidence="ast"!
            cg_dec = context_index.call_graph(repo, "require_auth", direction="callers")
            self.assertEqual(cg_dec["analysis_confidence"], "ast")
            self.assertTrue(any(c["caller_symbol"] == "endpoint" for c in cg_dec["callers"]))

            cg_di = context_index.call_graph(repo, "verify_token", direction="callers")
            self.assertTrue(any(c["caller_symbol"] == "endpoint" for c in cg_di["callers"]))

            # TS dynamic import resolved & JSX component `<AuthModal />` tracked!
            deps_app = context_index.file_deps(repo, "App.tsx")
            self.assertTrue(any(i["path"] == "lazy.ts" and i["resolved"] for i in deps_app["imports"]))
            cg_jsx = context_index.call_graph(repo, "AuthModal", direction="callers")
            self.assertTrue(any(c["caller_symbol"] == "Page" for c in cg_jsx["callers"]))
            self.assertIn(cg_jsx["analysis_confidence"], ("ast", "heuristic"))


if __name__ == "__main__":
    unittest.main()
