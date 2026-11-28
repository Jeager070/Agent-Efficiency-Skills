"""Incremental SHA-256 repository indexer (locked, workspace-aware, call-graph, auto git-exclude) & watcher."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from _ae_core import atomic_write_text, ensure_git_info_exclude, estimate_tokens, file_lock, git_cmd, normalize_rel_path, redact_secrets, sanitize_inline
from idx_db import (
    assert_not_symlink_artifact,
    build_project_map,
    db_open,
    detect_local_toolchains,
    ensure_safe_artifact_dir,
    fts_delete_all_files,
    fts_delete_file,
    fts_insert_file,
    split_identifier_tokens,
)
from idx_ignore import (
    DATA_DUMP_EXTS,
    DATA_DUMP_MAX_BYTES,
    DEFAULT_MAP_BUDGET_TOKENS,
    EXCLUDED_DIRS,
    MAX_BYTES_DEFAULT,
    MAX_CODE_BYTES_DEFAULT,
    MAX_STORED_CONTENT_BYTES,
    SUPPORTED_BASENAMES,
    SUPPORTED_EXTS,
    GitIgnoreRule,
    is_binary_bytes,
    is_context_trap_filename,
    is_explicitly_included,
    is_ignored,
    is_minified_blob,
    is_minified_filename,
    load_dir_gitignore,
    load_gitignore_rules,
    load_repo_config,
    should_traverse_dir,
)
from idx_parsers import CODE_EXTS, extract_calls, extract_file_metadata, resolve_import_edge
from idx_workspace import load_workspace_aliases


def _resolve_call_targets(
    db: Any,
    changed_paths: Set[str],
    rebuild_all: bool,
) -> None:
    """Resolve `calls.dst_path` and `calls.dst_symbol` using same-file -> imported-files -> unique-global priority."""
    sym_by_name: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    sym_by_file_name: Dict[Tuple[str, str], str] = {}
    for p, name, qname in db.execute("SELECT path, name, qualified_name FROM symbols WHERE kind IN ('function','async_function','method','class')"):
        sym_by_name[name].append((p, qname))
        sym_by_file_name[(p, name)] = qname

    imports_by_src: Dict[str, Set[str]] = defaultdict(set)
    for src, dst in db.execute("SELECT src_path, dst_path FROM edges WHERE dst_path IS NOT NULL"):
        imports_by_src[src].add(dst)

    if rebuild_all:
        rows = db.execute("SELECT rowid, src_path, callee_name FROM calls").fetchall()
    elif changed_paths:
        ph = ",".join("?" for _ in changed_paths)
        rows = db.execute(f"SELECT rowid, src_path, callee_name FROM calls WHERE src_path IN ({ph})", list(changed_paths)).fetchall()
    else:
        return

    updates: List[Tuple[Optional[str], Optional[str], int]] = []
    for rid, src_p, callee in rows:
        dst_p: Optional[str] = None
        dst_s: Optional[str] = None
        if (src_p, callee) in sym_by_file_name:
            dst_p, dst_s = src_p, sym_by_file_name[(src_p, callee)]
        else:
            cands = sym_by_name.get(callee, [])
            if cands:
                imp_set = imports_by_src.get(src_p, set())
                in_imp = [(cp, cq) for cp, cq in cands if cp in imp_set]
                if len(in_imp) == 1:
                    dst_p, dst_s = in_imp[0]
                elif len(in_imp) > 1:
                    dst_p, dst_s = in_imp[0]
                elif len(cands) == 1:
                    dst_p, dst_s = cands[0]
        updates.append((dst_p, dst_s, rid))
    if updates:
        db.executemany("UPDATE calls SET dst_path=?, dst_symbol=? WHERE rowid=?", updates)


def _iter_candidate_files(
    repo: Path,
    eff_gi: bool,
    extra_excludes: List[str],
    gi_rules: List[GitIgnoreRule],
    extra_includes: List[str],
) -> Tuple[List[Tuple[str, Path]], int]:
    """Collect candidate files via fast `git ls-files` in git repos, falling back to `os.walk`."""
    if eff_gi and not extra_includes and (repo / ".git").exists():
        try:
            r = subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                cwd=str(repo),
                capture_output=True,
                timeout=15,
            )
            if r.returncode == 0:
                candidates: List[Tuple[str, Path]] = []
                skipped = 0
                for raw_entry in r.stdout.split(b"\x00"):
                    if not raw_entry:
                        continue
                    rel = normalize_rel_path(raw_entry.decode("utf-8", errors="replace"))
                    if not rel:
                        continue
                    if is_ignored(rel, extra_excludes, (), extra_includes):
                        skipped += 1
                        continue
                    candidates.append((rel, repo / rel))
                candidates.sort(key=lambda item: item[0])
                return candidates, skipped
        except Exception:
            pass

    candidates = []
    skipped = 0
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
            if is_ignored(rel, extra_excludes, gi_rules, extra_includes):
                skipped += 1
                continue
            candidates.append((rel, dp / fname))
    return candidates, skipped


def index(
    repo: Path,
    force: bool = False,
    map_budget_tokens: Optional[int] = None,
    use_gitignore: Optional[bool] = None,
    auto_git_exclude: Optional[bool] = None,
) -> Dict[str, Any]:
    repo = repo.resolve()
    idx_dir = ensure_safe_artifact_dir(repo)
    cfg_path = idx_dir / "config.json"
    cfg = load_repo_config(repo)

    extra_excludes = list(cfg.get("exclude", []))
    extra_includes = list(cfg.get("include", []))
    explicit_max_bytes = bool(cfg.get("_explicit_max_file_bytes", False))
    max_bytes = int(cfg.get("max_file_bytes", MAX_BYTES_DEFAULT))
    eff_budget = int(map_budget_tokens if map_budget_tokens is not None else cfg.get("map_budget_tokens", DEFAULT_MAP_BUDGET_TOKENS))
    eff_gi = use_gitignore if use_gitignore is not None else bool(cfg.get("use_gitignore", True))
    eff_git_excl = auto_git_exclude if auto_git_exclude is not None else bool(cfg.get("auto_git_exclude", True))
    gi_rules: List[GitIgnoreRule] = load_gitignore_rules(repo) if eff_gi else []
    git_excluded = ensure_git_info_exclude(repo, (".agent-index/",)) if eff_git_excl else False

    with file_lock(idx_dir / ".index.lock"):
        db, has_fts = db_open(repo, read_only=False)
        try:
            if force and has_fts:
                fts_delete_all_files(db)
                db.execute("DELETE FROM symbols_fts")
            if force:
                db.execute("DELETE FROM calls")

            seen: Set[str] = set()
            changed_paths: Set[str] = set()
            added_paths: Set[str] = set()
            skipped_large: List[Dict[str, Any]] = []
            changed = unchanged = 0
            now_wall = time.time()
            existing_meta: Dict[str, Tuple[int, str, int, float]] = {}
            if not force:
                existing_meta = {
                    r[0]: (int(r[1]), str(r[2]), int(r[3]), float(r[4]))
                    for r in db.execute("SELECT path, id, sha, size, mtime FROM files")
                }
            candidates, skipped = _iter_candidate_files(repo, eff_gi, extra_excludes, gi_rules, extra_includes)

            for rel, full in candidates:
                fname = full.name
                if full.is_symlink():
                    try:
                        resolved_rel = full.resolve().relative_to(repo).as_posix()
                    except Exception:
                        skipped += 1
                        continue
                    if is_ignored(resolved_rel, extra_excludes, gi_rules, extra_includes):
                        skipped += 1
                        continue
                explicit_inc = is_explicitly_included(rel, extra_includes)
                if not explicit_inc:
                    if is_minified_filename(rel):
                        skipped += 1
                        try:
                            sz = full.stat().st_size
                        except OSError:
                            sz = 0
                        skipped_large.append({"path": rel, "bytes": sz, "reason": "minified_blob"})
                        continue
                    if is_context_trap_filename(rel):
                        skipped += 1
                        try:
                            sz = full.stat().st_size
                        except OSError:
                            sz = 0
                        skipped_large.append({"path": rel, "bytes": sz, "reason": "context_trap"})
                        continue
                    if full.suffix.lower() in DATA_DUMP_EXTS:
                        try:
                            st_d = full.stat()
                            if stat.S_ISREG(st_d.st_mode) and st_d.st_size > DATA_DUMP_MAX_BYTES:
                                skipped += 1
                                skipped_large.append({"path": rel, "bytes": st_d.st_size, "reason": "large_data_dump"})
                                continue
                        except OSError:
                            skipped += 1
                            continue
                ext_low = full.suffix.lower()
                if ext_low not in SUPPORTED_EXTS and fname.lower() not in SUPPORTED_BASENAMES:
                    skipped += 1
                    continue
                file_max_bytes = max_bytes if explicit_max_bytes else (MAX_CODE_BYTES_DEFAULT if ext_low in CODE_EXTS else max_bytes)
                try:
                    st = full.stat()
                    if not stat.S_ISREG(st.st_mode):
                        skipped += 1
                        continue
                    if st.st_size > file_max_bytes:
                        skipped += 1
                        skipped_large.append({"path": rel, "bytes": st.st_size, "reason": "exceeds_max_file_bytes"})
                        continue
                    if not force and rel in existing_meta:
                        _oid, _osha, old_size, old_mtime = existing_meta[rel]
                        if st.st_size == old_size and abs(st.st_mtime - old_mtime) < 1e-6 and (now_wall - st.st_mtime) > 2.0:
                            seen.add(rel)
                            unchanged += 1
                            continue
                    raw = full.read_bytes()
                except OSError:
                    skipped += 1
                    continue
                if is_binary_bytes(raw):
                    skipped += 1
                    continue
                if is_minified_blob(raw):
                    skipped += 1
                    skipped_large.append({"path": rel, "bytes": len(raw), "reason": "minified_blob"})
                    continue

                digest = hashlib.sha256(raw).hexdigest()
                seen.add(rel)
                old_row = db.execute(
                    "SELECT id, sha, summary, symbols_text, content, ident_tokens FROM files WHERE path=?",
                    (rel,),
                ).fetchone()
                if old_row and old_row[1] == digest and not force:
                    db.execute("UPDATE files SET mtime=? WHERE id=?", (st.st_mtime, old_row[0]))
                    unchanged += 1
                    continue

                content = redact_secrets(raw.decode("utf-8", errors="replace"))
                lang = ext_low.lstrip(".") or fname.lower()
                line_count = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
                syms, raw_imports, summary = extract_file_metadata(content, lang, already_redacted=True)
                raw_calls = extract_calls(content, lang, syms)
                sym_text = " ".join(f"{s[0]} {s[1]} {s[5]}" for s in syms)
                file_ident = split_identifier_tokens(f"{rel} {sym_text} {content}", max_tokens=2000)
                stored_content = content if len(raw) <= MAX_STORED_CONTENT_BYTES else content[:65_536]

                if old_row or force:
                    db.execute("DELETE FROM symbols WHERE path=?", (rel,))
                    if not force:
                        db.execute("DELETE FROM calls WHERE src_path=?", (rel,))
                else:
                    added_paths.add(rel)
                if has_fts and old_row and not force:
                    fts_delete_file(db, old_row[0], rel, old_row[2], old_row[3], old_row[4], old_row[5])
                    db.execute("DELETE FROM symbols_fts WHERE path=?", (rel,))

                dedup_imps = list(dict.fromkeys(i for i, _ in raw_imports))
                cur = db.execute(
                    "INSERT OR REPLACE INTO files(path, sha, size, lines, tokens_est, mtime, language, summary, imports_json, content, symbols_text, ident_tokens) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rel, digest, len(raw), line_count, estimate_tokens(content), st.st_mtime, lang, summary, json.dumps(dedup_imps, ensure_ascii=False), stored_content, sym_text, file_ident),
                )
                new_rowid = int(cur.lastrowid)
                if syms:
                    db.executemany("INSERT INTO symbols(path, name, qualified_name, kind, line, end_line, signature, doc) VALUES(?,?,?,?,?,?,?,?)", [(rel, *s) for s in syms])
                if raw_calls:
                    db.executemany("INSERT INTO calls(src_path, src_symbol, callee_name, dst_path, dst_symbol, line) VALUES(?,?,?,NULL,NULL,?)", [(rel, sq, cn, ln) for sq, cn, ln in raw_calls])
                if has_fts:
                    fts_insert_file(db, new_rowid, rel, summary, sym_text, stored_content, file_ident)
                    if syms:
                        db.executemany(
                            "INSERT INTO symbols_fts(path, name, qualified_name, kind, signature, doc, ident_tokens) VALUES(?,?,?,?,?,?,?)",
                            [(rel, s[0], s[1], s[2], s[5], s[6], split_identifier_tokens(f"{s[0]} {s[1]} {s[5]}", max_tokens=60)) for s in syms],
                        )
                changed += 1
                changed_paths.add(rel)

            existing_rows = db.execute("SELECT id, path, summary, symbols_text, content, ident_tokens FROM files").fetchall()
            removed: Set[str] = set()
            for fid, rel, sm, stxt, ct, itok in existing_rows:
                if rel in seen:
                    continue
                removed.add(rel)
                if has_fts:
                    fts_delete_file(db, fid, rel, sm, stxt, ct, itok)
                    db.execute("DELETE FROM symbols_fts WHERE path=?", (rel,))
                db.execute("DELETE FROM files WHERE id=?", (fid,))
                db.execute("DELETE FROM symbols WHERE path=?", (rel,))
                db.execute("DELETE FROM edges WHERE src_path=? OR dst_path=?", (rel, rel))
                db.execute("DELETE FROM calls WHERE src_path=? OR dst_path=?", (rel, rel))

            if changed > 0 or removed or force:
                ws_aliases = load_workspace_aliases(repo, seen)
                stem_idx: Dict[str, List[str]] = defaultdict(list)
                for p in seen:
                    if Path(p).suffix.lower() in CODE_EXTS:
                        stem_idx[Path(p).stem].append(p)
                inc_only = not force and not removed and not added_paths and 0 < len(changed_paths) <= 50
                if inc_only:
                    ph = ",".join("?" for _ in changed_paths)
                    db.execute(f"DELETE FROM edges WHERE src_path IN ({ph})", list(changed_paths))
                    edge_src_rows = db.execute(f"SELECT path, imports_json FROM files WHERE path IN ({ph})", list(changed_paths)).fetchall()
                else:
                    db.execute("DELETE FROM edges")
                    edge_src_rows = db.execute("SELECT path, imports_json FROM files").fetchall()
                for p, imp_json in edge_src_rows:
                    try:
                        imps = json.loads(imp_json)
                    except Exception:
                        imps = []
                    batch, seen_e = [], set()
                    resolved_map: List[Tuple[str, Optional[str]]] = [(raw_imp, resolve_import_edge(p, raw_imp, seen, stem_idx, workspace_aliases=ws_aliases)) for raw_imp in imps]
                    unresolved_roots = {raw_imp for raw_imp, dst in resolved_map if dst is None and "." not in raw_imp}
                    for raw_imp, dst in resolved_map:
                        if dst is None and "." in raw_imp and raw_imp.split(".", 1)[0] in unresolved_roots:
                            continue
                        key = (dst if dst is not None else raw_imp, dst)
                        if key not in seen_e:
                            seen_e.add(key)
                            batch.append((p, raw_imp, dst, "import"))
                    if batch:
                        db.executemany("INSERT INTO edges(src_path, dst_raw, dst_path, kind) VALUES(?,?,?,?)", batch)
                _resolve_call_targets(db, changed_paths, rebuild_all=(not inc_only))

            total_files = db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            total_symbols = db.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
            total_edges = db.execute("SELECT COUNT(*) FROM edges WHERE dst_path IS NOT NULL").fetchone()[0]
            total_calls = db.execute("SELECT COUNT(*) FROM calls WHERE dst_path IS NOT NULL").fetchone()[0]
            total_tokens = db.execute("SELECT COALESCE(SUM(tokens_est), 0) FROM files").fetchone()[0]
            db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('repo_root', ?)", (str(repo),))
            db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_indexed_at', ?)", (time.strftime("%Y-%m-%dT%H:%M:%S%z"),))
            db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('total_tokens_est', ?)", (str(total_tokens),))
            prev_tc_row = db.execute("SELECT value FROM meta WHERE key='toolchains_json'").fetchone()
            prev_tc_json = prev_tc_row[0] if prev_tc_row and prev_tc_row[0] else "{}"
            toolchains = detect_local_toolchains(repo)
            tc_json = json.dumps(toolchains, sort_keys=True, ensure_ascii=False) if toolchains else "{}"
            toolchains_changed = tc_json != prev_tc_json
            db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('toolchains_json', ?)", (tc_json,))
            try:
                r_hd = git_cmd(repo, ["rev-parse", "--short", "HEAD"])
                if r_hd.returncode == 0 and r_hd.stdout.strip():
                    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('git_head', ?)", (sanitize_inline(r_hd.stdout),))
            except Exception:
                pass
            db.commit()

            map_path = idx_dir / "PROJECT_MAP.md"
            assert_not_symlink_artifact(map_path, repo)
            map_updated = False
            if changed > 0 or removed or force or toolchains_changed or not map_path.exists() or map_budget_tokens is not None:
                map_text = build_project_map(repo, db, budget_tokens=eff_budget)
                if not map_path.exists() or map_path.read_text(encoding="utf-8") != map_text:
                    atomic_write_text(map_path, map_text)
                    map_updated = True

            if not cfg_path.exists() and not cfg_path.is_symlink():
                init_cfg = {k: v for k, v in cfg.items() if k not in ("max_file_bytes", "_explicit_max_file_bytes")}
                atomic_write_text(cfg_path, json.dumps(init_cfg, indent=2) + "\n")
        finally:
            db.close()

    res: Dict[str, Any] = {
        "indexed": total_files, "symbols": total_symbols, "resolved_edges": total_edges,
        "resolved_calls": total_calls, "total_tokens_est": total_tokens, "changed": changed,
        "unchanged": unchanged, "removed": len(removed), "skipped": skipped,
        "skipped_large_count": len(skipped_large),
        "skipped_large": skipped_large[:10],
        "fts5_enabled": has_fts, "git_excluded": git_excluded,
        "map_updated": map_updated, "map_path": str(map_path),
    }
    if toolchains:
        res["toolchains"] = toolchains
    return res


def run_watch(repo: Path, debounce: float = 0.5) -> None:
    try:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
    except ImportError:
        raise SystemExit("Install optional watcher dependency: pip install watchdog")

    cfg = load_repo_config(repo)
    extra = list(cfg.get("exclude", []))
    extra_inc = list(cfg.get("include", []))
    gi = load_gitignore_rules(repo) if cfg.get("use_gitignore", True) else []
    timer_lock, reindex_lock = threading.Lock(), threading.Lock()
    timer_holder: List[Optional[threading.Timer]] = [None]

    def trigger() -> None:
        with timer_lock:
            timer_holder[0] = None
        with reindex_lock:
            res = index(repo)
            if res["changed"] or res["removed"]:
                print(json.dumps({"event": "reindexed", "changed": res["changed"], "removed": res["removed"]}), flush=True)

    def matches(raw_p: Optional[str]) -> bool:
        if not raw_p:
            return False
        try:
            rel = Path(raw_p).resolve().relative_to(repo).as_posix()
        except Exception:
            return False
        return not is_ignored(rel, extra, gi, extra_inc)

    class Handler(FileSystemEventHandler):
        def on_any_event(self, event: Any) -> None:
            if getattr(event, "is_directory", False):
                return
            if not (matches(getattr(event, "src_path", None)) or matches(getattr(event, "dest_path", None))):
                return
            with timer_lock:
                if timer_holder[0] is not None:
                    timer_holder[0].cancel()
                t = threading.Timer(debounce, trigger)
                t.daemon = True
                timer_holder[0] = t
                t.start()

    print(json.dumps(index(repo)), flush=True)
    obs = Observer()
    obs.schedule(Handler(), str(repo), recursive=True)
    obs.start()
    print(f"Watching {repo} (debounce={debounce}s); Ctrl+C to stop.", file=sys.stderr, flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        with timer_lock:
            if timer_holder[0] is not None:
                timer_holder[0].cancel()
                timer_holder[0] = None
        obs.stop()
    obs.join()
