"""Unified LLM provider detection, pricing defaults, and multi-provider cache-usage normalization."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple

PROVIDER_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "anthropic": {
        "min_cache_tokens": 1024,
        "default_ttl_seconds": 300,
        "extended_ttl_seconds": 3600,
        "cache_read_discount": 0.90,
        "cache_write_premium": 0.25,
        "extended_cache_write_premium": 1.00,
        "max_breakpoints": 4,
    },
    "openai": {
        "min_cache_tokens": 1024,
        "default_ttl_seconds": 600,
        "extended_ttl_seconds": 86400,
        "cache_read_discount": 0.50,
        "cache_write_premium": 0.0,
        "extended_cache_write_premium": 0.0,
        "max_breakpoints": 1,
    },
    "gemini": {
        "min_cache_tokens": 1024,
        "default_ttl_seconds": 3600,
        "extended_ttl_seconds": 3600,
        "cache_read_discount": 0.75,
        "cache_write_premium": 0.0,
        "extended_cache_write_premium": 0.0,
        "max_breakpoints": 1,
    },
    "bedrock": {
        "min_cache_tokens": 1024,
        "default_ttl_seconds": 300,
        "extended_ttl_seconds": 3600,
        "cache_read_discount": 0.90,
        "cache_write_premium": 0.25,
        "extended_cache_write_premium": 0.25,
        "max_breakpoints": 4,
    },
    "litellm": {
        "min_cache_tokens": 1024,
        "default_ttl_seconds": 300,
        "extended_ttl_seconds": 3600,
        "cache_read_discount": 0.75,
        "cache_write_premium": 0.0,
        "extended_cache_write_premium": 0.0,
        "max_breakpoints": 4,
    },
}

ALIAS_TO_TIER: Dict[str, str] = {
    "fast": "low", "balanced": "medium", "reasoning": "high",
    "low": "low", "medium": "medium", "high": "high", "critical": "critical",
}

# Realistic 2026 baseline per-1M pricing (USD): (input, cached_input_at_90pct, output)
# Haiku 4.5 ($1/$5), Sonnet 4.5/4.6 ($3/$15), Opus 4.5/4.6 ($15/$75 or $5/$25 — using $15/$75 high ceiling for conservative savings math? No: $5/$25 or $15/$75)
# Note: Keeping low=$1.00/1M so medium cached ($0.30/1M) < low uncached ($1.00/1M) -> cache-affinity hysteresis actually activates!
DEFAULT_TIER_PRICES: Dict[str, Tuple[float, float, float]] = {
    "low": (1.0, 0.10, 5.0),
    "medium": (3.0, 0.30, 15.0),
    "high": (15.0, 1.50, 75.0),
    "critical": (15.0, 1.50, 75.0),
}

_OPENAI_MODEL_RE = re.compile(r"(?:^|[/:\s-])(?:gpt|openai|o1|o3|o4)(?:$|[-._/\s0-9])", re.IGNORECASE)
_OPENAI_O_SERIES_RE = re.compile(r"(?:^|[/:\s-])o[134](?:$|[-._/\s])", re.IGNORECASE)


def min_cache_tokens_for_model(provider: str, model: str = "") -> int:
    """Return provider/model-specific minimum cacheable prefix threshold in tokens."""
    prov = (provider or "anthropic").lower()
    m = (model or "").lower()
    if prov in ("anthropic", "bedrock"):
        # Claude Haiku 4.5 and Opus 4.5 / 4.6 require 4,096 minimum tokens
        if re.search(r"haiku[-_.\s]?4[._-]5|opus[-_.\s]?4[._-][56]", m):
            return 4096
        if "haiku" in m:
            return 2048
        return 1024
    if prov == "gemini":
        if "2.5-pro" in m or "2.5_pro" in m or "pro" in m:
            return 2048
        return 1024
    return int(PROVIDER_DEFAULTS.get(prov, PROVIDER_DEFAULTS["litellm"])["min_cache_tokens"])


def detect_provider(model: str = "", explicit_provider: Optional[str] = None, default_when_empty: str = "anthropic") -> str:
    if explicit_provider and explicit_provider in PROVIDER_DEFAULTS:
        return explicit_provider
    m = (model or "").lower().strip()
    if "bedrock" in m:
        return "bedrock"
    if "claude" in m or "anthropic" in m:
        return "anthropic"
    if "gemini" in m or "vertex" in m or "google" in m:
        return "gemini"
    if "gpt" in m or "openai" in m or _OPENAI_O_SERIES_RE.search(m):
        return "openai"
    return explicit_provider or ("litellm" if model else default_when_empty)


def usage_to_dict(usage_obj: Any) -> Dict[str, Any]:
    if usage_obj is None:
        return {}
    if isinstance(usage_obj, dict):
        return usage_obj
    for method in ("model_dump", "dict"):
        fn = getattr(usage_obj, method, None)
        if callable(fn):
            try:
                return dict(fn())
            except Exception:
                pass
    try:
        return dict(usage_obj)
    except Exception:
        pass
    try:
        return dict(vars(usage_obj))
    except Exception:
        return {}


def parse_provider_usage(usage: Dict[str, Any], provider: Optional[str] = None) -> Dict[str, Any]:
    """Normalize Anthropic, OpenAI (Chat + Responses API), Gemini (SDK + REST camelCase), Bedrock, and LiteLLM usage payloads."""
    if not isinstance(usage, dict):
        return {
            "provider": provider, "input_tokens": 0, "cache_read_tokens": 0,
            "cache_write_tokens": 0, "output_tokens": 0, "cache_verified": False, "cache_hit_rate_pct": 0.0,
        }
    ptd = usage_to_dict(usage.get("prompt_tokens_details"))
    itd = usage_to_dict(usage.get("input_tokens_details"))

    has_anth = usage.get("cache_read_input_tokens") is not None or usage.get("cache_creation_input_tokens") is not None
    has_br = usage.get("cacheReadInputTokens") is not None or usage.get("cacheWriteInputTokens") is not None
    has_gem_snake = usage.get("prompt_token_count") is not None or usage.get("cached_content_token_count") is not None
    has_gem_camel = usage.get("promptTokenCount") is not None or usage.get("cachedContentTokenCount") is not None
    has_oai = (
        ptd.get("cached_tokens") is not None
        or itd.get("cached_tokens") is not None
        or usage.get("cached_tokens") is not None
    )

    if has_anth:
        read_t = int(usage.get("cache_read_input_tokens") or 0)
        write_t = int(usage.get("cache_creation_input_tokens") or 0)
        if usage.get("input_tokens") is not None:
            total_in = int(usage["input_tokens"]) + read_t + write_t
        elif usage.get("prompt_tokens") is not None:
            total_in = max(int(usage["prompt_tokens"]), read_t + write_t)
        else:
            total_in = read_t + write_t
        out_t = int(usage.get("output_tokens") if usage.get("output_tokens") is not None else (usage.get("completion_tokens") or 0))
        verified = True
    elif has_br:
        uncached = int(usage.get("inputTokens") if usage.get("inputTokens") is not None else (usage.get("input_tokens") or 0))
        read_t = int(usage.get("cacheReadInputTokens") or 0)
        write_t = int(usage.get("cacheWriteInputTokens") or 0)
        total_in = uncached + read_t + write_t
        out_t = int(usage.get("outputTokens") if usage.get("outputTokens") is not None else (usage.get("output_tokens") or 0))
        verified = True
    elif has_gem_snake or has_gem_camel:
        total_in = int(usage.get("prompt_token_count") if usage.get("prompt_token_count") is not None else (usage.get("promptTokenCount") or 0))
        raw_cached = usage.get("cached_content_token_count") if usage.get("cached_content_token_count") is not None else usage.get("cachedContentTokenCount")
        read_t = int(raw_cached or 0)
        write_t = 0
        out_t = int(usage.get("candidates_token_count") if usage.get("candidates_token_count") is not None else (usage.get("candidatesTokenCount") or 0))
        verified = raw_cached is not None
    elif has_oai:
        total_in = int(usage.get("prompt_tokens") if usage.get("prompt_tokens") is not None else (usage.get("input_tokens") or 0))
        raw_cached = (
            ptd.get("cached_tokens")
            if ptd.get("cached_tokens") is not None
            else (itd.get("cached_tokens") if itd.get("cached_tokens") is not None else usage.get("cached_tokens"))
        )
        read_t = int(raw_cached or 0)
        write_t = 0
        out_t = int(usage.get("completion_tokens") if usage.get("completion_tokens") is not None else (usage.get("output_tokens") or 0))
        verified = True
    else:
        total_in = int(usage.get("prompt_tokens") if usage.get("prompt_tokens") is not None else (usage.get("input_tokens") or 0))
        read_t = write_t = 0
        out_t = int(usage.get("completion_tokens") if usage.get("completion_tokens") is not None else (usage.get("output_tokens") or 0))
        verified = False

    hit_rate = round((read_t / total_in) * 100.0, 2) if total_in > 0 else 0.0
    return {
        "provider": provider, "input_tokens": total_in, "cache_read_tokens": read_t,
        "cache_write_tokens": write_t, "output_tokens": out_t, "cache_verified": verified, "cache_hit_rate_pct": hit_rate,
    }
