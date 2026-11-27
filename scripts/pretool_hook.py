#!/usr/bin/env python3
"""AgentEfficiency — Non-blocking PreToolUse / BeforeTool hook for Claude Code & Gemini CLI.

1. Transparently wraps noisy test/build/typecheck shell commands with `ae run -- <cmd>` (80–95% log
   compression + automatic failing stacktrace slicing) while leaving piped/chained/interactive
   commands completely untouched.
2. Detects repeated unchanged full-file reads of large (>150 line) files in the same session and
   injects a gentle non-blocking nudge to use `ae slice` / `ae outline`.

Strictly safe: never blocks tool execution and always emits valid JSON on stdout (exit 0).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_SHELL_TOOL_NAMES = {"bash", "run_shell_command", "run_command", "shell", "execute_command"}
_READ_TOOL_NAMES = {"read", "read_file", "view_file"}

# Operators that make transparent argv wrapping unsafe or semantically different
_UNSAFE_SHELL_RE = re.compile(r"[|><;&`\n\r]|\$\(|\$\{")
_ALREADY_WRAPPED_RE = re.compile(r"(?:^|\s)(?:ae\s+run\b|context_index\.py\s+run\b|compact_run\.py\b)")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=[A-Za-z0-9_./:@+-]*$")
_INTERACTIVE_FLAGS = {
    "-i", "--interactive", "--pdb", "--ipdb", "--trace", "-w", "--watch", "--watchall",
    "--ui", "--inspect", "--inspect-brk", "--headed", "--debug", "watch",
}

# Known noisy test, build, typecheck, and lint command prefixes (matched after optional ENV=val)
_WRAPPABLE_SINGLE = {
    "pytest", "py.test", "vitest", "jest", "tsc", "eslint", "mypy", "flake8", "pylint", "pyright", "rspec", "phpunit",
}
_WRAPPABLE_PAIRS = {
    ("python", "-m"), ("python3", "-m"),
    ("uv", "run"), ("poetry", "run"), ("pipenv", "run"),
    ("npm", "test"), ("npm", "run"), ("pnpm", "test"), ("pnpm", "run"), ("pnpm", "build"),
    ("yarn", "test"), ("yarn", "build"), ("bun", "test"),
    ("npx", "jest"), ("npx", "vitest"), ("npx", "tsc"), ("npx", "eslint"), ("npx", "playwright"),
    ("cargo", "test"), ("cargo", "check"), ("cargo", "build"), ("cargo", "clippy"),
    ("go", "test"), ("go", "build"), ("go", "vet"),
    ("ruff", "check"), ("mvn", "test"), ("gradle", "test"), ("./gradlew", "test"),
    ("dotnet", "test"), ("dotnet", "build"), ("bundle", "exec"), ("mix", "test"),
}
_PYTHON_MOD_ALLOW = {"pytest", "unittest", "mypy", "ruff", "flake8", "pylint"}
_NPM_SCRIPT_ALLOW = {"test", "tests", "build", "lint", "typecheck", "check", "ci", "e2e"}
_RUNNER_SUB_ALLOW = {"pytest", "unittest", "mypy", "ruff", "vitest", "jest", "rspec", "tsc"}

LARGE_FILE_MIN_LINES = 150
_READ_CACHE_TTL_S = 6 * 3600


def should_wrap_command(command: str) -> bool:
    """Return True if `command` is a clean single noisy test/build/lint invocation safe to wrap."""
    cmd = (command or "").strip()
    if not cmd or len(cmd) > 600:
        return False
    if _ALREADY_WRAPPED_RE.search(cmd) or _UNSAFE_SHELL_RE.search(cmd):
        return False
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return False
    if not tokens:
        return False

    # Skip leading simple environment assignments (e.g. `CI=1 pytest -v`); reject complex/many env prefixes
    idx = 0
    while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-"):
        if not _ENV_ASSIGN_RE.match(tokens[idx]) or idx >= 2:
            return False
        idx += 1
    if idx >= len(tokens):
        return False
    # Never wrap interactive, watch-mode, or debugger invocations
    if any(t.lower() in _INTERACTIVE_FLAGS for t in tokens[idx + 1 :]):
        return False
    head = Path(tokens[idx]).name.lower()
    rest = tokens[idx + 1 :]

    if head in _WRAPPABLE_SINGLE:
        return True
    if not rest:
        return False
    sub = rest[0].lower()
    if (head, sub) not in _WRAPPABLE_PAIRS:
        return False
    if head in ("python", "python3") and sub == "-m":
        return len(rest) >= 2 and rest[1].lower() in _PYTHON_MOD_ALLOW
    if head in ("npm", "pnpm") and sub == "run":
        return len(rest) >= 2 and any(k in rest[1].lower() for k in _NPM_SCRIPT_ALLOW)
    if head in ("uv", "poetry", "pipenv", "bundle") and sub in ("run", "exec"):
        return len(rest) >= 2 and Path(rest[1]).name.lower() in _RUNNER_SUB_ALLOW
    return True


def build_wrapped_command(
    command: str,
    *,
    repo: Optional[Path] = None,
    index_script: Optional[Path] = None,
    budget_tokens: int = 800,
    ae_bin: Optional[str] = None,
) -> str:
    """Wrap a validated shell command in `ae run` (or direct `context_index.py run` fallback)."""
    cmd = command.strip()
    tokens = shlex.split(cmd)
    env_prefix: List[str] = []
    idx = 0
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        env_prefix.append(tokens[idx])
        idx += 1
    core_cmd = " ".join(shlex.quote(t) for t in tokens[idx:])
    env_str = (" ".join(shlex.quote(e) for e in env_prefix) + " ") if env_prefix else ""

    resolved_ae = ae_bin if ae_bin is not None else shutil.which("ae")
    if resolved_ae:
        repo_flag = f"-C {shlex.quote(str(repo.resolve()))} " if repo is not None else ""
        return f"{env_str}{shlex.quote(resolved_ae)} {repo_flag}run --budget-tokens {int(budget_tokens)} -- {core_cmd}"
    if index_script is not None:
        rp = shlex.quote(str((repo or Path.cwd()).resolve()))
        return f"{env_str}{shlex.quote(sys.executable)} {shlex.quote(str(index_script))} run {rp} --budget-tokens {int(budget_tokens)} -- {core_cmd}"
    return f"{env_str}ae run --budget-tokens {int(budget_tokens)} -- {core_cmd}"


def _read_cache_file(session_id: str) -> Path:
    base_override = os.getenv("AGENT_EFFICIENCY_READ_CACHE_DIR", "").strip()
    base = Path(base_override).expanduser() if base_override else (Path(tempfile.gettempdir()) / "ae-read-cache")
    sid = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_id or "default")[:48]
    return base / f"reads_{sid}.json"


def _check_and_record_full_read(
    file_path: str,
    tool_input: Dict[str, Any],
    *,
    session_id: str,
    repo: Optional[Path] = None,
) -> Optional[str]:
    """Return a gentle nudge message if `file_path` is a repeated unchanged full read of a large file."""
    # Only flag FULL file reads (if caller already passed line offsets/ranges, they are already being disciplined!)
    for range_key in ("offset", "limit", "StartLine", "EndLine", "start_line", "end_line", "ByteOffset"):
        if tool_input.get(range_key) is not None:
            return None
    if not file_path:
        return None
    try:
        p = Path(file_path).expanduser()
        if not p.is_absolute() and repo is not None:
            p = repo / p
        p = p.resolve()
        if not p.is_file():
            return None
        st = p.stat()
        if st.st_size < 3500 or st.st_size > 2_000_000:
            return None
        text = p.read_text(encoding="utf-8", errors="replace")
        line_count = text.count("\n") + 1
        if line_count < LARGE_FILE_MIN_LINES:
            return None
        tok_est = max(1, (len(text) + 3) // 4)
        sig = f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return None

    cache_path = _read_cache_file(session_id)
    now = time.time()
    cache: Dict[str, Any] = {}
    try:
        if cache_path.is_file():
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cache = {k: v for k, v in raw.items() if isinstance(v, dict) and now - float(v.get("ts", 0)) < _READ_CACHE_TTL_S}
    except Exception:
        cache = {}

    key = hashlib.sha256(str(p).encode("utf-8")).hexdigest()[:16]
    prev = cache.get(key)
    cache[key] = {"sig": sig, "ts": now, "reads": int(prev.get("reads", 0)) + 1 if isinstance(prev, dict) else 1}
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache), encoding="utf-8")
    except OSError:
        pass

    if isinstance(prev, dict) and prev.get("sig") == sig:
        rel_disp = p.name
        if repo is not None:
            try:
                rel_disp = p.relative_to(repo.resolve()).as_posix()
            except ValueError:
                pass
        return (
            f"AgentEfficiency: `{rel_disp}` ({line_count} lines, ~{tok_est:,} tok) was already read unchanged in this session. "
            f"Prefer `ae slice {rel_disp}:<Symbol>` or `ae outline {rel_disp}` over repeating full-file reads."
        )
    return None


def process_hook_event(
    event: Dict[str, Any],
    *,
    client: str = "claude",
    mode: str = "hint",
    repo: Optional[Path] = None,
    index_script: Optional[Path] = None,
    budget_tokens: int = 800,
    ae_bin: Optional[str] = None,
) -> Dict[str, Any]:
    """Process one PreToolUse / BeforeTool JSON payload and return the hook response dict.

    `mode="hint"` (safe default) NEVER rewrites shell commands silently; it only adds a concise tip.
    `mode="rewrite"` (explicit opt-in via `--auto-wrap`) transparently wraps simple pipe-free,
    non-interactive test/build commands on Claude Code via `updatedInput`.
    """
    if not isinstance(event, dict):
        return {}
    tname = str(event.get("tool_name") or event.get("toolName") or "").strip()
    tinput = event.get("tool_input") or event.get("toolInput") or {}
    if not isinstance(tinput, dict):
        return {}
    tlower = tname.lower()
    eff_repo = repo
    if eff_repo is None and isinstance(event.get("cwd"), str) and event["cwd"].strip():
        cand = Path(event["cwd"].strip())
        if cand.is_dir():
            eff_repo = cand

    # 1. Shell command hint (default) or opt-in auto-wrap (`mode="rewrite"`) for noisy test/build/lint commands
    if tlower in _SHELL_TOOL_NAMES:
        cmd_key = "command" if "command" in tinput else ("CommandLine" if "CommandLine" in tinput else "cmd")
        raw_cmd = str(tinput.get(cmd_key) or "").strip()
        if not should_wrap_command(raw_cmd):
            return {}
        wrapped = build_wrapped_command(
            raw_cmd,
            repo=eff_repo,
            index_script=index_script,
            budget_tokens=budget_tokens,
            ae_bin=ae_bin,
        )
        if client == "claude" and mode == "rewrite":
            updated = dict(tinput)
            updated[cmd_key] = wrapped
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "permissionDecisionReason": "AgentEfficiency (opt-in --auto-wrap): wrapped noisy test/build command for 80–95% log compression + trace slicing",
                    "updatedInput": updated,
                }
            }
        tip = f"AgentEfficiency tip: prefer `ae run -- {raw_cmd}` to compress noisy test/build logs by 80–95% and auto-slice failing stacktraces."
        if client == "claude":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "additionalContext": tip,
                }
            }
        return {
            "decision": "allow",
            "hookSpecificOutput": {
                "hookEventName": "BeforeTool",
                "additionalContext": tip,
            },
        }

    # 2. Duplicate full-file read detection (non-blocking nudge)
    if tlower in _READ_TOOL_NAMES:
        fpath = str(tinput.get("file_path") or tinput.get("Path") or tinput.get("path") or "").strip()
        sid = str(event.get("session_id") or event.get("sessionId") or os.getenv("CLAUDE_SESSION_ID", "default"))
        nudge = _check_and_record_full_read(fpath, tinput, session_id=sid, repo=eff_repo)
        if not nudge:
            return {}
        if client == "claude":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "additionalContext": nudge,
                }
            }
        return {
            "decision": "allow",
            "hookSpecificOutput": {
                "hookEventName": "BeforeTool",
                "additionalContext": nudge,
            },
        }

    return {}


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(description="AgentEfficiency PreToolUse/BeforeTool hook (hint by default; opt-in --mode rewrite for simple test/build commands).")
    ap.add_argument("--client", choices=["claude", "gemini"], default="claude")
    ap.add_argument("--mode", choices=["hint", "rewrite"], default="hint", help="hint (default, never mutates commands) or rewrite (opt-in auto-wrap for simple pipe-free test/build commands)")
    ap.add_argument("--repo", type=Path, default=None)
    ap.add_argument("--index-script", type=Path, default=None)
    ap.add_argument("--budget-tokens", type=int, default=800)
    args = ap.parse_args(argv)

    raw_stdin = ""
    try:
        if not sys.stdin.isatty():
            raw_stdin = sys.stdin.read()
    except Exception:
        raw_stdin = ""

    event: Dict[str, Any] = {}
    if raw_stdin.strip():
        try:
            parsed = json.loads(raw_stdin)
            if isinstance(parsed, dict):
                event = parsed
        except Exception:
            event = {}

    resp = process_hook_event(
        event,
        client=args.client,
        mode=args.mode,
        repo=args.repo,
        index_script=args.index_script,
        budget_tokens=args.budget_tokens,
    )
    print(json.dumps(resp, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
