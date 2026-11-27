# Model Routing, Dynamic Switching & Escalation Reference

## Contents
- Multi-Signal Scoring Model
- Escalation & Down-Shift Rules
- Cache-Affinity Hysteresis
- Planning Multi-Step Routes
- Programmatic Adapter (`llm_adapter.py`)

## Multi-Signal Scoring Model

`python3 scripts/route_task.py route` combines five objective signal classes (configured in `config/models.json`):

1. **Keyword Risk & Complexity**:
   - `critical_keywords` (+6, forces `critical` + human approval): `drop table`, `production deploy`, `rotate secret`, `irreversible`, `iam policy`, etc.
   - `high_risk_keywords` (+3 each): `security`, `authentication`, `payment`, `migration`, `concurrency`, `privacy`, `sql injection`, etc.
   - `high_complexity_keywords` (+2 each): `architecture`, `redesign`, `refactor`, `distributed`, `race condition`, `root cause`, `state machine`, etc.
   - `low_complexity_keywords` (-1 each): `typo`, `format`, `lint`, `rename`, `docstring`, `readme`, `summarize`, `triage`, etc.
2. **Sensitive File Paths** (`--touched-paths`): automatically adds +3 and enforces a `high` tier floor when touching paths containing `auth`, `security`, `crypto`, `billing`, `payment`, `migration`, `infra`, `terraform`, `k8s`, `iam`, `.github/workflows`.
3. **Task Phase** (`--phase`):
   - Down-bias: `triage` (-2), `explore` (-2), `summarize` (-2), `format` (-2), `docs` (-1)
   - Neutral: `implement` (0), `test` (0)
   - Up-bias: `review` (+1), `debug` (+2), `architect` (+3), `security` (+3), `migrate` (+3), `deploy` (+5)
4. **Structural Blast Radius**:
   - `--files-count`: ≥3 (+1), ≥8 (+3)
   - `--dependents-count` (from `context_index.py deps`): ≥4 (+1), ≥10 (+3)
   - `--diff-lines`: ≥150 (+1), ≥450 (+2)
   - `--context-tokens`: ≥40,000 (+1)
   - `--uncertainty`: `medium` (+1), `high` (+2)
5. **Budget Mode** (`--budget-mode normal|frugal|strict`): raises the `high` score threshold from 3 → 4 (`frugal`) or 5 (`strict`), **without ever overriding** `critical`, explicit `--risk high`, or sensitive-path floors.

## Escalation & Down-Shift Rules

### Automatic Up-Shift (2-Attempt Rule)
- **1 failure on `low`** → escalates to `medium` (`balanced`).
- **2+ failures on `low` or `medium`** → escalates to `high` (`reasoning`).
- **2+ failures on `high` or `critical`** → sets `action: "require_human"` and `human_approval_required: true` (stop tweaking; trigger root-cause reset or human review).

### Automatic Down-Shift
- Run `python3 scripts/route_task.py downshift <repo> --task "<step>" --phase format --expected-turns 1 --record`.
- Safely shifts `high`/`medium` → `low` for bounded routine subtasks when failure count is 0 and risk is low.

## Cache-Affinity Hysteresis

When `--repo` is provided (or `--warm-cache-tier` + `--warm-prefix-tokens`), `route_task.py` reads `.agent-state/cache_registry.json`:
- If a down-shift is proposed while a large prefix (≥1,024 tok) is **warm within TTL** on the current tier, the router compares:
  - **Stay cost**: `warm_prefix × cached_input_price + volatile + output` over `expected_turns`
  - **Cold-switch cost**: `warm_prefix × uncached_input_price` (turn 1) + cached (turns 2..N)
- If staying warm is cheaper, it returns `action: "stay_warm_cache"` and recommends down-shifting only for an isolated fresh-context subagent.
- **Safety invariant**: cache-affinity NEVER delays an up-shift.

## Planning Multi-Step Routes

Route an entire plan in one call and see estimated savings vs always-reasoning:
```bash
python3 scripts/route_task.py plan --steps "Explore auth module|Implement token rotation|Add unit tests|Format changelog"
```

## Programmatic Adapter (`llm_adapter.py`)

- `prepare_request(model, stable_prefix, dynamic_context, user_task, project_prefix=...)`: zero-dependency payload builder injecting Anthropic/Bedrock `cache_control`, OpenAI `prompt_cache_key`, deterministic prefix canonicalization, and cache-buster linting.
- `LLMAdapter.complete(...)`: uses optional `litellm`, automatically retries via `AGENT_MODEL_<ALIAS>_FALLBACK`, normalizes provider cache usage via `parse_provider_usage()`, and optionally writes telemetry to `<repo>/.agent-state/cache_registry.json`.
- `LLMAdapter.complete_with_escalation(start_alias, ..., validator=fn)`: starts cheap and walks `fast -> balanced -> reasoning` only when `validator(content)` fails.
