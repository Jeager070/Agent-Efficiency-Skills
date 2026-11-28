"""Persistent state schema v2, atomic locked storage, git snapshot, SHA drift & ownership checks."""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import stat
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from _ae_core import (
    atomic_write_json,
    atomic_write_text,
    ensure_git_info_exclude,
    estimate_tokens,
    git_cmd,
    is_secret_path,
    is_within,
    sanitize_inline,
)
from state_render import (
    build_brief_dossier,
    cache_summary as _cache_summary,
    format_toolchains_bullet as _format_toolchains_bullet,
    index_summary_for_files as _index_summary_for_files,
    read_repo_toolchains as _read_repo_toolchains,
    render_all,
)

SCHEMA_VERSION = 2
MAX_HASH_FILE_BYTES = 2_000_000
VALID_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TIER_TO_ALIAS = {"low": "fast", "medium": "balanced", "high": "reasoning", "critical": "reasoning"}


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def normalize_rel_path(raw: str) -> str:
    norm = raw.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if norm.startswith("/"):
        raise SystemExit(f"Expected repo-relative path, got absolute path: {raw!r}")
    norm = posixpath.normpath(norm)
    if norm in ("", ".") or norm == ".." or norm.startswith("../"):
        raise SystemExit(f"Invalid repo-relative path: {raw!r}")
    if is_secret_path(norm):
        raise SystemExit(f"Refusing to record sensitive/secret file path in state: {norm}")
    return norm


def _parse_rel_paths(csv_text: str) -> List[str]:
    return sorted({normalize_rel_path(x.strip()) for x in csv_text.split(",") if x.strip()})


def _validate_task_id(tid: str) -> str:
    if not VALID_TASK_ID_RE.fullmatch(tid):
        raise SystemExit(f"Invalid task ID {tid!r}: must match ^[A-Za-z0-9_-]{{1,64}}$.")
    return tid


def _safe_state_dir(repo: Path) -> Path:
    repo_r = repo.resolve()
    sd = repo_r / ".agent-state"
    if sd.is_symlink() or (sd.exists() and not is_within(sd, repo_r)):
        raise SystemExit("Refusing to use symlinked or out-of-repo .agent-state directory.")
    return sd


def _read_state_json(sf: Path) -> Dict[str, Any]:
    try:
        data = json.loads(sf.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise SystemExit(f"Corrupted state file (expected JSON object): {sf}")
        return data
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Corrupted .agent-state/state.json ({exc}); inspect or restore before continuing.")


def _empty_telemetry() -> Dict[str, Any]:
    return {
        "calls": 0, "input_tokens": 0, "cached_input_tokens": 0, "cache_write_tokens": 0,
        "output_tokens": 0, "estimated_cost_usd": 0.0,
        "estimated_savings_vs_uncached_reasoning_usd": 0.0, "model_switches": 0, "by_tier": {},
    }


def _empty_state(repo: Path) -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "project": {"name": repo.name, "root": str(repo)},
        "active_task": None, "tasks": {}, "decisions": [], "blockers": [],
        "telemetry": _empty_telemetry(), "updated_at": now_iso(),
    }


def _migrate_state(st: Dict[str, Any], repo: Path) -> Dict[str, Any]:
    st.setdefault("project", {"name": repo.name, "root": str(repo)})
    st.setdefault("active_task", None)
    st.setdefault("tasks", {})
    st.setdefault("decisions", [])
    st.setdefault("blockers", [])
    telem = st.setdefault("telemetry", {})
    if not isinstance(telem, dict):
        telem = {}
        st["telemetry"] = telem
    for k, dv in _empty_telemetry().items():
        telem.setdefault(k, dict(dv) if isinstance(dv, dict) else dv)

    clean_tasks: Dict[str, Any] = {}
    for tid, t in st["tasks"].items():
        if not VALID_TASK_ID_RE.fullmatch(str(tid)):
            continue
        t.setdefault("id", tid)
        t.setdefault("priority", "normal")
        t.setdefault("model_tier", "medium")
        t.setdefault("model_alias", TIER_TO_ALIAS.get(t["model_tier"], "balanced"))
        t.setdefault("human_approval_required", t["model_tier"] == "critical")
        t.setdefault("owned_files", [])
        if "files_touched" not in t:
            t["files_touched"] = list(t.get("files", []))
        t.setdefault("files", t["files_touched"])
        for k, dv in (
            ("files_inspected", {}), ("verified_checks", []), ("attempted_approaches", []),
            ("progress_log", []), ("routing_history", []), ("tests", []),
        ):
            t.setdefault(k, dict(dv) if isinstance(dv, dict) else list(dv))
        t.setdefault("owner_history", [{"agent": t.get("owner", "agent"), "model_alias": t["model_alias"], "started_at": t.get("created_at", now_iso())}])
        t.setdefault("failures_count", 0)
        t.setdefault("handoff_count", 0)
        t.setdefault("created_at", now_iso())
        t.setdefault("updated_at", now_iso())
        clean_tasks[tid] = t
    st["tasks"] = clean_tasks
    if st.get("active_task") and st["active_task"] not in clean_tasks:
        st["active_task"] = None
    st["schema_version"] = SCHEMA_VERSION
    return st


