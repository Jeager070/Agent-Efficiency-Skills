"""Exclusion rules, .gitignore handling (with nested dirs & negation), repo config loading & binary detection."""
from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import Any, Dict, List, Sequence, Set, Tuple

from _ae_core import HARD_SECRET_PATH_RE, is_secret_path, is_within, normalize_rel_path

MAX_BYTES_DEFAULT = 350_000
MAX_CODE_BYTES_DEFAULT = 2_500_000  # Allow large source files (e.g., 30k-line C++/TS) for symbol/outline/slice indexing
MAX_STORED_CONTENT_BYTES = 350_000  # Cap raw content stored in SQLite for giant code files (slice reads live from disk)
DATA_DUMP_MAX_BYTES = 100_000
DATA_DUMP_EXTS: Set[str] = {".json", ".csv", ".txt", ".xml"}
CONTEXT_TRAP_EXTS: Set[str] = {".spv", ".bin", ".o", ".obj", ".a", ".dylib", ".so", ".dll", ".exe", ".map"}
DEFAULT_MAP_BUDGET_TOKENS = 1_500

# Directories excluded at any depth
EXCLUDED_DIRS: Set[str] = {
    ".git", ".hg", ".svn", ".venv", "venv", ".tox", ".mypy_cache", ".ruff_cache",
    ".pytest_cache", "__pycache__", "node_modules", ".next", ".nuxt", ".svelte-kit",
    ".turbo", ".cache", "coverage", ".idea", ".vscode", ".agent-index", ".agent-state",
    "Pods", ".gradle", ".aws", ".kube", ".docker", "CMakeFiles",
}

# Build/output/env directories excluded by default only at repo root (not inside `src/env/`, `src/build/`, `src/out/`)
ROOT_EXCLUDED_DIRS: Set[str] = {"env", "dist", "build", "out", "target", "vendor"}

# Nested vendored dependency / CMake build trees excluded unless explicitly matched by config `include`
VENDOR_EXCLUDED_DIRS: Set[str] = {"third_party", "3rdparty", "3rd_party", "submodules"}

SUPPORTED_EXTS: Set[str] = {
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".java", ".kt", ".kts", ".go", ".rs", ".c", ".h", ".cpp", ".hpp", ".cc", ".hh",
    ".cxx", ".hxx", ".inl", ".ipp", ".ixx", ".cppm", ".m", ".mm", ".cu", ".cuh",
    ".glsl", ".vert", ".frag", ".comp", ".geom", ".tesc", ".tese", ".hlsl", ".hlsli", ".wgsl", ".metal",
    ".cs", ".php", ".rb", ".swift", ".scala", ".sh", ".bash", ".zsh", ".ps1", ".sql",
    ".html", ".htm", ".css", ".scss", ".sass", ".less", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".cmake", ".md", ".mdx", ".rst", ".txt", ".xml", ".graphql",
    ".gql", ".proto", ".tf", ".hcl", ".dockerfile",
    ".vue", ".svelte", ".astro", ".dart", ".zig", ".lua", ".ex", ".exs", ".sol",
    ".prisma", ".nix", ".groovy",
}

SUPPORTED_BASENAMES: Set[str] = {
    "makefile", "dockerfile", "justfile", "procfile", "gemfile", "rakefile",
    "cmakelists.txt", "build", "workspace", "go.mod", "go.work",
    ".env.example", ".env.sample", ".env.template",
}

ENTRYPOINT_NAMES: Set[str] = {
    "readme.md", "skill.md", "agents.md", "claude.md", "pyproject.toml", "package.json",
    "cargo.toml", "go.mod", "makefile", "dockerfile", "docker-compose.yml", "docker-compose.yaml",
    "main.py", "app.py", "cli.py", "server.py", "index.ts", "index.js", "main.ts", "main.go", "main.rs", "lib.rs",
}

GitIgnoreRule = Tuple[str, str, bool]  # (base_dir, pattern, is_negated)


def _parse_gitignore_file(path: Path, base_dir: str) -> List[GitIgnoreRule]:
    if path.is_symlink() or not path.is_file():
        return []
    out: List[GitIgnoreRule] = []
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            negated = False
            if line.startswith("!"):
                negated = True
                line = line[1:].strip()
            if not line:
                continue
            out.append((base_dir, line.rstrip("/"), negated))
    except OSError:
        pass
    return out


def load_gitignore_rules(repo: Path) -> List[GitIgnoreRule]:
    rules: List[GitIgnoreRule] = []
    for path in (repo / ".git" / "info" / "exclude", repo / ".gitignore"):
        rules.extend(_parse_gitignore_file(path, ""))
    return rules


def load_dir_gitignore(dirpath: Path, rel_dir: str) -> List[GitIgnoreRule]:
    if not rel_dir:
        return []
    return _parse_gitignore_file(dirpath / ".gitignore", rel_dir)


def load_ancestor_gitignore_rules(repo: Path, rel_path: str) -> List[GitIgnoreRule]:
    """Load root .gitignore plus every nested .gitignore along the ancestor directories of `rel_path`."""
    repo_r = repo.resolve()
    rules = load_gitignore_rules(repo_r)
    norm = normalize_rel_path(rel_path)
    if not norm or "/" not in norm:
        return rules
    parts = norm.split("/")[:-1]
    cur = repo_r
    rel_parts: List[str] = []
    for seg in parts:
        cur = cur / seg
        rel_parts.append(seg)
        if cur.is_symlink() or not cur.is_dir():
            break
        rules.extend(load_dir_gitignore(cur, "/".join(rel_parts)))
    return rules


