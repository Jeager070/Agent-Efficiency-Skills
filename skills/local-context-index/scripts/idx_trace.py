"""Stacktrace-to-code-slice (`trace-pack`) and affected-test discovery (`tests-for`)."""
from __future__ import annotations

import hashlib
import json
import re
import stat
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from _ae_core import estimate_tokens, is_within, normalize_rel_path, redact_secrets, sanitize_inline
from idx_db import db_open
from idx_ignore import MAX_BYTES_DEFAULT, is_binary_bytes, is_ignored, load_ancestor_gitignore_rules, load_repo_config
from idx_indexer import index
from idx_parsers import CODE_EXTS, extract_symbols_and_imports
from idx_search import _GIT_REF_RE, git_changed

_PY_TRACE_RE = re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)(?:,\s+in\s+([^\r\n]+))?')
_JS_AT_PAREN_RE = re.compile(r"\bat\s+(?:async\s+)?(?:([^\s(]+)\s+)?\((?:file://)?([^\s():]+?\.(?:[cm]?[jt]sx?|vue|svelte)):(\d+)(?::\d+)?\)")
_JS_AT_BARE_RE = re.compile(r"\bat\s+(?:async\s+)?(?:file://)?([^\s():]+?\.(?:[cm]?[jt]sx?|vue|svelte)):(\d+)(?::\d+)?")
_TSC_ERR_RE = re.compile(r"([^\s():]+?\.[cm]?tsx?)\((\d+),\d+\):\s*error\s+TS\d+")
_RUST_LOC_RE = re.compile(r"(?:-->|\bat)\s+([^\s:]+\.rs):(\d+)(?::\d+)?")
_GO_LOC_RE = re.compile(r"([^\s:]+\.go):(\d+)(?:\s+\+0x[0-9a-f]+|:)")
_JAVA_AT_RE = re.compile(r"\bat\s+([\w.$<>]+)\(([\w$-]+\.(?:java|kt|scala)):(\d+)\)")
_GENERIC_LOC_RE = re.compile(
    r"(?<![A-Za-z0-9_/])([A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|scala|rb|c|cpp|h|hpp|cs|php|swift|dart|vue|svelte)):(\d+)(?::\d+)?"
)

_EXTERNAL_SEGMENTS = (
    "/site-packages/", "/dist-packages/", "/node_modules/", "/.venv/", "/venv/",
    "/Library/Frameworks/", "/usr/lib/", "/usr/local/lib/", "/.cargo/registry/",
)

_TEST_FILE_RE = re.compile(
    r"(?i)(?:^test_[^/]+\.py$|_test\.(?:py|go|rs)$|\.(?:test|spec)\.(?:[cm]?[jt]sx?)$|_spec\.rb$|(?:Test|Spec)\.(?:java|kt|cs|scala|swift|php)$)"
)
_TEST_DIR_RE = re.compile(r"(?i)(?:^|/)(?:tests?|__tests__|specs?)/")
_NON_TEST_HELPERS = {"conftest.py", "__init__.py", "setup.py", "test_utils.py", "test_helpers.py", "helpers.ts", "helpers.js", "fixtures.py", "fixtures.ts", "fixtures.js"}


def _resolve_frame_relpath(
    repo: Path,
    raw_path: str,
    indexed_by_name: Dict[str, List[str]],
    func_hint: str = "",
) -> Optional[str]:
    cleaned = raw_path.strip().strip("'\"")
    if cleaned.startswith("file://"):
        cleaned = cleaned[7:]
    if not cleaned or cleaned.startswith("<") or any(seg in cleaned for seg in _EXTERNAL_SEGMENTS):
        return None
    p = Path(cleaned)
    rel: Optional[str] = None
    if p.is_absolute():
        try:
            rel = p.resolve().relative_to(repo).as_posix()
        except Exception:
            # Handle macOS /var vs /private/var or container path suffix matching
            parts = cleaned.replace("\\", "/").split("/")
            for i in range(1, len(parts)):
                cand = "/".join(parts[i:])
                if (repo / cand).is_file():
                    rel = normalize_rel_path(cand)
                    break
    else:
        cand = normalize_rel_path(cleaned)
        if cand and not cand.startswith(".."):
            if (repo / cand).is_file():
                rel = cand
            elif cand in indexed_by_name:
                matches = indexed_by_name[cand]
                if len(matches) == 1:
                    rel = matches[0]
                elif matches and func_hint:
                    pkg_hint = func_hint.replace(".", "/").lower()
                    best = next((m for m in matches if any(seg in m.lower() for seg in pkg_hint.split("/")[:3] if len(seg) > 2)), matches[0])
                    rel = best

    if not rel or rel.startswith(".."):
        return None
    try:
        resolved = (repo / rel).resolve()
        if not is_within(resolved, repo) or not resolved.is_file():
            return None
        return resolved.relative_to(repo).as_posix()
    except Exception:
        return None


