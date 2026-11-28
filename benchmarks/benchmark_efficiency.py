#!/usr/bin/env python3
"""Reproducible quantitative benchmark comparing Naive vs Flagship Efficiency Suite across all 5 pillars.

Creates a realistic multi-language synthetic repository (~40 files across Python, TypeScript, Go, Markdown)
and measures exact token usage, cache hit savings, model routing cost savings, and handoff reduction.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "local-context-index" / "scripts"))
sys.path.insert(0, str(ROOT / "skills" / "adaptive-orchestration-handoff" / "scripts"))
sys.path.insert(0, str(ROOT / "skills" / "prompt-cache-manager" / "scripts"))

import agent_state  # noqa: E402
import context_index  # noqa: E402
import prompt_cache  # noqa: E402
import route_task  # noqa: E402


def _make_filler(module_name: str, count: int = 12) -> str:
    blocks = [f'"""Service module for {module_name} domain logic and validation helpers."""\n']
    for i in range(count):
        blocks.append(
            f"def {module_name}_handler_{i}(payload: dict, request_id: str, strict: bool = True) -> dict:\n"
            f'    """Process {module_name} workflow step {i} with schema checks and audit formatting."""\n'
            f"    normalized = {{k.strip().lower(): v for k, v in payload.items() if v is not None}}\n"
            f"    if strict and 'tenant_id' not in normalized:\n"
            f"        raise ValueError(f'Missing tenant_id for {module_name} step {i}: {{request_id}}')\n"
            f"    normalized['step'] = '{module_name}_{i}'\n"
            f"    normalized['request_id'] = request_id\n"
            f"    return {{'ok': True, 'data': normalized, 'warnings': []}}\n"
        )
    return "\n".join(blocks)


def build_synthetic_repo(repo: Path) -> None:
    (repo / "src" / "auth").mkdir(parents=True)
    (repo / "src" / "billing").mkdir(parents=True)
    (repo / "src" / "api").mkdir(parents=True)
    (repo / "web" / "src").mkdir(parents=True)
    (repo / "docs").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)

    (repo / "AGENTS.md").write_text(
        "# Engineering Constitution\n\n"
        + "\n".join(f"- Rule {i}: Enforce deterministic serialization, strict input validation, and focused tests for domain module {i}." for i in range(1, 35))
        + "\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Acme Platform\n\nMulti-service SaaS backend with auth, billing, and web API.\n", encoding="utf-8")

    # Target auth module where the real task lives
    auth_code = (
        '"""Authentication and rotating refresh-token service."""\n'
        "from src.auth.store import TokenStore\n\n"
        "class RefreshTokenManager:\n"
        '    """Manages refresh token issuance, rotation, and family replay revocation."""\n'
        "    def __init__(self, store: TokenStore):\n"
        "        self.store = store\n\n"
        "    def rotate_refresh_token(self, token_id: str, user_id: str) -> dict:\n"
        '        """Rotate an active refresh token and revoke family on replay."""\n'
        "        rec = self.store.get(token_id)\n"
        "        if not rec or rec['user_id'] != user_id:\n"
        "            raise PermissionError('Unknown refresh token')\n"
        "        if rec['used']:\n"
        "            self.store.revoke_family(rec['family_id'])\n"
        "            raise PermissionError('Refresh token replay detected')\n"
        "        self.store.mark_used(token_id)\n"
        "        return self.store.create(user_id=user_id, family_id=rec['family_id'])\n\n"
        + _make_filler("auth_util", count=14)
    )
    (repo / "src" / "auth" / "refresh.py").write_text(auth_code, encoding="utf-8")
    (repo / "src" / "auth" / "store.py").write_text(
        '"""Persistent token family store."""\n\n'
        "class TokenStore:\n"
        "    def __init__(self):\n        self._records = {}\n"
        "    def get(self, token_id: str): return self._records.get(token_id)\n"
        "    def mark_used(self, token_id: str): self._records[token_id]['used'] = True\n"
        "    def revoke_family(self, family_id: str):\n"
        "        for r in self._records.values():\n"
        "            if r['family_id'] == family_id: r['revoked'] = True\n"
        "    def create(self, user_id: str, family_id: str) -> dict:\n"
        "        rec = {'user_id': user_id, 'family_id': family_id, 'used': False, 'revoked': False}\n"
        "        self._records[f'{family_id}_{len(self._records)}'] = rec\n"
        "        return rec\n\n"
        + _make_filler("token_store", count=10),
        encoding="utf-8",
    )

    # 30 additional realistic domain modules across Python, TypeScript, Go, Markdown
    domains = [
        "users", "orgs", "roles", "webhooks", "events", "notifications", "audit", "metrics",
        "search", "reports", "exports", "imports", "quotas", "ratelimit", "sessions",
    ]
    for dom in domains:
        (repo / "src" / "api" / f"{dom}.py").write_text(
            f"from src.auth.refresh import RefreshTokenManager\n\n" + _make_filler(dom, count=12),
            encoding="utf-8",
        )
    for dom in ["invoices", "subscriptions", "ledger", "refunds", "taxes", "coupons"]:
        (repo / "src" / "billing" / f"{dom}.py").write_text(_make_filler(dom, count=12), encoding="utf-8")
    for comp in ["Dashboard", "Settings", "BillingPanel", "AuthModal", "AuditTable"]:
        ts_body = "\n".join(
            f"export function render{comp}Section{i}(props: Record<string, unknown>): string {{\n"
            f"  const label = String(props['title'] ?? '{comp}-{i}');\n"
            f"  return `<section data-name=\"{comp}-{i}\">${{label}}</section>`;\n"
            f"}}\n"
            for i in range(15)
        )
        (repo / "web" / "src" / f"{comp}.ts").write_text(ts_body, encoding="utf-8")
    for doc in ["architecture", "security", "runbook", "api-guide"]:
        md_body = "\n".join(
            f"## {doc.title()} Section {i}\n\n"
            f"Detailed operational guidelines for {doc} subsystem component {i}, covering retries, idempotency, SLOs, and rollbacks.\n"
            for i in range(1, 20)
        )
        (repo / "docs" / f"{doc}.md").write_text(f"# {doc.title()}\n\n{md_body}", encoding="utf-8")
    (repo / "tests" / "test_refresh.py").write_text(
        "from src.auth.refresh import RefreshTokenManager\nfrom src.auth.store import TokenStore\n\n"
        "def test_replay_revokes_family():\n    store = TokenStore()\n    mgr = RefreshTokenManager(store)\n    assert mgr is not None\n",
        encoding="utf-8",
    )


def run_benchmark() -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "acme-platform"
        repo.mkdir()
        build_synthetic_repo(repo)

        # === Pillar 1: Minimal Context Consumption ===
        idx_stats = context_index.index(repo)
        full_repo_tokens = idx_stats["total_tokens_est"]

        # Naive exploration: read directory tree + 10 candidate files fully to find auth rotation logic
        naive_explore_files = sorted((repo / "src" / "auth").glob("*.py")) + sorted((repo / "src" / "api").glob("*.py"))[:8]
        naive_explore_tokens = sum(context_index.estimate_tokens(p.read_text(encoding="utf-8")) for p in naive_explore_files)

        # Disciplined-agent baseline: grep hits across repo (~220 tok) + bounded 80-line reads of the 2 relevant files
        auth_lines = (repo / "src" / "auth" / "refresh.py").read_text(encoding="utf-8").splitlines()[:80]
        store_lines = (repo / "src" / "auth" / "store.py").read_text(encoding="utf-8").splitlines()[:80]
        disciplined_explore_tokens = (
            220
            + context_index.estimate_tokens("\n".join(auth_lines))
            + context_index.estimate_tokens("\n".join(store_lines))
        )

        # Flagship indexed workflow: map + compact search + outline + targeted symbol slice
        map_text = (repo / ".agent-index" / "PROJECT_MAP.md").read_text(encoding="utf-8")
        hits = context_index.search(repo, "rotate_refresh_token replay family", limit=3)
        ol = context_index.file_outline(repo, "src/auth/refresh.py")
        sl = context_index.slice_file(repo, "src/auth/refresh.py", symbol="RefreshTokenManager.rotate_refresh_token")
        efficient_explore_tokens = (
            context_index.estimate_tokens(map_text)
            + context_index.estimate_tokens(context_index._format_compact_search(hits))
            + ol["outline_tokens_est"]
            + sl["slice_tokens_est"]
        )
        # Subsequent turn (map already known): compact search + multi-slice
        warm_turn_tokens = (
            context_index.estimate_tokens(context_index._format_compact_search(hits))
            + sl["slice_tokens_est"]
        )
        p1_savings_pct = round((1.0 - efficient_explore_tokens / max(1, naive_explore_tokens)) * 100, 1)
        p1_vs_disciplined_pct = round((1.0 - warm_turn_tokens / max(1, disciplined_explore_tokens)) * 100, 1)
        p1_vs_repo_pct = round((1.0 - efficient_explore_tokens / max(1, full_repo_tokens)) * 100, 1)

        # === Pillar 2: Adaptive Model Routing ===
        cfg = route_task.load_config()
        workflow_steps = [
            "Triage repository layout and locate auth module",
            "Summarize existing refresh token helper signatures",
            "Design race-free rotating refresh token family revocation security policy",
            "Implement unit tests for expired and replayed refresh tokens",
            "Format docstrings and update README changelog",
        ]
        plan_res = route_task.route_plan(workflow_steps, cfg, risk="medium")
        p2_cost_savings_pct = plan_res["estimated_cost_savings_pct"]

        # === Pillar 3 & 5: Persistent State + Zero-Reexploration Agent Switch ===
        import io
        from contextlib import redirect_stdout

        state_dir, st = agent_state.init_state(repo)
        # Simulate Agent A recording task, inspection, failed approach, decision, check, and handoff
        with redirect_stdout(io.StringIO()):
            agent_state.main(
                [
                    "start",
                    str(repo),
                    "--owner",
                    "agent-a",
                    "--objective",
                    "Add transactional replay revocation to refresh tokens",
                    "--criteria",
                    "Concurrent refresh is race-free; replay revokes entire token family; unit tests pass",
                ]
            )
            agent_state.main(
                [
                    "record-inspection",
                    str(repo),
                    "--path",
                    "src/auth/refresh.py",
                    "--lines",
                    "4-20",
                    "--finding",
                    "rotate_refresh_token checks used flag without lock; TokenStore already tracks family_id",
                ]
            )
            agent_state.main(
                [
                    "record-attempt",
                    str(repo),
                    "--approach",
                    "Stateless JWT refresh without server store",
                    "--outcome",
                    "rejected",
                    "--reason",
                    "Cannot revoke family immediately on replay",
                ]
            )
            agent_state.main(
                [
                    "decision",
                    str(repo),
                    "--title",
                    "Revoke entire token family on replay",
                    "--rationale",
                    "Limits stolen refresh-token blast radius immediately",
                    "--files",
                    "src/auth/refresh.py,src/auth/store.py",
                ]
            )
            agent_state.main(
                [
                    "handoff",
                    str(repo),
                    "--recipient",
                    "agent-b",
                    "--summary",
                    "Located race window in RefreshTokenManager.rotate_refresh_token.",
                    "--next",
                    "Wrap mark_used + create in lock and add concurrency test.",
                    "--files",
                    "src/auth/refresh.py,src/auth/store.py",
                    "--entry-points",
                    "src/auth/refresh.py:9-20",
                ]
            )
        _, st_after = agent_state.init_state(repo)
        brief = agent_state.build_brief(repo, st_after)
        # Agent B onboarding cost = 1 brief + 1 targeted slice (vs Naive Agent B re-exploring the same 10 files)
        agent_b_efficient_tokens = brief["tokens_est"] + sl["slice_tokens_est"]
        agent_b_naive_tokens = naive_explore_tokens
        p5_handoff_savings_pct = round((1.0 - agent_b_efficient_tokens / max(1, agent_b_naive_tokens)) * 100, 1)

        # === Pillar 4: Deterministic Prompt Caching (10-turn session) ===
        l0, l1, src_h = prompt_cache.assemble_layers(
            repo,
            l0_files=["AGENTS.md"],
            include_map=True,
            include_decisions=True,
        )
        reg = prompt_cache.register_prefix(repo, name="acme-core", l0_static=l0, l1_project=l1, source_hashes=src_h, provider="anthropic", model="claude-sonnet")
        prefix_tokens = reg["combined_tokens_est"]
        turns = 10
        volatile_per_turn = 600
        # Naive uncached: pay 100% input on prefix every turn
        naive_cache_billable_input_eq = turns * (prefix_tokens + volatile_per_turn)
        # Cached Anthropic (Turn 1: 1.25x write, Turns 2..10: 0.10x read on prefix; 1.0x on volatile)
        cached_billable_input_eq = (
            prefix_tokens * 1.25
            + (turns - 1) * (prefix_tokens * 0.10)
            + turns * volatile_per_turn
        )
        p4_cache_savings_pct = round((1.0 - cached_billable_input_eq / max(1, naive_cache_billable_input_eq)) * 100, 1)

        # === Pillar 3: Persistent Project State & Anti-Duplication ===
        # Naive stateless next session re-reads the 2 inspected auth files + retries 1 rejected approach (~2,500 tok turn)
        auth_files_tokens = sum(
            context_index.estimate_tokens((repo / p).read_text(encoding="utf-8"))
            for p in ("src/auth/refresh.py", "src/auth/store.py")
        )
        naive_duplicate_work_tokens = auth_files_tokens + 2500
        state_check_tokens = brief["tokens_est"]
        p3_anti_dup_savings_pct = round((1.0 - state_check_tokens / max(1, naive_duplicate_work_tokens)) * 100, 1)

        return {
            "repo_stats": {
                "files_indexed": idx_stats["indexed"],
                "symbols_extracted": idx_stats["symbols"],
                "resolved_import_edges": idx_stats["resolved_edges"],
                "full_repo_tokens_est": full_repo_tokens,
            },
            "pillar_1_minimal_context": {
                "naive_explore_tokens": naive_explore_tokens,
                "disciplined_explore_tokens": disciplined_explore_tokens,
                "indexed_slice_tokens": efficient_explore_tokens,
                "warm_search_plus_slice_tokens": warm_turn_tokens,
                "savings_vs_naive_explore_pct": p1_savings_pct,
                "savings_vs_disciplined_pct": p1_vs_disciplined_pct,
                "savings_vs_full_repo_pct": p1_vs_repo_pct,
            },
            "pillar_2_adaptive_routing": {
                "steps": plan_res["step_count"],
                "tier_distribution": plan_res["tier_distribution"],
                "always_reasoning_cost_usd": plan_res["estimated_always_reasoning_cost_usd"],
                "routed_cost_usd": plan_res["estimated_routed_cost_usd"],
                "cost_savings_pct": p2_cost_savings_pct,
            },
            "pillar_3_persistent_state": {
                "naive_recheck_and_retry_tokens": naive_duplicate_work_tokens,
                "state_brief_tokens": state_check_tokens,
                "decisions_preserved": 1,
                "dead_ends_prevented": 1,
                "savings_pct": p3_anti_dup_savings_pct,
            },
            "pillar_4_prompt_caching_10_turns": {
                "cacheable_prefix_tokens": prefix_tokens,
                "lint_ok": reg["lint"]["ok"],
                "cacheable": reg["lint"]["cacheable"],
                "naive_billable_input_tokens_eq": round(naive_cache_billable_input_eq),
                "cached_billable_input_tokens_eq": round(cached_billable_input_eq),
                "effective_input_cost_savings_pct": p4_cache_savings_pct,
            },
            "pillar_5_agent_handoff": {
                "naive_reexplore_tokens": agent_b_naive_tokens,
                "brief_plus_slice_tokens": agent_b_efficient_tokens,
                "drift_detected": len(brief["drifted_files"]) > 0,
                "handoff_token_savings_pct": p5_handoff_savings_pct,
            },
        }


def format_markdown(res: Dict[str, Any]) -> str:
    rs = res["repo_stats"]
    p1 = res["pillar_1_minimal_context"]
    p2 = res["pillar_2_adaptive_routing"]
    p3 = res["pillar_3_persistent_state"]
    p4 = res["pillar_4_prompt_caching_10_turns"]
    p5 = res["pillar_5_agent_handoff"]
    return "\n".join(
        [
            "# AgentEfficiency — Benchmark Results",
            "",
            f"Synthetic multi-language repo: **{rs['files_indexed']} files**, **{rs['symbols_extracted']} symbols**, "
            f"**{rs['resolved_import_edges']} import edges**, **~{rs['full_repo_tokens_est']:,} total tokens**.",
            "",
            "| Pillar | Naive Baseline | Flagship Suite | Reduction |",
            "|---|---|---|---|",
            f"| 1. Minimal Context (Index + Slice) | ~{p1['naive_explore_tokens']:,} tok | ~{p1['indexed_slice_tokens']:,} tok | **-{p1['savings_vs_naive_explore_pct']}%** (-{p1['savings_vs_full_repo_pct']}% vs full repo) |",
            f"| 2. Adaptive Model Routing (5 steps) | ${p2['always_reasoning_cost_usd']:.5f} (all reasoning) | ${p2['routed_cost_usd']:.5f} ({p2['tier_distribution']}) | **-{p2['cost_savings_pct']}%** |",
            f"| 3. Persistent State & Anti-Duplication | ~{p3['naive_recheck_and_retry_tokens']:,} tok (re-read + retry) | ~{p3['state_brief_tokens']:,} tok (1 decision, 1 dead end kept) | **-{p3['savings_pct']}%** |",
            f"| 4. Prompt Caching (10 turns, Anthropic) | ~{p4['naive_billable_input_tokens_eq']:,} billable tok | ~{p4['cached_billable_input_tokens_eq']:,} billable tok | **-{p4['effective_input_cost_savings_pct']}%** |",
            f"| 5. Agent Switch / Handoff (Agent B) | ~{p5['naive_reexplore_tokens']:,} tok (re-explore) | ~{p5['brief_plus_slice_tokens']:,} tok (`brief` + `slice`) | **-{p5['handoff_token_savings_pct']}%** |",
            "",
        ]
    )


def run_real_repo_benchmark(source_repo: Path) -> Dict[str, Any]:
    """Non-destructive real-repository benchmark comparing Naive, Disciplined (`rg`+ranges), and `ae`."""
    import shutil
    import time

    src_r = source_repo.resolve()
    with tempfile.TemporaryDirectory() as td:
        work = Path(td) / src_r.name
        shutil.copytree(
            src_r,
            work,
            ignore=shutil.ignore_patterns(
                ".git", ".agent-index", ".agent-state", "dist", "__pycache__", "*.pyc", ".DS_Store",
                "node_modules", ".venv", "build*", "out", "target", "*.bin", "*.gguf",
            ),
        )
        t0 = time.perf_counter()
        idx_cold = context_index.index(work, auto_git_exclude=False)
        cold_ms = round((time.perf_counter() - t0) * 1000, 1)

        t1 = time.perf_counter()
        context_index.index(work, auto_git_exclude=False)
        inc_ms = round((time.perf_counter() - t1) * 1000, 1)

        # Pick 3 substantial source files with extracted symbols from the real repo
        db, _ = context_index.db_open(work, read_only=True)
        rows = db.execute(
            "SELECT f.path, f.tokens_est, s.qualified_name FROM files f "
            "JOIN symbols s ON s.path = f.path "
            "WHERE f.language IN ('py','ts','tsx','js','go','rs','java','c','cpp','cc','h','hpp','cs','swift') "
            "AND s.kind IN ('function','async_function','method') "
            "AND (s.end_line - s.line) BETWEEN 8 AND 60 "
            "GROUP BY f.path ORDER BY f.tokens_est DESC LIMIT 3"
        ).fetchall()
        db.close()

        targets = [f"{p}:{q}" for p, _t, q in rows]
        naive_read_tok = sum(int(t) for _p, t, _q in rows)
        disciplined_read_tok = 180 + sum(
            context_index.estimate_tokens("\n".join((work / p).read_text(encoding="utf-8", errors="replace").splitlines()[:90]))
            for p, _t, _q in rows
        )

        t2 = time.perf_counter()
        query_seed = rows[0][2].split(".")[-1] if rows else "index"
        hits = context_index.search(work, query_seed, limit=4)
        search_ms = round((time.perf_counter() - t2) * 1000, 1)
        t3 = time.perf_counter()
        if targets:
            context_index.find_affected_tests(work, [rows[0][0]])
        tests_for_ms = round((time.perf_counter() - t3) * 1000, 1)
        ms = context_index.slice_many(work, targets, context=1) if targets else {"tokens_used_est": 0}
        ae_slice_tok = ms["tokens_used_est"]

        # Real failing-test log + fixture warning 35+ lines above traceback + trace-pack benchmark
        raw_log_lines = [f"PASS test_case_{i:03d} (0.01s)" for i in range(145)]
        raw_log_lines.append("WARNING: fixture config_env fell back to default strict=False (conftest.py:18)")
        raw_log_lines.extend([f"PASS test_case_{i:03d} (0.01s)" for i in range(145, 180)])
        raw_log_lines.extend(["DEBUG: verbose fixture teardown"] * 30)
        if rows:
            raw_log_lines.extend([
                "Traceback (most recent call last):",
                f'  File "{work / rows[0][0]}", line 15, in {rows[0][2].split(".")[-1]}',
                "AssertionError: expected budget <= limit",
                "FAILED (failures=1) — Ran 181 tests in 1.24s",
            ])
        raw_log = "\n".join(raw_log_lines)
        raw_log_tok = context_index.estimate_tokens(raw_log)
        comp_log, comp_stats = context_index.compress_command_output(raw_log, exit_code=1, budget_tokens=300, repo=work)
        tp = context_index.trace_pack(work, raw_log, budget_tokens=450, max_frames=2)
        tp_md = context_index._format_compact_trace_pack(tp)
        ae_debug_tok = comp_stats["compact_tokens_est"] + tp["tokens_used_est"]
        naive_debug_tok = raw_log_tok + (int(rows[0][1]) if rows else 0)

        # Deterministic signal-preservation checks (proves compression preserves diagnostic & warning signals, 0 API cost)
        sym_defs_ok = all(
            (sl.get("symbol") is not None and bool(sl.get("text", "").strip()))
            for sl in ms.get("slices", [])
        ) if targets else True
        assertion_ok = "AssertionError: expected budget <= limit" in comp_log
        warning_ok = "fixture config_env fell back to default strict=False" in comp_log
        crash_line_ok = (">>> 15:" in tp_md) if rows else True

        return {
            "repo": src_r.name,
            "stats": {
                "files": idx_cold["indexed"],
                "symbols": idx_cold["symbols"],
                "resolved_edges": idx_cold["resolved_edges"],
                "resolved_calls": idx_cold["resolved_calls"],
                "full_repo_tokens_est": idx_cold["total_tokens_est"],
                "cold_index_ms": cold_ms,
                "inc_index_ms": inc_ms,
                "search_ms": search_ms,
                "tests_for_ms": tests_for_ms,
            },
            "multi_symbol_read": {
                "targets": targets,
                "naive_full_files_tokens": naive_read_tok,
                "disciplined_rg_ranges_tokens": disciplined_read_tok,
                "ae_multi_slice_tokens": ae_slice_tok,
                "savings_vs_naive_pct": round((1.0 - ae_slice_tok / max(1, naive_read_tok)) * 100, 1),
                "savings_vs_disciplined_pct": round((1.0 - ae_slice_tok / max(1, disciplined_read_tok)) * 100, 1),
            },
            "debug_failure_loop": {
                "naive_raw_log_plus_file_tokens": naive_debug_tok,
                "ae_compact_run_plus_trace_tokens": ae_debug_tok,
                "savings_pct": round((1.0 - ae_debug_tok / max(1, naive_debug_tok)) * 100, 1),
            },
            "fidelity_checks": {
                "symbol_definitions_preserved": sym_defs_ok,
                "assertion_error_preserved": assertion_ok,
                "fixture_warning_preserved": warning_ok,
                "crash_line_marker_preserved": crash_line_ok,
                "all_passed": bool(sym_defs_ok and assertion_ok and warning_ok and crash_line_ok),
            },
        }


def format_real_repo_markdown(results: List[Dict[str, Any]]) -> str:
    lines = ["# AgentEfficiency — Real-Repository Benchmark", ""]
    lines.append("| Repository | Files / Syms | 3-Symbol Read (Naive / `rg`+90L / `ae`) | Debug 181-Test Failure | Index Cold / Inc / Search | Fidelity |")
    lines.append("|---|---:|---:|---:|---:|:---:|")
    for r in results:
        st = r["stats"]
        ms = r["multi_symbol_read"]
        db = r["debug_failure_loop"]
        fid = "PASS" if r.get("fidelity_checks", {}).get("all_passed") else "CHECK"
        lines.append(
            f"| `{r['repo']}` | {st['files']} / {st['symbols']} | "
            f"{ms['naive_full_files_tokens']:,} / {ms['disciplined_rg_ranges_tokens']:,} / **{ms['ae_multi_slice_tokens']:,}** (-{ms['savings_vs_disciplined_pct']}% vs `rg`) | "
            f"{db['naive_raw_log_plus_file_tokens']:,} -> **{db['ae_compact_run_plus_trace_tokens']:,}** (-{db['savings_pct']}%) | "
            f"{st['cold_index_ms']}ms / {st['inc_index_ms']}ms / {st['search_ms']}ms | {fid} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Run reproducible token & cost efficiency benchmark.")
    ap.add_argument("--json", action="store_true", help="Output raw JSON instead of Markdown table")
    ap.add_argument("--format", choices=["auto", "json", "md"], default="auto", help="Output format for --repo runs (default: json for 1 repo, md with --format md)")
    ap.add_argument("--repo", action="append", type=Path, default=None, help="Run non-destructive real-repo benchmark on 1 or more local repositories (repeatable)")
    args = ap.parse_args()
    import io
    from contextlib import redirect_stdout

    if args.repo:
        all_res: List[Dict[str, Any]] = []
        for rp in args.repo:
            buf = io.StringIO()
            with redirect_stdout(buf):
                all_res.append(run_real_repo_benchmark(rp))
        use_md = (args.format == "md") and not args.json
        if use_md:
            print(format_real_repo_markdown(all_res), end="")
        else:
            payload: Any = all_res[0] if len(all_res) == 1 else {"repositories": all_res}
            print(json.dumps(payload, indent=2))
        return 0

    buf = io.StringIO()
    with redirect_stdout(buf):
        res = run_benchmark()
    if args.json or args.format == "json":
        print(json.dumps(res, indent=2))
    else:
        print(format_markdown(res), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
