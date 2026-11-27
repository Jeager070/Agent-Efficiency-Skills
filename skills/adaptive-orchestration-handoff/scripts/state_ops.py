"""Task lifecycle, checkpoint, decision, handoff, and read-only query command handlers for agent_state.py."""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from _ae_core import (
    DEFAULT_TIER_PRICES,
    atomic_write_json,
    atomic_write_text,
    estimate_tokens,
    file_lock,
    is_within,
    redact_secrets_with_flag as redact_secrets,
    sanitize_inline,
)
from state_render import (
    cache_summary as _cache_summary,
    index_summary_for_files as _index_summary_for_files,
    relevant_decisions as _relevant_decisions,
    render_handoff_markdown,
)
from state_store import (
    SCHEMA_VERSION,
    TIER_TO_ALIAS,
    _check_ownership_conflicts,
    _file_sha12,
    _git_snapshot,
    _parse_rel_paths,
    _promote_next_active,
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


def handle_readonly(repo: Path, args: Any) -> int:
    _sd, st, exists = load_state_readonly(repo)
    if args.subcmd == "list":
        tasks = [t for t in st["tasks"].values() if not args.status or t["status"] == args.status]
        print(json.dumps({"initialized": exists, "active_task": st["active_task"], "count": len(tasks), "tasks": tasks}, indent=2, ensure_ascii=False))
    elif args.subcmd == "status":
        tid = st["active_task"]
        a = st["tasks"].get(tid) if tid else None
        print(json.dumps({
            "initialized": exists, "schema_version": st["schema_version"], "active_task": tid,
            "active_summary": {"objective": a["objective"], "status": a["status"], "owner": a["owner"], "tier": a["model_tier"], "failures": a["failures_count"], "next": a["next"]} if a else None,
            "in_progress_count": sum(1 for t in st["tasks"].values() if t["status"] == "in_progress"),
            "queued_count": sum(1 for t in st["tasks"].values() if t["status"] == "queued"),
            "handed_off_count": sum(1 for t in st["tasks"].values() if t["status"] == "handed_off"),
            "blocked_count": sum(1 for t in st["tasks"].values() if t["status"] == "blocked"),
            "completed_count": sum(1 for t in st["tasks"].values() if t["status"] == "completed"),
            "active_decisions_count": sum(1 for d in st["decisions"] if d["status"] == "active"),
            "open_blockers_count": sum(1 for b in st["blockers"] if b["status"] == "open"),
            "telemetry": st["telemetry"],
        }, indent=2, ensure_ascii=False))
    elif args.subcmd == "brief":
        res = build_brief(repo, st, task_id=args.task_id, max_tokens=args.max_tokens)
        if args.format == "gemini-hook":
            payload = {"hookSpecificOutput": {"additionalContext": res["markdown"]}} if (res.get("has_task") or res.get("has_checkpoint")) else {}
            print(json.dumps(payload, ensure_ascii=False))
        elif args.format == "md":
            print(res["markdown"], end="")
        else:
            print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.subcmd == "session-start":
        ss = build_session_start(
            repo,
            max_tokens=args.max_tokens,
            include_map=not getattr(args, "no_map", False),
            auto_index=bool(getattr(args, "auto_index", False)),
        )
        has_signal = bool(
            ss.get("initialized")
            or ss.get("index", {}).get("indexed")
            or ss.get("recent_git", {}).get("is_git")
            or ss.get("brief", {}).get("has_task")
            or ss.get("brief", {}).get("has_checkpoint")
        )
        if args.format == "claude-hook":
            payload = (
                {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ss["markdown"]}}
                if has_signal
                else {}
            )
            print(json.dumps(payload, ensure_ascii=False))
        elif args.format == "gemini-hook":
            payload = {"hookSpecificOutput": {"additionalContext": ss["markdown"]}} if has_signal else {}
            print(json.dumps(payload, ensure_ascii=False))
        elif args.format == "json":
            print(json.dumps(ss, indent=2, ensure_ascii=False))
        else:
            print(ss["markdown"], end="")
    elif args.subcmd == "decisions":
        decs = st["decisions"] if args.all else [d for d in st["decisions"] if d["status"] == "active"]
        if args.file:
            tf = normalize_rel_path(args.file)
            decs = [d for d in decs if not d.get("scope_files") or tf in d["scope_files"]]
        if args.query:
            q = args.query.lower()
            decs = [d for d in decs if q in d["title"].lower() or q in d["rationale"].lower()]
        print(json.dumps({"count": len(decs), "decisions": decs}, indent=2, ensure_ascii=False))
    elif args.subcmd == "metrics":
        telem = st["telemetry"]
        tot_in = telem["input_tokens"]
        print(json.dumps({**telem, "cache_read_pct": round((telem["cached_input_tokens"] / tot_in) * 100.0, 2) if tot_in > 0 else 0.0}, indent=2, ensure_ascii=False))
    return 0


