# Provider Prompt Caching Reference

## Contents
- Provider Matrix
- Breakpoint & Prefix Rules
- Cache-Affinity vs Model-Switching Economics
- Diagnosing Cache Misses
- Registry Schema

## Provider Matrix

| Provider | Activation Mechanism | Min Prefix Threshold | Typical TTL | Typical Read Discount / Write Premium | Usage Metadata Fields |
|---|---|---|---|---|---|
| **Anthropic** | Explicit `cache_control: {"type": "ephemeral"}` (optional `"ttl": "1h"`) on up to 4 blocks | **1,024 tok** (Sonnet), **2,048 tok** (legacy Haiku), **4,096 tok** (Haiku 4.5, Opus 4.5/4.6) | 5 min (or 1h) | ~90% read discount; write **+25%** (5m) / **+100%** (1h) | `cache_read_input_tokens`, `cache_creation_input_tokens` |
| **OpenAI** | Automatic exact-prefix + `prompt_cache_key` routing + `prompt_cache_retention` (`in_memory` / `24h`) | 1,024 tok (128-tok increments) | 5–10 min (or 24h) | ~50%+ read discount (no write premium) | `prompt_tokens_details.cached_tokens` (Chat) or `input_tokens_details.cached_tokens` (Responses API) |
| **Gemini** | Implicit prefix caching (automatic) + Explicit `CachedContent` resource (`caches.create`) | 1,024 tok (Flash) / 2,048 tok (Pro) | Configurable (default 1h) | ~75% read discount (no write premium) | `cached_content_token_count`/`prompt_token_count` (SDK) or `cachedContentTokenCount`/`promptTokenCount` (REST) |
| **AWS Bedrock** | Explicit `{"cachePoint": {"type": "default"}}` blocks | 1,024–4,096 tok (model-dependent) | 5 min | ~90% read discount (+25% write) | `cacheReadInputTokens`, `cacheWriteInputTokens` |

## Breakpoint & Prefix Rules

1. **Prefix matching is byte-exact from token 0.** A single changed character in `L0_STATIC` invalidates BOTH `L0_STATIC` and `L1_PROJECT`.
2. **Keep tool definitions and `L0_STATIC` frozen.** Sort JSON tool schemas and config keys deterministically (`sort_keys=True`).
3. **Separate `L0` and `L1` breakpoints** on Anthropic/Bedrock so refreshing `L1_PROJECT` still preserves the cached `L0_STATIC` prefix.
4. **Never put global hashes or timestamps at the top of `PROJECT_MAP.md`.** `local-context-index` places `## Index Metadata` (totals + fingerprint) at the bottom of `PROJECT_MAP.md` to preserve upper sections.
5. **Preserve prefix across agent handoffs.** Store `prefix_id` and `name` in `.agent-state/cache_registry.json` so receiving agents on the same model tier hit the warm cache immediately.

## Cache-Affinity vs Model-Switching Economics

Switching models invalidates provider prompt caches (caches are scoped per provider + model + prefix).

- **Down-shifting** (e.g. `balanced` → `fast`) for a single turn while a large prefix is warm (e.g., 25,000 tokens within TTL at `$0.30/1M` cached vs `$1.00/1M` cold on `fast`) can **cost more** than staying on the warm `balanced` cache.
- **Rule**:
  - **Up-shift immediately** on security, high risk, or repeated failures—correctness beats cache savings.
  - **Down-shift cleanly** when (a) cache is cold/expired, (b) spawning an isolated subagent with a tiny fresh prompt, or (c) entering a multi-turn mechanical batch where amortizing the cold write saves money.
  - `adaptive-orchestration-handoff`'s `route_task.py` reads `.agent-state/cache_registry.json` automatically to enforce this hysteresis.

## Diagnosing Cache Misses

Run `python3 scripts/prompt_cache.py diff <repo> --name <prefix> ...`:
1. `cache_intact: false` → Inspect `diverged_layer` and `first_diverging_line` to eliminate the volatile token.
2. `cache_intact: true` but `cache_read_tokens == 0`:
   - Check `combined_tokens_est >= min_threshold_tokens` (note **4,096** minimum on Claude Haiku 4.5 and Opus 4.5/4.6!).
   - Check `ttl_remaining_seconds > 0` in `status` (did the 5m window expire between turns?).
   - Check whether the model ID or tool schema changed between turns.
   - Verify the provider actually supports caching on the configured model ID.

## Registry Schema

Stored atomically in `<repo>/.agent-state/cache_registry.json`:
- `prefixes.<name>`: `prefix_id`, `l0_sha`, `l1_sha`, `combined_sha`, token estimates, `source_files` SHA-256 map, `sessions` map keyed by `<provider>:<model>` with `expires_at`, `external_cache_id`, hits/misses, and savings.
- `totals`: cumulative `calls`, `verified_cache_hits`, `cache_misses`, `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `output_tokens`, `estimated_savings_usd`.
- Redacted snapshots stored in `<repo>/.agent-state/cache/snapshots/<name>.json` for exact line-level `diff`.
