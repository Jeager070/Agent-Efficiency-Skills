"""FTS5 BM25 hybrid search (Unicode-aware), symbol lookup, references, dependency blast radius & git delta."""
from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from _ae_core import estimate_tokens, git_cmd, normalize_rel_path, redact_secrets, sanitize_inline
from idx_db import db_open, split_identifier_tokens

_GIT_REF_RE = re.compile(r"^[A-Za-z0-9._/@^~:{}-]+$")
_INTERNAL_ARTIFACT_PREFIXES = (".agent-index/", ".agent-state/", ".agent-index", ".agent-state")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def tokenize_query(query: str, max_terms: int = 24) -> List[str]:
    """Unicode-aware query tokenizer preserving underscores/dots/hyphens and expanding CamelCase/snake_case parts."""
    raw = re.findall(r"[\w.-]+", query, flags=re.UNICODE)
    expanded: List[str] = []
    for tok in raw:
        clean = tok.strip(".-")
        if not clean:
            continue
        expanded.append(clean.lower())
        split_parts = split_identifier_tokens(clean, max_tokens=8).split()
        for sp in split_parts:
            if sp != clean.lower():
                expanded.append(sp)
    filtered = [t for t in expanded if len(t) > 1] or expanded
    out, seen = [], set()
    for t in filtered:
        if t not in seen:
            seen.add(t)
            out.append(t)
            if len(out) >= max_terms:
                break
    return out


def _build_fts_query(terms: Sequence[str]) -> str:
    clauses = []
    for t in terms:
        parts = [p for p in re.split(r"[^\w]+", t, flags=re.UNICODE) if p]
        if len(parts) == 1:
            clauses.append(f'"{parts[0]}"*')
        elif len(parts) > 1:
            clauses.append("(" + " ".join(f'"{p}"' for p in parts[:-1]) + f' "{parts[-1]}"*)')
    return " OR ".join(clauses)


def _extract_snippets(content: str, terms: Sequence[str], max_snippets: int = 2, ctx: int = 2, max_chars: int = 360) -> List[Dict[str, Any]]:
    lines, snippets, covered = content.splitlines(), [], set()
    low_t = [t.lower() for t in terms]
    for i, line in enumerate(lines):
        if any(t in line.lower() for t in low_t) and i not in covered:
            lo, hi = max(0, i - ctx), min(len(lines), i + ctx + 1)
            covered.update(range(lo, hi))
            txt = redact_secrets("\n".join(f"{ln + 1}: {lines[ln]}" for ln in range(lo, hi)))
            if len(txt) > max_chars:
                txt = txt[:max_chars] + "\n... [truncated]"
            snippets.append({"start_line": lo + 1, "end_line": hi, "text": txt})
            if len(snippets) >= max_snippets:
                break
    return snippets


def _filter_sql(lang: Optional[str], path_prefix: Optional[str], alias: str = "f") -> Tuple[str, List[Any]]:
    clauses, params = [], []
    if lang:
        clauses.append(f"{alias}.language = ?")
        params.append(lang.lower().lstrip("."))
    if path_prefix:
        np = normalize_rel_path(path_prefix).rstrip("/")
        if np:
            clauses.append(f"({alias}.path = ? OR {alias}.path LIKE ? ESCAPE '\\')")
            params.extend([np, f"{_escape_like(np)}/%"])
    return " AND ".join(clauses), params