def handle_checkpoint(repo: Path, args: Any) -> int:
    sd = _safe_state_dir(repo)
    live_git = _git_snapshot(repo)
    dirty_paths: List[str] = []
    for raw_p in live_git.get("dirty_paths", []):
        if raw_p:
            try:
                dirty_paths.append(normalize_rel_path(raw_p))
            except SystemExit:
                pass
    dirty_paths = sorted(set(dirty_paths))
    has_existing = (sd / "state.json").is_file()
    if args.hook_format != "none" and not has_existing and not dirty_paths and not args.note and not args.check_cmd:
        print("{}")
        return 0
    with file_lock(sd / ".state.lock"):
        sd, st = init_state(repo)
        tid = args.task_id or st.get("active_task")
        if tid and tid not in st["tasks"]:
            tid = None
        now = now_iso()
        idx_info = _index_summary_for_files(repo, dirty_paths)
        note_clean, r_note = redact_secrets(args.note) if args.note else ("", False)
        chk_obj: Optional[Dict[str, Any]] = None
        if args.check_cmd is not None and args.exit_code is not None:
            cc, _ = redact_secrets(args.check_cmd)
            sc, _ = redact_secrets(args.summary)
            chk_obj = {"cmd": cc, "exit_code": args.exit_code, "summary": sc, "git_head": live_git.get("head", "nogit"), "at": now, "agent": os.getenv("USER", "agent")}
        if tid:
            t = st["tasks"][tid]
            if dirty_paths:
                t["files_touched"] = sorted(set(t["files_touched"] + dirty_paths))
                t["files"] = t["files_touched"]
            if note_clean:
                t["progress_log"] = (t["progress_log"] + [{"at": now, "agent": t["owner"], "note": f"[checkpoint] {note_clean}"}])[-25:]
            if chk_obj:
                t["verified_checks"].append(chk_obj)
                t["tests"].append(f"{chk_obj['cmd']} (exit {chk_obj['exit_code']})")
                t["failures_count"] = 0 if chk_obj["exit_code"] == 0 else int(t.get("failures_count", 0)) + 1
            t["updated_at"] = now
        st["last_checkpoint"] = {
            "at": now, "task_id": tid, "note": note_clean, "dirty_paths": dirty_paths[:25],
            "touched_symbols": idx_info.get("touched_file_symbols", {}), "git_snapshot": live_git, "last_check": chk_obj,
        }
        save_state(sd, st)
        if args.hook_format in ("gemini", "claude"):
            print("{}")
        else:
            print(json.dumps({"checkpointed": True, "task_id": tid, "dirty_count": len(dirty_paths), "checkpoint_md": str(sd / "CHECKPOINT.md"), "secrets_redacted": r_note}, indent=2))
    return 0


