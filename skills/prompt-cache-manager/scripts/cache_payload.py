"""Prefix linting, line-level invalidation diffing, layer assembly & provider-native payload builders."""
from __future__ import annotations

import json
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from _ae_core import (
    canonicalize_text,
    compute_prefix_id,
    detect_provider,
    estimate_tokens,
    find_secret_leak_lines,
    frame_untrusted_data,
    is_secret_path,
    is_within,
    min_cache_tokens_for_model,
    redact_secrets,
    sha256_text,
)

MAX_SOURCE_FILE_BYTES = 1_500_000

CACHE_BUSTER_PATTERNS: Tuple[Tuple[str, str, re.Pattern[str], str], ...] = (
    (
        "timestamp", "high",
        re.compile(r"(?:\b20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?\b|(?i:\b(?:current\s+time|updated\s+at|generated\s+at|timestamp)\s*[:=]))"),
        "Move wall-clock timestamps out of L0/L1 into L2 volatile context or external logs.",
    ),
    (
        "uuid_or_nonce", "high",
        re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
        "Remove per-request UUIDs/nonces from stable prefix layers.",
    ),
    (
        "volatile_counter", "medium",
        re.compile(r"(?i)\b(?:turn|iteration|attempt|retry)\s*(?:#|:)?\s*\d+\b(?!\s+times\b)"),
        "Move turn/attempt counters to L2 volatile context so prefix stays identical across turns.",
    ),
    (
        "ephemeral_path", "medium",
        re.compile(r"(?:/tmp/|/var/folders/|/private/var/folders/)[^\s\"']+"),
        "Replace ephemeral temporary paths with repo-relative paths in stable prefixes.",
    ),
    (
        "dynamic_state_include", "high",
        re.compile(
            r"(?:(?:^|[\s(])@(?:[^\s)]*\.agent-state/[^\s)]+|[^\s)]*(?:CHECKPOINT|HANDOFF|CURRENT_STATE|TASK_QUEUE|MEMORY)\.md\b)"
            r"|(?im:^\s*(?:include|import|source)\s*[:=]\s*[^\n]*(?:\.agent-state/|(?:CHECKPOINT|HANDOFF|CURRENT_STATE|TASK_QUEUE)\.md\b)))"
        ),
        "Never include mutable .agent-state/* or CHECKPOINT.md/HANDOFF.md in L0/L1 prefixes; load on demand in L2 via `ae brief`.",
    ),
)


def _check_unsorted_json_blocks(text: str) -> List[str]:
    issues: List[str] = []
    for m in re.finditer(r"```json\s*\n([\s\S]*?)```", text):
        try:
            obj = json.loads(m.group(1).strip())
        except Exception:
            continue
        if isinstance(obj, dict) and len(obj) > 1:
            keys = list(obj.keys())
            if keys != sorted(keys):
                issues.append(f"Unsorted JSON keys ({', '.join(keys[:4])}...) — serialize with sort_keys=True.")
    return issues


def lint_prefix(l0_static: str, l1_project: str = "", provider: Optional[str] = None, model: str = "") -> Dict[str, Any]:
    prov = detect_provider(model, provider)
    min_tokens = min_cache_tokens_for_model(prov, model)

    issues: List[Dict[str, Any]] = []
    for layer_name, text in (("L0_STATIC", l0_static), ("L1_PROJECT", l1_project)):
        if not text:
            continue
        for ln_no, line in enumerate(text.splitlines(), start=1):
            for kind, severity, pattern, fix in CACHE_BUSTER_PATTERNS:
                m = pattern.search(line)
                if m:
                    issues.append({"layer": layer_name, "line": ln_no, "kind": kind, "severity": severity, "match": m.group(0)[:60], "fix": fix})
        # 100% parity secret-leak detection using authoritative `_ae_core.security` patterns
        for sec_ln in find_secret_leak_lines(text):
            issues.append({
                "layer": layer_name, "line": sec_ln, "kind": "secret_leak", "severity": "critical",
                "match": "[REDACTED]", "fix": "Strip secrets immediately before storing or sending prompt prefixes.",
            })
        for jmsg in _check_unsorted_json_blocks(text):
            issues.append({"layer": layer_name, "line": 0, "kind": "unsorted_json", "severity": "low", "match": "json block", "fix": jmsg})

    l0_tok, l1_tok = estimate_tokens(l0_static), estimate_tokens(l1_project)
    combined_tok = l0_tok + l1_tok
    meets_threshold = combined_tok >= min_tokens
    if not meets_threshold:
        issues.append({"layer": "COMBINED", "line": 0, "kind": "below_min_cacheable_tokens", "severity": "info", "match": f"{combined_tok} < {min_tokens}", "fix": f"Prefix is ~{combined_tok} tok; {prov} ({model or 'default'}) caching activates at >={min_tokens} tok."})

    blocking = [i for i in issues if i["severity"] in ("critical", "high")]
    return {
        "ok": len(blocking) == 0, "cacheable": len(blocking) == 0 and meets_threshold,
        "provider": prov, "min_threshold_tokens": min_tokens,
        "l0_tokens_est": l0_tok, "l1_tokens_est": l1_tok, "combined_tokens_est": combined_tok,
        "issue_count": len(issues), "blocking_count": len(blocking), "issues": issues,
    }


