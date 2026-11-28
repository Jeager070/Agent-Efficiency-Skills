# Local Context Index — CLI Reference

## Contents
- Artifacts & Storage
- Subcommands & Flags
- Multi-Language Symbol Extraction
- Cache-Safe `PROJECT_MAP.md` Design
- Integration with Routing & Handoff

## Artifacts & Storage

Stored in `<repo>/.agent-index/` (keep gitignored):
- `index.sqlite3` — WAL-mode SQLite database (schema v6, locked via `.index.lock`, auto-recovers on corruption) containing `files`, `symbols`, `edges`, `calls`, `meta`, plus external-content FTS5 virtual table `files_fts` (`content='files'`) and `symbols_fts` with automatic CamelCase/snake_case/kebab-case `ident_tokens` splitting.
- `PROJECT_MAP.md` — Deterministic, token-budgeted overview (entrypoints, central hub modules, directory rollups, and `## Index Metadata` footer at the bottom so single-file edits preserve upper L1 prompt-cache sections).
- `config.json` — Optional per-repo overrides:
  ```json
  {
    "exclude": ["generated/*", "*.snap"],
    "include": ["dist/public-types.d.ts"],
    "max_file_bytes": 350000,
    "map_budget_tokens": 1500,
    "use_gitignore": true
  }
  ```
  *(Note: hard secret files like `.env`, `*.pem`, `*.key`, `*.tfstate*` cannot be overridden via `include`.)*

## Subcommands & Flags

Run via `python3 scripts/context_index.py <command> ...`:

### `index <repo>`
- `--force`: Re-parse all files even when SHA-256 matches (serialized safely via `.index.lock`).
- `--map-budget-tokens N`: Token ceiling for `PROJECT_MAP.md` (default `1500`).
- `--no-gitignore`: Ignore `.gitignore` patterns during traversal.
- `--quiet`: Suppress stdout summary.
- `--hook-format none|gemini|claude`: Emit `{}` on stdout for agent-runtime hooks (e.g., Gemini CLI `AfterTool`).

### `status <repo>`
- `--check-stale`: Hashes indexed paths against disk AND scans for newly added unindexed files (`modified:`, `deleted:`, `added:`).

### `map <repo>`
- `--max-tokens N`: Builds `PROJECT_MAP.md` if absent and prints it to stdout.

### `search <repo> "<query>"`
- `--limit N` (default `8`), `--lang <ext>`, `--path-prefix <dir/>`, `--max-tokens N`, `--format json|compact`.
- Unicode-aware query tokenization + hybrid FTS5 BM25 on `files_fts`/`symbols_fts`, exact path-token bonuses, and import-graph centrality.

### `symbols <repo> [pattern]`
- `--path <prefix>`, `--kind <kind>`, `--limit N` (default `30`), `--format json|compact`.

### `outline <repo> <rel-path>`
- `--format json|compact`: Returns deduplicated imports, symbol signatures, exact `start-end` line ranges, first-line docstrings, and `token_savings_pct` vs full file.

### `slice <repo> <target1> [target2 ...]`
- Supports 1 or more targets in one call (`a.py:foo b.py:Class.method c.py:40-95`, `src/lib.rs:Engine::run`), `--start N --end M`, or `--symbol <Name>` + `--context C` (default `2`).
- `--with-header`: Prepends compact file imports, top-level constants, and the enclosing class signature (for `Class.method` slices) within the token budget to prevent tunnel vision on module-level side effects.
- `--max-tokens N`: Fairly shares budget across multi-slice targets and hard-caps output tokens (`truncated: true`).
- `--format compact|json` (default `compact`).
- Always reads live disk content, respects root + nested `.gitignore` (with `!` negation), flags `index_stale: true`, and **re-parses live disk on-the-fly** if stale when resolving symbols.

### `trace-pack <repo>`
- `--file <log>` / `--text "..."` / stdin, `--budget-tokens N` (default `1800`), `--max-frames N` (default `6`), `--context C` (default `3`), `--format md|json`.
- Parses Python, JS/TS/V8, Go, Rust, Java/Kotlin/Scala, and linter stacktraces, filters out external/stdlib frames, resolves enclosing in-repo symbols (or an asymmetric pre-crash biased window `-6/+3` on long functions), marks exact frame lines with `>>>`, and packs within `budget_tokens`.

