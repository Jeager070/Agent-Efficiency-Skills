# Changelog

All notable changes to **AgentEfficiency Skills (`ae`)** are documented in this file.

## [2.3.0] - 2026-11-28

### Performance & Large-Repo Scaling
- **C/C++ parser ReDoS fix & single-pass redaction (`idx_parsers.py`, `idx_indexer.py`):** Removed nested `\s` quantifier backtracking in `_C_LIKE_TYPE_RE`, added statement/keyword pre-filters in `_extract_c_like`, and skipped redundant per-symbol `redact_secrets()` calls when files are already redacted.
- **Indexed case-insensitive graph queries (`idx_db.py`, `idx_trace.py`, `idx_search.py`):** Added `COLLATE NOCASE` indexes on `symbols` and `calls` and eliminated `LOWER()`/`OR` full-table scans in `tests-for` and `callgraph` (fixing multi-second/timeout scans on 4,000+ file repos).
- **Stat fast-path & incremental edge/call updates (`idx_indexer.py`):** Skips SHA-256 re-hashing on unchanged files (`mtime` + `size` with 2s racy-stat guard) and updates `edges`/`calls` incrementally on <=50 modified files.
- **Giant code file support (`idx_ignore.py`, `idx_indexer.py`, `idx_slice.py`):** Indexes code files up to `2.5 MB` (`MAX_CODE_BYTES_DEFAULT`) while capping SQLite-stored raw `content` at `350 KB` (`slice_file` reads live from disk).
- **Filtered & budgeted `ae outline` (`idx_slice.py`, `context_index.py`, `mcp/server.py`):** Added `--filter` and `--max-tokens` (plus `ae_outline` compact default `max_tokens=750`).
- **Monorepo scoped maps (`idx_db.py`, `context_index.py`, `mcp/server.py`):** Added `--scope` / `scope` to `ae map` / `ae_map` for focused sub-package maps.
- **Debug-loop delta mode (`compact_run.py`):** `ae run` / `ae_run_compact` compares failure signatures against the previous archived run of the same command and prepends `[delta vs prev run: +N new, M unchanged, K fixed]` (or recovery notice on exit `0`).

## [2.2.1] - 2026-11-28

### Fixed & Improved
- **Diff-aware log compression (`compact_run.py`):** `ae run` / `ae_run_compact` now detects unified diffs (`git diff` / `git show`) on exit `0` and uses a dedicated `diff_focused` / `diff_verbose` compressor that preserves changed file stats (`+A/-D`) and `@@` / `+` / `-` hunks within token budget instead of collapsing to the final 8 lines.
- **Local toolchain capture (`idx_db.py`, `idx_indexer.py`, `state_render.py`, `state_store.py`):** `ae index` captures allowlisted, non-secret local paths from `CMakeCache.txt` (`cmake`, `ctest`, `ninja`/`make`, `cc`, `cxx`, `ndk`, `vulkan_sdk`, `python`), `local.properties` (`sdk`, `ndk`, `cmake_dir`), and repo `.venv`, surfacing them concisely in `PROJECT_MAP.md` (`## Local Toolchains`), `ae status`, `ae brief`, and `ae resume`.
- **IDE-truncation cap for compact MCP outputs (`mcp/server.py`):** Adds `--max-output-chars` (default `3400`, `0` disables; env `AGENT_EFFICIENCY_MCP_MAX_CHARS`) and default compact `max_tokens` (`ae_slice=800`, `ae_search=750`) so Antigravity does not spill compact MCP responses into `output.txt`, while keeping `--output-format json` strictly unclipped.
- **Disjoint range-overlap accounting (`transcript_audit.py`):** Sequential non-overlapping line-range reads (e.g., `1-800`, `801-1600`, `1601-1882`) are tracked as `chunked_files_count` instead of repeat-read waste; partial line overlaps are weighted proportionally.

## [2.2.0] - 2026-11-28

