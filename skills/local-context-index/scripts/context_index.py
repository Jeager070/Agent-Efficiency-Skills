#!/usr/bin/env python3
"""AgentEfficiency — Local Context Index CLI entrypoint & public API facade."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _ae_core import configure_utf8_stdio, estimate_tokens, normalize_rel_path, redact_secrets  # noqa: E402, F401
from compact_run import compress_command_output, run_compact  # noqa: E402, F401
from idx_db import SCHEMA_VERSION, assert_not_symlink_artifact, build_project_map, db_open, status  # noqa: E402, F401
from idx_ignore import DEFAULT_MAP_BUDGET_TOKENS, is_ignored, load_gitignore_rules, load_repo_config  # noqa: E402, F401
from idx_indexer import index, run_watch  # noqa: E402, F401
from idx_search import (  # noqa: E402, F401
    call_graph,
    file_deps,
    find_refs,
    format_compact_callgraph as _format_compact_callgraph,
    format_compact_deps as _format_compact_deps,
    format_compact_search as _format_compact_search,
    git_changed,
    list_symbols,
    search,
)
from idx_slice import (  # noqa: E402, F401
    context_pack,
    diff_pack,
    file_outline,
    format_compact_diff_pack as _format_compact_diff_pack,
    format_compact_inspect as _format_compact_inspect,
    format_compact_multi_slice as _format_compact_multi_slice,
    format_compact_pack as _format_compact_pack,
    inspect_query,
    slice_file,
    slice_many,
)
from idx_trace import (  # noqa: E402, F401
    find_affected_tests,
    format_compact_tests_for as _format_compact_tests_for,
    format_compact_trace_pack as _format_compact_trace_pack,
    parse_stacktrace_frames,
    trace_pack,
)


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="AgentEfficiency incremental repository indexer, call-graph & token-budgeted retriever.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("index", help="Build or incrementally update the local index and PROJECT_MAP.md")
    p.add_argument("repo", type=Path)
    p.add_argument("--force", action="store_true")
    p.add_argument("--map-budget-tokens", type=int, default=None)
    p.add_argument("--no-gitignore", action="store_true")
    p.add_argument("--no-git-exclude", action="store_true", help="Do not auto-add .agent-index/ to .git/info/exclude")
    p.add_argument("--quiet", action="store_true", help="Suppress stdout summary")
    p.add_argument("--hook-format", choices=["none", "gemini", "claude"], default="none", help="Emit hook-compatible JSON on stdout")

    p = sub.add_parser("status", help="Show index stats and optional staleness check")
    p.add_argument("repo", type=Path)
    p.add_argument("--check-stale", action="store_true")

    p = sub.add_parser("map", help="Print compact PROJECT_MAP.md (indexes first if missing)")
    p.add_argument("repo", type=Path)
    p.add_argument("--max-tokens", type=int, default=None)
    p.add_argument("--scope", default=None, help="Filter map to a monorepo sub-directory (e.g. packages/web)")

    p = sub.add_parser("search", help="Hybrid FTS5 BM25 + symbol + path search")
    p.add_argument("repo", type=Path)
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=8)
    p.add_argument("--lang", default=None)
    p.add_argument("--path-prefix", default=None)
    p.add_argument("--max-tokens", type=int, default=None)
    p.add_argument("--format", choices=["json", "compact"], default="json")

    p = sub.add_parser("inspect", help="1-turn Search + Outline + Top-Symbol Slices within token budget")
    p.add_argument("repo", type=Path)
    p.add_argument("query")
    p.add_argument("--max-tokens", type=int, default=1600)
    p.add_argument("--lang", default=None)
    p.add_argument("--path-prefix", default=None)
    p.add_argument("--format", choices=["json", "compact"], default="compact")

    p = sub.add_parser("symbols", help="Search extracted symbols across languages")
    p.add_argument("repo", type=Path)
    p.add_argument("pattern", nargs="?", default="")
    p.add_argument("--path", default=None)
    p.add_argument("--kind", default=None)
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--format", choices=["json", "compact"], default="json")

    p = sub.add_parser("outline", help="Show structural file outline without implementation body")
    p.add_argument("repo", type=Path)
    p.add_argument("path")
    p.add_argument("--filter", dest="pattern", default=None, help="Filter symbols by substring")
    p.add_argument("--max-tokens", type=int, default=None, help="Cap outline output tokens")
    p.add_argument("--format", choices=["json", "compact"], default="json")

    p = sub.add_parser("slice", help="Read 1 or more symbol bodies or line ranges from disk (`a.py:foo b.py:10-40`)")
    p.add_argument("repo", type=Path)
    p.add_argument("paths", nargs="+", help="One or more targets: `path`, `path:start-end`, `path:Symbol`, `path:Class.method`")
    p.add_argument("--start", type=int, default=None)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("--symbol", default=None)
    p.add_argument("--context", type=int, default=2)
    p.add_argument("--max-tokens", type=int, default=None)
    p.add_argument("--with-header", action="store_true", help="Prepend compact file imports, module constants & enclosing class signature")
    p.add_argument("--format", choices=["json", "compact"], default="compact")

    p = sub.add_parser("refs", help="Find importers and code references to a symbol or path")
    p.add_argument("repo", type=Path)
    p.add_argument("target")
    p.add_argument("--limit", type=int, default=25)
    p.add_argument("--format", choices=["json", "compact"], default="json")

    p = sub.add_parser("deps", help="Show outgoing imports and incoming blast-radius dependents")
    p.add_argument("repo", type=Path)
    p.add_argument("path")
    p.add_argument("--depth", type=int, default=1)
    p.add_argument("--format", choices=["json", "compact"], default="json")

    p = sub.add_parser("callgraph", help="Show symbol-level callers and callees across the repository")
    p.add_argument("repo", type=Path)
    p.add_argument("symbol")
    p.add_argument("--direction", choices=["both", "callers", "callees"], default="both")
    p.add_argument("--depth", type=int, default=2)
    p.add_argument("--limit", type=int, default=40)
    p.add_argument("--lsp", action="store_true", help="Use installed local LSP server (tsserver/pyright/rust-analyzer/gopls) for type-checked callers when available")
    p.add_argument("--format", choices=["compact", "json"], default="compact")

    p = sub.add_parser("changed", help="Show git-changed files and their indexed symbols")
    p.add_argument("repo", type=Path)
    p.add_argument("--base", default="HEAD")

    p = sub.add_parser("pack", help="Build a strictly token-budgeted context bundle for a task")
    p.add_argument("repo", type=Path)
    p.add_argument("query")
    p.add_argument("--budget-tokens", type=int, default=2500)
    p.add_argument("--include-map", action="store_true")
    p.add_argument("--files", default="")
    p.add_argument("--format", choices=["md", "json"], default="md")

    p = sub.add_parser("diff-pack", help="Build a strictly token-budgeted diff + affected symbols + callers bundle")
    p.add_argument("repo", type=Path)
    p.add_argument("--base", default="HEAD")
    p.add_argument("--budget-tokens", type=int, default=2500)
    p.add_argument("--format", choices=["md", "json"], default="md")

    p = sub.add_parser("trace-pack", help="Parse stacktrace text/file/stdin and pack in-repo failing function slices")
    p.add_argument("repo", type=Path)
    p.add_argument("--file", dest="trace_file", type=Path, default=None, help="Read stacktrace from file (default: stdin)")
    p.add_argument("--text", dest="trace_text", default=None, help="Inline stacktrace text")
    p.add_argument("--budget-tokens", type=int, default=1800)
    p.add_argument("--max-frames", type=int, default=6)
    p.add_argument("--context", type=int, default=3)
    p.add_argument("--format", choices=["md", "json"], default="md")

    p = sub.add_parser("tests-for", help="Find minimal affected test files for changed or explicit source paths")
    p.add_argument("repo", type=Path)
    p.add_argument("paths", nargs="*", help="Optional explicit file paths (defaults to git changed files)")
    p.add_argument("--base", default="HEAD")
    p.add_argument("--depth", type=int, default=2)
    p.add_argument("--max-tests", type=int, default=15)
    p.add_argument("--format", choices=["compact", "json", "cmd"], default="compact")

    p = sub.add_parser("run", help="Execute a test/build command, compress output, and auto-attach failing trace code slices")
    p.add_argument("repo", type=Path)
    p.add_argument("--budget-tokens", type=int, default=800)
    p.add_argument("--timeout", type=int, default=120)
    p.add_argument("--shell", dest="shell_cmd", default=None)
    p.add_argument("--no-trace-slices", action="store_true", help="Disable auto-attaching in-repo stacktrace slices on failure")
    p.add_argument("--trace-budget-tokens", type=int, default=None, help="Token budget for failure trace slices")
    p.add_argument("--verbose", action="store_true", help="Wider pre-error context, higher warning retention & larger default budget")
    p.add_argument("--format", choices=["compact", "json"], default="compact")
    p.add_argument("command", nargs=argparse.REMAINDER)

    p = sub.add_parser("show", help="Show indexed file content (prefer `outline` or `slice`)")
    p.add_argument("repo", type=Path)
    p.add_argument("path")
    p.add_argument("--start", type=int, default=None)
    p.add_argument("--end", type=int, default=None)

    p = sub.add_parser("watch", help="Watch repository with debounce and incremental re-indexing")
    p.add_argument("repo", type=Path)
    p.add_argument("--debounce", type=float, default=0.5)
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_utf8_stdio()
    args = _build_parser().parse_args(argv)
    repo = args.repo.resolve()

    if args.cmd == "index":
        res = index(
            repo,
            force=args.force,
            map_budget_tokens=args.map_budget_tokens,
            use_gitignore=(False if args.no_gitignore else None),
            auto_git_exclude=(False if args.no_git_exclude else None),
        )
        if args.hook_format in ("gemini", "claude"):
            print("{}")
        elif not args.quiet:
            print(json.dumps(res, indent=2))
    elif args.cmd == "status":
        print(json.dumps(status(repo, check_stale=args.check_stale), indent=2))
    elif args.cmd == "map":
        mp = repo / ".agent-index" / "PROJECT_MAP.md"
        assert_not_symlink_artifact(mp, repo)
        if not mp.exists():
            index(repo, map_budget_tokens=args.max_tokens)
        if args.max_tokens is not None or args.scope:
            db, _ = db_open(repo, read_only=True)
            print(build_project_map(repo, db, budget_tokens=(args.max_tokens or DEFAULT_MAP_BUDGET_TOKENS), scope=args.scope), end="")
            db.close()
        else:
            print(mp.read_text(encoding="utf-8"), end="")
    elif args.cmd == "search":
        hits = search(repo, args.query, limit=args.limit, lang=args.lang, path_prefix=args.path_prefix, max_tokens=args.max_tokens)
        print(_format_compact_search(hits) if args.format == "compact" else json.dumps(hits, indent=2, ensure_ascii=False))
    elif args.cmd == "inspect":
        res = inspect_query(repo, args.query, max_tokens=args.max_tokens, lang=args.lang, path_prefix=args.path_prefix)
        print(_format_compact_inspect(res) if args.format == "compact" else json.dumps(res, indent=2, ensure_ascii=False))
    elif args.cmd == "symbols":
        syms = list_symbols(repo, args.pattern, path_filter=args.path, kind_filter=args.kind, limit=args.limit)
        if args.format == "compact":
            for s in syms:
                print(f"{s['path']}:L{s['line']}-{s['end_line']} [{s['kind']}] {s['signature']}")
        else:
            print(json.dumps(syms, indent=2, ensure_ascii=False))
    elif args.cmd == "outline":
        ol = file_outline(repo, args.path, pattern=args.pattern, max_tokens=args.max_tokens)
        if args.format == "compact":
            print(f"{ol['path']} ({ol['lines']}L, ~{ol['full_file_tokens_est']} tok → outline ~{ol['outline_tokens_est']} tok, -{ol['token_savings_pct']}%)")
            print(f"Summary: {ol['summary']}")
            if ol["imports"]:
                print(f"Imports: {', '.join(ol['imports'][:15])}")
            for s in ol["symbols"]:
                doc = f" — {s['doc']}" if s["doc"] else ""
                print(f"  L{s['lines']} [{s['kind']}] {s['signature']}{doc}")
            if ol.get("truncated"):
                print(f"... [showing {ol.get('shown_symbols', len(ol['symbols']))}/{ol.get('total_symbols', '?')} symbols; use --filter <pattern> to narrow]")
        else:
            print(json.dumps(ol, indent=2, ensure_ascii=False))
    elif args.cmd == "slice":
        if len(args.paths) == 1:
            sl = slice_file(
                repo,
                args.paths[0],
                start=args.start,
                end=args.end,
                symbol=args.symbol,
                context=args.context,
                max_tokens=args.max_tokens,
                with_header=args.with_header,
            )
            if args.format == "compact":
                stale = " [INDEX STALE — live disk read]" if sl["index_stale"] else ""
                print(f"# {sl['path']} L{sl['start_line']}-{sl['end_line']}/{sl['total_lines']} (~{sl['slice_tokens_est']} tok, -{sl['token_savings_pct']}% vs full){stale}\n{sl['text']}")
            else:
                print(json.dumps(sl, indent=2, ensure_ascii=False))
        else:
            ms = slice_many(repo, args.paths, context=args.context, max_tokens=args.max_tokens, with_header=args.with_header)
            print(_format_compact_multi_slice(ms) if args.format == "compact" else json.dumps(ms, indent=2, ensure_ascii=False))
    elif args.cmd == "refs":
        res = find_refs(repo, args.target, limit=args.limit)
        if args.format == "compact":
            print(f"Target: {res['target']} ({res['reference_files_count']} files)")
            for imp in res["importers"]:
                print(f"  [import] {imp['src_path']} -> {imp['dst_raw']}")
            for occ in res["occurrences"]:
                print(f"  {occ['path']}:{occ['line']}  {occ['text']}")
        else:
            print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.cmd == "deps":
        res = file_deps(repo, args.path, depth=args.depth)
        print(_format_compact_deps(res) if args.format == "compact" else json.dumps(res, indent=2, ensure_ascii=False))
    elif args.cmd == "callgraph":
        cg = call_graph(repo, args.symbol, direction=args.direction, depth=args.depth, limit=args.limit, use_lsp=args.lsp)
        print(_format_compact_callgraph(cg) if args.format == "compact" else json.dumps(cg, indent=2, ensure_ascii=False))
    elif args.cmd == "changed":
        print(json.dumps(git_changed(repo, base=args.base), indent=2, ensure_ascii=False))
    elif args.cmd == "pack":
        pk = context_pack(repo, args.query, budget_tokens=args.budget_tokens, include_map=args.include_map, explicit_files=[x.strip() for x in args.files.split(",") if x.strip()])
        print(_format_compact_pack(pk) if args.format == "md" else json.dumps(pk, indent=2, ensure_ascii=False))
    elif args.cmd == "diff-pack":
        dp = diff_pack(repo, base=args.base, budget_tokens=args.budget_tokens)
        print(_format_compact_diff_pack(dp) if args.format == "md" else json.dumps(dp, indent=2, ensure_ascii=False))
    elif args.cmd == "trace-pack":
        if args.trace_text is not None:
            raw_trace = args.trace_text
        elif args.trace_file is not None:
            raw_trace = args.trace_file.read_text(encoding="utf-8", errors="replace")
        elif not sys.stdin.isatty():
            raw_trace = sys.stdin.read()
        else:
            raise SystemExit("Provide `--text '...'`, `--file <log>`, or pipe stacktrace via stdin.")
        tp = trace_pack(repo, raw_trace, budget_tokens=args.budget_tokens, max_frames=args.max_frames, context=args.context)
        print(_format_compact_trace_pack(tp) if args.format == "md" else json.dumps(tp, indent=2, ensure_ascii=False))
    elif args.cmd == "tests-for":
        tf = find_affected_tests(repo, args.paths, base=args.base, depth=args.depth, max_tests=args.max_tests)
        if args.format == "json":
            print(json.dumps(tf, indent=2, ensure_ascii=False))
        elif args.format == "cmd":
            print(tf.get("suggested_command") or " ".join(a["path"] for a in tf.get("affected_tests", [])))
        else:
            print(_format_compact_tests_for(tf))
    elif args.cmd == "run":
        cmd_argv = list(args.command)
        if cmd_argv and cmd_argv[0] == "--":
            cmd_argv = cmd_argv[1:]
        run_kw = dict(
            budget_tokens=args.budget_tokens,
            timeout=args.timeout,
            include_trace_slices=not args.no_trace_slices,
            trace_budget_tokens=args.trace_budget_tokens,
            verbose=args.verbose,
        )
        if args.shell_cmd:
            res = run_compact(repo, args.shell_cmd, shell=True, **run_kw)
        elif cmd_argv:
            res = run_compact(repo, cmd_argv, shell=False, **run_kw)
        else:
            raise SystemExit("Provide either `--shell '<cmd>'` or `-- <cmd> [args...]`.")
        if args.format == "json":
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            log_note = f" | full_log={res['full_log']}" if res.get("full_log") else ""
            print(f"$ {res['cmd']} -> exit {res['exit_code']} ({res['duration_ms']}ms, ~{res['raw_tokens_est']} -> ~{res['compact_tokens_est']} tok, -{res['token_savings_pct']}%){log_note}\n{res['output']}")
            if res.get("trace_slices_md"):
                print(f"\n{res['trace_slices_md']}")
        return int(res["exit_code"])
    elif args.cmd == "show":
        rel = normalize_rel_path(args.path)
        if args.start is not None or args.end is not None:
            print(slice_file(repo, rel, start=args.start, end=args.end)["text"])
        else:
            db, _ = db_open(repo, read_only=True)
            row = db.execute("SELECT content FROM files WHERE path=?", (rel,)).fetchone()
            db.close()
            if not row:
                raise SystemExit("File not indexed; reindex or check path.")
            print(redact_secrets(row[0]))
    elif args.cmd == "watch":
        run_watch(repo, debounce=args.debounce)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