def search(repo: Path, query: str, limit: int = 8, lang: Optional[str] = None, path_prefix: Optional[str] = None, max_tokens: Optional[int] = None) -> List[Dict[str, Any]]:
    terms = tokenize_query(query)
    if not terms:
        return []
    db, has_fts = db_open(repo.resolve(), read_only=True)
    scores: Dict[str, float] = defaultdict(float)
    fsql, fparams = _filter_sql(lang, path_prefix, "f")
    and_f = f" AND {fsql}" if fsql else ""
    fts_q = _build_fts_query(terms)

    if has_fts and fts_q:
        try:
            f_cols = {r[1] for r in db.execute("PRAGMA table_info(files_fts)")}
            s_cols = {r[1] for r in db.execute("PRAGMA table_info(symbols_fts)")}
        except sqlite3.OperationalError:
            f_cols, s_cols = set(), set()
        f_bm25 = "bm25(files_fts, 8.0, 4.0, 5.0, 1.0, 4.5)" if "ident_tokens" in f_cols else "bm25(files_fts, 8.0, 4.0, 5.0, 1.0)"
        s_bm25 = "bm25(symbols_fts, 1.0, 8.0, 6.0, 1.0, 3.0, 2.0, 6.0)" if "ident_tokens" in s_cols else "bm25(symbols_fts, 1.0, 8.0, 6.0, 1.0, 3.0, 2.0)"
        f_tbl_cols = {r[1] for r in db.execute("PRAGMA table_info(files)")}
        join_cond = "f.id = files_fts.rowid" if "id" in f_tbl_cols else "f.path = files_fts.path"
        try:
            for p, rk in db.execute(f"SELECT f.path, {f_bm25} AS r FROM files_fts JOIN files f ON {join_cond} WHERE files_fts MATCH ?{and_f} ORDER BY r LIMIT ?", [fts_q, *fparams, max(limit * 4, 30)]):
                scores[p] += max(0.5, -float(rk))
        except sqlite3.OperationalError:
            pass
        try:
            for p, rk in db.execute(f"SELECT s.path, MIN({s_bm25}) AS r FROM symbols_fts s JOIN files f ON f.path = s.path WHERE symbols_fts MATCH ?{and_f} GROUP BY s.path ORDER BY r LIMIT ?", [fts_q, *fparams, max(limit * 4, 30)]):
                scores[p] += max(1.0, -float(rk) * 1.5)
        except sqlite3.OperationalError:
            pass

    if not scores:
        where = f" WHERE {fsql}" if fsql else ""
        for p, sm, ct in db.execute(f"SELECT f.path, f.summary, f.content FROM files f{where}", fparams):
            hay = f"{p}\n{sm}\n{ct}".lower()
            s = sum(hay.count(t) * (4.0 if t in p.lower() else 1.0) for t in terms)
            if s > 0:
                scores[p] += s
    else:
        for p in list(scores.keys()):
            lp = p.lower()
            scores[p] += sum(4.0 for t in terms if t in lp)

    top_c = [p for p, _ in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[: max(limit * 4, 50)]]
    if top_c:
        ph = ",".join("?" for _ in top_c)
        for dst, deg in db.execute(f"SELECT dst_path, COUNT(DISTINCT src_path) FROM edges WHERE dst_path IN ({ph}) GROUP BY dst_path", top_c):
            scores[dst] += min(2.0, 0.25 * deg)
        # Boost files whose symbol names cover multiple distinct query terms (e.g., "token refresh" -> refreshAccessToken)
        if len(terms) >= 2:
            for p, sname in db.execute(f"SELECT path, LOWER(name || ' ' || qualified_name) FROM symbols WHERE path IN ({ph})", top_c):
                hits_in_sym = sum(1 for t in terms if t in sname)
                if hits_in_sym >= 2:
                    scores[p] += 3.0 * hits_in_sym

    results, used_tok = [], 0
    for p, sc in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]:
        row = db.execute("SELECT language, lines, tokens_est, summary, content FROM files WHERE path=?", (p,)).fetchone()
        if not row:
            continue
        all_s = db.execute("SELECT name, kind, line, end_line, signature FROM symbols WHERE path=? ORDER BY line", (p,)).fetchall()
        matched = sorted(
            [s for s in all_s if any(t in s[0].lower() or t in s[4].lower() for t in terms)],
            key=lambda s: (-sum(1 for t in terms if t in s[0].lower() or t in s[4].lower()), s[2]),
        )
        chosen = (matched + [s for s in all_s if s not in matched])[:8]
        entry = {
            "score": round(sc, 2), "path": p, "language": row[0], "lines": row[1],
            "file_tokens_est": row[2], "summary": row[3],
            "symbols": [{"name": s[0], "kind": s[1], "line": s[2], "end_line": s[3], "signature": s[4]} for s in chosen],
            "snippets": _extract_snippets(row[4], terms, max_snippets=3 if int(row[1] or 0) > 400 else 2),
        }
        etok = estimate_tokens(json.dumps(entry, ensure_ascii=False))
        if max_tokens is not None and results and (used_tok + etok) > max_tokens:
            break
        results.append(entry)
        used_tok += etok
    db.close()
    return results


