#!/usr/bin/env python3
"""AgentEfficiency — Zero-touch Git hooks (worktree-aware), non-destructive runtime hooks & MCP config generator."""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
INDEX_SCRIPT = ROOT / "skills" / "local-context-index" / "scripts" / "context_index.py"
STATE_SCRIPT = ROOT / "skills" / "adaptive-orchestration-handoff" / "scripts" / "agent_state.py"
PRETOOL_SCRIPT = ROOT / "scripts" / "pretool_hook.py"
GATE_SCRIPT = ROOT / "scripts" / "ae_gate.py"
MCP_SERVER = ROOT / "mcp" / "server.py"
INSTALLED_MCP_DEFAULT = Path.home() / ".agent-efficiency" / "mcp" / "server.py"
INSTALLED_PRETOOL_DEFAULT = Path.home() / ".agent-efficiency" / "hooks" / "pretool_hook.py"
INSTALLED_GATE_DEFAULT = Path.home() / ".agent-efficiency" / "hooks" / "ae_gate.py"

MARKER_START = "# >>> AgentEfficiency >>>"
MARKER_END = "# <<< AgentEfficiency <<<"
GIT_HOOK_NAMES = ("post-commit", "post-checkout", "post-merge")
IDE_IGNORE_FILES = (".geminiignore", ".claudeignore", ".cursorignore")
_IDE_IGNORE_PATTERNS = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.lock",
    "poetry.lock",
    "uv.lock",
    "*.min.js",
    "*.min.css",
    "*.js.map",
    "*.css.map",
    "*.spv",
    "*.bin",
    "dist/",
    "build/",
    "out/",
    "target/",
    "node_modules/",
    ".next/",
    "cmake-build-*/",
    ".agent-index/",
    ".agent-state/",
)
_EMPTY_SHEBANGS = {"", "#!/bin/sh", "#!/bin/bash", "#!/usr/bin/env sh", "#!/usr/bin/env bash", "#!/usr/bin/env zsh"}


def _resolve_scripts(skills_dir: Optional[Path] = None) -> Tuple[Path, Path]:
    if skills_dir is not None:
        sd = skills_dir.expanduser().resolve()
        return (
            sd / "local-context-index" / "scripts" / "context_index.py",
            sd / "adaptive-orchestration-handoff" / "scripts" / "agent_state.py",
        )
    return INDEX_SCRIPT, STATE_SCRIPT


def _shell_quote(value: str) -> str:
    """Quote a command token for the active OS shell (`cmd.exe` on Windows, POSIX sh elsewhere)."""
    if os.name == "nt":
        return subprocess.list2cmdline([value])
    return shlex.quote(value)


def _resolve_git_hooks_dir(repo: Path) -> Path:
    """Resolve hooks directory supporting standard repos, Git worktrees, submodules, and core.hooksPath."""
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
    git_dir = repo / ".git"
    if git_dir.is_dir():
        return git_dir / "hooks"
    if git_dir.is_file():
        # Worktree / submodule fallback when git binary is unavailable
        txt = git_dir.read_text(encoding="utf-8", errors="replace").strip()
        if txt.lower().startswith("gitdir:"):
            gd = Path(txt.split(":", 1)[1].strip())
            gd = gd if gd.is_absolute() else (repo / gd).resolve()
            return gd / "hooks"
    raise SystemExit(f"Not a git repository (missing .git directory or gitdir file): {repo}")


def _hook_snippet(repo: Path, index_script: Path = INDEX_SCRIPT) -> str:
    py = shlex.quote(sys.executable)
    idx = shlex.quote(str(index_script))
    rp = shlex.quote(str(repo.resolve()))
    return (
        f"{MARKER_START}\n"
        f"{py} {idx} index {rp} --quiet >/dev/null 2>&1 || true\n"
        f"{MARKER_END}\n"
    )


def _strip_managed_block(content: str) -> str:
    pattern = re.compile(rf"\n*{re.escape(MARKER_START)}[\s\S]*?{re.escape(MARKER_END)}\n*", re.MULTILINE)
    cleaned = pattern.sub("\n", content).rstrip()
    return (cleaned + "\n") if cleaned else ""