### `tests-for <repo> [paths...]`
- `--base <ref>` (default `HEAD`), `--depth N` (default `2`), `--max-tests N` (default `15`), `--format compact|json|cmd`.
- Combines direct test edits, reverse import graph, reverse symbol call graph, filename stem matching, and FTS5 symbol references to output minimal affected test files + suggested runner command.

### `run <repo> [--budget-tokens 800] [--verbose] [--no-trace-slices] [--trace-budget-tokens N] -- <cmd...>`
- Executes `<cmd>`, archives redacted full log to `.agent-state/logs/` or `.agent-index/logs/` (20-file rotation), compresses verbose output while preserving fixture/setup warnings (plus an explicit omission notice if warnings exceed budget), and automatically attaches failing in-repo `trace-pack` slices on non-zero exit.
- `--verbose`: Widens pre-error/warning context and raises the default budget (`1600` tok) for tricky debugging runs.

### `refs <repo> <symbol-or-path>`
- `--limit N` (default `25`), `--format json|compact`.

### `deps <repo> <rel-path>`
- `--depth N` (default `1`), `--format json|compact`.
- Returns outgoing `imports`, incoming `imported_by`, and `blast_radius_dependents`.

### `callgraph <repo> <symbol>`
- `--direction both|callers|callees` (default `both`), `--depth N` (default `2`), `--limit N` (default `40`), `--lsp`, `--format compact|json`.
- Reports explicit `resolution_mode`: `ast-syntax-name-matched` / `heuristic-regex-name-matched` by default, or `type-checked-lsp` when `--lsp` queries an installed local LSP server (`typescript-language-server`, `pyright-langserver`, `rust-analyzer`, `gopls`) with automatic index fallback.

### `changed <repo>`
- `--base <ref>` (default `HEAD`): Lists git-changed files (handles spaces & Unicode via `core.quotepath=false`, automatically excludes `.agent-index/` and `.agent-state/`).

### `pack <repo> "<query>"`
- `--budget-tokens N` (default `2500`), `--include-map`, `--files a.py,b.py`, `--format md|json` (default `md`).
- Strictly budgets markdown headers and `<untrusted_repo_data>` framing so actual rendered Markdown stays `<= budget_tokens`.

### `watch <repo>`
- `--debounce <sec>` (default `0.5`). Requires optional `watchdog` package.

## Multi-Language Symbol Extraction

- **Python (`.py`, `.pyi`)**: Single-pass `ast` parser (decorators included in `start_line`, classes, functions, async functions, qualified `Class.method`, signatures, docstrings, exact `end_lineno`, imports).
- **JS/TS/Web (`.js`, `.jsx`, `.ts`, `.tsx`, `.mjs`, `.cjs`, `.vue`, `.svelte`, `.astro`)**: Classes, **qualified `Class.method` class methods**, interfaces, types, enums, generic functions, arrow functions, ESM/CJS imports + string/comment-aware brace matching.
- **Go (`.go`)**: Receiver methods (`Struct.Method`), generic functions (`func F[T any](...)`), types, imports + string/comment-aware brace matching.
- **Rust (`.rs`)**: `impl [Trait for] Struct` qualified methods (`Struct.fn` / `Struct::fn`), structs, enums, traits, `use`/`mod` + string/comment-aware brace matching.
- **Ruby (`.rb`)**: Classes, modules, `def` methods with `end`-depth block tracking.
- **Java / Kotlin / C# / C / C++ / Swift / PHP / Scala / Dart / Solidity / Groovy / Shell**: Classes/structs/functions + string/comment-aware brace matching.
- **Markdown / JSON / YAML / TOML**: Headings (`h1`–`h4`, ignoring `#` inside fenced code blocks) and top-level config keys/sections.

## Cache-Safe `PROJECT_MAP.md` Design

`PROJECT_MAP.md` is rewritten only on actual file changes, omits wall-clock timestamps, and places repo-wide counts and the SHA-256 fingerprint in a footer at the **bottom** so edits to a single file maximize prefix-cache preservation.

## Integration with Routing & Handoff

1. Run `deps <repo> <path> --format compact` → pass `blast_radius_dependents` to `route_task.py --dependents-count`.
2. Slice handoff entry points directly via `slice <repo> src/auth.py:42-90`.
3. Run `changed <repo>` during handoff review to inspect only the delta.
