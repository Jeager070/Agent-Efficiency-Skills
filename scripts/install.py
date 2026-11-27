#!/usr/bin/env python3
"""Install, verify, or uninstall AgentEfficiency skills (and optional standalone MCP server)."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"
MCP_SRC = ROOT / "mcp" / "server.py"
CLI_SRC = ROOT / "scripts" / "ae_cli.py"
PRETOOL_SRC = ROOT / "scripts" / "pretool_hook.py"
GATE_SRC = ROOT / "scripts" / "ae_gate.py"
MANAGE_SRC = ROOT / "scripts" / "ae_manage.py"
RULES_SRC = ROOT / "rules" / "AGENT_RULES.md"
DEFAULT_MCP_TARGET = Path.home() / ".agent-efficiency" / "mcp"
DEFAULT_HOOKS_TARGET = Path.home() / ".agent-efficiency" / "hooks"
DEFAULT_CLI_TARGET = Path.home() / ".local" / "bin" / "ae"

SKILL_PROFILES: Dict[str, List[str]] = {
    "ide": ["local-context-index", "adaptive-orchestration-handoff"],
    "full": ["local-context-index", "adaptive-orchestration-handoff", "prompt-cache-manager"],
}

RULES_PRESET_TARGETS: Dict[str, Path] = {
    "agents": Path.home() / ".agents" / "AGENTS.md",
    "claude": Path.home() / ".claude" / "CLAUDE.md",
    "gemini": Path.home() / ".gemini" / "GEMINI.md",
    "codex": Path.home() / ".codex" / "AGENTS.md",
    "cursor": Path.home() / ".cursor" / "rules" / "agent-efficiency.mdc",
    "windsurf": Path.home() / ".codeium" / "windsurf" / "memories" / "global_rules.md",
    "opencode": Path.home() / ".config" / "opencode" / "AGENTS.md",
    "copilot": Path.home() / ".copilot" / "copilot-instructions.md",
}

_CURSOR_MDC_HEADER = "---\ndescription: AgentEfficiency minimal-context, log-compression, and session-memory workflow\nalwaysApply: true\n---\n\n"
_RULES_START = "<!-- agent-efficiency:start -->"
_RULES_END = "<!-- agent-efficiency:end -->"

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import validate_skills  # noqa: E402

PRESET_TARGETS: Dict[str, Path] = {
    "agents": Path.home() / ".agents" / "skills",
    "claude": Path.home() / ".claude" / "skills",
    "gemini": Path.home() / ".gemini" / "config" / "skills",
    "codex": Path.home() / ".codex" / "skills",
    "cursor": Path.home() / ".cursor" / "skills",
    "windsurf": Path.home() / ".codeium" / "windsurf" / "skills",
    "opencode": Path.home() / ".config" / "opencode" / "skills",
    "copilot": Path.home() / ".copilot" / "skills",
}


def discover_skills(skills_dir: Path = SKILLS_DIR) -> List[Path]:
    return [
        d
        for d in sorted(skills_dir.iterdir())
        if not d.is_symlink() and d.is_dir() and (d / "SKILL.md").is_file() and not (d / "SKILL.md").is_symlink()
    ]


def _assert_no_escaping_symlinks(src: Path) -> None:
    src_r = src.resolve()
    for dirpath, dirnames, filenames in os.walk(src_r, followlinks=False):
        dp = Path(dirpath)
        for name in list(dirnames) + list(filenames):
            entry = dp / name
            if entry.is_symlink():
                try:
                    entry.resolve().relative_to(src_r)
                except ValueError:
                    raise SystemExit(f"Refusing to install skill with escaping symlink: {entry}")


def _paths_overlap(src: Path, dst: Path) -> bool:
    src_r = src.resolve()
    dst_r = dst.resolve()
    return src_r == dst_r or src_r in dst_r.parents or dst_r in src_r.parents


def _merge_rules_file(target: Path, snippet: str, *, dry_run: bool = False) -> str:
    import re
    existing = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
    block = snippet.strip() + "\n"
    if _RULES_START in existing and _RULES_END in existing:
        pat = re.compile(rf"{re.escape(_RULES_START)}[\s\S]*?{re.escape(_RULES_END)}\n?", re.MULTILINE)
        updated = pat.sub(block, existing, count=1)
        act = "updated"
    elif existing.strip():
        updated = existing.rstrip() + "\n\n" + block
        act = "appended"
    else:
        updated = (_CURSOR_MDC_HEADER + block) if target.suffix.lower() == ".mdc" else block
        act = "created"
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(updated, encoding="utf-8")
    return f"{'would_' if dry_run else ''}{act}"


def install_skills(
    target_dir: Path,
    *,
    selected: Optional[Sequence[str]] = None,
    profile: str = "full",
    mode: str = "copy",
    force: bool = False,
    dry_run: bool = False,
    verify: bool = True,
    install_mcp: bool = False,
    mcp_target_dir: Path = DEFAULT_MCP_TARGET,
    install_cli: bool = False,
    cli_target: Path = DEFAULT_CLI_TARGET,
    install_rules: bool = False,
    rules_target: Optional[Path] = None,
) -> Dict[str, object]:
    available = {d.name: d for d in discover_skills()}
    if selected:
        names = list(selected)
    elif profile in SKILL_PROFILES:
        names = [n for n in SKILL_PROFILES[profile] if n in available]
    else:
        raise SystemExit(f"Unknown profile {profile!r}. Choose from: {', '.join(sorted(SKILL_PROFILES))}")
    unknown = [n for n in names if n not in available]
    if unknown:
        raise SystemExit(f"Unknown skill(s): {', '.join(unknown)}. Available: {', '.join(available.keys())}")

    if verify:
        failed = []
        for name in names:
            rep = validate_skills.validate_skill(available[name])
            if not rep["ok"]:
                failed.append({"skill": name, "errors": rep["errors"]})
        if failed:
            raise SystemExit(f"Pre-install skill validation failed (pass --no-verify to bypass): {json.dumps(failed, indent=2)}")

    target_dir = target_dir.expanduser().resolve()
    actions: List[Dict[str, str]] = []

    for name in names:
        src = available[name]
        dst = target_dir / name
        if _paths_overlap(src, dst) and not dst.is_symlink():
            raise SystemExit(f"Refusing to install into overlapping source path: {dst}")
        if mode == "copy":
            _assert_no_escaping_symlinks(src)

    if not dry_run:
        target_dir.mkdir(parents=True, exist_ok=True)

    for name in names:
        src = available[name]
        dst = target_dir / name
        if dst.exists() or dst.is_symlink():
            if not force:
                actions.append({"skill": name, "action": "skipped_exists", "target": str(dst)})
                continue
            if not dry_run:
                if dst.is_symlink() or dst.is_file():
                    dst.unlink()
                else:
                    shutil.rmtree(dst)
        if not dry_run:
            if mode == "symlink":
                os.symlink(src, dst, target_is_directory=True)
            else:
                shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
        actions.append({"skill": name, "action": f"{'would_' if dry_run else ''}{mode}", "source": str(src), "target": str(dst)})

    mcp_installed: Optional[str] = None
    if install_mcp and MCP_SRC.is_file():
        mcp_dst_dir = mcp_target_dir.expanduser().resolve()
        mcp_dst = mcp_dst_dir / "server.py"
        if not dry_run:
            mcp_dst_dir.mkdir(parents=True, exist_ok=True)
            # Rewrite default skills base fallback to the installed target_dir so MCP stays standalone
            src_code = MCP_SRC.read_text(encoding="utf-8")
            marker = 'if not _SKILLS_BASE.is_dir():\n    _SKILLS_BASE = ROOT / "skills"'
            repl = f'if not _SKILLS_BASE.is_dir():\n    _SKILLS_BASE = Path({str(target_dir)!r})'
            mcp_dst.write_text(src_code.replace(marker, repl), encoding="utf-8")
            mcp_dst.chmod(0o755)
        mcp_installed = str(mcp_dst)
        actions.append({"skill": "mcp-server", "action": f"{'would_' if dry_run else ''}install_mcp", "target": mcp_installed})

    cli_installed: Optional[str] = None
    hooks_installed: Optional[str] = None
    gate_installed: Optional[str] = None
    if install_cli and CLI_SRC.is_file():
        cli_dst = cli_target.expanduser().resolve()
        if not dry_run:
            cli_dst.parent.mkdir(parents=True, exist_ok=True)
            cli_code = CLI_SRC.read_text(encoding="utf-8").replace('_BAKED_SKILLS_DIR = ""', f"_BAKED_SKILLS_DIR = {str(target_dir)!r}", 1)
            cli_dst.write_text(cli_code, encoding="utf-8")
            cli_dst.chmod(0o755)
            if os.name == "nt":
                cmd_shim = cli_dst.with_suffix(".cmd")
                cmd_shim.write_text(f'@echo off\r\n"{sys.executable}" "%~dp0{cli_dst.name}" %*\r\n', encoding="utf-8")
        cli_installed = str(cli_dst)
        actions.append({"skill": "ae-cli", "action": f"{'would_' if dry_run else ''}install_cli", "target": cli_installed})
        # Also install standalone pretool_hook.py, ae_gate.py & ae_manage.py alongside CLI so hooks/uninstall work even if source repo moves
        hooks_dir = (cli_dst.parent.parent / "share" / "agent-efficiency" / "hooks") if str(cli_target) != str(DEFAULT_CLI_TARGET) else DEFAULT_HOOKS_TARGET
        if PRETOOL_SRC.is_file():
            pt_dst = hooks_dir.expanduser().resolve() / "pretool_hook.py"
            if not dry_run:
                pt_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(PRETOOL_SRC, pt_dst)
                pt_dst.chmod(0o755)
            hooks_installed = str(pt_dst)
            actions.append({"skill": "pretool-hook", "action": f"{'would_' if dry_run else ''}install_hook", "target": hooks_installed})
        if GATE_SRC.is_file():
            gt_dst = hooks_dir.expanduser().resolve() / "ae_gate.py"
            if not dry_run:
                gt_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(GATE_SRC, gt_dst)
                gt_dst.chmod(0o755)
            gate_installed = str(gt_dst)
            actions.append({"skill": "ae-gate", "action": f"{'would_' if dry_run else ''}install_gate", "target": gate_installed})
        if MANAGE_SRC.is_file():
            mg_dst = hooks_dir.expanduser().resolve() / "ae_manage.py"
            if not dry_run:
                mg_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(MANAGE_SRC, mg_dst)
                mg_dst.chmod(0o755)
            actions.append({"skill": "ae-manage", "action": f"{'would_' if dry_run else ''}install_manage", "target": str(mg_dst)})

    rules_installed: Optional[str] = None
    if install_rules and RULES_SRC.is_file():
        rt = (rules_target or RULES_PRESET_TARGETS["agents"]).expanduser().resolve()
        act = _merge_rules_file(rt, RULES_SRC.read_text(encoding="utf-8"), dry_run=dry_run)
        rules_installed = str(rt)
        actions.append({"skill": "agent-rules", "action": act, "target": rules_installed})

    return {"target_dir": str(target_dir), "profile": profile, "mode": mode, "dry_run": dry_run, "verified": verify, "mcp_server": mcp_installed, "cli_bin": cli_installed, "pretool_hook": hooks_installed, "gate_hook": gate_installed, "rules_file": rules_installed, "actions": actions}


def uninstall_skills(
    target_dir: Path,
    *,
    selected: Optional[Sequence[str]] = None,
    dry_run: bool = False,
) -> Dict[str, object]:
    available_names = [d.name for d in discover_skills()]
    names = list(selected) if selected else available_names
    target_dir = target_dir.expanduser().resolve()
    actions: List[Dict[str, str]] = []
    for name in names:
        dst = target_dir / name
        if not dst.exists() and not dst.is_symlink():
            actions.append({"skill": name, "action": "not_installed", "target": str(dst)})
            continue
        if not dry_run:
            if dst.is_symlink() or dst.is_file():
                dst.unlink()
            else:
                shutil.rmtree(dst)
        actions.append({"skill": name, "action": "would_remove" if dry_run else "removed", "target": str(dst)})
    return {"target_dir": str(target_dir), "dry_run": dry_run, "actions": actions}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Install, verify, or uninstall Agent Efficiency Skills.")
    ap.add_argument(
        "--runtime",
        choices=sorted(PRESET_TARGETS.keys()),
        default="agents",
        help="Target preset: agents, claude, codex, copilot, cursor, gemini, opencode, or windsurf",
    )
    ap.add_argument("--target", type=Path, default=None, help="Explicit target directory (overrides --runtime)")
    ap.add_argument("--skill", action="append", default=None, help="Install/uninstall only named skill (repeatable)")
    ap.add_argument("--profile", choices=sorted(SKILL_PROFILES.keys()), default="full", help="Skill bundle: 'ide' (2 core IDE skills, skips pipeline-only prompt-cache-manager) or 'full' (all 3)")
    ap.add_argument("--mode", choices=["copy", "symlink"], default="copy")
    ap.add_argument("--force", action="store_true", help="Overwrite existing installed skill directories")
    ap.add_argument("--dry-run", action="store_true", help="Preview installation/uninstallation without writing files")
    ap.add_argument("--no-verify", action="store_true", help="Skip pre-install validation checks")
    ap.add_argument("--uninstall", action="store_true", help="Remove installed AgentEfficiency skills from target directory")
    ap.add_argument("--install-mcp", action="store_true", help="Also install standalone MCP server to ~/.agent-efficiency/mcp/server.py")
    ap.add_argument("--mcp-target", type=Path, default=DEFAULT_MCP_TARGET, help="Target directory for --install-mcp")
    ap.add_argument("--install-cli", action="store_true", help="Also install short global `ae` CLI wrapper to ~/.local/bin/ae")
    ap.add_argument("--cli-target", type=Path, default=DEFAULT_CLI_TARGET, help="Target path for --install-cli")
    ap.add_argument("--install-rules", action="store_true", help="Non-destructively add concise `ae` workflow rules to GEMINI.md/CLAUDE.md/AGENTS.md")
    ap.add_argument("--rules-target", type=Path, default=None, help="Explicit rules file target (defaults to runtime's GEMINI.md/CLAUDE.md/AGENTS.md)")
    args = ap.parse_args(argv)

    target = args.target if args.target is not None else PRESET_TARGETS[args.runtime]
    eff_rules_target = args.rules_target if args.rules_target is not None else RULES_PRESET_TARGETS.get(args.runtime)
    if args.uninstall:
        res = uninstall_skills(target, selected=args.skill, dry_run=args.dry_run)
    else:
        res = install_skills(
            target,
            selected=args.skill,
            profile=args.profile,
            mode=args.mode,
            force=args.force,
            dry_run=args.dry_run,
            verify=not args.no_verify,
            install_mcp=args.install_mcp,
            mcp_target_dir=args.mcp_target,
            install_cli=args.install_cli,
            cli_target=args.cli_target,
            install_rules=args.install_rules,
            rules_target=eff_rules_target,
        )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