def manage_git_hooks(repo: Path, *, remove: bool = False, dry_run: bool = False, skills_dir: Optional[Path] = None) -> Dict[str, Any]:
    repo = repo.resolve()
    hooks_dir = _resolve_git_hooks_dir(repo)
    idx_script, _ = _resolve_scripts(skills_dir)
    snippet = _hook_snippet(repo, idx_script)
    actions: List[Dict[str, str]] = []

    for hname in GIT_HOOK_NAMES:
        hpath = hooks_dir / hname
        if hpath.is_symlink():
            raise SystemExit(f"Refusing to modify symlinked git hook: {hpath}")
        existing = hpath.read_text(encoding="utf-8", errors="replace") if hpath.is_file() else ""

        if remove:
            if MARKER_START not in existing:
                actions.append({"hook": hname, "action": "not_installed"})
                continue
            cleaned = _strip_managed_block(existing)
            if not dry_run:
                if cleaned.strip() in _EMPTY_SHEBANGS:
                    hpath.unlink()
                else:
                    hpath.write_text(cleaned, encoding="utf-8")
            actions.append({"hook": hname, "action": "would_remove" if dry_run else "removed"})
            continue

        if MARKER_START in existing:
            base = _strip_managed_block(existing).rstrip()
            updated = (base + "\n\n" + snippet) if base else ("#!/bin/sh\n" + snippet)
            act = "updated"
        elif existing.strip():
            updated = existing.rstrip() + "\n\n" + snippet
            act = "appended"
        else:
            updated = "#!/bin/sh\n" + snippet
            act = "created"

        if not dry_run:
            hooks_dir.mkdir(parents=True, exist_ok=True)
            hpath.write_text(updated, encoding="utf-8")
            mode = hpath.stat().st_mode
            hpath.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        actions.append({"hook": hname, "action": f"{'would_' if dry_run else ''}{act}", "path": str(hpath)})

    return {"repo": str(repo), "hooks_dir": str(hooks_dir), "dry_run": dry_run, "actions": actions}


