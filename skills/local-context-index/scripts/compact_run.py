#!/usr/bin/env python3
"""AgentEfficiency — Token-budgeted terminal/test/build command runner & intelligent log compressor.

Executes a command inside a repository, archives the full redacted output to `.agent-state/logs/` (or `.agent-index/logs/`),
and returns a strictly token-budgeted summary preserving failures, errors, assertions, and in-repo stack frames.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _ae_core import atomic_write_text, configure_utf8_stdio, estimate_tokens, is_within, record_saving, redact_secrets, sanitize_inline  # noqa: E402

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_PY_FAIL_HDR_RE = re.compile(r"^(?:={3,}|-{3,}|FAIL:|ERROR:|FAILED |E\s+|AssertionError|Traceback \(most recent)")
_JS_TS_ERR_RE = re.compile(r"(?:^FAIL\s+|\berror TS\d+:|^\s*●\s+|Expected:|Received:|AssertionError|TypeError:|ReferenceError:|SyntaxError:)")
_GO_RUST_ERR_RE = re.compile(r"(?:^---\s+FAIL:|^FAIL\t|^error(?:\[E\d+\])?:|^\s*-->\s+|panic:|thread '.*' panicked)")
_COMPILER_ERR_RE = re.compile(
    r"(?:^[^\s][^:]*:\d+(?::\d+)?:\s*(?:fatal )?error:|\berror\s+(?:C|LNK)\d+\s*:|^CMake Error\b|^FAILED:\s+|"
    r"^ninja: build stopped|^ld(?:\.lld)?:\s*error:|undefined reference to\b|unresolved external symbol\b)"
)
_GEN_ERR_RE = re.compile(r"(?i)(?:\berror\b|\bfailed\b|\bfatal\b|\bexception\b|\btraceback\b|\bpanic\b|\bassertion|\berr!|\bexit code [1-9])")
_WARN_SETUP_RE = re.compile(
    r"(?i)(?:\b(?:deprecation|user|runtime|resource|future|pytest)?warning\b|\bwarn(?:ing)?\s*:|"
    r":\d+(?::\d+)?:\s*warning:|\bwarning\s+C\d+\s*:|^CMake Warning\b|"
    r"\berror at (?:setup|teardown) of\b|captured (?:stderr|log|stdout)|conftest\.py|\bfixture\b.*(?:not found|error|warning|deprecated))"
)
_TEMPLATE_NOTE_RE = re.compile(
    r"^(?:\s*in instantiation of\b|\s*required from\b|[^:]+:\d+(?::\d+)?:\s*note:\s*(?:in instantiation|required from|candidate|in expansion of macro|template argument)|^\s*=\s*note:)"
)
_WARN_LOC_NORM_RE = re.compile(r"^([^:]+):\d+(?::\d+)?:\s*(warning:.*)$")
_SUMMARY_RE = re.compile(
    r"(?i)(?:^Ran \d+ test|^OK\b|^FAILED \(|\d+\s+(?:passed|failed|error|skipped|warnings?)|Test Suites:|Tests:|test result:|BUILD (?:SUCCESS|FAIL)|Found \d+ error|ninja: build stopped|error: could not compile)"
)
_PASS_NOISE_RE = re.compile(r"(?:^\s*(?:✓|✔|PASS|ok\s+\S+|\.\.\. ok$|passing)|^test\s+\S+\s+\.\.\.\s+ok$|^\[\d+/\d+\]\s+(?:Building|Compiling|Linking)\b)")
_EXTERNAL_FRAME_RE = re.compile(r"(?:/site-packages/|/dist-packages/|/node_modules/|/Library/Frameworks/Python|/usr/lib/python|/lib/python3\.\d+/)")
_DEFAULT_MAX_BUDGET_TOKENS = 1200


def _strip_ansi_and_cr(raw: str) -> str:
    no_ansi = _ANSI_RE.sub("", raw)
    # Collapse carriage-return progress-bar updates to final state per line
    cleaned_lines = []
    for line in no_ansi.splitlines():
        if "\r" in line:
            parts = [p for p in line.split("\r") if p]
            line = parts[-1] if parts else ""
        cleaned_lines.append(line.rstrip())
    return "\n".join(cleaned_lines)


def _dedup_consecutive(lines: Sequence[str]) -> List[str]:
    out: List[str] = []
    prev: Optional[str] = None
    count = 0
    for ln in lines:
        if ln == prev and ln != "":
            count += 1
        else:
            if count > 1:
                out.append(f"... [repeated {count} more times]")
            out.append(ln)
            prev = ln
            count = 0
    if count > 1:
        out.append(f"... [repeated {count} more times]")
    return out


def _collapse_template_notes(lines: Sequence[str], *, keep_head: int = 2) -> List[str]:
    """Collapse long C++/Rust template-instantiation and note backtraces while preserving root causes."""
    out: List[str] = []
    run: List[str] = []

    def _flush() -> None:
        if not run:
            return
        if len(run) <= keep_head:
            out.extend(run)
        else:
            out.extend(run[:keep_head])
            out.append(f"... [{len(run) - keep_head} template/note lines collapsed] ...")
        run.clear()

    for ln in lines:
        if _TEMPLATE_NOTE_RE.match(ln):
            run.append(ln)
        else:
            _flush()
            out.append(ln)
    _flush()
    return out


def _is_unified_diff(lines: Sequence[str]) -> bool:
    has_diff_git = any(ln.startswith("diff --git ") for ln in lines[:200])
    if has_diff_git:
        return True
    has_minus = any(ln.startswith("--- ") for ln in lines[:100])
    has_plus = any(ln.startswith("+++ ") for ln in lines[:100])
    has_hunk = any(re.match(r"^@@\s+-\d+", ln) for ln in lines[:200])
    return has_minus and has_plus and has_hunk


def _compress_unified_diff(
    lines: Sequence[str],
    raw_tok: int,
    budget_tokens: int,
    *,
    verbose: bool = False,
) -> Tuple[str, Dict[str, Any]]:
    """Compress large unified diffs while preserving changed filenames and +/- hunks."""
    mode = "diff_verbose" if verbose else "diff_focused"
    ctx_keep = 2 if verbose else 1

    # Pass 1: collect per-file +/- stats
    files_order: List[str] = []
    file_stats: Dict[str, List[int]] = {}
    cur_file = "(diff)"
    for ln in lines:
        if ln.startswith("diff --git "):
            parts = ln.split(" b/", 1)
            cur_file = parts[1].strip() if len(parts) == 2 else ln[11:].strip()
            if cur_file not in file_stats:
                files_order.append(cur_file)
                file_stats[cur_file] = [0, 0]
        elif ln.startswith("+++ "):
            cand = ln[4:].strip()
            if cand.startswith("b/"):
                cand = cand[2:]
            if cand and cand != "/dev/null" and cur_file == "(diff)":
                cur_file = cand
                if cur_file not in file_stats:
                    files_order.append(cur_file)
                    file_stats[cur_file] = [0, 0]
        elif ln.startswith("+") and not ln.startswith("+++ "):
            if cur_file not in file_stats:
                files_order.append(cur_file)
                file_stats[cur_file] = [0, 0]
            file_stats[cur_file][0] += 1
        elif ln.startswith("-") and not ln.startswith("--- "):
            if cur_file not in file_stats:
                files_order.append(cur_file)
                file_stats[cur_file] = [0, 0]
            file_stats[cur_file][1] += 1

    summary_block: List[str] = []
    if files_order:
        summary_block.append(f"# Diff files ({len(files_order)}):")
        for fp in files_order[:25]:
            adds, dels = file_stats[fp]
            summary_block.append(f"- {fp} (+{adds}/-{dels})")
        if len(files_order) > 25:
            summary_block.append(f"... +{len(files_order) - 25} more files")

    # Pass 2: select diff headers, +/- lines, and tight context around changes
    n = len(lines)
    keep = [False] * n
    is_change = [False] * n
    for i, ln in enumerate(lines):
        if ln.startswith(("diff --git ", "--- ", "+++ ", "@@ ", "index ", "new file ", "deleted file ", "rename from ", "rename to ")):
            keep[i] = True
        elif (ln.startswith("+") and not ln.startswith("+++ ")) or (ln.startswith("-") and not ln.startswith("--- ")):
            is_change[i] = True
            keep[i] = True

    for i, ch in enumerate(is_change):
        if ch:
            for k in range(max(0, i - ctx_keep), min(n, i + ctx_keep + 1)):
                if not lines[k].startswith("diff --git "):
                    keep[k] = True

    hunk_lines: List[str] = []
    omitted_run = 0
    for i, ln in enumerate(lines):
        if keep[i]:
            if omitted_run > 0:
                hunk_lines.append(f"... [{omitted_run} unchanged lines omitted]")
                omitted_run = 0
            hunk_lines.append(ln)
        else:
            omitted_run += 1
    if omitted_run > 0:
        hunk_lines.append(f"... [{omitted_run} unchanged lines omitted]")

    header = f"[compressed {len(lines)} diff lines (~{raw_tok:,} tok) -> budget {budget_tokens} tok | mode={mode}]"
    trunc_notice = "... [diff truncated to budget; use ae_diff_pack / `ae diff-pack` for symbol-aware diffs or slice specific files]"
    reserve = estimate_tokens(header + "\n" + trunc_notice + "\n")
    body_budget = max(40, budget_tokens - reserve)

    # Cap summary to <= 35% of body_budget so hunks also fit
    summary_cap = max(30, int(body_budget * 0.35))
    kept_summary: List[str] = []
    sum_acc = 0
    for sln in summary_block:
        slt = estimate_tokens(sln + "\n")
        if kept_summary and sum_acc + slt > summary_cap:
            kept_summary.append("... [file list capped]")
            break
        kept_summary.append(sln)
        sum_acc += slt

    hunk_avail = max(20, body_budget - sum_acc - 4)
    kept_hunks: List[str] = []
    h_acc = 0
    truncated = False
    for hln in hunk_lines:
        hlt = estimate_tokens(hln + "\n")
        if kept_hunks and h_acc + hlt > hunk_avail:
            truncated = True
            break
        kept_hunks.append(hln)
        h_acc += hlt

    parts = [header]
    if kept_summary:
        parts.append("\n".join(kept_summary))
    if kept_hunks:
        parts.append("\n".join(kept_hunks))
    if truncated:
        parts.append(trunc_notice)
    compact = "\n".join(p for p in parts if p).strip()
    ctok = estimate_tokens(compact)
    savings = round(max(0.0, (1.0 - ctok / max(1, raw_tok)) * 100), 1)
    return compact, {
        "raw_tokens_est": raw_tok,
        "compact_tokens_est": ctok,
        "token_savings_pct": savings,
        "mode": mode,
        "truncated": truncated,
        "warnings_detected": 0,
        "warnings_included": 0,
        "warnings_omitted": 0,
    }


def compress_command_output(
    raw_text: str,
    exit_code: int,
    budget_tokens: int = 800,
    repo: Optional[Path] = None,
    *,
    verbose: bool = False,
) -> Tuple[str, Dict[str, Any]]:
    """Intelligently compress verbose test/build/CLI output into `<= budget_tokens`.

    Preserves error anchors, fixture/warning context (preventing tunnel vision), and summary footers.
    Pass `verbose=True` for wider pre-error context and higher warning retention.
    """
    if not verbose:
        budget_tokens = min(int(budget_tokens), _DEFAULT_MAX_BUDGET_TOKENS)
    cleaned = redact_secrets(_strip_ansi_and_cr(raw_text))
    raw_tok = estimate_tokens(cleaned)
    lines = _dedup_consecutive(cleaned.splitlines())
    if not verbose:
        lines = _collapse_template_notes(lines)
    if not lines:
        return "(no output)", {
            "raw_tokens_est": 0, "compact_tokens_est": 3, "token_savings_pct": 0.0,
            "mode": "empty", "warnings_detected": 0, "warnings_included": 0, "warnings_omitted": 0,
        }

    if raw_tok <= budget_tokens:
        body = "\n".join(lines).strip()
        ctok = estimate_tokens(body)
        return body, {
            "raw_tokens_est": raw_tok, "compact_tokens_est": ctok,
            "token_savings_pct": round(max(0.0, (1.0 - ctok / max(1, raw_tok)) * 100), 1),
            "mode": "passthrough", "warnings_detected": 0, "warnings_included": 0, "warnings_omitted": 0,
        }

    if exit_code == 0 and _is_unified_diff(lines):
        return _compress_unified_diff(lines, raw_tok, budget_tokens, verbose=verbose)

    repo_str = str(repo.resolve()) if repo else ""
    summary_lines: List[str] = []
    error_indices: List[int] = []
    warning_indices: List[int] = []
    for idx, ln in enumerate(lines):
        if _SUMMARY_RE.search(ln):
            summary_lines.append(ln)
        is_err = bool(
            _PY_FAIL_HDR_RE.search(ln)
            or _JS_TS_ERR_RE.search(ln)
            or _GO_RUST_ERR_RE.search(ln)
            or _COMPILER_ERR_RE.search(ln)
            or _GEN_ERR_RE.search(ln)
        )
        if is_err and not _PASS_NOISE_RE.search(ln) and not _TEMPLATE_NOTE_RE.match(ln):
            error_indices.append(idx)
        elif _WARN_SETUP_RE.search(ln) and not _PASS_NOISE_RE.search(ln):
            warning_indices.append(idx)

    # Deduplicate identical or location-only-different warnings while keeping earliest line index
    unique_warning_indices: List[int] = []
    seen_warn_text: set[str] = set()
    for wi in warning_indices:
        norm_w = lines[wi].strip()
        m_loc = _WARN_LOC_NORM_RE.match(norm_w)
        dedup_key = f"{Path(m_loc.group(1)).name}:{m_loc.group(2)}" if m_loc else norm_w
        if dedup_key and dedup_key not in seen_warn_text:
            seen_warn_text.add(dedup_key)
            unique_warning_indices.append(wi)

    selected: List[str] = []
    warnings_kept_idx: set[int] = set()
    if exit_code == 0:
        mode = "success_summary_verbose" if verbose else "success_summary"
        if summary_lines:
            selected.extend(summary_lines[-10:])
        warn_cap = 8 if verbose else 3
        if unique_warning_indices:
            selected.append("--- warnings/setup ---")
            for wi in unique_warning_indices[:warn_cap]:
                selected.append(lines[wi])
                warnings_kept_idx.add(wi)
        tail = [ln for ln in lines[-12:] if ln.strip() and not _PASS_NOISE_RE.search(ln) and ln not in selected]
        if tail:
            selected.extend(["--- tail ---", *tail[-8:]])
        if not selected:
            selected = lines[-10:]
    else:
        mode = "failure_verbose" if verbose else "failure_focused"
        kept_idx: set[int] = set()
        pre_ctx = 6 if verbose else 3
        post_ctx = 9 if verbose else 6
        # Preserve fixture/setup warnings above errors so root causes outside the traceback stay visible
        warn_cap = 16 if verbose else 6
        warn_pad = 1 if verbose else 0
        for wi in unique_warning_indices[:warn_cap]:
            warnings_kept_idx.add(wi)
            for k in range(max(0, wi - warn_pad), min(len(lines), wi + warn_pad + 1)):
                ln = lines[k]
                if not _PASS_NOISE_RE.search(ln):
                    kept_idx.add(k)
        # Keep context windows around error/failure anchors, collapsing noisy external stack frames
        for ei in error_indices[:40]:
            for k in range(max(0, ei - pre_ctx), min(len(lines), ei + post_ctx)):
                ln = lines[k]
                if _EXTERNAL_FRAME_RE.search(ln) and (not repo_str or repo_str not in ln):
                    continue
                if _PASS_NOISE_RE.search(ln):
                    continue
                kept_idx.add(k)
        # Always include final summary lines
        for idx in range(max(0, len(lines) - 12), len(lines)):
            if lines[idx].strip() and not _PASS_NOISE_RE.search(lines[idx]):
                kept_idx.add(idx)

        last_i = -2
        for idx in sorted(kept_idx):
            if last_i >= 0 and idx > last_i + 1:
                selected.append(f"... [{idx - last_i - 1} lines omitted] ...")
            selected.append(lines[idx])
            last_i = idx
        if not selected:
            selected = lines[:10] + ["... [middle omitted] ..."] + lines[-20:]

    warnings_detected = len(unique_warning_indices)
    warnings_omitted_pre_cap = max(0, warnings_detected - len(warnings_kept_idx))

    # Enforce strict token budget (prioritize summary footer + top failure details)
    header = f"[compressed {len(lines)} lines (~{raw_tok:,} tok) -> budget {budget_tokens} tok | mode={mode}]"
    all_footer_lines = list(dict.fromkeys(summary_lines[-5:]))
    warn_notice = (
        f"... [{warnings_omitted_pre_cap} warning/setup line(s) omitted; inspect full_log or rerun with --verbose]"
        if warnings_omitted_pre_cap > 0
        else ""
    )
    footer_reserve_txt = ("\n--- summary ---\n" + "\n".join(all_footer_lines)) if all_footer_lines else ""
    reserve = estimate_tokens(header + "\n" + warn_notice + "\n" + footer_reserve_txt + "\n... [truncated; slice full_log path or rerun with --verbose for full context]")
    avail = max(40, budget_tokens - reserve)

    kept_lines: List[str] = []
    acc = 0
    truncated = False
    # If failure mode has early warnings AND late errors, ensure error anchors aren't starved by warnings
    if exit_code != 0 and unique_warning_indices and error_indices:
        warn_texts = {lines[wi] for wi in warnings_kept_idx}
        # Reserve at least 65% of body budget for error/traceback lines
        warn_budget = max(25, int(avail * 0.30))
        warn_acc = 0
        filtered_selected: List[str] = []
        dropped_warns = 0
        for ln in selected:
            if ln in warn_texts:
                lt = estimate_tokens(ln + "\n")
                if warn_acc + lt > warn_budget:
                    dropped_warns += 1
                    continue
                warn_acc += lt
            filtered_selected.append(ln)
        if dropped_warns > 0:
            warnings_omitted_pre_cap += dropped_warns
            warn_notice = f"... [{warnings_omitted_pre_cap} warning/setup line(s) omitted; inspect full_log or rerun with --verbose]"
        selected = filtered_selected

    for ln in selected:
        lt = estimate_tokens(ln + "\n")
        if kept_lines and acc + lt > avail:
            truncated = True
            break
        kept_lines.append(ln)
        acc += lt

    warnings_actually_included = sum(1 for wi in unique_warning_indices if lines[wi] in kept_lines)
    warnings_omitted = max(0, warnings_detected - warnings_actually_included)
    if warnings_omitted > 0 and not warn_notice:
        warn_notice = f"... [{warnings_omitted} warning/setup line(s) omitted; inspect full_log or rerun with --verbose]"

    footer_lines = [s for s in all_footer_lines if s not in kept_lines[-6:]]
    footer_txt = ("\n--- summary ---\n" + "\n".join(footer_lines)) if footer_lines else ""
    parts = [header, "\n".join(kept_lines)]
    if warn_notice:
        parts.append(warn_notice)
    if truncated:
        parts.append("... [truncated; slice full_log path or rerun with --verbose for full context]")
    if footer_txt:
        parts.append(footer_txt.lstrip("\n"))
    compact = "\n".join(p for p in parts if p).strip()
    ctok = estimate_tokens(compact)
    savings = round(max(0.0, (1.0 - ctok / max(1, raw_tok)) * 100), 1)
    return compact, {
        "raw_tokens_est": raw_tok,
        "compact_tokens_est": ctok,
        "token_savings_pct": savings,
        "mode": mode,
        "truncated": truncated,
        "warnings_detected": warnings_detected,
        "warnings_included": warnings_actually_included,
        "warnings_omitted": warnings_omitted,
    }


_SIG_PATTERNS = (
    re.compile(r"^(?:FAILED|FAIL:|ERROR:)\s+([^\n]{2,120})"),
    re.compile(r"^---\s+FAIL:\s+(\S+)"),
    re.compile(r"^FAIL\s+(\S+)"),
    re.compile(r"^test\s+(\S+)\s+\.\.\.\s+FAILED"),
    re.compile(r"^([^\s:]+):(\d+)(?::\d+)?:\s*(?:fatal\s+)?error:\s*([^\n]{2,80})"),
    re.compile(r"^((?:AssertionError|TypeError|ValueError|RuntimeError|KeyError|AttributeError):\s*[^\n]{0,80})"),
)


def _extract_failure_signatures(raw_text: str) -> List[str]:
    cleaned = _strip_ansi_and_cr(raw_text)
    sigs: List[str] = []
    seen: set[str] = set()
    for ln in cleaned.splitlines():
        s = ln.strip()
        if not s:
            continue
        sig: Optional[str] = None
        for idx_p, pat in enumerate(_SIG_PATTERNS):
            m = pat.match(s)
            if m:
                if idx_p == 4:
                    sig = f"{Path(m.group(1)).name}:{m.group(3).strip()[:60]}"
                else:
                    sig = m.group(1).strip()[:100]
                break
        if sig and sig not in seen:
            seen.add(sig)
            sigs.append(sig)
            if len(sigs) >= 50:
                break
    return sigs


def _load_previous_cmd_log(repo: Path, cmd_display: str) -> Optional[Tuple[int, str]]:
    repo_r = repo.resolve()
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", cmd_display)[:36].strip("_") or "cmd"
    candidates: List[Path] = []
    for sub in (".agent-state/logs", ".agent-index/logs"):
        ldir = repo_r / sub
        if ldir.is_dir() and not ldir.is_symlink() and is_within(ldir, repo_r):
            candidates.extend(p for p in ldir.glob(f"*-{slug}.log") if p.is_file() and not p.is_symlink())
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    newest = candidates[0]
    if not is_within(newest, repo_r):
        return None
    try:
        raw = newest.read_bytes()[:524_288].decode("utf-8", errors="replace")
    except OSError:
        return None
    m_ec = re.search(r"^#\s*exit_code:\s*(-?\d+)", raw, re.MULTILINE)
    if not m_ec:
        return None
    prev_ec = int(m_ec.group(1))
    parts = raw.split("\n\n", 1)
    body = parts[1] if len(parts) == 2 else raw
    return prev_ec, body


def _archive_full_log(repo: Path, cmd_display: str, exit_code: int, raw_text: str) -> Optional[str]:
    repo_r = repo.resolve()
    base_dir = (repo_r / ".agent-state") if (repo_r / ".agent-state").is_dir() else (repo_r / ".agent-index")
    if base_dir.is_symlink() or (base_dir.exists() and not is_within(base_dir, repo_r)):
        return None
    logs_dir = base_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", cmd_display)[:36].strip("_") or "cmd"
    fname = f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}.log"
    lp = logs_dir / fname
    atomic_write_text(lp, f"# cmd: {sanitize_inline(cmd_display)}\n# exit_code: {exit_code}\n\n{redact_secrets(raw_text)}\n")
    # Rotate: keep only 20 most recent logs
    old_logs = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in old_logs[20:]:
        try:
            old.unlink()
        except OSError:
            pass
    try:
        return lp.relative_to(repo_r).as_posix()
    except ValueError:
        return str(lp)


def run_compact(
    repo: Path,
    cmd: Sequence[str] | str,
    *,
    budget_tokens: int = 800,
    timeout: int = 120,
    shell: bool = False,
    archive_log: bool = True,
    include_trace_slices: bool = True,
    trace_budget_tokens: Optional[int] = None,
    max_trace_frames: int = 4,
    verbose: bool = False,
) -> Dict[str, Any]:
    repo_r = repo.resolve()
    cmd_display = cmd if isinstance(cmd, str) else " ".join(cmd)
    t0 = time.perf_counter()
    timed_out = False
    try:
        child_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        proc = subprocess.run(
            cmd,
            cwd=str(repo_r),
            shell=shell,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=child_env,
            timeout=timeout,
        )
        exit_code = proc.returncode
        raw_out = proc.stdout or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        partial = exc.stdout or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", errors="replace")
        raw_out = partial + f"\nERROR: Command timed out after {timeout}s\n"
    duration_ms = round((time.perf_counter() - t0) * 1000, 1)

    eff_budget = max(budget_tokens, 1600) if verbose and budget_tokens == 800 else (budget_tokens if verbose else min(budget_tokens, _DEFAULT_MAX_BUDGET_TOKENS))
    prev_log = _load_previous_cmd_log(repo_r, cmd_display) if archive_log else None
    compact_txt, stats = compress_command_output(raw_out, exit_code, budget_tokens=eff_budget, repo=repo_r, verbose=verbose)
    delta_info: Optional[Dict[str, Any]] = None
    if prev_log is not None:
        prev_ec, prev_body = prev_log
        if exit_code != 0 and prev_ec != 0:
            cur_sigs = _extract_failure_signatures(raw_out)
            prev_sigs = _extract_failure_signatures(prev_body)
            if cur_sigs or prev_sigs:
                prev_set, cur_set = set(prev_sigs), set(cur_sigs)
                new_f = [s for s in cur_sigs if s not in prev_set]
                unchanged_f = [s for s in cur_sigs if s in prev_set]
                fixed_f = [s for s in prev_sigs if s not in cur_set]
                delta_info = {
                    "new": new_f[:10], "unchanged": unchanged_f[:10], "fixed": fixed_f[:10],
                    "new_count": len(new_f), "unchanged_count": len(unchanged_f), "fixed_count": len(fixed_f),
                }
                notes: List[str] = []
                if fixed_f:
                    notes.append("fixed: " + ", ".join(fixed_f[:2]))
                if new_f:
                    notes.append("new: " + ", ".join(new_f[:2]))
                extra = f" ({'; '.join(notes)})" if notes else ""
                banner = f"[delta vs prev run: +{len(new_f)} new, {len(unchanged_f)} unchanged, {len(fixed_f)} fixed{extra}]"
                compact_txt = banner + "\n" + compact_txt
        elif exit_code == 0 and prev_ec != 0:
            prev_sigs = _extract_failure_signatures(prev_body)
            delta_info = {"new_count": 0, "unchanged_count": 0, "fixed_count": len(prev_sigs), "recovered": True}
            compact_txt = "[delta vs prev run: all previous failures fixed (exit 0)]\n" + compact_txt
    if exit_code == 0 and (stats.get("truncated") or str(stats.get("mode", "")).startswith("success_summary")) and re.search(r"\bgit\s+(?:diff|show)\b", cmd_display) and "ae_diff_pack" not in compact_txt:
        compact_txt = compact_txt.rstrip() + "\n[Tip: use ae_diff_pack / `ae diff-pack` for budgeted diffs instead of reading full_log]"
    log_rel = _archive_full_log(repo_r, cmd_display, exit_code, raw_out) if archive_log else None

    tp_data: Optional[Dict[str, Any]] = None
    tp_md = ""
    if exit_code != 0 and include_trace_slices and raw_out.strip():
        try:
            from idx_trace import format_compact_trace_pack, trace_pack
            eff_tb = trace_budget_tokens if trace_budget_tokens is not None else min(900 if verbose else 650, max(250, eff_budget))
            tp = trace_pack(repo_r, raw_out, budget_tokens=eff_tb, max_frames=max_trace_frames)
            if tp.get("frames_included", 0) > 0:
                tp_data = tp
                tp_md = format_compact_trace_pack(tp)
        except Exception:
            pass

    res: Dict[str, Any] = {
        "cmd": redact_secrets(cmd_display),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_ms": duration_ms,
        "budget_tokens": eff_budget,
        "verbose": verbose,
        "full_log": log_rel,
        **stats,
        "output": compact_txt,
    }
    if tp_data is not None:
        res["trace_pack"] = tp_data
        res["trace_slices_md"] = tp_md
    if delta_info is not None:
        res["delta"] = delta_info
    record_saving("run", stats["raw_tokens_est"], stats["compact_tokens_est"], repo=repo_r)
    return res


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_utf8_stdio()
    ap = argparse.ArgumentParser(description="Run a command and compress verbose test/build logs to a strict token budget.")
    ap.add_argument("repo", type=Path)
    ap.add_argument("--budget-tokens", type=int, default=800)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--shell", dest="shell_cmd", default=None, help="Run command string via shell (alternative to -- <argv...>)")
    ap.add_argument("--no-trace-slices", action="store_true", help="Disable auto-appending in-repo stacktrace code slices on failure")
    ap.add_argument("--trace-budget-tokens", type=int, default=None, help="Token budget for auto-extracted failure stacktrace code slices")
    ap.add_argument("--verbose", action="store_true", help="Wider pre-error context, higher warning retention & larger default budget (anti-tunnel-vision escalation)")
    ap.add_argument("--format", choices=["compact", "json"], default="compact")
    ap.add_argument("command", nargs=argparse.REMAINDER, help="Command argv after `--`")
    args = ap.parse_args(argv)

    cmd_argv = list(args.command)
    if cmd_argv and cmd_argv[0] == "--":
        cmd_argv = cmd_argv[1:]
    common_kw = dict(
        budget_tokens=args.budget_tokens,
        timeout=args.timeout,
        include_trace_slices=not args.no_trace_slices,
        trace_budget_tokens=args.trace_budget_tokens,
        verbose=args.verbose,
    )
    if args.shell_cmd:
        res = run_compact(args.repo, args.shell_cmd, shell=True, **common_kw)
    elif cmd_argv:
        res = run_compact(args.repo, cmd_argv, shell=False, **common_kw)
    else:
        raise SystemExit("Provide either `--shell '<cmd>'` or `-- <cmd> [args...]`.")

    if args.format == "json":
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        log_note = f" | full_log={res['full_log']}" if res.get("full_log") else ""
        print(f"$ {res['cmd']} -> exit {res['exit_code']} ({res['duration_ms']}ms, ~{res['raw_tokens_est']} -> ~{res['compact_tokens_est']} tok, -{res['token_savings_pct']}%){log_note}\n{res['output']}")
        if res.get("trace_slices_md"):
            print(f"\n{res['trace_slices_md']}")
    return int(res["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