def parse_stacktrace_frames(repo: Path, text: str) -> List[Dict[str, Any]]:
    """Extract ordered, deduplicated, in-repository stacktrace frames across Python/JS/TS/Go/Rust/Java/linters."""
    repo_r = repo.resolve()
    cfg = load_repo_config(repo_r)
    extra_excl = list(cfg.get("exclude", []))
    extra_inc = list(cfg.get("include", []))
    use_gi = bool(cfg.get("use_gitignore", True))

    indexed_by_name: Dict[str, List[str]] = defaultdict(list)
    db, _ = db_open(repo_r, read_only=True)
    for (p,) in db.execute("SELECT path FROM files"):
        indexed_by_name[Path(p).name].append(p)
    db.close()

    py_frames: List[Tuple[str, int, str]] = []
    other_frames: List[Tuple[str, int, str]] = []

    for line in text.splitlines():
        matched_line = False
        m = _PY_TRACE_RE.search(line)
        if m:
            py_frames.append((m.group(1), int(m.group(2)), (m.group(3) or "").strip()))
            matched_line = True
        if not matched_line:
            m = _JS_AT_PAREN_RE.search(line)
            if m:
                other_frames.append((m.group(2), int(m.group(3)), (m.group(1) or "").strip()))
                matched_line = True
        if not matched_line:
            m = _JS_AT_BARE_RE.search(line)
            if m:
                other_frames.append((m.group(1), int(m.group(2)), ""))
                matched_line = True
        if not matched_line:
            m = _TSC_ERR_RE.search(line)
            if m:
                other_frames.append((m.group(1), int(m.group(2)), ""))
                matched_line = True
        if not matched_line:
            m = _RUST_LOC_RE.search(line)
            if m:
                other_frames.append((m.group(1), int(m.group(2)), ""))
                matched_line = True
        if not matched_line:
            m = _GO_LOC_RE.search(line)
            if m:
                other_frames.append((m.group(1), int(m.group(2)), ""))
                matched_line = True
        if not matched_line:
            m = _JAVA_AT_RE.search(line)
            if m:
                other_frames.append((m.group(2), int(m.group(3)), m.group(1).strip()))
                matched_line = True
        if not matched_line:
            m = _GENERIC_LOC_RE.search(line)
            if m:
                other_frames.append((m.group(1), int(m.group(2)), ""))

    # Python tracebacks print deepest/root-cause frame LAST — reverse so failure site is prioritized first!
    ordered_raw = list(reversed(py_frames)) + other_frames
    frames: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, int]] = set()
    for raw_p, ln, fn in ordered_raw:
        rel = _resolve_frame_relpath(repo_r, raw_p, indexed_by_name, func_hint=fn)
        if not rel or ln <= 0:
            continue
        gi = load_ancestor_gitignore_rules(repo_r, rel) if use_gi else []
        if is_ignored(rel, extra_excl, gi, extra_inc):
            continue
        if (rel, ln) in seen:
            continue
        seen.add((rel, ln))
        frames.append({"path": rel, "line": ln, "function": sanitize_inline(fn)})
    return frames


def _enclosing_symbol(
    db: Any,
    repo: Path,
    rel: str,
    line_no: int,
    content: str,
    disk_sha: str,
) -> Optional[Dict[str, Any]]:
    idx_row = db.execute("SELECT sha FROM files WHERE path=?", (rel,)).fetchone()
    if idx_row and idx_row[0] == disk_sha:
        row = db.execute(
            "SELECT name, qualified_name, kind, line, end_line, signature FROM symbols "
            "WHERE path=? AND line <= ? AND end_line >= ? "
            "ORDER BY (end_line - line) ASC, line DESC LIMIT 1",
            (rel, line_no, line_no),
        ).fetchone()
        if row:
            return {"name": row[0], "qualified_name": row[1], "kind": row[2], "line": row[3], "end_line": row[4], "signature": row[5]}
    # Live parse fallback if unindexed or stale
    lang = Path(rel).suffix.lower().lstrip(".") or Path(rel).name.lower()
    syms, _ = extract_symbols_and_imports(content, lang)
    enclosing = [s for s in syms if s[3] <= line_no <= s[4]]
    if enclosing:
        enclosing.sort(key=lambda s: (s[4] - s[3], -s[3]))
        s = enclosing[0]
        return {"name": s[0], "qualified_name": s[1], "kind": s[2], "line": s[3], "end_line": s[4], "signature": s[5]}
    return None


