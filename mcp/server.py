#!/usr/bin/env python3
"""AgentEfficiency — Zero-dependency MCP (Model Context Protocol) JSON-RPC 2.0 stdio server.

Exposes full-lifecycle local context indexing, adaptive model routing, persistent state/handoff,
and prompt-cache management as native MCP tools using only the Python 3.9+ standard library.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
_SKILLS_BASE = Path(os.getenv("AGENT_EFFICIENCY_SKILLS_DIR", "")).expanduser() if os.getenv("AGENT_EFFICIENCY_SKILLS_DIR") else (ROOT / "skills")
if not _SKILLS_BASE.is_dir():
    _SKILLS_BASE = ROOT / "skills"

for rel_dir in (
    "local-context-index/scripts",
    "adaptive-orchestration-handoff/scripts",
    "prompt-cache-manager/scripts",
):
    p = str(_SKILLS_BASE / rel_dir)
    if p not in sys.path:
        sys.path.insert(0, p)

import agent_state  # noqa: E402
import context_index  # noqa: E402
import prompt_cache  # noqa: E402
import route_task  # noqa: E402

SERVER_NAME = "agent-efficiency"
SERVER_VERSION = "2.3.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")

# Lean tool profiles to minimize per-turn MCP schema token overhead:
# - core (8 tools): ~80%+ smaller schema than full; covers 95% of everyday coding-agent savings
# - ide (15 tools): full local code intelligence + state/audit without pipeline/routing ceremony
# - full (40 tools): complete lifecycle, routing, and custom-pipeline prompt-cache API
TOOL_PROFILES: Dict[str, Optional[Tuple[str, ...]]] = {
    "core": (
        "ae_inspect",
        "ae_search",
        "ae_slice",
        "ae_run_compact",
        "ae_diff_pack",
        "ae_tests_for",
        "ae_brief",
        "ae_checkpoint",
    ),
    "ide": (
        "ae_index",
        "ae_map",
        "ae_inspect",
        "ae_search",
        "ae_outline",
        "ae_slice",
        "ae_deps",
        "ae_callgraph",
        "ae_diff_pack",
        "ae_trace_pack",
        "ae_tests_for",
        "ae_run_compact",
        "ae_brief",
        "ae_checkpoint",
        "ae_audit_sessions",
    ),
    "full": None,
}
_ACTIVE_PROFILE = os.getenv("AGENT_EFFICIENCY_MCP_PROFILE", "full").strip().lower() or "full"
if _ACTIVE_PROFILE not in TOOL_PROFILES:
    _ACTIVE_PROFILE = "full"
_ACTIVE_OUTPUT_FORMAT = os.getenv("AGENT_EFFICIENCY_MCP_FORMAT", "json").strip().lower() or "json"
if _ACTIVE_OUTPUT_FORMAT not in ("json", "compact"):
    _ACTIVE_OUTPUT_FORMAT = "json"
DEFAULT_MAX_OUTPUT_CHARS = 3400
_ACTIVE_MAX_OUTPUT_CHARS = DEFAULT_MAX_OUTPUT_CHARS
try:
    _env_mc = os.getenv("AGENT_EFFICIENCY_MCP_MAX_CHARS", "").strip()
    if _env_mc:
        _ACTIVE_MAX_OUTPUT_CHARS = max(0, int(_env_mc))
except ValueError:
    _ACTIVE_MAX_OUTPUT_CHARS = DEFAULT_MAX_OUTPUT_CHARS


def get_tools(profile: Optional[str] = None) -> List[Dict[str, Any]]:
    prof = (profile or _ACTIVE_PROFILE or "full").strip().lower()
    allowed = TOOL_PROFILES.get(prof)
    if allowed is None:
        return list(TOOLS)
    allow_set = set(allowed)
    return [t for t in TOOLS if t["name"] in allow_set]


def _tool_spec(name: str, description: str, properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required},
    }


TOOLS: List[Dict[str, Any]] = [
    # --- Context Index Tools ---
    _tool_spec("ae_index", "Incrementally index a local repository and build cache-stable PROJECT_MAP.md.", {"repo": {"type": "string"}, "force": {"type": "boolean"}, "map_budget_tokens": {"type": "integer"}}, ["repo"]),
    _tool_spec("ae_map", "Return the compact, token-budgeted PROJECT_MAP.md for a repository (optionally scoped to a monorepo sub-path).", {"repo": {"type": "string"}, "max_tokens": {"type": "integer"}, "scope": {"type": "string"}}, ["repo"]),
    _tool_spec("ae_inspect", "1-turn search + file outline + top symbol slices within token budget.", {"repo": {"type": "string"}, "query": {"type": "string"}, "max_tokens": {"type": "integer"}, "lang": {"type": "string"}, "path_prefix": {"type": "string"}}, ["repo", "query"]),
    _tool_spec("ae_search", "Hybrid FTS5 BM25 + symbol search over the indexed repository.", {"repo": {"type": "string"}, "query": {"type": "string"}, "limit": {"type": "integer"}, "lang": {"type": "string"}, "path_prefix": {"type": "string"}, "max_tokens": {"type": "integer"}}, ["repo", "query"]),
    _tool_spec("ae_symbols", "Search extracted symbols across languages.", {"repo": {"type": "string"}, "pattern": {"type": "string"}, "path": {"type": "string"}, "kind": {"type": "string"}, "limit": {"type": "integer"}}, ["repo"]),
    _tool_spec("ae_outline", "Return structural file outline (imports & symbol line ranges) without file body.", {"repo": {"type": "string"}, "path": {"type": "string"}, "filter": {"type": "string"}, "max_tokens": {"type": "integer"}}, ["repo", "path"]),
    _tool_spec("ae_slice", "Batch ALL needed symbols/line ranges in ONE call via targets=['a.cpp:10-50','a.cpp:120-160'] (never make multiple read_file calls).", {"repo": {"type": "string"}, "path": {"type": "string"}, "targets": {"type": "array", "items": {"type": "string"}}, "symbol": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}, "context": {"type": "integer"}, "max_tokens": {"type": "integer"}, "with_header": {"type": "boolean"}}, ["repo"]),
    _tool_spec("ae_deps", "Inspect outgoing imports and incoming blast-radius dependents for a file.", {"repo": {"type": "string"}, "path": {"type": "string"}, "depth": {"type": "integer"}}, ["repo", "path"]),
    _tool_spec("ae_refs", "Find importers and code references to a symbol or file.", {"repo": {"type": "string"}, "target": {"type": "string"}, "limit": {"type": "integer"}}, ["repo", "target"]),
    _tool_spec("ae_callgraph", "Query symbol-level callers and callees across the repository.", {"repo": {"type": "string"}, "symbol": {"type": "string"}, "direction": {"type": "string", "enum": ["both", "callers", "callees"]}, "depth": {"type": "integer"}, "limit": {"type": "integer"}, "lsp": {"type": "boolean"}}, ["repo", "symbol"]),
    _tool_spec("ae_changed", "Show git-changed files and their indexed symbols.", {"repo": {"type": "string"}, "base": {"type": "string"}}, ["repo"]),
    _tool_spec("ae_pack", "Build a strictly token-budgeted context bundle (outlines + slices) for a query.", {"repo": {"type": "string"}, "query": {"type": "string"}, "budget_tokens": {"type": "integer"}, "include_map": {"type": "boolean"}}, ["repo", "query"]),
    _tool_spec("ae_diff_pack", "Build a strictly token-budgeted git diff + affected symbols + callers bundle.", {"repo": {"type": "string"}, "base": {"type": "string"}, "budget_tokens": {"type": "integer"}}, ["repo"]),
    _tool_spec("ae_trace_pack", "Parse stacktrace text and return strictly budgeted in-repo failing function slices.", {"repo": {"type": "string"}, "trace_text": {"type": "string"}, "budget_tokens": {"type": "integer"}, "max_frames": {"type": "integer"}, "context": {"type": "integer"}}, ["repo", "trace_text"]),
    _tool_spec("ae_tests_for", "Find minimal affected test files for changed or explicit source paths using imports, callgraph & naming.", {"repo": {"type": "string"}, "paths": {"type": "array", "items": {"type": "string"}}, "base": {"type": "string"}, "depth": {"type": "integer"}, "max_tests": {"type": "integer"}}, ["repo"]),
    _tool_spec("ae_run_compact", "Run build/test cmd with compressed log + crash slices. For git diff use ae_diff_pack instead.", {"repo": {"type": "string"}, "command": {"type": "string"}, "budget_tokens": {"type": "integer"}, "timeout": {"type": "integer"}, "include_trace_slices": {"type": "boolean"}, "trace_budget_tokens": {"type": "integer"}, "verbose": {"type": "boolean"}}, ["repo", "command"]),
    # --- Routing Tools ---
    _tool_spec("ae_route_task", "Select or switch model tier (low/medium/high/critical) with IDE runtime presets and cache hysteresis.", {"task": {"type": "string"}, "risk": {"type": "string"}, "phase": {"type": "string"}, "complexity": {"type": "string"}, "dependents_count": {"type": "integer"}, "touched_paths": {"type": "array", "items": {"type": "string"}}, "budget_mode": {"type": "string"}, "expected_turns": {"type": "integer"}, "runtime": {"type": "string"}, "repo": {"type": "string"}, "record": {"type": "boolean"}}, ["task"]),
    _tool_spec("ae_route_plan", "Route a list of workflow steps and estimate cost savings vs always-reasoning.", {"steps": {"type": "array", "items": {"type": "string"}}, "risk": {"type": "string"}, "budget_mode": {"type": "string"}, "runtime": {"type": "string"}}, ["steps"]),
    _tool_spec("ae_escalate", "Escalate active task tier by +1 (respecting 2-Attempt Rule).", {"repo": {"type": "string"}, "reason": {"type": "string"}, "force_critical": {"type": "boolean"}, "runtime": {"type": "string"}}, ["repo", "reason"]),
    _tool_spec("ae_downshift", "Check safe & cache-economical down-shift (respects critical governance gate).", {"repo": {"type": "string"}, "task": {"type": "string"}, "phase": {"type": "string"}, "expected_turns": {"type": "integer"}, "isolated_subtask": {"type": "boolean"}, "override_critical": {"type": "boolean"}, "runtime": {"type": "string"}, "record": {"type": "boolean"}}, ["repo", "task"]),
    # --- Persistent State, Checkpointing & Telemetry Tools ---
    _tool_spec("ae_session_start", "1-call compound startup dossier: brief + index + warm-cache summary (read-only).", {"repo": {"type": "string"}, "max_tokens": {"type": "integer"}}, ["repo"]),
    _tool_spec("ae_checkpoint", "Zero-friction auto-checkpoint capturing git diff, touched symbols, and optional check/note.", {"repo": {"type": "string"}, "note": {"type": "string"}, "cmd": {"type": "string"}, "exit_code": {"type": "integer"}, "summary": {"type": "string"}, "task_id": {"type": "string"}}, ["repo"]),
    _tool_spec("ae_audit_sessions", "Analyze local IDE transcripts (Antigravity/Claude/Codex/Gemini) for repeat-read waste, USD cost & trends.", {"source": {"type": "string"}, "path": {"type": "string"}, "limit": {"type": "integer"}, "compare_window": {"type": "integer"}}, []),
    _tool_spec("ae_brief", "Return 1-call zero-reexploration onboarding dossier with live workspace SHA drift check.", {"repo": {"type": "string"}, "task_id": {"type": "string"}, "max_tokens": {"type": "integer"}}, ["repo"]),
    _tool_spec("ae_state_status", "Return read-only summary of active task, queue, decisions, blockers, and telemetry.", {"repo": {"type": "string"}}, ["repo"]),
    _tool_spec("ae_start_task", "Start or queue a task (supports --parallel and disjoint file ownership).", {"repo": {"type": "string"}, "objective": {"type": "string"}, "criteria": {"type": "string"}, "owner": {"type": "string"}, "tier": {"type": "string"}, "priority": {"type": "string"}, "own_files": {"type": "array", "items": {"type": "string"}}, "parallel": {"type": "boolean"}, "queue": {"type": "boolean"}}, ["repo", "objective"]),
    _tool_spec("ae_accept_task", "Accept a handed-off, queued, or blocked task.", {"repo": {"type": "string"}, "owner": {"type": "string"}, "task_id": {"type": "string"}, "tier": {"type": "string"}}, ["repo", "owner"]),
    _tool_spec("ae_update_task", "Update active task next step, files, notes, tier, or failure count.", {"repo": {"type": "string"}, "next": {"type": "string"}, "task_id": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}}, "own_files": {"type": "array", "items": {"type": "string"}}, "notes": {"type": "string"}, "tier": {"type": "string"}, "failure": {"type": "boolean"}, "reset_failures": {"type": "boolean"}}, ["repo", "next"]),
    _tool_spec("ae_record_inspection", "Record inspected file + disk SHA and finding (preserves multiple line ranges).", {"repo": {"type": "string"}, "path": {"type": "string"}, "finding": {"type": "string"}, "lines": {"type": "string"}, "task_id": {"type": "string"}}, ["repo", "path", "finding"]),
    _tool_spec("ae_record_attempt", "Record tried approach (worked/failed/rejected) to prevent duplicate dead ends.", {"repo": {"type": "string"}, "approach": {"type": "string"}, "outcome": {"type": "string"}, "reason": {"type": "string"}, "task_id": {"type": "string"}}, ["repo", "approach", "outcome", "reason"]),
    _tool_spec("ae_record_check", "Record verified command run and exit code.", {"repo": {"type": "string"}, "cmd": {"type": "string"}, "exit_code": {"type": "integer"}, "summary": {"type": "string"}, "task_id": {"type": "string"}}, ["repo", "cmd", "exit_code"]),
    _tool_spec("ae_record_decision", "Record an architectural decision (ADR) with optional --supersedes.", {"repo": {"type": "string"}, "title": {"type": "string"}, "rationale": {"type": "string"}, "alternatives": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}}, "supersedes": {"type": "string"}, "author": {"type": "string"}, "task_id": {"type": "string"}}, ["repo", "title", "rationale"]),
    _tool_spec("ae_blocker", "Add or resolve a project blocker.", {"repo": {"type": "string"}, "add": {"type": "string"}, "resolve": {"type": "string"}, "resolution": {"type": "string"}, "task_id": {"type": "string"}}, ["repo"]),
    _tool_spec("ae_handoff", "Prepare zero-reexploration HANDOFF.md + handoff.json for next agent.", {"repo": {"type": "string"}, "summary": {"type": "string"}, "next": {"type": "string"}, "recipient": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}}, "entry_points": {"type": "array", "items": {"type": "string"}}, "warnings": {"type": "string"}, "task_id": {"type": "string"}}, ["repo", "summary", "next"]),
    _tool_spec("ae_complete_task", "Mark task completed and clear stale HANDOFF.md.", {"repo": {"type": "string"}, "result": {"type": "string"}, "task_id": {"type": "string"}}, ["repo", "result"]),
    _tool_spec("ae_task_lifecycle", "Transition task lifecycle: block, cancel, reopen, or switch active task.", {"repo": {"type": "string"}, "action": {"type": "string", "enum": ["block", "cancel", "reopen", "switch"]}, "task_id": {"type": "string"}, "reason": {"type": "string"}, "owner": {"type": "string"}}, ["repo", "action"]),
    # --- Prompt Cache Tools ---
    _tool_spec("ae_cache_status", "Inspect registered prompt prefixes, warm TTL windows, source staleness, and cache savings.", {"repo": {"type": "string"}, "name": {"type": "string"}}, ["repo"]),
    _tool_spec("ae_cache_lint", "Audit L0/L1 prompt prefix layers for cache-busters, secrets, and model token thresholds.", {"l0_static": {"type": "string"}, "l1_project": {"type": "string"}, "provider": {"type": "string"}, "model": {"type": "string"}}, ["l0_static"]),
    _tool_spec("ae_cache_register", "Register and lint a reusable prompt prefix snapshot in cache_registry.json.", {"repo": {"type": "string"}, "name": {"type": "string"}, "l0_static": {"type": "string"}, "l1_project": {"type": "string"}, "include_map": {"type": "boolean"}, "include_decisions": {"type": "boolean"}, "provider": {"type": "string"}, "model": {"type": "string"}, "strict": {"type": "boolean"}}, ["repo", "name"]),
    _tool_spec("ae_cache_record_usage", "Record verified provider cache usage metadata and sync telemetry.", {"repo": {"type": "string"}, "name": {"type": "string"}, "usage": {"type": "object"}, "provider": {"type": "string"}, "model": {"type": "string"}, "tier": {"type": "string"}, "ttl_seconds": {"type": "integer"}}, ["repo", "name", "usage"]),
]


def _run_cli_json(main_fn: Any, argv: List[str]) -> Any:
    buf = io.StringIO()
    with redirect_stdout(buf):
        main_fn(argv)
    txt = buf.getvalue().strip()
    try:
        return json.loads(txt)
    except Exception:
        return {"output": txt}


def _call_tool(name: str, args: Dict[str, Any]) -> Any:
    if name == "ae_index":
        return context_index.index(Path(args["repo"]), force=bool(args.get("force", False)), map_budget_tokens=args.get("map_budget_tokens"))
    if name == "ae_map":
        repo = Path(args["repo"]).resolve()
        mp = repo / ".agent-index" / "PROJECT_MAP.md"
        context_index.assert_not_symlink_artifact(mp, repo)
        if not mp.exists():
            context_index.index(repo, map_budget_tokens=args.get("max_tokens"))
        if args.get("max_tokens") is not None or args.get("scope"):
            db, _ = context_index.db_open(repo, read_only=True)
            try:
                return {"map": context_index.build_project_map(repo, db, budget_tokens=int(args.get("max_tokens") or context_index.DEFAULT_MAP_BUDGET_TOKENS), scope=args.get("scope"))}
            finally:
                db.close()
        return {"map": mp.read_text(encoding="utf-8")}
    if name == "ae_inspect":
        return context_index.inspect_query(
            Path(args["repo"]),
            args["query"],
            max_tokens=int(args.get("max_tokens", 1600)),
            lang=args.get("lang"),
            path_prefix=args.get("path_prefix"),
        )
    if name == "ae_search":
        eff_max_tok = args.get("max_tokens")
        if eff_max_tok is None and _ACTIVE_OUTPUT_FORMAT == "compact":
            eff_max_tok = 750
        return context_index.search(Path(args["repo"]), args["query"], limit=int(args.get("limit", 8)), lang=args.get("lang"), path_prefix=args.get("path_prefix"), max_tokens=eff_max_tok)
    if name == "ae_symbols":
        return context_index.list_symbols(Path(args["repo"]), args.get("pattern", ""), path_filter=args.get("path"), kind_filter=args.get("kind"), limit=int(args.get("limit", 30)))
    if name == "ae_outline":
        eff_max_tok = args.get("max_tokens")
        if eff_max_tok is None and _ACTIVE_OUTPUT_FORMAT == "compact":
            eff_max_tok = 750
        return context_index.file_outline(Path(args["repo"]), args["path"], pattern=args.get("filter"), max_tokens=eff_max_tok)
    if name == "ae_slice":
        wh = bool(args.get("with_header", False))
        eff_max_tok = args.get("max_tokens")
        if eff_max_tok is None and _ACTIVE_OUTPUT_FORMAT == "compact":
            eff_max_tok = 800
        if args.get("targets"):
            return context_index.slice_many(Path(args["repo"]), args["targets"], context=int(args.get("context", 2)), max_tokens=eff_max_tok, with_header=wh)
        return context_index.slice_file(Path(args["repo"]), args["path"], start=args.get("start"), end=args.get("end"), symbol=args.get("symbol"), context=int(args.get("context", 2)), max_tokens=eff_max_tok, with_header=wh)
    if name == "ae_deps":
        return context_index.file_deps(Path(args["repo"]), args["path"], depth=int(args.get("depth", 1)))
    if name == "ae_refs":
        return context_index.find_refs(Path(args["repo"]), args["target"], limit=int(args.get("limit", 25)))
    if name == "ae_callgraph":
        return context_index.call_graph(Path(args["repo"]), args["symbol"], direction=args.get("direction", "both"), depth=int(args.get("depth", 2)), limit=int(args.get("limit", 40)), use_lsp=bool(args.get("lsp", False)))
    if name == "ae_changed":
        return context_index.git_changed(Path(args["repo"]), base=args.get("base", "HEAD"))
    if name == "ae_pack":
        return context_index.context_pack(Path(args["repo"]), args["query"], budget_tokens=int(args.get("budget_tokens", 2500)), include_map=bool(args.get("include_map", False)))
    if name == "ae_diff_pack":
        return context_index.diff_pack(Path(args["repo"]), base=args.get("base", "HEAD"), budget_tokens=int(args.get("budget_tokens", 2500)))
    if name == "ae_trace_pack":
        return context_index.trace_pack(Path(args["repo"]), args["trace_text"], budget_tokens=int(args.get("budget_tokens", 1800)), max_frames=int(args.get("max_frames", 6)), context=int(args.get("context", 3)))
    if name == "ae_tests_for":
        return context_index.find_affected_tests(Path(args["repo"]), args.get("paths") or (), base=args.get("base", "HEAD"), depth=int(args.get("depth", 2)), max_tests=int(args.get("max_tests", 15)))
    if name == "ae_run_compact":
        return context_index.run_compact(
            Path(args["repo"]), args["command"], budget_tokens=int(args.get("budget_tokens", 800)), timeout=int(args.get("timeout", 120)),
            shell=True, include_trace_slices=bool(args.get("include_trace_slices", True)), trace_budget_tokens=args.get("trace_budget_tokens"),
            verbose=bool(args.get("verbose", False)),
        )
    if name == "ae_route_task":
        cfg = route_task.load_config()
        repo_p = Path(args["repo"]) if args.get("repo") else None
        sig = route_task._read_repo_signals(repo_p) if repo_p else {}
        touched = list(args.get("touched_paths") or sig.get("touched_paths", []))
        dec = route_task.choose(
            args["task"], args.get("complexity", "auto"), args.get("risk", "medium"), cfg, phase=args.get("phase"),
            current_tier=sig.get("current_tier"), failures=int(sig.get("failures", 0)),
            files_count=len(touched), dependents_count=int(args.get("dependents_count", 0)),
            touched_paths=touched, budget_mode=args.get("budget_mode", "normal"),
            warm_cache_tier=sig.get("warm_cache_tier"), warm_prefix_tokens=int(sig.get("warm_prefix_tokens", 0)),
            expected_subsequent_turns=int(args.get("expected_turns", 1)), runtime=args.get("runtime"),
        )
        if repo_p and args.get("record"):
            route_task._record_route_in_state(repo_p, dec, args["task"])
        return dec
    if name == "ae_route_plan":
        return route_task.route_plan(args["steps"], route_task.load_config(), risk=args.get("risk", "medium"), budget_mode=args.get("budget_mode", "normal"), runtime=args.get("runtime"))
    if name == "ae_escalate":
        argv = ["escalate", str(args["repo"]), "--reason", args["reason"]]
        if args.get("force_critical"):
            argv.append("--force-critical")
        if args.get("runtime"):
            argv.extend(["--runtime", args["runtime"]])
        return _run_cli_json(route_task.main, argv)
    if name == "ae_downshift":
        argv = ["downshift", str(args["repo"]), "--task", args["task"], "--phase", args.get("phase", "format"), "--expected-turns", str(int(args.get("expected_turns", 1)))]
        if args.get("isolated_subtask"):
            argv.append("--isolated-subtask")
        if args.get("override_critical"):
            argv.append("--override-critical")
        if args.get("runtime"):
            argv.extend(["--runtime", args["runtime"]])
        if args.get("record"):
            argv.append("--record")
        return _run_cli_json(route_task.main, argv)
    if name == "ae_session_start":
        return agent_state.build_session_start(Path(args["repo"]), max_tokens=int(args.get("max_tokens", 1200)))
    if name == "ae_checkpoint":
        argv = ["checkpoint", str(args["repo"])]
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        if args.get("note"):
            argv.extend(["--note", args["note"]])
        if args.get("cmd"):
            argv.extend(["--cmd", args["cmd"], "--exit-code", str(int(args.get("exit_code", 0)))])
        if args.get("summary"):
            argv.extend(["--summary", args["summary"]])
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_audit_sessions":
        ep = Path(args["path"]) if args.get("path") else None
        return agent_state.audit_sessions(source=args.get("source", "auto"), explicit_path=ep, limit=int(args.get("limit", 6)), compare_window=args.get("compare_window"))
    if name == "ae_brief":
        repo = Path(args["repo"]).resolve()
        _sd, st, _exists = agent_state.load_state_readonly(repo)
        return agent_state.build_brief(repo, st, task_id=args.get("task_id"), max_tokens=int(args.get("max_tokens", 1200)))
    if name == "ae_state_status":
        repo = Path(args["repo"]).resolve()
        _sd, st, exists = agent_state.load_state_readonly(repo)
        tid = st["active_task"]
        return {"initialized": exists, "active_task": tid, "tasks_count": len(st["tasks"]), "active_decisions": sum(1 for d in st["decisions"] if d["status"] == "active"), "open_blockers": sum(1 for b in st["blockers"] if b["status"] == "open"), "telemetry": st["telemetry"]}
    if name == "ae_start_task":
        argv = ["start", str(args["repo"]), "--objective", args["objective"], "--criteria", args.get("criteria", "Not specified"), "--tier", args.get("tier", "medium"), "--priority", args.get("priority", "normal")]
        if args.get("owner"):
            argv.extend(["--owner", args["owner"]])
        if args.get("own_files"):
            argv.extend(["--own-files", ",".join(args["own_files"])])
        if args.get("parallel"):
            argv.append("--parallel")
        if args.get("queue"):
            argv.append("--queue")
        res = _run_cli_json(agent_state.main, argv)
        return res if isinstance(res, dict) and "task_id" in res else {"task_id": res.get("output") if isinstance(res, dict) else res}
    if name == "ae_accept_task":
        argv = ["accept", str(args["repo"]), "--owner", args["owner"]]
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        if args.get("tier"):
            argv.extend(["--tier", args["tier"]])
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_update_task":
        argv = ["update", str(args["repo"]), "--next", args["next"]]
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        if args.get("files"):
            argv.extend(["--files", ",".join(args["files"])])
        if args.get("own_files"):
            argv.extend(["--own-files", ",".join(args["own_files"])])
        if args.get("notes"):
            argv.extend(["--notes", args["notes"]])
        if args.get("tier"):
            argv.extend(["--tier", args["tier"]])
        if args.get("failure"):
            argv.append("--failure")
        if args.get("reset_failures"):
            argv.append("--reset-failures")
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_record_inspection":
        argv = ["record-inspection", str(args["repo"]), "--path", args["path"], "--finding", args["finding"]]
        if args.get("lines"):
            argv.extend(["--lines", args["lines"]])
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_record_attempt":
        argv = ["record-attempt", str(args["repo"]), "--approach", args["approach"], "--outcome", args["outcome"], "--reason", args["reason"]]
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_record_check":
        argv = ["record-check", str(args["repo"]), "--cmd", args["cmd"], "--exit-code", str(int(args["exit_code"]))]
        if args.get("summary"):
            argv.extend(["--summary", args["summary"]])
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_record_decision":
        argv = ["decision", str(args["repo"]), "--title", args["title"], "--rationale", args["rationale"]]
        if args.get("alternatives"):
            argv.extend(["--alternatives", args["alternatives"]])
        if args.get("files"):
            argv.extend(["--files", ",".join(args["files"])])
        if args.get("supersedes"):
            argv.extend(["--supersedes", args["supersedes"]])
        if args.get("author"):
            argv.extend(["--author", args["author"]])
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_blocker":
        argv = ["blocker", str(args["repo"])]
        if args.get("add"):
            argv.extend(["--add", args["add"]])
        if args.get("resolve"):
            argv.extend(["--resolve", args["resolve"], "--resolution", args.get("resolution", "resolved")])
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_handoff":
        argv = ["handoff", str(args["repo"]), "--summary", args["summary"], "--next", args["next"], "--recipient", args.get("recipient", "next-agent")]
        if args.get("files"):
            argv.extend(["--files", ",".join(args["files"])])
        if args.get("entry_points"):
            argv.extend(["--entry-points", ",".join(args["entry_points"])])
        if args.get("warnings"):
            argv.extend(["--warnings", args["warnings"]])
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_complete_task":
        argv = ["complete", str(args["repo"]), "--result", args["result"]]
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_task_lifecycle":
        act = args["action"]
        argv = [act, str(args["repo"])]
        if args.get("task_id"):
            argv.extend(["--task-id", args["task_id"]])
        if act in ("block", "cancel"):
            argv.extend(["--reason", args.get("reason") or f"{act} requested"])
        elif act == "reopen" and args.get("owner"):
            argv.extend(["--owner", args["owner"]])
        return _run_cli_json(agent_state.main, argv)
    if name == "ae_cache_status":
        return prompt_cache.cache_status(Path(args["repo"]), name=args.get("name"))
    if name == "ae_cache_lint":
        return prompt_cache.lint_prefix(args["l0_static"], args.get("l1_project", ""), provider=args.get("provider"), model=args.get("model", ""))
    if name == "ae_cache_register":
        repo_p = Path(args["repo"])
        l0, l1, sh = prompt_cache.assemble_layers(repo_p, l0_text=args.get("l0_static", ""), l1_text=args.get("l1_project", ""), include_map=bool(args.get("include_map", False)), include_decisions=bool(args.get("include_decisions", False)), redact=False)
        return prompt_cache.register_prefix(repo_p, args["name"], l0, l1, source_hashes=sh, provider=args.get("provider"), model=args.get("model", ""), strict=bool(args.get("strict", False)))
    if name == "ae_cache_record_usage":
        return prompt_cache.record_usage(Path(args["repo"]), args["name"], args.get("provider"), args.get("model", ""), args["usage"], tier=args.get("tier", "medium"), ttl_seconds=args.get("ttl_seconds"))
    raise KeyError(f"Unknown tool: {name}")


def _cap_compact_output(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    notice = f"\n... [capped at {max_chars} chars to prevent IDE truncation; narrow targets/query or pass smaller max_tokens]"
    cut = max(80, max_chars - len(notice))
    nl = text.rfind("\n", 0, cut)
    clipped = text[:nl] if nl >= int(cut * 0.6) else text[:cut]
    return clipped.rstrip() + notice


def _format_tool_output(tname: str, result: Any, output_format: Optional[str] = None, max_chars: Optional[int] = None) -> str:
    fmt = (output_format or _ACTIVE_OUTPUT_FORMAT or "json").strip().lower()
    eff_cap = _ACTIVE_MAX_OUTPUT_CHARS if max_chars is None else int(max_chars)
    if fmt == "compact" and isinstance(result, dict):
        if tname == "ae_inspect":
            return _cap_compact_output(context_index._format_compact_inspect(result), eff_cap)
        if tname == "ae_slice":
            if "slices" in result:
                return _cap_compact_output(context_index._format_compact_multi_slice(result), eff_cap)
            stale = " [STALE]" if result.get("index_stale") else ""
            out = f"# {result['path']} L{result['start_line']}-{result['end_line']}/{result['total_lines']} (~{result['slice_tokens_est']} tok, -{result['token_savings_pct']}%){stale}\n{result['text']}"
            return _cap_compact_output(out, eff_cap)
        if tname == "ae_diff_pack":
            return _cap_compact_output(context_index._format_compact_diff_pack(result), eff_cap)
        if tname == "ae_tests_for":
            return _cap_compact_output(context_index._format_compact_tests_for(result), eff_cap)
        if tname == "ae_run_compact":
            log_note = f" | full_log={result['full_log']}" if result.get("full_log") else ""
            hdr = f"$ {result['cmd']} -> exit {result['exit_code']} ({result['duration_ms']}ms, ~{result['raw_tokens_est']} -> ~{result['compact_tokens_est']} tok, -{result['token_savings_pct']}%){log_note}"
            parts = [hdr, result.get("output", "")]
            if result.get("trace_slices_md"):
                parts.append(result["trace_slices_md"])
            return _cap_compact_output("\n".join(p for p in parts if p), eff_cap)
        if tname == "ae_brief" and result.get("brief_markdown"):
            return _cap_compact_output(str(result["brief_markdown"]), eff_cap)
        if tname == "ae_map" and result.get("map"):
            return _cap_compact_output(str(result["map"]), eff_cap)
        if tname == "ae_outline":
            lines = [f"{result['path']} ({result['lines']}L, ~{result['full_file_tokens_est']} tok -> ~{result['outline_tokens_est']} tok, -{result['token_savings_pct']}%)"]
            for s in result.get("symbols", []):
                lines.append(f"  L{s['lines']} [{s['kind']}] {s['signature']}")
            if result.get("truncated"):
                lines.append(f"... [showing {result.get('shown_symbols', len(result.get('symbols', [])))}/{result.get('total_symbols', '?')} symbols; pass filter='...' to narrow]")
            return _cap_compact_output("\n".join(lines), eff_cap)
    if fmt == "compact" and tname == "ae_search" and isinstance(result, list):
        return _cap_compact_output(context_index._format_compact_search(result), eff_cap)
    return json.dumps(result, separators=(",", ":"), ensure_ascii=False)


def handle_rpc(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Process one JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        client_pv = params.get("protocolVersion")
        negotiated = client_pv if client_pv in SUPPORTED_PROTOCOL_VERSIONS else (SUPPORTED_PROTOCOL_VERSIONS[-1] if client_pv else DEFAULT_PROTOCOL_VERSION)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": get_tools()}}
    if method == "tools/call":
        tname = params.get("name", "")
        targs = params.get("arguments") or {}
        try:
            result = _call_tool(tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": _format_tool_output(tname, result)}], "isError": False},
            }
        except (SystemExit, Exception) as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
            }
    if req_id is None:
        return None
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def _read_message(stream: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """Read either Content-Length framed (any header order) or newline-delimited JSON-RPC message."""
    while True:
        first = stream.readline()
        if not first:
            return None, "jsonl"
        raw_line = first.decode("utf-8", errors="replace") if isinstance(first, bytes) else first
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith(("{", "[")):
            return json.loads(stripped), "jsonl"
        # HTTP/LSP header framing: accept Content-Type / Content-Length in any order!
        headers: Dict[str, str] = {}
        line = stripped
        while True:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            else:
                raise ValueError(f"Malformed JSON-RPC header or JSON line: {line[:80]}")
            nxt = stream.readline()
            if not nxt or nxt in (b"\r\n", b"\n", "\r\n", "\n"):
                break
            line = (nxt.decode("utf-8", errors="replace") if isinstance(nxt, bytes) else nxt).strip()
        if "content-length" not in headers:
            raise ValueError("Missing Content-Length header in framed JSON-RPC message")
        length = int(headers["content-length"])
        body = stream.read(length)
        text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
        return json.loads(text), "lsp"


def _write_message(stream: Any, payload: Dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio() -> int:
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        try:
            msg, framing = _read_message(stdin)
        except Exception as exc:
            _write_message(stdout, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}, "jsonl")
            continue
        if msg is None:
            return 0
        resp = handle_rpc(msg)
        if resp is not None:
            _write_message(stdout, resp, framing)


def main(argv: Optional[List[str]]=None) -> int:
    global _ACTIVE_PROFILE, _ACTIVE_OUTPUT_FORMAT, _ACTIVE_MAX_OUTPUT_CHARS
    ap = argparse.ArgumentParser(description="AgentEfficiency zero-dependency MCP JSON-RPC stdio server.")
    ap.add_argument(
        "--profile",
        choices=sorted(TOOL_PROFILES.keys()),
        default=None,
        help="Tool profile: 'core' (8 lean tools, lowest schema token tax), 'ide' (15 tools), or 'full' (40 tools)",
    )
    ap.add_argument(
        "--output-format",
        choices=["json", "compact"],
        default=None,
        help="Tool response format: 'json' (minified JSON, default) or 'compact' (token-saving text)",
    )
    ap.add_argument(
        "--max-output-chars",
        type=int,
        default=None,
        help="Soft char cap for compact MCP tool output to avoid IDE truncation (default 3400; 0 disables)",
    )
    ap.add_argument("--list-tools", action="store_true", help="Print exposed MCP tools as JSON and exit")
    args = ap.parse_args(argv)
    if args.profile:
        _ACTIVE_PROFILE = args.profile
    else:
        env_prof = os.getenv("AGENT_EFFICIENCY_MCP_PROFILE", "").strip().lower()
        if env_prof in TOOL_PROFILES:
            _ACTIVE_PROFILE = env_prof
    if args.output_format:
        _ACTIVE_OUTPUT_FORMAT = args.output_format
    else:
        env_fmt = os.getenv("AGENT_EFFICIENCY_MCP_FORMAT", "").strip().lower()
        if env_fmt in ("json", "compact"):
            _ACTIVE_OUTPUT_FORMAT = env_fmt
    if args.max_output_chars is not None:
        _ACTIVE_MAX_OUTPUT_CHARS = max(0, int(args.max_output_chars))
    else:
        try:
            env_mc = os.getenv("AGENT_EFFICIENCY_MCP_MAX_CHARS", "").strip()
            if env_mc:
                _ACTIVE_MAX_OUTPUT_CHARS = max(0, int(env_mc))
        except ValueError:
            pass
    active_tools = get_tools(_ACTIVE_PROFILE)
    if args.list_tools:
        schema_tok_est = max(1, (len(json.dumps(active_tools, separators=(",", ":"))) + 3) // 4)
        print(
            json.dumps(
                {
                    "server": SERVER_NAME,
                    "version": SERVER_VERSION,
                    "profile": _ACTIVE_PROFILE,
                    "tool_count": len(active_tools),
                    "schema_tokens_est": schema_tok_est,
                    "tools": [t["name"] for t in active_tools],
                },
                indent=2,
            )
        )
        return 0
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