def _is_internal_artifact_status(status_line: str) -> bool:
    if len(status_line) < 4:
        return False
    raw_p = status_line[3:].strip().split(" -> ", 1)[-1].strip('"').replace("\\", "/")
    while raw_p.startswith("./"):
        raw_p = raw_p[2:]
    raw_p = raw_p.rstrip("/")
    return raw_p in (".agent-index", ".agent-state") or raw_p.startswith((".agent-index/", ".agent-state/"))


def _git_snapshot(repo: Path) -> Dict[str, Any]:
    snap: Dict[str, Any] = {"is_git": False}
    try:
        r_br = git_cmd(repo, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=3)
        if r_br.returncode != 0:
            return snap
        snap["is_git"] = True
        snap["branch"] = sanitize_inline(r_br.stdout)
        r_hd = git_cmd(repo, ["rev-parse", "--short", "HEAD"], timeout=3)
        if r_hd.returncode == 0:
            snap["head"] = sanitize_inline(r_hd.stdout)
        r_st = git_cmd(repo, ["status", "--porcelain"], timeout=3)
        if r_st.returncode == 0:
            raw_dirty = [ln for ln in r_st.stdout.splitlines() if ln.strip() and not _is_internal_artifact_status(ln)]
            snap["dirty_count"] = len(raw_dirty)
            snap["dirty_files"] = [sanitize_inline(ln) for ln in raw_dirty[:25]]
            snap["dirty_paths"] = [
                ln[3:].strip().split(" -> ", 1)[-1].strip('"')
                for ln in raw_dirty[:40]
                if len(ln) >= 4
            ]
        r_df = git_cmd(repo, ["diff", "--no-ext-diff", "--no-textconv", "--stat"], timeout=3)
        if r_df.returncode == 0 and r_df.stdout.strip():
            snap["diff_stat"] = "\n".join(r_df.stdout.strip().splitlines()[:20])
        snap["state_git_tracked"] = git_cmd(repo, ["ls-files", "--error-unmatch", ".agent-state/state.json"], timeout=3).returncode == 0
    except Exception:
        pass
    return snap