def manage_ide_ignore_files(
    repo: Path,
    *,
    files: Sequence[str] = IDE_IGNORE_FILES,
    remove: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Idempotently manage `# >>> AgentEfficiency >>>` blocks in `.geminiignore`, `.claudeignore`, and `.cursorignore`."""
    repo_r = repo.expanduser().resolve()
    block = (
        f"{MARKER_START}\n"
        + "\n".join(_IDE_IGNORE_PATTERNS)
        + f"\n{MARKER_END}\n"
    )
    actions: List[Dict[str, str]] = []
    for fname in files:
        fpath = repo_r / fname
        if fpath.is_symlink():
            raise SystemExit(f"Refusing to modify symlinked ignore file: {fpath}")
        existing = fpath.read_text(encoding="utf-8", errors="replace") if fpath.is_file() else ""
        if remove:
            if MARKER_START not in existing:
                actions.append({"file": fname, "action": "not_installed"})
                continue
            cleaned = _strip_managed_block(existing)
            is_empty = not cleaned.strip()
            if not dry_run:
                if is_empty:
                    fpath.unlink()
                else:
                    fpath.write_text(cleaned, encoding="utf-8")
            actions.append({"file": fname, "action": f"{'would_' if dry_run else ''}{'removed_file' if is_empty else 'stripped_block'}"})
            continue

        if MARKER_START in existing:
            base = _strip_managed_block(existing).rstrip()
            updated = (base + "\n\n" + block) if base else block
            act = "updated"
        elif existing.strip():
            updated = existing.rstrip() + "\n\n" + block
            act = "appended"
        else:
            updated = block
            act = "created"
        if not dry_run:
            fpath.write_text(updated, encoding="utf-8")
        actions.append({"file": fname, "action": f"{'would_' if dry_run else ''}{act}", "path": str(fpath)})
    return {"repo": str(repo_r), "dry_run": dry_run, "actions": actions}


def generate_runtime_hooks(
    client: str,
    repo: Path,
    *,
    skills_dir: Optional[Path] = None,
    include_pretool: bool = True,
    auto_wrap: bool = False,
    pretool_script: Optional[Path] = None,
) -> Dict[str, Any]:
    repo_r = repo.resolve()
    idx_script, st_script = _resolve_scripts(skills_dir)
    pt_script = (
        pretool_script.expanduser().resolve()
        if pretool_script is not None
        else (INSTALLED_PRETOOL_DEFAULT if INSTALLED_PRETOOL_DEFAULT.is_file() else PRETOOL_SCRIPT)
    )
    py = _shell_quote(sys.executable)
    pt_mode = "rewrite" if auto_wrap else "hint"

    if client == "claude":
        resume_cmd = f"{py} {_shell_quote(str(st_script))} session-start {_shell_quote(str(repo_r))} --auto-index --format claude-hook"
        index_cmd = f"{py} {_shell_quote(str(idx_script))} index {_shell_quote(str(repo_r))} --hook-format claude"
        cp_cmd = f"{py} {_shell_quote(str(st_script))} checkpoint {_shell_quote(str(repo_r))} --hook-format claude"
        pretool_cmd = f"{py} {_shell_quote(str(pt_script))} --client claude --mode {pt_mode} --repo {_shell_quote(str(repo_r))} --index-script {_shell_quote(str(idx_script))}"
        hooks_map: Dict[str, List[Dict[str, Any]]] = {
            "SessionStart": [{"hooks": [{"type": "command", "command": resume_cmd}]}],
            "PostToolUse": [
                {"matcher": "Edit|Write|MultiEdit", "hooks": [{"type": "command", "command": index_cmd}]}
            ],
            "PreCompact": [{"hooks": [{"type": "command", "command": cp_cmd}]}],
            "Stop": [{"hooks": [{"type": "command", "command": cp_cmd}]}],
        }
        if include_pretool:
            hooks_map["PreToolUse"] = [
                {"matcher": "Bash|Read", "hooks": [{"type": "command", "command": pretool_cmd}]}
            ]
        return {
            "target_file": str(repo_r / ".claude" / "settings.local.json"),
            "config": {"hooks": hooks_map},
        }
    # Official Gemini CLI hook schema (nested matcher + hooks[] + strict JSON stdout protocol!)
    resume_cmd = f"{py} {_shell_quote(str(st_script))} session-start {_shell_quote(str(repo_r))} --auto-index --format gemini-hook"
    index_cmd = f"{py} {_shell_quote(str(idx_script))} index {_shell_quote(str(repo_r))} --hook-format gemini"
    cp_cmd = f"{py} {_shell_quote(str(st_script))} checkpoint {_shell_quote(str(repo_r))} --hook-format gemini"
    pretool_cmd = f"{py} {_shell_quote(str(pt_script))} --client gemini --mode {pt_mode} --repo {_shell_quote(str(repo_r))} --index-script {_shell_quote(str(idx_script))}"
    g_hooks: Dict[str, List[Dict[str, Any]]] = {
        "SessionStart": [
            {
                "matcher": "startup",
                "hooks": [
                    {"name": "agent-efficiency-resume", "type": "command", "command": resume_cmd, "timeout": 10000}
                ],
            }
        ],
        "AfterTool": [
            {
                "matcher": "write_file|replace",
                "hooks": [
                    {"name": "agent-efficiency-reindex", "type": "command", "command": index_cmd, "timeout": 15000}
                ],
            }
        ],
        "PreCompress": [
            {
                "matcher": "*",
                "hooks": [
                    {"name": "agent-efficiency-checkpoint", "type": "command", "command": cp_cmd, "timeout": 5000}
                ],
            }
        ],
        "AfterAgent": [
            {
                "matcher": "*",
                "hooks": [
                    {"name": "agent-efficiency-checkpoint", "type": "command", "command": cp_cmd, "timeout": 5000}
                ],
            }
        ],
    }
    if include_pretool:
        g_hooks["BeforeTool"] = [
            {
                "matcher": "run_shell_command|read_file",
                "hooks": [
                    {"name": "agent-efficiency-pretool", "type": "command", "command": pretool_cmd, "timeout": 5000}
                ],
            }
        ]
    return {
        "target_file": str(repo_r / ".gemini" / "settings.json"),
        "config": {"hooks": g_hooks},
    }


def generate_gate_hooks(gate_script: Optional[Path] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Build deterministic PreToolUse gate hook config (`matcher: .*`) for Antigravity & Claude Code."""
    gs = (
        gate_script.expanduser().resolve()
        if gate_script is not None
        else (INSTALLED_GATE_DEFAULT if INSTALLED_GATE_DEFAULT.is_file() else GATE_SCRIPT)
    )
    py = _shell_quote(sys.executable)
    cmd = f"{py} {_shell_quote(str(gs))}"
    return {
        "PreToolUse": [
            {
                "matcher": ".*",
                "hooks": [
                    {"name": "agent-efficiency-gate", "type": "command", "command": cmd, "timeout": 5000}
                ],
            }
        ]
    }


def _is_ae_hook_group(entry: Any) -> bool:
    raw = json.dumps(entry, sort_keys=True)
    return (
        "agent-efficiency-" in raw
        or "agent_state.py" in raw
        or "context_index.py" in raw
        or "pretool_hook.py" in raw
        or "ae_gate.py" in raw
    )


def merge_runtime_hooks(existing: Dict[str, Any], new_hooks: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    """Non-destructively merge AgentEfficiency hooks into existing client settings (preserving all user hooks)."""
    merged = json.loads(json.dumps(existing))
    hooks_obj = merged.setdefault("hooks", {})
    if not isinstance(hooks_obj, dict):
        hooks_obj = {}
        merged["hooks"] = hooks_obj
    for event_name, ae_entries in new_hooks.items():
        cur_list = hooks_obj.get(event_name)
        if not isinstance(cur_list, list):
            cur_list = []
        preserved = [item for item in cur_list if not _is_ae_hook_group(item)]
        hooks_obj[event_name] = preserved + list(ae_entries)
    return merged


def generate_mcp_config(
    client: str = "generic",
    *,
    server_path: Optional[Path] = None,
    skills_dir: Optional[Path] = None,
    profile: str = "core",
    ae_bin: Optional[Path] = None,
) -> Dict[str, Any]:
    if server_path is not None:
        srv = server_path.expanduser().resolve()
        cmd = sys.executable
        args = [str(srv), "--profile", profile]
    else:
        if ae_bin is not None:
            resolved_ae = ae_bin.expanduser().resolve()
        else:
            found_ae = shutil.which("ae")
            resolved_ae = Path(found_ae).resolve() if found_ae else (Path.home() / ".local" / "bin" / "ae").expanduser().resolve()
        cmd = str(resolved_ae)
        args = ["mcp", "--profile", profile, "--output-format", "compact"]
    entry: Dict[str, Any] = {
        "command": cmd,
        "args": args,
    }
    if skills_dir is not None:
        entry["env"] = {"AGENT_EFFICIENCY_SKILLS_DIR": str(skills_dir.expanduser().resolve())}
    return {
        "client": client,
        "profile": profile,
        "mcpServers": {
            "agent-efficiency": entry,
        },
    }


def write_mcp_config(
    target_path: Path,
    server_entry: Dict[str, Any],
    *,
    server_name: str = "agent-efficiency",
) -> Dict[str, Any]:
    """Idempotently merge `server_name` into `target_path` without disturbing other `mcpServers`."""
    data: Dict[str, Any] = {}
    if target_path.is_file() and not target_path.is_symlink():
        try:
            loaded = json.loads(target_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers[server_name] = server_entry
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def remove_mcp_config(target_path: Path, *, server_name: str = "agent-efficiency") -> bool:
    """Idempotently remove AgentEfficiency entry from `target_path` while preserving other servers."""
    if not target_path.is_file() or target_path.is_symlink():
        return False
    try:
        data = json.loads(target_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return False
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return False
    removed = False
    for k in list(servers.keys()):
        if k == server_name or str(k).lower() in ("agent-efficiency", "agentefficiency", "ae"):
            del servers[k]
            removed = True
    if not removed:
        return False
    if not servers:
        data.pop("mcpServers", None)
    if data:
        target_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    else:
        target_path.unlink()
    return True


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Configure zero-touch Git hooks, agent-runtime hooks, and MCP server config for AgentEfficiency.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_g = sub.add_parser("git", help="Install or remove non-destructive Git hooks for auto-reindexing (worktree-aware)")
    p_g.add_argument("repo", type=Path)
    p_g.add_argument("--remove", action="store_true")
    p_g.add_argument("--dry-run", action="store_true")
    p_g.add_argument("--skills-dir", type=Path, default=None, help="Use scripts from an installed skills directory")

    p_r = sub.add_parser("runtime", help="Generate/merge PreToolUse/BeforeTool + SessionStart + PostToolUse/AfterTool + PreCompact/Stop hooks")
    p_r.add_argument("repo", type=Path)
    p_r.add_argument("--client", choices=["claude", "gemini"], default="claude")
    p_r.add_argument("--skills-dir", type=Path, default=None, help="Use scripts from an installed skills directory")
    p_r.add_argument("--no-pretool", action="store_true", help="Disable PreToolUse/BeforeTool hint & repeat-read nudge hook")
    p_r.add_argument("--auto-wrap", action="store_true", help="Opt-in: allow PreToolUse hook to transparently rewrite simple pipe-free test/build commands via `ae run`")
    p_r.add_argument("--write", action="store_true", help="Non-destructively merge into the target settings JSON file")

    p_m = sub.add_parser("mcp-config", help="Print ready-to-paste MCP server JSON config (defaults to lean 8-tool `core` profile)")
    p_m.add_argument("--client", choices=["generic", "claude", "cursor", "gemini", "codex", "antigravity"], default="generic")
    p_m.add_argument("--profile", choices=["core", "ide", "full"], default="core", help="Tool profile: core (8 tools, <850 tok schema), ide (15 tools), or full (40 tools)")
    p_m.add_argument("--server-path", type=Path, default=None)
    p_m.add_argument("--skills-dir", type=Path, default=None)

    args = ap.parse_args(argv)

    if args.cmd == "git":
        print(json.dumps(manage_git_hooks(args.repo, remove=args.remove, dry_run=args.dry_run, skills_dir=args.skills_dir), indent=2))
        return 0

    if args.cmd == "runtime":
        res = generate_runtime_hooks(args.client, args.repo, skills_dir=args.skills_dir, include_pretool=not args.no_pretool, auto_wrap=args.auto_wrap)
        if args.write:
            target = Path(res["target_file"])
            target.parent.mkdir(parents=True, exist_ok=True)
            existing = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else {}
            merged = merge_runtime_hooks(existing, res["config"]["hooks"])
            target.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
            res["written"] = True
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "mcp-config":
        print(json.dumps(generate_mcp_config(args.client, server_path=args.server_path, skills_dir=args.skills_dir, profile=args.profile), indent=2))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