### Added & Improved
- **Compact MCP tool output (`--output-format compact`, default in `generate_mcp_config()`):** `mcp/server.py` supports `--output-format compact` (default for `ae init --mcp` / `--enforce`) returning crisp compact text instead of indented JSON (~35–50% smaller MCP tool responses) and minified single-line JSON when `--output-format json` is used. Sharpened `ae_slice` and `ae_run_compact` schemas against repeated `read_file` and `git diff` misuse.
- **`git diff` anti-re-read tip (`compact_run.py`):** Truncated `git diff` / `git show` runs now explicitly suggest `ae_diff_pack` / `ae diff-pack` instead of reading `full_log` in chunks.
- **Duplicate `ae` rules detection & honest hook status (`ae doctor`):** Detects duplicate manual `ae` policy rules outside `<!-- agent-efficiency:start/end -->` as `[WARN]` and distinguishes repo-enforced `ACTIVE (ae_gate)` from global `configured (hooks.json; client-dep.)`.
- **Tighter `AGENT_RULES.md`:** Fixes `ae_brief` (instead of non-existent `ae_resume`), explicitly requires batching known line ranges via `ae_slice(targets=...)`, and directs `git diff` to `ae_diff_pack`.

## [2.1.1] - 2026-11-28

### Fixed
- **Skill references (`SKILL.md`):** Documented `ae inspect`, `ae init --enforce` / `--no-mcp` / `--ignore-files`, `ae mcp`, `ae install-status`, `ae uninstall`, and 60k-turn / loose-file diagnostics directly inside `local-context-index/SKILL.md` and `adaptive-orchestration-handoff/SKILL.md`.
- **`ae init --enforce` summary output:** Fixed `format_init_summary()` displaying `enforce (ae_gate)` instead of `safe hint-only` when `--enforce` is active.

## [2.1.0] - 2026-11-28

### Added
- **Zero-MCP CLI-only enforcement (`ae init --enforce --no-mcp`):** Activates `ae_gate.py` `PreToolUse` enforcement, workflow rules, and IDE ignore hygiene with **0 always-on MCP schema tokens**.
- **IDE ignore-file hygiene (`ae init --ignore-files`, included with `--enforce`):** Idempotently manages `# >>> AgentEfficiency >>>` blocks in `.geminiignore`, `.claudeignore`, and `.cursorignore` for lockfiles, minified bundles/sourcemaps, binaries/shaders, and build directories, with clean rollback in `ae uninstall`.
- **60k-token precision-drop & MCP-diet diagnostics:** `ae audit` tracks `peak_turn_input_tokens` and warns when a session reaches `>= 60,000` single-turn input tokens; `ae doctor` highlights CLI-over-MCP savings (`--no-mcp`, `gh`/`psql`/`aws`/`kubectl`) and missing IDE ignore files; `AGENT_RULES.md` adds a concise subagent-isolation & session-reset rule.

## [2.0.0] - 2026-11-28

### Added
- **Built-in `ae mcp` & real client paths:** Added `ae mcp [--profile core|ide|full]` in `ae_cli.py` (no separate `ae-mcp` binary or brittle `server.py` path required), wired `~/.gemini/config/mcp_config.json` and `~/.gemini/config/hooks.json` across `ae init`, `ae install-status`, `ae uninstall`, and `ae doctor`.
- **Universal Deterministic Gate Engine (`ae init --enforce`):** Added `scripts/ae_gate.py` (`PreToolUse` hook outputting explicit `{"decision": "allow"}` / `{"decision": "deny", "reason": "..."}`) blocking unwrapped build/test commands across languages, lockfiles/minified/dump reads, unbounded >300-line reads, and 3rd+ repeat reads of unchanged files (`mtime`-reset on edit). `ae init --enforce` wires MCP (`core`), `ae_gate.py` (`matcher: ".*"`), and hard workflow rules idempotently.
- **Zero-Bloat Indexer (Schema v6 + Smart Auto-Ignore):** External-content FTS5 (`content='files', content_rowid='id'`) with `PRAGMA auto_vacuum=INCREMENTAL`, `git ls-files` fast-path, `max_file_bytes` default lowered to 350 KB, and automatic skipping of >100 KB data dumps (`.json`, `.csv`, `.txt`, `.xml`) and binary/shader traps (`.spv`, `.bin`, `.map`, `*.min.*`).
- **1-Turn `ae_inspect` & universal compiler log compression:** Added `ae inspect` / `ae_inspect` (Search + Outline + Top-Symbol Slices in 1 call within token budget) to `core` (8 tools, <850 schema tokens) and `ide` (15 tools), plus Clang/GCC/MSVC/CMake/Ninja/Cargo/tsc deduplication, template backtrace collapsing, and a 1,200-token non-verbose default cap in `compact_run.py`.
- **Honest diagnostics (`ae doctor` & `ae audit`):** `ae doctor` reports loose files in skill roots (`[WARN]`) and archives them safely with `--prune --apply`, and explicitly displays active `ae_gate.py` enforcement and MCP profile/token load. `ae audit` emits a net-turn warning on sessions >35 turns or high repeat-read waste recommending `ae checkpoint` -> `ae resume`.

