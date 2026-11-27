import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/adaptive-orchestration-handoff/scripts"))
import agent_state  # noqa: E402
import llm_adapter  # noqa: E402
import route_task  # noqa: E402


def _run_state_cli(*args: str) -> str:
    buf = io.StringIO()
    with redirect_stdout(buf):
        agent_state.main(list(args))
    return buf.getvalue().strip()


class TestAdaptiveRouting(unittest.TestCase):
    def setUp(self):
        self.cfg = route_task.load_config()

    def test_tier_selection_and_risk_floors(self):
        # Routine typo -> low/fast
        d_low = route_task.choose("Fix typo in README docstring", "auto", "low", self.cfg, phase="docs")
        self.assertEqual(d_low["tier"], "low")
        self.assertEqual(d_low["model_alias"], "fast")

        # Standard feature implementation with medium risk MUST stay medium (balanced), never under-routed to low!
        d_med = route_task.choose("Add pagination query parameter to items endpoint", "auto", "medium", self.cfg, phase="implement")
        self.assertEqual(d_med["tier"], "medium")
        self.assertEqual(d_med["model_alias"], "balanced")

        # Sensitive path elevates even routine-looking task to high
        d_sens = route_task.choose("Update helper function", "auto", "medium", self.cfg, touched_paths=["src/auth/jwt_verify.py"])
        self.assertEqual(d_sens["tier"], "high")
        self.assertTrue(d_sens["independent_review_required"])

        # Substring false positives (AUTHORS.md, diagram.md) MUST NOT trigger sensitive-path high floor!
        d_fp = route_task.choose("Fix typo in diagram", "auto", "low", self.cfg, phase="docs", touched_paths=["AUTHORS.md", "docs/diagram.md"])
        self.assertEqual(d_fp["tier"], "low")

        # Critical keyword enforces human approval
        d_crit = route_task.choose("Drop table users in production deploy", "auto", "medium", self.cfg)
        self.assertEqual(d_crit["tier"], "critical")
        self.assertTrue(d_crit["human_approval_required"])

        # High blast-radius dependents escalates to high
        d_blast = route_task.choose("Update response serializer", "auto", "medium", self.cfg, dependents_count=12)
        self.assertEqual(d_blast["tier"], "high")

    def test_two_attempt_escalation_and_human_stop(self):
        d1 = route_task.choose("Fix formatting helper", "auto", "low", self.cfg, current_tier="low", failures=1)
        self.assertEqual(d1["tier"], "medium")
        self.assertEqual(d1["action"], "upshift")

        d2 = route_task.choose("Implement parser", "auto", "medium", self.cfg, current_tier="medium", failures=2)
        self.assertEqual(d2["tier"], "high")
        self.assertEqual(d2["action"], "upshift")

        d3 = route_task.choose("Debug deadlock", "auto", "high", self.cfg, current_tier="high", failures=2)
        self.assertEqual(d3["action"], "require_human")
        self.assertEqual(d3["tier"], "high")
        self.assertTrue(d3["human_approval_required"])

        # Low-scored follow-up after 2 failures on high must NOT regress tier down to low
        d4 = route_task.choose("Simple check", "auto", "low", self.cfg, current_tier="high", failures=2)
        self.assertEqual(d4["action"], "require_human")
        self.assertEqual(d4["tier"], "high")

    def test_cache_affinity_hysteresis(self):
        # Large 40k warm cache on medium ($0.30/1M cached = $0.012) vs cold switch to low ($0.25/1M) + output:
        # Specifically test a case where warm cache on high/medium is cheaper than cold switch on lower tier!
        # Warm 80k on medium (0.3/1M = $0.024) + 1.5k volatile + 1.2k out ($0.0465) vs low (0.25/1M = $0.020 -> actually cheaper!).
        # Compare 60k warm on medium vs cold low? Wait: low input ($0.25) < medium cached ($0.30)!
        # Let's test custom pricing where cached_input < lower tier cold input (realistic for Haiku $0.80 vs Sonnet cached $0.30!):
        custom_cfg = json.loads(json.dumps(self.cfg))
        custom_cfg["tiers"]["low"]["cost_per_1m"] = {"input": 0.80, "cached_input": 0.08, "output": 4.0}
        custom_cfg["tiers"]["medium"]["cost_per_1m"] = {"input": 3.00, "cached_input": 0.30, "output": 15.0}

        # Over 1 turn with 60,000 warm prefix tokens:
        # Stay on warm medium: 60k * 0.30/1M ($0.018) + 1.5k * 3/1M ($0.0045) + 1.2k * 15/1M ($0.018) = $0.0405
        # Cold switch to low:  60k * 0.80/1M ($0.048) + 1.5k * 0.8/1M ($0.0012) + 1.2k * 4/1M ($0.0048) = $0.0540
        # Staying warm IS cheaper!
        dec_stay = route_task.choose(
            "Fix typo in comment",
            "auto",
            "low",
            custom_cfg,
            phase="docs",
            current_tier="medium",
            warm_cache_tier="medium",
            warm_prefix_tokens=60000,
            expected_subsequent_turns=1,
        )
        self.assertEqual(dec_stay["action"], "stay_warm_cache")
        self.assertEqual(dec_stay["tier"], "medium")
        self.assertEqual(dec_stay["raw_target_tier"], "low")

        # Over 6 turns, amortizing cold write makes downshift to low cheaper -> MUST downshift!
        dec_down = route_task.choose(
            "Fix typo in comment",
            "auto",
            "low",
            custom_cfg,
            phase="docs",
            current_tier="medium",
            warm_cache_tier="medium",
            warm_prefix_tokens=60000,
            expected_subsequent_turns=6,
        )
        self.assertEqual(dec_down["action"], "downshift")
        self.assertEqual(dec_down["tier"], "low")

    def test_plan_routing_saves_cost(self):
        res = route_task.route_plan(
            ["Triage repo", "Fix typo in docs", "Refactor authentication security architecture", "Format file"],
            self.cfg,
        )
        self.assertEqual(res["step_count"], 4)
        self.assertGreater(res["estimated_cost_savings_pct"], 50.0)


