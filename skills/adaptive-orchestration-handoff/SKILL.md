---
name: adaptive-orchestration-handoff
description: Use when resuming work, before context compaction, handing off between agents (`checkpoint`/`brief`/`handoff`), auditing IDE token waste or always-on context bloat (`audit`/`doctor`), or routing subagent/pipeline model tiers.
---

# Adaptive Orchestration & Handoff

**Primary IDE focus — durable session memory & anti-duplication** in `<repo>/.agent-state/` (`CHECKPOINT.md`, `CURRENT_STATE.md`, `DECISIONS.md`, `HANDOFF.md`, `state.json`) plus local IDE token-waste auditing (`audit-sessions`). Optional subagent & custom-pipeline model routing lives separately in `route_task.py` / `llm_adapter.py`. Invoke scripts via `python3 <skill-dir>/scripts/<script>.py` (or short `ae brief` / `ae checkpoint` / `ae audit`).

## Core IDE Workflow (Session Memory, Checkpoints & Handoffs)

1. **Resume in 1 call at the start of EVERY new chat/window** (loads objective, checkpoint/handoff, active decisions, failed dead ends, recent git commits/dirty files, live SHA drift, and compact `PROJECT_MAP.md` — `ae resume` auto-indexes incrementally if missing):
   ```bash
   ae resume
   # or standalone script: python3 <skill-dir>/scripts/agent_state.py session-start <repo> --auto-index
   ```
   *(Do NOT run `find`/`ls` or dump full files after `ae resume` — jump straight to `ae search` / `ae slice`.)*
   - If a task is `handed_off`, `queued`, or `blocked`, claim ownership first:
     ```bash
     python3 <skill-dir>/scripts/agent_state.py accept <repo> --owner <agent-id> [--task-id <T-id>]
     ```
   - For multi-step, multi-session, or multi-agent work, start a tracked task (use `--queue` to defer, or `--parallel --own-files "a.py,b.py"` for disjoint ownership):
     ```bash
     python3 <skill-dir>/scripts/agent_state.py start <repo> --objective "<goal>" --criteria "<done>" --own-files "src/a.py"
     ```
   - *(Skip formal `start` for trivial 1-turn edits; use zero-friction `checkpoint` anytime.)*
2. **Never re-read or repeat dead ends**:
   - Skip re-reading files listed under `Already Inspected` unless `brief` flags SHA drift.
   - **Never repeat a recorded `failed`/`rejected` approach** without a new root-cause hypothesis.
   - **1-call auto-checkpoint** before compaction or stopping (captures git diff, touched symbols, optional note/check; `.agent-state/` is auto-added to local `.git/info/exclude`):
     `agent_state.py checkpoint <repo> --note "..." [--cmd "<test>" --exit-code 0]`
   - **IDE token-waste, repeat-read, USD cost & trend audit** (read-only across Antigravity/Claude/Codex/Gemini/Cursor/OpenCode/Cline transcripts; warns on >35 turns or ≥60k single-turn input tokens → `ae checkpoint` → fresh chat → `ae resume`):
     `agent_state.py audit-sessions --source auto --limit 6` *(or visual `ae audit`)*
   - **Always-on context bloat, top-10 skills & safe pruning** (flags loose root files, MCP schema tax, missing `.geminiignore`/`.claudeignore`/`.cursorignore`, and inactive `ae_gate`):
     `python3 <skill-dir>/scripts/context_doctor.py <repo>` *(or `ae doctor` / `ae doctor --prune --apply` / `ae savings --statusline`)*
   - **Zero-friction setup, enforcement & rollback:** `ae init --enforce` (or `--enforce --no-mcp` for 0 MCP schema tokens + IDE ignore files), `ae mcp --profile core`, `ae install-status`, `ae uninstall`.
   - Granular logs when needed: `record-inspection`, `record-attempt` (`worked|failed|rejected`), `decision` (`--supersedes D-001`), `record-check`.
3. **Finish or hand off cleanly**:
   - Lifecycle: `block`, `cancel`, `reopen`, `switch`, `prune`.
   - Done (also clears stale `HANDOFF.md`): `agent_state.py complete <repo> --result "<verified summary>"`
   - Hand off to another agent / reviewer:
     ```bash
     python3 <skill-dir>/scripts/agent_state.py handoff <repo> --recipient "<next-agent>" \
       --summary "<what changed>" --next "<exact next step>" --entry-points "src/auth.py:42-90"
     ```

## Optional: Subagent & Custom Pipeline Routing (`route_task.py`)

*Skip this section during standard single-model IDE chat where the IDE selects the model. Use it when spawning subagents (`--runtime antigravity|claude|codex|gemini`) or running custom API pipelines (`llm_adapter.py`).*

```bash
python3 <skill-dir>/scripts/route_task.py route <repo> --runtime antigravity --task "<subtask>" \
  --phase debug --risk high --touched-paths "src/auth.py" --dependents-count 6 --record
```

- **2-Attempt Rule**: 1 failure on `low` → `medium`; 2 failures on `medium` → `high`; 2 failures on `high` → stop tweaking and escalate (`escalate <repo> --reason "..."`).
- **Down-shift** (`downshift <repo> --task "<step>" --phase format`) respects warm-cache hysteresis and **refuses to downgrade `critical`/human-gated tasks** unless `--isolated-subtask` or `--override-critical` is supplied.

## Tier Matrix

| Tier | Alias | Use For | Gate |
|---|---|---|---|
| `low` | `fast` | Triage, formatting, lint, docs, summaries, 1-line edits | Auto |
| `medium` | `balanced` | Standard feature work, unit tests, localized bug fixes | Auto |
| `high` | `reasoning` | Architecture, security/auth code fixes, concurrency, root-cause debug, ≥2 failures | Independent review (`handoff` to reviewer) |
| `critical` | `reasoning` | Prod deploy, destructive ops, secret/key rotation, schema drops | **Explicit human approval required** |

Map aliases via `AGENT_MODEL_FAST`, `AGENT_MODEL_BALANCED`, `AGENT_MODEL_REASONING` (+ optional `*_FALLBACK`). Check via `route_task.py check-models`.

## Detailed References

- Multi-signal scoring, escalation/down-shift, cache-affinity math & `llm_adapter.py`: [references/routing-and-escalation.md](references/routing-and-escalation.md)
- State schema v2, locking, parallel file ownership, anti-duplication & handoff protocol: [references/state-and-handoff.md](references/state-and-handoff.md)
- End-to-end multi-agent handoff walkthrough: [examples/workflow.md](examples/workflow.md)

## Safety

- Code fixes for prod/auth bugs run on `high` + independent review; actual prod deploys, secret rotation, and destructive ops are `critical` and require human approval.
- Never `@import` mutable `.agent-state/*` (`CHECKPOINT.md`, `HANDOFF.md`, `CURRENT_STATE.md`) into always-on `CLAUDE.md`/`AGENTS.md` files — it invalidates the provider prompt-cache prefix on every checkpoint (`ae doctor` flags this). Always load state on demand via `ae brief`.
- Never write secrets to state, decisions, or handoffs (`agent_state.py` auto-redacts hardcoded secret literals).
- Never claim tests passed without running them and logging `record-check --exit-code 0`.
