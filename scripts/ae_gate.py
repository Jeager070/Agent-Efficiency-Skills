#!/usr/bin/env python3
"""AgentEfficiency v2.0 — Universal Deterministic Gate Engine (PreToolUse hook).

Compatible with Antigravity and Claude Code PreToolUse JSON stdin/stdout hooks.
- Always outputs `{"decision": "allow"}` when allowing (never empty `{}`).
- Outputs `{"decision": "deny", "reason": "..."}` with an actionable replacement command when blocking.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_ALLOW: Dict[str, Any] = {"decision": "allow"}

_WRITE_TOOLS = {
    "write_file", "edit_file", "replace_file_content", "multi_replace_file_content",
    "write_to_file", "edit", "write", "multiedit", "notebookedit", "delete_file",
    "create_file", "patch_file", "replace",
}
_SHELL_TOOLS = {"run_command", "run_shell_command", "bash", "shell", "execute_command"}
_READ_TOOLS = {"read_file", "view_file", "read"}

_ALREADY_WRAPPED_RE = re.compile(
    r"(?:^|\s|[/\\])(?:ae(?:\.py)?\s+run\b|ae_cli\.py\s+run\b|context_index\.py\s+run\b|compact_run\.py\b)"
)
_SEGMENT_SPLIT_RE = re.compile(r"(?:&&|\|\||[;\n|])")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")

_RAW_SINGLE_CMDS = {
    "cmake", "ninja", "make", "ctest", "meson", "bazel",
    "pytest", "py.test", "vitest", "jest", "tsc",
    "gradle", "gradlew", "mvn", "xcodebuild",
}
_RAW_PAIR_CMDS = {
    ("cargo", "build"), ("cargo", "test"), ("cargo", "check"), ("cargo", "clippy"),
    ("swift", "build"), ("swift", "test"),
    ("go", "test"), ("go", "build"),
    ("dotnet", "build"), ("dotnet", "test"),
    ("next", "build"), ("vite", "build"),
    ("npm", "test"), ("npm", "build"),
    ("pnpm", "test"), ("pnpm", "build"),
    ("yarn", "test"), ("yarn", "build"),
    ("bun", "test"), ("bun", "build"),
}
_NODE_PKG_MANAGERS = {"npm", "pnpm", "yarn", "bun"}
_NODE_RUN_SCRIPTS = {"test", "build", "lint", "typecheck"}

_LOCKFILE_NAMES = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "cargo.lock", "poetry.lock", "uv.lock", "gemfile.lock", "composer.lock",
}
_DATA_DUMP_EXTS = {".json", ".csv", ".txt"}
_DATA_DUMP_MAX_BYTES = 150 * 1024
_DATA_DUMP_MAX_RANGE_LINES = 80
_LARGE_FILE_MAX_LINES = 300
_LARGE_FILE_MAX_RANGE_LINES = 150
_REPEAT_WINDOW_SECONDS = 900.0
_DEFAULT_STATE_PATH = Path("/tmp/ae_gate_reads.json")


def _deny(reason: str) -> Dict[str, Any]:
    return {"decision": "deny", "reason": reason}


def _extract_tool_name(event: Dict[str, Any]) -> str:
    for k in ("tool_name", "toolName", "tool", "name"):
        v = event.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _extract_tool_input(event: Dict[str, Any]) -> Dict[str, Any]:
    for k in ("tool_input", "toolInput", "input", "arguments", "args", "params"):
        v = event.get(k)
        if isinstance(v, dict):
            return v
    return {}


def _is_raw_build_or_test_segment(seg: str) -> Optional[str]:
    s = seg.strip()
    if not s or s.startswith("#"):
        return None
    try:
        tokens = shlex.split(s)
    except ValueError:
        tokens = s.split()
    if not tokens:
        return None

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok) and not tok.startswith("-"):
            idx += 1
            continue
        if Path(tok).name in ("env", "sudo", "time", "nice", "nohup"):
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return None

    head = Path(tokens[idx]).name.lower()
    rest = [t.lower() for t in tokens[idx + 1 :]]

    if head in ("npx", "pnpx", "bunx") and rest:
        sub_head = Path(rest[0]).name.lower()
        if sub_head in {"vitest", "jest", "tsc", "next", "vite"}:
            if sub_head in {"next", "vite"} and (len(rest) < 2 or rest[1] != "build"):
                return None
            return f"{head} {rest[0]}"

    if head in _RAW_SINGLE_CMDS:
        return head
    if head in ("python", "python3") and len(rest) >= 2 and rest[0] == "-m":
        mod = rest[1]
        if mod in ("unittest", "pytest") or mod.startswith("unittest.") or mod.startswith("pytest."):
            return f"{head} -m {mod}"
    if rest:
        pair = (head, rest[0])
        if pair in _RAW_PAIR_CMDS:
            return f"{head} {rest[0]}"
        if head in _NODE_PKG_MANAGERS and rest[0] == "run" and len(rest) >= 2:
            if rest[1] in _NODE_RUN_SCRIPTS or any(rest[1].startswith(p + ":") for p in _NODE_RUN_SCRIPTS):
                return f"{head} run {rest[1]}"
    return None


def _check_shell_command(command: str) -> Dict[str, Any]:
    cmd = (command or "").strip()
    if not cmd:
        return dict(_ALLOW)
    if _ALREADY_WRAPPED_RE.search(cmd):
        return dict(_ALLOW)
    for seg in _SEGMENT_SPLIT_RE.split(cmd):
        matched = _is_raw_build_or_test_segment(seg)
        if matched:
            preview = cmd if len(cmd) <= 120 else (cmd[:117] + "...")
            return _deny(
                f"Blocked raw build/test command `{matched}`. "
                f"Run it via `ae run -- {preview}` (or `ae_run_compact`) so logs are compressed and archived."
            )
    return dict(_ALLOW)


def _extract_read_path(ti: Dict[str, Any]) -> Optional[str]:
    for k in ("Path", "AbsolutePath", "file_path", "TargetFile", "path"):
        v = ti.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _extract_read_span(ti: Dict[str, Any]) -> Optional[int]:
    start = ti.get("StartLine", ti.get("start_line"))
    end = ti.get("EndLine", ti.get("end_line"))
    if isinstance(start, int) and isinstance(end, int) and end >= start and start >= 1:
        return end - start + 1
    limit = ti.get("limit", ti.get("Limit"))
    if isinstance(limit, int) and limit > 0:
        return limit
    return None


def _is_context_trap_filename(path_obj: Path) -> bool:
    name = path_obj.name.lower()
    if name in _LOCKFILE_NAMES or "-lock." in name:
        return True
    if name.endswith((".min.js", ".min.css", ".js.map", ".css.map")):
        return True
    return False


def _load_read_state(state_path: Path, now_ts: float) -> Dict[str, Dict[str, Any]]:
    if not state_path.is_file():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    cleaned: Dict[str, Dict[str, Any]] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, dict):
            continue
        ts = v.get("ts")
        if isinstance(ts, (int, float)) and (now_ts - float(ts)) <= _REPEAT_WINDOW_SECONDS:
            cleaned[k] = v
    return cleaned


def _save_read_state(state_path: Path, state: Dict[str, Dict[str, Any]]) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
    except OSError:
        pass


def _check_read(ti: Dict[str, Any], state_path: Path, now_ts: float) -> Dict[str, Any]:
    if ti.get("IsSkillFile") or ti.get("is_skill_file"):
        return dict(_ALLOW)
    raw_path = _extract_read_path(ti)
    if not raw_path:
        return dict(_ALLOW)

    p = Path(raw_path).expanduser()
    if p.name.lower() == "skill.md":
        return dict(_ALLOW)

    if _is_context_trap_filename(p):
        return _deny(
            f"Blocked native read on lockfile/minified/sourcemap `{p.name}`. "
            f"Use `ae_search` or a targeted `ae_slice` instead of loading generated bundles."
        )

    span = _extract_read_span(ti)
    mtime: Optional[float] = None
    if p.is_file():
        try:
            st = p.stat()
            mtime = st.st_mtime
            if p.suffix.lower() in _DATA_DUMP_EXTS and st.st_size > _DATA_DUMP_MAX_BYTES:
                if span is None or span > _DATA_DUMP_MAX_RANGE_LINES:
                    kb = st.st_size // 1024
                    return _deny(
                        f"Blocked native read on large data file `{p.name}` ({kb} KB > 150 KB). "
                        f"Use `ae_search` or a narrow range (<={_DATA_DUMP_MAX_RANGE_LINES} lines)."
                    )
            raw_bytes = p.read_bytes()
            line_count = raw_bytes.count(b"\n") + (1 if raw_bytes and not raw_bytes.endswith(b"\n") else 0)
            if line_count > _LARGE_FILE_MAX_LINES and (span is None or span > _LARGE_FILE_MAX_RANGE_LINES):
                return _deny(
                    f"Blocked unbounded native read on `{p.name}` ({line_count} lines > {_LARGE_FILE_MAX_LINES}). "
                    f"Use `ae_inspect`, `ae_outline`, or `ae_slice {p.name}:<sym>` (or range <={_LARGE_FILE_MAX_RANGE_LINES} lines)."
                )
        except OSError:
            pass

    real_key = os.path.realpath(str(p))
    state = _load_read_state(state_path, now_ts)
    prev = state.get(real_key)
    if prev is not None and prev.get("mtime") == mtime:
        new_count = int(prev.get("count", 1)) + 1
        state[real_key] = {"mtime": mtime, "count": new_count, "ts": now_ts}
        _save_read_state(state_path, state)
        if new_count >= 3:
            return _deny(
                f"Blocked repeat read #{new_count} of unchanged `{p.name}`. "
                f"Batch all needed symbols/ranges into ONE `ae_slice {p.name}:symA {p.name}:symB` call."
            )
        return dict(_ALLOW)

    state[real_key] = {"mtime": mtime, "count": 1, "ts": now_ts}
    _save_read_state(state_path, state)
    return dict(_ALLOW)


def evaluate_event(
    event: Dict[str, Any],
    *,
    state_path: Optional[Path] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    if not isinstance(event, dict):
        return dict(_ALLOW)
    tool = _extract_tool_name(event)
    tl = tool.lower()
    if tl.startswith("ae_") or tl.startswith("mcp__agent-efficiency"):
        return dict(_ALLOW)
    if tl in _WRITE_TOOLS:
        return dict(_ALLOW)

    ti = _extract_tool_input(event)
    if tl in _SHELL_TOOLS:
        cmd = ti.get("CommandLine") or ti.get("command") or ti.get("cmd") or ""
        return _check_shell_command(str(cmd))
    if tl in _READ_TOOLS:
        sp = state_path or Path(os.getenv("AE_GATE_STATE_FILE", str(_DEFAULT_STATE_PATH)))
        now_ts = time.time() if now is None else float(now)
        return _check_read(ti, sp, now_ts)
    return dict(_ALLOW)


def main(argv: Optional[Sequence[str]] = None) -> int:
    _ = argv
    raw = sys.stdin.read().strip()
    if not raw:
        print(json.dumps(_ALLOW))
        return 0
    try:
        event = json.loads(raw)
    except Exception:
        print(json.dumps(_ALLOW))
        return 0
    decision = evaluate_event(event if isinstance(event, dict) else {})
    print(json.dumps(decision, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
