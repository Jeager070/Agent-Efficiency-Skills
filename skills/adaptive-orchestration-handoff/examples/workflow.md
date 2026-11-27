# End-to-End Multi-Agent Efficiency Workflow

Scenario: Agent A starts a security-sensitive feature (refresh-token rotation), escalates on a concurrency failure, caches the project prefix, and hands off to Agent B for review + final test verification with **zero re-exploration**.

## 1. Index Once & Register Cacheable Project Prefix (Agent A)
```bash
python3 ../local-context-index/scripts/context_index.py index /work/repo
python3 ../local-context-index/scripts/context_index.py search /work/repo "refresh token" --format compact
python3 ../local-context-index/scripts/context_index.py deps /work/repo src/auth.py --depth 2

python3 ../prompt-cache-manager/scripts/prompt_cache.py register /work/repo \
  --name auth-sprint --l0-file AGENTS.md --include-map --include-decisions --provider anthropic --strict
```

## 2. Start Task & Route Model Tier Dynamically (Agent A)
```bash
python3 scripts/agent_state.py start /work/repo \
  --owner agent-a \
  --objective "Implement rotating refresh tokens with replay detection" \
  --criteria "Rotation works; replay revokes family; concurrent refresh is race-free; tests pass" \
  --own-files "src/auth.py,tests/test_auth.py"

python3 scripts/route_task.py route \
  --task "Implement rotating refresh tokens with replay detection" \
  --phase implement --touched-paths "src/auth.py" --dependents-count 6 --repo /work/repo --record
```

## 3. Targeted Slices + Anti-Duplication Logging (Agent A)
```bash
python3 ../local-context-index/scripts/context_index.py outline /work/repo src/auth.py --format compact
python3 ../local-context-index/scripts/context_index.py slice /work/repo src/auth.py --symbol issue_refresh_token

python3 scripts/agent_state.py record-inspection /work/repo \
  --path src/auth.py --lines 35-92 \
  --finding "issue_refresh_token writes directly to TokenStore without lock; family_id column already exists"

python3 scripts/agent_state.py decision /work/repo \
  --title "Revoke entire token family on replay" \
  --rationale "Limits stolen-token window when either legitimate user or attacker replays a spent token" \
  --alternatives "Single-token invalidation (rejected: leaves rotated child valid)" \
  --files "src/auth.py"

python3 scripts/agent_state.py record-attempt /work/repo \
  --approach "Optimistic check-then-set without DB transaction" \
  --outcome failed --reason "Concurrent refresh test produced duplicate active children"
```

## 4. Automatic Escalation After Failure, Then Handoff (Agent A)
```bash
python3 scripts/route_task.py escalate /work/repo --reason "Concurrency race under parallel refresh requests"

python3 scripts/agent_state.py record-check /work/repo \
  --cmd "python3 -m unittest tests/test_auth.py" --exit-code 0 --summary "12 passed after transactional lock"

python3 ../local-context-index/scripts/context_index.py index /work/repo

python3 scripts/agent_state.py handoff /work/repo \
  --recipient review-agent \
  --summary "Implemented transactional rotation & family revocation; 12 auth tests pass." \
  --next "Audit lock ordering in src/auth.py:60-115 and run full regression suite." \
  --entry-points "src/auth.py:60-115,tests/test_auth.py:80-140"
```

## 5. Zero-Reexploration Takeover & Down-Shift for Docs (Agent B)
```bash
# Single call gives objective, drift check, active decisions, failed dead ends, verified checks, and entry points:
python3 scripts/agent_state.py brief /work/repo
python3 scripts/agent_state.py accept /work/repo --owner review-agent

# Slice ONLY the entry points instead of scanning the repo:
python3 ../local-context-index/scripts/context_index.py slice /work/repo src/auth.py --start 60 --end 115

# Down-shift to fast tier for changelog update (respects warm-cache hysteresis):
python3 scripts/route_task.py downshift /work/repo --task "Update CHANGELOG.md" --phase docs --record

python3 scripts/agent_state.py complete /work/repo --result "Concurrency verified; full test suite passed (48/48); changelog updated."
```
