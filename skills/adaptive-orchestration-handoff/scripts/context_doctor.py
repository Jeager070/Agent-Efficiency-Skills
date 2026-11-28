#!/usr/bin/env python3
"""AgentEfficiency — Context-Bloat, MCP-Schema & Cache-Buster Doctor (`ae doctor`).

Strictly read-only diagnostic that measures always-on per-turn token overhead across:
1. Instruction/rules files (CLAUDE.md, AGENTS.md, GEMINI.md, .cursorrules, .cursor/rules/*.mdc, copilot-instructions.md)
   including cache-buster detection (timestamps/UUIDs/turn counters) and hardcoded secret leak scans.
2. Installed agent skills always-loaded frontmatter descriptions.
3. Configured MCP server tool-schema token tax (flagging heavy `full` profiles).
4. Repository readiness (local index, `.git/info/exclude`, `tree-sitter` AST backend, oversized context-trap files).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _ae_core import configure_utf8_stdio, estimate_tokens, find_secret_leak_lines, sanitize_inline  # noqa: E402

# Cache-buster patterns (same core detectors as prompt_cache.py, zero cross-skill import required)
_CACHE_BUSTER_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("iso_timestamp", re.compile(r"\b20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?\b")),
    ("uuid", re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}\b")),
    ("turn_counter", re.compile(r"(?i)\b(?:turn|step|attempt|iteration)\s*[:=#]\s*\d+\b")),
    ("volatile_tmp_path", re.compile(r"(?:/tmp/|/var/folders/|C:\\Users\\[^\\]+\\AppData\\Local\\Temp\\)")),
)
# Detect dynamic/volatile state file imports inside always-loaded rules (e.g. `@.agent-state/CHECKPOINT.md`)
_DYNAMIC_INCLUDE_RE = re.compile(
    r"(?:(?:^|[\s(])@(?:[^\s)]*\.agent-state/[^\s)]+|[^\s)]*(?:CHECKPOINT|HANDOFF|CURRENT_STATE|TASK_QUEUE|MEMORY)\.md\b)"
    r"|(?im:^\s*(?:include|import|source)\s*[:=]\s*[^\n]*(?:\.agent-state/|(?:CHECKPOINT|HANDOFF|CURRENT_STATE|TASK_QUEUE)\.md\b)))"
)

_DEFAULT_MCP_SCHEMA_TOKENS = 650
_AE_MCP_PROFILE_TOKENS = {"core": 622, "ide": 1200, "full": 3274}
_RULES_MARKER = "<!-- agent-efficiency:start -->"
_AE_OWN_SKILLS = {"local-context-index", "adaptive-orchestration-handoff", "prompt-cache-manager"}
_AST_EXTS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".rs", ".java", ".kt", ".swift"}
_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", "target", ".agent-index", ".agent-state"}


def _box_row(text: str, width: int = 62) -> str:
    clipped = text if len(text) <= width else (text[: max(1, width - 1)] + "…")
    return f"│{clipped:<{width}}│"


def _bar(fraction: float, width: int = 16) -> str:
    f = max(0.0, min(1.0, fraction))
    n = int(round(f * width))
    return "█" * n + "░" * (width - n)


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _lint_prompt_file(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8", errors="replace")
    tok = estimate_tokens(text)
    lines = text.splitlines()
    busters: List[str] = []
    for label, pat in _CACHE_BUSTER_PATTERNS:
        if pat.search(text):
            busters.append(label)
    dyn_includes = sorted({m.group(0).strip() for m in _DYNAMIC_INCLUDE_RE.finditer(text)})[:10]
    if dyn_includes:
        busters.append("dynamic_state_include")
    secret_hits = find_secret_leak_lines(text)
    has_ae_rules = _RULES_MARKER in text
    duplicate_ae_rules = False
    if has_ae_rules:
        outside = re.sub(rf"{re.escape(_RULES_MARKER)}[\s\S]*?<!-- agent-efficiency:end -->", "", text)
        dup_signals = sum(
            1 for kw in ("MANDATORY TOOL POLICY", "ae_slice", "ae_run_compact", "ae_resume", "ae run --", "ae_search")
            if kw in outside
        )
        duplicate_ae_rules = dup_signals >= 2
    return {
        "path": str(path),
        "lines": len(lines),
        "tokens_est": tok,
        "has_ae_rules": has_ae_rules,
        "duplicate_ae_rules": duplicate_ae_rules,
        "cache_busters": busters,
        "dynamic_includes": dyn_includes,
        "secret_leaks_count": len(secret_hits),
        "secret_leak_lines": secret_hits[:10],
    }


def _scan_rules_files(repo: Path, home: Path, include_global: bool) -> Tuple[List[Dict[str, Any]], bool]:
    candidates: List[Tuple[str, Path]] = [
        ("repo", repo / "CLAUDE.md"),
        ("repo", repo / "AGENTS.md"),
        ("repo", repo / "GEMINI.md"),
        ("repo", repo / ".cursorrules"),
        ("repo", repo / ".github" / "copilot-instructions.md"),
        ("repo", repo / ".windsurfrules"),
    ]
    cursor_rules_dir = repo / ".cursor" / "rules"
    if cursor_rules_dir.is_dir():
        for p in sorted(cursor_rules_dir.glob("*.mdc"))[:20]:
            candidates.append(("repo", p))
    if include_global:
        candidates.extend([
            ("global", home / ".claude" / "CLAUDE.md"),
            ("global", home / ".gemini" / "GEMINI.md"),
            ("global", home / ".codex" / "AGENTS.md"),
            ("global", home / ".agents" / "AGENTS.md"),
            ("global", home / ".config" / "opencode" / "AGENTS.md"),
            ("global", home / ".codeium" / "windsurf" / "memories" / "global_rules.md"),
        ])
        g_cursor = home / ".cursor" / "rules"
        if g_cursor.is_dir():
            for p in sorted(g_cursor.glob("*.mdc"))[:10]:
                candidates.append(("global", p))

    seen: set[Path] = set()
    items: List[Dict[str, Any]] = []
    has_ae_rules = False
    for scope, p in candidates:
        try:
            if not p.is_file():
                continue
            rp = p.resolve()
            if rp in seen:
                continue
            seen.add(rp)
            info = _lint_prompt_file(p)
            info["scope"] = scope
            info["display"] = p.relative_to(repo).as_posix() if scope == "repo" else f"~/{p.relative_to(home).as_posix()}"
            if info["has_ae_rules"]:
                has_ae_rules = True
            items.append(info)
        except OSError:
            continue
    items.sort(key=lambda x: (-x["tokens_est"], x["display"]))
    return items, has_ae_rules


def _extract_frontmatter_desc(skill_md: Path) -> Tuple[str, str]:
    try:
        raw = skill_md.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    except OSError:
        return skill_md.parent.name, ""
    if not raw.startswith("---\n"):
        return skill_md.parent.name, ""
    end = raw.find("\n---\n", 4)
    if end == -1:
        return skill_md.parent.name, ""
    name = skill_md.parent.name
    desc = ""
    for line in raw[4:end].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kl = k.strip().lower()
            val = v.strip().strip('"').strip("'")
            if kl == "name" and val:
                name = val
            elif kl == "description" and val:
                desc = val
    return name, desc


def _skill_roots(home: Path) -> List[Tuple[str, Path]]:
    return [
        ("claude", home / ".claude" / "skills"),
        ("gemini", home / ".gemini" / "config" / "skills"),
        ("codex", home / ".codex" / "skills"),
        ("cursor", home / ".cursor" / "skills"),
        ("agents", home / ".agents" / "skills"),
        ("opencode", home / ".config" / "opencode" / "skills"),
        ("windsurf", home / ".codeium" / "windsurf" / "skills"),
        ("copilot", home / ".copilot" / "skills"),
    ]


def _scan_skills_overhead(home: Path, include_global: bool) -> Dict[str, Any]:
    if not include_global:
        return {"directories": [], "total_skills": 0, "unique_skills": 0, "always_on_tokens_est": 0, "heaviest_skills": [], "loose_files": []}
    skill_roots = _skill_roots(home)
    dirs_summary: List[Dict[str, Any]] = []
    unique_by_name: Dict[str, Dict[str, Any]] = {}
    loose_files: List[Dict[str, Any]] = []
    max_dir_tok = 0
    for label, sdir in skill_roots:
        if not sdir.is_dir():
            continue
        count = 0
        dir_tok = 0
        try:
            for child in sorted(sdir.iterdir()):
                if child.name.startswith("."):
                    continue
                if child.is_file():
                    try:
                        sz = child.stat().st_size
                    except OSError:
                        sz = 0
                    loose_files.append({
                        "runtime": label,
                        "name": child.name,
                        "display_path": f"~/{child.relative_to(home).as_posix()}",
                        "abs_path": str(child),
                        "bytes": sz,
                    })
                    continue
                if not child.is_dir():
                    continue
                smd = child / "SKILL.md"
                if not smd.is_file():
                    continue
                sname, desc = _extract_frontmatter_desc(smd)
                dtok = estimate_tokens(f"{sname}: {desc}")
                disp_dir = f"~/{child.relative_to(home).as_posix()}"
                disp_md = f"~/{smd.relative_to(home).as_posix()}"
                count += 1
                dir_tok += dtok
                prev = unique_by_name.get(sname)
                if prev is None or dtok > prev["tokens_est"]:
                    locs = list(prev["locations"]) if prev else []
                    abs_locs = list(prev["abs_paths"]) if prev else []
                    if disp_dir not in locs:
                        locs.append(disp_dir)
                    if str(child) not in abs_locs:
                        abs_locs.append(str(child))
                    unique_by_name[sname] = {
                        "name": sname,
                        "dir_name": child.name,
                        "tokens_est": dtok,
                        "chars": len(desc),
                        "runtime": label,
                        "display_path": disp_md,
                        "display_dir": disp_dir,
                        "locations": locs,
                        "abs_paths": abs_locs,
                    }
                else:
                    if disp_dir not in prev["locations"]:
                        prev["locations"].append(disp_dir)
                    if str(child) not in prev["abs_paths"]:
                        prev["abs_paths"].append(str(child))
        except OSError:
            continue
        if count > 0:
            max_dir_tok = max(max_dir_tok, dir_tok)
            dirs_summary.append({"runtime": label, "dir": f"~/{sdir.relative_to(home).as_posix()}", "skills": count, "tokens_est": dir_tok})
    heaviest_full = sorted(unique_by_name.values(), key=lambda item: (-item["tokens_est"], item["name"]))
    heaviest = [
        {
            "name": item["name"],
            "tokens_est": item["tokens_est"],
            "chars": item["chars"],
            "runtime": item["runtime"],
            "display_path": item["display_path"],
            "display_dir": item["display_dir"],
            "locations": item["locations"],
        }
        for item in heaviest_full[:10]
    ]
    return {
        "directories": dirs_summary,
        "total_skills": sum(d["skills"] for d in dirs_summary),
        "unique_skills": len(unique_by_name),
        # A single IDE runtime loads its own skills dir; report peak single-runtime load as always-on cost
        "always_on_tokens_est": max_dir_tok,
        "heaviest_skills": heaviest,
        "loose_files": [
            {k: v for k, v in lf.items() if k != "abs_path"}
            for lf in loose_files
        ],
        "_all_skills": heaviest_full,
        "_loose_files_abs": loose_files,
    }


def prune_skills(
    *,
    home: Optional[Path] = None,
    skill_names: Sequence[str] = (),
    top_n: int = 0,
    min_tokens: int = 0,
    apply: bool = False,
    restore: Sequence[str] = (),
) -> Dict[str, Any]:
    """Safely archive heavy/unused installed skills into `~/.agent-efficiency/archived-skills/` (dry-run by default)."""
    home_r = (home or Path.home()).expanduser().resolve()
    archive_root = home_r / ".agent-efficiency" / "archived-skills"
    manifest_path = archive_root / "manifest.json"

    def _load_manifest() -> Dict[str, Any]:
        if manifest_path.is_file():
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {"archived": []}

    if restore:
        wanted_r = {r.strip() for r in restore if r and r.strip()}
        man = _load_manifest()
        restored: List[Dict[str, str]] = []
        remaining: List[Dict[str, Any]] = []
        for entry in man.get("archived", []):
            if entry.get("name") in wanted_r or entry.get("dir_name") in wanted_r:
                arch_p = Path(entry["archive_path"])
                orig_p = Path(entry["original_path"])
                if (arch_p.is_dir() or arch_p.is_file()) and not orig_p.exists():
                    if apply:
                        orig_p.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(arch_p), str(orig_p))
                    restored.append({
                        "name": entry.get("name", ""),
                        "from": str(arch_p),
                        "to": str(orig_p),
                        "action": "restored" if apply else "would_restore",
                    })
                    if not apply:
                        remaining.append(entry)
                    continue
            remaining.append(entry)
        if apply and restored:
            archive_root.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(json.dumps({"archived": remaining}, indent=2) + "\n", encoding="utf-8")
        return {"mode": "restore", "apply": apply, "count": len(restored), "actions": restored}

    skills_info = _scan_skills_overhead(home_r, include_global=True)
    all_sk = [s for s in skills_info.get("_all_skills", []) if s["name"] not in _AE_OWN_SKILLS and s["dir_name"] not in _AE_OWN_SKILLS]
    loose_abs = list(skills_info.get("_loose_files_abs", []))

    wanted_names = {n.strip().lower() for n in skill_names if n and n.strip()}
    selected: List[Dict[str, Any]] = []
    if wanted_names:
        selected = [s for s in all_sk if s["name"].lower() in wanted_names or s["dir_name"].lower() in wanted_names]
    elif min_tokens > 0:
        selected = [s for s in all_sk if int(s["tokens_est"]) >= min_tokens]
        if top_n > 0:
            selected = selected[:top_n]
    else:
        n_take = top_n if top_n > 0 else 5
        selected = all_sk[:n_take]

    actions: List[Dict[str, Any]] = []
    man = _load_manifest()
    ts_tag = time.strftime("%Y%m%d-%H%M%S")
    tokens_reclaimed = 0

    for item in selected:
        tokens_reclaimed += int(item["tokens_est"])
        for abs_str in item["abs_paths"]:
            src = Path(abs_str)
            if not src.is_dir():
                continue
            rt_name = item["runtime"]
            for r_lbl, r_root in _skill_roots(home_r):
                try:
                    src.relative_to(r_root)
                    rt_name = r_lbl
                    break
                except ValueError:
                    continue
            dst = archive_root / rt_name / src.name
            if dst.exists():
                dst = archive_root / rt_name / f"{src.name}-{ts_tag}"
            if apply:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                man["archived"].append({
                    "kind": "skill",
                    "name": item["name"],
                    "dir_name": src.name,
                    "runtime": rt_name,
                    "tokens_est": int(item["tokens_est"]),
                    "original_path": str(src),
                    "archive_path": str(dst),
                    "archived_at": ts_tag,
                })
            actions.append({
                "kind": "skill",
                "name": item["name"],
                "runtime": rt_name,
                "tokens_est": int(item["tokens_est"]),
                "from": str(src),
                "to": str(dst),
                "action": "archived" if apply else "would_archive",
            })

    if not wanted_names and min_tokens == 0:
        for lf in loose_abs:
            src = Path(lf["abs_path"])
            if not src.is_file():
                continue
            dst = archive_root / "loose-files" / lf["runtime"] / src.name
            if dst.exists():
                dst = archive_root / "loose-files" / lf["runtime"] / f"{src.name}-{ts_tag}"
            if apply:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                man["archived"].append({
                    "kind": "loose_file",
                    "name": lf["name"],
                    "dir_name": lf["name"],
                    "runtime": lf["runtime"],
                    "tokens_est": 0,
                    "original_path": str(src),
                    "archive_path": str(dst),
                    "archived_at": ts_tag,
                })
            actions.append({
                "kind": "loose_file",
                "name": lf["name"],
                "runtime": lf["runtime"],
                "tokens_est": 0,
                "from": str(src),
                "to": str(dst),
                "action": "archived" if apply else "would_archive",
            })

    if apply and actions:
        archive_root.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(man, indent=2) + "\n", encoding="utf-8")

    return {
        "mode": "prune",
        "apply": apply,
        "archive_dir": str(archive_root),
        "selected_skills": len(selected),
        "loose_files_count": len(loose_abs) if (not wanted_names and min_tokens == 0) else 0,
        "directories_affected": len(actions),
        "tokens_reclaimed_est": tokens_reclaimed,
        "actions": actions,
    }


def _scan_mcp_overhead(repo: Path, home: Path, include_global: bool) -> Dict[str, Any]:
    cfg_candidates: List[Tuple[str, Path]] = [
        ("repo/.mcp.json", repo / ".mcp.json"),
        ("repo/.cursor/mcp.json", repo / ".cursor" / "mcp.json"),
        ("repo/.claude/settings.local.json", repo / ".claude" / "settings.local.json"),
        ("repo/.gemini/settings.json", repo / ".gemini" / "settings.json"),
    ]
    if include_global:
        cfg_candidates.extend([
            ("~/.claude.json", home / ".claude.json"),
            ("~/.claude/settings.json", home / ".claude" / "settings.json"),
            ("~/.gemini/settings.json", home / ".gemini" / "settings.json"),
            ("~/.gemini/config/mcp_config.json", home / ".gemini" / "config" / "mcp_config.json"),
            ("~/.cursor/mcp.json", home / ".cursor" / "mcp.json"),
            ("~/.codex/mcp.json", home / ".codex" / "mcp.json"),
        ])

    servers: List[Dict[str, Any]] = []
    seen_keys: set[Tuple[str, str]] = set()
    ae_full_profile_found = False

    for source_lbl, path in cfg_candidates:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        mcp_map = data.get("mcpServers")
        if not isinstance(mcp_map, dict):
            continue
        for srv_name, spec in sorted(mcp_map.items()):
            key = (source_lbl, str(srv_name))
            if key in seen_keys:
                continue
            seen_keys.add(key)
            est_tok = _DEFAULT_MCP_SCHEMA_TOKENS
            note = "estimated"
            if str(srv_name).lower() in ("agent-efficiency", "agentefficiency", "ae"):
                args_list = spec.get("args", []) if isinstance(spec, dict) else []
                env_map = spec.get("env", {}) if isinstance(spec, dict) else {}
                prof = "full"
                if isinstance(args_list, list):
                    for i, a in enumerate(args_list):
                        if a == "--profile" and i + 1 < len(args_list):
                            prof = str(args_list[i + 1]).lower()
                        elif isinstance(a, str) and a.startswith("--profile="):
                            prof = a.split("=", 1)[1].lower()
                if prof == "full" and isinstance(env_map, dict):
                    ep = str(env_map.get("AGENT_EFFICIENCY_MCP_PROFILE", "")).strip().lower()
                    if ep in _AE_MCP_PROFILE_TOKENS:
                        prof = ep
                est_tok = _AE_MCP_PROFILE_TOKENS.get(prof, _AE_MCP_PROFILE_TOKENS["full"])
                note = f"profile={prof}"
                if prof == "full":
                    ae_full_profile_found = True
            servers.append({"name": sanitize_inline(str(srv_name)), "source": source_lbl, "est_schema_tokens": est_tok, "note": note})

    # Deduplicate by server name for realistic single-session estimate
    dedup_tok: Dict[str, int] = {}
    for s in servers:
        dedup_tok[s["name"]] = max(dedup_tok.get(s["name"], 0), int(s["est_schema_tokens"]))
    return {
        "servers": servers,
        "unique_server_count": len(dedup_tok),
        "est_schema_tokens_per_turn": sum(dedup_tok.values()),
        "ae_full_profile_detected": ae_full_profile_found,
    }


def _scan_repo_hygiene(repo: Path) -> Dict[str, Any]:
    index_db = repo / ".agent-index" / "index.sqlite3"
    has_index = index_db.is_file()
    git_excl = repo / ".git" / "info" / "exclude"
    excl_txt = git_excl.read_text(encoding="utf-8", errors="replace") if git_excl.is_file() else ""
    has_git_exclude = ".agent-index/" in excl_txt

    has_ts_or_compiled = False
    large_files: List[Dict[str, Any]] = []
    file_count = 0
    for dirpath, dirnames, filenames in os.walk(repo, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".git")]
        dp = Path(dirpath)
        for fn in filenames:
            file_count += 1
            if file_count > 4000:
                break
            p = dp / fn
            ext = p.suffix.lower()
            if ext in _AST_EXTS:
                has_ts_or_compiled = True
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            if sz >= 50_000 and ext in (".json", ".lock", ".yaml", ".yml", ".csv", ".sql", ".md", ".txt", ".js", ".ts", ".py", ".xml"):
                try:
                    rel = p.relative_to(repo).as_posix()
                except ValueError:
                    rel = fn
                large_files.append({"path": rel, "bytes": sz, "tokens_est": sz // 4})
        if file_count > 4000:
            break

    large_files.sort(key=lambda x: -x["bytes"])
    ts_installed = False
    for mod in ("tree_sitter_language_pack", "tree_sitter_languages"):
        try:
            __import__(mod)
            ts_installed = True
            break
        except Exception:
            continue

    ide_ignore_files = [
        fn for fn in (".geminiignore", ".claudeignore", ".cursorignore")
        if (repo / fn).is_file()
    ]
    return {
        "file_count_scanned": file_count,
        "has_index": has_index,
        "has_git_exclude": has_git_exclude,
        "has_non_python_code": has_ts_or_compiled,
        "tree_sitter_installed": ts_installed,
        "large_context_trap_files": large_files[:6],
        "ide_ignore_files": ide_ignore_files,
    }


def _scan_enforcement_status(repo: Path, home: Path, include_global: bool) -> Dict[str, Any]:
    hook_files: List[Tuple[str, Path]] = [
        ("repo/.claude/settings.local.json", repo / ".claude" / "settings.local.json"),
        ("repo/.gemini/settings.json", repo / ".gemini" / "settings.json"),
    ]
    if include_global:
        hook_files.append(("~/.gemini/config/hooks.json", home / ".gemini" / "config" / "hooks.json"))

    active_hooks: List[Dict[str, str]] = []
    gate_active = False
    pretool_active = False
    for lbl, path in hook_files:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        hooks_obj = data.get("hooks") if isinstance(data, dict) else None
        if not isinstance(hooks_obj, dict):
            continue
        for ev_name in ("PreToolUse", "BeforeTool"):
            entries = hooks_obj.get(ev_name)
            if not isinstance(entries, list):
                continue
            blob = json.dumps(entries)
            if "ae_gate.py" in blob or "agent-efficiency-gate" in blob:
                gate_active = True
                active_hooks.append({"source": lbl, "event": ev_name, "mode": "enforce (ae_gate)"})
            elif "pretool_hook.py" in blob or "agent-efficiency-pretool" in blob:
                pretool_active = True
                mode_s = "rewrite" if "--mode rewrite" in blob else "hint"
                active_hooks.append({"source": lbl, "event": ev_name, "mode": mode_s})
    has_repo_gate = any(
        h.get("mode") == "enforce (ae_gate)" and h.get("source", "").startswith("repo/")
        for h in active_hooks
    )
    has_global_gate = any(
        h.get("mode") == "enforce (ae_gate)" and h.get("source", "").startswith("~/")
        for h in active_hooks
    )
    return {
        "gate_active": gate_active,
        "repo_gate_active": has_repo_gate,
        "global_gate_configured": has_global_gate,
        "pretool_active": pretool_active,
        "active_hooks": active_hooks,
    }


def run_doctor(
    repo: Path,
    *,
    home: Optional[Path] = None,
    include_global: bool = True,
) -> Dict[str, Any]:
    """Run full read-only context bloat, cache-buster, MCP schema, and repo hygiene audit."""
    repo_r = repo.expanduser().resolve()
    home_r = (home or Path.home()).expanduser().resolve()

    rules_files, has_ae_rules = _scan_rules_files(repo_r, home_r, include_global=include_global)
    skills = _scan_skills_overhead(home_r, include_global=include_global)
    skills.pop("_all_skills", None)
    skills.pop("_loose_files_abs", None)
    mcp = _scan_mcp_overhead(repo_r, home_r, include_global=include_global)
    enforcement = _scan_enforcement_status(repo_r, home_r, include_global=include_global)
    hygiene = _scan_repo_hygiene(repo_r)

    rules_tok = sum(f["tokens_est"] for f in rules_files)
    skills_tok = int(skills["always_on_tokens_est"])
    mcp_tok = int(mcp["est_schema_tokens_per_turn"])
    total_always_on = rules_tok + skills_tok + mcp_tok

    # Estimate monthly uncached + cached cost of always-on tax (40 turns/day * 22 days = 880 turns/mo, 85% cached @ 10%)
    monthly_turns = 880
    eff_monthly_tok = total_always_on * monthly_turns * (0.15 + 0.85 * 0.10)
    est_monthly_usd = round((eff_monthly_tok / 1_000_000.0) * 3.00, 2)

    score = 100
    findings: List[Dict[str, str]] = []

    secret_files = [f for f in rules_files if f["secret_leaks_count"] > 0]
    if secret_files:
        score -= 25
        findings.append({
            "severity": "critical",
            "area": "secrets",
            "message": f"Hardcoded secret literal detected in {len(secret_files)} prompt/rules file(s): {', '.join(f['display'] for f in secret_files[:3])}",
            "fix": "Remove raw secrets from rules/prompt files immediately and rotate affected keys.",
        })

    dyn_inc_files = [f for f in rules_files if f.get("dynamic_includes")]
    if dyn_inc_files:
        score -= 15
        inc_examples = ", ".join(sorted({inc for f in dyn_inc_files for inc in f["dynamic_includes"]})[:3])
        findings.append({
            "severity": "high",
            "area": "prompt-cache",
            "message": f"Dynamic state/checkpoint include ({inc_examples}) found in always-on rules: {', '.join(f['display'] for f in dyn_inc_files[:3])}",
            "fix": "Never @-import mutable .agent-state/* or CHECKPOINT.md/HANDOFF.md in CLAUDE.md/AGENTS.md (invalidates prompt cache prefix on every checkpoint). Load on demand via `ae brief` instead.",
        })

    buster_files = [f for f in rules_files if [b for b in f["cache_busters"] if b != "dynamic_state_include"]]
    if buster_files:
        score -= 15
        findings.append({
            "severity": "high",
            "area": "prompt-cache",
            "message": f"Cache-busters ({', '.join(sorted({b for f in buster_files for b in f['cache_busters'] if b != 'dynamic_state_include'}))}) found in {', '.join(f['display'] for f in buster_files[:3])}",
            "fix": "Move volatile timestamps/UUIDs/turn counters out of static CLAUDE.md/AGENTS.md files so provider prefix caching stays warm.",
        })

    if mcp["ae_full_profile_detected"]:
        score -= 12
        findings.append({
            "severity": "high",
            "area": "mcp",
            "message": "AgentEfficiency MCP is configured with `full` (40 tools, ~3.4k tok/turn) instead of lean `core` (8 tools, <850 tok/turn).",
            "fix": "Switch MCP args to `--profile core` (saves ~2.8k schema tokens EVERY turn).",
        })

    if mcp_tok > 3500:
        score -= min(20, (mcp_tok - 3500) // 400 + 5)
        findings.append({
            "severity": "high" if mcp_tok > 6000 else "medium",
            "area": "mcp",
            "message": f"{mcp['unique_server_count']} MCP server(s) add ~{mcp_tok:,} schema tokens per turn.",
            "fix": "Disable unused MCP servers and prefer 0-token CLIs (`gh`, `psql`, `aws`, `kubectl`, or `ae init --enforce --no-mcp`).",
        })
    elif mcp["unique_server_count"] >= 2 or mcp_tok > 1500:
        findings.append({
            "severity": "info",
            "area": "mcp",
            "message": f"{mcp['unique_server_count']} MCP server(s) add ~{mcp_tok:,} always-on schema tokens per turn.",
            "fix": "Prefer native CLIs (`gh`, `psql`, `aws`, `kubectl`, or `ae init --enforce --no-mcp`) for 0 always-on MCP schema tokens.",
        })

    dup_rule_files = [f for f in rules_files if f.get("duplicate_ae_rules")]
    if dup_rule_files:
        score -= 5
        findings.append({
            "severity": "medium",
            "area": "rules",
            "message": f"[WARN] Duplicate manual `ae` rules found alongside managed block in {', '.join(f['display'] for f in dup_rule_files[:2])}.",
            "fix": "Remove duplicate rules outside `<!-- agent-efficiency:start/end -->` to save always-on tokens every turn.",
        })

    if rules_tok > 2500:
        score -= min(18, (rules_tok - 2500) // 500 + 5)
        heavy_r = rules_files[0]["display"] if rules_files else "CLAUDE.md"
        findings.append({
            "severity": "medium",
            "area": "rules",
            "message": f"Always-loaded rules/instructions consume ~{rules_tok:,} tok/turn (heaviest: `{heavy_r}`).",
            "fix": "Move reference docs out of CLAUDE.md/AGENTS.md into linked on-demand files.",
        })

    if skills_tok > 1800:
        score -= min(15, (skills_tok - 1800) // 400 + 4)
        top_names = ", ".join(f"{s['name']}(~{s['tokens_est']})" for s in skills.get("heaviest_skills", [])[:3])
        top_hint = f" [heaviest: {top_names}]" if top_names else ""
        findings.append({
            "severity": "medium",
            "area": "skills",
            "message": f"Installed skill descriptions consume ~{skills_tok:,} always-on tokens ({skills['unique_skills']} skills){top_hint}.",
            "fix": "Archive unused heavy skills safely via `ae doctor --prune --top 10` (dry-run; add `--apply` to archive) or trim `description:` (<200 chars).",
        })

    loose_files = skills.get("loose_files", [])
    if loose_files:
        score -= min(10, len(loose_files) * 2)
        findings.append({
            "severity": "medium",
            "area": "skills",
            "message": f"[WARN] Found {len(loose_files)} loose file(s) in skill root(s) (e.g. `{loose_files[0]['display_path']}`).",
            "fix": "Move loose files cleanly to archive via `ae doctor --prune --apply`.",
        })

    if hygiene["file_count_scanned"] >= 15 and not hygiene["has_index"]:
        score -= 8
        findings.append({
            "severity": "medium",
            "area": "index",
            "message": f"Repo has {hygiene['file_count_scanned']} files but no `.agent-index/` yet.",
            "fix": "Run `ae init` (or `ae index`) for incremental FTS5 search, multi-slice, and affected-test discovery.",
        })

    if not has_ae_rules:
        score -= 6
        findings.append({
            "severity": "low",
            "area": "workflow",
            "message": "No AgentEfficiency workflow rules found in CLAUDE.md / AGENTS.md / GEMINI.md / Cursor rules.",
            "fix": "Run `ae init` to merge the 6-line `ae` rules block (add `--hooks` for safe hints or `--auto-wrap` for opt-in test wrapping).",
        })

    if hygiene["has_non_python_code"] and not hygiene["tree_sitter_installed"]:
        findings.append({
            "severity": "info",
            "area": "parser",
            "message": "Repo contains JS/TS/Go/Rust/Java code running on heuristic stdlib parser.",
            "fix": "Optional upgrade for full AST precision: `pip install tree-sitter-language-pack` (or `pip install 'agent-efficiency[ast]'`).",
        })

    if hygiene["large_context_trap_files"]:
        top_big = hygiene["large_context_trap_files"][0]
        ign_hint = " Run `ae init --ignore-files` to generate `.geminiignore`/`.claudeignore`/`.cursorignore` and" if not hygiene.get("ide_ignore_files") else ""
        findings.append({
            "severity": "info",
            "area": "hygiene",
            "message": f"Large context-trap file detected: `{top_big['path']}` (~{_fmt_tok(top_big['tokens_est'])} tok if read whole).",
            "fix": f"Add generated/lock/data dumps to `.agent-index/config.json` exclude or `.gitignore`.{ign_hint} Use `ae slice`.",
        })

    if not enforcement["gate_active"]:
        findings.append({
            "severity": "info",
            "area": "enforcement",
            "message": "Deterministic PreToolUse gate (`ae_gate.py`) is inactive.",
            "fix": "Run `ae init --enforce` to activate `ae_gate.py` + lean `ae mcp --profile core`.",
        })

    score = max(0, min(100, score))
    grade = "A" if score >= 90 else ("B" if score >= 75 else ("C" if score >= 55 else "D"))
    return {
        "repo": str(repo_r),
        "health_score": score,
        "grade": grade,
        "always_on_tokens_per_turn": {
            "total": total_always_on,
            "rules": rules_tok,
            "skills": skills_tok,
            "mcp_schemas": mcp_tok,
            "est_monthly_overhead_usd": est_monthly_usd,
        },
        "rules_files": rules_files,
        "skills": skills,
        "mcp": mcp,
        "enforcement": enforcement,
        "repo_hygiene": hygiene,
        "findings": findings,
    }


def format_doctor_card(rep: Dict[str, Any]) -> str:
    ao = rep["always_on_tokens_per_turn"]
    tot = max(1, int(ao["total"]))
    score = int(rep["health_score"])
    grade = rep["grade"]
    repo_name = Path(rep["repo"]).name

    hdr_right = f"Grade {grade} ({score:>3}/100)"
    max_name = max(8, 62 - len("  AgentEfficiency Doctor ·  ") - len(hdr_right) - 1)
    r_disp = repo_name if len(repo_name) <= max_name else (repo_name[: max_name - 1] + "…")
    hdr_row = f"  AgentEfficiency Doctor · {r_disp:<{max_name}} {hdr_right}"

    lines = [
        "┌──────────────────────────────────────────────────────────────┐",
        _box_row(hdr_row),
        "├──────────────────────────────────────────────────────────────┤",
        _box_row(f"  Always-On Tax : ~{_fmt_tok(ao['total']):>6} tok/turn  (~${ao['est_monthly_overhead_usd']:.2f}/mo @ 880 turns)"),
        "├──────────────────────────────────────────────────────────────┤",
    ]
    for label, val in (
        ("Rules/Prompts", ao["rules"]),
        ("Skill Descs  ", ao["skills"]),
        ("MCP Schemas  ", ao["mcp_schemas"]),
    ):
        bar = _bar(val / tot if ao["total"] > 0 else 0.0, width=18)
        pct = round((val / tot) * 100) if ao["total"] > 0 else 0
        lines.append(_box_row(f"  {label} {bar} ~{_fmt_tok(val):>6} tok ({pct:>2}%)"))
    enf = rep.get("enforcement", {})
    if enf.get("repo_gate_active"):
        enf_s = "ACTIVE (ae_gate)"
    elif enf.get("global_gate_configured"):
        enf_s = "configured (hooks.json; client-dep.)"
    elif enf.get("pretool_active"):
        enf_s = "hint/rewrite"
    else:
        enf_s = "inactive"
    mcp_srvs = rep.get("mcp", {}).get("servers", [])
    mcp_s = ", ".join(f"{s['name']}({s['note']})" for s in mcp_srvs[:2]) if mcp_srvs else "none"
    lines.append("├──────────────────────────────────────────────────────────────┤")
    lines.append(_box_row(f"  Enforcement   : {enf_s}"))
    lines.append(_box_row(f"  MCP Active    : {mcp_s}"))
    lines.append("└──────────────────────────────────────────────────────────────┘")

    heaviest = rep.get("skills", {}).get("heaviest_skills", [])
    if heaviest:
        lines.append("")
        lines.append(f"Top {len(heaviest)} Skill Token Consumers (always-on frontmatter):")
        for idx, sk in enumerate(heaviest[:10], start=1):
            p_disp = sk.get("display_path") or ""
            lines.append(f"  {idx:>2}. {sk['name']:<28} ~{sk['tokens_est']:>4} tok  {p_disp}")

    if rep["findings"]:
        lines.append("")
        lines.append("Top Actionable Fixes:")
        icons = {"critical": "[CRIT]", "high": "[HIGH]", "medium": "[WARN]", "low": "[TIP] ", "info": "[INFO]"}
        for f in rep["findings"][:6]:
            ic = icons.get(f["severity"], "[INFO]")
            lines.append(f"  {ic} {f['message']}")
            lines.append(f"         -> {f['fix']}")
    else:
        lines.append("\nAll checks clean! Always-on context overhead is tight and cache-friendly.")
    return "\n".join(lines)


def format_doctor_compact(rep: Dict[str, Any]) -> str:
    ao = rep["always_on_tokens_per_turn"]
    enf = rep.get("enforcement", {})
    if enf.get("repo_gate_active"):
        enf_s = "active (ae_gate)"
    elif enf.get("global_gate_configured"):
        enf_s = "configured (hooks.json; client-dependent)"
    elif enf.get("pretool_active"):
        enf_s = "hint/rewrite"
    else:
        enf_s = "inactive"
    mcp_srvs = rep.get("mcp", {}).get("servers", [])
    mcp_s = ", ".join(f"{s['name']}({s['note']})" for s in mcp_srvs) if mcp_srvs else "none"
    out = [
        f"# AgentEfficiency Doctor ({Path(rep['repo']).name}) — Grade {rep['grade']} ({rep['health_score']}/100)",
        f"- Always-on overhead: ~{ao['total']:,} tok/turn (rules={ao['rules']:,}, skills={ao['skills']:,}, mcp={ao['mcp_schemas']:,}; ~${ao['est_monthly_overhead_usd']:.2f}/mo)",
        f"- Enforcement hook: {enf_s} | MCP: {mcp_s}",
        f"- Repo readiness: index={'yes' if rep['repo_hygiene']['has_index'] else 'no'}, git_exclude={'yes' if rep['repo_hygiene']['has_git_exclude'] else 'no'}, tree_sitter={'yes' if rep['repo_hygiene']['tree_sitter_installed'] else 'no'}",
    ]
    heaviest = rep.get("skills", {}).get("heaviest_skills", [])
    if heaviest:
        out.append("## Top Skill Token Consumers")
        for idx, sk in enumerate(heaviest[:10], start=1):
            out.append(f"{idx}. `{sk['name']}` (~{sk['tokens_est']} tok) — `{sk.get('display_path', '')}`")
    if rep["findings"]:
        out.append("## Findings")
        for f in rep["findings"]:
            out.append(f"- [{f['severity']}] {f['message']} Fix: {f['fix']}")
    return "\n".join(out)


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_utf8_stdio()
    ap = argparse.ArgumentParser(description="Audit always-on context bloat, MCP schema tax, cache-busters, secrets & repo readiness.")
    ap.add_argument("repo", nargs="?", type=Path, default=Path.cwd())
    ap.add_argument("--repo-only", action="store_true", help="Inspect only repository-local files (skip ~/.claude, ~/.gemini, etc.)")
    ap.add_argument("--home", type=Path, default=None, help="Override home directory (useful for testing)")
    ap.add_argument("--prune", action="store_true", help="Safely archive heavy/unused non-AE skills (dry-run by default; pass --apply to move)")
    ap.add_argument("--prune-skills", default="", help="Comma-separated skill names to archive with --prune")
    ap.add_argument("--prune-top", type=int, default=5, help="Archive top N heaviest non-AE skills when --prune is used without --prune-skills")
    ap.add_argument("--min-tokens", type=int, default=0, help="Only prune skills consuming >= N description tokens")
    ap.add_argument("--restore", default="", help="Restore previously archived skill(s) (comma-separated, pass --apply to execute)")
    ap.add_argument("--apply", action="store_true", help="Execute --prune / --restore file moves (without --apply, dry-run preview only)")
    ap.add_argument("--format", choices=["card", "compact", "json"], default="card")
    args = ap.parse_args(argv)

    if args.prune or args.restore:
        res = prune_skills(
            home=args.home,
            skill_names=[x.strip() for x in args.prune_skills.split(",") if x.strip()],
            top_n=args.prune_top,
            min_tokens=args.min_tokens,
            apply=args.apply,
            restore=[x.strip() for x in args.restore.split(",") if x.strip()],
        )
        if args.format == "json":
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            mode_lbl = "APPLIED" if res["apply"] else "DRY-RUN (pass --apply to archive/restore)"
            print(f"# AgentEfficiency Skill {res['mode'].title()} [{mode_lbl}]")
            if res["mode"] == "prune":
                print(f"- Archive dir: `{res.get('archive_dir')}` | Skills: {res['selected_skills']} | Reclaimed: ~{res['tokens_reclaimed_est']:,} tok/turn")
            for act in res["actions"]:
                print(f"- [{act['action']}] `{act.get('name', '')}` ({act.get('runtime', '')}): {act['from']} -> {act['to']}")
            if not res["actions"]:
                print("- No matching non-AE skills found.")
        return 0

    rep = run_doctor(args.repo, home=args.home, include_global=not args.repo_only)
    if args.format == "json":
        print(json.dumps(rep, indent=2, ensure_ascii=False))
    elif args.format == "compact":
        print(format_doctor_compact(rep))
    else:
        print(format_doctor_card(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
