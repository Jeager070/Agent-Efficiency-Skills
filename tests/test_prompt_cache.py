import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/prompt-cache-manager/scripts"))
import prompt_cache  # noqa: E402


class TestPromptCacheManager(unittest.TestCase):
    def test_lint_catches_all_cache_busters_and_secrets(self):
        bad_l0 = (
            "System instructions.\n"
            "Updated at: 2026-11-27T14:55:00Z\n"
            "Request: 123e4567-e89b-12d3-a456-426614174000\n"
            "Turn 4\n"
            "Path: /tmp/run_abc/out.json\n"
            "API: sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345\n"
            "```json\n{\"zebra\": 1, \"alpha\": 2}\n```\n"
        )
        res = prompt_cache.lint_prefix(bad_l0, "", provider="anthropic")
        self.assertFalse(res["ok"])
        kinds = {i["kind"] for i in res["issues"]}
        for expected in ("timestamp", "uuid_or_nonce", "volatile_counter", "ephemeral_path", "secret_leak", "unsorted_json", "below_min_cacheable_tokens"):
            self.assertIn(expected, kinds)

    def test_clean_prefix_passes_and_canonicalizes_deterministically(self):
        l0_a = ("Rule: verify tests before claiming pass.\r\n" * 130).strip()
        l0_b = ("Rule: verify tests before claiming pass.   \n" * 130).strip()
        ca = prompt_cache.canonicalize_text(l0_a)
        cb = prompt_cache.canonicalize_text(l0_b)
        self.assertEqual(ca, cb)
        res = prompt_cache.lint_prefix(ca, "", provider="anthropic", model="claude-sonnet")
        self.assertTrue(res["ok"])
        self.assertTrue(res["cacheable"])
        self.assertGreaterEqual(res["combined_tokens_est"], 1024)

    def test_register_diff_status_and_usage_parsers(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "AGENTS.md").write_text(("Always query local index before reading source files.\n" * 90), encoding="utf-8")
            (repo / ".agent-index").mkdir()
            (repo / ".agent-index" / "PROJECT_MAP.md").write_text("# Project Map\n\n- `src/auth.py`\n", encoding="utf-8")

            l0, l1, src_h = prompt_cache.assemble_layers(repo, l0_files=["AGENTS.md"], include_map=True)
            reg1 = prompt_cache.register_prefix(repo, "core", l0, l1, source_hashes=src_h, provider="anthropic", model="claude-sonnet")
            self.assertTrue(reg1["lint"]["cacheable"])
            self.assertEqual(reg1["version"], 1)

            # Record real Anthropic usage -> becomes warm!
            rec = prompt_cache.record_usage(
                repo,
                name="core",
                provider="anthropic",
                model="claude-sonnet",
                tier="medium",
                usage={"input_tokens": 300, "cache_read_input_tokens": 1200, "cache_creation_input_tokens": 0, "output_tokens": 250},
                ttl_seconds=300,
            )
            self.assertTrue(rec["cache_hit"])
            self.assertEqual(rec["parsed_usage"]["input_tokens"], 1500)
            self.assertEqual(rec["parsed_usage"]["cache_hit_rate_pct"], 80.0)
            self.assertGreater(rec["net_savings_usd"], 0)

            st = prompt_cache.cache_status(repo, name="core")
            self.assertEqual(st["prefixes"][0]["sessions"][0]["status"], "warm")
            self.assertEqual(st["prefixes"][0]["stale_sources"], [])

            # Also verify telemetry syncs into `.agent-state/state.json` when present
            (repo / ".agent-state" / "state.json").write_text(
                '{"schema_version": 2, "active_task": null, "tasks": {}, "decisions": [], "blockers": [], "telemetry": {"calls": 0, "input_tokens": 0, "cached_input_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0}}',
                encoding="utf-8",
            )
            prompt_cache.record_usage(
                repo,
                name="core",
                provider="anthropic",
                model="claude-sonnet",
                tier="medium",
                usage={"input_tokens": 100, "cache_read_input_tokens": 1200, "output_tokens": 80},
            )
            import json
            synced = json.loads((repo / ".agent-state" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(synced["telemetry"]["calls"], 1)
            self.assertEqual(synced["telemetry"]["cached_input_tokens"], 1200)

            hint = prompt_cache.get_warm_cache_hint(repo)
            self.assertIsNotNone(hint)
            self.assertEqual(hint["prefix_name"], "core")

            # Mutate PROJECT_MAP.md -> status flags stale_sources AND diff pinpoints exact line in L1!
            (repo / ".agent-index" / "PROJECT_MAP.md").write_text("# Project Map\n\n- `src/auth.py`\n- `src/billing.py`\n", encoding="utf-8")
            st2 = prompt_cache.cache_status(repo, name="core")
            self.assertIn("modified:.agent-index/PROJECT_MAP.md", st2["prefixes"][0]["stale_sources"])

            l0_new, l1_new, _ = prompt_cache.assemble_layers(repo, l0_files=["AGENTS.md"], include_map=True)
            d = prompt_cache.diff_prefixes(l0, l1, l0_new, l1_new)
            self.assertFalse(d["cache_intact"])
            self.assertEqual(d["diverged_layer"], "L1_PROJECT")
            self.assertGreater(d["preserved_prefix_tokens_est"], 900)

    def test_provider_payload_builders_and_usage_normalization(self):
        l0 = "Static rules."
        l1 = "Project map."
        l2 = "Diff chunk."
        task = "Fix bug."

        anth = prompt_cache.build_provider_payload(l0, l1, l2, task, provider="anthropic", ttl="1h")
        self.assertEqual(anth["payload"]["system"][0]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        self.assertEqual(len(anth["payload"]["system"]), 2)

        oai = prompt_cache.build_provider_payload(l0, l1, l2, task, provider="openai", retention="24h")
        self.assertTrue(oai["payload"]["prompt_cache_key"].startswith("pfx-"))
        self.assertEqual(oai["payload"]["prompt_cache_retention"], "24h")

        gem = prompt_cache.build_provider_payload(l0, l1, l2, task, provider="gemini")
        self.assertIn("explicit_cached_content_spec", gem["payload"])

        br = prompt_cache.build_provider_payload(l0, l1, l2, task, provider="bedrock")
        self.assertEqual(br["payload"]["system"][1], {"cachePoint": {"type": "default"}})

        # Usage normalization across OpenAI, Gemini, Bedrock, and unverified generic
        p_oai = prompt_cache.parse_usage({"prompt_tokens": 2000, "completion_tokens": 200, "prompt_tokens_details": {"cached_tokens": 1500}})
        self.assertTrue(p_oai["cache_verified"])
        self.assertEqual(p_oai["cache_read_tokens"], 1500)

        p_gem = prompt_cache.parse_usage({"prompt_token_count": 4000, "cached_content_token_count": 3000, "candidates_token_count": 400})
        self.assertTrue(p_gem["cache_verified"])
        self.assertEqual(p_gem["cache_hit_rate_pct"], 75.0)

        p_br = prompt_cache.parse_usage({"inputTokens": 500, "cacheReadInputTokens": 2000, "cacheWriteInputTokens": 0, "outputTokens": 100})
        self.assertTrue(p_br["cache_verified"])
        self.assertEqual(p_br["input_tokens"], 2500)

        p_unv = prompt_cache.parse_usage({"prompt_tokens": 1000, "completion_tokens": 100})
        self.assertFalse(p_unv["cache_verified"])
        self.assertEqual(p_unv["cache_read_tokens"], 0)

        # Provider auto-detection when provider=None
        self.assertEqual(prompt_cache.detect_provider("gpt-4o", None), "openai")
        self.assertEqual(prompt_cache.detect_provider("gemini-2.5-pro", None), "gemini")
        self.assertEqual(prompt_cache.detect_provider("claude-sonnet-4", None), "anthropic")

        # LiteLLM usage with cache_read_input_tokens=None MUST fall through to OpenAI cached_tokens!
        p_oai_none = prompt_cache.parse_usage(
            {"prompt_tokens": 2000, "completion_tokens": 150, "cache_read_input_tokens": None, "prompt_tokens_details": {"cached_tokens": 1600}}
        )
        self.assertTrue(p_oai_none["cache_verified"])
        self.assertEqual(p_oai_none["cache_read_tokens"], 1600)
        self.assertEqual(p_oai_none["output_tokens"], 150)

        # LiteLLM Anthropic usage with prompt_tokens/completion_tokens must preserve output_tokens!
        p_anth_ll = prompt_cache.parse_usage({"prompt_tokens": 2000, "completion_tokens": 300, "cache_read_input_tokens": 1500})
        self.assertTrue(p_anth_ll["cache_verified"])
        self.assertEqual(p_anth_ll["input_tokens"], 2000)
        self.assertEqual(p_anth_ll["output_tokens"], 300)

        # L2 volatile secret redaction & strict lint before redaction
        bp = prompt_cache.build_provider_payload(
            "Static rules",
            "Project map",
            "Debug log token=sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
            "Fix bug",
            provider="litellm",
            model="gpt-4o",
        )
        self.assertNotIn("sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ", str(bp["payload"]))
        # L2 volatile MUST NOT be placed in role:"system"
        self.assertEqual([m["role"] for m in bp["payload"]["messages"]], ["system", "user"])

        with tempfile.TemporaryDirectory() as td:
            r = Path(td)
            with self.assertRaises(SystemExit):
                prompt_cache.register_prefix(r, "bad", "Key: sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345", "", strict=True)


if __name__ == "__main__":
    unittest.main()
