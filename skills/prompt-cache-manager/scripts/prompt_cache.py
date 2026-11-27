#!/usr/bin/env python3
"""AgentEfficiency — Persistent prompt-cache registry, warm-TTL tracker, telemetry sync & CLI.

Delegates linting, diffing, layer assembly, and provider payload building to `cache_payload.py`
and shared locking/usage/redaction primitives to `_ae_core`.
"""
from __future__ import annotations

import argparse
import json
import re
import stat
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from _ae_core import (  # noqa: E402, F401
    ALIAS_TO_TIER,
    DEFAULT_TIER_PRICES,
    PROVIDER_DEFAULTS,
    atomic_write_json,
    canonicalize_text,
    compute_prefix_id,
    detect_provider,
    estimate_tokens,
    file_lock,
    is_within,
    parse_provider_usage as parse_usage,
    redact_secrets,
    sha256_text,
)
from cache_payload import (  # noqa: E402, F401
    MAX_SOURCE_FILE_BYTES,
    assemble_layers,
    build_provider_payload,
    diff_prefixes,
    lint_prefix,
    read_safe_source,
)

REGISTRY_SCHEMA_VERSION = 1
VALID_PREFIX_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _normalize_tier(val: str) -> str:
    return ALIAS_TO_TIER.get((val or "").lower(), "medium")


def _validate_prefix_name(name: str) -> str:
    if not VALID_PREFIX_NAME_RE.fullmatch(name) or ".." in name:
        raise SystemExit(f"Invalid prefix name {name!r}: use letters, digits, '_', '-', '.' (no '..').")
    return name


def _safe_state_dir(repo: Path) -> Path:
    repo_r = repo.resolve()
    sd = repo_r / ".agent-state"
    if sd.is_symlink() or (sd.exists() and not is_within(sd, repo_r)):
        raise SystemExit("Refusing to use symlinked or out-of-repo .agent-state directory.")
    return sd


def _registry_path(repo: Path) -> Path:
    rp = _safe_state_dir(repo) / "cache_registry.json"
    if rp.is_symlink():
        raise SystemExit("Refusing to follow symlinked cache_registry.json.")
    return rp


def _snapshot_path(repo: Path, name: str) -> Path:
    safe_name = _validate_prefix_name(name)
    snaps_dir = _safe_state_dir(repo) / "cache" / "snapshots"
    sp = (snaps_dir / f"{safe_name}.json").resolve()
    if not is_within(sp, snaps_dir) or sp.is_symlink():
        raise SystemExit(f"Unsafe snapshot path for prefix {name!r}.")
    return sp


def _empty_totals() -> Dict[str, Any]:
    return {"calls": 0, "verified_cache_hits": 0, "cache_misses": 0, "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "estimated_savings_usd": 0.0}


def load_registry(repo: Path) -> Dict[str, Any]:
    path = _registry_path(repo)
    if not path.is_file():
        return {"schema_version": REGISTRY_SCHEMA_VERSION, "prefixes": {}, "totals": _empty_totals()}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"schema_version": REGISTRY_SCHEMA_VERSION, "prefixes": {}, "totals": _empty_totals()}
        data.setdefault("prefixes", {})
        tot = data.setdefault("totals", {})
        for k, v in _empty_totals().items():
            tot.setdefault(k, v)
        return data
    except Exception:
        return {"schema_version": REGISTRY_SCHEMA_VERSION, "prefixes": {}, "totals": _empty_totals()}