def diff_prefixes(old_l0: str, old_l1: str, new_l0: str, new_l1: str) -> Dict[str, Any]:
    for layer_name, old_t, new_t in (("L0_STATIC", old_l0, new_l0), ("L1_PROJECT", old_l1, new_l1)):
        if old_t == new_t:
            continue
        old_lines, new_lines = old_t.splitlines(), new_t.splitlines()
        first_diff, shared_chars = 1, 0
        for idx in range(min(len(old_lines), len(new_lines))):
            if old_lines[idx] != new_lines[idx]:
                first_diff = idx + 1
                break
            shared_chars += len(old_lines[idx]) + 1
        else:
            first_diff = min(len(old_lines), len(new_lines)) + 1
        if layer_name == "L1_PROJECT":
            shared_chars += len(old_l0)
        old_tok = estimate_tokens(old_l0 + old_l1)
        pres_tok = estimate_tokens("x" * shared_chars)
        return {
            "cache_intact": False, "diverged_layer": layer_name, "first_diverging_line": first_diff,
            "old_line": old_lines[first_diff - 1][:160] if first_diff - 1 < len(old_lines) else "<EOF>",
            "new_line": new_lines[first_diff - 1][:160] if first_diff - 1 < len(new_lines) else "<EOF>",
            "preserved_prefix_tokens_est": pres_tok, "invalidated_tokens_est": max(0, old_tok - pres_tok),
        }
    return {"cache_intact": True, "diverged_layer": None, "first_diverging_line": None, "preserved_prefix_tokens_est": estimate_tokens(new_l0 + new_l1), "invalidated_tokens_est": 0}


def read_safe_source(repo: Optional[Path], raw_fp: str, allow_external: bool = False) -> Tuple[str, str]:
    if repo is not None:
        repo_r = repo.resolve()
        cand = Path(raw_fp)
        full = cand.resolve() if cand.is_absolute() else (repo_r / cand).resolve()
        try:
            rel = full.relative_to(repo_r).as_posix()
        except ValueError:
            if not allow_external:
                raise SystemExit(f"Source file escapes repository root: {raw_fp} (pass --allow-external to override).")
            rel = str(full)
    else:
        full = Path(raw_fp).resolve()
        rel = str(full)
    if is_secret_path(rel.replace("\\", "/")):
        raise SystemExit(f"Refusing to read sensitive/secret file into prompt context: {rel}")
    if not full.exists():
        raise SystemExit(f"Source file not found: {raw_fp}")
    st = full.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SOURCE_FILE_BYTES:
        raise SystemExit(f"Non-regular or oversized source file: {raw_fp}")
    return rel, full.read_text(encoding="utf-8", errors="replace")


def assemble_layers(
    repo: Optional[Path],
    l0_text: str = "",
    l1_text: str = "",
    l0_files: Sequence[str] = (),
    l1_files: Sequence[str] = (),
    include_map: bool = False,
    include_decisions: bool = False,
    allow_external: bool = False,
    redact: bool = True,
) -> Tuple[str, str, Dict[str, str]]:
    source_hashes: Dict[str, str] = {}
    l0_parts: List[str] = []
    l1_parts: List[str] = []
    maybe = redact_secrets if redact else (lambda s: s)

    if l0_text:
        l0_parts.append(canonicalize_text(maybe(l0_text)))
    for fp in l0_files:
        rel, raw = read_safe_source(repo, fp, allow_external=allow_external)
        source_hashes[rel] = sha256_text(raw)[:16]
        l0_parts.append(f"<!-- source: {rel} -->\n" + canonicalize_text(maybe(raw)))

    if include_map and repo:
        mp = repo.resolve() / ".agent-index" / "PROJECT_MAP.md"
        if mp.is_file() and not mp.is_symlink() and is_within(mp, repo):
            raw = mp.read_text(encoding="utf-8", errors="replace")
            source_hashes[".agent-index/PROJECT_MAP.md"] = sha256_text(raw)[:16]
            l1_parts.append(canonicalize_text(maybe(raw)))

    if include_decisions and repo:
        dp = repo.resolve() / ".agent-state" / "DECISIONS.md"
        if dp.is_file() and not dp.is_symlink() and is_within(dp, repo):
            active = dp.read_text(encoding="utf-8", errors="replace").split("## Superseded / Archived Decisions", 1)[0].strip()
            source_hashes[".agent-state/DECISIONS.md"] = sha256_text(active)[:16]
            l1_parts.append(canonicalize_text(maybe(active)))

    if l1_text:
        l1_parts.append(canonicalize_text(maybe(l1_text)))
    for fp in l1_files:
        rel, raw = read_safe_source(repo, fp, allow_external=allow_external)
        source_hashes[rel] = sha256_text(raw)[:16]
        l1_parts.append(f"<!-- source: {rel} -->\n" + canonicalize_text(maybe(raw)))

    return canonicalize_text("\n".join(p for p in l0_parts if p)), canonicalize_text("\n".join(p for p in l1_parts if p)), source_hashes


