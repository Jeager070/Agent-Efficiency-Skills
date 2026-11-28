#!/usr/bin/env python3
"""AgentEfficiency — Local IDE session transcript, repeat-read waste, USD cost & trend analyzer.

Strictly read-only on local transcript files (Antigravity, Claude Code, Codex, Gemini CLI);
redacts secrets before reporting. Computes verified API usage, estimated USD costs & cache savings,
repeat-read wasted tokens, top tool consumers, and chronological before-vs-after trends.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _ae_core import configure_utf8_stdio, estimate_tokens, parse_provider_usage, redact_secrets, sanitize_inline  # noqa: E402

_HOME = Path.home()
_DISCOVERY_SPECS: Dict[str, List[Tuple[Path, str]]] = {
    "antigravity": [(_HOME / ".gemini" / "antigravity" / "brain", "*/.system_generated/logs/transcript.jsonl")],
    "claude": [(_HOME / ".claude" / "projects", "*/*.jsonl")],
    "codex": [(_HOME / ".codex" / "sessions", "**/*.jsonl")],
    "gemini": [(_HOME / ".gemini" / "tmp", "**/chats/*.json")],
    "cursor": [(_HOME / ".cursor" / "projects", "*/agent-transcripts/*.jsonl")],
    "opencode": [(_HOME / ".local" / "share" / "opencode" / "storage", "**/*.json")],
    "cline": [
        (_HOME / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "tasks", "*/api_conversation_history.json"),
        (_HOME / ".config" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "tasks", "*/api_conversation_history.json"),
    ],
}

# Explicit maintenance tiers: Tier-1 parsers are fixture-tested in CI; Tier-2 adapters are best-effort
CLIENT_SUPPORT_TIERS: Dict[str, str] = {
    "claude": "tier1",
    "antigravity": "tier1",
    "codex": "tier1",
    "gemini": "tier1",
    "cursor": "tier2",
    "opencode": "tier2",
    "cline": "tier2",
}
_SCHEMA_DRIFT_MIN_RECORDS = 5

_FILE_PATH_RE = re.compile(r"(?:/[^\s\"'`<>|]+?\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|rs|java|kt|rb|md|json|yaml|yml|toml|sql|sh|c|cpp|h|swift|vue|svelte))")

# (substring_pattern, label, input_$/1M, output_$/1M, cache_read_mult, cache_write_mult)
_MODEL_PRICING: List[Tuple[str, str, float, float, float, float]] = [
    ("opus-4", "claude-opus-4", 15.0, 75.0, 0.10, 1.25),
    ("opus", "claude-opus", 15.0, 75.0, 0.10, 1.25),
    ("sonnet-4", "claude-sonnet-4", 3.0, 15.0, 0.10, 1.25),
    ("sonnet", "claude-sonnet", 3.0, 15.0, 0.10, 1.25),
    ("haiku-4", "claude-haiku-4", 1.0, 5.0, 0.10, 1.25),
    ("haiku", "claude-haiku", 1.0, 5.0, 0.10, 1.25),
    ("flash-lite", "gemini-flash-lite", 0.10, 0.40, 0.25, 1.0),
    ("flash_lite", "gemini-flash-lite", 0.10, 0.40, 0.25, 1.0),
    ("flash", "gemini-flash", 0.30, 2.50, 0.25, 1.0),
    ("gemini-4", "gemini-4", 1.25, 10.0, 0.25, 1.0),
    ("gemini-3", "gemini-3", 1.25, 10.0, 0.25, 1.0),
    ("gemini", "gemini-pro", 1.25, 10.0, 0.25, 1.0),
    ("gpt-5-mini", "gpt-5-mini", 0.40, 1.60, 0.50, 1.0),
    ("gpt-4o-mini", "gpt-4o-mini", 0.15, 0.60, 0.50, 1.0),
    ("o4-mini", "o4-mini", 1.10, 4.40, 0.25, 1.0),
    ("gpt-5", "gpt-5", 2.0, 8.0, 0.50, 1.0),
    ("o3", "o3", 2.0, 8.0, 0.25, 1.0),
]

_SOURCE_DEFAULT_PRICING: Dict[str, Tuple[str, float, float, float, float]] = {
    "antigravity": ("gemini-pro (est)", 1.25, 10.0, 0.25, 1.0),
    "gemini": ("gemini-pro (est)", 1.25, 10.0, 0.25, 1.0),
    "claude": ("claude-sonnet (est)", 3.0, 15.0, 0.10, 1.25),
    "codex": ("gpt-5 (est)", 2.0, 8.0, 0.50, 1.0),
    "cursor": ("claude-sonnet (est)", 3.0, 15.0, 0.10, 1.25),
    "opencode": ("claude-sonnet (est)", 3.0, 15.0, 0.10, 1.25),
    "cline": ("claude-sonnet (est)", 3.0, 15.0, 0.10, 1.25),
}

_USER_PRICING_CACHE: Optional[List[Tuple[str, str, float, float, float, float]]] = None


def _load_user_pricing() -> List[Tuple[str, str, float, float, float, float]]:
    global _USER_PRICING_CACHE
    if _USER_PRICING_CACHE is not None:
        return _USER_PRICING_CACHE
    out: List[Tuple[str, str, float, float, float, float]] = []
    cfg = Path.home() / ".agent-efficiency" / "pricing.json"
    if cfg.is_file():
        try:
            raw = json.loads(cfg.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for needle, vals in raw.items():
                    if isinstance(vals, dict):
                        out.append((
                            str(needle).lower(),
                            str(vals.get("label", needle)),
                            float(vals.get("input", 3.0)),
                            float(vals.get("output", 15.0)),
                            float(vals.get("cache_read_mult", 0.10)),
                            float(vals.get("cache_write_mult", 1.25)),
                        ))
        except Exception:
            pass
    _USER_PRICING_CACHE = out
    return out


def _resolve_pricing(model_name: str, source: str) -> Tuple[str, float, float, float, float]:
    ml = (model_name or "").lower()
    if ml:
        for table in (_load_user_pricing(), _MODEL_PRICING):
            for needle, label, inp, outp, rmult, wmult in table:
                if needle in ml:
                    return model_name, inp, outp, rmult, wmult
    return _SOURCE_DEFAULT_PRICING.get(source, ("balanced-default (est)", 2.5, 10.0, 0.20, 1.10))


def discover_transcripts(source: str = "auto", explicit_path: Optional[Path] = None, limit: int = 5) -> List[Tuple[str, Path]]:
    """Find the most recent local IDE transcript files."""
    if explicit_path is not None:
        ep = explicit_path.expanduser().resolve()
        if ep.is_file():
            return [("custom", ep)]
        if ep.is_dir():
            cands = sorted(
                [p for p in list(ep.rglob("*.jsonl")) + list(ep.rglob("*.json")) if p.is_file()],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            return [("custom", p) for p in cands[: max(1, limit)]]
        return []

    sources = list(_DISCOVERY_SPECS.keys()) if source == "auto" else [source]
    found: List[Tuple[float, str, Path]] = []
    for src_name in sources:
        for base, pattern in _DISCOVERY_SPECS.get(src_name, []):
            if not base.is_dir():
                continue
            try:
                for p in base.glob(pattern):
                    if p.is_file() and not p.is_symlink():
                        try:
                            found.append((p.stat().st_mtime, src_name, p))
                        except OSError:
                            pass
            except OSError:
                continue
    found.sort(key=lambda x: x[0], reverse=True)
    return [(s, p) for _mt, s, p in found[: max(1, limit)]]


def _iter_records(path: Path) -> Iterable[Dict[str, Any]]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() == ".jsonl":
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    yield obj
            except Exception:
                continue
    else:
        try:
            obj = json.loads(raw)
        except Exception:
            return
        if isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict):
                    yield item
        elif isinstance(obj, dict):
            for key in ("messages", "turns", "events", "history"):
                if isinstance(obj.get(key), list):
                    for item in obj[key]:
                        if isinstance(item, dict):
                            yield item
                    return
            yield obj


def _extract_model_hint(rec: Dict[str, Any]) -> Optional[str]:
    for cand in (
        rec.get("model"),
        rec.get("model_name"),
        (rec.get("message") or {}).get("model") if isinstance(rec.get("message"), dict) else None,
        (rec.get("metadata") or {}).get("model") if isinstance(rec.get("metadata"), dict) else None,
    ):
        if isinstance(cand, str) and cand.strip():
            return cand.strip()
    return None


def _extract_usage_dicts(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    # Note: Antigravity logs uncached `input_tokens` separately from `cache_read_tokens` (additive, like Anthropic).
    if rec.get("input_tokens") is not None or rec.get("output_tokens") is not None or rec.get("cache_read_tokens") is not None:
        flat: Dict[str, Any] = {}
        if rec.get("input_tokens") is not None:
            flat["input_tokens"] = rec["input_tokens"]
        if rec.get("output_tokens") is not None:
            flat["output_tokens"] = rec["output_tokens"]
        if rec.get("cache_read_tokens") is not None:
            flat["cache_read_input_tokens"] = rec["cache_read_tokens"]
        if flat:
            found.append(flat)
    for candidate in (
        rec.get("usage"),
        rec.get("usageMetadata"),
        (rec.get("message") or {}).get("usage") if isinstance(rec.get("message"), dict) else None,
        (rec.get("payload") or {}).get("usage") if isinstance(rec.get("payload"), dict) else None,
        (rec.get("metadata") or {}).get("usage") if isinstance(rec.get("metadata"), dict) else None,
    ):
        if isinstance(candidate, dict) and candidate:
            found.append(candidate)
    return found


def _extract_tool_events(rec: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    """Extract (tool_name, args_hint, output_text) tuples across Antigravity/Claude/Codex/Gemini transcript schemas."""
    events: List[Tuple[str, str, str]] = []

    if isinstance(rec.get("tool_calls"), list):
        for tc in rec["tool_calls"]:
            if isinstance(tc, dict) and isinstance(tc.get("name"), str):
                args_obj = tc.get("args") or tc.get("arguments") or {}
                args_s = json.dumps(args_obj, ensure_ascii=False) if not isinstance(args_obj, str) else args_obj
                events.append((tc["name"], args_s, ""))

    rtype = rec.get("type")
    if (
        isinstance(rtype, str)
        and rtype.lower() not in (
            "user", "assistant", "planner", "planner_response", "model", "thought",
            "system", "system_message", "user_input", "generic", "checkpoint", "context_summary",
        )
        and rec.get("content") is not None
        and not isinstance(rec.get("tool_calls"), list)
    ):
        out_obj = rec.get("content")
        out_s = json.dumps(out_obj, ensure_ascii=False) if not isinstance(out_obj, str) else out_obj
        events.append((rtype, "", out_s))

    tname = rec.get("tool") or rec.get("tool_name") or rec.get("toolName") or rec.get("name")
    if isinstance(tname, str) and tname and any(k in rec for k in ("output", "result", "response", "content", "arguments", "args", "input")):
        args_obj = rec.get("arguments") or rec.get("args") or rec.get("input") or {}
        out_obj = rec.get("output") if rec.get("output") is not None else (rec.get("result") if rec.get("result") is not None else rec.get("response", ""))
        args_str = json.dumps(args_obj, ensure_ascii=False) if not isinstance(args_obj, str) else args_obj
        out_str = json.dumps(out_obj, ensure_ascii=False) if not isinstance(out_obj, str) else out_obj
        events.append((tname, args_str, out_str))

    msg = rec.get("message") if isinstance(rec.get("message"), dict) else rec
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        for blk in content:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "tool_use":
                bn = str(blk.get("name") or "tool")
                bi = json.dumps(blk.get("input") or {}, ensure_ascii=False)
                events.append((bn, bi, ""))
            elif btype == "tool_result":
                rc = blk.get("content", "")
                if isinstance(rc, list):
                    rc = "\n".join(str(x.get("text", x)) if isinstance(x, dict) else str(x) for x in rc)
                elif not isinstance(rc, str):
                    rc = json.dumps(rc, ensure_ascii=False)
                events.append((str(blk.get("tool_name") or "tool_result"), "", rc))
    return events


def _is_read_tool(tname: str) -> bool:
    tl = tname.lower()
    return any(k in tl for k in ("read", "view", "cat")) and not any(w in tl for w in ("write", "edit", "replace", "patch"))


def _is_shell_tool(tname: str) -> bool:
    tl = tname.lower()
    return any(k in tl for k in ("command", "bash", "shell", "terminal", "exec"))


def _parse_read_args(args_s: str) -> List[Tuple[str, bool, str, Optional[int]]]:
    """Return list of `(path, is_full_read, range_label, line_span)` parsed from tool call arguments."""
    results: List[Tuple[str, bool, str, Optional[int]]] = []
    if not args_s:
        return results
    try:
        obj = json.loads(args_s)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        fp = obj.get("Path") or obj.get("file_path") or obj.get("path") or obj.get("AbsolutePath") or obj.get("TargetFile")
        if isinstance(fp, str) and fp.strip():
            clean_fp = fp.strip().strip('"').strip("'")
            s_ln = obj.get("StartLine") or obj.get("start_line") or obj.get("offset")
            e_ln = obj.get("EndLine") or obj.get("end_line") or obj.get("limit")
            is_full = s_ln is None and e_ln is None
            rng = "full" if is_full else f"{s_ln or 1}-{e_ln or 'end'}"
            span: Optional[int] = None
            try:
                if s_ln is not None and e_ln is not None:
                    span = max(1, int(str(e_ln).strip('"')) - int(str(s_ln).strip('"')) + 1)
            except ValueError:
                span = None
            results.append((clean_fp, is_full, rng, span))
            return results
    for fp in dict.fromkeys(_FILE_PATH_RE.findall(args_s)):
        results.append((fp.strip('"').strip("'"), True, "full", None))
    return results


def _parse_line_interval(rng: str, is_full: bool) -> Optional[Tuple[int, int]]:
    if is_full or rng == "full":
        return (1, 10**9)
    m = re.fullmatch(r"(\d+)-(\d+)", rng.strip())
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return (min(a, b), max(a, b))
    m_end = re.fullmatch(r"(\d+)-end", rng.strip())
    if m_end:
        return (int(m_end.group(1)), 10**9)
    return None


def _overlap_line_count(interval: Tuple[int, int], seen: Sequence[Tuple[int, int]]) -> int:
    s, e = interval
    if not seen or e < s:
        return 0
    intervals = sorted(seen)
    merged: List[List[int]] = []
    for a, b in intervals:
        if not merged or a > merged[-1][1] + 1:
            merged.append([a, b])
        else:
            if b > merged[-1][1]:
                merged[-1][1] = b
    overlap = 0
    for a, b in merged:
        lo = max(s, a)
        hi = min(e, b)
        if hi >= lo:
            overlap += hi - lo + 1
    return overlap


def _fallback_read_tokens(fp: str, is_full: bool, span: Optional[int]) -> int:
    """When compact transcripts elide read_file bodies, estimate tokens safely from local file stat (read-only)."""
    if span is not None:
        return max(10, span * 10)
    if is_full and fp.startswith("/"):
        try:
            p = Path(fp)
            if p.is_file() and not p.is_symlink():
                return max(1, min(46080, p.stat().st_size) // 4)
        except OSError:
            pass
    return 0


def analyze_transcript(path: Path, source: str = "custom") -> Dict[str, Any]:
    api_in = api_cached = api_write = api_out = 0
    api_calls = 0
    peak_turn_input_tokens = 0
    est_total_tok = 0
    tool_tokens: Dict[str, int] = defaultdict(int)
    tool_calls: Counter[str] = Counter()
    heavy_calls: List[Dict[str, Any]] = []
    read_events: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    pending_reads: List[Dict[str, Any]] = []
    models_seen: Counter[str] = Counter()
    record_count = 0
    assistant_turns = 0

    try:
        st_mtime = path.stat().st_mtime
    except OSError:
        st_mtime = 0.0

    for rec in _iter_records(path):
        record_count += 1
        if isinstance(rec, dict):
            role = str(rec.get("role") or rec.get("type") or "").lower()
            if role in ("assistant", "model", "ai"):
                assistant_turns += 1
        rec_raw_tok = estimate_tokens(json.dumps(rec, ensure_ascii=False))
        est_total_tok += rec_raw_tok

        mh = _extract_model_hint(rec)
        if mh:
            models_seen[mh] += 1

        for u in _extract_usage_dicts(rec):
            p = parse_provider_usage(u)
            if p["input_tokens"] > 0 or p["output_tokens"] > 0:
                api_calls += 1
                api_in += p["input_tokens"]
                api_cached += p["cache_read_tokens"]
                api_write += p["cache_write_tokens"]
                api_out += p["output_tokens"]
                if p["input_tokens"] > peak_turn_input_tokens:
                    peak_turn_input_tokens = p["input_tokens"]

        for tname, args_s, out_s in _extract_tool_events(rec):
            out_tok = estimate_tokens(out_s)
            arg_tok = estimate_tokens(args_s)
            t_tok = out_tok + arg_tok
            tool_tokens[tname] += t_tok
            tool_calls[tname] += 1
            if t_tok >= 400:
                hint = sanitize_inline(redact_secrets(args_s or out_s))[:90]
                heavy_calls.append({"tool": tname, "tokens_est": t_tok, "preview": hint})

            if _is_read_tool(tname):
                parsed = _parse_read_args(args_s)
                if parsed:
                    for fp, is_full, rng, span in parsed:
                        ev = {"is_full": is_full, "range": rng, "span": span, "tokens_est": out_tok if out_s else 0}
                        read_events[fp].append(ev)
                        if not out_s:
                            pending_reads.append(ev)
                elif out_s and pending_reads:
                    pending_reads.pop(0)["tokens_est"] = out_tok
            elif tname.lower() == "tool_result" and out_s and pending_reads:
                pending_reads.pop(0)["tokens_est"] = out_tok

    heavy_calls.sort(key=lambda x: -x["tokens_est"])

    repeated_reads: List[Dict[str, Any]] = []
    chunked_reads: List[Dict[str, Any]] = []
    for fp, evs in read_events.items():
        for e in evs:
            if e["tokens_est"] == 0:
                e["tokens_est"] = _fallback_read_tokens(fp, e["is_full"], e.get("span"))
        if len(evs) >= 2:
            full_cnt = sum(1 for e in evs if e["is_full"])
            tot_r_tok = sum(e["tokens_est"] for e in evs)
            seen_intervals: List[Tuple[int, int]] = []
            first_iv = _parse_line_interval(evs[0]["range"], evs[0]["is_full"])
            if first_iv is not None:
                seen_intervals.append(first_iv)
            wasted_tok = 0
            overlap_reads = 0
            for e in evs[1:]:
                iv = _parse_line_interval(e["range"], e["is_full"])
                if e["is_full"] or any(si == (1, 10**9) for si in seen_intervals):
                    wasted_tok += e["tokens_est"]
                    overlap_reads += 1
                elif iv is not None and iv[1] < 10**9:
                    span_lines = max(1, iv[1] - iv[0] + 1)
                    ov = _overlap_line_count(iv, seen_intervals)
                    if ov > 0:
                        wasted_tok += int(round(e["tokens_est"] * (min(ov, span_lines) / span_lines)))
                        overlap_reads += 1
                elif iv is not None:
                    # Open-ended `start-end`: overlaps only if an earlier read reached >= iv[0]
                    if any(sb >= iv[0] for _sa, sb in seen_intervals):
                        wasted_tok += e["tokens_est"]
                        overlap_reads += 1
                else:
                    wasted_tok += e["tokens_est"]
                    overlap_reads += 1
                if iv is not None:
                    seen_intervals.append(iv)

            if overlap_reads > 0 or full_cnt >= 2 or wasted_tok > 0:
                repeated_reads.append({
                    "path": fp,
                    "reads": len(evs),
                    "full_reads": full_cnt,
                    "overlap_reads": overlap_reads,
                    "ranges": [e["range"] for e in evs[:8]],
                    "total_read_tokens_est": tot_r_tok,
                    "wasted_tokens_est": wasted_tok,
                })
            else:
                chunked_reads.append({
                    "path": fp,
                    "reads": len(evs),
                    "ranges": [e["range"] for e in evs[:8]],
                    "total_read_tokens_est": tot_r_tok,
                })
    repeated_reads.sort(key=lambda x: (-x["wasted_tokens_est"], -x["full_reads"], -x["reads"], x["path"]))
    repeat_read_waste_tok = sum(r["wasted_tokens_est"] for r in repeated_reads)
    repeated_full_reads_extra = sum(max(0, r["full_reads"] - 1) for r in repeated_reads)
    unique_files_read = len(read_events)
    total_read_calls = sum(len(evs) for evs in read_events.values())
    repeated_files_count = len(repeated_reads)
    chunked_files_count = len(chunked_reads)

    top_tools = [
        {"tool": t, "calls": tool_calls[t], "tokens_est": tok}
        for t, tok in sorted(tool_tokens.items(), key=lambda kv: -kv[1])[:10]
    ]

    shell_tok = sum(tok for t, tok in tool_tokens.items() if _is_shell_tool(t))
    read_tok = sum(tok for t, tok in tool_tokens.items() if _is_read_tool(t))

    dominant_model = models_seen.most_common(1)[0][0] if models_seen else ""
    model_lbl, in_price, out_price, r_mult, w_mult = _resolve_pricing(dominant_model, source)
    if api_in > 0 or api_out > 0:
        uncached_in = max(0, api_in - api_cached - api_write)
        est_cost_usd = (uncached_in * in_price + api_cached * in_price * r_mult + api_write * in_price * w_mult + api_out * out_price) / 1_000_000.0
        est_cost_no_cache = (api_in * in_price + api_out * out_price) / 1_000_000.0
        est_cache_savings = max(0.0, est_cost_no_cache - est_cost_usd)
        cost_basis = "api_usage"
    else:
        est_cost_usd = (est_total_tok * in_price) / 1_000_000.0
        est_cost_no_cache = est_cost_usd
        est_cache_savings = 0.0
        cost_basis = "estimated_transcript_text"

    tool_events_parsed = sum(tool_calls.values())
    support_tier = CLIENT_SUPPORT_TIERS.get(source, "custom")
    schema_warning: Optional[str] = None
    if record_count >= _SCHEMA_DRIFT_MIN_RECORDS and tool_events_parsed == 0 and api_calls == 0:
        tier_note = " (best-effort Tier-2 adapter)" if support_tier == "tier2" else ""
        schema_warning = (
            f"Parsed {record_count} record(s) from '{source}'{tier_note} ({path.name}) but extracted "
            "0 tool events and 0 API usage entries — client transcript schema may have changed."
        )

    turn_count = max(api_calls, assistant_turns)
    if turn_count == 0 and record_count > 0:
        turn_count = record_count
    long_session = turn_count > 35

    recommendations: List[str] = []
    if schema_warning:
        recommendations.append(schema_warning)
    if long_session or repeat_read_waste_tok >= 2000 or repeated_full_reads_extra >= 3:
        why = f"{turn_count} turns (>35)" if long_session else f"~{repeat_read_waste_tok:,} tok repeat-read waste"
        recommendations.append(
            f"Net-turn context cost warning ({why}): long chats replay full context every turn — start fresh chat via `ae checkpoint` -> `ae resume`."
        )
    if peak_turn_input_tokens >= 60_000:
        recommendations.append(
            f"Peak single-turn input hit ~{peak_turn_input_tokens:,} tok (>=60k precision-drop zone) — reset sessions per milestone via `ae checkpoint` -> `ae resume`."
        )
    if shell_tok >= 1200:
        recommendations.append(f"Shell/command outputs consumed ~{shell_tok:,} tok — wrap noisy test/build commands via `ae run -- <cmd>` (or `context_index.py run`) for 80–95% reduction.")
    if repeated_reads:
        top_r = repeated_reads[0]
        waste_note = f", ~{repeat_read_waste_tok:,} wasted tok" if repeat_read_waste_tok > 0 else ""
        recommendations.append(f"{len(repeated_reads)} file(s) were read multiple times (e.g. {top_r['path']} x{top_r['reads']}{waste_note}) — use `ae slice`/`outline` + `record-inspection`.")
    if read_tok >= 4000:
        recommendations.append(f"File reads consumed ~{read_tok:,} tok — prefer `ae search`/`outline`/`slice` over full-file reads.")
    hit_rate = round((api_cached / api_in) * 100.0, 2) if api_in > 0 else None
    if hit_rate is not None and hit_rate < 40.0 and api_in >= 10000:
        recommendations.append(f"Verified cache hit rate is only {hit_rate}% — check for volatile tokens in system/project prompts with `prompt_cache.py lint`.")

    return {
        "source": source,
        "support_tier": support_tier,
        "path": str(path),
        "mtime": st_mtime,
        "modified_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(st_mtime)) if st_mtime else None,
        "records": record_count,
        "turn_count": turn_count,
        "long_session": long_session,
        "peak_turn_input_tokens": peak_turn_input_tokens,
        "tool_events_parsed": tool_events_parsed,
        "schema_warning": schema_warning,
        "estimated_transcript_tokens": est_total_tok,
        "shell_tokens_est": shell_tok,
        "read_tokens_est": read_tok,
        "unique_files_read": unique_files_read,
        "total_read_calls": total_read_calls,
        "repeated_files_count": repeated_files_count,
        "chunked_files_count": chunked_files_count,
        "repeat_read_waste_tokens_est": repeat_read_waste_tok,
        "repeated_full_reads_extra": repeated_full_reads_extra,
        "api_usage_found": api_calls > 0,
        "api_usage": {
            "calls": api_calls,
            "input_tokens": api_in,
            "cache_read_tokens": api_cached,
            "cache_write_tokens": api_write,
            "output_tokens": api_out,
            "cache_hit_rate_pct": hit_rate,
        },
        "cost_estimate": {
            "model": model_lbl,
            "basis": cost_basis,
            "est_cost_usd": round(est_cost_usd, 4),
            "est_cost_without_cache_usd": round(est_cost_no_cache, 4),
            "est_cache_savings_usd": round(est_cache_savings, 4),
        },
        "top_tools": top_tools,
        "top_heavy_calls": heavy_calls[:8],
        "repeated_file_reads": repeated_reads[:10],
        "chunked_file_reads": chunked_reads[:10],
        "recommendations": recommendations,
    }


def _pct_delta(before: float, after: float) -> Optional[float]:
    if before <= 0:
        return None
    return round(((after - before) / before) * 100.0, 1)


def _compute_trend(sessions: Sequence[Dict[str, Any]], compare_window: Optional[int] = None) -> Optional[Dict[str, Any]]:
    if len(sessions) < 2:
        return None
    chrono = sorted(sessions, key=lambda s: (s.get("mtime", 0.0), s.get("path", "")))
    if compare_window is not None and compare_window > 0 and len(chrono) >= 2:
        w = min(compare_window, len(chrono) // 2)
        if w >= 1:
            older = chrono[-2 * w : -w]
            newer = chrono[-w:]
        else:
            older, newer = chrono[:1], chrono[1:]
    else:
        mid = len(chrono) // 2
        older, newer = chrono[:mid], chrono[mid:]

    def _avg(group: Sequence[Dict[str, Any]], fn: Any) -> float:
        vals = [fn(s) for s in group]
        return sum(vals) / max(1, len(vals))

    def _weighted_cache_hit(group: Sequence[Dict[str, Any]]) -> Optional[float]:
        tot_in = sum(int(s["api_usage"]["input_tokens"]) for s in group if s.get("api_usage", {}).get("input_tokens", 0) > 0)
        tot_cached = sum(int(s["api_usage"]["cache_read_tokens"]) for s in group if s.get("api_usage", {}).get("input_tokens", 0) > 0)
        if tot_in <= 0:
            return None
        return (tot_cached / tot_in) * 100.0

    b_tok = _avg(older, lambda s: s["estimated_transcript_tokens"])
    a_tok = _avg(newer, lambda s: s["estimated_transcript_tokens"])
    b_shell = _avg(older, lambda s: s["shell_tokens_est"])
    a_shell = _avg(newer, lambda s: s["shell_tokens_est"])
    b_read = _avg(older, lambda s: s["read_tokens_est"])
    a_read = _avg(newer, lambda s: s["read_tokens_est"])
    b_rep = _avg(older, lambda s: s["repeat_read_waste_tokens_est"])
    a_rep = _avg(newer, lambda s: s["repeat_read_waste_tokens_est"])
    b_cost = _avg(older, lambda s: s["cost_estimate"]["est_cost_usd"])
    a_cost = _avg(newer, lambda s: s["cost_estimate"]["est_cost_usd"])
    b_hit = _weighted_cache_hit(older)
    a_hit = _weighted_cache_hit(newer)

    return {
        "older_sessions": len(older),
        "newer_sessions": len(newer),
        "cache_hit_basis": "token_weighted",
        "metrics": {
            "avg_transcript_tokens": {"before": round(b_tok, 1), "after": round(a_tok, 1), "delta_pct": _pct_delta(b_tok, a_tok)},
            "avg_shell_tokens": {"before": round(b_shell, 1), "after": round(a_shell, 1), "delta_pct": _pct_delta(b_shell, a_shell)},
            "avg_read_tokens": {"before": round(b_read, 1), "after": round(a_read, 1), "delta_pct": _pct_delta(b_read, a_read)},
            "avg_repeat_read_waste_tokens": {"before": round(b_rep, 1), "after": round(a_rep, 1), "delta_pct": _pct_delta(b_rep, a_rep)},
            "avg_est_cost_usd": {"before": round(b_cost, 4), "after": round(a_cost, 4), "delta_pct": _pct_delta(b_cost, a_cost)},
            "avg_cache_hit_rate_pct": {
                "before": round(b_hit, 2) if b_hit is not None else None,
                "after": round(a_hit, 2) if a_hit is not None else None,
                "delta_pp": round(a_hit - b_hit, 2) if (a_hit is not None and b_hit is not None) else None,
            },
        },
    }


def audit_sessions(
    source: str = "auto",
    explicit_path: Optional[Path] = None,
    limit: int = 5,
    compare_window: Optional[int] = None,
) -> Dict[str, Any]:
    targets = discover_transcripts(source=source, explicit_path=explicit_path, limit=limit)
    sessions = [analyze_transcript(p, src) for src, p in targets]
    tot_api_in = sum(s["api_usage"]["input_tokens"] for s in sessions)
    tot_api_cached = sum(s["api_usage"]["cache_read_tokens"] for s in sessions)
    tot_api_out = sum(s["api_usage"]["output_tokens"] for s in sessions)
    tot_est = sum(s["estimated_transcript_tokens"] for s in sessions)
    tot_rep_waste = sum(s["repeat_read_waste_tokens_est"] for s in sessions)
    tot_rep_full = sum(s["repeated_full_reads_extra"] for s in sessions)
    tot_cost = round(sum(s["cost_estimate"]["est_cost_usd"] for s in sessions), 4)
    tot_cost_no_cache = round(sum(s["cost_estimate"]["est_cost_without_cache_usd"] for s in sessions), 4)
    tot_cache_savings = round(sum(s["cost_estimate"]["est_cache_savings_usd"] for s in sessions), 4)

    agg_tools: Dict[str, int] = defaultdict(int)
    agg_repeats: Dict[str, Dict[str, Any]] = {}
    for s in sessions:
        for tt in s["top_tools"]:
            agg_tools[tt["tool"]] += tt["tokens_est"]
        for rr in s["repeated_file_reads"]:
            cur = agg_repeats.setdefault(rr["path"], {"path": rr["path"], "reads": 0, "full_reads": 0, "wasted_tokens_est": 0, "sessions": 0})
            cur["reads"] += rr["reads"]
            cur["full_reads"] += rr["full_reads"]
            cur["wasted_tokens_est"] += rr["wasted_tokens_est"]
            cur["sessions"] += 1

    top_repeated = sorted(agg_repeats.values(), key=lambda x: (-x["wasted_tokens_est"], -x["full_reads"], -x["reads"], x["path"]))[:8]
    tot_shell = sum(s["shell_tokens_est"] for s in sessions)
    tot_reads = sum(s["read_tokens_est"] for s in sessions)
    tot_unique_reads = sum(int(s.get("unique_files_read", 0)) for s in sessions)
    tot_read_calls = sum(int(s.get("total_read_calls", 0)) for s in sessions)
    tot_rep_files = sum(int(s.get("repeated_files_count", 0)) for s in sessions)
    tot_chunked_files = sum(int(s.get("chunked_files_count", 0)) for s in sessions)
    overall_hit = round((tot_api_cached / tot_api_in) * 100.0, 2) if tot_api_in > 0 else None

    schema_warnings = [s["schema_warning"] for s in sessions if s.get("schema_warning")]
    long_sessions = [s for s in sessions if s.get("long_session")]
    max_turn_count = max((int(s.get("turn_count", 0)) for s in sessions), default=0)
    peak_turn_in = max((int(s.get("peak_turn_input_tokens", 0)) for s in sessions), default=0)
    all_recs: List[str] = []
    if schema_warnings:
        all_recs.append(f"Schema-drift warning on {len(schema_warnings)} session(s): {schema_warnings[0]}")
    if long_sessions or tot_rep_waste >= 2000 or tot_rep_full >= 3:
        reason = f"{len(long_sessions)} long session(s) (>35 turns, peak {max_turn_count})" if long_sessions else f"high repeat-read waste (~{tot_rep_waste:,} tok)"
        all_recs.append(
            f"Net-turn context cost warning ({reason}): start fresh chat via `ae checkpoint` -> `ae resume`."
        )
    if peak_turn_in >= 60_000:
        all_recs.append(
            f"Peak single-turn input hit ~{peak_turn_in:,} tok (>=60k precision-drop zone) — reset sessions per milestone via `ae checkpoint` -> `ae resume`."
        )
    if tot_shell >= 1200:
        all_recs.append(f"Shell/command outputs consumed ~{tot_shell:,} tok across {len(sessions)} session(s) — wrap noisy test/build commands via `ae run -- <cmd>` (or `context_index.py run`) for 80–95% reduction.")
    if top_repeated:
        tr0 = top_repeated[0]
        w_note = f", ~{tot_rep_waste:,} total wasted tok" if tot_rep_waste > 0 else ""
        all_recs.append(f"{len(agg_repeats)} file(s) were read multiple times (top: `{tr0['path']}` x{tr0['reads']}{w_note}) — use `ae slice`/`outline` + `record-inspection`.")
    if tot_reads >= 4000:
        all_recs.append(f"File reads consumed ~{tot_reads:,} tok — prefer `ae search`/`outline`/`slice` over full-file reads.")
    if overall_hit is not None and overall_hit < 40.0 and tot_api_in >= 10000:
        all_recs.append(f"Overall cache hit rate is only {overall_hit}% — audit system/project prompts with `prompt_cache.py lint`.")
    trend = _compute_trend(sessions, compare_window=compare_window)

    return {
        "source": source,
        "support_tiers": dict(CLIENT_SUPPORT_TIERS),
        "sessions_analyzed": len(sessions),
        "schema_warnings": schema_warnings,
        "totals": {
            "estimated_transcript_tokens": tot_est,
            "api_input_tokens": tot_api_in,
            "api_cache_read_tokens": tot_api_cached,
            "api_output_tokens": tot_api_out,
            "overall_cache_hit_rate_pct": overall_hit,
            "est_cost_usd": tot_cost,
            "est_cost_without_cache_usd": tot_cost_no_cache,
            "est_cache_savings_usd": tot_cache_savings,
            "shell_output_tokens_est": tot_shell,
            "read_output_tokens_est": tot_reads,
            "unique_files_read": tot_unique_reads,
            "total_read_calls": tot_read_calls,
            "repeated_files_count": tot_rep_files,
            "chunked_files_count": tot_chunked_files,
            "repeat_read_waste_tokens_est": tot_rep_waste,
            "repeated_full_reads_extra": tot_rep_full,
            "long_sessions_count": len(long_sessions),
            "max_turn_count": max_turn_count,
            "peak_turn_input_tokens": peak_turn_in,
        },
        "top_tools_across_sessions": [{"tool": t, "tokens_est": tok} for t, tok in sorted(agg_tools.items(), key=lambda kv: -kv[1])[:8]],
        "top_repeated_reads": top_repeated,
        "trend": trend,
        "recommendations": all_recs[:6],
        "sessions": sessions,
    }


def format_compact_audit(report: Dict[str, Any]) -> str:
    if report["sessions_analyzed"] == 0:
        return f"No local IDE session transcripts found for source='{report['source']}'."
    t = report["totals"]
    lines = [
        f"# IDE Session Token Audit ({report['sessions_analyzed']} session(s), source={report['source']})",
        f"- Est. transcript tokens: ~{t['estimated_transcript_tokens']:,}",
    ]
    if t["api_input_tokens"] > 0:
        lines.append(f"- Verified API tokens (cumulative across turns): in={t['api_input_tokens']:,} | cache_read={t['api_cache_read_tokens']:,} ({t['overall_cache_hit_rate_pct']}%) | out={t['api_output_tokens']:,}")
    sav_note = f" (cache saved ~${t['est_cache_savings_usd']:.4f} vs ${t['est_cost_without_cache_usd']:.4f})" if t["est_cache_savings_usd"] > 0 else ""
    lines.append(f"- Est. cost: ~${t['est_cost_usd']:.4f}{sav_note}")
    chunk_note = f", {t['chunked_files_count']} disjoint chunked" if t.get("chunked_files_count", 0) > 0 else ""
    lines.append(
        f"- Tool outputs (raw, pre-replay): reads=~{t.get('read_output_tokens_est', 0):,} tok "
        f"({t.get('unique_files_read', 0)} unique files, {t.get('total_read_calls', 0)} total calls, {t.get('repeated_files_count', 0)} repeated{chunk_note}) | "
        f"shell=~{t.get('shell_output_tokens_est', 0):,} tok"
    )
    if t["repeat_read_waste_tokens_est"] > 0 or t["repeated_full_reads_extra"] > 0:
        lines.append(f"- Repeat-read waste: ~{t['repeat_read_waste_tokens_est']:,} tok across {t['repeated_full_reads_extra']} extra full-file re-read(s)")
    if t.get("long_sessions_count", 0) > 0:
        lines.append(f"- [WARN] Long session(s): {t['long_sessions_count']} session(s) >35 turns (peak {t.get('max_turn_count', 0)} turns) — start fresh chat via `ae checkpoint` -> `ae resume`")
    if t.get("peak_turn_input_tokens", 0) >= 60_000:
        lines.append(f"- [WARN] Peak turn input ~{t['peak_turn_input_tokens']:,} tok (>=60k precision-drop zone) — reset session per milestone")
    if report["top_tools_across_sessions"]:
        lines.append("- Top tool consumers: " + ", ".join(f"{x['tool']}(~{x['tokens_est']:,} tok)" for x in report["top_tools_across_sessions"][:5]))
    if report.get("top_repeated_reads"):
        lines.append("")
        lines.append("## Repeated File Reads (Detector)")
        for rr in report["top_repeated_reads"][:5]:
            w = f", ~{rr['wasted_tokens_est']:,} wasted tok" if rr["wasted_tokens_est"] > 0 else ""
            lines.append(f"- `{rr['path']}`: {rr['reads']}x ({rr['full_reads']} full{w})")
    tr = report.get("trend")
    if tr:
        m = tr["metrics"]
        lines.append("")
        lines.append(f"## Before vs After Trend (older {tr['older_sessions']} vs newer {tr['newer_sessions']} sessions)")
        for key, label, unit in (
            ("avg_transcript_tokens", "Avg transcript tokens", "tok"),
            ("avg_shell_tokens", "Avg shell/run output", "tok"),
            ("avg_read_tokens", "Avg file read volume", "tok"),
            ("avg_repeat_read_waste_tokens", "Avg repeat-read waste", "tok"),
            ("avg_est_cost_usd", "Avg est. cost/session", "USD"),
        ):
            d = m[key]
            if d["before"] == 0 and d["after"] == 0:
                continue
            dp = f" ({d['delta_pct']:+.1f}%)" if d["delta_pct"] is not None else ""
            if unit == "USD":
                lines.append(f"- {label}: ${d['before']:.4f} -> ${d['after']:.4f}{dp}")
            else:
                lines.append(f"- {label}: ~{d['before']:,.0f} -> ~{d['after']:,.0f} {unit}{dp}")
        ch = m["avg_cache_hit_rate_pct"]
        if ch["before"] is not None and ch["after"] is not None:
            lines.append(f"- Avg cache hit rate: {ch['before']:.1f}% -> {ch['after']:.1f}% ({ch['delta_pp']:+.1f} pp)")
    if report.get("schema_warnings"):
        lines.extend(["", "## Schema-Drift Warnings", *[f"- [WARN] {w}" for w in report["schema_warnings"][:4]]])
    if report["recommendations"]:
        lines.extend(["", "## Optimization Opportunities", *[f"- {r}" for r in report["recommendations"]]])
    return "\n".join(lines)


def _fmt_tok(n: float) -> str:
    v = int(round(n))
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}k"
    return str(v)


def _bar(fraction: float, width: int = 16) -> str:
    f = max(0.0, min(1.0, fraction))
    k = int(round(f * width))
    return "█" * k + "░" * (width - k)


def _box_row(text: str, width: int = 62) -> str:
    clipped = text if len(text) <= width else (text[: max(1, width - 1)] + "…")
    return f"│{clipped:<{width}}│"


def format_card_audit(report: Dict[str, Any]) -> str:
    """Render a visual, shareable terminal receipt of IDE token waste, USD cost, and before/after trends."""
    if report["sessions_analyzed"] == 0:
        return (
            "┌──────────────────────────────────────────────────────────────┐\n"
            + _box_row("  AgentEfficiency Session Audit") + "\n"
            + "├──────────────────────────────────────────────────────────────┤\n"
            + _box_row(f"  No local transcripts found for source='{report['source']}'.") + "\n"
            + _box_row("  Supports: Claude Code, Antigravity, Codex, Gemini, Cursor,") + "\n"
            + _box_row("            OpenCode, Cline (or pass `--path <logfile>`).") + "\n"
            + "└──────────────────────────────────────────────────────────────┘"
        )
    t = report["totals"]
    n = int(report["sessions_analyzed"])
    sessions = report.get("sessions") or []
    tot_shell = sum(int(s.get("shell_tokens_est", 0)) for s in sessions)
    tot_reads = sum(int(s.get("read_tokens_est", 0)) for s in sessions)
    rep_waste = int(t["repeat_read_waste_tokens_est"])
    sources_seen = sorted({str(s.get("source", report["source"])) for s in sessions})
    src_lbl = ",".join(sources_seen)

    cost_s = f"${t['est_cost_usd']:.2f}" if t["est_cost_usd"] >= 0.01 else f"${t['est_cost_usd']:.4f}"
    sav_s = f"${t['est_cache_savings_usd']:.2f}" if t["est_cache_savings_usd"] >= 0.01 else f"${t['est_cache_savings_usd']:.4f}"
    hit = t.get("overall_cache_hit_rate_pct")

    lines = [
        "┌──────────────────────────────────────────────────────────────┐",
        _box_row(f"  AgentEfficiency Session Audit · {n} session(s) ({src_lbl})"),
        "├──────────────────────────────────────────────────────────────┤",
        _box_row(f"  Est. Cost    : {cost_s:<10}  (cache saved ~{sav_s})"),
    ]
    if t["api_input_tokens"] > 0:
        hit_str = f"{hit:.1f}%" if hit is not None else "n/a"
        hit_bar = _bar((hit or 0.0) / 100.0, width=14)
        lines.append(_box_row(f"  Cache Hit    : {hit_bar} {hit_str:>6}  (cumul. in {_fmt_tok(t['api_input_tokens'])})"))
    else:
        lines.append(_box_row(f"  Transcript   : ~{_fmt_tok(t['estimated_transcript_tokens'])} tok across {n} session(s)"))

    lines.append("├──────────────────────────────────────────────────────────────┤")
    lines.append(_box_row(
        f"  Tool Outputs (raw): {t.get('unique_files_read', 0)} uniq files, "
        f"{t.get('total_read_calls', 0)} reads ({t.get('repeated_files_count', 0)} rep)"
    ))
    peak_w = max(1, tot_shell, tot_reads, rep_waste)
    for lbl, val in (
        ("File Reads  ", tot_reads),
        ("Shell/Tests ", tot_shell),
        ("Repeat Waste", rep_waste),
    ):
        lines.append(_box_row(f"  {lbl} {_bar(val / peak_w, width=18)} ~{_fmt_tok(val):>7} tok"))

    if report.get("top_repeated_reads"):
        lines.append("├──────────────────────────────────────────────────────────────┤")
        lines.append(_box_row("  Top Repeated File Reads:"))
        for rr in report["top_repeated_reads"][:3]:
            fname = Path(rr["path"]).name[:28]
            w_s = f"~{_fmt_tok(rr['wasted_tokens_est'])} waste" if rr["wasted_tokens_est"] > 0 else f"{rr['full_reads']} full"
            lines.append(_box_row(f"    • {fname:<28} {rr['reads']:>2}x  ({w_s})"))

    tr = report.get("trend")
    if tr:
        m = tr["metrics"]
        lines.append("├──────────────────────────────────────────────────────────────┤")
        lines.append(_box_row(f"  Trend (older {tr['older_sessions']} vs newer {tr['newer_sessions']} sessions):"))
        for key, lbl, unit in (
            ("avg_shell_tokens", "Shell logs ", "tok"),
            ("avg_repeat_read_waste_tokens", "Repeat waste", "tok"),
            ("avg_est_cost_usd", "Cost/sess  ", "USD"),
        ):
            d = m[key]
            if d["before"] == 0 and d["after"] == 0:
                continue
            dp = d.get("delta_pct")
            arrow = "↓" if (dp is not None and dp < 0) else ("↑" if (dp is not None and dp > 0) else "→")
            dp_s = f"{arrow} {dp:+.1f}%" if dp is not None else ""
            if unit == "USD":
                row = f"    {lbl:<12} ${d['before']:.3f} -> ${d['after']:.3f}  {dp_s}"
            else:
                row = f"    {lbl:<12} {_fmt_tok(d['before']):>6} -> {_fmt_tok(d['after']):<6}  {dp_s}"
            lines.append(_box_row(row))
        ch = m["avg_cache_hit_rate_pct"]
        if ch["before"] is not None and ch["after"] is not None:
            arrow = "↑" if (ch["delta_pp"] or 0) > 0 else "↓"
            lines.append(_box_row(f"    Cache (wtd)  {ch['before']:.1f}% -> {ch['after']:.1f}%  {arrow} {ch['delta_pp']:+.1f} pp"))

    if report.get("schema_warnings"):
        lines.append("├──────────────────────────────────────────────────────────────┤")
        lines.append(_box_row(f"  [WARN] Schema drift in {len(report['schema_warnings'])} session(s) (0 events parsed)"))
    if t.get("long_sessions_count", 0) > 0:
        lines.append("├──────────────────────────────────────────────────────────────┤")
        lines.append(_box_row(f"  [WARN] {t['long_sessions_count']} session(s) >35 turns -> `ae checkpoint` + `ae resume`"))
    elif t.get("peak_turn_input_tokens", 0) >= 60_000:
        lines.append("├──────────────────────────────────────────────────────────────┤")
        lines.append(_box_row(f"  [WARN] Peak turn ~{_fmt_tok(t['peak_turn_input_tokens'])} (>=60k) -> reset session"))
    lines.append("├──────────────────────────────────────────────────────────────┤")
    lines.append(_box_row("  Next step: run `ae init` (auto-wrap tests) & `ae doctor`"))
    lines.append("└──────────────────────────────────────────────────────────────┘")
    if report.get("recommendations"):
        lines.append("")
        lines.append("Optimization Opportunities:")
        for r in report["recommendations"][:4]:
            lines.append(f"  - {r}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    configure_utf8_stdio()
    ap = argparse.ArgumentParser(description="Analyze local IDE agent transcripts for token waste, repeat reads, USD cost & trends.")
    ap.add_argument(
        "--source",
        choices=["auto", "antigravity", "claude", "codex", "gemini", "cursor", "opencode", "cline", "path"],
        default="auto",
    )
    ap.add_argument("--path", type=Path, default=None, help="Explicit transcript file or directory")
    ap.add_argument("--limit", type=int, default=6, help="Number of recent sessions to analyze (default 6 for trend split)")
    ap.add_argument("--compare-window", type=int, default=None, help="Compare newest N vs prior N sessions for trend")
    ap.add_argument("--format", choices=["compact", "card", "json"], default="compact")
    args = ap.parse_args(argv)
    rep = audit_sessions(source=args.source, explicit_path=args.path, limit=args.limit, compare_window=args.compare_window)
    if args.format == "json":
        print(json.dumps(rep, indent=2, ensure_ascii=False))
    elif args.format == "card":
        print(format_card_audit(rep))
    else:
        print(format_compact_audit(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
