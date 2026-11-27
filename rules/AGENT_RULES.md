<!-- agent-efficiency:start -->
## Agent Efficiency Workflow (`ae`)
- On repos with ≥15 files, prefer `ae search`, `ae outline`, and multi-target `ae slice a.py:foo b.py:10-40 --max-tokens 1200` over full-file reads (skip index ceremony on tiny <15-file single-file edits).
- Wrap noisy test/build commands via `ae run -- <cmd>` (compresses logs by 80–95% and auto-slices failing stacktraces); run `ae tests-for` first to execute only affected tests before the final full suite.
- Use `ae diff-pack` for reviews/resumes, `ae trace-pack` for raw stacktraces, and `ae checkpoint` / `ae brief` before compaction or agent handoffs. Never re-read unchanged files already inspected in the session.
- Audit real local session waste & always-on overhead via `ae audit` and `ae doctor`.
<!-- agent-efficiency:end -->