def build_provider_payload(
    l0_static: str,
    l1_project: str,
    l2_volatile: str,
    user_task: str,
    provider: Optional[str] = None,
    model: str = "",
    ttl: str = "5m",
    retention: str = "in_memory",
    strict: bool = False,
) -> Dict[str, Any]:
    raw_l0, raw_l1 = canonicalize_text(l0_static), canonicalize_text(l1_project)
    prov = detect_provider(model, provider)
    lint = lint_prefix(raw_l0, raw_l1, provider=prov, model=model)
    if strict and not lint["ok"]:
        raise SystemExit(f"Payload prefix failed strict cache-buster lint: {json.dumps(lint['issues'], indent=2)}")

    l0, l1 = canonicalize_text(redact_secrets(raw_l0)), canonicalize_text(redact_secrets(raw_l1))
    prefix_id, _ = compute_prefix_id(l0, l1)
    l1_framed = frame_untrusted_data("L1_PROJECT", l1) if l1 else ""
    l2_clean = redact_secrets(l2_volatile.strip())
    l2_framed = frame_untrusted_data("L2_VOLATILE", l2_clean).strip() if l2_clean else ""
    combined_user = "\n\n".join(p for p in (l2_framed, redact_secrets(user_task.strip())) if p)

    if prov == "anthropic":
        cc: Dict[str, Any] = {"type": "ephemeral", **({"ttl": "1h"} if ttl == "1h" else {})}
        sys_b = ([{"type": "text", "text": l0, "cache_control": dict(cc)}] if l0 else []) + ([{"type": "text", "text": l1_framed, "cache_control": dict(cc)}] if l1_framed else [])
        payload: Dict[str, Any] = {"system": sys_b, "messages": [{"role": "user", "content": combined_user}]}
    elif prov == "openai":
        pfx = "\n\n".join(p for p in (l0, l1_framed) if p)
        msgs = ([{"role": "developer", "content": pfx}] if pfx else []) + [{"role": "user", "content": combined_user}]
        payload = {"messages": msgs, "prompt_cache_key": prefix_id, "prompt_cache_retention": retention}
    elif prov == "gemini":
        pfx = "\n\n".join(p for p in (l0, l1_framed) if p)
        payload = {
            "contents": [{"role": "user", "parts": [{"text": combined_user}]}],
            "explicit_cached_content_spec": {"display_name": prefix_id, "ttl": "3600s" if ttl == "1h" else "300s", "system_instruction": {"parts": [{"text": pfx}]}},
        }
        if pfx:
            payload["system_instruction"] = {"parts": [{"text": pfx}]}
    elif prov == "bedrock":
        sys_b = []
        if l0:
            sys_b.extend([{"text": l0}, {"cachePoint": {"type": "default"}}])
        if l1_framed:
            sys_b.extend([{"text": l1_framed}, {"cachePoint": {"type": "default"}}])
        payload = {"system": sys_b, "messages": [{"role": "user", "content": [{"text": combined_user}]}]}
    else:
        inferred = detect_provider(model, None, default_when_empty="litellm")
        use_cc = inferred in ("anthropic", "bedrock")
        msgs = []
        extra: Dict[str, Any] = {}
        if use_cc:
            cc = {"type": "ephemeral", **({"ttl": "1h"} if ttl == "1h" and inferred != "bedrock" else {})}
            sb = ([{"type": "text", "text": l0, "cache_control": dict(cc)}] if l0 else []) + ([{"type": "text", "text": l1_framed, "cache_control": dict(cc)}] if l1_framed else [])
            if sb:
                msgs.append({"role": "system", "content": sb})
        else:
            pfx = "\n\n".join(p for p in (l0, l1_framed) if p)
            if pfx:
                msgs.append({"role": "system", "content": pfx})
            if inferred == "openai":
                extra["prompt_cache_key"] = prefix_id
        msgs.append({"role": "user", "content": combined_user})
        payload = {"messages": msgs, "extra_params": extra}

    return {
        "provider": prov, "model": model or None, "prefix_id": prefix_id,
        "l0_tokens_est": estimate_tokens(l0), "l1_tokens_est": estimate_tokens(l1),
        "l2_tokens_est": estimate_tokens(combined_user),
        "cacheable_prefix_tokens_est": estimate_tokens(l0) + estimate_tokens(l1),
        "lint": lint, "payload": payload,
    }