def handle_mutating(repo: Path, args: Any) -> int:
    sd = _safe_state_dir(repo)
    with file_lock(sd / ".state.lock"):
        sd, st = init_state(repo)
        sub = args.subcmd

        if sub == "init":
            print(sd)
            return 0
        if sub in ("start", "queue"):
            return _op_start(sd, st, args)
        if sub == "decision":
            return _op_decision(sd, st, args)
        if sub == "blocker":
            return _op_blocker(sd, st, args)
        if sub == "prune":
            return _op_prune(sd, st, args)
        if sub == "reopen":
            return _op_reopen(sd, st, args)
        if sub == "switch":
            return _op_switch(sd, st, args)
        if sub == "record-usage":
            return _op_record_usage(sd, st, args)
        if sub == "accept":
            return _op_accept(repo, sd, st, args)

        tid = _resolve_task_id(st, getattr(args, "task_id", None))
        t = st["tasks"][tid]
        if sub == "block":
            return _op_block(sd, st, tid, t, args)
        if sub == "cancel":
            return _op_cancel(sd, st, tid, t, args)
        if sub == "update":
            return _op_update(sd, st, tid, t, args)
        if sub == "record-inspection":
            return _op_record_inspection(repo, sd, st, tid, t, args)
        if sub == "record-attempt":
            return _op_record_attempt(sd, st, tid, t, args)
        if sub == "record-check":
            return _op_record_check(repo, sd, st, tid, t, args)
        if sub == "complete":
            return _op_complete(sd, st, tid, t, args)
        if sub == "handoff":
            return _op_handoff(repo, sd, st, tid, t, args)
    return 0


def _op_start(sd: Path, st: Dict[str, Any], args: Any) -> int:
    is_q = args.subcmd == "queue" or getattr(args, "queue", False)
    is_p = getattr(args, "parallel", False)
    if not is_q and not is_p and st["active_task"]:
        raise SystemExit(f"Active task '{st['active_task']}' exists. Update, complete, hand off, or pass --queue / --parallel.")
    obj_c, r1 = redact_secrets(args.objective)
    crit_c, r2 = redact_secrets(args.criteria)
    owned = _parse_rel_paths(getattr(args, "own_files", ""))
    tid = "T-" + uuid.uuid4().hex[:8]
    if not is_q and owned:
        conflicts = _check_ownership_conflicts(st, tid, owned)
        if conflicts:
            raise SystemExit(f"File ownership conflict with active task: {json.dumps(conflicts)}")
    tier, alias = args.tier, TIER_TO_ALIAS[args.tier]
    owner = sanitize_inline(getattr(args, "owner", os.getenv("USER", "agent")))
    now = now_iso()
    st["tasks"][tid] = {
        "id": tid, "status": "queued" if is_q else "in_progress", "priority": args.priority,
        "owner": owner, "owner_history": [{"agent": owner, "model_alias": alias, "started_at": now}],
        "objective": obj_c, "criteria": crit_c, "next": "Query local index (`map`/`search`), check active decisions, and slice target symbols.",
        "model_tier": tier, "model_alias": alias, "human_approval_required": tier == "critical",
        "owned_files": owned, "files_touched": [], "files": [],
        "files_inspected": {}, "verified_checks": [], "attempted_approaches": [], "progress_log": [],
        "routing_history": [{"at": now, "from_tier": None, "to_tier": tier, "action": "select", "task": obj_c[:120], "reasons": ["initial task tier"]}],
        "failures_count": 0, "handoff_count": 0, "tests": [], "created_at": now, "updated_at": now,
    }
    if not is_q and (not st["active_task"] or not is_p):
        st["active_task"] = tid
    save_state(sd, st)
    print(tid) if (args.subcmd == "start" and not (r1 or r2)) else print(json.dumps({"task_id": tid, "status": st["tasks"][tid]["status"], "secrets_redacted": r1 or r2}, indent=2))
    return 0


