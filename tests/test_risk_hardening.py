"""Regression tests for the 4 risk-hardening upgrades:
1. Anti-tunnel-vision compression (`ae run` warning/setup retention + `--verbose`, `ae slice --with-header`, asymmetric `trace-pack` window)
2. Prompt-cache hygiene (`ae doctor` + `ae cache lint` dynamic `@`-include detection, byte-stable `ae brief`, gross savings disclosure)
3. Audit maintenance resilience (Tier-1/Tier-2 classification, Tier-1 client fixtures, silent schema-drift warnings)
4. End-to-end LLM A/B evaluation harness (`benchmarks/eval_llm_ab.py`) & real-repo warning fidelity check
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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _rel in (
    "skills/local-context-index/scripts",
    "skills/adaptive-orchestration-handoff/scripts",
    "skills/prompt-cache-manager/scripts",
    "scripts",
    "benchmarks",
):
    _p = str(ROOT / _rel)
    if _p not in sys.path:
        sys.path.insert(0, _p)

import agent_state  # noqa: E402
import benchmark_efficiency  # noqa: E402
import cache_payload  # noqa: E402
import compact_run  # noqa: E402
import context_doctor  # noqa: E402
import context_index  # noqa: E402
import eval_llm_ab  # noqa: E402
import prompt_cache  # noqa: E402
import transcript_audit  # noqa: E402
from _ae_core import savings  # noqa: E402


class TestRiskHardening(unittest.TestCase):
    def test_1_compact_run_preserves_distant_fixture_warnings_and_verbose_mode(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            script = repo / "fixture_warn_fail.py"
            script.write_text(
                "import sys\n"
                "for i in range(45):\n"
                "    print(f'✓ pass_case_{i:02d} ... ok')\n"
                "print('WARNING: fixture db_pool fell back to in-memory sqlite (conftest.py:14)')\n"
                "for i in range(45, 95):\n"
                "    print(f'✓ pass_case_{i:02d} ... ok')\n"
                "print('Traceback (most recent call last):')\n"
                "print('  File \"src/repo.py\", line 12, in save')\n"
                "print('AssertionError: expected persisted row count 1, got 0')\n"
                "print('FAILED (failures=1) - Ran 96 tests')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            res = compact_run.run_compact(repo, [sys.executable, str(script)], budget_tokens=380)
            self.assertEqual(res["exit_code"], 1)
            self.assertLessEqual(res["compact_tokens_est"], 380)
            self.assertGreaterEqual(res["warnings_detected"], 1)
            self.assertGreaterEqual(res["warnings_included"], 1)
            self.assertIn("fixture db_pool fell back to in-memory sqlite", res["output"])
            self.assertIn("AssertionError: expected persisted row count 1, got 0", res["output"])

            # When many distinct warnings exceed budget, an explicit omission notice must appear (never silent drop!)
            many_warns = "\n".join(
                [f"WARNING: distant fixture warning number {i} in module_{i}.py" for i in range(25)]
                + [f"✓ pass_{i} ... ok" for i in range(60)]
                + ["Traceback (most recent call last):", "AssertionError: final failure", "FAILED (failures=1)"]
            )
            comp_many, stats_many = compact_run.compress_command_output(many_warns, exit_code=1, budget_tokens=220)
            self.assertGreater(stats_many["warnings_omitted"], 0)
            self.assertIn("warning/setup line(s) omitted", comp_many)
            self.assertIn("AssertionError: final failure", comp_many)

            # `--verbose` raises default budget (>=1600) cleanly AND uses `failure_verbose` when compressing under tighter budget
            res_v = compact_run.run_compact(repo, [sys.executable, str(script)], verbose=True)
            self.assertTrue(res_v["verbose"])
            self.assertGreaterEqual(res_v["budget_tokens"], 1600)
            self.assertIn("fixture db_pool fell back to in-memory sqlite", res_v["output"])

            res_vc = compact_run.run_compact(repo, [sys.executable, str(script)], budget_tokens=380, verbose=True)
            self.assertEqual(res_vc["mode"], "failure_verbose")
            self.assertIn("fixture db_pool fell back to in-memory sqlite", res_vc["output"])

            # Passing run still surfaces fixture warnings
            pass_warn = "\n".join(
                [f"✓ ok_{i} ... ok" for i in range(90)]
                + ["DeprecationWarning: legacy auth header will be removed in v2"]
                + [f"✓ ok_{i} ... ok" for i in range(90, 140)]
                + ["Ran 140 tests in 0.3s", "OK"]
            )
            comp_ok, stats_ok = compact_run.compress_command_output(pass_warn, exit_code=0, budget_tokens=250)
            self.assertIn("DeprecationWarning: legacy auth header", comp_ok)
            self.assertGreaterEqual(stats_ok["warnings_included"], 1)

    def test_2_slice_with_header_and_asymmetric_trace_window(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "worker.py").write_text(
                "import json\n"
                "from pathlib import Path\n\n"
                "DEFAULT_MAX_RETRIES = 0\n"
                "API_VERSION = 'v2'\n\n"
                + "\n".join(f"def helper_{i}(v):\n    return v + {i}\n" for i in range(25))
                + "\nclass JobWorker:\n"
                "    def __init__(self):\n"
                "        self.retries = DEFAULT_MAX_RETRIES\n\n"
                + "\n".join(f"    def _pad_{i}(self):\n        return {i}\n" for i in range(12))
                + "\n    def execute(self, payload: dict) -> str:\n"
                "        return json.dumps(payload)\n",
                encoding="utf-8",
            )
            # Also create a >70-line function to verify asymmetric pre-crash trace window
            long_fn_lines = ["def deep_compute(x: int) -> int:"]
            for i in range(1, 75):
                long_fn_lines.append(f"    v_{i} = x + {i}")
            long_fn_lines.append("    raise ValueError('boom at end')")
            (repo / "src" / "long_mod.py").write_text("\n".join(long_fn_lines) + "\n", encoding="utf-8")

            context_index.index(repo)

            sl_plain = context_index.slice_file(repo, "src/worker.py:JobWorker.execute", context=0)
            self.assertFalse(sl_plain["with_header"])
            self.assertNotIn("DEFAULT_MAX_RETRIES", sl_plain["text"])

            sl_hdr = context_index.slice_file(repo, "src/worker.py:JobWorker.execute", context=0, with_header=True, max_tokens=260)
            self.assertTrue(sl_hdr["with_header"])
            self.assertLessEqual(sl_hdr["slice_tokens_est"], 260)
            self.assertIn("imports:", sl_hdr["text"])
            self.assertIn("DEFAULT_MAX_RETRIES = 0", sl_hdr["text"])
            self.assertIn("enclosing class", sl_hdr["text"])
            self.assertIn("class JobWorker", sl_hdr["text"])
            self.assertIn("constructor", sl_hdr["text"])
            self.assertIn("def __init__(self)", sl_hdr["text"])
            self.assertIn("return json.dumps(payload)", sl_hdr["text"])

            # Multi-slice forwards with_header cleanly
            ms = context_index.slice_many(repo, ["src/worker.py:JobWorker.execute"], context=0, with_header=True, max_tokens=300)
            self.assertIn("DEFAULT_MAX_RETRIES = 0", ms["slices"][0]["text"])

            # Asymmetric trace-pack window: crash at line 76 of a >70-line fn preserves >=6 lines before crash!
            trace = f'Traceback (most recent call last):\n  File "{repo / "src" / "long_mod.py"}", line 76, in deep_compute\nValueError: boom at end\n'
            tp = context_index.trace_pack(repo, trace, budget_tokens=600, max_frames=2, context=3)
            self.assertEqual(tp["frames_included"], 1)
            lo_s, hi_s = tp["sections"][0]["lines"].split("-")
            self.assertLessEqual(int(lo_s), 70)  # >= 6 lines before crash line 76
            self.assertIn("v_70 = x + 70", tp["sections"][0]["content"])
            self.assertIn(">>> 76:", tp["sections"][0]["content"])

    def test_3_prompt_cache_dynamic_includes_and_byte_stable_brief(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "proj"
            fake_home = base / "home"
            repo.mkdir()
            fake_home.mkdir()

            # 1) CLAUDE.md with dynamic `@`-import of CHECKPOINT.md -> flagged as high prompt-cache finding!
            (repo / "CLAUDE.md").write_text(
                "# Project Rules\n@.agent-state/CHECKPOINT.md\n@HANDOFF.md\n",
                encoding="utf-8",
            )
            rep = context_doctor.run_doctor(repo, home=fake_home, include_global=False)
            dyn_findings = [f for f in rep["findings"] if f["area"] == "prompt-cache" and "Dynamic state/checkpoint include" in f["message"]]
            self.assertEqual(len(dyn_findings), 1)
            self.assertEqual(dyn_findings[0]["severity"], "high")
            self.assertIn("dynamic_state_include", rep["rules_files"][0]["cache_busters"])

            # Normal prose mentioning CHECKPOINT.md (without `@` or include directive) must NOT false-positive!
            (repo / "CLAUDE.md").write_text(
                "# Project Rules\nUse `ae checkpoint` (writes CHECKPOINT.md) and `ae brief` on demand.\n",
                encoding="utf-8",
            )
            rep_clean = context_doctor.run_doctor(repo, home=fake_home, include_global=False)
            self.assertFalse(any("dynamic_state_include" in f["cache_busters"] for f in rep_clean["rules_files"]))

            # 2) Parity in `cache_payload.lint_prefix`
            lint_bad = cache_payload.lint_prefix("System rules\n@.agent-state/CHECKPOINT.md\n", "", provider="anthropic")
            self.assertFalse(lint_bad["ok"])
            self.assertTrue(any(i["kind"] == "dynamic_state_include" for i in lint_bad["issues"]))

            # 3) Byte-stable `ae brief` even with a warm cache prefix (no ticking ttl_remaining_s!)
            agent_state.main(["start", str(repo), "--owner", "a1", "--objective", "Keep brief stable"])
            prompt_cache.register_prefix(repo, name="core", l0_static="Static rules " * 300, provider="anthropic", model="claude-sonnet-4")
            prompt_cache.record_usage(
                repo, name="core", provider="anthropic", model="claude-sonnet-4",
                usage={"input_tokens": 100, "cache_read_input_tokens": 1200, "output_tokens": 50},
            )
            _, st, _ = agent_state.load_state_readonly(repo)
            b1 = agent_state.build_brief(repo, st)
            time.sleep(1.05)
            b2 = agent_state.build_brief(repo, st)
            self.assertEqual(b1["markdown"], b2["markdown"])
            self.assertIn("warm)", b1["markdown"])
            self.assertNotIn("s left", b1["markdown"])

            # 4) Savings receipt discloses gross I/O vs net cache hit audit
            card = savings.format_savings_card({
                "window": "7d", "events": 2, "raw_tokens_est": 5000, "output_tokens_est": 500,
                "saved_tokens_est": 4500, "savings_pct": 90.0, "est_usd_saved": 0.0135,
                "by_command": [{"cmd": "run", "calls": 2, "saved_tokens": 4500, "savings_pct": 90.0}],
                "top_repos": [{"repo": "proj", "saved_tokens": 4500}],
            })
            self.assertIn("gross I/O savings", card)
            self.assertIn("ae audit", card)

    def test_4_audit_tier1_fixtures_and_schema_drift_warning(self):
        self.assertEqual(transcript_audit.CLIENT_SUPPORT_TIERS["claude"], "tier1")
        self.assertEqual(transcript_audit.CLIENT_SUPPORT_TIERS["codex"], "tier1")
        self.assertEqual(transcript_audit.CLIENT_SUPPORT_TIERS["gemini"], "tier1")
        self.assertEqual(transcript_audit.CLIENT_SUPPORT_TIERS["antigravity"], "tier1")
        self.assertEqual(transcript_audit.CLIENT_SUPPORT_TIERS["cursor"], "tier2")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # Tier-1 fixtures: Claude, Codex, Gemini JSON, Antigravity
            fixtures = {
                "claude": (
                    base / "claude.jsonl",
                    json.dumps({"message": {"model": "claude-sonnet-4", "usage": {"input_tokens": 1200, "cache_read_input_tokens": 6000, "output_tokens": 200}, "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "/repo/a.py"}}]}}),
                ),
                "codex": (
                    base / "codex.jsonl",
                    json.dumps({"model": "gpt-5", "payload": {"usage": {"input_tokens": 2000, "output_tokens": 150, "input_tokens_details": {"cached_tokens": 1500}}}, "tool": "exec_command", "arguments": {"cmd": "pytest"}, "output": "OK"}),
                ),
                "gemini": (
                    base / "gemini.json",
                    json.dumps({"messages": [{"model": "gemini-3-pro", "usageMetadata": {"promptTokenCount": 3000, "cachedContentTokenCount": 2000, "candidatesTokenCount": 250}, "tool_calls": [{"name": "read_file", "args": {"Path": "/repo/b.py"}}]}]}),
                ),
                "antigravity": (
                    base / "ag.jsonl",
                    json.dumps({"type": "planner_response", "model": "gemini-4", "input_tokens": 1500, "cache_read_tokens": 8000, "output_tokens": 300, "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}]}),
                ),
            }
            for src, (fp, payload) in fixtures.items():
                fp.write_text(payload + "\n", encoding="utf-8")
                res = transcript_audit.analyze_transcript(fp, source=src)
                self.assertEqual(res["support_tier"], "tier1")
                self.assertIsNone(res["schema_warning"], f"Unexpected schema warning for {src}: {res}")
                self.assertTrue(res["api_usage_found"], f"Expected API usage parsed for {src}")
                self.assertGreater(res["tool_events_parsed"], 0, f"Expected tool event parsed for {src}")

            # Unknown / mutated transcript schema (>=5 records, 0 tool/usage events) MUST emit schema_warning!
            drifted = base / "cursor_v99.jsonl"
            drifted.write_text(
                "\n".join(json.dumps({"evt": "turn_blob", "seq": i, "opaque_v99": {"blob": "x" * 20}}) for i in range(8)) + "\n",
                encoding="utf-8",
            )
            rep_drift = transcript_audit.analyze_transcript(drifted, source="cursor")
            self.assertEqual(rep_drift["support_tier"], "tier2")
            self.assertIsNotNone(rep_drift["schema_warning"])
            self.assertIn("schema may have changed", rep_drift["schema_warning"])

            audit_rep = transcript_audit.audit_sessions(source="path", explicit_path=drifted)
            self.assertEqual(len(audit_rep["schema_warnings"]), 1)
            compact = transcript_audit.format_compact_audit(audit_rep)
            card = transcript_audit.format_card_audit(audit_rep)
            self.assertIn("Schema-Drift Warnings", compact)
            self.assertIn("Schema drift", card)

    def test_5_e2e_llm_ab_harness_and_real_benchmark_warning_fidelity(self):
        rep = eval_llm_ab.run_ab_eval(mode="mock")
        self.assertEqual(rep["summary"]["baseline"]["tasks"], 6)
        self.assertEqual(rep["summary"]["baseline"]["solve_rate_pct"], 100.0)
        self.assertEqual(rep["summary"]["ae"]["solve_rate_pct"], 100.0)
        self.assertGreater(rep["summary"]["input_token_reduction_pct"], 30.0)
        self.assertGreaterEqual(rep["summary"]["ae"]["total_escalations"], 3)
        md = eval_llm_ab.format_markdown(rep)
        self.assertIn("End-to-End A/B Coding Evaluation", md)
        self.assertIn("fixture_warning_bug", md)
        self.assertIn("module_constant_side_effect", md)
        self.assertIn("ts_di_config_bug", md)

        # Real-repo benchmark now also verifies distant fixture warning preservation!
        rb = benchmark_efficiency.run_real_repo_benchmark(ROOT)
        self.assertTrue(rb["fidelity_checks"]["fixture_warning_preserved"])
        self.assertTrue(rb["fidelity_checks"]["all_passed"])

    def test_6_live_chat_completion_gemini_rest(self):
        captured = {}

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return json.dumps({
                    "candidates": [{"content": {"parts": [{"text": '{"action":"finish"}'}]}}],
                    "usageMetadata": {
                        "promptTokenCount": 120,
                        "cachedContentTokenCount": 60,
                        "candidatesTokenCount": 15,
                    },
                }).encode("utf-8")

        def _fake_urlopen(req, timeout=60):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp()

        msgs = [
            {"role": "system", "content": "Be concise."},
            {"role": "user", "content": "Fix bug."},
            {"role": "assistant", "content": "Checking."},
        ]
        with mock.patch.dict(sys.modules, {"litellm": None}), mock.patch.dict(
            os.environ, {"GEMINI_API_KEY": "test-gem-key"}, clear=False
        ), mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            text, usage = eval_llm_ab._live_chat_completion("gemini/gemini-2.5-flash", msgs)

        self.assertIn("finish", text)
        self.assertEqual(
            captured["url"],
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        )
        self.assertEqual(captured["headers"].get("x-goog-api-key"), "test-gem-key")
        self.assertEqual(captured["body"]["systemInstruction"]["parts"][0]["text"], "Be concise.")
        self.assertEqual([c["role"] for c in captured["body"]["contents"]], ["user", "model"])
        self.assertEqual(usage["input_tokens"], 120)
        self.assertEqual(usage["cache_read_tokens"], 60)
        self.assertEqual(usage["output_tokens"], 15)
        self.assertTrue(usage["cache_verified"])


if __name__ == "__main__":
    unittest.main()