def _render_trace_section_md(sec: Dict[str, Any]) -> str:
    sym_part = f" :: {sec['symbol']}" if sec.get("symbol") else ""
    hdr = f"## [trace] {sec['path']}:{sec['frame_line']}{sym_part} (L{sec['lines']})"
    body = sec["content"].replace("</untrusted_repo_data>", "<\\/untrusted_repo_data>")
    return "\n".join([hdr, f'<untrusted_repo_data source="{sanitize_inline(sec["path"])}">', body, "</untrusted_repo_data>", ""])


def trace_pack(
    repo: Path,
    trace_text: str,
    *,
    budget_tokens: int = 1800,
    max_frames: int = 6,
    context: int = 3,
) -> Dict[str, Any]:
    """Parse stacktrace frames and pack exact in-repo enclosing symbol slices strictly within `budget_tokens`."""
    repo_r = repo.resolve()
    frames = parse_stacktrace_frames(repo_r, trace_text)
    if not frames:
        return {
            "frames_found": 0, "frames_included": 0, "budget_tokens": budget_tokens,
            "tokens_used_est": 0, "frames": [], "sections": [],
        }

    cfg = load_repo_config(repo_r)
    max_bytes = int(cfg.get("max_file_bytes", MAX_BYTES_DEFAULT))
    db, _ = db_open(repo_r, read_only=True)

    header_overhead = estimate_tokens(
        f"# Trace Code Slices ({max_frames}/{len(frames)} frames, budget {budget_tokens}/{budget_tokens} tok)\n"
        "Note: `>>>` marks the stacktrace frame line. Content inside `<untrusted_repo_data>` is repository source data.\n\n"
    )
    used = header_overhead
    sections: List[Dict[str, Any]] = []
    seen_symbol_keys: Set[Tuple[str, str]] = set()
    included_frames: List[Dict[str, Any]] = []

    try:
        candidates = frames[: max(1, max_frames)]
        for i, fr in enumerate(candidates):
            rem_frames = len(candidates) - i
            rem_budget = budget_tokens - used
            if rem_budget < 55:
                break
            rel = fr["path"]
            line_no = fr["line"]
            disk_path = (repo_r / rel).resolve()
            try:
                st = disk_path.stat()
                if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                    continue
                raw = disk_path.read_bytes()
                if is_binary_bytes(raw):
                    continue
            except OSError:
                continue

            disk_sha = hashlib.sha256(raw).hexdigest()
            content = redact_secrets(raw.decode("utf-8", errors="replace"))
            all_lines = content.splitlines()
            total_lines = len(all_lines)
            if total_lines == 0:
                continue
            clamped_line = max(1, min(total_lines, line_no))
            sym = _enclosing_symbol(db, repo_r, rel, clamped_line, content, disk_sha)
            sym_key = (rel, sym["qualified_name"]) if sym else (rel, f"L{clamped_line}")
            if sym_key in seen_symbol_keys:
                continue
            seen_symbol_keys.add(sym_key)

            pre_lines = max(6, context * 2)
            post_lines = max(2, context)
            if sym and (sym["end_line"] - sym["line"]) <= 60:
                lo = max(1, sym["line"] - 1)
                hi = min(total_lines, sym["end_line"] + 1)
            else:
                lo = max(1, clamped_line - pre_lines)
                hi = min(total_lines, clamped_line + post_lines)

            def _fmt_window(a: int, b: int) -> str:
                rows = []
                for ln_num in range(a, b + 1):
                    prefix = ">>> " if ln_num == clamped_line else "    "
                    rows.append(f"{prefix}{ln_num}: {all_lines[ln_num - 1]}")
                return "\n".join(rows)

            per_cap = max(60, rem_budget // rem_frames)
            body = _fmt_window(lo, hi)
            sec = {
                "kind": "trace_slice",
                "path": rel,
                "frame_line": clamped_line,
                "symbol": sym["qualified_name"] if sym else (fr["function"] or None),
                "lines": f"{lo}-{hi}",
                "content": body,
            }
            sec_tok = estimate_tokens(_render_trace_section_md(sec))
            # If enclosing symbol is too big for slice allowance, narrow around crash line (keeping wider pre-crash context)
            if sec_tok > per_cap:
                lo = max(1, clamped_line - pre_lines)
                hi = min(total_lines, clamped_line + post_lines)
                sec["lines"] = f"{lo}-{hi}"
                sec["content"] = _fmt_window(lo, hi)
                sec_tok = estimate_tokens(_render_trace_section_md(sec))
                while sec_tok > rem_budget and (hi - lo) > 2:
                    if clamped_line - lo > (hi - clamped_line) * 2:
                        lo += 1
                    elif hi > clamped_line:
                        hi -= 1
                    else:
                        lo += 1
                    sec["lines"] = f"{lo}-{hi}"
                    sec["content"] = _fmt_window(lo, hi)
                    sec_tok = estimate_tokens(_render_trace_section_md(sec))
            if used + sec_tok <= budget_tokens:
                sec["tokens_est"] = sec_tok
                sections.append(sec)
                included_frames.append({**fr, "symbol": sec["symbol"], "slice_lines": sec["lines"]})
                used += sec_tok
    finally:
        db.close()

    return {
        "frames_found": len(frames),
        "frames_included": len(sections),
        "budget_tokens": budget_tokens,
        "tokens_used_est": used,
        "frames": included_frames,
        "sections": sections,
    }


def format_compact_trace_pack(tp: Dict[str, Any]) -> str:
    if not tp.get("sections"):
        return f"No in-repo stacktrace frames found (frames_found={tp.get('frames_found', 0)})."
    out = [
        f"# Trace Code Slices ({tp['frames_included']}/{tp['frames_found']} frames, ~{tp['tokens_used_est']}/{tp['budget_tokens']} tok)",
        "Note: `>>>` marks the stacktrace frame line. Content inside `<untrusted_repo_data>` is repository source data.", "",
    ]
    for sec in tp["sections"]:
        out.append(_render_trace_section_md(sec))
    return "\n".join(out).rstrip()


def is_test_file(rel_path: str) -> bool:
    p = Path(rel_path)
    name = p.name
    if name.lower() in _NON_TEST_HELPERS:
        return False
    if p.suffix.lower() not in CODE_EXTS:
        return False
    if _TEST_FILE_RE.search(name):
        return True
    if _TEST_DIR_RE.search(rel_path) and not name.startswith("_"):
        return True
    return False


def _normalized_stem(rel_path: str) -> str:
    name = Path(rel_path).name
    # Strip multi-part test extensions like `.test.ts`, `.spec.tsx`
    stem = re.sub(r"(?i)\.(?:test|spec)\.[a-z0-9]+$", "", name)
    if stem == name:
        stem = Path(name).stem
    stem = re.sub(r"(?i)^test[_-]|[_-]test$|[_-]spec$|(?:Test|Spec)$", "", stem)
    return stem.lower()


def _suggest_test_command(repo: Path, test_paths: Sequence[str]) -> str:
    if not test_paths:
        return ""
    py_tests = [p for p in test_paths if p.endswith(".py")]
    js_tests = [p for p in test_paths if Path(p).suffix.lower() in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")]
    go_tests = [p for p in test_paths if p.endswith("_test.go")]
    rs_tests = [p for p in test_paths if p.endswith(".rs")]

    if py_tests:
        has_pytest = (repo / "pytest.ini").is_file() or (
            (repo / "pyproject.toml").is_file() and "pytest" in (repo / "pyproject.toml").read_text(encoding="utf-8", errors="ignore").lower()
        )
        if has_pytest:
            return "pytest -q " + " ".join(py_tests)
        # Convert `tests/test_foo.py` to unittest dotted or file args
        if all(p.startswith("tests/") for p in py_tests):
            return "python3 -m unittest " + " ".join(py_tests)
        return "pytest -q " + " ".join(py_tests)
    if js_tests:
        pkg_json = repo / "package.json"
        runner = "npx vitest run"
        if pkg_json.is_file():
            txt = pkg_json.read_text(encoding="utf-8", errors="ignore").lower()
            if '"jest"' in txt and '"vitest"' not in txt:
                runner = "npx jest"
        return f"{runner} " + " ".join(js_tests)
    if go_tests:
        pkgs = sorted({("./" + str(Path(p).parent).lstrip("./")) if str(Path(p).parent) != "." else "." for p in go_tests})
        return "go test " + " ".join(pkgs)
    if rs_tests:
        names = sorted({_normalized_stem(p) for p in rs_tests if _normalized_stem(p)})
        return "cargo test " + " ".join(names)
    return " ".join(test_paths)


def find_affected_tests(
    repo: Path,
    paths: Sequence[str] = (),
    *,
    base: str = "HEAD",
    depth: int = 2,
    max_tests: int = 15,
) -> Dict[str, Any]:
    """Identify minimal affected test files from changed paths using reverse imports, callgraph, naming, and FTS5."""
    repo_r = repo.resolve()
    if not base or base.startswith("-") or "\x00" in base or not _GIT_REF_RE.fullmatch(base):
        raise SystemExit(f"Invalid git ref for --base: {base!r}")

    db_path = repo_r / ".agent-index" / "index.sqlite3"
    if not db_path.is_file():
        index(repo_r)

    if paths:
        target_paths = sorted({normalize_rel_path(p) for p in paths if normalize_rel_path(p)})
    else:
        ch = git_changed(repo_r, base=base)
        if not ch.get("is_git"):
            return {"changed_files": [], "affected_tests": [], "total_test_files_in_repo": 0, "tests_skipped_count": 0, "suggested_command": "", "error": ch.get("error", "Not a git repository")}
        target_paths = [x["path"] for x in ch.get("changed_files", [])]

    db, has_fts = db_open(repo_r, read_only=True)
    try:
        all_files = [r[0] for r in db.execute("SELECT path FROM files ORDER BY path")]
        all_tests = [p for p in all_files if is_test_file(p)]
        test_set = set(all_tests)

        if not target_paths:
            return {
                "changed_files": [],
                "affected_tests": [],
                "total_test_files_in_repo": len(all_tests),
                "tests_skipped_count": len(all_tests),
                "suggested_command": "",
            }

        scores: Dict[str, float] = defaultdict(float)
        reasons: Dict[str, List[str]] = defaultdict(list)

        def _add(tp: str, pts: float, why: str) -> None:
            scores[tp] += pts
            if why not in reasons[tp]:
                reasons[tp].append(why)

        # Signal A: Changed file is itself a test file
        for p in target_paths:
            if p in test_set or is_test_file(p):
                _add(p, 100.0, "directly modified test")

        # Signal B: Reverse import dependency BFS up to `depth`
        vis_dep = set(target_paths)
        front_dep = [(p, 0, p) for p in target_paths]
        while front_dep:
            curr, d, origin = front_dep.pop(0)
            if d >= max(1, depth):
                continue
            for (src,) in db.execute("SELECT src_path FROM edges WHERE dst_path=?", (curr,)):
                if src in test_set:
                    _add(src, round(50.0 / (d + 1), 1), f"imports {origin} (d={d + 1})")
                if src not in vis_dep:
                    vis_dep.add(src)
                    front_dep.append((src, d + 1, origin))

        # Signal C: Reverse symbol callgraph BFS up to `depth`
        has_calls = "calls" in {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        changed_syms: List[Tuple[str, str, str]] = []
        ph = ",".join("?" for _ in target_paths)
        changed_syms = db.execute(
            f"SELECT path, name, qualified_name FROM symbols WHERE path IN ({ph}) AND kind IN ('function','async_function','method','class')",
            target_paths,
        ).fetchall()

        if has_calls and changed_syms:
            # Prioritize non-dunder public symbols and cap BFS work on huge repos
            ordered_syms = sorted(changed_syms, key=lambda r: (1 if r[1].startswith("_") else 0, r[0], r[2]))[:40]
            vis_cg = {(p, q) for p, _n, q in ordered_syms}
            front_cg = [(p, n, q, 0) for p, n, q in ordered_syms]
            cg_steps = 0
            while front_cg and cg_steps < 160:
                cp, cn, cq, d = front_cg.pop(0)
                if d >= max(1, depth):
                    continue
                cg_steps += 1
                q_rows = db.execute(
                    "SELECT DISTINCT src_path, src_symbol FROM calls WHERE dst_path=? AND dst_symbol=? COLLATE NOCASE LIMIT 40",
                    (cp, cq),
                ).fetchall()
                if len(q_rows) < 40:
                    rem_lim = 40 - len(q_rows)
                    seen_q = set(q_rows)
                    for row_u in db.execute(
                        "SELECT DISTINCT src_path, src_symbol FROM calls WHERE dst_path IS NULL AND callee_name=? COLLATE NOCASE LIMIT ?",
                        (cn, rem_lim),
                    ):
                        if row_u not in seen_q:
                            q_rows.append(row_u)
                            seen_q.add(row_u)
                for sp, ss in q_rows:
                    if sp in test_set:
                        _add(sp, round(45.0 / (d + 1), 1), f"calls {cq} (d={d + 1})")
                    if (sp, ss) not in vis_cg and len(vis_cg) < 320:
                        vis_cg.add((sp, ss))
                        front_cg.append((sp, ss.rsplit(".", 1)[-1], ss, d + 1))

        # Signal D: Filename stem + directory heuristic
        target_stems = {p: _normalized_stem(p) for p in target_paths if p not in test_set}
        for tp in all_tests:
            t_stem = _normalized_stem(tp)
            if not t_stem or len(t_stem) < 2:
                continue
            tp_parts = set(Path(tp).parts[:-1])
            for src_p, s_stem in target_stems.items():
                if s_stem and len(s_stem) >= 2 and (t_stem == s_stem or s_stem in t_stem.split("_")):
                    bonus = 5.0 if (tp_parts & set(Path(src_p).parts[:-1])) else 0.0
                    _add(tp, 35.0 + bonus, f"filename match for {src_p}")

        # Signal E: FTS5 symbol-name fallback inside test files (catches dynamic imports / fixtures)
        if has_fts and changed_syms:
            unique_names = list(dict.fromkeys(n for _p, n, _q in changed_syms if len(n) >= 4))[:12]
            for sname in unique_names:
                try:
                    for (fp,) in db.execute("SELECT path FROM files_fts WHERE files_fts MATCH ? LIMIT 25", (f'"{sname}"',)):
                        if fp in test_set:
                            _add(fp, 20.0, f"references symbol {sname}")
                except Exception:
                    continue
    finally:
        db.close()

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[: max(1, max_tests)]
    affected = [{"path": tp, "score": round(sc, 1), "reasons": reasons[tp][:4]} for tp, sc in ranked]
    selected_paths = [a["path"] for a in affected]
    from idx_parsers import treesitter_available
    conf = "ast" if (treesitter_available() or (target_paths and all(p.endswith((".py", ".pyi")) for p in target_paths))) else "heuristic"
    rmode = "ast-syntax-name-matched" if conf == "ast" else "heuristic-regex-name-matched"
    return {
        "changed_files": target_paths,
        "analysis_confidence": conf,
        "resolution_mode": rmode,
        "affected_tests_count": len(affected),
        "total_test_files_in_repo": len(all_tests),
        "tests_skipped_count": max(0, len(all_tests) - len(affected)),
        "affected_tests": affected,
        "suggested_command": _suggest_test_command(repo_r, selected_paths),
    }


def format_compact_tests_for(res: Dict[str, Any]) -> str:
    if res.get("error"):
        return f"tests-for error: {res['error']}"
    if not res.get("changed_files"):
        return f"No changed files detected ({res.get('total_test_files_in_repo', 0)} test files in repo)."
    if not res.get("affected_tests"):
        return f"No affected tests mapped for: {', '.join(res['changed_files'])} (total tests in repo: {res['total_test_files_in_repo']})."
    conf = res.get("analysis_confidence", "heuristic")
    conf_note = " [ast-syntax · name-matched — verify final full suite]" if conf == "ast" else " [heuristic · name-matched — run full suite before final commit]"
    out = [
        f"# Affected Tests ({res['affected_tests_count']}/{res['total_test_files_in_repo']} test files, skipping {res['tests_skipped_count']}){conf_note}",
        f"Changed: {', '.join(res['changed_files'][:10])}",
    ]
    for a in res["affected_tests"]:
        out.append(f"- `{a['path']}` (score={a['score']}): {'; '.join(a['reasons'])}")
    if res.get("suggested_command"):
        out.append(f"\nRun: `{res['suggested_command']}`")
    return "\n".join(out)
