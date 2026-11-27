"""Monorepo & workspace import-alias discovery (tsconfig paths, package.json workspaces, go.mod module paths)."""
from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from _ae_core import is_within

_TS_EXTS = ("", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", "/index.ts", "/index.tsx", "/index.js", "/index.jsx")


def _strip_jsonc(raw: str) -> str:
    """Strip // and /* */ comments and trailing commas from tsconfig.json/jsconfig.json without external deps."""
    out: List[str] = []
    i, n = 0, len(raw)
    in_str = False
    while i < n:
        ch = raw[i]
        nxt = raw[i + 1] if i + 1 < n else ""
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    return re.sub(r",\s*([}\]])", r"\1", cleaned)


def _safe_load_jsonc(path: Path, repo: Path) -> Optional[Dict[str, Any]]:
    if path.is_symlink() or not path.is_file() or not is_within(path, repo):
        return None
    try:
        data = json.loads(_strip_jsonc(path.read_text(encoding="utf-8", errors="replace")))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def load_workspace_aliases(repo: Path, indexed_paths: Set[str]) -> Dict[str, Any]:
    """Discover TS path aliases, npm/pnpm workspace packages, and Go module prefixes from indexed files."""
    repo_r = repo.resolve()
    ts_aliases: List[Tuple[str, str, List[str]]] = []  # (config_dir, pattern, targets)
    ts_base_urls: Dict[str, str] = {}
    pkg_entries: Dict[str, str] = {}  # package_name -> repo-relative entry path or dir
    go_modules: List[Tuple[str, str]] = []  # (module_prefix, mod_dir)

    for rel in sorted(indexed_paths):
        name = Path(rel).name.lower()
        rel_dir = "" if "/" not in rel else rel.rsplit("/", 1)[0]

        if name in ("tsconfig.json", "tsconfig.base.json", "jsconfig.json"):
            cfg = _safe_load_jsonc(repo_r / rel, repo_r)
            if cfg:
                co = cfg.get("compilerOptions") or {}
                if isinstance(co, dict):
                    base_url = str(co.get("baseUrl") or ".").strip()
                    resolved_base = posixpath.normpath(posixpath.join(rel_dir, base_url)) if rel_dir else posixpath.normpath(base_url)
                    if resolved_base == ".":
                        resolved_base = ""
                    ts_base_urls[rel_dir] = resolved_base
                    paths = co.get("paths") or {}
                    if isinstance(paths, dict):
                        for pat, tgts in paths.items():
                            if isinstance(tgts, list):
                                str_tgts = [str(t) for t in tgts if isinstance(t, str)]
                                if str_tgts:
                                    ts_aliases.append((resolved_base, str(pat), str_tgts))

        elif name == "package.json":
            pkg = _safe_load_jsonc(repo_r / rel, repo_r)
            if pkg and isinstance(pkg.get("name"), str) and pkg["name"].strip():
                pname = pkg["name"].strip()
                # Determine main entry point relative to package dir
                candidates: List[str] = []
                for key in ("types", "module", "main"):
                    if isinstance(pkg.get(key), str):
                        candidates.append(pkg[key])
                exports = pkg.get("exports")
                if isinstance(exports, str):
                    candidates.append(exports)
                elif isinstance(exports, dict):
                    dot = exports.get(".")
                    if isinstance(dot, str):
                        candidates.append(dot)
                    elif isinstance(dot, dict):
                        for subk in ("import", "default", "require", "types"):
                            if isinstance(dot.get(subk), str):
                                candidates.append(dot[subk])
                candidates.extend(["src/index.ts", "src/index.tsx", "src/index.js", "index.ts", "index.js"])
                chosen: Optional[str] = None
                for cand in candidates:
                    joined = posixpath.normpath(posixpath.join(rel_dir, cand)) if rel_dir else posixpath.normpath(cand)
                    for ext in ("", ".ts", ".tsx", ".js", ".jsx"):
                        if (joined + ext) in indexed_paths:
                            chosen = joined + ext
                            break
                    if chosen:
                        break
                pkg_entries[pname] = chosen or rel_dir

        elif name == "go.mod":
            fp = repo_r / rel
            if not fp.is_symlink() and fp.is_file() and is_within(fp, repo_r):
                try:
                    for line in fp.read_text(encoding="utf-8", errors="replace").splitlines():
                        m = re.match(r"^\s*module\s+(\S+)", line)
                        if m:
                            go_modules.append((m.group(1).strip('"'), rel_dir))
                            break
                except OSError:
                    pass

    return {
        "ts_aliases": ts_aliases,
        "ts_base_urls": ts_base_urls,
        "pkg_entries": pkg_entries,
        "go_modules": go_modules,
    }


def _match_ts_target(base_rel: str, all_paths: Set[str]) -> Optional[str]:
    norm = posixpath.normpath(base_rel).lstrip("./")
    for sfx in _TS_EXTS:
        cand = norm + sfx
        if cand in all_paths:
            return cand
    return None


def resolve_workspace_import(
    src_path: str,
    raw_target: str,
    all_paths: Set[str],
    ws: Optional[Dict[str, Any]],
) -> Optional[str]:
    """Resolve tsconfig path aliases, workspace package imports, and Go module imports."""
    if not ws or not raw_target:
        return None

    # 1. tsconfig / jsconfig path aliases (e.g. `@/components/Button` -> `src/components/Button.tsx`)
    for base_dir, pat, targets in ws.get("ts_aliases", ()):
        if "*" in pat:
            prefix, suffix = pat.split("*", 1)
            if raw_target.startswith(prefix) and raw_target.endswith(suffix):
                mid = raw_target[len(prefix) : (len(raw_target) - len(suffix) if suffix else len(raw_target))]
                for t in targets:
                    replaced = t.replace("*", mid)
                    joined = posixpath.join(base_dir, replaced) if base_dir else replaced
                    hit = _match_ts_target(joined, all_paths)
                    if hit:
                        return hit
        elif raw_target == pat:
            for t in targets:
                joined = posixpath.join(base_dir, t) if base_dir else t
                hit = _match_ts_target(joined, all_paths)
                if hit:
                    return hit

    # 2. Monorepo package.json workspace imports (`@acme/shared` or `@acme/shared/utils`)
    pkg_entries: Dict[str, str] = ws.get("pkg_entries", {})
    if raw_target in pkg_entries:
        entry = pkg_entries[raw_target]
        if entry in all_paths:
            return entry
        hit = _match_ts_target(entry, all_paths)
        if hit:
            return hit
    for pname, entry in pkg_entries.items():
        if raw_target.startswith(pname + "/"):
            sub = raw_target[len(pname) + 1 :]
            pkg_dir = entry.rsplit("/", 1)[0] if entry in all_paths and "/" in entry else entry
            # Try both package root and package/src
            for base_try in (posixpath.join(pkg_dir, sub), posixpath.join(pkg_dir, "src", sub)):
                hit = _match_ts_target(base_try, all_paths)
                if hit:
                    return hit

    # 3. Go module imports (`github.com/acme/proj/internal/auth` -> first .go file in `internal/auth/`)
    if src_path.endswith(".go"):
        for mod_prefix, mod_dir in ws.get("go_modules", ()):
            if raw_target == mod_prefix or raw_target.startswith(mod_prefix + "/"):
                sub = raw_target[len(mod_prefix) :].lstrip("/")
                target_dir = posixpath.normpath(posixpath.join(mod_dir, sub)) if mod_dir else sub
                prefix = (target_dir + "/") if target_dir and target_dir != "." else ""
                go_files = sorted(
                    p for p in all_paths
                    if p.endswith(".go") and not p.endswith("_test.go") and p != src_path
                    and ((not prefix and "/" not in p) or (prefix and p.startswith(prefix) and "/" not in p[len(prefix) :]))
                )
                if go_files:
                    return go_files[0]

    return None