def list_symbols(repo: Path, pattern: str = "", path_filter: Optional[str] = None, kind_filter: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
    db, _ = db_open(repo.resolve(), read_only=True)
    clauses, params = [], []
    if pattern:
        esc = f"%{_escape_like(pattern.lower())}%"
        clauses.append(r"(LOWER(name) LIKE ? ESCAPE '\' OR LOWER(qualified_name) LIKE ? ESCAPE '\' OR LOWER(signature) LIKE ? ESCAPE '\')")
        params.extend([esc, esc, esc])
    if path_filter:
        np = normalize_rel_path(path_filter).rstrip("/")
        if np:
            clauses.append(r"(path = ? OR path LIKE ? ESCAPE '\')")
            params.extend([np, f"{_escape_like(np)}/%"])
    if kind_filter:
        clauses.append("kind = ?")
        params.append(kind_filter)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.execute(f"SELECT path, name, qualified_name, kind, line, end_line, signature, doc FROM symbols{where} ORDER BY path, line LIMIT ?", params + [limit]).fetchall()
    db.close()
    return [{"path": r[0], "name": r[1], "qualified_name": r[2], "kind": r[3], "line": r[4], "end_line": r[5], "signature": r[6], "doc": r[7]} for r in rows]


def find_refs(repo: Path, target: str, limit: int = 25) -> Dict[str, Any]:
    db, has_fts = db_open(repo.resolve(), read_only=True)
    importers = [{"src_path": r[0], "dst_raw": r[1], "kind": r[2]} for r in db.execute(r"SELECT src_path, dst_raw, kind FROM edges WHERE dst_path=? OR dst_raw LIKE ? ESCAPE '\' ORDER BY src_path LIMIT ?", (target, f"%{_escape_like(target)}%", limit))]
    parts = [p for p in re.split(r"[^\w]+", target, flags=re.UNICODE) if p]
    candidates: List[str] = []
    if has_fts and parts:
        fts_p = f'"{parts[0]}"' if len(parts) == 1 else f'"{" ".join(parts)}"'
        try:
            candidates = [r[0] for r in db.execute("SELECT path FROM files_fts WHERE files_fts MATCH ? LIMIT ?", (fts_p, max(limit * 3, 60)))]
        except sqlite3.OperationalError:
            candidates = []
    if not candidates:
        candidates = [r[0] for r in db.execute("SELECT path FROM files ORDER BY path")]

    pb, sb = (r"\b" if (target and re.match(r"^\w", target)) else ""), (r"\b" if (target and re.search(r"\w$", target)) else "")
    rx = re.compile(f"{pb}{re.escape(target)}{sb}")
    occs: List[Dict[str, Any]] = []
    for p in candidates:
        row = db.execute("SELECT content FROM files WHERE path=?", (p,)).fetchone()
        if not row:
            continue
        for idx, line in enumerate(row[0].splitlines(), start=1):
            if rx.search(line):
                occs.append({"path": p, "line": idx, "text": redact_secrets(sanitize_inline(line))[:180]})
                if len(occs) >= limit:
                    break
        if len(occs) >= limit:
            break
    db.close()
    return {"target": target, "importers": importers, "occurrences": occs, "reference_files_count": len({o["path"] for o in occs} | {i["src_path"] for i in importers})}


def file_deps(repo: Path, rel_path: str, depth: int = 1) -> Dict[str, Any]:
    rel = normalize_rel_path(rel_path)
    db, _ = db_open(repo.resolve(), read_only=True)

    def bfs(direction: str, max_d: int) -> List[Dict[str, Any]]:
        vis, front, found = {rel}, [(rel, 0)], []
        while front:
            curr, d = front.pop(0)
            if d >= max_d:
                continue
            if direction == "out":
                for dst, raw in db.execute("SELECT dst_path, dst_raw FROM edges WHERE src_path=?", (curr,)):
                    tgt = dst or f"external:{raw}"
                    if tgt not in vis:
                        vis.add(tgt)
                        found.append({"path": tgt, "resolved": dst is not None, "depth": d + 1, "via": curr})
                        if dst is not None:
                            front.append((dst, d + 1))
            else:
                for (src,) in db.execute("SELECT src_path FROM edges WHERE dst_path=?", (curr,)):
                    if src not in vis:
                        vis.add(src)
                        found.append({"path": src, "resolved": True, "depth": d + 1, "via": curr})
                        front.append((src, d + 1))
        return found

    out, inc = bfs("out", max(1, depth)), bfs("in", max(1, depth))
    db.close()
    return {"path": rel, "depth": max(1, depth), "imports": out, "imported_by": inc, "blast_radius_dependents": len(inc)}


def format_compact_deps(deps: Dict[str, Any]) -> str:
    out = [f"{deps['path']} (depth={deps['depth']}, blast_radius_dependents={deps['blast_radius_dependents']})"]
    internal_out = [i["path"] for i in deps["imports"] if i["resolved"]]
    external_out = [i["path"].removeprefix("external:") if hasattr(str, "removeprefix") else i["path"].replace("external:", "", 1) for i in deps["imports"] if not i["resolved"]]
    if internal_out:
        out.append(f"  imports (internal): {', '.join(internal_out[:15])}")
    if external_out:
        out.append(f"  imports (external): {', '.join(external_out[:15])}")
    if deps["imported_by"]:
        out.append(f"  imported_by: {', '.join(i['path'] for i in deps['imported_by'][:20])}")
    return "\n".join(out)


def _unquote_git_path(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return s


def _is_internal_artifact(p: str) -> bool:
    norm = p.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    return norm in (".agent-index", ".agent-state") or norm.startswith((".agent-index/", ".agent-state/"))


def git_changed(repo: Path, base: str = "HEAD") -> Dict[str, Any]:
    repo = repo.resolve()
    if not base or base.startswith("-") or "\x00" in base or not _GIT_REF_RE.fullmatch(base):
        raise SystemExit(f"Invalid git ref for --base: {base!r}")
    changed_files, status_lines = [], []
    try:
        r = git_cmd(repo, ["status", "--porcelain"], timeout=5)
        if r.returncode != 0:
            return {"is_git": False, "error": r.stderr.strip() or "Not a git repository", "changed_files": []}
        for line in r.stdout.splitlines():
            if len(line) >= 4:
                raw_path = line[3:].strip().split(" -> ", 1)[-1]
                clean_p = _unquote_git_path(raw_path)
                if _is_internal_artifact(clean_p):
                    continue
                status_lines.append(line)
                changed_files.append(clean_p)
        if base != "HEAD":
            if git_cmd(repo, ["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"], timeout=4).returncode != 0:
                return {"is_git": True, "base": base, "error": f"Unknown git ref: {base}", "changed_files": []}
            r2 = git_cmd(repo, ["diff", "--no-ext-diff", "--no-textconv", "--name-only", base, "--"], timeout=5)
            if r2.returncode == 0:
                for p in r2.stdout.splitlines():
                    cp = _unquote_git_path(p)
                    if cp and not _is_internal_artifact(cp):
                        changed_files.append(cp)
    except Exception as e:
        return {"is_git": False, "error": str(e), "changed_files": []}

    db, _ = db_open(repo, read_only=True)
    details = [
        {"path": p, "symbols": [{"name": s[0], "kind": s[1], "line": s[2], "end_line": s[3]} for s in db.execute("SELECT name, kind, line, end_line FROM symbols WHERE path=? ORDER BY line LIMIT 15", (p,))]}
        for p in sorted(set(changed_files))
    ]
    db.close()
    return {"is_git": True, "base": base, "count": len(details), "status": status_lines[:40], "changed_files": details}


def format_compact_search(hits: List[Dict[str, Any]]) -> str:
    if not hits:
        return "No matches found."
    out: List[str] = []
    for h in hits:
        syms = ", ".join(f"{s['name']}:L{s['line']}" for s in h["symbols"][:5])
        out.append(f"[{h['score']}] {h['path']} ({h['lines']}L, ~{h['file_tokens_est']} tok) — {h['summary']}")
        if syms:
            out.append(f"  syms: {syms}")
        for sn in h["snippets"]:
            out.append(f"  --- L{sn['start_line']}-{sn['end_line']} ---")
            out.extend(f"  {ln}" for ln in sn["text"].splitlines())
    return "\n".join(out)


def call_graph(
    repo: Path,
    symbol: str,
    direction: str = "both",
    depth: int = 2,
    limit: int = 40,
    *,
    use_lsp: bool = False,
    lsp_server_cmd: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Query symbol-level callers and callees from the static call graph (with optional `--lsp` type-checked refs)."""
    repo_r = repo.resolve()
    norm = symbol.replace("::", ".").strip()
    db, _ = db_open(repo_r, read_only=True)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "calls" not in tables:
        db.close()
        return {"symbol": symbol, "direction": direction, "callers": [], "callees": [], "note": "Re-index repo to build schema v4 call graph."}

    # Resolve target definitions using COLLATE NOCASE indexes
    defs = db.execute(
        "SELECT path, name, qualified_name, line, end_line, signature FROM ("
        "SELECT path, name, qualified_name, line, end_line, signature, 0 AS prio FROM symbols WHERE qualified_name=? COLLATE NOCASE "
        "UNION ALL "
        "SELECT path, name, qualified_name, line, end_line, signature, 1 AS prio FROM symbols WHERE name=? COLLATE NOCASE AND qualified_name!=? COLLATE NOCASE"
        ") ORDER BY prio, path, line LIMIT 10",
        (norm, norm, norm),
    ).fetchall()

    def bfs_callers(max_d: int) -> List[Dict[str, Any]]:
        seeds = [(r[0], r[2]) for r in defs] or [("", norm)]
        vis = set(seeds)
        front = [(p, q, 0) for p, q in seeds]
        found: List[Dict[str, Any]] = []
        while front and len(found) < limit:
            cp, cq, d = front.pop(0)
            if d >= max_d:
                continue
            leaf = cq.rsplit(".", 1)[-1]
            if cp:
                q_rows = db.execute(
                    "SELECT DISTINCT src_path, src_symbol, line FROM calls WHERE dst_path=? AND dst_symbol=? COLLATE NOCASE LIMIT ?",
                    (cp, cq, limit),
                ).fetchall()
                if len(q_rows) < limit:
                    rem = limit - len(q_rows)
                    q_rows.extend(
                        db.execute(
                            "SELECT DISTINCT src_path, src_symbol, line FROM calls WHERE dst_path IS NULL AND callee_name=? COLLATE NOCASE LIMIT ?",
                            (leaf, rem),
                        ).fetchall()
                    )
            else:
                q_rows = db.execute(
                    "SELECT DISTINCT src_path, src_symbol, line FROM calls WHERE callee_name=? COLLATE NOCASE LIMIT ?",
                    (leaf, limit),
                ).fetchall()
            for sp, ss, ln in q_rows:
                if (sp, ss) not in vis:
                    vis.add((sp, ss))
                    found.append({"caller_path": sp, "caller_symbol": ss, "line": ln, "calls": cq, "depth": d + 1})
                    front.append((sp, ss, d + 1))
                    if len(found) >= limit:
                        break
        return found

    def bfs_callees(max_d: int) -> List[Dict[str, Any]]:
        seeds = [(r[0], r[2]) for r in defs]
        if not seeds:
            return []
        vis = set(seeds)
        front = [(p, q, 0) for p, q in seeds]
        found: List[Dict[str, Any]] = []
        while front and len(found) < limit:
            cp, cq, d = front.pop(0)
            if d >= max_d:
                continue
            q_rows = db.execute(
                "SELECT DISTINCT callee_name, dst_path, dst_symbol, line FROM calls WHERE src_path=? AND src_symbol=? COLLATE NOCASE ORDER BY line LIMIT ?",
                (cp, cq, limit),
            ).fetchall()
            for cname, dp, ds, ln in q_rows:
                key = (dp or "", ds or cname)
                if key not in vis:
                    vis.add(key)
                    found.append({"from_symbol": cq, "callee_name": cname, "callee_path": dp, "callee_symbol": ds, "resolved": dp is not None, "line": ln, "depth": d + 1})
                    if dp and ds:
                        front.append((dp, ds, d + 1))
                    if len(found) >= limit:
                        break
        return found

    callers = bfs_callers(max(1, depth)) if direction in ("both", "callers") else []
    callees = bfs_callees(max(1, depth)) if direction in ("both", "callees") else []

    from idx_parsers import treesitter_available
    def_paths = [r[0] for r in defs]
    if treesitter_available() or (def_paths and all(p.endswith((".py", ".pyi")) for p in def_paths)):
        confidence = "ast"
        resolution_mode = "ast-syntax-name-matched"
    else:
        confidence = "heuristic"
        resolution_mode = "heuristic-regex-name-matched"

    lsp_info: Optional[Dict[str, Any]] = None
    if use_lsp and defs and direction in ("both", "callers"):
        from idx_lsp import query_lsp_references
        d0_path, d0_name, d0_qname, d0_line, _d0_end, _d0_sig = defs[0]
        target_fp = repo_r / d0_path
        char_col = 0
        if target_fp.is_file():
            f_lines = target_fp.read_text(encoding="utf-8", errors="replace").splitlines()
            if 1 <= d0_line <= len(f_lines):
                idx_col = f_lines[d0_line - 1].find(d0_name)
                if idx_col >= 0:
                    char_col = idx_col
        lsp_res = query_lsp_references(repo_r, d0_path, d0_line, char_col, server_cmd=lsp_server_cmd)
        if lsp_res.get("available"):
            lsp_callers: List[Dict[str, Any]] = []
            for loc in lsp_res.get("locations", [])[:limit]:
                lp, lno = loc["path"], loc["line"]
                enc = db.execute(
                    "SELECT qualified_name FROM symbols WHERE path=? AND line <= ? AND end_line >= ? ORDER BY (end_line - line) ASC LIMIT 1",
                    (lp, lno, lno),
                ).fetchone()
                lsp_callers.append({
                    "caller_path": lp,
                    "caller_symbol": enc[0] if enc else f"{Path(lp).stem}:L{lno}",
                    "line": lno,
                    "calls": d0_qname,
                    "depth": 1,
                    "source": "lsp",
                })
            callers = lsp_callers
            confidence = "lsp"
            resolution_mode = "type-checked-lsp"
            lsp_info = {"used": True, "server": lsp_res.get("server"), "references_count": len(lsp_callers)}
        else:
            lsp_info = {"used": False, "fallback_reason": lsp_res.get("reason", "LSP unavailable")}

    db.close()
    res: Dict[str, Any] = {
        "symbol": symbol,
        "analysis_confidence": confidence,
        "resolution_mode": resolution_mode,
        "definitions": [{"path": r[0], "qualified_name": r[2], "lines": f"{r[3]}-{r[4]}"} for r in defs],
        "direction": direction,
        "depth": max(1, depth),
        "callers_count": len(callers),
        "callees_count": len(callees),
        "callers": callers,
        "callees": callees,
    }
    if lsp_info is not None:
        res["lsp"] = lsp_info
    return res


def format_compact_callgraph(cg: Dict[str, Any]) -> str:
    conf = cg.get("analysis_confidence", "heuristic")
    rmode = cg.get("resolution_mode") or ("ast-syntax-name-matched" if conf == "ast" else ("type-checked-lsp" if conf == "lsp" else "heuristic-regex-name-matched"))
    if conf == "lsp":
        srv = (cg.get("lsp") or {}).get("server", "lsp")
        note = f" [lsp:{srv} · type-checked semantic references]"
    elif conf == "ast":
        note = " [ast-syntax · name-matched, not type-checked; pass --lsp for semantic resolution]"
    else:
        note = " [heuristic · name-matched, not type-checked; pass --lsp or install tree-sitter-language-pack]"
    out = [f"CallGraph: {cg['symbol']} (callers={cg['callers_count']}, callees={cg['callees_count']}){note}"]
    lsp_fb = (cg.get("lsp") or {}).get("fallback_reason")
    if lsp_fb:
        out.append(f"  [LSP fallback -> {rmode}] {lsp_fb}")
    for d in cg.get("definitions", [])[:4]:
        out.append(f"  [def] {d['path']}:L{d['lines']} {d['qualified_name']}")
    if cg.get("callers"):
        out.append("  Callers:")
        for c in cg["callers"][:20]:
            out.append(f"    <- {c['caller_path']}:{c['line']} {c['caller_symbol']} (d={c['depth']})")
    if cg.get("callees"):
        out.append("  Callees:")
        for c in cg["callees"][:20]:
            tgt = f"{c['callee_path']}::{c['callee_symbol']}" if c["resolved"] else f"external:{c['callee_name']}"
            out.append(f"    -> L{c['line']} {tgt} (d={c['depth']})")
    return "\n".join(out)