def _matches_gitignore(rel: str, base_dir: str, pattern: str) -> bool:
    if base_dir:
        if rel == base_dir or not rel.startswith(base_dir + "/"):
            return False
        sub_rel = rel[len(base_dir) + 1 :]
    else:
        sub_rel = rel
    anchored = pattern.startswith("/")
    pat = pattern.lstrip("/")
    if pat.startswith("**/") and _matches_gitignore(sub_rel, "", pat[3:]):
        return True
    if anchored:
        return fnmatch.fnmatch(sub_rel, pat) or fnmatch.fnmatch(sub_rel, f"{pat}/*")
    if "/" not in pat:
        return any(fnmatch.fnmatch(part, pat) for part in sub_rel.split("/"))
    return (
        fnmatch.fnmatch(sub_rel, pat)
        or fnmatch.fnmatch(sub_rel, f"{pat}/*")
        or fnmatch.fnmatch(sub_rel, f"*/{pat}")
        or fnmatch.fnmatch(sub_rel, f"*/{pat}/*")
    )


def load_repo_config(repo: Path) -> Dict[str, Any]:
    cfg_path = repo / ".agent-index" / "config.json"
    cfg: Dict[str, Any] = {
        "exclude": [], "include": [], "max_file_bytes": MAX_BYTES_DEFAULT,
        "map_budget_tokens": DEFAULT_MAP_BUDGET_TOKENS, "use_gitignore": True,
        "auto_git_exclude": True,
    }
    if not cfg_path.is_symlink() and cfg_path.is_file() and is_within(cfg_path, repo):
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                # Upgrade untouched 1.4.0–1.4.2 legacy auto-written 1.5 MB default seamlessly
                if (
                    loaded.get("max_file_bytes") == 1_500_000
                    and not loaded.get("exclude")
                    and not loaded.get("include")
                    and loaded.get("map_budget_tokens", 1500) == 1500
                    and loaded.get("use_gitignore", True) is True
                ):
                    loaded = dict(loaded)
                    loaded["max_file_bytes"] = 4_000_000
                if "max_file_bytes" in loaded:
                    cfg["_explicit_max_file_bytes"] = True
                cfg.update(loaded)
        except Exception:
            pass
    return cfg


def is_ignored(
    rel: str,
    extra_excludes: Sequence[str] = (),
    gitignore_rules: Sequence[Any] = (),
    extra_includes: Sequence[str] = (),
) -> bool:
    norm = normalize_rel_path(rel)
    if not norm:
        return True
    parts = norm.split("/")
    if any(p == ".." or p in EXCLUDED_DIRS for p in parts):
        return True
    # Hard secrets (.env, .pem, .key, .tfstate, service-account JSON) can NEVER be included
    if HARD_SECRET_PATH_RE.search(norm):
        return True
    # Explicit config allowlist overrides soft secret names, root build/vendor dirs, and gitignore
    explicitly_allowed = any(_matches_gitignore(norm, "", pat) for pat in extra_includes)
    if explicitly_allowed:
        return False
    if parts[0] in ROOT_EXCLUDED_DIRS:
        return True
    if any(p.lower() in VENDOR_EXCLUDED_DIRS or p.lower().startswith("cmake-build-") for p in parts):
        return True
    if is_secret_path(norm):
        return True
    for pat in extra_excludes:
        if _matches_gitignore(norm, "", pat):
            return True
    ignored = False
    for rule in gitignore_rules:
        if isinstance(rule, tuple) and len(rule) == 3:
            base_dir, pat, negated = rule
        elif isinstance(rule, tuple) and len(rule) == 2:
            base_dir, pat, negated = rule[0], rule[1], False
        else:
            base_dir, pat, negated = "", str(rule), False
        if _matches_gitignore(norm, base_dir, pat):
            ignored = not negated
    return ignored


def should_traverse_dir(
    sub_rel: str,
    dirname: str,
    extra_excludes: Sequence[str] = (),
    gitignore_rules: Sequence[Any] = (),
    extra_includes: Sequence[str] = (),
) -> bool:
    """Return True if `os.walk` should descend into `sub_rel`, respecting nested `extra_includes`."""
    if dirname == ".." or dirname in EXCLUDED_DIRS:
        return False
    norm = normalize_rel_path(sub_rel)
    for pat in extra_includes:
        p = pat.lstrip("/")
        if _matches_gitignore(norm, "", pat) or p.startswith(norm + "/"):
            return True
    return not is_ignored(norm, extra_excludes, gitignore_rules, extra_includes)


def is_explicitly_included(rel: str, extra_includes: Sequence[str] = ()) -> bool:
    norm = normalize_rel_path(rel)
    if not norm or not extra_includes:
        return False
    return any(_matches_gitignore(norm, "", pat) for pat in extra_includes)


def is_minified_filename(rel: str) -> bool:
    name = Path(rel).name.lower()
    return ".min." in name and name.endswith((".js", ".mjs", ".cjs", ".css"))


def is_context_trap_filename(rel: str) -> bool:
    p = Path(rel)
    name = p.name.lower()
    if p.suffix.lower() in CONTEXT_TRAP_EXTS:
        return True
    if name.endswith((".js.map", ".css.map")):
        return True
    return False


def is_binary_bytes(raw: bytes) -> bool:
    return b"\x00" in raw[:8192]


def is_minified_blob(raw: bytes, *, min_bytes: int = 250_000, max_avg_line_bytes: int = 500) -> bool:
    """Detect huge minified/single-line assets so 30k-line handwritten code indexes cleanly without bundle bloat."""
    if len(raw) < min_bytes:
        return False
    sample = raw[:16384]
    newlines = sample.count(b"\n")
    return (len(sample) / max(1, newlines)) > max_avg_line_bytes
