---
name: prompt-cache-manager
description: Use when building custom LLM API pipelines (skip for standard IDE chat) to lint L0/L1 prompt prefixes for cache-busters or secret leaks, build provider cache payloads, and verify provider cache telemetry.
---

# Prompt Cache Manager

Keep stable context byte-identical at the front of every prompt, lint out cache-busters and secrets before calling a provider, wire provider-native cache parameters, and remember warm prefixes plus verified telemetry in `<repo>/.agent-state/cache_registry.json`. Invoke via `python3 <skill-dir>/scripts/prompt_cache.py`.

## Target Runtime Guidance

- **Custom LLM pipelines / SDK orchestrators:** Use the full loop (`register` → `build-payload` → provider API call → `record-usage` with real provider response JSON).
- **Interactive IDE/CLI coding agents (Antigravity, Claude Code, Codex, Cursor):** Your host runtime constructs API payloads and manages provider caching automatically. Use `ae doctor` or `prompt_cache.py lint` / `diff` when auditing repo prompt files (`CLAUDE.md`, `AGENTS.md`, `PROJECT_MAP.md`, `DECISIONS.md`) for cache-busters or secret leaks, and **do not** run `build-payload` or fabricate `record-usage` numbers during ordinary coding turns.

## 3-Layer Prompt Architecture (Strict Order)

1. **`L0_STATIC` (Frozen)**: System instructions, safety/coding rules, tool schemas, project constitution (`--l0-file AGENTS.md` or inline `--l0-text`). Changes rarely.
2. **`L1_PROJECT` (Semi-Stable)**: Deterministic `.agent-index/PROJECT_MAP.md` (`--include-map`, metadata placed at bottom so single-file edits preserve top sections) + active `.agent-state/DECISIONS.md` (`--include-decisions`). Pinned in `.agent-state/cache/snapshots/` until re-registered.
3. **`L2_VOLATILE` (Per-Turn, User Role Only)**: `HANDOFF.md`, targeted code slices, git diffs, trace metadata (timestamps, turn/request IDs), user prompt. **Always placed strictly after L0/L1, never in `role: "system"`.**

## Required Workflow (LLM Pipelines & Audits)

1. **Check existing warm prefixes first**:
   ```bash
   python3 <skill-dir>/scripts/prompt_cache.py status <repo>
   python3 <skill-dir>/scripts/prompt_cache.py diff <repo> --name core --l0-file AGENTS.md --include-map --include-decisions
   ```
2. **Register & strictly lint a reusable prefix** (lints BEFORE redacting with full `_ae_core.security` parity; auto-infers provider & model-specific token threshold):
   ```bash
   python3 <skill-dir>/scripts/prompt_cache.py register <repo> --name core \
     --l0-file AGENTS.md --include-map --include-decisions --model claude-sonnet-4-5 --strict
   ```
3. **Build provider-native cached payload** (`anthropic`, `openai`, `gemini`, `bedrock`, `litellm`; accepts positional `<repo>` or `--repo <repo>`; flags `stale_sources` if source files drifted):
   ```bash
   python3 <skill-dir>/scripts/prompt_cache.py build-payload <repo> --name core \
     --volatile-text "trace: turn=1" --user-task "Investigate auth refresh root cause" --model claude-sonnet-4-5
   ```
   *(Add `--volatile-file .agent-state/HANDOFF.md` when resuming a prepared handoff.)*
4. **Record verified provider usage metadata** (supports Anthropic, OpenAI Chat & Responses API `input_tokens_details`, Gemini SDK & REST camelCase, Bedrock):
   ```bash
   python3 <skill-dir>/scripts/prompt_cache.py record-usage <repo> --name core \
     --model claude-sonnet-4-5 --tier medium \
     --usage-json '{"input_tokens":400,"cache_read_input_tokens":3200,"output_tokens":350}'
   ```

## Cache-Buster & Threshold Guardrails

- **Never put in `L0_STATIC` or `L1_PROJECT`**: wall-clock timestamps, UUIDs/trace IDs, turn/attempt counters (`Turn 4`), temp paths (`/tmp/...`), unsorted JSON keys, or mutating diffs.
- **Model-specific activation thresholds**: OpenAI & Anthropic Sonnet = **≥1,024 tokens**; legacy Anthropic Haiku / Gemini Pro = **≥2,048 tokens**; **Claude Haiku 4.5 & Claude Opus 4.5/4.6 = ≥4,096 tokens**. Check `lint.cacheable` and `lint.min_threshold_tokens`.
- **Verification rule**: Never claim a cache hit from local prefix reuse alone or invent usage numbers. Confirm reads strictly from real provider response metadata via `record-usage`.

Provider breakpoint syntax, TTLs, and cache-affinity vs model-switching math: [references/provider-caching.md](references/provider-caching.md).
