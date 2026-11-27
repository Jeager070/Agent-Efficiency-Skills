"""Comprehensive regression tests covering real-world audit findings across all 3 skills, MCP, hooks & installer."""
from __future__ import annotations

import io
import json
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
    "skills/prompt-cache-manager/scripts",
    "scripts",
):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

import agent_state  # noqa: E402
import context_index  # noqa: E402
import idx_search  # noqa: E402
import install  # noqa: E402
import prompt_cache  # noqa: E402
import route_task  # noqa: E402
import setup_hooks  # noqa: E402


def _state_cli(*args: str) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        agent_state.main(list(args))
    return buf.getvalue().strip()


def _route_cli(*args: str) -> dict:
    buf = io.StringIO()
    with redirect_stdout(buf):
        route_task.main(list(args))
    return json.loads(buf.getvalue().strip())


class TestAuditRegressionsContextIndex(unittest.TestCase):
    def test_multilang_parsers_braces_decorators_ruby_markdown_and_modern_exts(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "models.py").write_text(
                "from dataclasses import dataclass\n\n@dataclass(frozen=True)\nclass User:\n    id: str\n",
                encoding="utf-8",
            )
            (repo / "src" / "service.ts").write_text(
                "export class ApiClient {\n"
                "  async fetchUser(id: string): Promise<string> {\n"
                "    const brace = '}'; // } fake\n"
                "    return `${id}:${brace}`;\n"
                "  }\n"
                "}\n\n"
                "export function parseBlock(input: string): string {\n"
                "  const tricky = '}';\n"
                "  if (input.includes('{')) {\n"
                "    return tricky + input;\n"
                "  }\n"
                "  return input;\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "src" / "util.go").write_text(
                'package util\nimport "fmt"\ntype Server struct{}\n'
                'func (s *Server) Handle(x string) string {\n    msg := "}"\n    return fmt.Sprintf("%s-%s", x, msg)\n}\n'
                'func MapSlice[T any, U any](items []T, fn func(T) U) []U {\n    return nil\n}\n',
                encoding="utf-8",
            )
            (repo / "src" / "lib.rs").write_text(
                'pub struct Engine;\nimpl Engine {\n    pub async fn run<\'a, T: Clone>(&self, x: &\'a T) -> T {\n        let _s = "}";\n        x.clone()\n    }\n}\n',
                encoding="utf-8",
            )
            (repo / "src" / "worker.rb").write_text(
                "class Worker\n  def perform(job_id)\n    puts job_id\n    true\n  end\nend\n",
                encoding="utf-8",
            )
            (repo / "README.md").write_text(
                "# Real Heading\n\n```bash\n# Bash comment NOT heading\necho hi\n```\n\n## Second\n",
                encoding="utf-8",
            )
            for ext_f in ("App.vue", "Button.svelte", "main.dart", "core.zig", "init.lua", "app.ex", "Token.sol"):
                (repo / "src" / ext_f).write_text("// code\n", encoding="utf-8")

            context_index.index(repo)

            # Python decorator included
            sl_py = context_index.slice_file(repo, "src/models.py", symbol="User", context=0)
            self.assertIn("@dataclass", sl_py["text"])

            # TS class method & string-brace end_line
            ol_ts = context_index.file_outline(repo, "src/service.ts")
            ts_by_q = {s["qualified_name"]: s for s in ol_ts["symbols"]}
            self.assertIn("ApiClient.fetchUser", ts_by_q)
            self.assertEqual(ts_by_q["parseBlock"]["lines"], "8-14")
            sl_ts = context_index.slice_file(repo, "src/service.ts", symbol="ApiClient.fetchUser", context=0)
            self.assertIn("return `${id}:${brace}`", sl_ts["text"])

            # Go generic fn & receiver method qualification
            ol_go = context_index.file_outline(repo, "src/util.go")
            go_by_q = {s["qualified_name"]: s for s in ol_go["symbols"]}
            self.assertIn("MapSlice", go_by_q)
            self.assertIn("Server.Handle", go_by_q)
            self.assertEqual(go_by_q["Server.Handle"]["lines"], "4-7")

            # Rust impl method qualification & `::` slicing
            sl_rs = context_index.slice_file(repo, "src/lib.rs", symbol="Engine::run", context=0)
            self.assertIn("x.clone()", sl_rs["text"])

            # Ruby def..end tracking
            ol_rb = context_index.file_outline(repo, "src/worker.rb")
            rb_by_n = {s["name"]: s for s in ol_rb["symbols"]}
            self.assertEqual(rb_by_n["perform"]["lines"], "2-5")
            self.assertEqual(rb_by_n["Worker"]["lines"], "1-6")

            # Markdown ignores `#` in fenced code blocks
            ol_md = context_index.file_outline(repo, "README.md")
            md_names = [s["name"] for s in ol_md["symbols"]]
            self.assertEqual(md_names, ["Real Heading", "Second"])

            # Modern extensions indexed
            db, _ = context_index.db_open(repo, read_only=True)
            paths = {r[0] for r in db.execute("SELECT path FROM files")}
            db.close()
            for ext_f in ("src/App.vue", "src/Button.svelte", "src/main.dart", "src/core.zig", "src/init.lua", "src/app.ex", "src/Token.sol"):
                self.assertIn(ext_f, paths)

    def test_code_safe_redaction_and_smart_secret_path_exclusions(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            for rel, txt in (
                ("src/auth/credentials.py", "def verify(api_key=None):\n    api_key = os.environ['OPENAI_API_KEY']\n    password = get_user_password()\n    return api_key, password\n"),
                ("src/auth/secrets_manager.ts", "export class Auth {\n  load(pair: any, data: any) {\n    this.accessToken = pair.accessToken;\n    return { accessToken: data.access_token, refresh_token: this.refreshToken };\n  }\n}\n"),
                ("src/env/loader.ts", "export const loadEnv = () => true;\n"),
                ("src/build/compiler.ts", "export const compile = () => true;\n"),
                ("src/out/formatter.go", "package out\nfunc Format() {}\n"),
                ("packages/web/ignored.ts", "export const hidden = 1;\n"),
                ("packages/web/keep.ts", "export const kept = 2;\n"),
                ("src/leaked.py", 'password = "MyHardcodedP@ss99!"\nkey = "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"\n'),
                ("credentials.json", '{"secret":"real"}\n'),
                ("prod_secrets.yaml", "db_pass: RealSecretPass99\n"),
            ):
                p = repo / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(txt, encoding="utf-8")
            (repo / "packages" / "web" / ".gitignore").write_text("*.ts\n!keep.ts\n", encoding="utf-8")

            context_index.index(repo)
            db, _ = context_index.db_open(repo, read_only=True)
            paths = {r[0] for r in db.execute("SELECT path FROM files")}
            db.close()

            # Legitimate source code files & negated gitignore file MUST be indexed
            for expected in ("src/auth/credentials.py", "src/auth/secrets_manager.ts", "src/env/loader.ts", "src/build/compiler.ts", "src/out/formatter.go", "packages/web/keep.ts"):
                self.assertIn(expected, paths)
            # Secret data files & nested ignored file MUST remain excluded
            for forbidden in ("credentials.json", "prod_secrets.yaml", "packages/web/ignored.ts"):
                self.assertNotIn(forbidden, paths)

            # Nested .gitignore MUST also block slice_file
            with self.assertRaises(SystemExit):
                context_index.slice_file(repo, "packages/web/ignored.ts")

            # Code expressions MUST NOT be corrupted by redaction!
            sl_py = context_index.slice_file(repo, "src/auth/credentials.py", start=1, end=10)
            self.assertIn("os.environ['OPENAI_API_KEY']", sl_py["text"])
            self.assertIn("get_user_password()", sl_py["text"])
            self.assertNotIn("[REDACTED", sl_py["text"])

            sl_ts = context_index.slice_file(repo, "src/auth/secrets_manager.ts", start=1, end=10)
            self.assertIn("pair.accessToken;", sl_ts["text"])
            self.assertIn("data.access_token,", sl_ts["text"])
            self.assertNotIn("[REDACTED", sl_ts["text"])

            # Hardcoded literals MUST still be redacted!
            sl_leak = context_index.slice_file(repo, "src/leaked.py", start=1, end=5)
            self.assertNotIn("MyHardcodedP@ss99!", sl_leak["text"])
            self.assertNotIn("sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ", sl_leak["text"])

    def test_stale_symbol_reparse_path_range_pack_budget_unicode_corrupt_db_and_concurrency(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("def first():\n    return 1\n\ndef target_fn(x):\n    return x * 2\n", encoding="utf-8")
            (repo / "src" / "umlaut.py").write_text("# Prüfung gültigkeit\ndef prüfe():\n    return True\n", encoding="utf-8")
            context_index.index(repo)

            # Insert 10 lines above target_fn WITHOUT reindexing -> slice --symbol MUST live-reparse!
            (repo / "src" / "app.py").write_text(
                "\n".join(f"# shift {i}" for i in range(10)) + "\ndef first():\n    return 1\n\ndef target_fn(x):\n    return x * 2\n",
                encoding="utf-8",
            )
            sl = context_index.slice_file(repo, "src/app.py", symbol="target_fn", context=0)
            self.assertTrue(sl["index_stale"])
            self.assertIn("def target_fn", sl["text"])

            # Direct path:start-end slicing (matches handoff entry_points!)
            sl_rng = context_index.slice_file(repo, "src/app.py:11-12")
            self.assertIn("def first()", sl_rng["text"])

            # New unindexed file detected by status --check-stale
            (repo / "src" / "brand_new.py").write_text("def x(): pass\n", encoding="utf-8")
            st = context_index.status(repo, check_stale=True)
            self.assertIn("added:src/brand_new.py", st["stale_files"])

            # Unicode tokenization
            self.assertEqual(idx_search.tokenize_query("Prüfung gültigkeit"), ["prüfung", "gültigkeit"])

            # Pack MD output strictly <= budget_tokens
            for i in range(8):
                (repo / "src" / f"m{i}.py").write_text(f"def target_fn_{i}(a):\n    return a + {i}\n" * 6, encoding="utf-8")
            context_index.index(repo)
            pk = context_index.context_pack(repo, "target_fn", budget_tokens=500, include_map=True)
            md_txt = context_index._format_compact_pack(pk)
            self.assertLessEqual(context_index.estimate_tokens(md_txt), 500)

            # PROJECT_MAP.md places Fingerprint / Index Metadata at the bottom (cache prefix stability)
            mp_lines = (repo / ".agent-index" / "PROJECT_MAP.md").read_text(encoding="utf-8").splitlines()
            self.assertIn("Fingerprint:", mp_lines[-1])

            # Corrupt SQLite auto-recovery
            (repo / ".agent-index" / "index.sqlite3").write_bytes(b"not a valid sqlite file")
            rec = context_index.index(repo)
            self.assertGreaterEqual(rec["indexed"], 10)

            # 8 parallel --force index writers MUST all succeed cleanly with .index.lock!
            script = str(ROOT / "skills/local-context-index/scripts/context_index.py")
            procs = [subprocess.Popen([sys.executable, script, "index", str(repo), "--force"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace") for _ in range(8)]
            for p in procs:
                out, err = p.communicate(timeout=30)
                self.assertEqual(p.returncode, 0, f"Concurrent --force failed: {err or out}")

    def test_git_changed_spaces_unicode_and_excludes_internal_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "src").mkdir()
            (repo / "src" / "my file.py").write_text("def spaced(): return 1\n", encoding="utf-8")
            (repo / "src" / "prüfen.py").write_text("def check_de(): return 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            context_index.index(repo)

            (repo / "src" / "my file.py").write_text("def spaced(): return 42\n", encoding="utf-8")
            (repo / "src" / "prüfen.py").write_text("def check_de(): return 99\n", encoding="utf-8")
            ch = context_index.git_changed(repo)
            by_p = {x["path"]: x["symbols"] for x in ch["changed_files"]}
            self.assertIn("src/my file.py", by_p)
            self.assertIn("src/prüfen.py", by_p)
            self.assertTrue(len(by_p["src/my file.py"]) > 0)
            self.assertTrue(len(by_p["src/prüfen.py"]) > 0)
            self.assertFalse(any(p.startswith(".agent-") for p in by_p))


class TestAuditRegressionsOrchestrationAndCache(unittest.TestCase):
    def test_default_models_hysteresis_multilingual_and_governance_gates(self):
        cfg = route_task.load_config()
        # Default models.json ($1.00 low vs $0.30 cached medium) triggers stay_warm_cache out of the box!
        dec_stay = route_task.choose("Fix typo", "auto", "low", cfg, phase="docs", current_tier="medium", warm_cache_tier="medium", warm_prefix_tokens=50000, expected_subsequent_turns=1)
        self.assertEqual(dec_stay["action"], "stay_warm_cache")
        self.assertEqual(dec_stay["tier"], "medium")

        # Multilingual German routing
        self.assertEqual(route_task.choose("Datenbank-Tabelle in Produktion löschen", "auto", "medium", cfg)["tier"], "critical")
        self.assertEqual(route_task.choose("Sicherheitslücke bei Authentifizierung beheben", "auto", "medium", cfg)["tier"], "high")
        self.assertEqual(route_task.choose("Tippfehler in der Dokumentation korrigieren", "auto", "low", cfg)["tier"], "low")

        # Governance gate: escalate on high with 1 failure stays high + human gate; downshift cannot bypass critical!
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _state_cli("start", str(repo), "--owner", "a1", "--objective", "Prod migration", "--tier", "high")
            _state_cli("record-attempt", str(repo), "--approach", "A1", "--outcome", "failed", "--reason", "err")
            e1 = _route_cli("escalate", str(repo), "--reason", "first fail")
            self.assertEqual(e1["tier"], "high")
            self.assertTrue(e1["human_approval_required"])

            e2 = _route_cli("escalate", str(repo), "--reason", "needs critical", "--force-critical")
            self.assertEqual(e2["tier"], "critical")

            ds_blocked = _route_cli("downshift", str(repo), "--task", "Format readme", "--phase", "format", "--record")
            self.assertEqual(ds_blocked["action"], "blocked_by_governance")
            self.assertEqual(ds_blocked["tier"], "critical")

            # Isolated subtask returns low WITHOUT clearing parent task's critical tier!
            ds_iso = _route_cli("downshift", str(repo), "--task", "Format readme", "--phase", "format", "--isolated-subtask", "--record")
            self.assertEqual(ds_iso["tier"], "low")
            st = json.loads((repo / ".agent-state" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(st["tasks"][st["active_task"]]["model_tier"], "critical")

    def test_state_dir_conflicts_multi_inspection_lifecycle_and_brief_priority(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src" / "auth").mkdir(parents=True)
            (repo / "src" / "auth" / "jwt.py").write_text("def a(): pass\ndef b(): pass\n", encoding="utf-8")
            (repo / "src" / "auth" / "credentials.py").write_text("def c(): pass\n", encoding="utf-8")

            t1 = _state_cli("start", str(repo), "--owner", "a1", "--objective", "Auth work", "--own-files", "src/auth")
            # Directory-prefix conflict rejected!
            with self.assertRaises(SystemExit):
                _state_cli("start", str(repo), "--parallel", "--owner", "a2", "--objective", "JWT", "--own-files", "src/auth/jwt.py")

            # Credentials.py allowed in record-inspection, and multiple ranges preserved!
            _state_cli("record-inspection", str(repo), "--path", "src/auth/credentials.py", "--lines", "1-1", "--finding", "Creds ok")
            _state_cli("record-inspection", str(repo), "--path", "src/auth/jwt.py", "--lines", "1-1", "--finding", "Finding A")
            _state_cli("record-inspection", str(repo), "--path", "src/auth/jwt.py", "--lines", "2-2", "--finding", "Finding B")
            st = json.loads((repo / ".agent-state" / "state.json").read_text(encoding="utf-8"))
            insp = st["tasks"][t1]["files_inspected"]["src/auth/jwt.py"]
            self.assertIn("Finding A", insp["finding"])
            self.assertIn("Finding B", insp["finding"])

            # Brief section-priority keeps Do NOT Repeat & Open Blockers even at tight max_tokens
            _state_cli("record-attempt", str(repo), "--approach", "Bad approach X", "--outcome", "failed", "--reason", "Deadlock")
            _state_cli("blocker", str(repo), "--add", "Waiting for DBA approval")
            b_tight = json.loads(_state_cli("brief", str(repo), "--max-tokens", "160", "--format", "json"))
            self.assertIn("Bad approach X", b_tight["markdown"])
            self.assertIn("Waiting for DBA approval", b_tight["markdown"])

            # Gemini-hook JSON format is valid JSON
            gh = json.loads(_state_cli("brief", str(repo), "--format", "gemini-hook"))
            self.assertIn("hookSpecificOutput", gh)

            # Session-start compound command
            ss = json.loads(_state_cli("session-start", str(repo), "--format", "json"))
            self.assertTrue(ss["brief"]["has_task"])

            # Lifecycle: handoff -> complete clears stale HANDOFF.md; block/cancel/reopen/prune work
            _state_cli("handoff", str(repo), "--recipient", "agent-b", "--summary", "Half done", "--next", "Finish")
            _state_cli("accept", str(repo), "--owner", "agent-b")
            _state_cli("complete", str(repo), "--result", "All done")
            ho_md = (repo / ".agent-state" / "HANDOFF.md").read_text(encoding="utf-8")
            self.assertIn("No active handoff", ho_md)

            _state_cli("reopen", str(repo), "--task-id", t1, "--owner", "agent-c")
            _state_cli("block", str(repo), "--reason", "CI down")
            _state_cli("accept", str(repo), "--task-id", t1, "--owner", "agent-c")
            _state_cli("cancel", str(repo), "--reason", "Superseded")
            pr = json.loads(_state_cli("prune", str(repo), "--keep-completed", "0"))
            self.assertEqual(pr["pruned"], 1)

    def test_prompt_cache_parity_thresholds_usage_and_provider_discount(self):
        # All secret types fail strict lint (100% parity with security.py)
        for sample in (
            "token = glpat-abcdef1234567890abcd",
            "auth = npm_1234567890abcdefghij12345",
            "hf = hf_1234567890abcdefghij12345",
            "stripe = rk_live_1234567890abcdef12",
            "jwt = eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "url = postgres://admin:SuperSecretPass99@prod.db:5432/app",
            "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        ):
            res = prompt_cache.lint_prefix(sample, "", provider="anthropic")
            self.assertFalse(res["ok"], f"Should have caught secret: {sample}")

        # "Retry 3 times" policy prose must NOT trigger volatile_counter false positive
        res_prose = prompt_cache.lint_prefix("Retry 3 times with backoff.\n", "", provider="anthropic")
        self.assertFalse(any(i["kind"] == "volatile_counter" for i in res_prose["issues"]))

        # Anthropic 2026 thresholds: Haiku 4.5 & Opus 4.5 require 4096
        self.assertEqual(prompt_cache.lint_prefix("hi", "", model="claude-haiku-4-5")["min_threshold_tokens"], 4096)
        self.assertEqual(prompt_cache.lint_prefix("hi", "", model="claude-opus-4-5")["min_threshold_tokens"], 4096)
        self.assertEqual(prompt_cache.lint_prefix("hi", "", model="claude-sonnet-4-5")["min_threshold_tokens"], 1024)

        # OpenAI Responses API & Gemini REST camelCase usage parsing
        p_oai = prompt_cache.parse_usage({"input_tokens": 3000, "output_tokens": 200, "input_tokens_details": {"cached_tokens": 2400}}, provider="openai")
        self.assertTrue(p_oai["cache_verified"])
        self.assertEqual(p_oai["cache_read_tokens"], 2400)

        p_gem = prompt_cache.parse_usage({"promptTokenCount": 4000, "cachedContentTokenCount": 3000, "candidatesTokenCount": 300}, provider="gemini")
        self.assertTrue(p_gem["cache_verified"])
        self.assertEqual(p_gem["cache_read_tokens"], 3000)

        # detect_provider word boundary fix
        self.assertEqual(prompt_cache.detect_provider("allenai/olmo1-7b"), "litellm")
        self.assertEqual(prompt_cache.detect_provider("custom-pro3-instruct"), "litellm")
        self.assertEqual(prompt_cache.detect_provider("o3-mini"), "openai")

        # OpenAI 50% discount reflected accurately in state.json telemetry sync!
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agent-state").mkdir()
            (repo / ".agent-state" / "state.json").write_text(json.dumps({"schema_version": 2, "active_task": None, "tasks": {}, "decisions": [], "blockers": [], "telemetry": {}}), encoding="utf-8")
            prompt_cache.record_usage(repo, name="oai", provider="openai", model="gpt-4o", tier="medium", usage={"prompt_tokens": 100000, "completion_tokens": 0, "prompt_tokens_details": {"cached_tokens": 100000}})
            st = json.loads((repo / ".agent-state" / "state.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(st["telemetry"]["estimated_cost_usd"], 0.15, places=4)


class TestAuditRegressionsMCPHooksInstaller(unittest.TestCase):
    def test_mcp_header_order_protocol_negotiation_and_write_tools(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "app.py").write_text("def greet(): return 'hi'\n", encoding="utf-8")
            proc = subprocess.Popen([sys.executable, str(ROOT / "mcp" / "server.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert proc.stdin and proc.stdout
            try:
                # Protocol negotiation (2025-03-26)
                proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}) + "\n").encode("utf-8"))
                proc.stdin.flush()
                init = json.loads(proc.stdout.readline().decode("utf-8"))
                self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")

                # LSP framing with Content-Type BEFORE Content-Length!
                raw = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}}).encode("utf-8")
                proc.stdin.write(f"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\nContent-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
                proc.stdin.flush()
                hdr = proc.stdout.readline().decode("ascii")
                self.assertTrue(hdr.lower().startswith("content-length:"))
                ln = int(hdr.split(":", 1)[1].strip())
                proc.stdout.readline()
                pong = json.loads(proc.stdout.read(ln).decode("utf-8"))
                self.assertEqual(pong["result"], {})

                # Full write workflow over MCP: start -> record_decision -> handoff -> session_start -> accept -> complete
                for rid, tname, targs in (
                    (3, "ae_start_task", {"repo": str(repo), "objective": "MCP flow", "owner": "bot-a"}),
                    (4, "ae_record_decision", {"repo": str(repo), "title": "Use MCP", "rationale": "Single protocol"}),
                    (5, "ae_handoff", {"repo": str(repo), "summary": "Ready", "next": "Verify", "recipient": "bot-b"}),
                    (6, "ae_session_start", {"repo": str(repo)}),
                    (7, "ae_accept_task", {"repo": str(repo), "owner": "bot-b"}),
                    (8, "ae_complete_task", {"repo": str(repo), "result": "Verified"}),
                ):
                    proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": tname, "arguments": targs}}) + "\n").encode("utf-8"))
                    proc.stdin.flush()
                    r = json.loads(proc.stdout.readline().decode("utf-8"))
                    self.assertFalse(r["result"]["isError"], f"{tname} failed: {r}")
            finally:
                proc.stdin.close()
                proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                proc.wait(timeout=5)

    def test_hooks_worktree_non_destructive_merge_and_gemini_schema(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "main-repo"
            base.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=base, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=base, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=base, check=True)
            (base / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=base, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=base, check=True)

            wt = Path(td) / "wt-1"
            subprocess.run(["git", "worktree", "add", "-q", "-b", "feat", str(wt)], cwd=base, check=True)
            res_wt = setup_hooks.manage_git_hooks(wt)
            self.assertEqual(len(res_wt["actions"]), 3)

            # Non-destructive merge preserves existing user hooks across repeated writes
            claude_file = base / ".claude" / "settings.local.json"
            claude_file.parent.mkdir(parents=True)
            claude_file.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo keep-me"}]}]}}), encoding="utf-8")
            gen = setup_hooks.generate_runtime_hooks("claude", base)
            merged1 = setup_hooks.merge_runtime_hooks(json.loads(claude_file.read_text(encoding="utf-8")), gen["config"]["hooks"])
            merged2 = setup_hooks.merge_runtime_hooks(merged1, gen["config"]["hooks"])
            self.assertEqual(len(merged2["hooks"]["SessionStart"]), 2)
            self.assertIn("echo keep-me", json.dumps(merged2["hooks"]["SessionStart"]))

            # Gemini CLI official nested schema + valid JSON stdout on execution (SessionStart injects ae resume context!)
            gem = setup_hooks.generate_runtime_hooks("gemini", base)
            self.assertIn("hooks", gem["config"]["hooks"]["SessionStart"][0])
            self.assertEqual(gem["config"]["hooks"]["AfterTool"][0]["matcher"], "write_file|replace")
            cmd_resume = gem["config"]["hooks"]["SessionStart"][0]["hooks"][0]["command"]
            cmd_idx = gem["config"]["hooks"]["AfterTool"][0]["hooks"][0]["command"]
            r1 = subprocess.run(cmd_resume, shell=True, capture_output=True, text=True, check=True)
            r2 = subprocess.run(cmd_idx, shell=True, capture_output=True, text=True, check=True)
            j1 = json.loads(r1.stdout)
            self.assertIn("hookSpecificOutput", j1)
            self.assertIn("Project Map", j1["hookSpecificOutput"]["additionalContext"])
            self.assertEqual(json.loads(r2.stdout), {})

    def test_installer_verify_uninstall_and_standalone_mcp(self):
        with tempfile.TemporaryDirectory() as td:
            skills_dst = Path(td) / "skills"
            mcp_dst = Path(td) / "mcp"
            res = install.install_skills(skills_dst, force=True, verify=True, install_mcp=True, mcp_target_dir=mcp_dst)
            self.assertTrue(res["verified"])
            srv = mcp_dst / "server.py"
            self.assertTrue(srv.is_file())
            r = subprocess.run([sys.executable, str(srv), "--list-tools"], capture_output=True, text=True, check=True)
            self.assertGreaterEqual(json.loads(r.stdout)["tool_count"], 30)

            un = install.uninstall_skills(skills_dst)
            self.assertEqual(len(un["actions"]), 3)
            self.assertFalse((skills_dst / "local-context-index").exists())


if __name__ == "__main__":
    unittest.main()
