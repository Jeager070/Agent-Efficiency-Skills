#!/usr/bin/env python3
"""AgentEfficiency — Setup inventory (`ae status --setup` / `ae install-status`) & clean rollback (`ae uninstall`).

Zero external dependencies (stdlib only) so it runs identically from `pipx`/`uvx`, a repo checkout,
or copied standalone alongside `~/.local/bin/ae`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_AE_SKILLS = ("local-context-index", "adaptive-orchestration-handoff", "prompt-cache-manager")
_RULES_START = "<!-- agent-efficiency:start -->"
_RULES_END = "<!-- agent-efficiency:end -->"
_GIT_MARKER_START = "# >>> AgentEfficiency >>>"
_GIT_MARKER_END = "# <<< AgentEfficiency <<<"
_EMPTY_SHEBANGS = {"", "#!/bin/sh", "#!/bin/bash", "#!/usr/bin/env sh", "#!/usr/bin/env bash", "#!/usr/bin/env zsh"}


def _runtime_map(home: Path) -> Dict[str, Dict[str, Path]]:
    return {
        "claude": {"probe": home / ".claude", "skills": home / ".claude" / "skills", "rules": home / ".claude" / "CLAUDE.md"},
        "gemini": {"probe": home / ".gemini", "skills": home / ".gemini" / "config" / "skills", "rules": home / ".gemini" / "GEMINI.md"},
        "codex": {"probe": home / ".codex", "skills": home / ".codex" / "skills", "rules": home / ".codex" / "AGENTS.md"},
        "cursor": {"probe": home / ".cursor", "skills": home / ".cursor" / "skills", "rules": home / ".cursor" / "rules" / "agent-efficiency.mdc"},
        "opencode": {"probe": home / ".config" / "opencode", "skills": home / ".config" / "opencode" / "skills", "rules": home / ".config" / "opencode" / "AGENTS.md"},
        "windsurf": {"probe": home / ".codeium" / "windsurf", "skills": home / ".codeium" / "windsurf" / "skills", "rules": home / ".codeium" / "windsurf" / "memories" / "global_rules.md"},
        "copilot": {"probe": home / ".copilot", "skills": home / ".copilot" / "skills", "rules": home / ".copilot" / "copilot-instructions.md"},
        "agents": {"probe": home / ".agents", "skills": home / ".agents" / "skills", "rules": home / ".agents" / "AGENTS.md"},
    }


def _mcp_config_paths(repo: Path, home: Path) -> List[Tuple[str, Path]]:
    return [
        ("repo/.mcp.json", repo / ".mcp.json"),
        ("repo/.cursor/mcp.json", repo / ".cursor" / "mcp.json"),
        ("repo/.claude/settings.local.json", repo / ".claude" / "settings.local.json"),
        ("repo/.gemini/settings.json", repo / ".gemini" / "settings.json"),
        ("~/.claude.json", home / ".claude.json"),
        ("~/.claude/settings.json", home / ".claude" / "settings.json"),
        ("~/.gemini/settings.json", home / ".gemini" / "settings.json"),
        ("~/.gemini/config/mcp_config.json", home / ".gemini" / "config" / "mcp_config.json"),
        ("~/.cursor/mcp.json", home / ".cursor" / "mcp.json"),
        ("~/.codex/mcp.json", home / ".codex" / "mcp.json"),
    ]


def _resolve_git_hooks_dir(repo: Path) -> Optional[Path]:
    git_entry = repo / ".git"
    if not git_entry.exists():
        return None
    try:
        r = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "rev-parse", "--git-path", "hooks"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4,
        )
        if r.returncode == 0 and r.stdout.strip():
            hp = Path(r.stdout.strip())
            return hp if hp.is_absolute() else (repo / hp).resolve()
    except Exception:
        pass
    if git_entry.is_dir():
        return git_entry / "hooks"
    if git_entry.is_file():
        txt = git_entry.read_text(encoding="utf-8", errors="replace").strip()
        if txt.lower().startswith("gitdir:"):
            gd = Path(txt.split(":", 1)[1].strip())
            gd = gd if gd.is_absolute() else (repo / gd).resolve()
            return gd / "hooks"
    return None


def _is_ae_hook_group(entry: Any) -> bool:
    raw = json.dumps(entry, sort_keys=True)
    return (
        "agent-efficiency-" in raw
        or "agent_state.py" in raw
        or "context_index.py" in raw
        or "pretool_hook.py" in raw
        or "ae_gate.py" in raw
    )


def _strip_rules_block(text: str) -> str:
    pat = re.compile(rf"\n*{re.escape(_RULES_START)}[\s\S]*?{re.escape(_RULES_END)}\n*", re.MULTILINE)
    cleaned = pat.sub("\n", text).strip()
    return (cleaned + "\n") if cleaned else ""


def _is_empty_mdc(text: str) -> bool:
    stripped = re.sub(r"^---\n[\s\S]*?\n---\n*", "", text.replace("\r\n", "\n")).strip()
    return not stripped


def _strip_git_block(text: str) -> str:
    pat = re.compile(rf"\n*{re.escape(_GIT_MARKER_START)}[\s\S]*?{re.escape(_GIT_MARKER_END)}\n*", re.MULTILINE)
    cleaned = pat.sub("\n", text).rstrip()
    return (cleaned + "\n") if cleaned else ""


def collect_install_status(repo: Optional[Path] = None, *, home: Optional[Path] = None) -> Dict[str, Any]:
    """Inspect all AgentEfficiency skills, rules, runtime hooks, git hooks, MCP servers, CLI & repo artifacts."""
    home_r = (home or Path.home()).expanduser().resolve()
    repo_r = (repo or Path.cwd()).expanduser().resolve()
    rt_map = _runtime_map(home_r)

    runtimes: List[Dict[str, Any]] = []
    for rt_name, spec in rt_map.items():
        sdir = spec["skills"]
        rfile = spec["rules"]
        installed_skills = [sk for sk in _AE_SKILLS if (sdir / sk / "SKILL.md").is_file() or (sdir / sk).is_symlink()]
        has_rules = False
        if rfile.is_file():
            try:
                has_rules = _RULES_START in rfile.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
        if spec["probe"].exists() or installed_skills or has_rules:
            runtimes.append({
                "runtime": rt_name,
                "skills_installed": installed_skills,
                "skills_dir": f"~/{sdir.relative_to(home_r).as_posix()}",
                "rules_active": has_rules,
                "rules_file": f"~/{rfile.relative_to(home_r).as_posix()}",
            })

    repo_rules_active: List[str] = []
    for cand in (
        repo_r / "CLAUDE.md",
        repo_r / "AGENTS.md",
        repo_r / "GEMINI.md",
        repo_r / ".cursorrules",
        repo_r / ".cursor" / "rules" / "agent-efficiency.mdc",
    ):
        if cand.is_file():
            try:
                if _RULES_START in cand.read_text(encoding="utf-8", errors="replace"):
                    repo_rules_active.append(cand.relative_to(repo_r).as_posix())
            except OSError:
                pass

    runtime_hooks: List[Dict[str, Any]] = []
    for client_lbl, cfg_p, disp_file in (
        ("claude", repo_r / ".claude" / "settings.local.json", ".claude/settings.local.json"),
        ("gemini", repo_r / ".gemini" / "settings.json", ".gemini/settings.json"),
        ("gemini-global", home_r / ".gemini" / "config" / "hooks.json", "~/.gemini/config/hooks.json"),
    ):
        if not cfg_p.is_file():
            continue
        try:
            data = json.loads(cfg_p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        hooks_obj = data.get("hooks") if isinstance(data, dict) else None
        if not isinstance(hooks_obj, dict):
            continue
        ae_events: List[str] = []
        session_start_mode = None
        pretool_mode = None
        for ev_name, entries in hooks_obj.items():
            if not isinstance(entries, list):
                continue
            ae_entries = [e for e in entries if _is_ae_hook_group(e)]
            if ae_entries:
                ae_events.append(ev_name)
                blob = json.dumps(ae_entries)
                if ev_name == "SessionStart":
                    session_start_mode = "session-start (ae resume)" if "session-start" in blob else "brief"
                if ev_name in ("PreToolUse", "BeforeTool"):
                    if "ae_gate.py" in blob:
                        pretool_mode = "enforce (ae_gate)"
                    elif "--mode rewrite" in blob:
                        pretool_mode = "rewrite (--auto-wrap)"
                    else:
                        pretool_mode = "hint"
        if ae_events:
            runtime_hooks.append({
                "client": client_lbl,
                "file": disp_file,
                "events": ae_events,
                "session_start_target": session_start_mode,
                "pretool_mode": pretool_mode,
            })

    git_hooks_active: List[str] = []
    hooks_dir = _resolve_git_hooks_dir(repo_r)
    if hooks_dir and hooks_dir.is_dir():
        for hname in ("post-commit", "post-checkout", "post-merge"):
            hp = hooks_dir / hname
            if hp.is_file():
                try:
                    if _GIT_MARKER_START in hp.read_text(encoding="utf-8", errors="replace"):
                        git_hooks_active.append(hname)
                except OSError:
                    pass

    mcp_configs: List[Dict[str, str]] = []
    for lbl, p in _mcp_config_paths(repo_r, home_r):
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        srv_map = data.get("mcpServers") if isinstance(data, dict) else None
        if not isinstance(srv_map, dict):
            continue
        for k, spec in srv_map.items():
            if str(k).lower() in ("agent-efficiency", "agentefficiency", "ae"):
                args = spec.get("args", []) if isinstance(spec, dict) else []
                prof = "full"
                if isinstance(args, list):
                    for i, a in enumerate(args):
                        if a == "--profile" and i + 1 < len(args):
                            prof = str(args[i + 1])
                        elif isinstance(a, str) and a.startswith("--profile="):
                            prof = a.split("=", 1)[1]
                mcp_configs.append({"name": str(k), "source": lbl, "profile": prof})

    cli_bin = home_r / ".local" / "bin" / "ae"
    which_ae = shutil.which("ae")
    hook_dirs = [home_r / ".agent-efficiency" / "hooks", home_r / ".local" / "share" / "agent-efficiency" / "hooks"]
    standalone_hook = next((d / "pretool_hook.py" for d in hook_dirs if (d / "pretool_hook.py").is_file()), None)
    standalone_manage = next((d / "ae_manage.py" for d in hook_dirs if (d / "ae_manage.py").is_file()), None)
    standalone_mcp = home_r / ".agent-efficiency" / "mcp" / "server.py"
    savings_file = home_r / ".agent-efficiency" / "savings.jsonl"

    git_excl = repo_r / ".git" / "info" / "exclude"
    excl_txt = git_excl.read_text(encoding="utf-8", errors="replace") if git_excl.is_file() else ""
    ide_ignore_files = [
        fn
        for fn in (".geminiignore", ".claudeignore", ".cursorignore")
        if (repo_r / fn).is_file() and _GIT_MARKER_START in (repo_r / fn).read_text(encoding="utf-8", errors="replace")
    ]
    repo_artifacts = {
        "index_db": (repo_r / ".agent-index" / "index.sqlite3").is_file(),
        "project_map": (repo_r / ".agent-index" / "PROJECT_MAP.md").is_file(),
        "state_json": (repo_r / ".agent-state" / "state.json").is_file(),
        "git_info_exclude_index": ".agent-index/" in excl_txt,
        "git_info_exclude_state": ".agent-state/" in excl_txt,
        "ide_ignore_files": ide_ignore_files,
    }

    return {
        "repo": str(repo_r),
        "home": str(home_r),
        "cli": {
            "installed_user_bin": str(cli_bin) if cli_bin.is_file() else None,
            "path_resolved": which_ae,
            "standalone_pretool_hook": str(standalone_hook) if standalone_hook else None,
            "standalone_manage": str(standalone_manage) if standalone_manage else None,
            "standalone_mcp_server": str(standalone_mcp) if standalone_mcp.is_file() else None,
            "savings_log": str(savings_file) if savings_file.is_file() else None,
        },
        "runtimes": runtimes,
        "repo_rules_active": repo_rules_active,
        "runtime_hooks": runtime_hooks,
        "git_hooks_active": git_hooks_active,
        "mcp_configs": mcp_configs,
        "repo_artifacts": repo_artifacts,
    }


def _box_row(text: str, width: int = 62) -> str:
    clipped = text if len(text) <= width else (text[: max(1, width - 1)] + "…")
    return f"│{clipped:<{width}}│"


def format_status_card(st: Dict[str, Any]) -> str:
    repo_name = Path(st["repo"]).name
    cli_info = st["cli"]
    cli_state = "installed" if cli_info["installed_user_bin"] else ("on PATH" if cli_info["path_resolved"] else "not installed")
    lines = [
        "┌──────────────────────────────────────────────────────────────┐",
        _box_row(f"  AgentEfficiency Setup Status · {repo_name}"),
        "├──────────────────────────────────────────────────────────────┤",
        _box_row(f"  CLI (`ae`)     : {cli_state}"),
        _box_row(f"  Standalone MCP : {'yes' if cli_info['standalone_mcp_server'] else 'no'} | Hook script: {'yes' if cli_info['standalone_pretool_hook'] else 'no'}"),
    ]
    if st["runtimes"]:
        lines.append("├──────────────────────────────────────────────────────────────┤")
        lines.append(_box_row("  Detected Runtimes:"))
        for rt in st["runtimes"]:
            sk_cnt = len(rt["skills_installed"])
            r_tag = "rules=yes" if rt["rules_active"] else "rules=no"
            lines.append(_box_row(f"    • {rt['runtime']:<10} skills={sk_cnt}/3  {r_tag}"))
    lines.append("├──────────────────────────────────────────────────────────────┤")
    if st["runtime_hooks"]:
        for rh in st["runtime_hooks"]:
            lines.append(_box_row(f"  Hooks ({rh['client']}): {', '.join(rh['events'])}"))
            if rh.get("session_start_target") or rh.get("pretool_mode"):
                lines.append(_box_row(f"    SessionStart={rh.get('session_start_target') or 'none'} | PreTool={rh.get('pretool_mode') or 'none'}"))
    else:
        lines.append(_box_row("  Runtime Hooks  : none in this repo"))
    gh = ", ".join(st["git_hooks_active"]) if st["git_hooks_active"] else "none"
    lines.append(_box_row(f"  Git Hooks      : {gh}"))
    if st["mcp_configs"]:
        mcp_s = ", ".join(f"{m['source']}[{m['profile']}]" for m in st["mcp_configs"][:3])
        lines.append(_box_row(f"  MCP Configs    : {mcp_s}"))
    else:
        lines.append(_box_row("  MCP Configs    : none configured"))
    ra = st["repo_artifacts"]
    lines.append(_box_row(f"  Repo State     : index={'yes' if ra['index_db'] else 'no'}, state={'yes' if ra['state_json'] else 'no'}, git_exclude={'yes' if (ra['git_info_exclude_index'] or ra['git_info_exclude_state']) else 'no'}"))
    lines.append("└──────────────────────────────────────────────────────────────┘")
    return "\n".join(lines)


def run_uninstall(
    repo: Optional[Path] = None,
    *,
    home: Optional[Path] = None,
    runtimes: Optional[Sequence[str]] = None,
    remove_cli: bool = True,
    remove_rules: bool = True,
    remove_hooks: bool = True,
    remove_mcp: bool = True,
    purge_repo_state: bool = False,
    purge_all_data: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Cleanly and non-destructively remove AgentEfficiency skills, rules blocks, hooks, CLI, MCP, and optional repo artifacts."""
    home_r = (home or Path.home()).expanduser().resolve()
    repo_r = (repo or Path.cwd()).expanduser().resolve()
    rt_map = _runtime_map(home_r)

    chosen_rts: List[str] = []
    if runtimes:
        for raw_r in runtimes:
            for part in str(raw_r).split(","):
                p = part.strip().lower()
                if not p:
                    continue
                if p == "all":
                    chosen_rts.extend(rt_map.keys())
                elif p in rt_map:
                    chosen_rts.append(p)
                else:
                    raise SystemExit(f"Unknown runtime {p!r}. Choose from: {', '.join(sorted(rt_map))} or 'all'.")
        chosen_rts = list(dict.fromkeys(chosen_rts))
    else:
        chosen_rts = list(rt_map.keys())

    actions: List[Dict[str, str]] = []

    def _rec(kind: str, target: Path, act: str) -> None:
        actions.append({"kind": kind, "action": f"{'would_' if dry_run else ''}{act}", "target": str(target)})

    # 1. Skills directories per runtime
    for rt in chosen_rts:
        sdir = rt_map[rt]["skills"]
        for sk in _AE_SKILLS:
            dst = sdir / sk
            if dst.exists() or dst.is_symlink():
                if not dry_run:
                    if dst.is_symlink() or dst.is_file():
                        dst.unlink()
                    else:
                        shutil.rmtree(dst)
                _rec("skill", dst, "removed")

    # 2. Non-destructive rules-block removal (global + repo)
    if remove_rules:
        rule_targets: List[Path] = [rt_map[rt]["rules"] for rt in chosen_rts] + [
            repo_r / "CLAUDE.md",
            repo_r / "AGENTS.md",
            repo_r / "GEMINI.md",
            repo_r / ".cursorrules",
            repo_r / ".cursor" / "rules" / "agent-efficiency.mdc",
        ]
        seen_r: set[Path] = set()
        for rp in rule_targets:
            if not rp.is_file() or rp.is_symlink():
                continue
            rp_r = rp.resolve()
            if rp_r in seen_r:
                continue
            seen_r.add(rp_r)
            raw = rp.read_text(encoding="utf-8", errors="replace")
            if _RULES_START not in raw:
                continue
            cleaned = _strip_rules_block(raw)
            is_empty = (not cleaned.strip()) or (rp.suffix.lower() == ".mdc" and _is_empty_mdc(cleaned))
            if not dry_run:
                if is_empty:
                    rp.unlink()
                else:
                    rp.write_text(cleaned, encoding="utf-8")
            _rec("rules", rp, "removed_file" if is_empty else "stripped_block")

    if remove_rules:
        for fn in (".geminiignore", ".claudeignore", ".cursorignore"):
            ip = repo_r / fn
            if not ip.is_file() or ip.is_symlink():
                continue
            raw_i = ip.read_text(encoding="utf-8", errors="replace")
            if _GIT_MARKER_START not in raw_i:
                continue
            cleaned_i = _strip_git_block(raw_i)
            is_empty_i = not cleaned_i.strip()
            if not dry_run:
                if is_empty_i:
                    ip.unlink()
                else:
                    ip.write_text(cleaned_i, encoding="utf-8")
            _rec("ide_ignore", ip, "removed_file" if is_empty_i else "stripped_block")

    # 3. Runtime hooks (Claude + Gemini) & Git hooks
    if remove_hooks:
        for cfg_p in (
            repo_r / ".claude" / "settings.local.json",
            repo_r / ".gemini" / "settings.json",
            home_r / ".gemini" / "config" / "hooks.json",
        ):
            if not cfg_p.is_file() or cfg_p.is_symlink():
                continue
            try:
                data = json.loads(cfg_p.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            hooks_obj = data.get("hooks") if isinstance(data, dict) else None
            if not isinstance(hooks_obj, dict):
                continue
            changed = False
            new_hooks: Dict[str, Any] = {}
            for ev_name, entries in hooks_obj.items():
                if not isinstance(entries, list):
                    new_hooks[ev_name] = entries
                    continue
                kept = [e for e in entries if not _is_ae_hook_group(e)]
                if len(kept) != len(entries):
                    changed = True
                if kept:
                    new_hooks[ev_name] = kept
            if changed:
                if new_hooks:
                    data["hooks"] = new_hooks
                else:
                    data.pop("hooks", None)
                if not dry_run:
                    if data:
                        cfg_p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    else:
                        cfg_p.unlink()
                _rec("runtime_hooks", cfg_p, "removed_file" if not data else "stripped_ae_hooks")

        hooks_dir = _resolve_git_hooks_dir(repo_r)
        if hooks_dir and hooks_dir.is_dir():
            for hname in ("post-commit", "post-checkout", "post-merge"):
                hp = hooks_dir / hname
                if not hp.is_file() or hp.is_symlink():
                    continue
                raw_h = hp.read_text(encoding="utf-8", errors="replace")
                if _GIT_MARKER_START not in raw_h:
                    continue
                cleaned_h = _strip_git_block(raw_h)
                is_empty_h = cleaned_h.strip() in _EMPTY_SHEBANGS
                if not dry_run:
                    if is_empty_h:
                        hp.unlink()
                    else:
                        hp.write_text(cleaned_h, encoding="utf-8")
                _rec("git_hook", hp, "removed_file" if is_empty_h else "stripped_block")

    # 4. MCP config entries + standalone server
    if remove_mcp:
        for _lbl, mp in _mcp_config_paths(repo_r, home_r):
            if not mp.is_file() or mp.is_symlink():
                continue
            try:
                data = json.loads(mp.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            srv_map = data.get("mcpServers") if isinstance(data, dict) else None
            if not isinstance(srv_map, dict):
                continue
            removed_any = False
            for k in list(srv_map.keys()):
                if str(k).lower() in ("agent-efficiency", "agentefficiency", "ae"):
                    del srv_map[k]
                    removed_any = True
            if removed_any:
                if not srv_map:
                    data.pop("mcpServers", None)
                if not dry_run:
                    if data:
                        mp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    else:
                        mp.unlink()
                _rec("mcp_config", mp, "removed_file" if not data else "removed_server_entry")

        mcp_dir = home_r / ".agent-efficiency" / "mcp"
        if mcp_dir.is_dir():
            if not dry_run:
                shutil.rmtree(mcp_dir)
            _rec("mcp_server", mcp_dir, "removed")

    # 5. CLI binary & standalone hooks dir
    if remove_cli:
        for bin_p in (home_r / ".local" / "bin" / "ae", home_r / ".local" / "bin" / "ae.cmd"):
            if bin_p.is_file() or bin_p.is_symlink():
                if not dry_run:
                    bin_p.unlink()
                _rec("cli", bin_p, "removed")
        for hooks_store in (home_r / ".agent-efficiency" / "hooks", home_r / ".local" / "share" / "agent-efficiency" / "hooks"):
            if hooks_store.is_dir():
                if not dry_run:
                    shutil.rmtree(hooks_store)
                _rec("hooks_dir", hooks_store, "removed")

    if purge_all_data:
        ae_home = home_r / ".agent-efficiency"
        if ae_home.is_dir():
            if not dry_run:
                shutil.rmtree(ae_home)
            _rec("ae_home", ae_home, "removed")

    # 6. Optional repo artifact purge (.agent-index/, .agent-state/, .git/info/exclude entries)
    if purge_repo_state:
        for dname in (".agent-index", ".agent-state"):
            dp = repo_r / dname
            if dp.is_dir() and not dp.is_symlink():
                if not dry_run:
                    shutil.rmtree(dp)
                _rec("repo_state", dp, "removed")
        excl = repo_r / ".git" / "info" / "exclude"
        if excl.is_file() and not excl.is_symlink():
            lines = excl.read_text(encoding="utf-8", errors="replace").splitlines()
            filtered = [ln for ln in lines if ln.strip() not in (".agent-index/", ".agent-state/", "# AgentEfficiency local artifacts")]
            if len(filtered) != len(lines):
                if not dry_run:
                    excl.write_text("\n".join(filtered).rstrip() + ("\n" if filtered else ""), encoding="utf-8")
                _rec("git_exclude", excl, "cleaned")

    return {
        "dry_run": dry_run,
        "repo": str(repo_r),
        "home": str(home_r),
        "actions_count": len(actions),
        "actions": actions,
    }


def format_uninstall_summary(res: Dict[str, Any]) -> str:
    tag = " [DRY-RUN]" if res["dry_run"] else ""
    out = [f"# AgentEfficiency Uninstall{tag} ({res['actions_count']} change(s))"]
    if not res["actions"]:
        out.append("- Nothing to remove (AgentEfficiency is not installed in the target locations).")
        return "\n".join(out)
    for act in res["actions"]:
        out.append(f"- [{act['action']}] ({act['kind']}) `{act['target']}`")
    return "\n".join(out)


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(description="Inspect AgentEfficiency installation status or uninstall cleanly.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Inspect installed skills, rules, hooks, MCP configs & repo artifacts")
    p_st.add_argument("repo", nargs="?", type=Path, default=Path.cwd())
    p_st.add_argument("--home", type=Path, default=None)
    p_st.add_argument("--format", choices=["card", "json"], default="card")

    p_un = sub.add_parser("uninstall", help="Cleanly remove AgentEfficiency skills, rules blocks, hooks, CLI & MCP")
    p_un.add_argument("repo", nargs="?", type=Path, default=Path.cwd())
    p_un.add_argument("--home", type=Path, default=None)
    p_un.add_argument("--runtime", action="append", default=None, help="Limit skill/rules removal to specific runtime(s)")
    p_un.add_argument("--keep-cli", action="store_true")
    p_un.add_argument("--keep-rules", action="store_true")
    p_un.add_argument("--keep-hooks", action="store_true")
    p_un.add_argument("--keep-mcp", action="store_true")
    p_un.add_argument("--purge-repo-state", action="store_true", help="Also delete .agent-index/ and .agent-state/ in target repo")
    p_un.add_argument("--purge-all", action="store_true", help="Also delete ~/.agent-efficiency/ (savings log & archived skills)")
    p_un.add_argument("--dry-run", action="store_true")
    p_un.add_argument("--format", choices=["text", "json"], default="text")

    args = ap.parse_args(argv)
    if args.cmd == "status":
        rep = collect_install_status(args.repo, home=args.home)
        print(json.dumps(rep, indent=2, ensure_ascii=False) if args.format == "json" else format_status_card(rep))
        return 0

    res = run_uninstall(
        args.repo,
        home=args.home,
        runtimes=args.runtime,
        remove_cli=not args.keep_cli,
        remove_rules=not args.keep_rules,
        remove_hooks=not args.keep_hooks,
        remove_mcp=not args.keep_mcp,
        purge_repo_state=args.purge_repo_state,
        purge_all_data=args.purge_all,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False) if args.format == "json" else format_uninstall_summary(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
