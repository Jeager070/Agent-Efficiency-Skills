#!/usr/bin/env python3
"""`ae` — Short global CLI wrapper for AgentEfficiency Skills.

Defaults `<repo>` to the current working directory (override with `-C <dir>` / `--repo <dir>`):
  ae index [--force]
  ae search "<query>"
  ae slice a.py:foo b.py:10-40 --max-tokens 1200
  ae diff-pack [--base HEAD]
  ae trace-pack [--file err.log]
  ae tests-for [paths...]
  ae run -- pytest -q
  ae checkpoint [--note "..."]
  ae brief
  ae audit [--limit 10]
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

AE_VERSION = "1.3.0"
_BAKED_SKILLS_DIR = ""


def _resolve_skills_dir() -> Path:
    candidates: List[Path] = []
    env_dir = os.getenv("AGENT_EFFICIENCY_SKILLS_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    if _BAKED_SKILLS_DIR:
        candidates.append(Path(_BAKED_SKILLS_DIR).expanduser())
    home = Path.home()
    candidates.extend([
        home / ".gemini" / "config" / "skills",
        home / ".claude" / "skills",
        home / ".codex" / "skills",
        home / ".agents" / "skills",
        Path(__file__).resolve().parents[1] / "skills",
    ])
    for cand in candidates:
        if (cand / "local-context-index" / "scripts" / "context_index.py").is_file():
            return cand
    raise SystemExit(
        "AgentEfficiency skills not found. Install via `python3 scripts/install.py --runtime gemini --force --install-cli` "
        "or set AGENT_EFFICIENCY_SKILLS_DIR."
    )


def _usage() -> str:
    return (
        f"ae {AE_VERSION} — AgentEfficiency CLI (defaults <repo> to cwd; override with `-C <dir>`)\n\n"
        "Context Index:\n"
        "  ae index [--force]                     Incrementally index repo & update PROJECT_MAP.md\n"
        "  ae status [--check-stale]              Index stats & staleness check\n"
        "  ae map [--max-tokens N]                Print compact PROJECT_MAP.md\n"
        "  ae search <query> [flags]              FTS5 + identifier-split search (compact default)\n"
        "  ae symbols [pattern] [flags]           List/search extracted symbols\n"
        "  ae outline <path>                      File outline without implementation bodies\n"
        "  ae slice <target...> [--max-tokens N]  Slice 1+ targets (`a.py:foo b.py:10-40`)\n"
        "  ae deps <path> [--depth 2]             Import blast radius (compact default)\n"
        "  ae callgraph <symbol> [--depth 2]      Symbol-level callers/callees\n"
        "  ae refs <target>                       Find importers and references\n"
        "  ae changed [--base HEAD]               Git-changed files + symbols\n"
        "  ae pack <query> [--budget-tokens N]    Token-budgeted context bundle\n"
        "  ae diff-pack [--base HEAD]             Token-budgeted diff + symbols + callers\n"
        "  ae trace-pack [--file log | --text ..] Stacktrace -> in-repo failing function slices\n"
        "  ae tests-for [paths...] [--format cmd] Find minimal affected test files\n"
        "  ae run [flags] -- <cmd...>             Run cmd, compress log & auto-slice stacktrace\n"
        "\nState, Handoff & Telemetry:\n"
        "  ae brief [--max-tokens 1200]           1-call resume brief with drift check\n"
        "  ae session-start                       Brief + index readiness in 1 read-only call\n"
        "  ae checkpoint [--note '...']           Zero-friction auto-checkpoint\n"
        "  ae handoff --summary '...' --next '..' Prepare zero-reexploration HANDOFF.md\n"
        "  ae state <subcmd...>                   Pass through to agent_state.py\n"
        "  ae audit [--limit 6 --source auto]     Audit local IDE transcripts (waste, $, trend)\n"
        "\nRouting & Cache:\n"
        "  ae route <subcmd...>                   Pass through to route_task.py\n"
        "  ae cache <subcmd...>                   Pass through to prompt_cache.py\n"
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


def main(argv: Optional[Sequence[str]] = None) -> int:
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
            "- On repos with ≥15 files, prefer `ae search`, `ae outline`, and multi-target `ae slice a.py:foo b.py:10-40 --max-tokens 1200` over full-file reads (skip index ceremony on tiny <15-file single-file edits).\n"
            "- Wrap noisy test/build commands via `ae run -- <cmd>` (compresses logs by 80–95% and auto-slices failing stacktraces); run `ae tests-for` first to execute only affected tests before the final full suite.\n"
            "- Use `ae diff-pack` for reviews/resumes, `ae trace-pack` for raw stacktraces, and `ae checkpoint` / `ae brief` before compaction or agent handoffs. Never re-read unchanged files already inspected in the session.\n"
            "- Audit real local session waste & trends read-only via `ae audit`.\n"
            "<!-- agent-efficiency:end -->"
        )
        return 0

    cmd, tail = rest[0], rest[1:]
    skills_dir = _resolve_skills_dir()
    ctx_dir = str(skills_dir / "local-context-index" / "scripts")
    orch_dir = str(skills_dir / "adaptive-orchestration-handoff" / "scripts")
    cache_dir = str(skills_dir / "prompt-cache-manager" / "scripts")

    ctx_no_pos = {"index", "status", "map", "changed", "diff-pack", "watch"}
    ctx_with_pos = {"search", "symbols", "outline", "slice", "refs", "deps", "callgraph", "pack", "trace-pack", "tests-for", "show"}
    ctx_compact_default = {"search", "symbols", "outline", "refs", "deps"}

    if cmd in ctx_no_pos or cmd in ctx_with_pos or cmd == "run":
        if ctx_dir not in sys.path:
            sys.path.insert(0, ctx_dir)
        import context_index  # type: ignore[import-not-found]

        if cmd == "run":
            # Support `ae run -- pytest -q`, `ae run --budget-tokens 500 -- pytest`, or `ae run /path/to/repo -- pytest`
            forwarded_tail = _maybe_insert_repo(tail, repo, explicit_repo, allow_positional_dir=True)
            return int(context_index.main(["run", *forwarded_tail]))
        forwarded_tail = _maybe_insert_repo(tail, repo, explicit_repo, allow_positional_dir=(cmd in ctx_no_pos))
        if cmd in ctx_compact_default and not _has_flag(forwarded_tail, "--format"):
            forwarded_tail = [*forwarded_tail, "--format", "compact"]
        return int(context_index.main([cmd, *forwarded_tail]))

    if cmd in ("brief", "session-start", "checkpoint", "handoff", "accept", "complete", "state", "audit"):
        if orch_dir not in sys.path:
            sys.path.insert(0, orch_dir)
        if cmd == "audit":
            import transcript_audit  # type: ignore[import-not-found]
            return int(transcript_audit.main(tail))
        import agent_state  # type: ignore[import-not-found]
        if cmd == "state":
            if not tail:
                return int(agent_state.main(["--help"]))
            return int(agent_state.main(tail))
        forwarded_tail = _maybe_insert_repo(tail, repo, explicit_repo, allow_positional_dir=(cmd in ("brief", "session-start", "checkpoint")))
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