def register_prefix(
    repo: Path,
    name: str,
    l0_static: str,
    l1_project: str = "",
    source_hashes: Optional[Dict[str, str]] = None,
    provider: Optional[str] = None,
    model: str = "",
    ttl_seconds: Optional[int] = None,
    external_cache_id: Optional[str] = None,
    strict: bool = False,
) -> Dict[str, Any]:
    repo = repo.resolve()
    _validate_prefix_name(name)
    raw_l0, raw_l1 = canonicalize_text(l0_static), canonicalize_text(l1_project)
    lint = lint_prefix(raw_l0, raw_l1, provider=provider, model=model)
    if strict and not lint["ok"]:
        raise SystemExit(f"Prefix failed strict cache-buster lint: {json.dumps(lint['issues'], indent=2)}")

    l0, l1 = canonicalize_text(redact_secrets(raw_l0)), canonicalize_text(redact_secrets(raw_l1))
    prefix_id, combined_sha = compute_prefix_id(l0, l1)
    now_ts = time.time()
    sd = _safe_state_dir(repo)
    snap_path = _snapshot_path(repo, name)
    invalidation: Optional[Dict[str, Any]] = None

    with file_lock(sd / ".cache.lock"):
        reg = load_registry(repo)
        prev = reg["prefixes"].get(name)
        changed = bool(prev and prev.get("prefix_id") != prefix_id)
        if prev and snap_path.is_file():
            try:
                old_snap = json.loads(snap_path.read_text(encoding="utf-8"))
                invalidation = diff_prefixes(old_snap.get("l0_static", ""), old_snap.get("l1_project", ""), l0, l1)
            except Exception:
                invalidation = None

        prov = detect_provider(model, provider)
        ttl = int(ttl_seconds or PROVIDER_DEFAULTS.get(prov, PROVIDER_DEFAULTS["litellm"])["default_ttl_seconds"])
        sessions = {k: dict(v) for k, v in prev.get("sessions", {}).items()} if prev else {}
        if changed:
            for s in sessions.values():
                s["expires_at"] = None

        if model or external_cache_id:
            skey = f"{prov}:{model or 'default'}"
            ex = sessions.get(skey, {})
            if ex and not changed and ex.get("prefix_id") == prefix_id:
                ex["ttl_seconds"] = ttl
                if external_cache_id:
                    ex["external_cache_id"] = external_cache_id
                sessions[skey] = ex
            else:
                sessions[skey] = {
                    "provider": prov, "model": model or "default", "prefix_id": prefix_id,
                    "tier": ex.get("tier", "medium"), "ttl_seconds": ttl,
                    "external_cache_id": external_cache_id or (ex.get("external_cache_id") if not changed else None),
                    "registered_at": now_ts, "last_used_at": None, "expires_at": None,
                    "hits": ex.get("hits", 0), "misses": ex.get("misses", 0),
                    "cache_read_tokens": ex.get("cache_read_tokens", 0), "cache_write_tokens": ex.get("cache_write_tokens", 0),
                    "input_tokens": ex.get("input_tokens", 0), "output_tokens": ex.get("output_tokens", 0),
                    "estimated_savings_usd": ex.get("estimated_savings_usd", 0.0),
                }

        entry = {
            "name": name, "prefix_id": prefix_id, "l0_sha": sha256_text(l0)[:16], "l1_sha": sha256_text(l1)[:16],
            "combined_sha": combined_sha[:24], "l0_tokens_est": estimate_tokens(l0), "l1_tokens_est": estimate_tokens(l1),
            "combined_tokens_est": estimate_tokens(l0) + estimate_tokens(l1), "source_files": source_hashes or {},
            "lint_ok": lint["ok"], "cacheable": lint["cacheable"],
            "version": (prev.get("version", 0) + 1) if changed else (prev.get("version", 1) if prev else 1),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "updated_epoch": now_ts, "sessions": sessions,
        }
        reg["prefixes"][name] = entry
        reg["updated_at"] = entry["updated_at"]
        atomic_write_json(_registry_path(repo), reg, sort_keys=True)
        atomic_write_json(snap_path, {"name": name, "prefix_id": prefix_id, "l0_static": l0, "l1_project": l1}, sort_keys=True)

    return {
        "name": name, "prefix_id": prefix_id, "version": entry["version"],
        "l0_tokens_est": entry["l0_tokens_est"], "l1_tokens_est": entry["l1_tokens_est"],
        "combined_tokens_est": entry["combined_tokens_est"], "lint": lint,
        "invalidation": invalidation, "registry_path": str(_registry_path(repo)),
    }


