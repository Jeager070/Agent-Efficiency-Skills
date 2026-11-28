#!/usr/bin/env python3
"""AgentEfficiency — 1-command onboarding wizard (`ae init`).

Auto-detects installed coding agents (Claude Code, Gemini/Antigravity, Codex, Cursor, OpenCode,
Windsurf, Copilot, generic ~/.agents), installs skills + short `ae` CLI + non-destructive workflow
rules, optionally configures repo hooks (hint-only by default; opt-in `--auto-wrap` / `--enforce`) and lean
8-tool MCP server (`--mcp --mcp-profile core`), and builds the initial repo index.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import install as installer  # noqa: E402
import setup_hooks  # noqa: E402


def _runtime_targets_for_home(home: Path) -> Dict[str, Dict[str, Path]]:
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


def detect_runtimes(home: Optional[Path] = None) -> List[str]:
    h = (home or Path.home()).expanduser().resolve()
    table = _runtime_targets_for_home(h)
    found = [name for name in ("claude", "gemini", "codex", "cursor", "opencode", "windsurf", "copilot") if table[name]["probe"].exists()]
    if not found:
        return ["agents"]
    return found


def run_init(
    repo: Optional[Path] = None,
    *,
    runtimes: Optional[Sequence[str]] = None,
    profile: str = "ide",
    home: Optional[Path] = None,
    install_cli: bool = True,
    install_rules: bool = True,
    install_mcp: bool = False,
    no_mcp: bool = False,
    mcp_profile: str = "core",
    setup_runtime_hooks: bool = False,
    auto_wrap: bool = False,
    enforce: bool = False,
    setup_ignore_files: Optional[bool] = None,
    setup_git_hooks: bool = False,
    run_index: bool = True,
    dry_run: bool = False,
) -> Dict[str, Any]:
    if enforce:
        install_mcp = not no_mcp
        mcp_profile = "core"
        setup_runtime_hooks = True
        install_rules = True
        if setup_ignore_files is None:
            setup_ignore_files = True
    elif no_mcp:
        install_mcp = False
    h = (home or Path.home()).expanduser().resolve()
    repo_r = (repo or Path.cwd()).expanduser().resolve()
    table = _runtime_targets_for_home(h)

    if runtimes:
        chosen: List[str] = []
        for raw_r in runtimes:
            for part in str(raw_r).split(","):
                p = part.strip().lower()
                if not p:
                    continue
                if p == "all":
                    chosen.extend(table.keys())
                elif p in table:
                    chosen.append(p)
                else:
                    raise SystemExit(f"Unknown runtime {p!r}. Choose from: {', '.join(sorted(table))} or 'all'.")
        chosen = list(dict.fromkeys(chosen))
    else:
        chosen = detect_runtimes(h)

    cli_target = h / ".local" / "bin" / "ae"
    mcp_target = h / ".agent-efficiency" / "mcp"
    installed_results: List[Dict[str, Any]] = []
    primary_skills_dir: Optional[Path] = None
    pretool_hook_path: Optional[Path] = None
    gate_hook_path: Optional[Path] = None

    for idx_i, rt in enumerate(chosen):
        spec = table[rt]
        is_first = idx_i == 0
        res = installer.install_skills(
            spec["skills"],
            profile=profile,
            mode="copy",
            force=True,
            dry_run=dry_run,
            verify=True,
            install_mcp=(install_mcp and is_first),
            mcp_target_dir=mcp_target,
            install_cli=(install_cli and is_first),
            cli_target=cli_target,
            install_rules=install_rules,
            rules_target=spec["rules"],
        )
        res["runtime"] = rt
        installed_results.append(res)
        if primary_skills_dir is None:
            primary_skills_dir = spec["skills"]
        if res.get("pretool_hook"):
            pretool_hook_path = Path(str(res["pretool_hook"]))
        if res.get("gate_hook"):
            gate_hook_path = Path(str(res["gate_hook"]))

    # Optional repo-level setup (only if target repo looks like a project directory)
    is_git = (repo_r / ".git").exists()
    hooks_results: List[Dict[str, Any]] = []
    if setup_runtime_hooks or auto_wrap or enforce:
        hook_clients = [c for c in ("claude", "gemini") if c in chosen] or ["claude"]
        gate_target = gate_hook_path if (gate_hook_path and gate_hook_path.is_file()) else setup_hooks.GATE_SCRIPT
        for hc in hook_clients:
            hcfg = setup_hooks.generate_runtime_hooks(
                hc,
                repo_r,
                skills_dir=primary_skills_dir if not dry_run else None,
                include_pretool=True,
                auto_wrap=auto_wrap,
                pretool_script=pretool_hook_path if (pretool_hook_path and pretool_hook_path.is_file()) else None,
            )
            if enforce and hc == "claude":
                hcfg["config"]["hooks"]["PreToolUse"] = setup_hooks.generate_gate_hooks(gate_target)["PreToolUse"]
            written = False
            if not dry_run:
                target = Path(hcfg["target_file"])
                target.parent.mkdir(parents=True, exist_ok=True)
                existing = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else {}
                merged = setup_hooks.merge_runtime_hooks(existing, hcfg["config"]["hooks"])
                target.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
                written = True
            hooks_results.append({"client": hc, "target_file": hcfg["target_file"], "auto_wrap": auto_wrap, "enforce": enforce, "written": written})
        if enforce and "gemini" in chosen:
            gemini_hooks_target = h / ".gemini" / "config" / "hooks.json"
            gate_cfg = setup_hooks.generate_gate_hooks(gate_target)
            g_written = False
            if not dry_run:
                gemini_hooks_target.parent.mkdir(parents=True, exist_ok=True)
                g_existing = json.loads(gemini_hooks_target.read_text(encoding="utf-8")) if gemini_hooks_target.is_file() else {}
                g_merged = setup_hooks.merge_runtime_hooks(g_existing, gate_cfg)
                gemini_hooks_target.write_text(json.dumps(g_merged, indent=2) + "\n", encoding="utf-8")
                g_written = True
            hooks_results.append({"client": "gemini-gate", "target_file": str(gemini_hooks_target), "auto_wrap": False, "enforce": True, "written": g_written})

    git_hooks_res: Optional[Dict[str, Any]] = None
    if setup_git_hooks and is_git:
        git_hooks_res = setup_hooks.manage_git_hooks(
            repo_r,
            dry_run=dry_run,
            skills_dir=primary_skills_dir if not dry_run else None,
        )

    index_res: Optional[Dict[str, Any]] = None
    if run_index and is_git and not dry_run:
        ctx_dir = str(installer.SKILLS_DIR / "local-context-index" / "scripts")
        if ctx_dir not in sys.path:
            sys.path.insert(0, ctx_dir)
        import context_index  # type: ignore[import-not-found]
        index_res = context_index.index(repo_r)

    mcp_cfg: Optional[Dict[str, Any]] = None
    if install_mcp:
        mcp_cfg = setup_hooks.generate_mcp_config(
            client=chosen[0] if chosen[0] in ("claude", "cursor", "gemini", "codex") else "generic",
            skills_dir=primary_skills_dir,
            profile=mcp_profile,
            ae_bin=cli_target if install_cli else None,
        )
        if not dry_run and "gemini" in chosen:
            gemini_mcp_path = h / ".gemini" / "config" / "mcp_config.json"
            setup_hooks.write_mcp_config(
                gemini_mcp_path,
                mcp_cfg["mcpServers"]["agent-efficiency"],
            )
            mcp_cfg["written_file"] = str(gemini_mcp_path)

    ignore_res: Optional[Dict[str, Any]] = None
    if setup_ignore_files:
        ignore_res = setup_hooks.manage_ide_ignore_files(repo_r, dry_run=dry_run)

    return {
        "dry_run": dry_run,
        "profile": profile,
        "runtimes": chosen,
        "repo": str(repo_r),
        "is_git_repo": is_git,
        "cli_bin": str(cli_target) if install_cli else None,
        "installs": installed_results,
        "runtime_hooks": hooks_results,
        "git_hooks": git_hooks_res,
        "ide_ignore_files": ignore_res,
        "index": index_res,
        "mcp_config": mcp_cfg,
    }


def _box_row(text: str, width: int = 62) -> str:
    clipped = text if len(text) <= width else (text[: max(1, width - 1)] + "…")
    return f"│{clipped:<{width}}│"


def format_init_summary(res: Dict[str, Any]) -> str:
    mode_tag = " [DRY-RUN]" if res["dry_run"] else ""
    rts = ", ".join(res["runtimes"])
    lines = [
        "┌──────────────────────────────────────────────────────────────┐",
        _box_row(f"  AgentEfficiency Init Complete{mode_tag}"),
        "├──────────────────────────────────────────────────────────────┤",
        _box_row(f"  Runtimes : {rts}"),
        _box_row(f"  Profile  : {res['profile']}"),
    ]
    if res.get("cli_bin"):
        lines.append(_box_row(f"  CLI      : {res['cli_bin']}"))
    if res.get("runtime_hooks"):
        for h in res["runtime_hooks"]:
            if h["client"] == "gemini-gate":
                lines.append(_box_row("  Hooks    : gemini-gate (enforce ae_gate.py)"))
            else:
                mode_s = "enforce (ae_gate)" if h.get("enforce") else ("opt-in auto-wrap" if h["auto_wrap"] else "safe hint-only")
                lines.append(_box_row(f"  Hooks    : {h['client']} ({mode_s}, SessionStart=ae resume)"))
    if res.get("index"):
        idx = res["index"]
        lines.append(_box_row(f"  Indexed  : {idx.get('indexed', 0)} files, {idx.get('symbols', 0)} symbols"))
    if res.get("mcp_config"):
        lines.append(_box_row(f"  MCP      : profile={res['mcp_config']['profile']} (lean schema)"))
    if res.get("ide_ignore_files"):
        ign_names = ", ".join(a["file"] for a in res["ide_ignore_files"].get("actions", []))
        lines.append(_box_row(f"  Ignores  : {ign_names}"))
    lines.extend([
        "├──────────────────────────────────────────────────────────────┤",
        _box_row("  Try right now:"),
        _box_row("    ae audit                  See your real IDE token waste"),
        _box_row("    ae doctor                 Check bloat & top-10 skills"),
        _box_row("    ae install-status         Verify active hooks/rules/MCP"),
        _box_row("    ae savings --statusline   Live savings counter"),
        "└──────────────────────────────────────────────────────────────┘",
    ])
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(description="1-command AgentEfficiency setup: auto-detect IDEs, install skills/CLI/rules, optional hooks & lean MCP.")
    ap.add_argument("repo", nargs="?", type=Path, default=Path.cwd(), help="Target repository directory (defaults to cwd)")
    ap.add_argument("--runtime", action="append", default=None, help="Explicit runtime(s) (comma-separated or repeatable): claude,gemini,codex,cursor,opencode,windsurf,copilot,agents,all")
    ap.add_argument("--profile", choices=sorted(installer.SKILL_PROFILES.keys()), default="ide", help="Skill bundle: 'ide' (2 core skills, default) or 'full' (adds pipeline prompt-cache-manager)")
    ap.add_argument("--hooks", action="store_true", help="Write non-destructive runtime hooks (SessionStart, PostToolUse, PreCompact, Stop + safe hint-only PreToolUse)")
    ap.add_argument("--auto-wrap", action="store_true", help="Opt-in: enable PreToolUse shell rewrite for simple pipe-free test/build commands (implies --hooks)")
    ap.add_argument("--enforce", action="store_true", help="Deterministic v2.0 enforcement: install MCP (--profile core), PreToolUse gate hook (ae_gate.py), and hard workflow rules")
    ap.add_argument("--git-hooks", action="store_true", help="Install worktree-aware Git post-commit/checkout/merge auto-reindex hooks")
    ap.add_argument("--mcp", action="store_true", help="Install standalone MCP server and print lean `--profile core` config")
    ap.add_argument("--no-mcp", action="store_true", help="Skip MCP config (0 always-on schema tokens; ideal with --enforce for CLI-only mode)")
    ap.add_argument("--mcp-profile", choices=["core", "ide", "full"], default="core", help="MCP tool profile when --mcp is set (default: core = 8 tools)")
    ap.add_argument("--ignore-files", action="store_true", help="Idempotently add lockfile/build/dump exclusions to .geminiignore, .claudeignore & .cursorignore")
    ap.add_argument("--no-ignore-files", action="store_true", help="Skip writing IDE ignore files during --enforce")
    ap.add_argument("--no-cli", action="store_true", help="Skip installing ~/.local/bin/ae")
    ap.add_argument("--no-rules", action="store_true", help="Skip merging 6-line workflow rules into CLAUDE.md/GEMINI.md/AGENTS.md/Cursor .mdc")
    ap.add_argument("--no-index", action="store_true", help="Skip building initial repository index")
    ap.add_argument("--home", type=Path, default=None, help="Override home directory (useful for isolated testing)")
    ap.add_argument("--dry-run", action="store_true", help="Preview all actions without modifying files")
    ap.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")
    args = ap.parse_args(argv)

    res = run_init(
        args.repo,
        runtimes=args.runtime,
        profile=args.profile,
        home=args.home,
        install_cli=not args.no_cli,
        install_rules=not args.no_rules,
        install_mcp=args.mcp,
        no_mcp=args.no_mcp,
        mcp_profile=args.mcp_profile,
        setup_runtime_hooks=args.hooks,
        auto_wrap=args.auto_wrap,
        enforce=args.enforce,
        setup_ignore_files=(False if args.no_ignore_files else (True if args.ignore_files else None)),
        setup_git_hooks=args.git_hooks,
        run_index=not args.no_index,
        dry_run=args.dry_run,
    )
    if args.as_json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(format_init_summary(res))
        if res.get("mcp_config"):
            print("\nMCP Server Config (paste into your client settings):")
            print(json.dumps({"mcpServers": res["mcp_config"]["mcpServers"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