def _file_sha12(repo: Path, rel_path: str) -> Optional[str]:
    repo_r = repo.resolve()
    try:
        norm = normalize_rel_path(rel_path)
    except SystemExit:
        return None
    raw_fp = repo_r / norm
    if raw_fp.is_symlink():
        return None
    fp = raw_fp.resolve()
    try:
        resolved_rel = fp.relative_to(repo_r).as_posix()
    except ValueError:
        return None
    if is_secret_path(resolved_rel):
        return None
    try:
        st = fp.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_HASH_FILE_BYTES:
            return None
        h = hashlib.sha256()
        with fp.open("rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()[:12]
    except OSError:
        return None


def load_state_readonly(repo: Path) -> Tuple[Path, Dict[str, Any], bool]:
    repo_r = repo.resolve()
    sd = _safe_state_dir(repo_r)
    sf = sd / "state.json"
    if sf.is_symlink():
        raise SystemExit("Refusing to follow symlinked state.json.")
    if not sf.is_file():
        return sd, _empty_state(repo_r), False
    return sd, _migrate_state(_read_state_json(sf), repo_r), True


def init_state(repo: Path, *, auto_git_exclude: bool = True) -> Tuple[Path, Dict[str, Any]]:
    repo_r = repo.resolve()
    sd = _safe_state_dir(repo_r)
    sd.mkdir(parents=True, exist_ok=True)
    if auto_git_exclude:
        ensure_git_info_exclude(repo_r, (".agent-state/",))
    sf = sd / "state.json"
    if sf.is_symlink():
        raise SystemExit("Refusing to follow symlinked state.json.")
    if sf.is_file():
        return sd, _migrate_state(_read_state_json(sf), repo_r)
    st = _empty_state(repo_r)
    atomic_write_json(sf, st)
    render_all(sd, st)
    if not (sd / "HANDOFF.md").exists():
        atomic_write_text(sd / "HANDOFF.md", "# Agent Handoff\n\nNo handoff prepared.\n")
    return sd, st


def save_state(state_dir: Path, st: Dict[str, Any]) -> None:
    st["updated_at"] = now_iso()
    atomic_write_json(state_dir / "state.json", st)
    render_all(state_dir, st)


def _promote_next_active(st: Dict[str, Any]) -> None:
    rem = [t for t in st["tasks"].values() if t["status"] == "in_progress"]
    rem.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    st["active_task"] = rem[0]["id"] if rem else None


def _paths_overlap_scope(a: str, b: str) -> bool:
    a_c = a.rstrip("/")
    b_c = b.rstrip("/")
    return a_c == b_c or a_c.startswith(b_c + "/") or b_c.startswith(a_c + "/")


def _check_ownership_conflicts(st: Dict[str, Any], task_id: str, files: Sequence[str]) -> List[Dict[str, str]]:
    want = sorted({normalize_rel_path(f) for f in files})
    conflicts: List[Dict[str, str]] = []
    if not want:
        return conflicts
    for other_id, other in st["tasks"].items():
        if other_id == task_id or other["status"] != "in_progress":
            continue
        other_norm: List[str] = []
        for of in other.get("owned_files", []):
            try:
                other_norm.append(normalize_rel_path(of))
            except SystemExit:
                other_norm.append(of)
        for wf in want:
            for of in sorted(set(other_norm)):
                if _paths_overlap_scope(wf, of):
                    conflicts.append({"file": wf, "conflicts_with": of, "conflicting_task": other_id, "owner": other["owner"]})
    return conflicts


def build_brief(repo: Path, st: Dict[str, Any], task_id: Optional[str] = None, max_tokens: int = 1200) -> Dict[str, Any]:
    tid = _validate_task_id(task_id) if task_id else st.get("active_task")
    return build_brief_dossier(repo.resolve(), _safe_state_dir(repo), st, tid, max_tokens, _git_snapshot, _file_sha12)


def _recent_git_activity(repo: Path, limit: int = 5) -> Dict[str, Any]:
    snap = _git_snapshot(repo)
    if not snap.get("is_git"):
        return {"is_git": False, "commits": [], "dirty_files": [], "dirty_count": 0}
    commits: List[str] = []
    try:
        r_log = git_cmd(repo, ["log", f"-n{max(1, limit)}", "--oneline"], timeout=3)
        if r_log.returncode == 0 and r_log.stdout.strip():
            commits = [sanitize_inline(ln) for ln in r_log.stdout.splitlines() if ln.strip()][:limit]
    except Exception:
        pass
    return {
        "is_git": True,
        "branch": snap.get("branch", ""),
        "head": snap.get("head", ""),
        "commits": commits,
        "dirty_count": int(snap.get("dirty_count", 0)),
        "dirty_files": list(snap.get("dirty_files", []))[:15],
    }


def _try_auto_index(repo: Path) -> Optional[Dict[str, Any]]:
    """Incrementally build or refresh sibling `local-context-index` if available (strictly non-fatal)."""
    skills_root = Path(__file__).resolve().parents[2]
    ctx_scripts = skills_root / "local-context-index" / "scripts"
    if not (ctx_scripts / "context_index.py").is_file():
        env_dir = os.getenv("AGENT_EFFICIENCY_SKILLS_DIR", "").strip()
        if env_dir:
            cand = Path(env_dir).expanduser() / "local-context-index" / "scripts"
            if (cand / "context_index.py").is_file():
                ctx_scripts = cand
    if not (ctx_scripts / "context_index.py").is_file():
        return None
    try:
        if str(ctx_scripts) not in sys.path:
            sys.path.insert(0, str(ctx_scripts))
        import context_index  # type: ignore[import-not-found]
        return context_index.index(repo)
    except Exception:
        return None


def _read_project_map_excerpt(repo: Path, max_tokens: int) -> str:
    mp = repo / ".agent-index" / "PROJECT_MAP.md"
    if max_tokens < 60 or not mp.is_file() or mp.is_symlink():
        return ""
    try:
        resolved = mp.resolve()
        if not is_within(resolved, repo):
            return ""
        raw = resolved.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not raw:
        return ""
    lines = raw.splitlines()
    kept: List[str] = []
    acc = 0
    truncated = False
    for ln in lines:
        lt = estimate_tokens(ln + "\n")
        if kept and acc + lt > max_tokens:
            truncated = True
            break
        kept.append(ln)
        acc += lt
    if truncated:
        kept.append("... [map truncated to budget — run `ae map` or `ae search \"<q>\"` for more]")
    return "\n".join(kept)


def build_session_start(
    repo: Path,
    max_tokens: int = 1400,
    *,
    include_map: bool = True,
    auto_index: bool = False,
) -> Dict[str, Any]:
    """Single-call compound startup dossier: brief + recent git activity + optional auto-index & PROJECT_MAP."""
    repo_r = repo.resolve()
    auto_indexed: Optional[Dict[str, Any]] = None
    if auto_index:
        auto_indexed = _try_auto_index(repo_r)

    sd, st, exists = load_state_readonly(repo_r)
    brief_budget = max(300, int(max_tokens * 0.50))
    brief = build_brief(repo_r, st, max_tokens=brief_budget)
    idx_info = _index_summary_for_files(repo_r, [])
    cache_info = _cache_summary(repo_r, sd)
    recent_git = _recent_git_activity(repo_r, limit=5)

    # Assemble single compact markdown dossier so a new window never needs `find`/`ls`/full-file scans
    parts: List[str] = []
    has_state = bool(brief.get("has_task") or brief.get("has_checkpoint") or brief.get("active_decisions_count"))
    if has_state:
        parts.append(brief["markdown"].rstrip())
    else:
        parts.append(f"# Session Resume ({repo_r.name})")
        parts.append("- State: no active task or checkpoint yet (use `ae checkpoint --note \"...\"` before switching windows).")

    if recent_git.get("is_git"):
        git_lines = [f"## Recent Workspace Activity ({recent_git.get('branch', '')} @ {recent_git.get('head', '')})"]
        if recent_git.get("dirty_files"):
            git_lines.append(f"- Uncommitted changes ({recent_git['dirty_count']}): " + ", ".join(f"`{d}`" for d in recent_git["dirty_files"][:8]))
        if recent_git.get("commits"):
            git_lines.append("- Recent commits:")
            for c in recent_git["commits"][:5]:
                git_lines.append(f"  - {c}")
        parts.append("\n".join(git_lines))

    idx_line = (
        f"- Index: ready ({idx_info.get('indexed_files', 0)} files, {idx_info.get('symbols', 0)} symbols)"
        if idx_info.get("indexed")
        else "- Index: not built yet (run `ae index` or `ae resume`)"
    )
    parts.append(idx_line)
    tc = idx_info.get("toolchains") or _read_repo_toolchains(repo_r)
    if tc and "## Local Toolchains" not in brief.get("markdown", "") and "**Toolchains**:" not in brief.get("markdown", ""):
        parts.append(_format_toolchains_bullet(tc))

    footer = '> **Skip repo re-exploration:** Use `ae search "<query>"`, `ae outline <path>`, or `ae slice path:Symbol` directly instead of `find`/`ls` or full-file reads.'
    used_so_far = estimate_tokens("\n\n".join(parts) + "\n\n" + footer)
    map_excerpt = ""
    if include_map and idx_info.get("indexed"):
        rem_for_map = max_tokens - used_so_far - 25
        if rem_for_map >= 80:
            map_excerpt = _read_project_map_excerpt(repo_r, max_tokens=rem_for_map)
            if map_excerpt:
                parts.append(map_excerpt)

    parts.append(footer)
    markdown = "\n\n".join(parts).strip() + "\n"
    return {
        "initialized": exists,
        "auto_indexed": auto_indexed is not None,
        "index": idx_info,
        "cache": cache_info,
        "recent_git": recent_git,
        "brief": brief,
        "has_map": bool(map_excerpt),
        "markdown": markdown,
        "tokens_est": estimate_tokens(markdown),
    }


def _resolve_task_id(st: Dict[str, Any], supplied: Optional[str]) -> str:
    tid = supplied or st.get("active_task")
    if not tid:
        raise SystemExit("No active task; start one or supply a valid --task-id.")
    _validate_task_id(tid)
    if tid not in st["tasks"]:
        raise SystemExit(f"Unknown task ID: {tid}")
    return tid
