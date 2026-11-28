#!/usr/bin/env python3
"""`ae` — Short global CLI wrapper for AgentEfficiency Skills.

Defaults `<repo>` to the current working directory (override with `-C <dir>` / `--repo <dir>`):
  ae init [--hooks] [--auto-wrap] [--mcp]
  ae audit [--limit 10] [--format card|compact|json]
  ae doctor [--repo-only] [--format card|compact|json]
  ae savings [--days 7] [--statusline]
  ae index [--force]
  ae search "<query>"
  ae slice a.py:foo b.py:10-40 --max-tokens 1200
  ae diff-pack [--base HEAD]
  ae trace-pack [--file err.log]
  ae tests-for [paths...]
  ae run -- pytest -q
  ae checkpoint [--note "..."]
  ae brief
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

AE_VERSION = "2.1.1"
_BAKED_SKILLS_DIR = ""


def _resolve_skills_dir() -> Path:
    candidates: List[Path] = []
    env_dir = os.getenv("AGENT_EFFICIENCY_SKILLS_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    if _BAKED_SKILLS_DIR:
        candidates.append(Path(_BAKED_SKILLS_DIR).expanduser())
    here = Path(__file__).resolve()
    home = Path.home()
    parent_root = here.parents[1] if len(here.parents) > 1 else here.parent
    candidates.extend([
        parent_root / "skills",
        parent_root / "agent_efficiency" / "_bundle" / "skills",
        home / ".gemini" / "config" / "skills",
        home / ".claude" / "skills",
        home / ".codex" / "skills",
        home / ".cursor" / "skills",
        home / ".config" / "opencode" / "skills",
        home / ".codeium" / "windsurf" / "skills",
        home / ".agents" / "skills",
    ])
    for cand in candidates:
        if (cand / "local-context-index" / "scripts" / "context_index.py").is_file():
            return cand
    raise SystemExit(
        "AgentEfficiency skills not found. Install via `python3 scripts/install.py --runtime claude --profile ide --install-cli --install-rules --force` "
        "or set AGENT_EFFICIENCY_SKILLS_DIR."
    )


def _resolve_scripts_dir(required_file: Optional[str] = None) -> Optional[Path]:
    here = Path(__file__).resolve()
    parent_root = here.parents[1] if len(here.parents) > 1 else here.parent
    cands = (
        here.parent,
        here.parent.parent / "share" / "agent-efficiency" / "hooks",
        parent_root / "scripts",
        parent_root / "agent_efficiency" / "_bundle" / "scripts",
        Path.home() / ".agent-efficiency" / "hooks",
    )
    for cand in cands:
        if required_file:
            if (cand / required_file).is_file():
                return cand
        elif (cand / "pretool_hook.py").is_file() or (cand / "ae_init.py").is_file() or (cand / "ae_manage.py").is_file():
            return cand
    return None


def _resolve_mcp_dir() -> Optional[Path]:
    here = Path(__file__).resolve()
    parent_root = here.parents[1] if len(here.parents) > 1 else here.parent
    cands = (
        here.parent.parent / "mcp",
        parent_root / "mcp",
        parent_root / "agent_efficiency" / "_bundle" / "mcp",
        Path.home() / ".agent-efficiency" / "mcp",
    )
    for cand in cands:
        if (cand / "server.py").is_file():
            return cand
    return None


def _usage() -> str:
    return (
        f"ae {AE_VERSION} — AgentEfficiency CLI (defaults <repo> to cwd; override with `-C <dir>`)\n\n"
        "Onboarding, Diagnostics & Telemetry:\n"
        "  ae init [--hooks] [--auto-wrap] [--mcp] 1-command IDE setup (auto-detects clients)\n"
        "  ae mcp [--profile core|ide|full]        Run built-in MCP stdio server (default: core)\n"
        "  ae install-status [--format card|json]  Show active skills, rules, hooks & MCP setup\n"
        "  ae uninstall [--dry-run] [--purge-repo-state]  Cleanly remove rules, hooks, skills & CLI\n"
        "  ae audit [--limit 6 --format card]      Visual IDE transcript audit (waste, $, trend)\n"
        "  ae doctor [--prune] [--apply]           Audit bloat, top-10 skills, cache-busters & prune\n"
        "  ae savings [--days 7] [--statusline]    Show recorded token & USD savings receipt\n"
        "  ae rules-snippet                        Print workflow rules snippet\n"
        "\nContext Index:\n"
        "  ae index [--force]                      Incrementally index repo & update PROJECT_MAP.md\n"
        "  ae status [--check-stale | --setup]     Index stats (or pass `--setup` for install status)\n"
        "  ae map [--max-tokens N]                 Print compact PROJECT_MAP.md\n"
        "  ae inspect <query> [--max-tokens 1600]  1-turn search + outline + top symbol slices\n"
        "  ae search <query> [flags]               FTS5 + identifier-split search (compact default)\n"
        "  ae symbols [pattern] [flags]            List/search extracted symbols\n"
        "  ae outline <path>                       File outline without implementation bodies\n"
        "  ae slice <target...> [--with-header]    Slice 1+ targets (`a.py:foo b.py:10-40`)\n"
        "  ae deps <path> [--depth 2]              Import blast radius (compact default)\n"
        "  ae callgraph <symbol> [--depth 2]       Symbol-level callers/callees\n"
        "  ae refs <target>                        Find importers and references\n"
        "  ae changed [--base HEAD]                Git-changed files + symbols\n"
        "  ae pack <query> [--budget-tokens N]     Token-budgeted context bundle\n"
        "  ae diff-pack [--base HEAD]              Token-budgeted diff + symbols + callers\n"
        "  ae trace-pack [--file log | --text ..]  Stacktrace -> in-repo failing function slices\n"
        "  ae tests-for [paths...] [--format cmd]  Find minimal affected test files\n"
        "  ae run [--verbose] -- <cmd...>          Run cmd, compress log, keep warnings & trace\n"
        "\nState, Handoff, Routing & Cache:\n"
        "  ae resume [--max-tokens 1400]           1-call new-window resume (auto-index + map + git + brief)\n"
        "  ae session-start [--readonly]           Alias for `ae resume` (pass `--readonly` to skip auto-index)\n"
        "  ae brief [--max-tokens 1200]            1-call state/checkpoint brief with SHA drift check\n"
        "  ae checkpoint [--note '...']            Zero-friction auto-checkpoint\n"
        "  ae handoff --summary '...' --next '..'  Prepare zero-reexploration HANDOFF.md\n"
        "  ae state <subcmd...>                    Pass through to agent_state.py\n"
        "  ae route <subcmd...>                    Pass through to route_task.py\n"
        "  ae cache <subcmd...>                    Pass through to prompt_cache.py\n"
        "  ae hook pretool [flags]                 Run PreToolUse/BeforeTool hook handler\n"
    )


def _split_global_flags(argv: Sequence[str]) -> Tuple[Path, bool, List[str]]:
    repo = Path.cwd()
    explicit_repo = False
    i = 0
    args = list(argv)
    while i < len(args):
        tok = args[i]
        if tok in ("-C", "--repo") and i + 1 < len(args):
            repo = Path(args[i + 1]).expanduser().resolve()
            explicit_repo = True
            i += 2
        elif tok.startswith("--repo="):
            repo = Path(tok.split("=", 1)[1]).expanduser().resolve()
            explicit_repo = True
            i += 1
        else:
            break
    return repo, explicit_repo, args[i:]


def _has_flag(rest: Sequence[str], flag: str) -> bool:
    return any(t == flag or t.startswith(flag + "=") for t in rest)


def _maybe_insert_repo(rest: List[str], repo: Path, explicit_repo: bool, allow_positional_dir: bool) -> List[str]:
    if not explicit_repo and allow_positional_dir and rest and not rest[0].startswith("-"):
        cand = Path(rest[0]).expanduser()
        if cand.is_dir():
            return rest
    return [str(repo), *rest]


def _run_savings_cmd(tail: Sequence[str], orch_dir: str) -> int:
    if orch_dir not in sys.path:
        sys.path.insert(0, orch_dir)
    from _ae_core import (  # type: ignore[import-not-found]
        DEFAULT_RATE_PER_1M_USD,
        format_savings_card,
        format_statusline,
        summarize_savings,
    )

    ap = argparse.ArgumentParser(prog="ae savings", description="Show recorded AgentEfficiency token & USD savings.")
    ap.add_argument("--days", type=int, default=7, help="Time window in days (0 = all-time, default: 7)")
    ap.add_argument("--all", dest="all_time", action="store_true", help="Show all-time savings")
    ap.add_argument("--repo-name", default=None, help="Filter by repository basename")
    ap.add_argument("--rate", type=float, default=DEFAULT_RATE_PER_1M_USD, help="Reference input $/1M tokens (default: 3.00)")
    ap.add_argument("--statusline", action="store_true", help="Print 1-line status string for Claude Code statusLine or shell prompt")
    ap.add_argument("--format", choices=["card", "compact", "json"], default="card")
    args = ap.parse_args(tail)

    days = None if (args.all_time or args.days <= 0) else args.days
    summary = summarize_savings(days=days, rate_per_1m_usd=args.rate, repo_filter=args.repo_name)
    if args.statusline:
        print(format_statusline(summary))
    elif args.format == "json":
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    elif args.format == "compact":
        print(format_statusline(summary))
    else:
        print(format_savings_card(summary))
    return 0


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_utf8_stdio()
    raw = list(sys.argv[1:] if argv is None else argv)
    repo, explicit_repo, rest = _split_global_flags(raw)
    if not rest or rest[0] in ("-h", "--help", "help"):
        print(_usage(), end="")
        return 0
    if rest[0] in ("-V", "--version", "version"):
        print(f"ae {AE_VERSION}")
        return 0
    if rest[0] == "rules-snippet":
        print(
            "<!-- agent-efficiency:start -->\n"
            "## Agent Efficiency Workflow (`ae`)\n"
            "- **START OF EVERY NEW CHAT / WINDOW (FIRST CALL):** On repos with ≥15 files (or whenever `.agent-index/` or `.agent-state/` exists), run `ae resume` FIRST before any `find`, `ls`, `grep`, or `read_file`. It loads checkpoints/handoffs, recent git changes, and `PROJECT_MAP.md` (auto-indexing incrementally) in 1 call — do NOT re-explore the repo afterward.\n"
            "- **CODE READING & BATCH READS:** Use `ae_inspect` / `ae search` / `ae outline` and ONE batched `ae_slice` call (`a.py:foo a.py:bar --max-tokens 1200`) instead of sequential mini-reads. Never re-read unchanged files already inspected in the session; state a 1-line reason before widening context.\n"
            "- **TESTS & DEBUGGING:** Wrap ALL build/test commands via `ae run -- <cmd>` (or `ae_run_compact`); run `ae tests-for` first before the full suite; use `ae diff-pack` for reviews and `ae trace-pack` for stacktraces.\n"
            "- **ANTI-TUNNEL-VISION ESCALATION:** If a bug's root cause isn't visible in the slice/log or a fix fails once, state a 1-line reason and widen context via `ae slice --with-header`, `ae run --verbose`, or the archived `full_log`.\n"
            "- **BEFORE COMPACTION / NEW WINDOW / FINISHING MULTI-STEP WORK:** Run `ae checkpoint --note \"<what changed + exact next step>\"` (or `ae handoff`) so the next window resumes in 1 call with zero re-exploration. Never `@import` `.agent-state/*` or `CHECKPOINT.md` in always-on rules (breaks prompt caching).\n"
            "- **SUBAGENT ISOLATION & SESSION RESET:** Delegate broad repo exploration or noisy log triage to a fast/cheap subagent returning a <=10-line summary; start a fresh chat via `ae checkpoint` -> `ae resume` after each milestone or >35 turns.\n"
            "- **DIAGNOSTICS:** Audit real local session waste & always-on overhead read-only via `ae audit` and `ae doctor`.\n"
            "<!-- agent-efficiency:end -->"
        )
        return 0

    cmd, tail = rest[0], rest[1:]

    if cmd == "mcp":
        mcp_dir = _resolve_mcp_dir()
        if mcp_dir is None:
            raise SystemExit("MCP server.py not found. Re-run `ae init` or install the full AgentEfficiency package.")
        if not os.getenv("AGENT_EFFICIENCY_SKILLS_DIR"):
            try:
                os.environ["AGENT_EFFICIENCY_SKILLS_DIR"] = str(_resolve_skills_dir())
            except SystemExit:
                pass
        if not os.getenv("AGENT_EFFICIENCY_MCP_PROFILE") and not _has_flag(tail, "--profile"):
            os.environ["AGENT_EFFICIENCY_MCP_PROFILE"] = "core"
        if str(mcp_dir) not in sys.path:
            sys.path.insert(0, str(mcp_dir))
        import server  # type: ignore[import-not-found]
        return int(server.main(tail))

    if cmd == "init":
        sdir = _resolve_scripts_dir("ae_init.py")
        if sdir is None:
            raise SystemExit("`ae init` requires the full AgentEfficiency package or repository checkout.")
        if str(sdir) not in sys.path:
            sys.path.insert(0, str(sdir))
        import ae_init  # type: ignore[import-not-found]
        forwarded = _maybe_insert_repo(tail, repo, explicit_repo, allow_positional_dir=True) if explicit_repo else tail
        return int(ae_init.main(forwarded))

    if cmd in ("uninstall", "install-status") or (cmd == "status" and "--setup" in tail):
        sdir = _resolve_scripts_dir("ae_manage.py")
        if sdir is None:
            raise SystemExit(f"`ae {cmd}` requires scripts/ae_manage.py (re-run `ae init` or `install.py --install-cli`).")
        if str(sdir) not in sys.path:
            sys.path.insert(0, str(sdir))
        import ae_manage  # type: ignore[import-not-found]
        sub_name = "uninstall" if cmd == "uninstall" else "status"
        clean_tail = [t for t in tail if t != "--setup"]
        forwarded = _maybe_insert_repo(clean_tail, repo, explicit_repo, allow_positional_dir=True)
        return int(ae_manage.main([sub_name, *forwarded]))

    if cmd == "hook":
        if not tail or tail[0] not in ("pretool", "gate"):
            raise SystemExit("Usage: ae hook <pretool|gate> [--client claude|gemini] [--mode hint|rewrite] [--repo <dir>]")
        target_script = "ae_gate.py" if tail[0] == "gate" else "pretool_hook.py"
        sdir = _resolve_scripts_dir(target_script)
        if sdir is None:
            raise SystemExit(f"{target_script} not found. Re-run `ae init` or `install.py --install-cli`.")
        if str(sdir) not in sys.path:
            sys.path.insert(0, str(sdir))
        if tail[0] == "gate":
            import ae_gate  # type: ignore[import-not-found]
            return int(ae_gate.main(tail[1:]))
        import pretool_hook  # type: ignore[import-not-found]
        return int(pretool_hook.main(tail[1:]))

    skills_dir = _resolve_skills_dir()
    ctx_dir = str(skills_dir / "local-context-index" / "scripts")
    orch_dir = str(skills_dir / "adaptive-orchestration-handoff" / "scripts")
    cache_dir = str(skills_dir / "prompt-cache-manager" / "scripts")

    if cmd == "savings":
        return _run_savings_cmd(tail, orch_dir)

    if cmd == "doctor":
        if orch_dir not in sys.path:
            sys.path.insert(0, orch_dir)
        import context_doctor  # type: ignore[import-not-found]
        forwarded_tail = _maybe_insert_repo(tail, repo, explicit_repo, allow_positional_dir=True)
        return int(context_doctor.main(forwarded_tail))

    ctx_no_pos = {"index", "status", "map", "changed", "diff-pack", "watch"}
    ctx_with_pos = {"inspect", "search", "symbols", "outline", "slice", "refs", "deps", "callgraph", "pack", "trace-pack", "tests-for", "show"}
    ctx_compact_default = {"inspect", "search", "symbols", "outline", "refs", "deps"}

    if cmd in ctx_no_pos or cmd in ctx_with_pos or cmd == "run":
        if ctx_dir not in sys.path:
            sys.path.insert(0, ctx_dir)
        import context_index  # type: ignore[import-not-found]

        if cmd == "run":
            forwarded_tail = _maybe_insert_repo(tail, repo, explicit_repo, allow_positional_dir=True)
            return int(context_index.main(["run", *forwarded_tail]))
        forwarded_tail = _maybe_insert_repo(tail, repo, explicit_repo, allow_positional_dir=(cmd in ctx_no_pos))
        if cmd in ctx_compact_default and not _has_flag(forwarded_tail, "--format"):
            forwarded_tail = [*forwarded_tail, "--format", "compact"]
        return int(context_index.main([cmd, *forwarded_tail]))

    if cmd in ("resume", "brief", "session-start", "checkpoint", "handoff", "accept", "complete", "state", "audit"):
        if orch_dir not in sys.path:
            sys.path.insert(0, orch_dir)
        if cmd == "audit":
            import transcript_audit  # type: ignore[import-not-found]
            audit_tail = list(tail)
            if not _has_flag(audit_tail, "--format") and not any(t in ("-h", "--help") for t in audit_tail):
                audit_tail.extend(["--format", "card"])
            return int(transcript_audit.main(audit_tail))
        import agent_state  # type: ignore[import-not-found]
        if cmd == "state":
            if not tail:
                return int(agent_state.main(["--help"]))
            return int(agent_state.main(tail))
        if cmd in ("resume", "session-start"):
            readonly = "--readonly" in tail
            clean_tail = [t for t in tail if t != "--readonly"]
            forwarded_tail = _maybe_insert_repo(clean_tail, repo, explicit_repo, allow_positional_dir=True)
            if not readonly and not _has_flag(forwarded_tail, "--auto-index") and not any(t in ("-h", "--help") for t in forwarded_tail):
                forwarded_tail = [*forwarded_tail, "--auto-index"]
            return int(agent_state.main(["session-start", *forwarded_tail]))
        forwarded_tail = _maybe_insert_repo(tail, repo, explicit_repo, allow_positional_dir=(cmd in ("brief", "checkpoint")))
        return int(agent_state.main([cmd, *forwarded_tail]))

    if cmd == "route":
        if orch_dir not in sys.path:
            sys.path.insert(0, orch_dir)
        import route_task  # type: ignore[import-not-found]
        return int(route_task.main(tail or ["--help"]))

    if cmd == "cache":
        if cache_dir not in sys.path:
            sys.path.insert(0, cache_dir)
        import prompt_cache  # type: ignore[import-not-found]
        return int(prompt_cache.main(tail or ["--help"]))

    raise SystemExit(f"Unknown ae command: {cmd!r}. Run `ae --help` for available commands.")


if __name__ == "__main__":
    raise SystemExit(main())
