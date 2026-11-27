# Agent Efficiency Skills

**Cut noisy test-log & session-resume overhead by up to 94–97% — and reduce code-reading tokens across medium/large repos even against disciplined `rg` + range-read agents.**

[![CI](https://github.com/Jeager070/agent-efficiency-skills/actions/workflows/ci.yml/badge.svg)](https://github.com/Jeager070/agent-efficiency-skills/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)
![Dependencies: none](https://img.shields.io/badge/core%20deps-stdlib%20only-brightgreen)

Works with **Claude Code**, **Codex**, **Gemini CLI**, **Antigravity**, **Cursor**, and custom LLM pipelines. Runs 100% locally on **Python 3.9+ standard library + SQLite FTS5** (zero required external packages, ~16–21 MB peak RAM, no background daemon).

---

## Core IDE Skills vs. Optional Pipeline Skill

To avoid bloat, the suite separates **everyday IDE skills** from **custom API-pipeline tooling**:

### Core IDE Bundle (`--profile ide`, ~121 always-loaded tokens)
Install these for Claude Code, Antigravity, Codex, Gemini CLI, and Cursor:

| Skill | Focus | Key Capabilities |
|---|---|---|
| **`local-context-index`** | Minimal code context, logs & test impact | Incremental lock-safe SQLite FTS5 index (schema v5 with CamelCase/snake_case/kebab-case identifier splitting), static symbol **call graph**, monorepo alias resolution (`tsconfig.json`, `package.json` workspaces, `go.mod`), multi-target live `slice` (`a.py:foo b.py:10-40`), `diff-pack`, `trace-pack`, `tests-for`, and `run` (80–95% log compression + auto-sliced failing stacktraces). |
| **`adaptive-orchestration-handoff`** | Session memory, handoffs & transcript audit | Modular atomic state (`state_store.py`, `state_ops.py`, `state_render.py`), zero-friction `checkpoint` (`CHECKPOINT.md`), 1-call `session-start`/`brief` with live SHA drift detection, ADRs (`DECISIONS.md`), anti-duplication dead-end log, local `.git/info/exclude`, and read-only IDE `audit-sessions` (repeat-read waste, USD cost & trends). *(Optional subagent/pipeline routing lives separately in `route_task.py` / `llm_adapter.py`.)* |

### Optional API-Pipeline Skill (`--profile full`, +51 tokens)
| Skill | Focus | When to Install |
|---|---|---|
| **`prompt-cache-manager`** | Provider prompt-cache engineering | **Skip for standard IDE chat** (your IDE manages caching automatically). Install only if you build custom Anthropic, OpenAI (Chat + Responses API), Gemini, or Bedrock API pipelines and want L0/L1 prefix linting, payload builders, and verified cache telemetry. |

---

## Real-World & Benchmark Measurements

Every number below is reproducible locally via `python3 benchmarks/benchmark_efficiency.py`.

### 1. Real-Repository Benchmark (`agent-efficiency-skills` itself: 64 files, 524 symbols, 971 calls, ~188,786 tok)
Reproduce with `python3 benchmarks/benchmark_efficiency.py --repo .` (Apple Silicon, Python 3.9, stdlib backend):

| Task | Naive Baseline | Disciplined (`rg` + 90L ranges) | With `ae` | Reduction |
|---|---:|---:|---:|---|
| Read 3 symbols across 3 files (`idx_parsers.py`, `server.py`, `transcript_audit.py`) | 24,887 tok | 5,065 tok | **654 tok** (`ae slice`) | **-97.4%** vs naive · **-87.1%** vs disciplined |
| Debug 181-test failure + failing file | 10,749 tok | — | **319 tok** (`ae run` + `trace-pack`) | **-97.0%** *(and stops log noise repeating every turn)* |
| Index speed (this 64-file repo) | — | — | **837 ms** cold · **33 ms** inc · **4 ms** search | — |

### 2. Synthetic 35-File Multi-Language Suite & Scale Tests
Reproduce with `python3 benchmarks/benchmark_efficiency.py`:

| Scenario | Naive Baseline | Disciplined Baseline | AgentEfficiency | Reduction |
|---|---:|---:|---:|---|
| Exploration (`map`+`search`+`outline`+`slice` / warm `search`+`slice`) | 16,354 tok | 2,456 tok | **2,156 tok** cold / **559 tok** warm | **-86.8%** vs naive · **-77.2%** vs disciplined |
| Session resume (`checkpoint` + `brief`) | 1,636 tok | — | **96 tok** | **-94.1%** |
| Persistent state (decision + dead-end memory) | 6,104 tok | — | **285 tok** | **-95.3%** |
| Subagent handoff (`brief` + `slice`) | 16,354 tok | — | **463 tok** | **-97.2%** |
| *Custom pipelines:* Adaptive routing (5 steps) | \$0.5625 | — | **\$0.1575** | **-72.0%** |
| *Custom pipelines:* Prompt caching (10 turns, Anthropic) | 19,490 billable tok | — | **8,900 tok** | **-54.3%** |

**Scaling (1,000 files / 10,000 symbols, Apple Silicon):** cold index **1.05 s**, incremental edit **166 ms**, FTS5 search **3.3 ms**, call-graph **3.0 ms**, SQLite DB **6.2 MB**.

> **Honest scope:** Against an already disciplined agent using `rg` + tight line-range reads, typical everyday code-reading savings are **20–50%** on medium/large repos (and higher on large multi-file symbol lookups). The largest universal savings come from `ae run` (log compression + failing trace slices), `ae tests-for`, and `ae checkpoint`/`brief` across compactions and handoffs. On tiny `<15`-file single-file edits, skip the index and read directly.

---

## Installation (IDE Quickstart — 1 Command)

Agents rarely invoke installed skills automatically unless a short behavioral rule reminds them when to use `ae` instead of dumping full files or raw test logs. The installer sets up **skills + the short global `ae` CLI (`~/.local/bin/ae`) + non-destructive agent rules (`rules/AGENT_RULES.md`)** in one pass:

```bash
git clone https://github.com/Jeager070/agent-efficiency-skills.git
cd agent-efficiency-skills

# Recommended for IDE users (2 core IDE skills + `ae` CLI + concise workflow rules):
python3 scripts/install.py --runtime claude --profile ide --install-cli --install-rules --force
python3 scripts/install.py --runtime gemini --profile ide --install-cli --install-rules --force
python3 scripts/install.py --runtime codex  --profile ide --install-cli --install-rules --force

# Custom API-pipeline builders (includes `prompt-cache-manager`):
python3 scripts/install.py --runtime claude --profile full --install-cli --install-rules --force

# Uninstall cleanly:
python3 scripts/install.py --runtime gemini --uninstall
```

Or copy [rules/AGENT_RULES.md](rules/AGENT_RULES.md) (6 lines) manually into your project's `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, or `.cursor/rules/` — or print it anytime with `ae rules-snippet`.

### Optional Automation (Git Hooks, Runtime Hooks & MCP Server)

```bash
# Auto-reindex on git commit/checkout/merge (worktree-aware; preserves existing hooks):
python3 scripts/setup_hooks.py git /path/to/repo

# Non-destructively merge SessionStart, AfterTool/PostToolUse, PreCompact/PreCompress & Stop hooks:
python3 scripts/setup_hooks.py runtime /path/to/repo --client claude --write
python3 scripts/setup_hooks.py runtime /path/to/repo --client gemini --write

# Optional standalone MCP server (39 tools, stdlib-only — note: CLI skills use ~121–172 tok vs ~4k tok for MCP schemas):
python3 scripts/install.py --runtime gemini --install-mcp --force
python3 scripts/setup_hooks.py mcp-config --client claude
```

---

## Daily CLI Usage (`ae`)

`<repo>` defaults to the current working directory (override with `ae -C /other/repo ...`):

```bash
ae index                                        # Incremental FTS5 + call-graph index (auto-excluded in .git/info/exclude)
ae search "token refresh"                       # Finds refreshAccessToken via identifier splitting
ae outline src/auth.py                          # Imports + symbol signatures & line ranges
ae slice a.py:foo b.py:Service.bar c.py:10-40 --max-tokens 1200
ae deps src/auth.py --depth 2                   # Import blast radius (tsconfig / workspaces / go.mod aware)
ae callgraph verify_token --depth 2             # Symbol-level callers/callees ([ast] or [heuristic])
ae tests-for                                    # Minimal affected test files + suggested runner command
ae run -- pytest -q                             # Compress logs 80–95% + auto-attach failing trace slices
ae trace-pack --file err.log                    # Raw stacktrace -> exact in-repo failing function slices
ae diff-pack --base HEAD --budget-tokens 2500   # Budgeted diff + touched symbols + callers
ae checkpoint --note "Ready for review"         # Zero-friction checkpoint (CHECKPOINT.md)
ae brief                                        # 1-call resume brief with live SHA drift check
ae audit --limit 6                              # Read-only IDE transcript audit (repeat-read waste, USD cost, trend)
```

---

## Parser & Static Analysis Fidelity

- **Python (`.py`, `.pyi`):** Full stdlib `ast` parsing for symbols (including decorators in line ranges), imports, calls, **decorators**, **base classes**, **module-level wiring**, and **DI/callback arguments** (e.g. `Depends(verify_token)`). Reported as `analysis_confidence: "ast"`.
- **JS/TS/TSX/Go/Rust/Java/Kotlin/Swift/C/C++/Ruby:**
  - **Zero-dependency default:** String/comment-aware brace matching + dynamic `import()` resolution + JSX component references + `@Decorator` & DI heuristics. Clearly labeled `analysis_confidence: "heuristic"` in `callgraph` and `tests-for` (always run the full test suite before final commit).
  - **Optional full native AST:** Install `pip install tree-sitter-language-pack` (see [requirements.txt](requirements.txt)) and the indexer automatically upgrades both symbol and call extraction to real `tree-sitter` ASTs (`parser_backend: "tree-sitter"`).

---

## Verification & Safety

```bash
python3 scripts/sync_shared.py --check
python3 scripts/validate_skills.py
python3 -m unittest discover -s tests -v
python3 benchmarks/benchmark_efficiency.py --repo .
```

- **Zero code execution during indexing:** strictly static parsing with `PRAGMA trusted_schema=OFF`.
- **Smart secret exclusion & code-safe redaction:** skips `.env*` (except `.example`/`.sample`/`.template`), private keys (`*.pem`, `*.key`, `id_*`), `*.tfvars.json`, `*.tfstate*`, secret/credential config files, binaries, nested `.gitignore` (with `!` negation), and symlinks pointing to secrets — while keeping normal source code (`src/auth/credentials.py`) indexable and redacting hardcoded secret literals without corrupting code expressions.
- **Prompt-injection isolation:** repository data is placed strictly in `<untrusted_repo_data>` blocks (and `user` role only in `prompt-cache-manager`).
- **Cross-platform locking & atomic writes:** `fcntl.flock` (POSIX) + `msvcrt.locking` (Windows) + temp-file `os.replace()`.

## License

[MIT](LICENSE) © 2026 Jeager070
