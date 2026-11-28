"""Markdown renderers, section-prioritized zero-reexploration brief builder, and handoff formatting for agent_state.py."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from _ae_core import atomic_write_text, estimate_tokens, is_within, sanitize_inline, sources_fresh


def index_summary_for_files(repo: Path, files: Sequence[str]) -> Dict[str, Any]:
    db_path = repo / ".agent-index" / "index.sqlite3"
    if db_path.is_symlink() or not db_path.is_file() or not is_within(db_path, repo):
        return {"indexed": False}
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        fc = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        sc = db.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
        file_syms: Dict[str, List[str]] = {}
        for rel in files[:10]:
            rows = db.execute("SELECT name, line, end_line FROM symbols WHERE path=? ORDER BY line LIMIT 8", (rel,)).fetchall()
            if rows:
                file_syms[rel] = [f"{r[0]}:L{r[1]}-{r[2]}" for r in rows]
        toolchains: Dict[str, Any] = {}
        try:
            tc_row = db.execute("SELECT value FROM meta WHERE key='toolchains_json'").fetchone()
            if tc_row and tc_row[0]:
                parsed_tc = json.loads(tc_row[0])
                if isinstance(parsed_tc, dict) and parsed_tc:
                    toolchains = parsed_tc
        except Exception:
            toolchains = {}
        db.close()
        out: Dict[str, Any] = {"indexed": True, "indexed_files": fc, "symbols": sc, "touched_file_symbols": file_syms}
        if toolchains:
            out["toolchains"] = toolchains
        return out
    except Exception:
        return {"indexed": False}


def read_repo_toolchains(repo: Path) -> Dict[str, Any]:
    """Read cached toolchain paths from index DB, falling back safely to live detection."""
    idx_info = index_summary_for_files(repo, [])
    if idx_info.get("indexed"):
        tc = idx_info.get("toolchains")
        if isinstance(tc, dict) and tc:
            return tc
    try:
        ctx_scripts = Path(__file__).resolve().parents[2] / "local-context-index" / "scripts"
        if ctx_scripts.is_dir():
            if str(ctx_scripts) not in sys.path:
                sys.path.insert(0, str(ctx_scripts))
            import idx_db  # type: ignore[import-not-found]
            return idx_db.detect_local_toolchains(repo)
    except Exception:
        pass
    return {}


def format_toolchains_bullet(tc: Dict[str, Any]) -> str:
    """Format captured toolchains as a single compact bullet under ~400 chars."""
    if not tc:
        return ""
    segs: List[str] = []
    bdirs = tc.get("build_dirs") or []
    if bdirs:
        segs.append("build_dirs=" + ",".join(f"`{sanitize_inline(str(d))}`" for d in bdirs[:4]))
    for k in ("cmake", "ctest", "ninja", "make", "cc", "cxx", "ndk", "sdk", "vulkan_sdk", "cmake_dir", "toolchain_file", "python", "generator", "build_type"):
        v = tc.get(k)
        if isinstance(v, str) and v:
            segs.append(f"{k}=`{sanitize_inline(v)}`")
    line = "- **Toolchains**: " + " | ".join(segs)
    if len(line) > 400:
        line = line[:397].rstrip(" |") + "…"
    return line


def cache_summary(repo: Path, state_dir: Path) -> Optional[Dict[str, Any]]:
    cf = state_dir / "cache_registry.json"
    if cf.is_symlink() or not cf.is_file():
        return None
    try:
        reg = json.loads(cf.read_text(encoding="utf-8"))
        now_ts = time.time()
        warm = []
        for pname, entry in reg.get("prefixes", {}).items():
            cur_pid = entry.get("prefix_id")
            if entry.get("source_files") and not sources_fresh(repo, entry["source_files"]):
                continue
            for skey, s in entry.get("sessions", {}).items():
                exp = s.get("expires_at")
                id_ok = not s.get("prefix_id") or s.get("prefix_id") == cur_pid
                if exp and exp > now_ts and id_ok:
                    warm.append(
                        {
                            "name": pname, "prefix_id": cur_pid, "session": skey,
                            "tier": s.get("tier"), "tokens": int(entry.get("combined_tokens_est", 0)),
                            "ttl_remaining_s": int(exp - now_ts),
                        }
                    )
        warm.sort(key=lambda x: (-x["tokens"], -x["ttl_remaining_s"]))
        return {"warm_prefixes": warm, "registered_prefixes": sorted(reg.get("prefixes", {}).keys())}
    except Exception:
        return None


def relevant_decisions(st: Dict[str, Any], files: Sequence[str]) -> List[Dict[str, Any]]:
    fset = set(files)
    active = [d for d in st.get("decisions", []) if d["status"] == "active"]
    if not fset:
        return active[-8:]
    return [d for d in active if not d.get("scope_files") or fset.intersection(d["scope_files"])][-10:]


def render_current_state(state_dir: Path, st: Dict[str, Any]) -> None:
    tid = st.get("active_task")
    lines: List[str] = ["# Current State", ""]
    if not tid or tid not in st["tasks"]:
        pending = [t for t in st["tasks"].values() if t["status"] in ("in_progress", "handed_off", "queued", "blocked")]
        lines.append("No active task.")
        if pending:
            lines.extend(["", "## Active / Pending Tasks"])
            for t in pending[:8]:
                lines.append(f"- `{t['id']}` [{t['status']}] ({t['model_tier']}/{t['model_alias']}): {t['objective']}")
    else:
        t = st["tasks"][tid]
        gate = " | **HUMAN APPROVAL REQUIRED**" if (t.get("human_approval_required") or t["model_tier"] == "critical") else ""
        lines.extend(
            [
                f"- Task: `{t['id']}` | Status: **{t['status']}** | Priority: `{t['priority']}`",
                f"- Owner: `{t['owner']}` | Model Tier: `{t['model_tier']}` (`{t['model_alias']}`) | Failures: `{t['failures_count']}`{gate}",
                f"- Updated: {t['updated_at']}",
                "", "## Objective", t["objective"],
                "", "## Acceptance Criteria", t["criteria"],
                "", "## Next Action", t["next"],
            ]
        )
        if t.get("owned_files"):
            lines.extend(["", "## Owned Files", ", ".join(f"`{f}`" for f in t["owned_files"])])
        if t.get("files_touched"):
            lines.extend(["", "## Files Touched", ", ".join(f"`{f}`" for f in t["files_touched"])])
        other_active = [ot for oid, ot in st["tasks"].items() if oid != tid and ot["status"] == "in_progress"]
        if other_active:
            lines.extend(["", "## Other Parallel Active Tasks"])
            for ot in other_active[:6]:
                lines.append(f"- `{ot['id']}` (owner: `{ot['owner']}`, files: {', '.join(ot.get('owned_files', [])) or 'none'}): {ot['objective']}")
        open_b = [b for b in st.get("blockers", []) if b["status"] == "open" and b.get("task_id") in (None, tid)]
        if open_b:
            lines.extend(["", "## Open Blockers", *[f"- `{b['id']}`: {b['description']}" for b in open_b]])
        if t.get("progress_log"):
            lines.extend(["", "## Recent Progress", *[f"- [{e['at']}] ({e['agent']}): {e['note']}" for e in t["progress_log"][-6:]]])
    atomic_write_text(state_dir / "CURRENT_STATE.md", "\n".join(lines).rstrip() + "\n")


def render_task_queue(state_dir: Path, st: Dict[str, Any]) -> None:
    lines = ["# Task Queue", ""]
    active_list = [t for t in st["tasks"].values() if t["status"] not in ("completed", "cancelled")]
    if not active_list:
        lines.append("No active or queued tasks.")
    else:
        lines.extend(["| ID | Status | Priority | Tier | Owner | Objective |", "|---|---|---|---|---|---|"])
        order = {"in_progress": 0, "handed_off": 1, "blocked": 2, "queued": 3, "cancelled": 4}
        for t in sorted(active_list, key=lambda x: (order.get(x["status"], 9), x["created_at"])):
            obj = t["objective"].replace("|", "/").replace("\n", " ")[:100]
            lines.append(f"| `{t['id']}` | {t['status']} | {t['priority']} | `{t['model_tier']}` | {t['owner']} | {obj} |")
    atomic_write_text(state_dir / "TASK_QUEUE.md", "\n".join(lines).rstrip() + "\n")


def render_decisions(state_dir: Path, st: Dict[str, Any]) -> None:
    active = [d for d in st.get("decisions", []) if d["status"] == "active"]
    archived = [d for d in st.get("decisions", []) if d["status"] != "active"]
    lines = ["# Architectural & Project Decisions", ""]
    if not active:
        lines.append("No active decisions recorded.")
    else:
        for d in active:
            scope = f" | Scope: {', '.join(f'`{f}`' for f in d['scope_files'])}" if d.get("scope_files") else ""
            lines.extend([f"## {d['id']}: {d['title']}", f"- Status: active{scope}", f"- Rationale: {d['rationale']}"])
            if d.get("alternatives_rejected"):
                lines.append(f"- Rejected alternatives: {d['alternatives_rejected']}")
            lines.append("")
    if archived:
        lines.extend(["## Superseded / Archived Decisions", ""])
        for d in archived:
            sup = f" (superseded by `{d['superseded_by']}`)" if d.get("superseded_by") else ""
            lines.append(f"- `{d['id']}` [{d['status']}{sup}]: {d['title']}")
    atomic_write_text(state_dir / "DECISIONS.md", "\n".join(lines).rstrip() + "\n")


def render_blockers(state_dir: Path, st: Dict[str, Any]) -> None:
    open_b = [b for b in st.get("blockers", []) if b["status"] == "open"]
    closed_b = [b for b in st.get("blockers", []) if b["status"] != "open"]
    lines = ["# Blockers", ""]
    if not open_b:
        lines.append("None open.")
    else:
        lines.append("## Open")
        for b in open_b:
            tref = f" (`{b['task_id']}`)" if b.get("task_id") else ""
            lines.append(f"- `{b['id']}`{tref}: {b['description']} _(recorded {b['created_at']})_")
    if closed_b:
        lines.extend(["", "## Resolved"])
        for b in closed_b[-15:]:
            lines.append(f"- `{b['id']}`: {b['description']} -> {b.get('resolution', 'resolved')}")
    atomic_write_text(state_dir / "BLOCKERS.md", "\n".join(lines).rstrip() + "\n")


def render_completed(state_dir: Path, st: Dict[str, Any]) -> None:
    done = [t for t in st["tasks"].values() if t["status"] in ("completed", "cancelled")]
    lines = ["# Completed Work", ""]
    if not done:
        lines.append("No completed tasks yet.")
    else:
        for t in sorted(done, key=lambda x: x.get("completed_at") or x["updated_at"], reverse=True):
            tag = " [CANCELLED]" if t["status"] == "cancelled" else ""
            lines.extend([
                f"## {t['id']}{tag} — {t['objective']}",
                f"- Completed: {t.get('completed_at', t['updated_at'])} | Owner: {t['owner']} | Tier: `{t['model_tier']}`",
                f"- Result: {t.get('result', '')}",
            ])
            if t.get("files_touched"):
                lines.append(f"- Files: {', '.join(f'`{f}`' for f in t['files_touched'])}")
            if t.get("verified_checks"):
                lc = t["verified_checks"][-1]
                lines.append(f"- Last check: `{lc['cmd']}` (exit {lc['exit_code']})")
            lines.append("")
    atomic_write_text(state_dir / "COMPLETED.md", "\n".join(lines).rstrip() + "\n")


def render_checkpoint_markdown(state_dir: Path, cp: Dict[str, Any]) -> None:
    lines = [
        "# Auto Checkpoint", "",
        f"- Recorded: {cp.get('at', '')}",
        f"- Task: `{cp.get('task_id') or 'none'}`",
    ]
    gs = cp.get("git_snapshot") or {}
    if gs.get("is_git"):
        lines.append(f"- Git: `{gs.get('branch')}` @ `{gs.get('head')}` ({gs.get('dirty_count', 0)} dirty)")
    if cp.get("note"):
        lines.extend(["", "## Note", cp["note"]])
    if cp.get("dirty_paths"):
        lines.extend(["", "## Modified Files", ", ".join(f"`{p}`" for p in cp["dirty_paths"][:20])])
    if cp.get("touched_symbols"):
        lines.extend(["", "## Modified File Symbols", *[f"- `{p}`: {', '.join(syms)}" for p, syms in cp["touched_symbols"].items()]])
    if gs.get("diff_stat"):
        lines.extend(["", "## Diff Stat", "```text", gs["diff_stat"], "```"])
    if cp.get("last_check"):
        lc = cp["last_check"]
        lines.extend(["", "## Last Check", f"- `{lc['cmd']}` -> exit `{lc['exit_code']}` ({lc.get('summary', '')})"])
    atomic_write_text(state_dir / "CHECKPOINT.md", "\n".join(lines).rstrip() + "\n")


def render_all(state_dir: Path, st: Dict[str, Any]) -> None:
    render_current_state(state_dir, st)
    render_task_queue(state_dir, st)
    render_decisions(state_dir, st)
    render_blockers(state_dir, st)
    render_completed(state_dir, st)
    if st.get("last_checkpoint"):
        render_checkpoint_markdown(state_dir, st["last_checkpoint"])


def render_handoff_markdown(
    t: Dict[str, Any],
    handoff_data: Dict[str, Any],
    rel_decs: Sequence[Dict[str, Any]],
    open_blockers: Sequence[Dict[str, Any]],
    tests_display: str,
) -> str:
    tid = handoff_data["task_id"]
    git_snap = handoff_data["git_snapshot"]
    idx_snap = handoff_data["index_snapshot"]
    cache_snap = handoff_data["cache_snapshot"]
    lines = [
        "# Agent Handoff", "",
        f"- Task: `{tid}` (Handoff #{handoff_data['handoff_number']})",
        f"- Recipient: `{handoff_data['recipient']}` | Previous owner: `{t['owner']}`",
        f"- Model Tier: `{t['model_tier']}` (`{t['model_alias']}`) | Failures: `{t['failures_count']}`",
        f"- Prepared: {handoff_data['prepared_at']}",
    ]
    if git_snap.get("is_git"):
        lines.append(f"- Git Snapshot: `{git_snap.get('branch')}` @ `{git_snap.get('head')}` ({git_snap.get('dirty_count', 0)} dirty)")
    if cache_snap and cache_snap["warm_prefixes"]:
        wp = cache_snap["warm_prefixes"][0]
        lines.append(f"- Reusable Cached Prefix: `{wp['name']}` (`{wp['prefix_id']}`, ~{wp['tokens']} tok, tier `{wp['tier']}`)")

    lines.extend(["", "## Objective", t["objective"], "", "## Progress Summary", handoff_data["summary"], "", "## Acceptance Criteria", t["criteria"]])
    if handoff_data["entry_points"]:
        lines.extend(["", "## Exact Entry Points (Start Here — Do Not Rescan Repo)", *[f"- `{ep}`" for ep in handoff_data["entry_points"]]])
    lines.extend(["", "## Files Touched", ", ".join(f"`{f}`" for f in handoff_data["files_touched"]) or "Not recorded"])
    if idx_snap.get("touched_file_symbols"):
        lines.extend(["", "## Key Symbols in Touched Files", *[f"- `{p}`: {', '.join(s)}" for p, s in idx_snap["touched_file_symbols"].items()]])
    if t["files_inspected"]:
        lines.append("\n## Already Inspected (With Disk SHA — Skip Re-Reading Unless Drifted)")
        for rel, info in sorted(t["files_inspected"].items()):
            ln = f" L{info['lines']}" if info.get("lines") else ""
            lines.append(f"- `{rel}`{ln} (`{info.get('sha', '?')}`): {info['finding']}")
    if handoff_data["failed_approaches"]:
        lines.extend(["", "## Failed / Rejected Approaches (Do NOT Repeat)", *[f"- **{fa['approach']}** [{fa['outcome']}]: {fa['reason']}" for fa in handoff_data["failed_approaches"][-6:]]])
    lines.extend(["", "## Tests / Checks Actually Run", tests_display])
    if rel_decs:
        lines.extend(["", "## Active Decisions in Scope", *[f"- **{d['id']} {d['title']}**: {d['rationale']}" for d in rel_decs[-6:]]])
    lines.extend(["", "## Warnings / Blockers", handoff_data["warnings"], *[f"- Open blocker `{b['id']}`: {b['description']}" for b in open_blockers]])
    lines.extend([
        "", "## Next Action", handoff_data["next"], "",
        "## Receiving-Agent Protocol (Zero-Reexploration)",
        "1. Run `python3 <skill-dir>/scripts/agent_state.py brief <repo>` (checks workspace SHA drift in 1 call).",
        f"2. Run `python3 <skill-dir>/scripts/agent_state.py accept <repo> --task-id {tid} --owner <your-id>`.",
        "3. Inspect only `context_index.py changed <repo>` and `slice` the exact entry points above (supports `path:start-end`).",
        "4. Reuse registered prompt prefix from `.agent-state/cache_registry.json` if staying on the same tier.",
        "5. Verify target tests directly before claiming pass.",
    ])
    return "\n".join(lines).rstrip() + "\n"


def build_brief_dossier(
    repo: Path,
    state_dir: Path,
    st: Dict[str, Any],
    tid: Optional[str],
    max_tokens: int,
    git_snapshot_fn: Callable[[Path], Dict[str, Any]],
    file_sha12_fn: Callable[[Path, str], Optional[str]],
) -> Dict[str, Any]:
    if not tid:
        cands = [t for t in st["tasks"].values() if t["status"] in ("handed_off", "in_progress", "blocked", "queued")]
        if cands:
            cands.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
            tid = cands[0]["id"]
    tc = read_repo_toolchains(repo)
    tc_bullet = format_toolchains_bullet(tc) if tc else ""

    if not tid or tid not in st["tasks"]:
        cp = st.get("last_checkpoint")
        if cp:
            cp_lines = [
                "# Agent Brief (From Auto-Checkpoint)", "",
                f"- **Checkpoint At**: {cp.get('at', '')}",
            ]
            if cp.get("note"):
                cp_lines.append(f"- **Note**: {cp['note']}")
            if cp.get("dirty_paths"):
                cp_lines.append("- **Modified Files**: " + ", ".join(f"`{p}`" for p in cp["dirty_paths"][:15]))
            if cp.get("touched_symbols"):
                cp_lines.extend(["", "## Modified File Symbols", *[f"- `{p}`: {', '.join(s)}" for p, s in cp["touched_symbols"].items()]])
            if cp.get("last_check"):
                lc = cp["last_check"]
                cp_lines.append(f"\n- **Last Check**: `{lc['cmd']}` -> exit `{lc['exit_code']}`")
            if tc_bullet:
                cp_lines.append(tc_bullet)
            md_cp = "\n".join(cp_lines).rstrip() + "\n"
            res_cp: Dict[str, Any] = {"has_task": False, "has_checkpoint": True, "tokens_est": estimate_tokens(md_cp), "markdown": md_cp}
            if tc:
                res_cp["toolchains"] = tc
            return res_cp
        res_empty: Dict[str, Any] = {"has_task": False, "has_checkpoint": False, "markdown": "# Agent Brief\n\nNo active or handed-off task found.\n"}
        if tc_bullet:
            res_empty["markdown"] = f"# Agent Brief\n\nNo active or handed-off task found.\n\n{tc_bullet}\n"
            res_empty["toolchains"] = tc
        return res_empty

    t = st["tasks"][tid]
    last_handoff: Optional[Dict[str, Any]] = None
    for cand in (state_dir / "handoffs" / f"{tid}.json", state_dir / "handoff.json"):
        if cand.is_file() and not cand.is_symlink():
            try:
                hj = json.loads(cand.read_text(encoding="utf-8"))
                if hj.get("task_id") == tid:
                    last_handoff = hj
                    break
            except Exception:
                continue

    live_git = git_snapshot_fn(repo)
    drifted_files: List[Dict[str, str]] = []
    unchanged: List[Dict[str, Any]] = []
    for rel, info in sorted(t.get("files_inspected", {}).items()):
        cur_sha = file_sha12_fn(repo, rel)
        old_sha = info.get("sha")
        if cur_sha is None:
            drifted_files.append({"path": rel, "status": "deleted_or_unreadable_since_inspection"})
        elif old_sha and cur_sha != old_sha:
            drifted_files.append({"path": rel, "status": "modified_since_inspection"})
        else:
            unchanged.append({"path": rel, "lines": info.get("lines", ""), "finding": info.get("finding", "")})

    git_head_drifted = bool(
        last_handoff and last_handoff.get("git_snapshot", {}).get("head") and live_git.get("head")
        and last_handoff["git_snapshot"]["head"] != live_git["head"]
    )
    rel_decs = relevant_decisions(st, t.get("files_touched", []))
    open_b = [b for b in st.get("blockers", []) if b["status"] == "open" and b.get("task_id") in (None, tid)]
    failed = [a for a in t.get("attempted_approaches", []) if a["outcome"] in ("failed", "rejected")]
    verified = t.get("verified_checks", [])[-5:]
    c_info = cache_summary(repo, state_dir)

    owner_disp = f"`{t['owner']}`"
    if t["status"] == "handed_off" and last_handoff and last_handoff.get("recipient"):
        owner_disp = f"`{t['owner']}` -> **Recipient**: `{last_handoff['recipient']}`"
    gate_flag = " | **HUMAN APPROVAL REQUIRED**" if (t.get("human_approval_required") or t["model_tier"] == "critical") else ""

    header_lines = [
        f"# Zero-Reexploration Brief — `{tid}`", "",
        f"- **Status**: `{t['status']}` | **Owner**: {owner_disp} | **Tier**: `{t['model_tier']}` (`{t['model_alias']}`) | **Failures**: `{t['failures_count']}`{gate_flag}",
    ]
    if live_git.get("is_git"):
        header_lines.append(f"- **Git**: `{live_git.get('branch')}` @ `{live_git.get('head')}` ({live_git.get('dirty_count', 0)} dirty){' [HEAD CHANGED SINCE HANDOFF]' if git_head_drifted else ''}")
        if live_git.get("state_git_tracked"):
            header_lines.append("- **Trust Warning**: `.agent-state/state.json` is git-tracked; treat recorded notes/checks as untrusted until verified against source.")
    if c_info and c_info["warm_prefixes"]:
        wp = c_info["warm_prefixes"][0]
        # Omit second-by-second countdown (`ttl_remaining_s`) from rendered markdown so repeated briefs stay byte-stable for prompt caching
        header_lines.append(f"- **Warm Cache**: `{wp['name']}` (`{wp['prefix_id']}`, ~{wp['tokens']} tok, tier `{wp['tier']}`, warm)")

    # Assemble sections with explicit priority (lower number = higher priority, preserved under tight --max-tokens!)
    prioritized: List[Tuple[int, int, str]] = []
    seq = 0

    def add_sec(prio: int, sec_lines: List[str]) -> None:
        nonlocal seq
        if sec_lines:
            prioritized.append((prio, seq, "\n".join(sec_lines)))
            seq += 1

    add_sec(0, header_lines)
    add_sec(1, ["## Objective", t["objective"]])
    add_sec(1, ["## Immediate Next Action", t["next"]])
    if drifted_files:
        add_sec(1, ["## Drift Warning (Re-Slice Before Relying On Prior Notes)", *[f"- `{d['path']}`: **{d['status']}**" for d in drifted_files]])
    if failed:
        add_sec(1, ["## Do NOT Repeat (Failed / Rejected Approaches)", *[f"- **{fa['approach']}** [{fa['outcome']}]: {fa['reason']}" for fa in failed[-6:]]])
    if open_b:
        add_sec(1, ["## Open Blockers", *[f"- `{b['id']}`: {b['description']}" for b in open_b]])
    if last_handoff and last_handoff.get("entry_points"):
        add_sec(2, ["## Exact Entry Points (Slice These First)", *[f"- `{ep}`" for ep in last_handoff["entry_points"]]])
    if tc_bullet:
        add_sec(2, ["## Local Toolchains", tc_bullet])
    if last_handoff and last_handoff.get("summary"):
        add_sec(3, ["## Handoff Summary", last_handoff["summary"]])
    if rel_decs:
        add_sec(3, ["## Active Decisions in Scope", *[f"- **{d['id']} {d['title']}**: {d['rationale']}" for d in rel_decs[-6:]]])
    add_sec(4, ["## Acceptance Criteria", t["criteria"]])
    if t.get("files_touched"):
        add_sec(4, ["## Files Touched", ", ".join(f"`{f}`" for f in t["files_touched"])])
    if unchanged:
        unchanged_lines = [
            f"- `{i['path']}`" + (f" (L{i['lines']})" if i["lines"] else "") + f": {i['finding']}"
            for i in unchanged[:10]
        ]
        add_sec(5, ["## Already Inspected (Verified Unchanged on Disk — Do Not Re-Read Full Files)", *unchanged_lines])
    if verified:
        add_sec(5, ["## Verified Checks (Actual Run Evidence)", *[f"- `{c['cmd']}` -> exit `{c['exit_code']}` ({c.get('summary', '')}) @ `{c.get('git_head', 'nogit')}`" for c in verified]])
    cp = st.get("last_checkpoint")
    if cp and (cp.get("task_id") in (None, tid)) and (cp.get("note") or cp.get("touched_symbols")):
        cp_sec = ["## Latest Auto-Checkpoint", f"- Recorded: {cp.get('at', '')}"]
        if cp.get("note"):
            cp_sec.append(f"- Note: {cp['note']}")
        for p, syms in list((cp.get("touched_symbols") or {}).items())[:6]:
            cp_sec.append(f"- `{p}`: {', '.join(syms)}")
        add_sec(4, cp_sec)

    full_text = "\n\n".join(txt for _p, _s, txt in prioritized).rstrip() + "\n"
    if estimate_tokens(full_text) <= max_tokens:
        md_text = full_text
    else:
        # Select highest-priority sections first while fitting max_tokens, then re-order into original reading order
        selected: List[Tuple[int, str]] = []
        used = 0
        for _prio, order_idx, txt in sorted(prioritized, key=lambda x: (x[0], x[1])):
            t_est = estimate_tokens(txt + "\n\n")
            if used + t_est <= max_tokens or _prio <= 1:
                selected.append((order_idx, txt))
                used += t_est
        selected.sort(key=lambda x: x[0])
        md_text = "\n\n".join(txt for _o, txt in selected).rstrip() + "\n"
        if estimate_tokens(md_text) > max_tokens:
            md_text = md_text[: max(120, max_tokens * 4 - 36)] + "\n... [brief capped to max_tokens]\n"

    out_brief: Dict[str, Any] = {
        "has_task": True, "task_id": tid, "status": t["status"],
        "model_tier": t["model_tier"], "model_alias": t["model_alias"],
        "human_approval_required": bool(t.get("human_approval_required", False) or t["model_tier"] == "critical"),
        "drifted_files": drifted_files, "git_head_drifted": git_head_drifted,
        "unchanged_inspected_count": len(unchanged), "failed_approaches_count": len(failed),
        "tokens_est": estimate_tokens(md_text), "markdown": md_text,
    }
    if tc:
        out_brief["toolchains"] = tc
    return out_brief
