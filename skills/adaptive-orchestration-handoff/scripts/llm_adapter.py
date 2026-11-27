"""AgentEfficiency — Provider-aware LLM adapter with caching, fallback, escalation & telemetry.

Works offline for `prepare_request()` and `parse_provider_usage()` (stdlib only).
Actual completion calls require optional `litellm` (`pip install litellm`).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _ae_core import (  # noqa: E402, F401
    ALIAS_TO_TIER,
    DEFAULT_TIER_PRICES,
    PROVIDER_DEFAULTS,
    atomic_write_json,
    canonicalize_text as _canonicalize,
    compute_prefix_id,
    detect_provider as _shared_detect_provider,
    file_lock,
    frame_untrusted_data as _frame_data,
    min_cache_tokens_for_model,
    parse_provider_usage,
    redact_secrets as _redact,
    usage_to_dict as _usage_to_dict,
)

ENV_BY_ALIAS: Dict[str, str] = {
    "fast": "AGENT_MODEL_FAST",
    "balanced": "AGENT_MODEL_BALANCED",
    "reasoning": "AGENT_MODEL_REASONING",
}
FALLBACK_ENV_BY_ALIAS: Dict[str, str] = {
    "fast": "AGENT_MODEL_FAST_FALLBACK",
    "balanced": "AGENT_MODEL_BALANCED_FALLBACK",
    "reasoning": "AGENT_MODEL_REASONING_FALLBACK",
}
ALIAS_ESCALATION_CHAIN: List[str] = ["fast", "balanced", "reasoning"]

_CACHE_BUSTER_RE = re.compile(
    r"(?:\b20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
    r"|\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
    r"|(?i:\b(?:turn|iteration|attempt|retry)\s*(?:#|:)?\s*\d+\b(?!\s+times\b)))"
)


def detect_provider(model: str) -> str:
    return _shared_detect_provider(model, None, default_when_empty="litellm")


def lint_stable_prefix(stable_prefix: str, provider: str = "anthropic", model: str = "") -> List[str]:
    warnings: List[str] = []
    if not stable_prefix:
        return warnings
    for idx, line in enumerate(stable_prefix.splitlines(), start=1):
        m = _CACHE_BUSTER_RE.search(line)
        if m:
            warnings.append(f"Line {idx}: volatile token '{m.group(0)[:40]}' may bust provider prompt cache.")
    est_tokens = max(1, (len(stable_prefix) + 3) // 4)
    min_tok = min_cache_tokens_for_model(provider, model)
    if est_tokens < min_tok:
        warnings.append(f"Stable prefix is ~{est_tokens} tokens (<{min_tok}); provider caching may not activate yet.")
    return warnings


def prepare_request(
    model: str,
    stable_prefix: str,
    dynamic_context: str,
    user_task: str,
    *,
    project_prefix: str = "",
    cache_ttl: str = "5m",
    strict_cache_lint: bool = False,
) -> Dict[str, Any]:
    raw_l0 = _canonicalize(stable_prefix)
    raw_l1 = _canonicalize(project_prefix)
    provider = detect_provider(model)
    warnings = lint_stable_prefix("\n".join(p for p in (raw_l0, raw_l1) if p), provider=provider, model=model)
    if strict_cache_lint and any("volatile token" in w for w in warnings):
        raise ValueError(f"Cache-buster detected in stable prefix: {warnings}")

    l0 = _canonicalize(_redact(raw_l0))
    l1 = _canonicalize(_redact(raw_l1))
    prefix_id, _ = compute_prefix_id(l0, l1)
    extra_kwargs: Dict[str, Any] = {}
    messages: List[Dict[str, Any]] = []
    l1_framed = _frame_data("L1_PROJECT", l1) if l1 else ""

    if provider in ("anthropic", "bedrock"):
        cc: Dict[str, Any] = {"type": "ephemeral"}
        if cache_ttl == "1h" and provider == "anthropic":
            cc["ttl"] = "1h"
        blocks: List[Dict[str, Any]] = []
        if l0:
            blocks.append({"type": "text", "text": l0, "cache_control": dict(cc)})
        if l1_framed:
            blocks.append({"type": "text", "text": l1_framed, "cache_control": dict(cc)})
        if blocks:
            messages.append({"role": "system", "content": blocks})
    else:
        prefix_text = "\n\n".join(p for p in (l0, l1_framed) if p)
        if prefix_text:
            messages.append({"role": "system", "content": prefix_text})
        if provider == "openai":
            extra_kwargs["prompt_cache_key"] = prefix_id

    dyn_clean = _redact(dynamic_context.strip())
    dyn_framed = _frame_data("L2_VOLATILE", dyn_clean).strip() if dyn_clean else ""
    combined_user = "\n\n".join(p for p in (dyn_framed, _redact(user_task.strip())) if p)
    messages.append({"role": "user", "content": combined_user})

    return {
        "model": model, "provider": provider, "prefix_id": prefix_id,
        "messages": messages, "extra_kwargs": extra_kwargs, "lint_warnings": warnings,
    }


def _persist_cache_telemetry(
    repo: Path,
    prefix_name: str,
    prefix_id: str,
    provider: str,
    model: str,
    alias: str,
    parsed: Dict[str, Any],
    ttl_seconds: Optional[int] = None,
    cache_ttl: str = "5m",
) -> None:
    sd = repo.resolve() / ".agent-state"
    reg_path = sd / "cache_registry.json"
    if sd.is_symlink() or reg_path.is_symlink():
        return

    pinfo = PROVIDER_DEFAULTS.get(provider, PROVIDER_DEFAULTS["litellm"])
    ttl = int(ttl_seconds or pinfo["default_ttl_seconds"])
    tier = ALIAS_TO_TIER.get(alias, "medium")
    unit_price, _p_cached_default, out_price = DEFAULT_TIER_PRICES[tier]
    read_disc = float(pinfo["cache_read_discount"])
    write_prem = float(pinfo["extended_cache_write_premium"] if cache_ttl == "1h" else pinfo["cache_write_premium"])
    net_savings = (
        parsed["cache_read_tokens"] * unit_price * read_disc
        - parsed["cache_write_tokens"] * unit_price * write_prem
    ) / 1_000_000.0

    with file_lock(sd / ".cache.lock"):
        try:
            reg = json.loads(reg_path.read_text(encoding="utf-8")) if reg_path.is_file() else {"schema_version": 1, "prefixes": {}}
        except Exception:
            reg = {"schema_version": 1, "prefixes": {}}

        tot = reg.setdefault("totals", {})
        for k, dv in (("calls", 0), ("verified_cache_hits", 0), ("cache_misses", 0), ("input_tokens", 0), ("cache_read_tokens", 0), ("cache_write_tokens", 0), ("output_tokens", 0), ("estimated_savings_usd", 0.0)):
            tot.setdefault(k, dv)
        is_hit = bool(parsed["cache_verified"] and parsed["cache_read_tokens"] > 0)
        tot["calls"] += 1
        tot["verified_cache_hits" if is_hit else "cache_misses"] += 1
        tot["input_tokens"] += parsed["input_tokens"]
        tot["cache_read_tokens"] += parsed["cache_read_tokens"]
        tot["cache_write_tokens"] += parsed["cache_write_tokens"]
        tot["output_tokens"] += parsed["output_tokens"]
        tot["estimated_savings_usd"] = round(float(tot["estimated_savings_usd"]) + net_savings, 6)

        now_ts = time.time()
        entry = reg.setdefault("prefixes", {}).setdefault(
            prefix_name,
            {"name": prefix_name, "prefix_id": prefix_id, "combined_tokens_est": parsed["cache_read_tokens"] or parsed["input_tokens"], "source_files": {}, "version": 1, "sessions": {}},
        )
        entry["prefix_id"] = prefix_id
        skey = f"{provider}:{model}"
        sess = entry.setdefault("sessions", {}).setdefault(
            skey, {"provider": provider, "model": model, "prefix_id": prefix_id, "hits": 0, "misses": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "input_tokens": 0, "output_tokens": 0, "estimated_savings_usd": 0.0}
        )
        sess.update({"prefix_id": prefix_id, "tier": tier, "ttl_seconds": ttl, "last_used_at": now_ts, "expires_at": now_ts + ttl})
        sess["hits" if is_hit else "misses"] += 1
        sess["cache_read_tokens"] += parsed["cache_read_tokens"]
        sess["cache_write_tokens"] += parsed["cache_write_tokens"]
        sess["input_tokens"] = int(sess.get("input_tokens", 0)) + parsed["input_tokens"]
        sess["output_tokens"] = int(sess.get("output_tokens", 0)) + parsed["output_tokens"]
        sess["estimated_savings_usd"] = round(float(sess.get("estimated_savings_usd", 0.0)) + net_savings, 6)
        reg["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        atomic_write_json(reg_path, reg, sort_keys=True)

    # Also sync telemetry into `.agent-state/state.json` when present (parity with prompt_cache.py)
    sf = sd / "state.json"
    if sf.is_file() and not sf.is_symlink():
        try:
            with file_lock(sd / ".state.lock"):
                st = json.loads(sf.read_text(encoding="utf-8"))
                telem = st.setdefault("telemetry", {})
                for k, dv in (("calls", 0), ("input_tokens", 0), ("cached_input_tokens", 0), ("cache_write_tokens", 0), ("output_tokens", 0), ("estimated_cost_usd", 0.0), ("estimated_savings_vs_uncached_reasoning_usd", 0.0), ("model_switches", 0)):
                    telem.setdefault(k, dv)
                by_tier = telem.setdefault("by_tier", {})
                eff_cached_price = unit_price * (1.0 - read_disc)
                actual = (max(0, parsed["input_tokens"] - parsed["cache_read_tokens"]) * unit_price + parsed["cache_read_tokens"] * eff_cached_price + parsed["cache_write_tokens"] * (unit_price * write_prem) + parsed["output_tokens"] * out_price) / 1_000_000.0
                r_in, _rc, r_out = DEFAULT_TIER_PRICES["high"]
                vs_base = max(0.0, (parsed["input_tokens"] * r_in + parsed["output_tokens"] * r_out) / 1_000_000.0 - actual)
                telem["calls"] += 1
                telem["input_tokens"] += parsed["input_tokens"]
                telem["cached_input_tokens"] += parsed["cache_read_tokens"]
                telem["cache_write_tokens"] += parsed["cache_write_tokens"]
                telem["output_tokens"] += parsed["output_tokens"]
                telem["estimated_cost_usd"] = round(float(telem["estimated_cost_usd"]) + actual, 6)
                telem["estimated_savings_vs_uncached_reasoning_usd"] = round(float(telem["estimated_savings_vs_uncached_reasoning_usd"]) + vs_base, 6)
                tb = by_tier.setdefault(tier, {"calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0})
                tb["calls"] += 1
                tb["input_tokens"] += parsed["input_tokens"]
                tb["cached_tokens"] += parsed["cache_read_tokens"]
                tb["output_tokens"] += parsed["output_tokens"]
                st["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                atomic_write_json(sf, st)
        except Exception:
            pass


class LLMAdapter:
    """Provider-aware LiteLLM adapter with cache breakpoints, fallback models & escalation."""

    def __init__(self, litellm_module: Optional[Any] = None) -> None:
        if litellm_module is not None:
            self.litellm = litellm_module
        else:
            try:
                import litellm  # type: ignore[import-not-found]
            except ImportError as e:
                raise RuntimeError("Install optional dependency: pip install litellm") from e
            self.litellm = litellm

    def resolve_models(self, alias: str) -> Tuple[str, Optional[str]]:
        ev = ENV_BY_ALIAS.get(alias, "")
        model = os.getenv(ev, "") if ev else ""
        if not model:
            raise RuntimeError(f"Configure environment variable {ev or alias} for alias '{alias}'.")
        return model, (os.getenv(FALLBACK_ENV_BY_ALIAS.get(alias, ""), "") or None)

    def complete(
        self,
        alias: str,
        stable_prefix: str,
        dynamic_context: str,
        user_task: str,
        *,
        project_prefix: str = "",
        cache_ttl: str = "5m",
        strict_cache_lint: bool = False,
        repo: Optional[Path] = None,
        prefix_name: str = "default",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        primary, fallback = self.resolve_models(alias)
        candidates = [primary] + ([fallback] if fallback and fallback != primary else [])
        last_err: Optional[Exception] = None

        for idx, model in enumerate(candidates):
            req = prepare_request(model, stable_prefix, dynamic_context, user_task, project_prefix=project_prefix, cache_ttl=cache_ttl, strict_cache_lint=strict_cache_lint)
            try:
                resp = self.litellm.completion(model=model, messages=req["messages"], **{**req["extra_kwargs"], **kwargs})
            except Exception as err:
                last_err = err
                if idx + 1 < len(candidates):
                    continue
                raise

            usage_raw = _usage_to_dict(getattr(resp, "usage", None))
            parsed = parse_provider_usage(usage_raw, provider=req["provider"])
            if repo is not None:
                ttl_sec = 3600 if cache_ttl == "1h" else PROVIDER_DEFAULTS.get(req["provider"], PROVIDER_DEFAULTS["litellm"])["default_ttl_seconds"]
                _persist_cache_telemetry(Path(repo), prefix_name, req["prefix_id"], req["provider"], model, alias, parsed, ttl_seconds=ttl_sec, cache_ttl=cache_ttl)

            cache_status = (
                f"verified_cache_hit ({parsed['cache_hit_rate_pct']}% read)" if parsed["cache_verified"] and parsed["cache_read_tokens"] > 0
                else (f"verified_cache_write ({parsed['cache_write_tokens']} tok)" if parsed["cache_verified"] and parsed["cache_write_tokens"] > 0
                      else ("verified_cache_miss" if parsed["cache_verified"] else "unverified (provider did not return cache token metadata)"))
            )
            return {
                "model": model, "alias": alias, "used_fallback": idx > 0, "provider": req["provider"],
                "prefix_id": req["prefix_id"], "content": resp.choices[0].message.content,
                "usage": usage_raw, "normalized_usage": parsed, "cache_status": cache_status, "lint_warnings": req["lint_warnings"],
            }
        assert last_err is not None
        raise last_err

    def complete_with_escalation(
        self, start_alias: str, stable_prefix: str, dynamic_context: str, user_task: str, validator: Any, *, max_escalations: int = 2, **kwargs: Any
    ) -> Dict[str, Any]:
        max_esc = max(0, int(max_escalations))
        idx = ALIAS_ESCALATION_CHAIN.index(start_alias) if start_alias in ALIAS_ESCALATION_CHAIN else 1
        attempts: List[Dict[str, Any]] = []
        for step in range(max_esc + 1):
            cur = ALIAS_ESCALATION_CHAIN[min(len(ALIAS_ESCALATION_CHAIN) - 1, idx + step)]
            res = self.complete(cur, stable_prefix, dynamic_context, user_task, **kwargs)
            ok = bool(validator(res["content"]))
            attempts.append({"alias": cur, "model": res["model"], "passed": ok})
            if ok or cur == ALIAS_ESCALATION_CHAIN[-1] or step == max_esc:
                res["escalation_attempts"] = attempts
                res["validation_passed"] = ok
                return res
        raise RuntimeError("Escalation loop terminated unexpectedly.")
