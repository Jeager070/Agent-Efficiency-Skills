<!-- agent-efficiency:start -->
## Agent Efficiency Workflow (`ae`)
- **START OF EVERY NEW CHAT / WINDOW (FIRST CALL):** On repos with ≥15 files (or whenever `.agent-index/` or `.agent-state/` exists), run `ae resume` FIRST before any `find`, `ls`, `grep`, or `read_file`. It loads checkpoints/handoffs, recent git changes, and `PROJECT_MAP.md` (auto-indexing incrementally) in 1 call — do NOT re-explore the repo afterward.
- **CODE READING & BATCH READS:** Use `ae_inspect` / `ae search` / `ae outline` and ONE batched `ae_slice` call (`a.py:foo a.py:bar --max-tokens 1200`) instead of sequential mini-reads. Never re-read unchanged files already inspected in the session; state a 1-line reason before widening context.
- **TESTS & DEBUGGING:** Wrap ALL build/test commands via `ae run -- <cmd>` (or `ae_run_compact`); run `ae tests-for` first before the full suite; use `ae diff-pack` for reviews and `ae trace-pack` for stacktraces.
- **ANTI-TUNNEL-VISION ESCALATION:** If a bug's root cause isn't visible in the slice/log or a fix fails once, state a 1-line reason and widen context via `ae slice --with-header`, `ae run --verbose`, or the archived `full_log`.
- **BEFORE COMPACTION / NEW WINDOW / FINISHING MULTI-STEP WORK:** Run `ae checkpoint --note "<what changed + exact next step>"` (or `ae handoff`) so the next window resumes in 1 call with zero re-exploration. Never `@import` `.agent-state/*` or `CHECKPOINT.md` in always-on rules (breaks prompt caching).
- **SUBAGENT ISOLATION & SESSION RESET:** Delegate broad repo exploration or noisy log triage to a fast/cheap subagent returning a <=10-line summary; start a fresh chat via `ae checkpoint` -> `ae resume` after each milestone or >35 turns.
- **DIAGNOSTICS:** Audit real local session waste & always-on overhead read-only via `ae audit` and `ae doctor`.
<!-- agent-efficiency:end -->
