<!-- agent-efficiency:start -->
## Agent Efficiency Workflow (`ae`)
- **START OF EVERY NEW CHAT / WINDOW (FIRST CALL):** On repos with ≥15 files (or `.agent-index/`/`.agent-state/`), run `ae resume` (CLI) or `ae_brief` (MCP) FIRST before any `find`, `ls`, `grep`, or `read_file` — do NOT re-explore afterward.
- **CODE READING & BATCH READS:** Use `ae_inspect` / `ae_search` / `ae_outline`, and even when line numbers are already known in large files, batch ALL ranges into ONE `ae_slice` call (`targets=["a.cpp:10-50","a.cpp:120-160"]`) — NEVER make multiple sequential `read_file` calls or read `.agent-index/logs/` in chunks. State a 1-line reason before widening context.
- **TESTS, DIFFS & DEBUGGING:** Wrap ALL build/test commands via `ae run -- <cmd>` (or `ae_run_compact`); use `ae_diff_pack` directly for `git diff` (never `ae_run_compact` on `git diff`), `ae_tests_for` before full suites, and `ae trace-pack` for stacktraces.
- **ANTI-TUNNEL-VISION ESCALATION:** If a bug's root cause isn't visible in the slice/log or a fix fails once, state a 1-line reason and widen context via `ae_slice(with_header=True)` or `ae_run_compact(verbose=True)`.
- **BEFORE COMPACTION / NEW WINDOW / FINISHING MULTI-STEP WORK:** Run `ae_checkpoint` / `ae checkpoint --note "<what changed + exact next step>"` (or `ae handoff`) so the next window resumes cleanly. Never `@import` `.agent-state/*` or `CHECKPOINT.md` in always-on rules (breaks prompt caching).
- **SUBAGENT ISOLATION & SESSION RESET:** Delegate broad repo exploration or noisy log triage to a fast/cheap subagent returning a <=10-line summary; start a fresh chat via `ae checkpoint` -> `ae resume` after each milestone or >35 turns.
- **DIAGNOSTICS:** Audit real local session waste & always-on overhead read-only via `ae audit` and `ae doctor`.
<!-- agent-efficiency:end -->
