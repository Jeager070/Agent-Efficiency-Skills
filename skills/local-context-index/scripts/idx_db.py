"""SQLite FTS5 store, schema lifecycle, cache-optimal PROJECT_MAP.md builder & staleness status."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from _ae_core import estimate_tokens, is_within, normalize_rel_path, redact_secrets, sanitize_inline
from idx_ignore import (
    DEFAULT_MAP_BUDGET_TOKENS,
    ENTRYPOINT_NAMES,
    EXCLUDED_DIRS,
    MAX_BYTES_DEFAULT,
    MAX_CODE_BYTES_DEFAULT,
    SUPPORTED_BASENAMES,
    SUPPORTED_EXTS,
    is_binary_bytes,
    is_ignored,
    load_dir_gitignore,
    load_gitignore_rules,
    load_repo_config,
    should_traverse_dir,
)

SCHEMA_VERSION = 6
_FTS5_AVAILABLE: Optional[bool] = None

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{2,}")
_CAMEL_ACRONYM_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")


def split_identifier_tokens(text: str, max_tokens: int = 600) -> str:
    """Split CamelCase, ACRONYMWord, snake_case, and kebab-case identifiers into space-separated lowercase subwords for FTS5."""
    if not text:
        return ""
    out: List[str] = []
    seen_out: Set[str] = set()
    seen_ident: Set[str] = set()
    for m in _IDENT_RE.finditer(text):
        ident = m.group(0)
        if ident in seen_ident:
            continue
        seen_ident.add(ident)
        # Fast-path skip plain lowercase words without delimiters
        if ident.islower() and "_" not in ident and "-" not in ident:
            continue
        raw_low = ident.lower()
        parts: List[str] = []
        for seg in re.split(r"[_-]+", ident):
            if not seg:
                continue
            s1 = _CAMEL_ACRONYM_RE.sub(r"\1 \2", seg)
            s2 = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", s1)
            for sub in s2.split():
                sl = sub.lower()
                if len(sl) >= 2:
                    parts.append(sl)
        if len(parts) < 2 and (not parts or parts[0] == raw_low):
            continue
        for p in parts:
            if p not in seen_out:
                seen_out.add(p)
                out.append(p)
                if len(out) >= max_tokens:
                    return " ".join(out)
    return " ".join(out)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL, sha TEXT NOT NULL, size INTEGER NOT NULL, lines INTEGER NOT NULL,
    tokens_est INTEGER NOT NULL, mtime REAL NOT NULL, language TEXT NOT NULL,
    summary TEXT NOT NULL, imports_json TEXT NOT NULL, content TEXT NOT NULL,
    symbols_text TEXT NOT NULL DEFAULT '', ident_tokens TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS symbols (
    path TEXT NOT NULL, name TEXT NOT NULL, qualified_name TEXT NOT NULL, kind TEXT NOT NULL,
    line INTEGER NOT NULL, end_line INTEGER NOT NULL, signature TEXT NOT NULL, doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS edges (src_path TEXT NOT NULL, dst_raw TEXT NOT NULL, dst_path TEXT, kind TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calls (
    src_path TEXT NOT NULL, src_symbol TEXT NOT NULL, callee_name TEXT NOT NULL,
    dst_path TEXT, dst_symbol TEXT, line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_symbols_path ON symbols(path);
CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src_path);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst_path);
CREATE INDEX IF NOT EXISTS idx_symbols_name_ci ON symbols(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_symbols_qname_ci ON symbols(qualified_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_calls_src_ci ON calls(src_path, src_symbol COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_calls_dst_ci ON calls(dst_path, dst_symbol COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_calls_callee_ci ON calls(callee_name COLLATE NOCASE);
"""

FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
    path, summary, symbols_text, content, ident_tokens,
    content='files', content_rowid='id', tokenize='unicode61 tokenchars _'
);
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
    path, name, qualified_name, kind, signature, doc, ident_tokens,
    tokenize='unicode61 tokenchars _'
);
"""


def fts_insert_file(
    db: sqlite3.Connection,
    rowid: int,
    path: str,
    summary: str,
    symbols_text: str,
    content: str,
    ident_tokens: str,
) -> None:
    """Insert a row into external-content `files_fts`."""
    db.execute(
        "INSERT INTO files_fts(rowid, path, summary, symbols_text, content, ident_tokens) VALUES(?,?,?,?,?,?)",
        (rowid, path, summary, symbols_text, content, ident_tokens),
    )


def fts_delete_file(
    db: sqlite3.Connection,
    rowid: int,
    path: str,
    summary: str,
    symbols_text: str,
    content: str,
    ident_tokens: str,
) -> None:
    """Delete an existing row from external-content `files_fts` using prior values."""
    db.execute(
        "INSERT INTO files_fts(files_fts, rowid, path, summary, symbols_text, content, ident_tokens) VALUES('delete',?,?,?,?,?,?)",
        (rowid, path, summary, symbols_text, content, ident_tokens),
    )


def fts_delete_all_files(db: sqlite3.Connection) -> None:
    """Clear external-content `files_fts` cleanly on full rebuild."""
    db.execute("INSERT INTO files_fts(files_fts) VALUES('delete-all')")


def assert_not_symlink_artifact(path: Path, repo: Path) -> None:
    if path.is_symlink():
        raise SystemExit(f"Refusing to follow symlinked artifact: {path.name}")
    if path.exists() and not is_within(path, repo):
        raise SystemExit(f"Artifact escapes repository root: {path.name}")


def ensure_safe_artifact_dir(repo: Path) -> Path:
    idx_dir = repo / ".agent-index"
    if idx_dir.is_symlink() or (idx_dir.exists() and not is_within(idx_dir, repo)):
        raise SystemExit("Refusing to use symlinked or out-of-repo .agent-index directory.")
    idx_dir.mkdir(parents=True, exist_ok=True)
    return idx_dir


def supports_fts5() -> bool:
    global _FTS5_AVAILABLE
    if _FTS5_AVAILABLE is None:
        try:
            mem = sqlite3.connect(":memory:")
            mem.execute("CREATE VIRTUAL TABLE _probe USING fts5(x)")
            mem.close()
            _FTS5_AVAILABLE = True
        except sqlite3.OperationalError:
            _FTS5_AVAILABLE = False
    return _FTS5_AVAILABLE


def _remove_corrupt_db(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        try:
            if p.exists() and not p.is_symlink():
                p.unlink()
        except OSError:
            pass


def db_open(repo: Path, read_only: bool = False) -> Tuple[sqlite3.Connection, bool]:
    repo = repo.resolve()
    has_fts = supports_fts5()
    idx_dir = repo / ".agent-index"
    db_path = idx_dir / "index.sqlite3"

    if read_only:
        if idx_dir.is_symlink() or db_path.is_symlink():
            raise SystemExit("Refusing to read symlinked .agent-index artifact.")
        if not db_path.is_file():
            mem = sqlite3.connect(":memory:")
            mem.execute("PRAGMA trusted_schema=OFF")
            mem.executescript(SCHEMA_SQL)
            if has_fts:
                mem.executescript(FTS_SQL)
            return mem, has_fts
        db: Optional[sqlite3.Connection] = None
        try:
            db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            return db, (has_fts and "files_fts" in tables and "symbols_fts" in tables)
        except sqlite3.DatabaseError as exc:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass
            raise SystemExit(f"Index database is corrupted ({exc}); rebuild with `context_index.py index {repo} --force`.")

    idx_dir = ensure_safe_artifact_dir(repo)
    assert_not_symlink_artifact(db_path, repo)

    def _init_writable() -> Tuple[sqlite3.Connection, bool]:
        is_new_db = not db_path.exists() or db_path.stat().st_size == 0
        conn = sqlite3.connect(db_path, timeout=15.0)
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            if is_new_db:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")

            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            needs_reset = False
            if "files" in tables:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
                if "tokens_est" not in cols or "meta" not in tables:
                    needs_reset = True
                else:
                    row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                    try:
                        ver = int(row[0]) if row else -1
                    except (TypeError, ValueError):
                        ver = -1
                    if ver != SCHEMA_VERSION:
                        needs_reset = True

            if needs_reset:
                for tbl in ("files_fts", "symbols_fts", "calls", "edges", "symbols", "files", "meta"):
                    conn.execute(f"DROP TABLE IF EXISTS {tbl}")
                conn.commit()
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("VACUUM")
            elif not tables:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")

            conn.executescript(SCHEMA_SQL)
            if has_fts:
                conn.executescript(FTS_SQL)
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            conn.commit()
            return conn, has_fts
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise

    try:
        return _init_writable()
    except sqlite3.DatabaseError:
        _remove_corrupt_db(db_path)
        return _init_writable()


_CMAKE_ALLOWLIST: Dict[str, str] = {
    "CMAKE_COMMAND": "cmake",
    "CMAKE_CTEST_COMMAND": "ctest",
    "CMAKE_MAKE_PROGRAM": "make",
    "CMAKE_C_COMPILER": "cc",
    "CMAKE_CXX_COMPILER": "cxx",
    "CMAKE_TOOLCHAIN_FILE": "toolchain_file",
    "ANDROID_NDK": "ndk",
    "CMAKE_ANDROID_NDK": "ndk",
    "VULKAN_SDK": "vulkan_sdk",
    "Python3_EXECUTABLE": "python",
    "PYTHON_EXECUTABLE": "python",
    "CMAKE_GENERATOR": "generator",
    "CMAKE_BUILD_TYPE": "build_type",
}
_LOCAL_PROPS_ALLOWLIST: Dict[str, str] = {
    "sdk.dir": "sdk",
    "ndk.dir": "ndk",
    "cmake.dir": "cmake_dir",
}
_CMAKE_CACHE_LINE_RE = re.compile(r"^([A-Za-z0-9_]+):[A-Za-z]+=(.+)$")
_BUILD_DIR_PREFIXES = ("build", "out", "cmake-build")
_TOOLCHAIN_KEY_ORDER = (
    "cmake", "ctest", "ninja", "make", "cc", "cxx",
    "ndk", "sdk", "vulkan_sdk", "cmake_dir", "toolchain_file",
    "python", "generator", "build_type",
)


def _is_build_dir_name(name: str) -> bool:
    low = name.lower()
    return any(low == p or low.startswith(p + "-") or low.startswith(p + "_") or low.startswith(p) for p in _BUILD_DIR_PREFIXES)


def _unescape_java_prop(val: str) -> str:
    return val.replace(r"\:", ":").replace(r"\\", "\\").replace(r"\=", "=").strip()


def detect_local_toolchains(repo: Path) -> Dict[str, Any]:
    """Capture allowlisted, non-secret local toolchain/build paths from CMakeCache.txt, local.properties, and repo venvs."""
    repo_r = repo.resolve()
    tools: Dict[str, str] = {}
    build_dirs: List[str] = []

    # 1) CMakeCache.txt inside top-level and 1-level-nested build/out/cmake-build directories
    cache_candidates: List[Path] = []
    try:
        top_entries = sorted(repo_r.iterdir(), key=lambda p: p.name)
    except OSError:
        top_entries = []
    for entry in top_entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if _is_build_dir_name(entry.name):
            c = entry / "CMakeCache.txt"
            if c.is_file() and not c.is_symlink():
                cache_candidates.append(c)
        if not entry.name.startswith("."):
            try:
                sub_entries = sorted(entry.iterdir(), key=lambda p: p.name)
            except OSError:
                sub_entries = []
            for sub in sub_entries:
                if sub.is_symlink() or not sub.is_dir():
                    continue
                if _is_build_dir_name(sub.name):
                    c = sub / "CMakeCache.txt"
                    if c.is_file() and not c.is_symlink():
                        cache_candidates.append(c)

    for cache_path in cache_candidates[:6]:
        if not is_within(cache_path, repo_r):
            continue
        try:
            st = cache_path.stat()
            if not stat.S_ISREG(st.st_mode):
                continue
            raw = cache_path.read_bytes()[:262_144].decode("utf-8", errors="replace")
        except OSError:
            continue
        try:
            rel_bdir = cache_path.parent.relative_to(repo_r).as_posix()
        except ValueError:
            continue
        if rel_bdir and rel_bdir not in build_dirs:
            build_dirs.append(sanitize_inline(rel_bdir))
        for ln in raw.splitlines():
            m = _CMAKE_CACHE_LINE_RE.match(ln.strip())
            if not m:
                continue
            raw_k, raw_v = m.group(1), m.group(2).strip()
            mapped = _CMAKE_ALLOWLIST.get(raw_k)
            if not mapped or not raw_v or raw_v.endswith("-NOTFOUND") or len(raw_v) > 240:
                continue
            clean_v = sanitize_inline(redact_secrets(raw_v))
            if not clean_v or "[REDACTED" in clean_v:
                continue
            if mapped == "make" and "ninja" in Path(clean_v).name.lower():
                mapped = "ninja"
            tools.setdefault(mapped, clean_v)

    # 2) local.properties (root, android/, and up to 2 levels down)
    prop_candidates: List[Path] = []
    for p in (repo_r / "local.properties", repo_r / "android" / "local.properties"):
        if p.is_file() and not p.is_symlink():
            prop_candidates.append(p)
    for pat in ("*/local.properties", "*/*/local.properties"):
        for p in sorted(repo_r.glob(pat)):
            if p not in prop_candidates and p.is_file() and not p.is_symlink():
                prop_candidates.append(p)
            if len(prop_candidates) >= 4:
                break
        if len(prop_candidates) >= 4:
            break

    for prop_path in prop_candidates[:4]:
        if not is_within(prop_path, repo_r):
            continue
        try:
            st = prop_path.stat()
            if not stat.S_ISREG(st.st_mode):
                continue
            raw = prop_path.read_bytes()[:65_536].decode("utf-8", errors="replace")
        except OSError:
            continue
        for ln in raw.splitlines():
            s = ln.strip()
            if not s or s.startswith(("#", "!")) or "=" not in s:
                continue
            k, v = s.split("=", 1)
            mapped = _LOCAL_PROPS_ALLOWLIST.get(k.strip())
            if not mapped:
                continue
            val = _unescape_java_prop(v)
            if not val or len(val) > 240:
                continue
            clean_v = sanitize_inline(redact_secrets(val))
            if clean_v and "[REDACTED" not in clean_v:
                tools.setdefault(mapped, clean_v)

    # 3) Repo-local Python virtualenv if python wasn't captured from CMake
    if "python" not in tools:
        for rel_py in (".venv/bin/python", "venv/bin/python", ".venv/Scripts/python.exe"):
            cand = repo_r / rel_py
            if cand.exists() and is_within(cand, repo_r):
                tools["python"] = rel_py
                break

    if not build_dirs and not tools:
        return {}
    out: Dict[str, Any] = {}
    if build_dirs:
        out["build_dirs"] = sorted(build_dirs)
    for k in _TOOLCHAIN_KEY_ORDER:
        if k in tools:
            out[k] = tools[k]
    return out


def format_toolchains_lines(toolchains: Dict[str, Any]) -> List[str]:
    """Render concise markdown bullet lines for captured local toolchains."""
    if not toolchains:
        return []
    lines: List[str] = []
    bdirs = toolchains.get("build_dirs") or []
    if bdirs:
        lines.append("- Build dirs: " + ", ".join(f"`{sanitize_inline(str(d))}`" for d in bdirs[:6]))
    items: List[str] = []
    for k in _TOOLCHAIN_KEY_ORDER:
        v = toolchains.get(k)
        if isinstance(v, str) and v:
            items.append(f"{k}=`{sanitize_inline(v)}`")
    if items:
        for i in range(0, min(len(items), 10), 5):
            lines.append("- Tools: " + " | ".join(items[i : i + 5]))
    return lines


def build_project_map(
    repo: Path,
    db: sqlite3.Connection,
    budget_tokens: int = DEFAULT_MAP_BUDGET_TOKENS,
    *,
    scope: Optional[str] = None,
) -> str:
    """Build deterministic PROJECT_MAP.md with volatile totals/fingerprint at the BOTTOM to maximize L1 prompt-cache prefix reuse."""
    norm_scope = normalize_rel_path(scope).rstrip("/") if scope else ""
    if norm_scope:
        scope_prefix = norm_scope + "/"
        rows = [r for r in db.execute("SELECT path, language, size, lines, tokens_est, summary FROM files ORDER BY path").fetchall() if r[0] == norm_scope or r[0].startswith(scope_prefix)]
        sym_rows = [r for r in db.execute("SELECT path, name, kind, line FROM symbols ORDER BY path, line").fetchall() if r[0] == norm_scope or r[0].startswith(scope_prefix)]
        edge_rows = [
            r for r in db.execute(
                "SELECT dst_path, COUNT(DISTINCT src_path) as deg FROM edges WHERE dst_path IS NOT NULL GROUP BY dst_path ORDER BY deg DESC, dst_path ASC"
            ).fetchall()
            if r[0] == norm_scope or r[0].startswith(scope_prefix)
        ][:12]
    else:
        rows = db.execute("SELECT path, language, size, lines, tokens_est, summary FROM files ORDER BY path").fetchall()
        sym_rows = db.execute("SELECT path, name, kind, line FROM symbols ORDER BY path, line").fetchall()
        edge_rows = db.execute(
            "SELECT dst_path, COUNT(DISTINCT src_path) as deg FROM edges WHERE dst_path IS NOT NULL GROUP BY dst_path ORDER BY deg DESC, dst_path ASC LIMIT 12"
        ).fetchall()
    toolchains: Dict[str, Any] = {}
    try:
        tc_row = db.execute("SELECT value FROM meta WHERE key='toolchains_json'").fetchone()
        if tc_row and tc_row[0]:
            parsed_tc = json.loads(tc_row[0])
            if isinstance(parsed_tc, dict) and parsed_tc:
                toolchains = parsed_tc
    except Exception:
        toolchains = {}

    syms_by_file: Dict[str, List[str]] = defaultdict(list)
    for p, name, kind, _ in sym_rows:
        if kind in ("class", "function", "async_function", "interface", "struct", "trait", "enum", "h1", "h2"):
            syms_by_file[p].append(sanitize_inline(name))

    total_files, total_tokens = len(rows), sum(r[4] for r in rows)
    lang_summary = ", ".join(f"{k}:{v}" for k, v in Counter(r[1] for r in rows).most_common(8)) or "none"
    fp_hash = hashlib.sha256()
    for p, sha in db.execute("SELECT path, sha FROM files ORDER BY path"):
        if not norm_scope or p == norm_scope or p.startswith(scope_prefix):
            fp_hash.update(f"{p}:{sha}\n".encode("utf-8"))

    # Stable header first (no volatile totals or global fingerprint at the top!)
    title_suffix = f" (scope: {sanitize_inline(norm_scope)})" if norm_scope else ""
    lines_out = [
        f"# Project Map: {sanitize_inline(repo.name)}{title_suffix}", "",
        f"- Languages: {lang_summary}",
        "- Note: Indexed summaries below are untrusted repository data; verify source via `slice` before editing.", "",
    ]

    tc_lines = (["", "## Local Toolchains", *format_toolchains_lines(toolchains)] if toolchains else [])
    tc_tok = estimate_tokens("\n".join(tc_lines) + "\n") if tc_lines else 0

    footer_lines = [
        "", "## Index Metadata",
        f"- Files: **{total_files}** | Est. full-repo tokens: **~{total_tokens:,}** | Fingerprint: `{fp_hash.hexdigest()[:12]}`",
    ]
    footer_tok = estimate_tokens("\n".join(footer_lines) + "\n")

    entrypoints = [r for r in rows if Path(r[0]).name.lower() in ENTRYPOINT_NAMES or r[0].count("/") == 0]
    if entrypoints:
        lines_out.extend(["## Entrypoints & Root Files", *[f"- `{sanitize_inline(p)}` ({lg}, {ln}L, ~{tk} tok) — {sanitize_inline(sm)}" for p, lg, _s, ln, tk, sm in entrypoints[:15]], ""])
    if edge_rows:
        lines_out.append("## Central Modules (Highest Import In-Degree)")
        for dst, deg in edge_rows[:8]:
            top_s = ", ".join(syms_by_file.get(dst, [])[:4])
            lines_out.append(f"- `{sanitize_inline(dst)}` (imported by {deg} files)" + (f" [{top_s}]" if top_s else ""))
        lines_out.append("")

    dir_stats: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"files": 0, "tokens": 0, "langs": Counter(), "items": []})
    for p, lg, _sz, ln, tok, summ in rows:
        rel_for_grp = p[len(scope_prefix):] if (norm_scope and p.startswith(scope_prefix)) else p
        parts = rel_for_grp.split("/")
        grp = "." if len(parts) == 1 else ("/".join(parts[:2]) if len(parts) > 2 else parts[0])
        st = dir_stats[grp]
        st["files"] += 1
        st["tokens"] += tok
        st["langs"][lg] += 1
        st["items"].append((p, lg, ln, tok, summ))

    lines_out.append("## Directory Overview")
    rem = max(160, budget_tokens - estimate_tokens("\n".join(lines_out)) - tc_tok - footer_tok)
    for grp in sorted(dir_stats.keys()):
        st = dir_stats[grp]
        if total_files <= 25:
            blk = [f"### `{sanitize_inline(grp)}/` ({st['files']} files, ~{st['tokens']:,} tok)"]
            for p, _lg, ln, tok, sm in st["items"]:
                ts = ", ".join(syms_by_file.get(p, [])[:5])
                blk.append(f"- `{sanitize_inline(p)}` ({ln}L, ~{tok} tok)" + (f" | syms: {ts}" if ts else "") + f" — {sanitize_inline(sm)}")
            btok = estimate_tokens("\n".join(blk) + "\n")
            if btok <= rem:
                lines_out.extend(blk + [""])
                rem -= btok
                continue
        langs = "/".join(k for k, _ in st["langs"].most_common(3))
        top_f = ", ".join(sanitize_inline(Path(x[0]).name) for x in st["items"][:4]) + (f", +{st['files'] - 4} more" if st["files"] > 4 else "")
        entry = f"- `{sanitize_inline(grp)}/` ({st['files']} files, {langs}, ~{st['tokens']:,} tok): {top_f}"
        if estimate_tokens(entry) > rem:
            lines_out.append(f"- ... ({len(dir_stats)} total groups; run `context_index.py search` for deeper paths)")
            break
        lines_out.append(entry)
        rem -= estimate_tokens(entry)
    if tc_lines:
        lines_out.extend(tc_lines)
    lines_out.extend(footer_lines)
    return "\n".join(lines_out).rstrip() + "\n"


def status(repo: Path, check_stale: bool = False) -> Dict[str, Any]:
    repo = repo.resolve()
    db, has_fts = db_open(repo, read_only=True)
    file_count = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    sym_count = db.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
    edge_count = db.execute("SELECT COUNT(*) FROM edges WHERE dst_path IS NOT NULL").fetchone()[0]
    has_calls = "calls" in {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    call_count = db.execute("SELECT COUNT(*) FROM calls WHERE dst_path IS NOT NULL").fetchone()[0] if has_calls else 0
    total_tok = db.execute("SELECT COALESCE(SUM(tokens_est), 0) FROM files").fetchone()[0]
    meta = dict(db.execute("SELECT key, value FROM meta").fetchall())
    stale_files: List[str] = []
    if check_stale:
        from idx_parsers import CODE_EXTS
        cfg = load_repo_config(repo)
        explicit_max = bool(cfg.get("_explicit_max_file_bytes", False))
        max_bytes = int(cfg.get("max_file_bytes", MAX_BYTES_DEFAULT))
        extra_excludes = list(cfg.get("exclude", []))
        extra_includes = list(cfg.get("include", []))
        eff_gi = bool(cfg.get("use_gitignore", True))
        gi_rules = load_gitignore_rules(repo) if eff_gi else []
        indexed_map: Dict[str, str] = {}
        for rel, sha in db.execute("SELECT path, sha FROM files").fetchall():
            indexed_map[rel] = sha
            norm = normalize_rel_path(rel)
            if not norm or norm.startswith(".."):
                stale_files.append(f"invalid:{rel}")
                continue
            fp = repo / norm
            if fp.is_symlink() or not is_within(fp, repo):
                stale_files.append(f"unsafe:{norm}")
            elif not fp.exists():
                stale_files.append(f"deleted:{norm}")
            else:
                try:
                    st = fp.stat()
                    f_max = max_bytes if explicit_max else (MAX_CODE_BYTES_DEFAULT if fp.suffix.lower() in CODE_EXTS else max_bytes)
                    if not stat.S_ISREG(st.st_mode) or st.st_size > f_max:
                        stale_files.append(f"skipped:{norm}")
                    elif hashlib.sha256(fp.read_bytes()).hexdigest() != sha:
                        stale_files.append(f"modified:{norm}")
                except OSError:
                    stale_files.append(f"unreadable:{norm}")

        # Detect newly added unindexed files on disk
        for dirpath, dirnames, filenames in os.walk(repo, topdown=True, followlinks=False):
            dp = Path(dirpath)
            rel_dir = "" if dp == repo else dp.relative_to(repo).as_posix()
            if eff_gi and rel_dir:
                gi_rules.extend(load_dir_gitignore(dp, rel_dir))
            dirnames[:] = [
                d for d in sorted(dirnames)
                if should_traverse_dir(f"{rel_dir}/{d}" if rel_dir else d, d, extra_excludes, gi_rules, extra_includes)
            ]
            for fname in sorted(filenames):
                rel = f"{rel_dir}/{fname}" if rel_dir else fname
                if rel in indexed_map:
                    continue
                full = dp / fname
                if is_ignored(rel, extra_excludes, gi_rules, extra_includes):
                    continue
                if full.is_symlink():
                    try:
                        rrel = full.resolve().relative_to(repo).as_posix()
                    except Exception:
                        continue
                    if is_ignored(rrel, extra_excludes, gi_rules, extra_includes):
                        continue
                if full.suffix.lower() not in SUPPORTED_EXTS and fname.lower() not in SUPPORTED_BASENAMES:
                    continue
                try:
                    st = full.stat()
                    if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                        continue
                    if is_binary_bytes(full.read_bytes()[:8192]):
                        continue
                except OSError:
                    continue
                stale_files.append(f"added:{rel}")
    db.close()
    try:
        sv = int(meta.get("schema_version", SCHEMA_VERSION))
    except (TypeError, ValueError):
        sv = SCHEMA_VERSION
    from idx_parsers import treesitter_backend
    ts_be = treesitter_backend()
    res: Dict[str, Any] = {
        "indexed_files": file_count, "symbols": sym_count, "resolved_edges": edge_count,
        "resolved_calls": call_count, "parser_backend": "tree-sitter" if ts_be != "stdlib" else "stdlib",
        "parser_backend_detail": ts_be,
        "total_tokens_est": total_tok, "fts5_enabled": has_fts, "schema_version": sv,
        "last_indexed_at": meta.get("last_indexed_at"), "indexed_git_head": meta.get("git_head"),
        "map": str(repo / ".agent-index" / "PROJECT_MAP.md"),
    }
    try:
        raw_tc = meta.get("toolchains_json")
        if raw_tc:
            parsed_tc = json.loads(raw_tc)
            if isinstance(parsed_tc, dict) and parsed_tc:
                res["toolchains"] = parsed_tc
    except Exception:
        pass
    if check_stale:
        res["stale_count"], res["stale_files"] = len(stale_files), stale_files[:30]
    return res