def _op_decision(sd: Path, st: Dict[str, Any], args: Any) -> int:
    tc, r1 = redact_secrets(args.title)
    rc, r2 = redact_secrets(args.rationale)
    ac, r3 = redact_secrets(args.alternatives)
    did = f"D-{len(st['decisions']) + 1:03d}"
    if args.supersedes:
        hit = next((d for d in st["decisions"] if d["id"] == args.supersedes), None)
        if not hit:
            raise SystemExit(f"Decision ID to supersede not found: {args.supersedes}")
        hit["status"], hit["superseded_by"] = "superseded", did
    st["decisions"].append({
        "id": did, "title": tc, "status": "active", "rationale": rc, "alternatives_rejected": ac,
        "scope_files": _parse_rel_paths(args.files), "task_id": args.task_id or st["active_task"],
        "superseded_by": None, "author": sanitize_inline(args.author), "created_at": now_iso(),
    })
    save_state(sd, st)
    print(json.dumps({"decision_id": did, "secrets_redacted": r1 or r2 or r3, "state_dir": str(sd)}, indent=2))
    return 0


def _op_blocker(sd: Path, st: Dict[str, Any], args: Any) -> int:
    if args.add:
        dc, red = redact_secrets(args.add)
        bid = f"B-{len(st['blockers']) + 1:03d}"
        st["blockers"].append({"id": bid, "task_id": args.task_id or st["active_task"], "description": dc, "status": "open", "created_at": now_iso(), "resolved_at": None, "resolution": None})
        save_state(sd, st)
        print(json.dumps({"blocker_id": bid, "status": "open", "secrets_redacted": red}, indent=2))
        return 0
    if args.resolve:
        rc, _ = redact_secrets(args.resolution)
        b = next((x for x in st["blockers"] if x["id"] == args.resolve), None)
        if not b:
            raise SystemExit(f"Blocker ID not found: {args.resolve}")
        b["status"], b["resolved_at"], b["resolution"] = "resolved", now_iso(), rc
        save_state(sd, st)
        print(json.dumps({"blocker_id": b["id"], "status": "resolved"}, indent=2))
        return 0
    raise SystemExit("Supply either --add or --resolve.")


def _op_prune(sd: Path, st: Dict[str, Any], args: Any) -> int:
    keep = max(0, int(args.keep_completed))
    done = [t for t in st["tasks"].values() if t["status"] in ("completed", "cancelled")]
    done.sort(key=lambda x: x.get("completed_at") or x.get("updated_at", ""), reverse=True)
    to_archive = done[keep:]
    if to_archive:
        arch_dir = sd / "archive"
        arch_dir.mkdir(exist_ok=True)
        atomic_write_json(arch_dir / f"tasks-{time.strftime('%Y%m%d-%H%M%S')}.json", to_archive)
        for t_item in to_archive:
            st["tasks"].pop(t_item["id"], None)
        save_state(sd, st)
    print(json.dumps({"pruned": len(to_archive), "remaining_tasks": len(st["tasks"])}, indent=2))
    return 0


def _op_reopen(sd: Path, st: Dict[str, Any], args: Any) -> int:
    tid = _validate_task_id(args.task_id)
    if tid not in st["tasks"]:
        raise SystemExit(f"Unknown task ID: {tid}")
    t = st["tasks"][tid]
    if t["status"] not in ("completed", "cancelled"):
        raise SystemExit(f"Task '{tid}' has status '{t['status']}' (expected completed or cancelled).")
    conflicts = _check_ownership_conflicts(st, tid, t.get("owned_files", []))
    if conflicts:
        raise SystemExit(f"Cannot reopen task due to file ownership conflicts: {json.dumps(conflicts)}")
    now = now_iso()
    t["status"], t["owner"], t["updated_at"] = "in_progress", sanitize_inline(args.owner), now
    t["progress_log"].append({"at": now, "agent": t["owner"], "note": "Reopened task."})
    st["active_task"] = tid
    save_state(sd, st)
    print(json.dumps({"task_id": tid, "status": "in_progress", "owner": t["owner"]}, indent=2))
    return 0


