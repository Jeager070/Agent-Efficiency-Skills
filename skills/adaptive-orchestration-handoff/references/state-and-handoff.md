# Persistent Project State & Zero-Reexploration Handoff Reference

## Contents
- State Directory Layout
- Anti-Duplication Memory
- Structured Decisions (ADRs)
- Parallel Multi-Agent Ownership
- Zero-Reexploration Handoff Protocol
- Security & Atomicity

## State Directory Layout

Stored in `<repo>/.agent-state/` (keep gitignored unless team explicitly versions task logs):
- `state.json` — Authoritative schema v2 machine state (auto-migrates prototype v1).
- `CURRENT_STATE.md` — Compact active-task snapshot (<350 tok).
- `TASK_QUEUE.md` — Regenerated table of all non-completed tasks.
- `DECISIONS.md` — Deterministic active decisions (superseded decisions moved to bottom so Layer-1 prompt cache stays stable).
- `BLOCKERS.md` — Open and recently resolved blockers.
- `COMPLETED.md` — Completed task history with final verified checks.
- `HANDOFF.md` & `handoff.json` — Latest human + machine handoff dossier.
- `handoffs/<task-id>-<n>.md` — Immutable archive of prior handoffs.
- `cache_registry.json` — Shared warm-prefix & cache-hit telemetry.

## Anti-Duplication Memory

Three targeted commands eliminate repeated work across turns and agents:

1. **`record-inspection`** — Records `{path, lines, finding, sha12, agent}`:
   ```bash
   python3 scripts/agent_state.py record-inspection <repo> --path src/auth.py --lines 1-95 --finding "JWT verify uses RS256; refresh store is in-memory dict"
   ```
   When Agent B runs `brief`, `agent_state.py` re-hashes every inspected file on disk:
   - Unchanged SHA → listed under **Already Inspected (Verified Unchanged)** so Agent B skips re-reading.
   - Changed SHA → flagged under **Drift Warning** so Agent B slices only the changed file.

2. **`record-attempt`** — Logs `{approach, outcome: worked|failed|rejected, reason}`:
   ```bash
   python3 scripts/agent_state.py record-attempt <repo> --approach "Store refresh token in cookie" --outcome rejected --reason "CLI clients have no cookie jar"
   ```
   A `failed` outcome automatically increments `failures_count`, feeding `route_task.py`'s 2-Attempt escalation rule.

3. **`record-check`** — Logs `{cmd, exit_code, summary, git_head}`:
   ```bash
   python3 scripts/agent_state.py record-check <repo> --cmd "python3 -m unittest tests/test_auth.py" --exit-code 0 --summary "14 passed"
   ```
   A passing check (`exit_code == 0`) resets `failures_count` to `0`; a failing check increments it.

## Structured Decisions (ADRs)

```bash
python3 scripts/agent_state.py decision <repo> \
  --title "Use opaque rotating refresh tokens" \
  --rationale "Supports instant server-side revocation and replay detection" \
  --alternatives "Stateless JWT refresh tokens (rejected: cannot revoke cleanly)" \
  --files "src/auth.py,src/store.py"
```
- Assigns stable IDs (`D-001`, `D-002`, ...).
- Supersede outdated decisions without losing history: `--supersedes D-001`.
- Query selectively without reading the whole file: `agent_state.py decisions <repo> --file src/auth.py`.

## Parallel Multi-Agent Ownership

- Queue non-urgent work: `agent_state.py queue <repo> --objective "..."`.
- Run parallel workers safely: `agent_state.py start <repo> --parallel --owner worker-2 --own-files "src/ui.py,tests/test_ui.py" --objective "..."`.
- `start`, `update --own-files`, and `accept` automatically reject overlapping `owned_files` across concurrent `in_progress` tasks.

## Zero-Reexploration Handoff Protocol

### Outgoing Agent (Agent A)
1. Refresh index (`context_index.py index <repo>`).
2. Ensure key inspections, failed attempts, decisions, and latest checks are recorded.
3. Run `agent_state.py handoff <repo> --recipient <id> --summary "..." --next "..." --entry-points "file:L1-L2"`.
   - Automatically embeds live git snapshot (`branch`, `head`, `dirty_files`, `diff_stat`), index symbols for touched files, warm cache prefix hint, relevant active decisions, open blockers, and already-inspected file SHAs.

### Incoming Agent (Agent B)
1. Run `python3 scripts/agent_state.py brief <repo>` (1 tool call, ≤1,200 tokens, live SHA drift check!).
2. Run `python3 scripts/agent_state.py accept <repo> --owner <agent-b>`.
3. Check `context_index.py changed <repo>` and `slice` only the `--entry-points` or drifted files.
4. Resume work immediately—no full-repo scan needed.

## Security & Atomicity

- All mutations hold an exclusive lock (`.agent-state/.state.lock` via `fcntl.flock`) and write via temp-file + `os.replace()`.
- All user-supplied text passes through secret redaction (API keys, private keys, bearer tokens, password assignments) before touching disk.
