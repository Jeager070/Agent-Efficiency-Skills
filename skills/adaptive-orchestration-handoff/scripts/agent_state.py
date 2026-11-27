#!/usr/bin/env python3
"""AgentEfficiency — Persistent project state, decision log, checkpoint & zero-reexploration handoff CLI facade.

Delegates storage/drift to `state_store.py`, command handlers to `state_ops.py`,
Markdown rendering to `state_render.py`, and IDE transcript auditing to `transcript_audit.py`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Optional, Sequence

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _ae_core import (  # noqa: E402, F401
    DEFAULT_TIER_PRICES,
    atomic_write_json,
    atomic_write_text,
    configure_utf8_stdio,
    ensure_git_info_exclude,
    estimate_tokens,
    file_lock,
    git_cmd,
    is_secret_path,
    is_within,
    redact_secrets_with_flag as redact_secrets,
    sanitize_inline,
)
from state_ops import handle_checkpoint, handle_mutating, handle_readonly  # noqa: E402
from state_render import (  # noqa: E402, F401
    build_brief_dossier,
    cache_summary as _cache_summary,
    index_summary_for_files as _index_summary_for_files,
    relevant_decisions as _relevant_decisions,
    render_all,
    render_blockers,
    render_checkpoint_markdown,
    render_completed,
    render_current_state,
    render_decisions,
    render_handoff_markdown,
    render_task_queue,
)
from state_store import (  # noqa: E402, F401
    MAX_HASH_FILE_BYTES,
    SCHEMA_VERSION,
    TIER_TO_ALIAS,
    VALID_TASK_ID_RE,
    _check_ownership_conflicts,
    _empty_state,
    _empty_telemetry,
    _file_sha12,
    _git_snapshot,
    _is_internal_artifact_status,
    _migrate_state,
    _parse_rel_paths,
    _paths_overlap_scope,
    _promote_next_active,
    _read_state_json,
    _resolve_task_id,
    _safe_state_dir,
    _validate_task_id,
    build_brief,
    build_session_start,
    init_state,
    load_state_readonly,
    normalize_rel_path,
    now_iso,
    save_state,
)
from transcript_audit import audit_sessions, format_compact_audit  # noqa: E402, F401


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="AgentEfficiency persistent state, decisions, checkpoint & handoff manager.")
    sub = ap.add_subparsers(dest="subcmd", required=True)

    sub.add_parser("init", help="Initialize .agent-state directory").add_argument("repo", type=Path)
    for name, hl in (("start", "Start a task"), ("queue", "Enqueue a task")):
        p = sub.add_parser(name, help=hl)
        p.add_argument("repo", type=Path)
        p.add_argument("--objective", required=True)
        p.add_argument("--criteria", default="Not specified")
        p.add_argument("--tier", choices=["low", "medium", "high", "critical"], default="medium")
        p.add_argument("--priority", choices=["low", "normal", "high", "critical"], default="normal")
        if name == "start":
            p.add_argument("--owner", default=os.getenv("USER", "agent"))
            p.add_argument("--own-files", default="")
            p.add_argument("--queue", action="store_true")
            p.add_argument("--parallel", action="store_true")

    p = sub.add_parser("list", help="List tasks (read-only)")
    p.add_argument("repo", type=Path)
    p.add_argument("--status", default=None)
    sub.add_parser("status", help="Compact JSON status (read-only)").add_argument("repo", type=Path)
    sub.add_parser("metrics", help="Show cumulative telemetry (read-only)").add_argument("repo", type=Path)

    p = sub.add_parser("session-start", help="1-call compound startup (brief + recent git + PROJECT_MAP + optional --auto-index)")
    p.add_argument("repo", type=Path)
    p.add_argument("--max-tokens", type=int, default=1400)
    p.add_argument("--auto-index", action="store_true", help="Build/refresh local index incrementally before loading PROJECT_MAP.md")
    p.add_argument("--no-map", action="store_true", help="Omit compact PROJECT_MAP.md excerpt")
    p.add_argument("--format", choices=["md", "json", "claude-hook", "gemini-hook"], default="md")

    p = sub.add_parser("update", help="Update task progress, files, tier, notes, or failure count")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--next", required=True)
    p.add_argument("--files", default="")
    p.add_argument("--own-files", default="")
    p.add_argument("--tests", default="")
    p.add_argument("--notes", default="")
    p.add_argument("--tier", choices=["low", "medium", "high", "critical"], default=None)
    p.add_argument("--failure", action="store_true")
    p.add_argument("--reset-failures", action="store_true")

    p = sub.add_parser("record-inspection", help="Record inspected file + disk SHA (preserves multiple ranges)")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--path", required=True)
    p.add_argument("--lines", default="")
    p.add_argument("--finding", required=True)

    p = sub.add_parser("record-attempt", help="Record tried approach (worked|failed|rejected)")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--approach", required=True)
    p.add_argument("--outcome", choices=["worked", "failed", "rejected"], required=True)
    p.add_argument("--reason", required=True)

    p = sub.add_parser("record-check", help="Record verified command & exit code")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--cmd", dest="check_cmd", required=True)
    p.add_argument("--exit-code", type=int, required=True)
    p.add_argument("--summary", default="")

    p = sub.add_parser("decision", help="Record architectural decision")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--title", required=True)
    p.add_argument("--rationale", required=True)
    p.add_argument("--alternatives", default="")
    p.add_argument("--files", default="")
    p.add_argument("--supersedes", default=None)
    p.add_argument("--author", default=os.getenv("USER", "agent"))

    p = sub.add_parser("decisions", help="Query decisions (read-only)")
    p.add_argument("repo", type=Path)
    p.add_argument("--file", default=None)
    p.add_argument("--query", default=None)
    p.add_argument("--all", action="store_true")

    p = sub.add_parser("blocker", help="Add or resolve blocker")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--add", default=None)
    p.add_argument("--resolve", default=None)
    p.add_argument("--resolution", default="resolved")

    p = sub.add_parser("block", help="Mark task status as blocked and record reason")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--reason", required=True)

    p = sub.add_parser("cancel", help="Cancel a task cleanly")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--reason", required=True)

    p = sub.add_parser("reopen", help="Reopen a completed or cancelled task")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", required=True)
    p.add_argument("--owner", default=os.getenv("USER", "agent"))

    p = sub.add_parser("switch", help="Switch active task pointer to another in_progress task")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", required=True)

    p = sub.add_parser("prune", help="Archive older completed/cancelled tasks to keep state.json compact")
    p.add_argument("repo", type=Path)
    p.add_argument("--keep-completed", type=int, default=10)

    p = sub.add_parser("handoff", help="Generate zero-reexploration HANDOFF.md + handoff.json")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--recipient", default="next-agent")
    p.add_argument("--summary", required=True)
    p.add_argument("--next", required=True)
    p.add_argument("--files", default="Not recorded")
    p.add_argument("--tests", default="Not recorded")
    p.add_argument("--warnings", default="None recorded")
    p.add_argument("--entry-points", default="")

    p = sub.add_parser("accept", help="Accept handed-off/queued/blocked task")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--owner", required=True)
    p.add_argument("--tier", choices=["low", "medium", "high", "critical"], default=None)
    p.add_argument("--model-alias", default=None)

    p = sub.add_parser("brief", help="Zero-reexploration onboarding dossier (read-only)")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--max-tokens", type=int, default=1200)
    p.add_argument("--format", choices=["md", "json", "gemini-hook"], default="md")

    p = sub.add_parser("complete", help="Mark task completed")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--result", required=True)

    p = sub.add_parser("record-usage", help="Record token & cache usage telemetry")
    p.add_argument("repo", type=Path)
    p.add_argument("--tier", choices=["low", "medium", "high", "critical"], default="medium")
    p.add_argument("--input-tokens", type=int, required=True)
    p.add_argument("--cached-tokens", type=int, default=0)
    p.add_argument("--cache-write-tokens", type=int, default=0)
    p.add_argument("--output-tokens", type=int, default=0)

    p = sub.add_parser("checkpoint", help="Zero-friction auto-checkpoint (git diff + touched symbols + optional check/note)")
    p.add_argument("repo", type=Path)
    p.add_argument("--task-id", default=None)
    p.add_argument("--note", default="")
    p.add_argument("--cmd", dest="check_cmd", default=None)
    p.add_argument("--exit-code", type=int, default=None)
    p.add_argument("--summary", default="")
    p.add_argument("--hook-format", choices=["none", "gemini", "claude"], default="none")

    p = sub.add_parser("audit-sessions", help="Analyze local IDE transcripts for repeat-read waste, USD cost & trends")
    p.add_argument("--source", choices=["auto", "antigravity", "claude", "codex", "gemini", "cursor", "opencode", "cline", "path"], default="auto")
    p.add_argument("--path", type=Path, default=None)
    p.add_argument("--limit", type=int, default=6)
    p.add_argument("--compare-window", type=int, default=None)
    p.add_argument("--format", choices=["compact", "card", "json"], default="compact")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_utf8_stdio()
    args = _build_parser().parse_args(argv)
    if args.subcmd == "audit-sessions":
        rep = audit_sessions(source=args.source, explicit_path=args.path, limit=args.limit, compare_window=args.compare_window)
        if args.format == "json":
            print(json.dumps(rep, indent=2, ensure_ascii=False))
        elif args.format == "card":
            from transcript_audit import format_card_audit
            print(format_card_audit(rep))
        else:
            print(format_compact_audit(rep))
        return 0
    repo = args.repo.resolve()
    if args.subcmd in ("list", "status", "brief", "decisions", "metrics", "session-start"):
        return handle_readonly(repo, args)
    if args.subcmd == "checkpoint":
        return handle_checkpoint(repo, args)
    return handle_mutating(repo, args)


if __name__ == "__main__":
    raise SystemExit(main())