### Upgrade Note
- Run `pipx install --force .` (or `pip install -U .`) followed by `ae init --enforce` to activate built-in `ae mcp --profile core`, `ae_gate.py` enforcement, and updated workflow rules.

## [1.4.3] - 2026-11-27

### Added
- **Shaders, Native C++/CUDA/ObjC & CMake indexing (`local-context-index`):** Added `.glsl`, `.vert`, `.frag`, `.comp`, `.geom`, `.tesc`, `.tese`, `.hlsl`, `.hlsli`, `.wgsl`, `.metal`, `.cxx`, `.hxx`, `.inl`, `.ipp`, `.ixx`, `.cppm`, `.m`, `.mm`, `.cu`, `.cuh`, and `.cmake` support, plus multi-line C++ / `noexcept` / `Class::method` / GLSL / WGSL / CMake symbol extraction and expanded `_brace_end` scanning (2,000 lines).
- **Large-repo speed & noise pruning:** Raised default `max_file_bytes` from 1.5 MB to 4 MB (with automatic minified single-line bundle skipping >250 KB, `skipped_large` reporting, `max_tokens=2000` identifier-token splitting, multi-term symbol hit ranking in `ae search`, and seamless upgrade of legacy 1.5 MB `config.json` defaults). Pruned nested `third_party` / `3rdparty` / `3rd_party` / `submodules` / `cmake-build-*` directories by default unless explicitly opted in via `include`.

## [1.4.2] - 2026-11-27

### Added
- **Real `SessionStart` auto-resume trigger:** Claude Code and Gemini CLI `SessionStart` hooks generated by `ae init --hooks` / `setup_hooks.py` now invoke `agent_state.py session-start --auto-index --format claude-hook|gemini-hook` so `PROJECT_MAP.md`, recent git activity, and checkpoints are automatically injected at turn 0.
- **Actionable `ae doctor`:** Displays the Top 10 always-on skill token consumers with exact file paths, fixes ASCII card header overflow on long repository names, and adds `ae doctor --prune` (dry-run by default; `--apply` safely archives heavy non-AE skills into `~/.agent-efficiency/archived-skills/` with `--restore`).
- **Trust & rollback CLI + docs:** Added `ae install-status` / `ae status --setup`, `ae uninstall` (clean non-destructive removal of AE skills, rules marker blocks, runtime hooks, Git hooks, CLI/MCP, and optional `--purge-repo-state`), `SECURITY.md`, `CHANGELOG.md`, and `.github/workflows/release.yml`.
- **Anti-tunnel-vision hardening:** Added fixture/setup warning retention + `--verbose` in `ae run`, `--with-header` (imports, module constants, enclosing class & constructor signature) in `ae slice`, asymmetric pre-crash windows in `ae trace-pack`, dynamic `@`-include detection in `ae doctor` / `ae cache lint`, and `ae audit` schema-drift warnings with Tier-1/Tier-2 classification.
- **End-to-end A/B harness & semantic resolution:** Added `benchmarks/eval_llm_ab.py` (Python + TypeScript tasks), optional stdio LSP bridge (`idx_lsp.py` / `ae callgraph --lsp`), and explicit `resolution_mode` (`ast-syntax-name-matched` vs `type-checked-lsp` vs `heuristic-regex-name-matched`).

### Fixed
- **Audit metric consistency & ASCII layout (`ae audit`):** Unified `Before vs After Trend` cache-hit calculation to use the same token-weighted formula as `overall_cache_hit_rate_pct`, separated unique files read vs total/repeated reads, clarified raw tool-output tokens vs cumulative multi-turn API input tokens, and prevented ASCII box overflow across `ae audit`, `ae doctor`, `ae init`, and `ae savings`.

## [1.4.1] - 2026-11-27

### Added
- `ae resume` (`session-start --auto-index`) 1-call new-window startup dossier combining checkpoint/brief, recent git delta, and budgeted `PROJECT_MAP.md`.
- Windows CI compatibility (UTF-8 stdio reconfiguration, `cmd.exe` quoting, `.cmd` CLI shim, safe corrupt SQLite DB replacement).

## [1.4.0] - 2026-11-27

### Added
- `ae init` 1-command multi-runtime setup wizard, `ae doctor`, visual `ae audit` card, `ae savings --statusline`, opt-in `PreToolUse` / `BeforeTool` hook, and lean 7-tool `--profile core` MCP server.
