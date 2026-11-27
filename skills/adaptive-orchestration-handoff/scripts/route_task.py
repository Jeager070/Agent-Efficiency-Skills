#!/usr/bin/env python3
"""AgentEfficiency — Dynamic multi-signal model-tier router with escalation, down-shift & cache-affinity hysteresis."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _ae_core import (  # noqa: E402
    ALIAS_TO_TIER,
    atomic_write_json,
    file_lock,
    is_within,
    redact_secrets,
    sources_fresh,
)

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "models.json"
TIER_ORDER = ["low", "medium", "high", "critical"]
TIER_RANK = {t: i for i, t in enumerate(TIER_ORDER)}


def load_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _tier_step(tier: str, delta: int) -> str:
    return TIER_ORDER[max(0, min(len(TIER_ORDER) - 1, TIER_RANK.get(tier, 1) + delta))]


def _max_tier(a: str, b: str) -> str:
    return a if TIER_RANK.get(a, 1) >= TIER_RANK.get(b, 1) else b


def _keyword_matches(text_lower: str, keyword: str) -> bool:
    kw = keyword.lower().strip()
    if not kw:
        return False
    if " " in kw or "/" in kw or "." in kw or len(kw) <= 5:
        return bool(re.search(rf"(?<![\w]){re.escape(kw)}(?![\w])", text_lower, flags=re.UNICODE))
    return bool(re.search(rf"(?<![\w]){re.escape(kw)}", text_lower, flags=re.UNICODE))


def _path_matches_sensitive(path_str: str, sens_kw: Sequence[str]) -> bool:
    norm = path_str.replace("\\", "/").lower()
    segments = [seg for seg in re.split(r"[/._-]+", norm) if seg]
    return any((kw.lower() in norm if "/" in kw else kw.lower() in segments) for kw in sens_kw)


def _estimate_turn_cost_usd(tier_cfg: Dict[str, Any], prefix_tokens: int, volatile_input_tokens: int, output_tokens: int, warm_cache: bool) -> float:
    prices = tier_cfg.get("cost_per_1m", {"input": 3.0, "cached_input": 0.3, "output": 15.0})
    p_in = float(prices.get("input", 3.0))
    p_cached = float(prices.get("cached_input", p_in * 0.1))
    p_out = float(prices.get("output", p_in * 5.0))
    return round((prefix_tokens * (p_cached if warm_cache else p_in) + volatile_input_tokens * p_in + output_tokens * p_out) / 1_000_000.0, 6)


def _read_repo_signals(repo: Path) -> Dict[str, Any]:
    signals: Dict[str, Any] = {}
    repo_r = repo.resolve()
    sd = repo_r / ".agent-state"
    if sd.is_symlink() or (sd.exists() and not is_within(sd, repo_r)):
        return signals

    sf = sd / "state.json"
    if sf.is_file() and not sf.is_symlink():
        try:
            st = json.loads(sf.read_text(encoding="utf-8"))
            tid = st.get("active_task")
            if tid and tid in st.get("tasks", {}):
                t = st["tasks"][tid]
                signals.update({
                    "active_task_id": tid, "current_tier": t.get("model_tier"),
                    "failures": int(t.get("failures_count", 0)),
                    "touched_paths": list(t.get("files_touched", t.get("files", []))),
                    "human_approval_required": bool(t.get("human_approval_required", False) or t.get("model_tier") == "critical"),
                })
        except Exception:
            pass

    cf = sd / "cache_registry.json"
    if cf.is_file() and not cf.is_symlink():
        try:
            reg = json.loads(cf.read_text(encoding="utf-8"))
            now_ts = time.time()
            best: Optional[Tuple[int, str, str, int]] = None
            for pname, pentry in reg.get("prefixes", {}).items():
                cur_pid = pentry.get("prefix_id")
                if pentry.get("source_files") and not sources_fresh(repo_r, pentry["source_files"]):
                    continue
                toks = int(pentry.get("combined_tokens_est", 0))
                for skey, s in pentry.get("sessions", {}).items():
                    exp = s.get("expires_at")
                    if exp and exp > now_ts and (not s.get("prefix_id") or s.get("prefix_id") == cur_pid):
                        tier = ALIAS_TO_TIER.get(str(s.get("tier") or "medium").lower(), "medium")
                        if best is None or toks > best[0]:
                            best = (toks, tier, f"{pname} ({skey})", int(exp - now_ts))
            if best:
                signals.update({"warm_prefix_tokens": best[0], "warm_cache_tier": best[1], "warm_cache_source": best[2], "warm_cache_ttl_remaining": best[3]})
        except Exception:
            pass
    return signals


def _record_route_in_state(repo: Path, decision: Dict[str, Any], task_label: str) -> None:
    sd = repo.resolve() / ".agent-state"
    sf = sd / "state.json"
    if sd.is_symlink() or sf.is_symlink() or not sf.is_file():
        return
    try:
        with file_lock(sd / ".state.lock"):
            st = json.loads(sf.read_text(encoding="utf-8"))
            tid = st.get("active_task")
            if not tid or tid not in st.get("tasks", {}):
                return
            t = st["tasks"][tid]
            prev = t.get("model_tier")
            t["model_tier"], t["model_alias"] = decision["tier"], decision["model_alias"]
            if decision.get("human_approval_required"):
                t["human_approval_required"] = True
            t.setdefault("routing_history", []).append({
                "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "from_tier": prev, "to_tier": decision["tier"],
                "action": decision["action"], "task": redact_secrets(task_label)[:160], "reasons": decision["reasons"][:5],
            })
            telem = st.setdefault("telemetry", {})
            for k, dv in (("calls", 0), ("input_tokens", 0), ("cached_input_tokens", 0), ("cache_write_tokens", 0), ("output_tokens", 0), ("estimated_cost_usd", 0.0), ("estimated_savings_vs_uncached_reasoning_usd", 0.0), ("model_switches", 0)):
                telem.setdefault(k, dv)
            telem.setdefault("by_tier", {})
            if prev and prev != decision["tier"]:
                telem["model_switches"] = int(telem.get("model_switches", 0)) + 1
            st["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            atomic_write_json(sf, st)
            try:
                import state_render as _sr  # type: ignore
                _sr.render_current_state(sd, st)
                _sr.render_task_queue(sd, st)
            except Exception:
                pass
    except Exception:
        pass


def _resolve_runtime_model(cfg: Dict[str, Any], tier: str, runtime: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    eff_rt = (runtime or os.getenv("AGENT_EFFICIENCY_RUNTIME") or "").strip().lower() or None
    if not eff_rt or eff_rt == "env":
        return eff_rt, None
    presets = cfg.get("runtime_presets", {})
    rt_map = presets.get(eff_rt)
    if isinstance(rt_map, dict):
        return eff_rt, rt_map.get(tier)
    return eff_rt, None


def choose(
    task: str,
    complexity: str = "auto",
    risk: str = "medium",
    cfg: Optional[Dict[str, Any]] = None,
    *,
    phase: Optional[str] = None,
    current_tier: Optional[str] = None,
    failures: int = 0,
    files_count: int = 0,
    dependents_count: int = 0,
    estimated_diff_lines: int = 0,
    context_tokens: int = 0,
    touched_paths: Sequence[str] = (),
    uncertainty: str = "low",
    budget_mode: str = "normal",
    warm_cache_tier: Optional[str] = None,
    warm_prefix_tokens: int = 0,
    expected_subsequent_turns: int = 1,
    runtime: Optional[str] = None,
) -> Dict[str, Any]:
    cfg = cfg or load_config()
    rules, esc, phase_bias = cfg.get("routing", {}), cfg.get("escalation", {}), cfg.get("phase_bias", {})
    t_low = task.lower()
    reasons: List[str] = []
    score = 0

    crit_hits = [k for k in rules.get("critical_keywords", []) if _keyword_matches(t_low, k)]
    risk_hits = [k for k in rules.get("high_risk_keywords", []) if _keyword_matches(t_low, k)]
    comp_hits = [k for k in rules.get("high_complexity_keywords", []) if _keyword_matches(t_low, k)]
    low_hits = [k for k in rules.get("low_complexity_keywords", []) if _keyword_matches(t_low, k)]

    if risk in ("high", "critical"):
        reasons.append(f"explicit risk='{risk}'")
    if crit_hits:
        score += 6
        reasons.append(f"critical keywords: {', '.join(crit_hits[:3])}")
    if risk_hits:
        score += 3 * len(risk_hits)
        reasons.append(f"high-risk keywords: {', '.join(risk_hits[:4])}")
    if comp_hits:
        score += 2 * len(comp_hits)
        reasons.append(f"complexity keywords: {', '.join(comp_hits[:4])}")
    if low_hits:
        score -= len(low_hits)
        reasons.append(f"routine keywords: {', '.join(low_hits[:4])}")

    sensitive_paths = [p for p in touched_paths if _path_matches_sensitive(p, rules.get("sensitive_path_keywords", []))]
    if sensitive_paths:
        score += 3
        reasons.append(f"sensitive paths: {', '.join(sensitive_paths[:3])}")
    if phase and phase in phase_bias:
        pb = int(phase_bias[phase])
        score += pb
        reasons.append(f"phase '{phase}' ({pb:+d})")

    for val, hi_t, md_t, hi_pts, md_pts, lbl in (
        (files_count, int(esc.get("files_high_threshold", 8)), int(esc.get("files_medium_threshold", 3)), 3, 1, "files"),
        (dependents_count, int(esc.get("dependents_high_threshold", 10)), int(esc.get("dependents_medium_threshold", 4)), 3, 1, "dependents"),
        (estimated_diff_lines, int(esc.get("diff_lines_high_threshold", 450)), int(esc.get("diff_lines_medium_threshold", 150)), 2, 1, "diff lines"),
    ):
        if val >= hi_t:
            score += hi_pts
            reasons.append(f"high scope ({val} {lbl})")
        elif val >= md_t:
            score += md_pts
            reasons.append(f"moderate scope ({val} {lbl})")

    if context_tokens >= 40000:
        score += 1
        reasons.append(f"heavy context (~{context_tokens:,} tok)")
    if uncertainty in ("medium", "high"):
        score += 2 if uncertainty == "high" else 1
        reasons.append(f"{uncertainty} uncertainty")

    high_threshold = 4 if budget_mode == "frugal" else (5 if budget_mode == "strict" else 3)
    if complexity != "auto":
        tier = complexity
        reasons.append(f"explicit complexity override: {complexity}")
    elif risk == "critical" or crit_hits:
        tier = "critical"
    elif risk == "high" or score >= high_threshold:
        tier = "high"
    elif (score < 0 or (score == 0 and risk == "low")) and not sensitive_paths and not risk_hits and not comp_hits:
        tier = "low"
    else:
        tier = "medium"

    if risk == "critical" or crit_hits:
        tier = "critical"
    elif (risk == "high" or sensitive_paths) and TIER_RANK[tier] < TIER_RANK["high"]:
        tier = "high"
        reasons.append("elevated to high by risk/sensitive-path floor")

    escalate_to_human = False
    if failures > 0:
        base = current_tier or tier
        if base == "low" and failures >= int(esc.get("upshift_after_failures", 1)):
            tier = _max_tier(tier, "high" if failures >= int(esc.get("high_tier_after_failures", 2)) else "medium")
            reasons.append(f"failure escalation ({failures} failure(s) from low -> {tier})")
        elif base == "medium" and failures >= int(esc.get("high_tier_after_failures", 2)):
            tier = _max_tier(tier, "high")
            reasons.append(f"2-attempt escalation ({failures} failures on medium -> high)")
        elif base in ("high", "critical") and failures >= int(esc.get("human_escalation_after_high_failures", 2)):
            tier = _max_tier(tier, base)
            escalate_to_human = True
            reasons.append(f"repeated failures on {base} ({failures}) — stop tweaking and request root-cause reset / human review")

    recommended_tier, cache_note, stayed_warm = tier, None, False
    vol_in = int(esc.get("assumed_volatile_input_tokens", 1500))
    est_out = int(esc.get("assumed_turn_output_tokens", 1200))
    turns = max(1, expected_subsequent_turns)
    norm_warm = ALIAS_TO_TIER.get((warm_cache_tier or "").lower()) if warm_cache_tier else None

    if norm_warm and norm_warm in cfg["tiers"] and warm_prefix_tokens >= 1024 and TIER_RANK[tier] < TIER_RANK[norm_warm] and not escalate_to_human:
        stay_cost = _estimate_turn_cost_usd(cfg["tiers"][norm_warm], warm_prefix_tokens, vol_in, est_out, True) * turns
        sw_cost = _estimate_turn_cost_usd(cfg["tiers"][tier], warm_prefix_tokens, vol_in, est_out, False) + (
            _estimate_turn_cost_usd(cfg["tiers"][tier], warm_prefix_tokens, vol_in, est_out, True) * (turns - 1) if turns > 1 else 0.0
        )
        if stay_cost < sw_cost:
            stayed_warm, recommended_tier = True, norm_warm
            cache_note = f"Kept warm '{norm_warm}' cache (~{warm_prefix_tokens:,} tok): stay ~${stay_cost:.5f} vs switch to '{tier}' ~${sw_cost:.5f} over {turns} turn(s)."
            reasons.append(f"cache-affinity kept warm tier '{norm_warm}'")
        else:
            cache_note = f"Downshift to '{tier}' is economical even with warm '{norm_warm}' cache (switch ~${sw_cost:.5f} <= stay ~${stay_cost:.5f})."

    if escalate_to_human:
        action = "require_human"
    elif stayed_warm:
        action = "stay_warm_cache"
    elif current_tier and current_tier in TIER_RANK:
        action = "upshift" if TIER_RANK[recommended_tier] > TIER_RANK[current_tier] else ("downshift" if TIER_RANK[recommended_tier] < TIER_RANK[current_tier] else "keep")
    else:
        action = "select"

    entry = cfg["tiers"][recommended_tier]
    ev = entry.get("env_var", f"AGENT_MODEL_{entry['alias'].upper()}")
    fev = entry.get("fallback_env_var", f"{ev}_FALLBACK")
    eff_rt, rt_model = _resolve_runtime_model(cfg, recommended_tier, runtime)
    resolved_model = os.getenv(ev) or rt_model or None
    est_cost = _estimate_turn_cost_usd(entry, warm_prefix_tokens, vol_in, est_out, warm_cache=(norm_warm == recommended_tier and warm_prefix_tokens >= 1024))
    hi_base = _estimate_turn_cost_usd(cfg["tiers"]["high"], warm_prefix_tokens, vol_in, est_out, False)
    return {
        "tier": recommended_tier, "raw_target_tier": tier, "model_alias": entry["alias"],
        "env_var": ev, "resolved_model": resolved_model,
        "runtime": eff_rt, "runtime_model": rt_model,
        "fallback_env_var": fev, "fallback_model": os.getenv(fev) or None,
        "action": action, "previous_tier": current_tier, "reason_score": score,
        "reasons": reasons or ["default balanced routing"],
        "human_approval_required": recommended_tier == "critical" or escalate_to_human,
        "independent_review_required": recommended_tier in ("high", "critical") and (risk in ("high", "critical") or bool(sensitive_paths)),
        "description": entry["description"], "cache_affinity_note": cache_note,
        "estimated_turn_cost_usd": est_cost,
        "vs_always_reasoning_savings_pct": round(max(0.0, (1.0 - est_cost / max(1e-9, hi_base)) * 100), 1),
    }


def route_plan(steps: Sequence[str], cfg: Dict[str, Any], risk: str = "medium", budget_mode: str = "normal", runtime: Optional[str] = None) -> Dict[str, Any]:
    routed, tot_r, tot_h, prev = [], 0.0, 0.0, None
    for idx, step in enumerate(steps, start=1):
        dec = choose(step, "auto", risk, cfg, current_tier=prev, budget_mode=budget_mode, runtime=runtime)
        prev = dec["tier"]
        tot_r += dec["estimated_turn_cost_usd"]
        tot_h += _estimate_turn_cost_usd(cfg["tiers"]["high"], 0, 1500, 1200, False)
        step_entry = {"step": idx, "task": step, "tier": dec["tier"], "model_alias": dec["model_alias"], "action": dec["action"], "reasons": dec["reasons"][:3]}
        if dec.get("resolved_model"):
            step_entry["resolved_model"] = dec["resolved_model"]
        routed.append(step_entry)
    return {
        "step_count": len(routed), "runtime": runtime or os.getenv("AGENT_EFFICIENCY_RUNTIME") or None,
        "tier_distribution": {t: sum(1 for s in routed if s["tier"] == t) for t in TIER_ORDER if any(s["tier"] == t for s in routed)},
        "estimated_routed_cost_usd": round(tot_r, 6), "estimated_always_reasoning_cost_usd": round(tot_h, 6),
        "estimated_cost_savings_pct": round(max(0.0, (1.0 - tot_r / max(1e-9, tot_h)) * 100), 1), "steps": routed,
    }


def check_models(cfg: Dict[str, Any], runtime: Optional[str] = None) -> Dict[str, Any]:
    aliases: Dict[str, Dict[str, Any]] = {}
    eff_rt = (runtime or os.getenv("AGENT_EFFICIENCY_RUNTIME") or "").strip().lower() or None
    for tier_name, entry in cfg["tiers"].items():
        al = entry["alias"]
        if al in aliases:
            continue
        ev = entry.get("env_var", f"AGENT_MODEL_{al.upper()}")
        fev = entry.get("fallback_env_var", f"{ev}_FALLBACK")
        _, rt_m = _resolve_runtime_model(cfg, tier_name, eff_rt)
        eff_m = os.getenv(ev) or rt_m or None
        aliases[al] = {"env_var": ev, "configured": bool(eff_m), "model": eff_m, "runtime_model": rt_m, "fallback_env_var": fev, "fallback_configured": bool(os.getenv(fev)), "fallback_model": os.getenv(fev) or None}
    return {"runtime": eff_rt, "available_runtimes": sorted(cfg.get("runtime_presets", {}).keys()), "all_primary_configured": all(v["configured"] for v in aliases.values()), "aliases": aliases}


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] not in {"route", "escalate", "downshift", "plan", "check-models", "-h", "--help"}:
        raw = ["route"] + raw

    ap = argparse.ArgumentParser(description="AgentEfficiency adaptive model-tier router.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("route", help="Recommend or switch model tier")
    p.add_argument("repo_pos", nargs="?", type=Path, default=None, help="Optional positional repository path (alternative to --repo)")
    p.add_argument("--task", required=True)
    p.add_argument("--complexity", choices=["auto", "low", "medium", "high", "critical"], default="auto")
    p.add_argument("--risk", choices=["low", "medium", "high", "critical"], default="medium")
    p.add_argument("--phase", default=None)
    p.add_argument("--current-tier", choices=TIER_ORDER, default=None)
    p.add_argument("--failures", type=int, default=None)
    p.add_argument("--files-count", type=int, default=0)
    p.add_argument("--dependents-count", type=int, default=0)
    p.add_argument("--diff-lines", type=int, default=0)
    p.add_argument("--context-tokens", type=int, default=0)
    p.add_argument("--touched-paths", default="")
    p.add_argument("--uncertainty", choices=["low", "medium", "high"], default="low")
    p.add_argument("--budget-mode", choices=["normal", "frugal", "strict"], default="normal")
    p.add_argument("--warm-cache-tier", choices=TIER_ORDER, default=None)
    p.add_argument("--warm-prefix-tokens", type=int, default=None)
    p.add_argument("--expected-turns", type=int, default=1)
    p.add_argument("--repo", type=Path, default=None)
    p.add_argument("--runtime", choices=["env", "antigravity", "claude", "codex", "gemini"], default=None, help="Map tiers to IDE subagent model names")
    p.add_argument("--record", action="store_true")
    p.add_argument("--config", type=Path, default=CONFIG_PATH)

    p = sub.add_parser("escalate", help="Escalate active task tier by +1 (respects 2-Attempt Rule before critical)")
    p.add_argument("repo", type=Path)
    p.add_argument("--reason", required=True)
    p.add_argument("--force-critical", action="store_true", help="Escalate high -> critical immediately regardless of failure count")
    p.add_argument("--runtime", choices=["env", "antigravity", "claude", "codex", "gemini"], default=None)
    p.add_argument("--config", type=Path, default=CONFIG_PATH)

    p = sub.add_parser("downshift", help="Check safe & cache-economical down-shift")
    p.add_argument("repo", type=Path)
    p.add_argument("--task", required=True)
    p.add_argument("--phase", default="format")
    p.add_argument("--expected-turns", type=int, default=1)
    p.add_argument("--isolated-subtask", action="store_true", help="Route isolated low-risk subagent without altering parent task's governance gate")
    p.add_argument("--override-critical", action="store_true", help="Explicitly allow down-shifting a critical/human-gated task")
    p.add_argument("--runtime", choices=["env", "antigravity", "claude", "codex", "gemini"], default=None)
    p.add_argument("--record", action="store_true")
    p.add_argument("--config", type=Path, default=CONFIG_PATH)

    p = sub.add_parser("plan", help="Route pipe-separated plan steps")
    p.add_argument("--steps", required=True)
    p.add_argument("--risk", choices=["low", "medium", "high", "critical"], default="medium")
    p.add_argument("--budget-mode", choices=["normal", "frugal", "strict"], default="normal")
    p.add_argument("--runtime", choices=["env", "antigravity", "claude", "codex", "gemini"], default=None)
    p.add_argument("--config", type=Path, default=CONFIG_PATH)

    p_cm = sub.add_parser("check-models", help="Check AGENT_MODEL_* env vars or IDE runtime presets")
    p_cm.add_argument("--runtime", choices=["env", "antigravity", "claude", "codex", "gemini"], default=None)
    p_cm.add_argument("--config", type=Path, default=CONFIG_PATH)

    args = ap.parse_args(raw)
    cfg = load_config(args.config)

    if args.cmd == "check-models":
        print(json.dumps(check_models(cfg, runtime=args.runtime), indent=2))
    elif args.cmd == "plan":
        print(json.dumps(route_plan([s.strip() for s in args.steps.split("|") if s.strip()], cfg, risk=args.risk, budget_mode=args.budget_mode, runtime=args.runtime), indent=2))
    elif args.cmd == "escalate":
        sig = _read_repo_signals(args.repo)
        cur = sig.get("current_tier") or "medium"
        fails = int(sig.get("failures", 0))
        min_hi_fails = int(cfg.get("escalation", {}).get("human_escalation_after_high_failures", 2))
        if cur == "high" and not args.force_critical and fails < min_hi_fails:
            nxt = "high"
            action = "require_human"
            needs_human = True
            reasons = [f"manual/runtime escalation on high (failures={fails} < {min_hi_fails}): {args.reason} — keeping tier 'high' with human review gate (pass --force-critical for critical tier)"]
        else:
            nxt = _tier_step(cur, 1)
            action = "require_human" if cur in ("high", "critical") else "upshift"
            needs_human = nxt == "critical" or cur in ("high", "critical")
            reasons = [f"manual/runtime escalation: {args.reason}"]
        e = cfg["tiers"][nxt]
        eff_rt, rt_m = _resolve_runtime_model(cfg, nxt, args.runtime)
        dec = {
            "tier": nxt, "raw_target_tier": nxt, "model_alias": e["alias"],
            "env_var": e.get("env_var"), "resolved_model": os.getenv(e.get("env_var", "")) or rt_m or None,
            "runtime": eff_rt, "runtime_model": rt_m,
            "action": action, "previous_tier": cur, "reasons": reasons,
            "human_approval_required": needs_human, "description": e["description"],
        }
        _record_route_in_state(args.repo, dec, f"escalate: {args.reason}")
        print(json.dumps(dec, indent=2))
    elif args.cmd == "downshift":
        sig = _read_repo_signals(args.repo)
        cur = sig.get("current_tier") or "high"
        # Governance invariant: never silently clear a critical / human-approval gate on the active task!
        if (cur == "critical" or sig.get("human_approval_required")) and not args.isolated_subtask and not args.override_critical:
            e = cfg["tiers"]["critical" if cur == "critical" else cur]
            eff_rt, rt_m = _resolve_runtime_model(cfg, cur, args.runtime)
            dec = {
                "tier": cur, "raw_target_tier": cur, "model_alias": e["alias"],
                "env_var": e.get("env_var"), "resolved_model": os.getenv(e.get("env_var", "")) or rt_m or None,
                "runtime": eff_rt, "runtime_model": rt_m,
                "action": "blocked_by_governance", "previous_tier": cur,
                "reasons": ["Cannot downshift a critical/human-gated task in place; pass --isolated-subtask for a separate low-risk subagent or --override-critical after human approval."],
                "human_approval_required": True, "independent_review_required": True, "description": e["description"],
            }
            print(json.dumps(dec, indent=2))
            return 0
        dec = choose(
            args.task, "auto", "low", cfg, phase=args.phase, current_tier=cur,
            failures=0 if args.isolated_subtask else int(sig.get("failures", 0)),
            touched_paths=() if args.isolated_subtask else sig.get("touched_paths", []),
            warm_cache_tier=sig.get("warm_cache_tier"), warm_prefix_tokens=int(sig.get("warm_prefix_tokens", 0)),
            expected_subsequent_turns=args.expected_turns, runtime=args.runtime,
        )
        if args.record and not args.isolated_subtask:
            _record_route_in_state(args.repo, dec, args.task)
        print(json.dumps(dec, indent=2))
    else:
        repo = args.repo or args.repo_pos
        sig = _read_repo_signals(repo) if repo else {}
        touched = [x.strip() for x in args.touched_paths.split(",") if x.strip()] or sig.get("touched_paths", [])
        dec = choose(
            args.task, args.complexity, args.risk, cfg, phase=args.phase,
            current_tier=args.current_tier or sig.get("current_tier"),
            failures=args.failures if args.failures is not None else int(sig.get("failures", 0)),
            files_count=args.files_count or len(touched), dependents_count=args.dependents_count,
            estimated_diff_lines=args.diff_lines, context_tokens=args.context_tokens,
            touched_paths=touched, uncertainty=args.uncertainty, budget_mode=args.budget_mode,
            warm_cache_tier=args.warm_cache_tier or sig.get("warm_cache_tier"),
            warm_prefix_tokens=args.warm_prefix_tokens if args.warm_prefix_tokens is not None else int(sig.get("warm_prefix_tokens", 0)),
            expected_subsequent_turns=args.expected_turns, runtime=args.runtime,
        )
        if repo and args.record:
            _record_route_in_state(repo, dec, args.task)
        print(json.dumps(dec, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
