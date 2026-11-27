<!-- agent-efficiency:start -->
## Agent Efficiency Workflow (`ae`)
- **START OF EVERY NEW CHAT / WINDOW (FIRST CALL):** On repos with ≥15 files (or whenever `.agent-index/` or `.agent-state/` exists), run `ae resume` FIRST before any `find`, `ls`, `grep`, or `read_file`. It loads checkpoints/handoffs, recent git changes, and `PROJECT_MAP.md` (auto-indexing incrementally) in 1 call — do NOT re-explore the repo afterward.
- **CODE READING:** Use `ae search`, `ae outline`, and multi-target `ae slice a.py:foo b.py:10-40 --max-tokens 1200` over full-file reads (skip index ceremony on tiny <15-file single-file edits). Never re-read unchanged files already inspected in the session.
- **TESTS & DEBUGGING:** Wrap noisy test/build commands via `ae run -- <cmd>` (compresses logs, keeps fixture/setup warnings, archives `full_log` + auto-slices failing stacktraces); run `ae tests-for` first before the full suite; use `ae diff-pack` for reviews and `ae trace-pack` for stacktraces.
- **ANTI-TUNNEL-VISION ESCALATION:** If a bug's root cause isn't visible in the slice/log or a fix fails once, stop narrow-slicing — widen context via `ae slice --with-header`, `ae run --verbose`, the archived `full_log`, or a full file/fixture read.
- **BEFORE COMPACTION / NEW WINDOW / FINISHING MULTI-STEP WORK:** Run `ae checkpoint --note "<what changed + exact next step>"` (or `ae handoff`) so the next window resumes in 1 call with zero re-exploration. Never `@import` `.agent-state/*` or `CHECKPOINT.md` in always-on rules (breaks prompt caching).
- **DIAGNOSTICS:** Audit real local session waste & always-on overhead read-only via `ae audit` and `ae doctor`.
<!-- agent-efficiency:end -->
