"""Persistent local savings counter & statusline formatter (zero-dependency, lock-safe)."""
from __future__ import annotations

import json
import os
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from _ae_core.io_lock import file_lock

DEFAULT_RATE_PER_1M_USD = 3.00  # Balanced input token reference rate (e.g., Sonnet-class)
MAX_HISTORY_LINES = 2500


def default_savings_path() -> Path:
    override = os.getenv("AGENT_EFFICIENCY_SAVINGS_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".agent-efficiency" / "savings.jsonl"


def _is_temp_repo(repo: Optional[Path]) -> bool:
    if repo is None:
        return False
    try:
        rp = str(repo.resolve()).lower()
        td = str(Path(tempfile.gettempdir()).resolve()).lower()
        if rp.startswith(td):
            return True
        for prefix in ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/"):
            if rp.startswith(prefix):
                return True
    except Exception:
        return False
    return False


def record_saving(
    cmd: str,
    raw_tokens: int,
    compact_tokens: int,
    *,
    repo: Optional[Path] = None,
    savings_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Append one compact savings event to local JSONL telemetry (strictly non-fatal)."""
    if os.getenv("AGENT_EFFICIENCY_DISABLE_SAVINGS", "").strip() in ("1", "true", "yes"):
        return None
    raw_t = max(0, int(raw_tokens))
    out_t = max(0, int(compact_tokens))
    saved_t = max(0, raw_t - out_t)
    if saved_t <= 0 and raw_t <= 0:
        return None

    has_explicit_target = savings_path is not None or bool(os.getenv("AGENT_EFFICIENCY_SAVINGS_FILE", "").strip())
    if not has_explicit_target and _is_temp_repo(repo):
        return None

    target = (savings_path or default_savings_path()).expanduser()
    rec = {
        "ts": int(time.time()),
        "cmd": str(cmd)[:32],
        "repo": repo.resolve().name[:48] if repo is not None else "",
        "raw_tok": raw_t,
        "out_tok": out_t,
        "saved_tok": saved_t,
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_file = target.parent / ".savings.lock"
        with file_lock(lock_file, timeout_s=1.5):
            with target.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
            # Trim periodically if file grows large
            try:
                if target.stat().st_size > 260_000:
                    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
                    if len(lines) > MAX_HISTORY_LINES:
                        kept = lines[-MAX_HISTORY_LINES:]
                        target.write_text("\n".join(kept) + "\n", encoding="utf-8")
            except OSError:
                pass
        return rec
    except Exception:
        return None


def summarize_savings(
    *,
    days: Optional[int] = 7,
    rate_per_1m_usd: float = DEFAULT_RATE_PER_1M_USD,
    savings_path: Optional[Path] = None,
    repo_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """Aggregate recorded token & USD savings over the requested time window (`days=None` for all-time)."""
    target = (savings_path or default_savings_path()).expanduser()
    now = int(time.time())
    cutoff = (now - int(days) * 86400) if (days is not None and days > 0) else 0

    events = 0
    total_raw = 0
    total_out = 0
    total_saved = 0
    by_cmd: Dict[str, Dict[str, int]] = defaultdict(lambda: {"calls": 0, "raw_tok": 0, "out_tok": 0, "saved_tok": 0})
    repos: Dict[str, int] = defaultdict(int)

    if target.is_file():
        try:
            for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                ts = int(rec.get("ts", 0))
                if cutoff and ts < cutoff:
                    continue
                rname = str(rec.get("repo", ""))
                if repo_filter and rname != repo_filter:
                    continue
                raw_t = max(0, int(rec.get("raw_tok", 0)))
                out_t = max(0, int(rec.get("out_tok", 0)))
                saved_t = max(0, int(rec.get("saved_tok", max(0, raw_t - out_t))))
                cname = str(rec.get("cmd", "other"))
                events += 1
                total_raw += raw_t
                total_out += out_t
                total_saved += saved_t
                c = by_cmd[cname]
                c["calls"] += 1
                c["raw_tok"] += raw_t
                c["out_tok"] += out_t
                c["saved_tok"] += saved_t
                if rname:
                    repos[rname] += saved_t
        except OSError:
            pass

    pct = round((total_saved / max(1, total_raw)) * 100.0, 1) if total_raw > 0 else 0.0
    est_usd = round((total_saved / 1_000_000.0) * float(rate_per_1m_usd), 4)
    breakdown = [
        {
            "cmd": k,
            "calls": v["calls"],
            "raw_tokens": v["raw_tok"],
            "output_tokens": v["out_tok"],
            "saved_tokens": v["saved_tok"],
            "savings_pct": round((v["saved_tok"] / max(1, v["raw_tok"])) * 100.0, 1) if v["raw_tok"] > 0 else 0.0,
        }
        for k, v in sorted(by_cmd.items(), key=lambda kv: (-kv[1]["saved_tok"], kv[0]))
    ]
    top_repos = [{"repo": r, "saved_tokens": tok} for r, tok in sorted(repos.items(), key=lambda kv: (-kv[1], kv[0]))[:5]]
    window_label = f"{days}d" if (days is not None and days > 0) else "all-time"
    return {
        "window": window_label,
        "days": days,
        "events": events,
        "raw_tokens_est": total_raw,
        "output_tokens_est": total_out,
        "saved_tokens_est": total_saved,
        "savings_pct": pct,
        "est_usd_saved": est_usd,
        "rate_per_1m_usd": rate_per_1m_usd,
        "by_command": breakdown,
        "top_repos": top_repos,
        "savings_file": str(target),
    }


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _bar(fraction: float, width: int = 18) -> str:
    frac = max(0.0, min(1.0, fraction))
    filled = int(round(frac * width))
    return "█" * filled + "░" * (width - filled)


def format_statusline(summary: Dict[str, Any]) -> str:
    """Single-line status string for Claude Code statusLine or shell prompt."""
    saved = int(summary.get("saved_tokens_est", 0))
    if saved <= 0:
        return f"ae: 0 tok saved ({summary.get('window', '7d')})"
    usd = float(summary.get("est_usd_saved", 0.0))
    pct = float(summary.get("savings_pct", 0.0))
    win = summary.get("window", "7d")
    usd_str = f"${usd:.2f}" if usd >= 0.01 else f"${usd:.4f}"
    return f"ae: -{_fmt_tok(saved)} tok (-{pct:.0f}%, ~{usd_str} saved / {win})"


def _box_row(text: str, width: int = 60) -> str:
    clipped = text if len(text) <= width else (text[: max(1, width - 1)] + "…")
    return f"│{clipped:<{width}}│"


def format_savings_card(summary: Dict[str, Any]) -> str:
    """Render a crisp, shareable terminal receipt of AgentEfficiency savings."""
    win = summary["window"]
    saved = int(summary["saved_tokens_est"])
    raw = int(summary["raw_tokens_est"])
    out = int(summary["output_tokens_est"])
    pct = float(summary["savings_pct"])
    usd = float(summary["est_usd_saved"])
    events = int(summary["events"])

    lines: List[str] = [
        "┌────────────────────────────────────────────────────────────┐",
        _box_row(f"  AgentEfficiency Savings Receipt ({win})"),
        "├────────────────────────────────────────────────────────────┤",
    ]
    if events == 0:
        lines.extend([
            _box_row("  No savings recorded yet in this window."),
            _box_row("  Try: `ae run -- pytest` or `ae slice path.py:func`"),
            "└────────────────────────────────────────────────────────────┘",
        ])
        return "\n".join(lines)

    usd_str = f"${usd:.2f}" if usd >= 0.01 else f"${usd:.4f}"
    lines.append(_box_row(f"  Tokens saved : {_fmt_tok(saved):>8} tok (-{pct:4.1f}%)  [~{usd_str}]"))
    lines.append(_box_row(f"  Raw -> Sent  : {_fmt_tok(raw):>8} -> {_fmt_tok(out):<8} ({events} calls)"))
    lines.append("├────────────────────────────────────────────────────────────┤")
    max_saved = max((int(c["saved_tokens"]) for c in summary["by_command"]), default=1)
    for item in summary["by_command"][:6]:
        cmd_lbl = str(item["cmd"])[:10]
        bar = _bar(item["saved_tokens"] / max(1, max_saved), width=16)
        tok_s = _fmt_tok(int(item["saved_tokens"]))
        pct_s = f"-{item['savings_pct']:.0f}%"
        lines.append(_box_row(f"  {cmd_lbl:<10} {bar} {tok_s:>7} ({pct_s:>4}, {item['calls']}x)"))
    if summary.get("top_repos"):
        repos_str = ", ".join(f"{r['repo']} ({_fmt_tok(r['saved_tokens'])})" for r in summary["top_repos"][:3])
        lines.append("├────────────────────────────────────────────────────────────┤")
        lines.append(_box_row(f"  Top repos: {repos_str}"))
    lines.append("├────────────────────────────────────────────────────────────┤")
    lines.append(_box_row("  Note: gross I/O savings; check net cache hits: `ae audit`"))
    lines.append("└────────────────────────────────────────────────────────────┘")
    return "\n".join(lines)