def _sync_state_telemetry(
    sd: Path,
    norm_tier: str,
    parsed: Dict[str, Any],
    read_disc: float,
    write_prem: float,
    input_price_override: Optional[float] = None,
) -> None:
    sf = sd / "state.json"
    if not sf.is_file() or sf.is_symlink():
        return
    try:
        with file_lock(sd / ".state.lock"):
            st = json.loads(sf.read_text(encoding="utf-8"))
            telem = st.setdefault("telemetry", {})
            for k, dv in (("calls", 0), ("input_tokens", 0), ("cached_input_tokens", 0), ("cache_write_tokens", 0), ("output_tokens", 0), ("estimated_cost_usd", 0.0), ("estimated_savings_vs_uncached_reasoning_usd", 0.0), ("model_switches", 0)):
                telem.setdefault(k, dv)
            by_tier = telem.setdefault("by_tier", {})
            p_in_def, _p_cached_def, p_out = DEFAULT_TIER_PRICES[norm_tier]
            p_in = input_price_override if input_price_override is not None else p_in_def
            eff_cached = p_in * (1.0 - read_disc)
            actual = (
                max(0, parsed["input_tokens"] - parsed["cache_read_tokens"]) * p_in
                + parsed["cache_read_tokens"] * eff_cached
                + parsed["cache_write_tokens"] * (p_in * write_prem)
                + parsed["output_tokens"] * p_out
            ) / 1_000_000.0
            r_in, _rc, r_out = DEFAULT_TIER_PRICES["high"]
            vs_base = max(0.0, (parsed["input_tokens"] * r_in + parsed["output_tokens"] * r_out) / 1_000_000.0 - actual)
            telem["calls"] += 1
            telem["input_tokens"] += parsed["input_tokens"]
            telem["cached_input_tokens"] += parsed["cache_read_tokens"]
            telem["cache_write_tokens"] += parsed["cache_write_tokens"]
            telem["output_tokens"] += parsed["output_tokens"]
            telem["estimated_cost_usd"] = round(float(telem["estimated_cost_usd"]) + actual, 6)
            telem["estimated_savings_vs_uncached_reasoning_usd"] = round(float(telem["estimated_savings_vs_uncached_reasoning_usd"]) + vs_base, 6)
            tb = by_tier.setdefault(norm_tier, {"calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0})
            tb["calls"] += 1
            tb["input_tokens"] += parsed["input_tokens"]
            tb["cached_tokens"] += parsed["cache_read_tokens"]
            tb["output_tokens"] += parsed["output_tokens"]
            st["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            atomic_write_json(sf, st)
    except Exception:
        pass


def record_usage(
    repo: Path,
    name: str,
    provider: Optional[str],
    model: str,
    usage: Dict[str, Any],
    tier: str = "medium",
    ttl_seconds: Optional[int] = None,
    external_cache_id: Optional[str] = None,
    input_price_per_1m: Optional[float] = None,
) -> Dict[str, Any]:
    repo = repo.resolve()
    _validate_prefix_name(name)
    norm_tier = _normalize_tier(tier)
    prov = detect_provider(model, provider)
    pinfo = PROVIDER_DEFAULTS.get(prov, PROVIDER_DEFAULTS["litellm"])
    parsed = parse_usage(usage, provider=prov)
    now_ts = time.time()
    ttl = int(ttl_seconds or pinfo["default_ttl_seconds"])
    unit_price = input_price_per_1m if input_price_per_1m is not None else DEFAULT_TIER_PRICES[norm_tier][0]
    read_disc = float(pinfo["cache_read_discount"])
    is_extended_ttl = ttl >= int(pinfo.get("extended_ttl_seconds", 3600)) and int(pinfo.get("extended_ttl_seconds", 3600)) > int(pinfo.get("default_ttl_seconds", 300))
    write_prem = float(pinfo["extended_cache_write_premium"] if is_extended_ttl else pinfo["cache_write_premium"])
    net_savings = (parsed["cache_read_tokens"] * unit_price * read_disc - parsed["cache_write_tokens"] * unit_price * write_prem) / 1_000_000.0
    warning: Optional[str] = None

    sd = _safe_state_dir(repo)
    with file_lock(sd / ".cache.lock"):
        reg = load_registry(repo)
        entry = reg["prefixes"].setdefault(
            name,
            {"name": name, "prefix_id": f"pfx-unregistered-{name}", "l0_tokens_est": 0, "l1_tokens_est": 0, "combined_tokens_est": parsed["cache_read_tokens"] or parsed["cache_write_tokens"], "source_files": {}, "version": 1, "sessions": {}},
        )
        reg_tok = int(entry.get("combined_tokens_est", 0))
        if reg_tok > 0 and parsed["cache_read_tokens"] > reg_tok * 2:
            warning = f"Reported cache_read_tokens ({parsed['cache_read_tokens']}) exceeds registered prefix estimate (~{reg_tok} tok) by >2x; verify usage matches prefix '{name}'."

        skey = f"{prov}:{model or 'default'}"
        sess = entry.setdefault("sessions", {}).setdefault(
            skey, {"provider": prov, "model": model or "default", "prefix_id": entry.get("prefix_id"), "tier": norm_tier, "ttl_seconds": ttl, "external_cache_id": external_cache_id, "hits": 0, "misses": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "input_tokens": 0, "output_tokens": 0, "estimated_savings_usd": 0.0}
        )
        sess.update({"prefix_id": entry.get("prefix_id"), "tier": norm_tier, "ttl_seconds": ttl, "last_used_at": now_ts, "expires_at": now_ts + ttl})
        if external_cache_id:
            sess["external_cache_id"] = external_cache_id
        is_hit = parsed["cache_verified"] and parsed["cache_read_tokens"] > 0
        sess["hits" if is_hit else "misses"] = int(sess.get("hits" if is_hit else "misses", 0)) + 1
        sess["cache_read_tokens"] += parsed["cache_read_tokens"]
        sess["cache_write_tokens"] += parsed["cache_write_tokens"]
        sess["input_tokens"] += parsed["input_tokens"]
        sess["output_tokens"] += parsed["output_tokens"]
        sess["estimated_savings_usd"] = round(float(sess.get("estimated_savings_usd", 0.0)) + net_savings, 6)

        tot = reg["totals"]
        tot["calls"] += 1
        tot["verified_cache_hits" if is_hit else "cache_misses"] += 1
        tot["input_tokens"] += parsed["input_tokens"]
        tot["cache_read_tokens"] += parsed["cache_read_tokens"]
        tot["cache_write_tokens"] += parsed["cache_write_tokens"]
        tot["output_tokens"] += parsed["output_tokens"]
        tot["estimated_savings_usd"] = round(float(tot.get("estimated_savings_usd", 0.0)) + net_savings, 6)
        reg["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        atomic_write_json(_registry_path(repo), reg, sort_keys=True)

    _sync_state_telemetry(sd, norm_tier, parsed, read_disc, write_prem, input_price_override=input_price_per_1m)
    res: Dict[str, Any] = {
        "name": name, "provider": prov, "model": model, "tier": norm_tier, "cache_hit": is_hit,
        "parsed_usage": parsed, "net_savings_usd": round(net_savings, 6),
        "warm_until_epoch": now_ts + ttl, "ttl_seconds": ttl,
    }
    if warning:
        res["warning"] = warning
    return res


def _stale_sources_for_entry(repo: Path, entry: Dict[str, Any]) -> List[str]:
    stale: List[str] = []
    repo_r = repo.resolve()
    for rel, old_sha in entry.get("source_files", {}).items():
        cand = Path(rel)
        if cand.is_absolute():
            stale.append(f"external_unverified:{rel}")
            continue
        fp = (repo_r / cand).resolve()
        if (repo_r / cand).is_symlink() or not is_within(fp, repo_r):
            stale.append(f"unsafe:{rel}")
        elif not fp.exists():
            stale.append(f"missing:{rel}")
        else:
            try:
                st = fp.stat()
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SOURCE_FILE_BYTES:
                    stale.append(f"unreadable:{rel}")
                    continue
                cur = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                stale.append(f"unreadable:{rel}")
                continue
            if rel.endswith("DECISIONS.md"):
                cur = cur.split("## Superseded / Archived Decisions", 1)[0].strip()
            if sha256_text(cur)[:16] != old_sha:
                stale.append(f"modified:{rel}")
    return stale


def cache_status(repo: Path, name: Optional[str] = None) -> Dict[str, Any]:
    repo = repo.resolve()
    reg = load_registry(repo)
    now_ts = time.time()
    prefixes_out: List[Dict[str, Any]] = []
    items = [(name, reg["prefixes"][name])] if (name and name in reg["prefixes"]) else sorted(reg["prefixes"].items())
    for pname, entry in items:
        stale = _stale_sources_for_entry(repo, entry)
        cur_pid = entry.get("prefix_id")
        sessions_out = []
        for skey, s in sorted(entry.get("sessions", {}).items()):
            exp = s.get("expires_at")
            rem = max(0, int(exp - now_ts)) if exp else 0
            id_ok = not s.get("prefix_id") or s.get("prefix_id") == cur_pid
            warm = rem > 0 and id_ok and not stale
            sessions_out.append({
                "session": skey, "tier": s.get("tier"),
                "status": "warm" if warm else ("stale_source" if (rem > 0 and id_ok and stale) else "cold"),
                "ttl_remaining_seconds": rem if id_ok else 0, "external_cache_id": s.get("external_cache_id"),
                "hits": s.get("hits", 0), "misses": s.get("misses", 0),
                "cache_read_tokens": s.get("cache_read_tokens", 0), "estimated_savings_usd": s.get("estimated_savings_usd", 0.0),
            })
        prefixes_out.append({"name": pname, "prefix_id": cur_pid, "version": entry.get("version", 1), "combined_tokens_est": entry.get("combined_tokens_est", 0), "cacheable": entry.get("cacheable", False), "stale_sources": stale, "sessions": sessions_out})

    tot = reg["totals"]
    hit_pct = round((tot["cache_read_tokens"] / tot["input_tokens"]) * 100.0, 2) if tot["input_tokens"] > 0 else 0.0
    return {"registry_path": str(_registry_path(repo)), "prefix_count": len(prefixes_out), "totals": {**tot, "overall_cache_read_pct": hit_pct}, "prefixes": prefixes_out}


def get_warm_cache_hint(repo: Path) -> Optional[Dict[str, Any]]:
    best: Optional[Dict[str, Any]] = None
    for p in cache_status(repo)["prefixes"]:
        if p["stale_sources"]:
            continue
        for s in p["sessions"]:
            if s["status"] == "warm":
                cand = {"prefix_name": p["name"], "prefix_id": p["prefix_id"], "prefix_tokens": p["combined_tokens_est"], "tier": _normalize_tier(s.get("tier") or "medium"), "session": s["session"], "ttl_remaining_seconds": s["ttl_remaining_seconds"]}
                if best is None or cand["prefix_tokens"] > best["prefix_tokens"]:
                    best = cand
    return best


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="AgentEfficiency deterministic prompt-cache manager.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    for cname, needs_repo in (("lint", False), ("register", True), ("diff", True)):
        p = sub.add_parser(cname, help=f"{cname.title()} prompt prefix layers")
        if needs_repo:
            p.add_argument("repo", type=Path)
        else:
            p.add_argument("repo_pos", nargs="?", type=Path, default=None)
            p.add_argument("--repo", type=Path, default=None)
        if cname in ("register", "diff"):
            p.add_argument("--name", required=True)
        p.add_argument("--l0-text", default="")
        p.add_argument("--l1-text", default="")
        p.add_argument("--l0-file", action="append", default=[])
        p.add_argument("--l1-file", action="append", default=[])
        p.add_argument("--include-map", action="store_true")
        p.add_argument("--include-decisions", action="store_true")
        p.add_argument("--allow-external", action="store_true")
        if cname in ("lint", "register"):
            p.add_argument("--provider", choices=sorted(PROVIDER_DEFAULTS.keys()), default=None)
            p.add_argument("--model", default="")
            p.add_argument("--strict", action="store_true")
        if cname == "register":
            p.add_argument("--ttl", type=int, default=None)
            p.add_argument("--external-cache-id", default=None)

    p = sub.add_parser("build-payload", help="Build provider-native prompt-cached payload")
    p.add_argument("repo_pos", nargs="?", type=Path, default=None, help="Optional positional repository path (alternative to --repo)")
    p.add_argument("--repo", type=Path, default=None)
    p.add_argument("--name", default=None)
    p.add_argument("--l0-text", default="")
    p.add_argument("--l1-text", default="")
    p.add_argument("--volatile-text", default="")
    p.add_argument("--volatile-file", action="append", default=[])
    p.add_argument("--allow-external", action="store_true")
    p.add_argument("--user-task", required=True)
    p.add_argument("--provider", choices=sorted(PROVIDER_DEFAULTS.keys()), default=None)
    p.add_argument("--model", default="")
    p.add_argument("--ttl", choices=["5m", "1h"], default="5m")
    p.add_argument("--retention", choices=["in_memory", "24h"], default="in_memory")
    p.add_argument("--strict", action="store_true")

    p = sub.add_parser("record-usage", help="Record verified provider cache usage metadata")
    p.add_argument("repo", type=Path)
    p.add_argument("--name", required=True)
    p.add_argument("--provider", choices=sorted(PROVIDER_DEFAULTS.keys()), default=None)
    p.add_argument("--model", default="")
    p.add_argument("--tier", default="medium")
    p.add_argument("--usage-json", required=True)
    p.add_argument("--ttl", type=int, default=None)
    p.add_argument("--external-cache-id", default=None)
    p.add_argument("--input-price-per-1m", type=float, default=None)

    p = sub.add_parser("status", help="Inspect registered prefixes, warm TTLs, staleness & savings")
    p.add_argument("repo", type=Path)
    p.add_argument("--name", default=None)

    args = ap.parse_args(argv)

    if args.cmd == "lint":
        repo_arg = args.repo or args.repo_pos
        l0, l1, _ = assemble_layers(repo_arg, args.l0_text, args.l1_text, args.l0_file, args.l1_file, args.include_map, args.include_decisions, args.allow_external, redact=False)
        res = lint_prefix(l0, l1, provider=args.provider, model=args.model)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 1 if (args.strict and not res["ok"]) else 0
    if args.cmd == "register":
        l0, l1, sh = assemble_layers(args.repo, args.l0_text, args.l1_text, args.l0_file, args.l1_file, args.include_map, args.include_decisions, args.allow_external, redact=False)
        print(json.dumps(register_prefix(args.repo, args.name, l0, l1, sh, args.provider, args.model, args.ttl, args.external_cache_id, args.strict), indent=2, ensure_ascii=False))
    elif args.cmd == "build-payload":
        repo_arg = args.repo or args.repo_pos
        if args.name and not repo_arg:
            raise SystemExit("--name requires <repo> or --repo so the registered snapshot can be loaded.")
        l0, l1 = args.l0_text, args.l1_text
        stale_sources: List[str] = []
        if repo_arg and args.name:
            sp = _snapshot_path(repo_arg, args.name)
            if not sp.is_file():
                raise SystemExit(f"Prefix snapshot not found for '{args.name}'. Run `register` first.")
            snap = json.loads(sp.read_text(encoding="utf-8"))
            l0, l1 = l0 or snap.get("l0_static", ""), l1 or snap.get("l1_project", "")
            reg = load_registry(repo_arg)
            if args.name in reg.get("prefixes", {}):
                stale_sources = _stale_sources_for_entry(repo_arg, reg["prefixes"][args.name])
        vol_parts = ([args.volatile_text] if args.volatile_text else []) + [read_safe_source(repo_arg, vf, allow_external=args.allow_external)[1] for vf in args.volatile_file]
        out = build_provider_payload(l0, l1, "\n\n".join(p for p in vol_parts if p), args.user_task, args.provider, args.model, args.ttl, args.retention, args.strict)
        if stale_sources:
            out["stale_sources"] = stale_sources
        print(json.dumps(out, indent=2, ensure_ascii=False))
    elif args.cmd == "record-usage":
        print(json.dumps(record_usage(args.repo, args.name, args.provider, args.model, json.loads(args.usage_json), args.tier, args.ttl, args.external_cache_id, args.input_price_per_1m), indent=2, ensure_ascii=False))
    elif args.cmd == "status":
        print(json.dumps(cache_status(args.repo, name=args.name), indent=2, ensure_ascii=False))
    elif args.cmd == "diff":
        sp = _snapshot_path(args.repo, args.name)
        if not sp.is_file():
            raise SystemExit(f"No registered snapshot found for '{args.name}'.")
        old_snap = json.loads(sp.read_text(encoding="utf-8"))
        l0, l1, _ = assemble_layers(args.repo, args.l0_text, args.l1_text, args.l0_file, args.l1_file, args.include_map, args.include_decisions, args.allow_external, redact=True)
        print(json.dumps(diff_prefixes(old_snap.get("l0_static", ""), old_snap.get("l1_project", ""), l0, l1), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