def _op_switch(sd: Path, st: Dict[str, Any], args: Any) -> int:
    tid = _validate_task_id(args.task_id)
    if tid not in st["tasks"]:
        raise SystemExit(f"Unknown task ID: {tid}")
    if st["tasks"][tid]["status"] != "in_progress":
        raise SystemExit(f"Cannot switch to task '{tid}' with status '{st['tasks'][tid]['status']}' (expected in_progress; use `accept` for handed_off/queued/blocked).")
    st["active_task"] = tid
    save_state(sd, st)
    print(json.dumps({"active_task": tid, "objective": st["tasks"][tid]["objective"]}, indent=2))
    return 0


def _op_record_usage(sd: Path, st: Dict[str, Any], args: Any) -> int:
    p_in, p_cached, p_out = DEFAULT_TIER_PRICES[args.tier]
    actual = (max(0, args.input_tokens - args.cached_tokens) * p_in + args.cached_tokens * p_cached + args.cache_write_tokens * (p_in * 0.25) + args.output_tokens * p_out) / 1_000_000.0
    r_in, _rc, r_out = DEFAULT_TIER_PRICES["high"]
    savings = max(0.0, (args.input_tokens * r_in + args.output_tokens * r_out) / 1_000_000.0 - actual)
    telem = st["telemetry"]
    telem["calls"] += 1
    telem["input_tokens"] += args.input_tokens
    telem["cached_input_tokens"] += args.cached_tokens
    telem["cache_write_tokens"] += args.cache_write_tokens
    telem["output_tokens"] += args.output_tokens
    telem["estimated_cost_usd"] = round(telem["estimated_cost_usd"] + actual, 6)
    telem["estimated_savings_vs_uncached_reasoning_usd"] = round(telem["estimated_savings_vs_uncached_reasoning_usd"] + savings, 6)
    tb = telem["by_tier"].setdefault(args.tier, {"calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0})
    tb["calls"] += 1
    tb["input_tokens"] += args.input_tokens
    tb["cached_tokens"] += args.cached_tokens
    tb["output_tokens"] += args.output_tokens
    save_state(sd, st)
    print(json.dumps({"recorded": True, "call_cost_usd": round(actual, 6), "savings_usd": round(savings, 6)}, indent=2))
    return 0


def _op_accept(repo: Path, sd: Path, st: Dict[str, Any], args: Any) -> int:
    tid = args.task_id
    if not tid:
        cands = [x for x in st["tasks"].values() if x["status"] in ("handed_off", "queued", "blocked")]
        if not cands:
            raise SystemExit("No handed_off, queued, or blocked task available to accept.")
        cands.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        tid = cands[0]["id"]
    _validate_task_id(tid)
    if tid not in st["tasks"]:
        raise SystemExit(f"Unknown task ID: {tid}")
    t = st["tasks"][tid]
    if t["status"] not in ("handed_off", "queued", "blocked"):
        raise SystemExit(f"Cannot accept task '{tid}' with status '{t['status']}' (expected handed_off, queued, or blocked).")
    conflicts = _check_ownership_conflicts(st, tid, t.get("owned_files", []))
    if conflicts:
        raise SystemExit(f"Cannot accept task due to file ownership conflicts: {json.dumps(conflicts)}")
    now = now_iso()
    if t.get("owner_history"):
        t["owner_history"][-1].setdefault("ended_at", now)
    if args.tier:
        if args.tier != t["model_tier"]:
            st["telemetry"]["model_switches"] += 1
        t["model_tier"] = args.tier
        t["model_alias"] = args.model_alias or TIER_TO_ALIAS[args.tier]
    elif args.model_alias:
        t["model_alias"] = args.model_alias
    t["owner"], t["status"], t["updated_at"] = sanitize_inline(args.owner), "in_progress", now
    t["owner_history"].append({"agent": t["owner"], "model_alias": t["model_alias"], "started_at": now})
    t["progress_log"].append({"at": now, "agent": t["owner"], "note": f"Accepted task ownership ({t['model_tier']}/{t['model_alias']})."})
    st["active_task"] = tid
    save_state(sd, st)
    b = build_brief(repo, st, task_id=tid)
    needs_human = bool(t.get("human_approval_required") or t["model_tier"] == "critical")
    print(json.dumps({
        "task_id": tid, "status": "in_progress", "owner": t["owner"],
        "model_tier": t["model_tier"], "model_alias": t["model_alias"],
        "human_approval_required": needs_human,
        "drifted_files": b["drifted_files"], "git_head_drifted": b["git_head_drifted"],
    }, indent=2))
    return 0


def _op_block(sd: Path, st: Dict[str, Any], tid: str, t: Dict[str, Any], args: Any) -> int:
    rc, red = redact_secrets(args.reason)
    now = now_iso()
    bid = f"B-{len(st['blockers']) + 1:03d}"
    st["blockers"].append({"id": bid, "task_id": tid, "description": rc, "status": "open", "created_at": now, "resolved_at": None, "resolution": None})
    t["status"], t["updated_at"] = "blocked", now
    t["progress_log"].append({"at": now, "agent": t["owner"], "note": f"Blocked ({bid}): {rc}"})
    if st["active_task"] == tid:
        _promote_next_active(st)
    save_state(sd, st)
    print(json.dumps({"task_id": tid, "status": "blocked", "blocker_id": bid, "secrets_redacted": red}, indent=2))
    return 0


def _op_cancel(sd: Path, st: Dict[str, Any], tid: str, t: Dict[str, Any], args: Any) -> int:
    rc, red = redact_secrets(args.reason)
    now = now_iso()
    t["status"], t["result"], t["completed_at"], t["updated_at"] = "cancelled", rc, now, now
    t["progress_log"].append({"at": now, "agent": t["owner"], "note": f"Cancelled: {rc}"})
    if st["active_task"] == tid:
        _promote_next_active(st)
    save_state(sd, st)
    print(json.dumps({"task_id": tid, "status": "cancelled", "secrets_redacted": red}, indent=2))
    return 0


def _op_update(sd: Path, st: Dict[str, Any], tid: str, t: Dict[str, Any], args: Any) -> int:
    nc, r1 = redact_secrets(args.next)
    notes_c, r2 = redact_secrets(args.notes)
    t["next"] = nc
    nf = _parse_rel_paths(args.files)
    if nf:
        t["files_touched"] = sorted(set(t["files_touched"] + nf))
        t["files"] = t["files_touched"]
    of = _parse_rel_paths(args.own_files)
    if of:
        conflicts = _check_ownership_conflicts(st, tid, of)
        if conflicts:
            raise SystemExit(f"File ownership conflict: {json.dumps(conflicts)}")
        t["owned_files"] = sorted(set(t["owned_files"] + of))
    if args.tests:
        t["tests"].append(redact_secrets(args.tests)[0])
    if notes_c:
        t["progress_log"] = (t["progress_log"] + [{"at": now_iso(), "agent": t["owner"], "note": notes_c}])[-25:]
    if args.tier and args.tier != t["model_tier"]:
        t["routing_history"].append({"at": now_iso(), "from_tier": t["model_tier"], "to_tier": args.tier, "action": "update", "task": nc[:100], "reasons": ["explicit update"]})
        t["model_tier"], t["model_alias"] = args.tier, TIER_TO_ALIAS[args.tier]
        if args.tier == "critical":
            t["human_approval_required"] = True
        st["telemetry"]["model_switches"] += 1
    if args.failure:
        t["failures_count"] = int(t.get("failures_count", 0)) + 1
    if args.reset_failures:
        t["failures_count"] = 0
    t["updated_at"] = now_iso()
    save_state(sd, st)
    print(json.dumps({"task_id": tid, "command": "update", "failures_count": t["failures_count"], "secrets_redacted": r1 or r2, "state_dir": str(sd)}, indent=2))
    return 0


def _op_record_inspection(repo: Path, sd: Path, st: Dict[str, Any], tid: str, t: Dict[str, Any], args: Any) -> int:
    rel = normalize_rel_path(args.path)
    sha = _file_sha12(repo, rel)
    if sha is None:
        raise SystemExit(f"Cannot inspect missing, symlinked, sensitive, or oversized path: {rel}")
    fc, red = redact_secrets(args.finding)
    ln_clean = sanitize_inline(args.lines)
    now = now_iso()
    prev = t["files_inspected"].get(rel)
    if prev and prev.get("sha") == sha:
        entries = list(prev.get("entries") or [{"lines": prev.get("lines", ""), "finding": prev.get("finding", ""), "inspected_at": prev.get("inspected_at", now), "agent": prev.get("agent", t["owner"])}])
        entries = [e for e in entries if e.get("lines") != ln_clean or not ln_clean]
        entries.append({"lines": ln_clean, "finding": fc, "inspected_at": now, "agent": t["owner"]})
        entries = entries[-8:]
        comb_lines = ", ".join(e["lines"] for e in entries if e.get("lines"))
        comb_finding = " | ".join(f"(L{e['lines']}) {e['finding']}" if e.get("lines") else e["finding"] for e in entries)
        t["files_inspected"][rel] = {"lines": comb_lines, "finding": comb_finding, "sha": sha, "inspected_at": now, "agent": t["owner"], "entries": entries}
    else:
        t["files_inspected"][rel] = {
            "lines": ln_clean, "finding": fc, "sha": sha, "inspected_at": now, "agent": t["owner"],
            "entries": [{"lines": ln_clean, "finding": fc, "inspected_at": now, "agent": t["owner"]}],
        }
    t["updated_at"] = now
    save_state(sd, st)
    print(json.dumps({"task_id": tid, "inspected": rel, "sha": sha, "entries_count": len(t["files_inspected"][rel]["entries"]), "secrets_redacted": red}, indent=2))
    return 0


def _op_record_attempt(sd: Path, st: Dict[str, Any], tid: str, t: Dict[str, Any], args: Any) -> int:
    ac, r1 = redact_secrets(args.approach)
    rc, r2 = redact_secrets(args.reason)
    t["attempted_approaches"].append({"approach": ac, "outcome": args.outcome, "reason": rc, "agent": t["owner"], "at": now_iso()})
    if args.outcome == "failed":
        t["failures_count"] = int(t.get("failures_count", 0)) + 1
    t["updated_at"] = now_iso()
    save_state(sd, st)
    print(json.dumps({"task_id": tid, "outcome": args.outcome, "failures_count": t["failures_count"], "secrets_redacted": r1 or r2}, indent=2))
    return 0


def _op_record_check(repo: Path, sd: Path, st: Dict[str, Any], tid: str, t: Dict[str, Any], args: Any) -> int:
    cc, r1 = redact_secrets(args.check_cmd)
    sc, r2 = redact_secrets(args.summary)
    chk = {"cmd": cc, "exit_code": args.exit_code, "summary": sc, "git_head": _git_snapshot(repo).get("head", "nogit"), "at": now_iso(), "agent": t["owner"]}
    t["verified_checks"].append(chk)
    t["tests"].append(f"{cc} (exit {args.exit_code})")
    t["failures_count"] = 0 if args.exit_code == 0 else int(t.get("failures_count", 0)) + 1
    t["updated_at"] = now_iso()
    save_state(sd, st)
    print(json.dumps({"task_id": tid, "check": chk, "secrets_redacted": r1 or r2}, indent=2))
    return 0


def _op_complete(sd: Path, st: Dict[str, Any], tid: str, t: Dict[str, Any], args: Any) -> int:
    rc, red = redact_secrets(args.result)
    t["status"], t["result"], t["completed_at"] = "completed", rc, now_iso()
    t["updated_at"] = t["completed_at"]
    if st["active_task"] == tid:
        _promote_next_active(st)
    ho_json = sd / "handoff.json"
    if ho_json.is_file() and not ho_json.is_symlink():
        try:
            hj = json.loads(ho_json.read_text(encoding="utf-8"))
            if hj.get("task_id") == tid:
                atomic_write_text(sd / "HANDOFF.md", f"# Agent Handoff\n\nNo active handoff (task `{tid}` completed at {t['completed_at']}).\n")
        except Exception:
            pass
    save_state(sd, st)
    print(json.dumps({"task_id": tid, "command": "complete", "secrets_redacted": red, "state_dir": str(sd)}, indent=2))
    return 0


def _op_handoff(repo: Path, sd: Path, st: Dict[str, Any], tid: str, t: Dict[str, Any], args: Any) -> int:
    sc, r1 = redact_secrets(args.summary)
    nc, r2 = redact_secrets(args.next)
    wc, r3 = redact_secrets(args.warnings)
    tc, r4 = redact_secrets(args.tests)
    now = now_iso()
    touched = sorted(set(t["files_touched"] + ([] if args.files == "Not recorded" else _parse_rel_paths(args.files))))
    t["files_touched"] = t["files"] = touched
    t["status"], t["next"], t["handoff_count"], t["updated_at"] = "handed_off", nc, int(t.get("handoff_count", 0)) + 1, now
    if t.get("owner_history"):
        t["owner_history"][-1]["ended_at"] = now
    rel_decs = _relevant_decisions(st, touched)
    open_b = [b for b in st["blockers"] if b["status"] == "open" and b.get("task_id") in (None, tid)]
    failed = [a for a in t["attempted_approaches"] if a["outcome"] in ("failed", "rejected")]
    handoff_data = {
        "schema_version": SCHEMA_VERSION, "task_id": tid, "handoff_number": t["handoff_count"],
        "recipient": sanitize_inline(args.recipient), "previous_owner": t["owner"],
        "model_tier": t["model_tier"], "model_alias": t["model_alias"], "failures_count": t["failures_count"],
        "prepared_at": now, "objective": t["objective"], "criteria": t["criteria"],
        "summary": sc, "next": nc, "warnings": wc,
        "entry_points": [sanitize_inline(x) for x in args.entry_points.split(",") if x.strip()],
        "files_touched": touched, "owned_files": t["owned_files"], "files_inspected": t["files_inspected"],
        "failed_approaches": failed, "verified_checks": t["verified_checks"][-5:],
        "relevant_decisions": [{"id": d["id"], "title": d["title"], "rationale": d["rationale"]} for d in rel_decs],
        "open_blockers": open_b, "git_snapshot": _git_snapshot(repo),
        "index_snapshot": _index_summary_for_files(repo, touched), "cache_snapshot": _cache_summary(repo, sd),
    }
    tests_disp = tc if args.tests != "Not recorded" else ("; ".join(t["tests"][-5:]) or "Not recorded")
    handoff_md = render_handoff_markdown(t, handoff_data, rel_decs, open_b, tests_disp)
    arch_dir = sd / "handoffs"
    arch_dir.mkdir(exist_ok=True)
    arch_md, arch_json = (arch_dir / f"{tid}-{t['handoff_count']}.md").resolve(), (arch_dir / f"{tid}.json").resolve()
    if not is_within(arch_md, arch_dir) or not is_within(arch_json, arch_dir):
        raise SystemExit("Handoff archive path escaped handoffs directory.")
    atomic_write_text(sd / "HANDOFF.md", handoff_md)
    atomic_write_json(sd / "handoff.json", handoff_data)
    atomic_write_text(arch_md, handoff_md)
    atomic_write_json(arch_json, handoff_data)
    if st["active_task"] == tid:
        _promote_next_active(st)
    save_state(sd, st)
    print(json.dumps({"task_id": tid, "command": "handoff", "handoff_number": t["handoff_count"], "handoff_tokens_est": estimate_tokens(handoff_md), "secrets_redacted": r1 or r2 or r3 or r4, "state_dir": str(sd)}, indent=2))
    return 0