class TestAgentStateAndHandoff(unittest.TestCase):
    def test_full_lifecycle_anti_duplication_drift_and_handoff(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "auth.py").write_text("def verify():\n    return True\n", encoding="utf-8")

            tid = _run_state_cli("start", str(repo), "--owner", "agent-a", "--objective", "Harden auth", "--own-files", "src/auth.py")
            self.assertTrue(tid.startswith("T-"))

            # Verify no literal escaped \n in rendered Markdown (regression test for prototype bug!)
            cur_md = (repo / ".agent-state" / "CURRENT_STATE.md").read_text(encoding="utf-8")
            self.assertNotIn("\\n", cur_md)
            self.assertIn("## Objective\nHarden auth", cur_md)

            # Update progress notes must persist across update calls (regression test for prototype overwrite bug!)
            _run_state_cli("update", str(repo), "--next", "Add lock", "--notes", "Found missing lock with sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345")
            cur_md2 = (repo / ".agent-state" / "CURRENT_STATE.md").read_text(encoding="utf-8")
            self.assertIn("Found missing lock", cur_md2)
            self.assertNotIn("sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ", cur_md2)
            self.assertIn("[REDACTED_TOKEN]", cur_md2)

            # Parallel task conflict detection on overlapping owned_files
            with self.assertRaises(SystemExit):
                _run_state_cli("start", str(repo), "--parallel", "--owner", "agent-z", "--objective", "Edit auth too", "--own-files", "src/auth.py")

            # Disjoint parallel task succeeds
            tid2 = _run_state_cli("start", str(repo), "--parallel", "--owner", "agent-z", "--objective", "Edit docs", "--own-files", "README.md")
            self.assertTrue(tid2.startswith("T-"))

            # Record inspection, failed attempt, check, and structured decision + superseding
            _run_state_cli("record-inspection", str(repo), "--task-id", tid, "--path", "src/auth.py", "--lines", "1-2", "--finding", "verify always returns True")
            _run_state_cli("record-attempt", str(repo), "--task-id", tid, "--approach", "Use global bool", "--outcome", "failed", "--reason", "Not thread-safe")
            chk_out = json.loads(_run_state_cli("record-check", str(repo), "--task-id", tid, "--cmd", "python3 -m unittest", "--exit-code", "0", "--summary", "1 passed"))
            self.assertEqual(chk_out["check"]["cmd"], "python3 -m unittest")
            self.assertEqual(chk_out["check"]["exit_code"], 0)
            # Verify record-check actually persisted and reset failures_count to 0!
            st_chk = json.loads((repo / ".agent-state" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(len(st_chk["tasks"][tid]["verified_checks"]), 1)
            self.assertEqual(st_chk["tasks"][tid]["failures_count"], 0)
            d1_out = json.loads(_run_state_cli("decision", str(repo), "--task-id", tid, "--title", "Use lock", "--rationale", "Prevents race", "--files", "src/auth.py"))
            self.assertEqual(d1_out["decision_id"], "D-001")
            d2_out = json.loads(_run_state_cli("decision", str(repo), "--task-id", tid, "--title", "Use RLock", "--rationale", "Supports reentrant calls", "--supersedes", "D-001", "--files", "src/auth.py"))
            self.assertEqual(d2_out["decision_id"], "D-002")

            # Handoff from Agent A -> Agent B
            ho = json.loads(
                _run_state_cli(
                    "handoff",
                    str(repo),
                    "--task-id",
                    tid,
                    "--recipient",
                    "agent-b",
                    "--summary",
                    "Lock design ready",
                    "--next",
                    "Implement RLock in verify()",
                    "--entry-points",
                    "src/auth.py:1-2",
                )
            )
            self.assertEqual(ho["handoff_number"], 1)
            self.assertTrue((repo / ".agent-state" / "handoff.json").is_file())
            self.assertTrue((repo / ".agent-state" / "handoffs" / f"{tid}-1.md").is_file())

            # Agent B runs brief BEFORE file changes -> zero drift, sees failed approach & active D-002
            brief1 = json.loads(_run_state_cli("brief", str(repo), "--task-id", tid, "--format", "json"))
            self.assertEqual(brief1["drifted_files"], [])
            self.assertEqual(brief1["unchanged_inspected_count"], 1)
            self.assertEqual(brief1["failed_approaches_count"], 1)
            self.assertIn("Use RLock", brief1["markdown"])
            self.assertIn("Use global bool", brief1["markdown"])

            # External edit modifies src/auth.py -> brief immediately flags drift!
            (repo / "src" / "auth.py").write_text("def verify():\n    return False\n", encoding="utf-8")
            brief2 = json.loads(_run_state_cli("brief", str(repo), "--task-id", tid, "--format", "json"))
            self.assertEqual(len(brief2["drifted_files"]), 1)
            self.assertEqual(brief2["drifted_files"][0]["status"], "modified_since_inspection")

            # Agent B accepts task & completes it
            acc = json.loads(_run_state_cli("accept", str(repo), "--task-id", tid, "--owner", "agent-b", "--tier", "high"))
            self.assertEqual(acc["status"], "in_progress")
            self.assertEqual(acc["owner"], "agent-b")

            _run_state_cli("complete", str(repo), "--task-id", tid, "--result", "Implemented RLock and verified tests.")
            comp_md = (repo / ".agent-state" / "COMPLETED.md").read_text(encoding="utf-8")
            self.assertIn("Implemented RLock", comp_md)

            # Accepting a completed task MUST be rejected!
            with self.assertRaises(SystemExit):
                _run_state_cli("accept", str(repo), "--task-id", tid, "--owner", "agent-c")

            # Read-only brief/status on a brand-new clean repo MUST NOT create `.agent-state/`!
            with tempfile.TemporaryDirectory() as clean_td:
                clean_repo = Path(clean_td)
                b_clean = json.loads(_run_state_cli("brief", str(clean_repo), "--format", "json"))
                self.assertFalse(b_clean["has_task"])
                self.assertFalse((clean_repo / ".agent-state").exists())

            # Path-traversal task ID MUST be rejected!
            with self.assertRaises(SystemExit):
                _run_state_cli("brief", str(repo), "--task-id", "../evil")

    def test_v1_state_migration(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            sd = repo / ".agent-state"
            sd.mkdir()
            (sd / "state.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "active_task": "T-legacy1",
                        "tasks": {
                            "T-legacy1": {
                                "id": "T-legacy1",
                                "status": "in_progress",
                                "owner": "old-agent",
                                "objective": "Legacy work",
                                "criteria": "Done",
                                "next": "Continue",
                                "files": ["a.py"],
                                "tests": [],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            st_out = json.loads(_run_state_cli("status", str(repo)))
            self.assertEqual(st_out["schema_version"], 2)
            self.assertEqual(st_out["active_task"], "T-legacy1")

    def test_concurrent_decision_writes_are_atomic_and_lossless(self):
        import subprocess

        script = str(ROOT / "skills/adaptive-orchestration-handoff/scripts/agent_state.py")
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _run_state_cli("init", str(repo))

            procs = [
                subprocess.Popen(
                    [sys.executable, script, "decision", str(repo), "--title", f"Decision {idx}", "--rationale", f"Reason {idx}"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for idx in range(10)
            ]
            for p in procs:
                out, err = p.communicate(timeout=15)
                self.assertEqual(p.returncode, 0, f"Child process failed: {err or out}")

            decs = json.loads(_run_state_cli("decisions", str(repo)))
            self.assertEqual(decs["count"], 10)
            titles = {d["title"] for d in decs["decisions"]}
            self.assertEqual(len(titles), 10)


class TestLLMAdapterOfflineAndMocked(unittest.TestCase):
    def test_prepare_request_provider_caching_and_lint(self):
        req_anth = llm_adapter.prepare_request("claude-sonnet-4", "Static rules", "Dynamic diff", "Fix bug", project_prefix="Repo map")
        self.assertEqual(req_anth["provider"], "anthropic")
        self.assertEqual(req_anth["messages"][0]["content"][0]["cache_control"], {"type": "ephemeral"})
        # Dynamic context MUST be in user role, never system role!
        self.assertEqual([m["role"] for m in req_anth["messages"]], ["system", "user"])

        # Whitespace-only project_prefix MUST NOT emit an empty cache_control block
        req_ws = llm_adapter.prepare_request("claude-sonnet-4", "Static rules", "", "Fix bug", project_prefix="   \n  ")
        self.assertEqual(len(req_ws["messages"][0]["content"]), 1)

        # prefix_id MUST match prompt_cache.compute_prefix_id identically!
        sys.path.insert(0, str(ROOT / "skills/prompt-cache-manager/scripts"))
        import prompt_cache  # noqa: E402
        expected_pid, _ = prompt_cache.compute_prefix_id(prompt_cache.canonicalize_text("Static rules"), prompt_cache.canonicalize_text("Repo map"))
        self.assertEqual(req_anth["prefix_id"], expected_pid)

        req_oai = llm_adapter.prepare_request("gpt-5", "Static rules", "Dynamic diff", "Fix bug")
        self.assertEqual(req_oai["provider"], "openai")
        self.assertTrue(req_oai["extra_kwargs"]["prompt_cache_key"].startswith("pfx-"))

        with self.assertRaises(ValueError):
            llm_adapter.prepare_request("claude-sonnet-4", "Timestamp 2026-11-27T14:00:00Z", "", "Task", strict_cache_lint=True)

    def test_fallback_and_escalation_with_mock_litellm(self):
        calls = []

        class MockLiteLLM:
            def completion(self, model, messages, **kwargs):
                calls.append(model)
                if model == "primary-fast":
                    raise RuntimeError("429 rate limit")
                content = "bad output" if model == "fallback-fast" else "VALID_RESULT"
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
                    usage={"input_tokens": 200, "cache_read_input_tokens": 1500, "output_tokens": 50},
                )

        old_env = {k: os.environ.get(k) for k in ("AGENT_MODEL_FAST", "AGENT_MODEL_FAST_FALLBACK", "AGENT_MODEL_BALANCED")}
        try:
            os.environ["AGENT_MODEL_FAST"] = "primary-fast"
            os.environ["AGENT_MODEL_FAST_FALLBACK"] = "fallback-fast"
            os.environ["AGENT_MODEL_BALANCED"] = "claude-sonnet-4"

            adapter = llm_adapter.LLMAdapter(litellm_module=MockLiteLLM())
            with tempfile.TemporaryDirectory() as td:
                repo = Path(td)
                res = adapter.complete_with_escalation(
                    "fast",
                    "Static system prompt",
                    "Diff",
                    "Do task",
                    validator=lambda text: "VALID_RESULT" in text,
                    repo=repo,
                    prefix_name="test-pfx",
                )
                self.assertTrue(res["validation_passed"])
                self.assertEqual(res["alias"], "balanced")
                self.assertEqual(calls, ["primary-fast", "fallback-fast", "claude-sonnet-4"])
                self.assertTrue(res["normalized_usage"]["cache_verified"])
                self.assertTrue((repo / ".agent-state" / "cache_registry.json").is_file())

                # max_escalations=0 with failing validator MUST return cleanly (never raise RuntimeError!)
                res_fail = adapter.complete_with_escalation(
                    "fast",
                    "Static system prompt",
                    "Diff",
                    "Do task",
                    validator=lambda _text: False,
                    max_escalations=0,
                )
                self.assertFalse(res_fail["validation_passed"])
                self.assertEqual(len(res_fail["escalation_attempts"]), 1)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
