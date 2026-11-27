# Security & Privacy Policy

## Local Privacy & Zero-Telemetry Guarantee

AgentEfficiency (`ae`) runs **100% locally** on Python 3.9+ standard library + SQLite FTS5:

- **Zero network telemetry:** `ae index`, `ae search`, `ae slice`, `ae run`, `ae doctor`, `ae audit`, `ae checkpoint`, and `ae brief` make **no network requests** and send **no code, metrics, or transcripts** anywhere.
- **Strictly read-only transcript auditing (`ae audit`):** Reads local IDE session logs only when invoked, never modifies transcripts, and redacts hardcoded secret literals before rendering cards, JSON, or recommendations.
- **Strictly static indexing:** Source files are never executed or imported during `ae index`. SQLite connections enforce `PRAGMA trusted_schema=OFF` (and `PRAGMA query_only=ON` on reads).
- **Secret exclusions & redaction:** Automatically skips `.env*` (except `.example`/`.sample`/`.template`), private keys (`*.pem`, `*.key`, `id_*`), `*.tfvars.json`, `*.tfstate*`, secret config files (`credentials.json`, `secrets.yaml`), binaries, root/nested `.gitignore` (with `!` negation), and symlinks pointing outside the repository or to excluded paths.
- **Prompt-injection isolation:** Retrieved repository slices and packs are framed inside `<untrusted_repo_data>` boundaries and labeled as source data rather than instructions.
- **Safe command wrapping (`pretool_hook.py`):** Defaults to `--mode hint` (never alters commands). Opt-in `--auto-wrap` refuses any command containing pipes, redirects, chains, subshells, complex environment assignments, or interactive/debugger flags.
- **Reversible rollback:** Run `ae uninstall --dry-run` (or `ae uninstall --purge-repo-state`) at any time to preview and cleanly remove installed skills, rules blocks, runtime hooks, Git hooks, and CLI/MCP entries without disturbing existing user rules or hooks.

## Reporting a Vulnerability

Please do **not** open a public issue with exploit details for security vulnerabilities.
Instead, open a GitHub Security Advisory (Private Vulnerability Reporting) on `Jeager070/agent-efficiency-skills` with:
- Affected command or module and Python version / OS
- Minimal reproduction steps or sanitized sample input
- Expected vs. observed behavior
