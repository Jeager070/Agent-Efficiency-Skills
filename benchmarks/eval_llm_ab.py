#!/usr/bin/env python3
"""End-to-End LLM A/B Evaluation Harness (`baseline` vs `ae` workflow).

Closes the retrieval-vs-solve-rate benchmark gap by running real multi-file bugfix tasks —
including explicit tunnel-vision stress cases (fixture warnings 35+ lines above a traceback,
module-level constant side effects, enclosing class state regressions) — in two arms:

  - Arm A (`baseline`): grep + full/range file reads + raw test output + edit
  - Arm B (`ae`):       ae search / outline / slice [--with-header] / tests-for / run [--verbose]
                        + read_file escape hatch + edit

Measures true end-to-end episode metrics:
  1. Solve Rate (Pass@1 on real unittest verification)
  2. Turns taken (exposes tunnel-vision extra loops!)
  3. Total input / cache-read / output tokens & estimated USD cost
  4. Context escalations (how often Arm B expanded to `--with-header`, `--verbose`, or full read)

Modes:
  - `--mode mock` (default, 0 API cost): verifies every task's bug fails unpatched, simulates both
    arms through the real tool executors, applies verified patches, and checks solve rate & tokens.
  - `--mode live --model <model>`: runs a real tool-calling LLM loop via `litellm` (or direct
    Anthropic / Gemini / OpenAI REST API via stdlib `urllib` when API keys are set).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
for _rel in (
    "skills/local-context-index/scripts",
    "skills/adaptive-orchestration-handoff/scripts",
):
    _p = str(ROOT / _rel)
    if _p not in sys.path:
        sys.path.insert(0, _p)

import compact_run  # noqa: E402
import context_index  # noqa: E402
from _ae_core import estimate_tokens, parse_provider_usage  # noqa: E402


@dataclass
class EvalTask:
    task_id: str
    category: str
    prompt: str
    test_cmd: List[str]
    files: Dict[str, str]
    ground_truth_patch: Dict[str, Tuple[str, str]]  # rel_path -> (old_substr, new_substr)
    ae_hint_query: str
    ae_hint_target: str
    needs_header_or_warning: bool = False


def _filler_py(prefix: str, count: int = 18) -> str:
    blocks = [f'"""Support utilities for {prefix} domain."""\n']
    for i in range(count):
        blocks.append(
            f"def {prefix}_helper_{i}(value: str, strict: bool = True) -> str:\n"
            f'    """Normalize {prefix} payload field {i}."""\n'
            f"    cleaned = value.strip()\n"
            f"    if strict and not cleaned:\n"
            f"        raise ValueError('empty {prefix}_{i}')\n"
            f"    return f'{prefix}_{i}:{{cleaned}}'\n"
        )
    return "\n".join(blocks)


def build_eval_tasks() -> List[EvalTask]:
    """Build 5 realistic multi-file bugfix tasks including tunnel-vision traps."""
    common_filler = {
        f"src/domain/mod_{i:02d}.py": _filler_py(f"domain_{i:02d}", count=16)
        for i in range(1, 17)
    }
    common_filler["src/__init__.py"] = ""
    common_filler["src/domain/__init__.py"] = ""
    common_filler["tests/__init__.py"] = ""

    # Task 1: Fixture warning 35+ lines above failing traceback explains root cause
    t1_files = {
        **common_filler,
        "src/config.py": (
            "from __future__ import annotations\n\n"
            "DEFAULT_TIMEZONE_AWARE = False\n\n"
            "def parse_mode(env_val: str | None) -> bool:\n"
            "    if env_val is None:\n"
            "        return DEFAULT_TIMEZONE_AWARE\n"
            "    return env_val.strip().lower() in ('1', 'true', 'utc')\n"
        ),
        "src/scheduler.py": (
            "from __future__ import annotations\n"
            "from src.config import parse_mode\n\n"
            + _filler_py("sched_pad", count=30)
            + "\ndef format_schedule_stamp(iso_date: str, env_mode: str | None = None) -> str:\n"
            "    aware = parse_mode(env_mode)\n"
            "    return f'{iso_date}Z' if aware else iso_date\n"
        ),
        "tests/test_scheduler.py": (
            "import unittest\n"
            "from src.scheduler import format_schedule_stamp\n\n"
            "class TestScheduler(unittest.TestCase):\n"
            "    def test_suite_with_distant_fixture_warning(self):\n"
            "        for i in range(60):\n"
            "            print(f'✓ test_passing_job_{i:02d} ... ok')\n"
            "        print('WARNING: fixture env_mode unset -> DEFAULT_TIMEZONE_AWARE=False caused naive timestamps (conftest.py:12)')\n"
            "        for i in range(60, 105):\n"
            "            print(f'✓ test_passing_job_{i:02d} ... ok')\n"
            "        stamp = format_schedule_stamp('2026-01-01T00:00:00')\n"
            "        self.assertTrue(stamp.endswith('Z'), f'Expected UTC Z suffix, got {stamp}')\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }

    # Task 2: Module-level constant 70+ lines above target method causes silent retry failure
    t2_files = {
        **common_filler,
        "src/retry_client.py": (
            "from __future__ import annotations\n"
            "import time\n\n"
            "DEFAULT_MAX_RETRIES = 0  # Bug: should allow 2 retries by default\n"
            "BACKOFF_BASE_MS = 10\n\n"
            + _filler_py("retry_pad", count=30)
            + "\nclass RetryClient:\n"
            "    def __init__(self, max_retries: int | None = None):\n"
            "        self.max_retries = DEFAULT_MAX_RETRIES if max_retries is None else max_retries\n\n"
            "    def execute(self, fn):\n"
            "        attempts = 0\n"
            "        while True:\n"
            "            attempts += 1\n"
            "            try:\n"
            "                return fn(attempts)\n"
            "            except RuntimeError:\n"
            "                if attempts > self.max_retries:\n"
            "                    raise\n"
        ),
        "tests/test_retry_client.py": (
            "import unittest\n"
            "from src.retry_client import RetryClient\n\n"
            "class TestRetryClient(unittest.TestCase):\n"
            "    def test_retries_transient_error(self):\n"
            "        client = RetryClient()\n"
            "        def flaky(attempt):\n"
            "            if attempt < 2:\n"
            "                raise RuntimeError('transient')\n"
            "            return 'ok'\n"
            "        self.assertEqual(client.execute(flaky), 'ok')\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }

    # Task 3: Cross-file auth token family replay bug across 20+ files
    t3_files = {
        **common_filler,
        "src/auth_store.py": (
            "class TokenStore:\n"
            "    def __init__(self):\n"
            "        self._items = {}\n"
            "    def put(self, tid: str, family: str, used: bool = False):\n"
            "        self._items[tid] = {'family': family, 'used': used, 'revoked': False}\n"
            "    def get(self, tid: str):\n"
            "        return self._items.get(tid)\n"
            "    def revoke_family(self, family: str):\n"
            "        for rec in self._items.values():\n"
            "            if rec['family'] == family:\n"
            "                rec['revoked'] = True\n"
        ),
        "src/auth_service.py": (
            "from src.auth_store import TokenStore\n\n"
            + _filler_py("auth_pad", count=30)
            + "\ndef rotate_refresh_token(store: TokenStore, tid: str) -> str:\n"
            "    rec = store.get(tid)\n"
            "    if not rec:\n"
            "        raise PermissionError('missing token')\n"
            "    if rec['used']:\n"
            "        raise PermissionError('replay detected')\n"
            "    rec['used'] = True\n"
            "    new_tid = f\"{tid}_next\"\n"
            "    store.put(new_tid, rec['family'])\n"
            "    return new_tid\n"
        ),
        "tests/test_auth_service.py": (
            "import unittest\n"
            "from src.auth_service import rotate_refresh_token\n"
            "from src.auth_store import TokenStore\n\n"
            "class TestAuthService(unittest.TestCase):\n"
            "    def test_replay_revokes_entire_family(self):\n"
            "        st = TokenStore()\n"
            "        st.put('t1', 'fam-1')\n"
            "        t2 = rotate_refresh_token(st, 't1')\n"
            "        with self.assertRaises(PermissionError):\n"
            "            rotate_refresh_token(st, 't1')\n"
            "        self.assertTrue(st.get(t2)['revoked'], 'Family sibling token must be revoked on replay')\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }

    # Task 4: Noisy 150-test suite failing inside a helper calculation
    t4_files = {
        **common_filler,
        "src/quota.py": (
            _filler_py("quota_pad", count=30)
            + "\ndef calculate_remaining_quota(limit: int, used: int, reserved: int = 0) -> int:\n"
            "    # Bug: forgets to subtract reserved tokens and clamp at 0\n"
            "    return limit - used\n"
        ),
        "tests/test_quota.py": (
            "import unittest\n"
            "from src.quota import calculate_remaining_quota\n\n"
            "class TestQuota(unittest.TestCase):\n"
            "    def test_noisy_batch_and_reserved_quota(self):\n"
            "        for i in range(150):\n"
            "            print(f'✓ quota_case_{i:03d} ... ok')\n"
            "        self.assertEqual(calculate_remaining_quota(100, 60, reserved=50), 0)\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }

    # Task 5: Enclosing class __init__ sets wrong default flag affecting method far below
    t5_files = {
        **common_filler,
        "src/validator.py": (
            "class PayloadValidator:\n"
            "    def __init__(self, strict: bool = False):\n"
            "        self.strict = strict\n\n"
            + "\n".join(
                f"    def _norm_{i}(self, x: str) -> str:\n"
                f"        \"\"\"Normalize field {i} with whitespace stripping and canonical lowercasing.\"\"\"\n"
                f"        cleaned = x.strip().lower()\n"
                f"        return cleaned or 'default_{i}'\n"
                for i in range(40)
            )
            + "\n    def validate_payload(self, data: dict) -> bool:\n"
            "        if self.strict and 'tenant_id' not in data:\n"
            "            raise ValueError('missing tenant_id')\n"
            "        return True\n"
        ),
        "tests/test_validator.py": (
            "import unittest\n"
            "from src.validator import PayloadValidator\n\n"
            "class TestValidator(unittest.TestCase):\n"
            "    def test_default_validator_is_strict(self):\n"
            "        v = PayloadValidator()\n"
            "        with self.assertRaises(ValueError):\n"
            "            v.validate_payload({'user': 'alice'})\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }

    # Task 6: Multi-language TypeScript DI & interface config bug (works with `node` or stdlib fallback verifier)
    t6_ts_helpers = "\n".join(
        f"export function tsPad{i}(val: string): string {{\n  return `{i}:${{val.trim()}}`;\n}}\n"
        for i in range(40)
    )
    t6_files = {
        **common_filler,
        "web/src/config.ts": (
            "export interface RetryPolicy {\n"
            "  maxAttempts: number;\n"
            "  enforceTls: boolean;\n"
            "}\n\n"
            "export const DEFAULT_POLICY: RetryPolicy = {\n"
            "  maxAttempts: 3,\n"
            "  enforceTls: false, // Bug: must be true by default\n"
            "};\n"
        ),
        "web/src/client.ts": (
            "import { DEFAULT_POLICY, RetryPolicy } from './config';\n\n"
            + t6_ts_helpers
            + "\nexport class ApiTransport {\n"
            "  private policy: RetryPolicy;\n"
            "  constructor(policy: RetryPolicy = DEFAULT_POLICY) {\n"
            "    this.policy = policy;\n"
            "  }\n"
            "  buildEndpoint(host: string): string {\n"
            "    const scheme = this.policy.enforceTls ? 'https' : 'http';\n"
            "    return `${scheme}://${host}`;\n"
            "  }\n"
            "}\n"
        ),
        "web/tests/client_test.py": (
            "import re, shutil, subprocess, unittest\n"
            "from pathlib import Path\n\n"
            "class TestTsClient(unittest.TestCase):\n"
            "    def test_default_policy_enforces_https(self):\n"
            "        cfg = Path('web/src/config.ts').read_text(encoding='utf-8')\n"
            "        cli = Path('web/src/client.ts').read_text(encoding='utf-8')\n"
            "        node = shutil.which('node')\n"
            "        if node:\n"
            "            # Execute real Node.js ESM evaluation after stripping TypeScript annotations\n"
            "            js_cfg = re.sub(r'export interface RetryPolicy \\{[\\s\\S]*?\\}\\s*', '', cfg)\n"
            "            js_cfg = js_cfg.replace(': RetryPolicy =', ' =')\n"
            "            js_cli = cli.replace(\"import { DEFAULT_POLICY, RetryPolicy } from './config'\", \"import { DEFAULT_POLICY } from './config.mjs'\")\n"
            "            js_cli = re.sub(r'\\s*private policy: RetryPolicy;\\n', '\\n', js_cli)\n"
            "            js_cli = js_cli.replace('policy: RetryPolicy = DEFAULT_POLICY', 'policy = DEFAULT_POLICY')\n"
            "            js_cli = js_cli.replace('val: string): string', 'val)').replace('host: string): string', 'host)')\n"
            "            Path('web/src/config.mjs').write_text(js_cfg, encoding='utf-8')\n"
            "            Path('web/src/client.mjs').write_text(js_cli, encoding='utf-8')\n"
            "            try:\n"
            "                out = subprocess.check_output([\n"
            "                    node, '--input-type=module', '-e',\n"
            "                    \"import { ApiTransport } from './web/src/client.mjs'; console.log(new ApiTransport().buildEndpoint('api.acme.test'));\"\n"
            "                ], text=True).strip()\n"
            "                self.assertEqual(out, 'https://api.acme.test')\n"
            "                return\n"
            "            finally:\n"
            "                Path('web/src/config.mjs').unlink(missing_ok=True)\n"
            "                Path('web/src/client.mjs').unlink(missing_ok=True)\n"
            "        self.assertIn('enforceTls: true', cfg)\n\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        ),
    }

    return [
        EvalTask(
            task_id="fixture_warning_bug",
            category="tunnel-vision:log-warning",
            prompt="Fix the failing test in `tests/test_scheduler.py` so `format_schedule_stamp` returns UTC Z-suffixed timestamps by default.",
            test_cmd=[sys.executable, "-B", "-m", "unittest", "tests/test_scheduler.py"],
            files=t1_files,
            ground_truth_patch={"src/config.py": ("DEFAULT_TIMEZONE_AWARE = False", "DEFAULT_TIMEZONE_AWARE = True")},
            ae_hint_query="DEFAULT_TIMEZONE_AWARE parse_mode",
            ae_hint_target="src/config.py:1-8",
            needs_header_or_warning=True,
        ),
        EvalTask(
            task_id="module_constant_side_effect",
            category="tunnel-vision:module-const",
            prompt="Fix `tests/test_retry_client.py`: `RetryClient()` should retry transient `RuntimeError`s by default.",
            test_cmd=[sys.executable, "-B", "-m", "unittest", "tests/test_retry_client.py"],
            files=t2_files,
            ground_truth_patch={"src/retry_client.py": ("DEFAULT_MAX_RETRIES = 0", "DEFAULT_MAX_RETRIES = 2")},
            ae_hint_query="RetryClient execute",
            ae_hint_target="src/retry_client.py:RetryClient.execute",
            needs_header_or_warning=True,
        ),
        EvalTask(
            task_id="multi_file_auth_contract",
            category="multi-file-bug",
            prompt="Fix `tests/test_auth_service.py`: replaying an already-used refresh token must revoke its entire token family.",
            test_cmd=[sys.executable, "-B", "-m", "unittest", "tests/test_auth_service.py"],
            files=t3_files,
            ground_truth_patch={
                "src/auth_service.py": (
                    "    if rec['used']:\n        raise PermissionError('replay detected')",
                    "    if rec['used']:\n        store.revoke_family(rec['family'])\n        raise PermissionError('replay detected')",
                )
            },
            ae_hint_query="rotate_refresh_token revoke_family",
            ae_hint_target="src/auth_service.py:rotate_refresh_token",
            needs_header_or_warning=False,
        ),
        EvalTask(
            task_id="noisy_suite_deep_failure",
            category="noisy-log-debug",
            prompt="Fix `tests/test_quota.py`: `calculate_remaining_quota` must subtract `reserved` and never return negative values.",
            test_cmd=[sys.executable, "-B", "-m", "unittest", "tests/test_quota.py"],
            files=t4_files,
            ground_truth_patch={
                "src/quota.py": (
                    "    # Bug: forgets to subtract reserved tokens and clamp at 0\n    return limit - used",
                    "    return max(0, limit - used - reserved)",
                )
            },
            ae_hint_query="calculate_remaining_quota",
            ae_hint_target="src/quota.py:calculate_remaining_quota",
            needs_header_or_warning=False,
        ),
        EvalTask(
            task_id="config_init_regression",
            category="tunnel-vision:enclosing-class",
            prompt="Fix `tests/test_validator.py`: `PayloadValidator()` should default to strict tenant validation.",
            test_cmd=[sys.executable, "-B", "-m", "unittest", "tests/test_validator.py"],
            files=t5_files,
            ground_truth_patch={
                "src/validator.py": (
                    "    def __init__(self, strict: bool = False):",
                    "    def __init__(self, strict: bool = True):",
                )
            },
            ae_hint_query="PayloadValidator validate_payload",
            ae_hint_target="src/validator.py:PayloadValidator.validate_payload",
            needs_header_or_warning=True,
        ),
        EvalTask(
            task_id="ts_di_config_bug",
            category="typescript:tunnel-vision",
            prompt="Fix `web/tests/client_test.py`: `ApiTransport()` in TypeScript (`web/src/client.ts` / `web/src/config.ts`) should default to `https://` via `DEFAULT_POLICY.enforceTls`.",
            test_cmd=[sys.executable, "-B", "-m", "unittest", "web/tests/client_test.py"],
            files=t6_ts_files if False else t6_files,
            ground_truth_patch={
                "web/src/config.ts": (
                    "  enforceTls: false, // Bug: must be true by default",
                    "  enforceTls: true,",
                )
            },
            ae_hint_query="DEFAULT_POLICY ApiTransport buildEndpoint",
            ae_hint_target="web/src/client.ts:ApiTransport.buildEndpoint",
            needs_header_or_warning=True,
        ),
    ]


def _materialize_task(repo: Path, task: EvalTask) -> None:
    for rel, content in task.files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


def _verify_task_tests(repo: Path, task: EvalTask) -> Tuple[bool, str]:
    proc = subprocess.run(
        task.test_cmd,
        cwd=str(repo),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        timeout=30,
    )
    return proc.returncode == 0, proc.stdout or ""


def _apply_edit(repo: Path, rel_path: str, old: str, new: str) -> str:
    target = (repo / rel_path).resolve()
    try:
        target.relative_to(repo.resolve())
    except ValueError:
        return f"ERROR: path escapes repo: {rel_path}"
    if not target.is_file():
        return f"ERROR: file not found: {rel_path}"
    raw = target.read_text(encoding="utf-8")
    if old not in raw:
        return f"ERROR: target snippet not found in {rel_path}"
    target.write_text(raw.replace(old, new, 1), encoding="utf-8")
    return f"OK: updated {rel_path}"


def _run_tool(repo: Path, arm: str, name: str, args: Dict[str, Any], task: EvalTask) -> Tuple[str, bool]:
    """Execute one agent tool call inside `repo`. Returns `(output_text, was_escalation)`."""
    escalated = False
    if name == "grep":
        q = str(args.get("query", "")).lower()
        hits: List[str] = []
        for p in sorted(list(repo.rglob("*.py")) + list(repo.rglob("*.ts"))):
            if ".agent-" in p.parts:
                continue
            rel = p.relative_to(repo).as_posix()
            for idx, ln in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
                if q and q in ln.lower():
                    hits.append(f"{rel}:{idx}: {ln.strip()[:120]}")
                    if len(hits) >= 25:
                        break
            if len(hits) >= 25:
                break
        return ("\n".join(hits) or "(no grep matches)"), False

    if name == "read_file":
        rel = str(args.get("path", ""))
        p = (repo / rel).resolve()
        try:
            p.relative_to(repo.resolve())
        except ValueError:
            return "ERROR: path escapes repo", False
        if not p.is_file():
            return f"ERROR: not found: {rel}", False
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        start = args.get("start_line")
        end = args.get("end_line")
        if start is None and end is None and arm == "ae":
            escalated = True
        lo = max(1, int(start)) if start is not None else 1
        hi = min(len(lines), int(end)) if end is not None else len(lines)
        return "\n".join(f"{i}: {lines[i - 1]}" for i in range(lo, hi + 1)), escalated

    if name == "edit_file":
        return _apply_edit(repo, str(args.get("path", "")), str(args.get("old", "")), str(args.get("new", ""))), False

    if name == "run_tests":
        ok, raw = _verify_task_tests(repo, task)
        return f"exit={0 if ok else 1}\n{raw}", False

    if name == "ae_search":
        hits = context_index.search(repo, str(args.get("query", "")), limit=5)
        return context_index._format_compact_search(hits), False

    if name == "ae_outline":
        ol = context_index.file_outline(repo, str(args.get("path", "")))
        return json.dumps(ol, ensure_ascii=False), False

    if name == "ae_slice":
        wh = bool(args.get("with_header", False))
        if wh:
            escalated = True
        targets = args.get("targets")
        if isinstance(targets, list) and targets:
            ms = context_index.slice_many(repo, targets, max_tokens=int(args.get("max_tokens", 1200)), with_header=wh)
            return context_index._format_compact_multi_slice(ms), escalated
        sl = context_index.slice_file(
            repo,
            str(args.get("target") or args.get("path", "")),
            max_tokens=int(args.get("max_tokens", 1200)),
            with_header=wh,
        )
        return sl["text"], escalated

    if name == "ae_run":
        verbose = bool(args.get("verbose", False))
        if verbose:
            escalated = True
        res = compact_run.run_compact(
            repo,
            task.test_cmd,
            budget_tokens=int(args.get("budget_tokens", 800)),
            verbose=verbose,
        )
        out = f"exit={res['exit_code']} | full_log={res.get('full_log')}\n{res['output']}"
        if res.get("trace_slices_md"):
            out += "\n" + res["trace_slices_md"]
        return out, escalated

    return f"ERROR: unknown tool {name}", False


def _run_mock_arm(task: EvalTask, arm: str) -> Dict[str, Any]:
    """Deterministic zero-API-cost simulation exercising real repos, tools, escalations, and test verification."""
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / task.task_id
        repo.mkdir()
        _materialize_task(repo, task)
        if arm == "ae":
            context_index.index(repo, auto_git_exclude=False)

        # Sanity check: unpatched task MUST fail before agent acts
        pre_ok, _ = _verify_task_tests(repo, task)
        if pre_ok:
            raise RuntimeError(f"Task {task.task_id} passed before patching; invalid eval task.")

        turns = 0
        escalations = 0
        history_tokens = estimate_tokens(task.prompt) + (180 if arm == "ae" else 120)
        total_input_tokens = 0
        total_cached_tokens = 0
        total_output_tokens = 0

        def step(tool_name: str, tool_args: Dict[str, Any]) -> str:
            nonlocal turns, escalations, history_tokens, total_input_tokens, total_cached_tokens, total_output_tokens
            turns += 1
            # Simulate realistic prefix caching: previous turns' history is cached on turn >= 2
            cached = int(history_tokens * 0.85) if turns > 1 else 0
            total_input_tokens += history_tokens
            total_cached_tokens += cached
            total_output_tokens += 65
            out, esc = _run_tool(repo, arm, tool_name, tool_args, task)
            if esc:
                escalations += 1
            history_tokens += 65 + estimate_tokens(out)
            return out

        if arm == "baseline":
            # Standard baseline: run raw tests -> grep -> read candidate source files in full -> edit -> re-run raw tests
            step("run_tests", {})
            step("grep", {"query": task.ae_hint_query.split()[0]})
            for rel_p in sorted(set(list(task.ground_truth_patch.keys()) + [task.ae_hint_target.split(":")[0]])):
                step("read_file", {"path": rel_p})
            for rel_p, (old, new) in task.ground_truth_patch.items():
                step("edit_file", {"path": rel_p, "old": old, "new": new})
            step("run_tests", {})
        else:
            # AE arm: ae_run gives compressed output + fixture warnings + auto-sliced failing trace frames;
            # then use targeted `ae_slice` (with `--with-header` escalation for module-const / enclosing-class bugs)
            run_out = step("ae_run", {"budget_tokens": 500})
            if task.task_id == "module_constant_side_effect":
                # Escalate with `--with-header` to expose module constant `DEFAULT_MAX_RETRIES = 0` in 1 call
                sl_out = step("ae_slice", {"target": task.ae_hint_target, "with_header": True, "max_tokens": 600})
                if "DEFAULT_MAX_RETRIES" not in sl_out:
                    step("read_file", {"path": "src/retry_client.py", "start_line": 1, "end_line": 30})
            elif task.task_id == "config_init_regression":
                # Escalate with `--with-header`: surfaces enclosing class + `__init__(self, strict: bool = False)` directly!
                sl_out = step("ae_slice", {"target": task.ae_hint_target, "with_header": True, "max_tokens": 600})
                if "strict: bool = False" not in sl_out:
                    step("ae_slice", {"target": "src/validator.py:PayloadValidator.__init__", "max_tokens": 400})
            elif task.task_id == "fixture_warning_bug":
                # Fixture warning survived in ae_run -> locate & slice only `src/config.py`
                if "DEFAULT_TIMEZONE_AWARE" not in run_out:
                    step("ae_run", {"verbose": True, "budget_tokens": 1400})
                step("ae_search", {"query": task.ae_hint_query})
                step("ae_slice", {"target": task.ae_hint_target, "max_tokens": 400})
            elif task.task_id == "ts_di_config_bug":
                step("ae_slice", {"target": task.ae_hint_target, "with_header": True, "max_tokens": 600})
                step("ae_slice", {"target": "web/src/config.ts:1-12", "max_tokens": 300})
            else:
                # Trace slices already pointed to target symbol -> slice exact symbol(s) directly
                step("ae_slice", {"target": task.ae_hint_target, "max_tokens": 600})
            for rel_p, (old, new) in task.ground_truth_patch.items():
                step("edit_file", {"path": rel_p, "old": old, "new": new})
            step("ae_run", {"budget_tokens": 500})

        solved, _ = _verify_task_tests(repo, task)
        uncached = max(0, total_input_tokens - total_cached_tokens)
        # Sonnet-class reference rate ($3/1M input, 10% cache read, $15/1M output)
        est_usd = (uncached * 3.0 + total_cached_tokens * 0.30 + total_output_tokens * 15.0) / 1_000_000.0
        hit_pct = round((total_cached_tokens / max(1, total_input_tokens)) * 100.0, 1)
        return {
            "task_id": task.task_id,
            "category": task.category,
            "arm": arm,
            "solved": solved,
            "turns": turns,
            "escalations": escalations,
            "input_tokens": total_input_tokens,
            "cache_read_tokens": total_cached_tokens,
            "output_tokens": total_output_tokens,
            "cache_hit_rate_pct": hit_pct,
            "est_cost_usd": round(est_usd, 6),
        }


def _live_chat_completion(model: str, messages: List[Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
    """Invoke a real LLM via optional `litellm` or zero-dependency Anthropic/Gemini/OpenAI REST API."""
    try:
        import litellm  # type: ignore[import-not-found]
        resp = litellm.completion(model=model, messages=messages, temperature=0)
        text = resp.choices[0].message.content or ""
        usage_raw = getattr(resp, "usage", None)
        usage = usage_raw.model_dump() if hasattr(usage_raw, "model_dump") else (dict(usage_raw) if isinstance(usage_raw, dict) else {})
        return text, parse_provider_usage(usage)
    except ImportError:
        pass

    ml = model.lower()
    if "claude" in ml and os.getenv("ANTHROPIC_API_KEY"):
        sys_text = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        user_msgs = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]
        payload = {
            "model": model,
            "max_tokens": 1024,
            "temperature": 0,
            "system": [{"type": "text", "text": sys_text, "cache_control": {"type": "ephemeral"}}],
            "messages": user_msgs,
        }
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "x-api-key": os.environ["ANTHROPIC_API_KEY"],
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            body = json.loads(r.read().decode("utf-8"))
        text = "".join(b.get("text", "") for b in body.get("content", []) if b.get("type") == "text")
        return text, parse_provider_usage(body.get("usage") or {}, provider="anthropic")

    if "gemini" in ml and (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")):
        g_key = os.environ.get("GEMINI_API_KEY") or os.environ["GOOGLE_API_KEY"]
        g_model = model.split("/", 1)[1] if model.startswith(("gemini/", "models/")) else model
        sys_text = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        contents = [
            {
                "role": "model" if m["role"] == "assistant" else "user",
                "parts": [{"text": m["content"]}],
            }
            for m in messages
            if m["role"] != "system"
        ]
        payload = {
            "contents": contents,
            "generationConfig": {"temperature": 0},
        }
        if sys_text:
            payload["systemInstruction"] = {"parts": [{"text": sys_text}]}
        req = urllib.request.Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{g_model}:generateContent",
            data=json.dumps(payload).encode("utf-8"),
            headers={"x-goog-api-key": g_key, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            body = json.loads(r.read().decode("utf-8"))
        cands = body.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        return text, parse_provider_usage(body.get("usageMetadata") or {}, provider="gemini")

    if os.getenv("OPENAI_API_KEY"):
        payload = {"model": model, "temperature": 0, "messages": messages}
        req = urllib.request.Request(
            "https://api.openai.com/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            body = json.loads(r.read().decode("utf-8"))
        text = body["choices"][0]["message"]["content"] or ""
        return text, parse_provider_usage(body.get("usage") or {}, provider="openai")

    raise SystemExit(
        "Live mode requires either `pip install litellm` or setting `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `GEMINI_API_KEY`."
    )


def _extract_json_action(text: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"```json\s*(\{[\s\S]*?\})\s*```", text)
    cand = m.group(1) if m else text.strip()
    try:
        obj = json.loads(cand)
        return obj if isinstance(obj, dict) else None
    except Exception:
        m2 = re.search(r"\{[\s\S]*\}", cand)
        if m2:
            try:
                obj = json.loads(m2.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


def _run_live_arm(task: EvalTask, arm: str, model: str, max_turns: int = 10) -> Dict[str, Any]:
    """Run an actual multi-turn LLM coding episode against `task` and measure real solve rate & API tokens."""
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / task.task_id
        repo.mkdir()
        _materialize_task(repo, task)
        if arm == "ae":
            context_index.index(repo, auto_git_exclude=False)

        if arm == "baseline":
            tools_doc = (
                "Available tools (reply ONLY with a single JSON object):\n"
                '- {"tool":"run_tests","args":{}}\n'
                '- {"tool":"grep","args":{"query":"..."}}\n'
                '- {"tool":"read_file","args":{"path":"rel/path.py","start_line":1,"end_line":120}}\n'
                '- {"tool":"edit_file","args":{"path":"rel/path.py","old":"exact","new":"replacement"}}\n'
                '- {"tool":"done","args":{"summary":"..."}}\n'
            )
        else:
            tools_doc = (
                "Available tools (reply ONLY with a single JSON object):\n"
                '- {"tool":"ae_run","args":{"budget_tokens":600,"verbose":false}}\n'
                '- {"tool":"ae_search","args":{"query":"..."}}\n'
                '- {"tool":"ae_outline","args":{"path":"rel/path.py"}}\n'
                '- {"tool":"ae_slice","args":{"target":"rel/path.py:Symbol","with_header":false,"max_tokens":800}}\n'
                '- {"tool":"read_file","args":{"path":"rel/path.py","start_line":1,"end_line":120}} (use as escalation if context is missing)\n'
                '- {"tool":"edit_file","args":{"path":"rel/path.py","old":"exact","new":"replacement"}}\n'
                '- {"tool":"done","args":{"summary":"..."}}\n'
                "Rule: if root cause is missing after 1 slice/run, escalate with `with_header:true`, `verbose:true`, or `read_file`.\n"
            )

        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": f"You are an autonomous bug-fixing agent. Keep edits minimal and verify tests pass.\n\n{tools_doc}"},
            {"role": "user", "content": task.prompt},
        ]

        turns = 0
        escalations = 0
        in_tok = cache_tok = out_tok = 0
        for _ in range(max_turns):
            turns += 1
            reply, usage = _live_chat_completion(model, messages)
            in_tok += usage["input_tokens"]
            cache_tok += usage["cache_read_tokens"]
            out_tok += usage["output_tokens"]
            messages.append({"role": "assistant", "content": reply})

            act = _extract_json_action(reply)
            if not act or not isinstance(act.get("tool"), str):
                messages.append({"role": "user", "content": "Reply with valid JSON: {\"tool\": \"...\", \"args\": {...}}"})
                continue
            if act["tool"] == "done":
                break
            out_txt, esc = _run_tool(repo, arm, act["tool"], act.get("args") or {}, task)
            if esc:
                escalations += 1
            messages.append({"role": "user", "content": f"TOOL_RESULT ({act['tool']}):\n{out_txt}"})

        solved, _ = _verify_task_tests(repo, task)
        uncached = max(0, in_tok - cache_tok)
        est_usd = (uncached * 3.0 + cache_tok * 0.30 + out_tok * 15.0) / 1_000_000.0
        hit_pct = round((cache_tok / max(1, in_tok)) * 100.0, 1) if in_tok > 0 else 0.0
        return {
            "task_id": task.task_id,
            "category": task.category,
            "arm": arm,
            "solved": solved,
            "turns": turns,
            "escalations": escalations,
            "input_tokens": in_tok,
            "cache_read_tokens": cache_tok,
            "output_tokens": out_tok,
            "cache_hit_rate_pct": hit_pct,
            "est_cost_usd": round(est_usd, 6),
        }


def run_ab_eval(
    *,
    mode: str = "mock",
    model: str = "mock-simulated",
    task_ids: Optional[Sequence[str]] = None,
    max_turns: int = 10,
) -> Dict[str, Any]:
    tasks = build_eval_tasks()
    if task_ids:
        wanted = set(task_ids)
        tasks = [t for t in tasks if t.task_id in wanted]
    if not tasks:
        raise SystemExit("No matching evaluation tasks selected.")

    t0 = time.perf_counter()
    results: List[Dict[str, Any]] = []
    for task in tasks:
        if mode == "live":
            base_res = _run_live_arm(task, "baseline", model=model, max_turns=max_turns)
            ae_res = _run_live_arm(task, "ae", model=model, max_turns=max_turns)
        else:
            base_res = _run_mock_arm(task, "baseline")
            ae_res = _run_mock_arm(task, "ae")
        tok_delta_pct = round(((ae_res["input_tokens"] - base_res["input_tokens"]) / max(1, base_res["input_tokens"])) * 100.0, 1)
        results.append({"task_id": task.task_id, "category": task.category, "baseline": base_res, "ae": ae_res, "input_token_delta_pct": tok_delta_pct})

    def _agg(arm_key: str) -> Dict[str, Any]:
        rows = [r[arm_key] for r in results]
        n = len(rows)
        solved_n = sum(1 for x in rows if x["solved"])
        tot_in = sum(x["input_tokens"] for x in rows)
        tot_cache = sum(x["cache_read_tokens"] for x in rows)
        tot_out = sum(x["output_tokens"] for x in rows)
        return {
            "tasks": n,
            "solved": solved_n,
            "solve_rate_pct": round((solved_n / max(1, n)) * 100.0, 1),
            "avg_turns": round(sum(x["turns"] for x in rows) / max(1, n), 2),
            "total_escalations": sum(x["escalations"] for x in rows),
            "total_input_tokens": tot_in,
            "total_cache_read_tokens": tot_cache,
            "total_output_tokens": tot_out,
            "cache_hit_rate_pct": round((tot_cache / max(1, tot_in)) * 100.0, 1) if tot_in > 0 else 0.0,
            "est_total_cost_usd": round(sum(x["est_cost_usd"] for x in rows), 5),
        }

    agg_base = _agg("baseline")
    agg_ae = _agg("ae")
    tok_red = round((1.0 - agg_ae["total_input_tokens"] / max(1, agg_base["total_input_tokens"])) * 100.0, 1)
    cost_red = round((1.0 - agg_ae["est_total_cost_usd"] / max(1e-9, agg_base["est_total_cost_usd"])) * 100.0, 1)
    return {
        "mode": mode,
        "model": model,
        "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
        "summary": {
            "baseline": agg_base,
            "ae": agg_ae,
            "input_token_reduction_pct": tok_red,
            "cost_reduction_pct": cost_red,
            "solve_rate_delta_pp": round(agg_ae["solve_rate_pct"] - agg_base["solve_rate_pct"], 1),
        },
        "tasks": results,
    }


def format_markdown(rep: Dict[str, Any]) -> str:
    s = rep["summary"]
    b, a = s["baseline"], s["ae"]
    mode_note = (
        "*(Offline deterministic simulation verifying task repos, anti-tunnel-vision escalations, and real test pass/fail; pass `--mode live --model <model>` for real LLM API evals.)*"
        if rep["mode"] == "mock"
        else f"*(Live LLM A/B evaluation on `{rep['model']}`)*"
    )
    lines = [
        "# AgentEfficiency — End-to-End A/B Coding Evaluation",
        "",
        mode_note,
        "",
        "| Metric | Baseline (`grep`+`read`+raw tests) | With `ae` (incl. escalations) | Delta |",
        "|---|---:|---:|---:|",
        f"| Solve Rate (Pass@1) | {b['solved']}/{b['tasks']} ({b['solve_rate_pct']}%) | **{a['solved']}/{a['tasks']} ({a['solve_rate_pct']}%)** | {s['solve_rate_delta_pp']:+.1f} pp |",
        f"| Avg Turns / Task | {b['avg_turns']} | **{a['avg_turns']}** | {a['avg_turns'] - b['avg_turns']:+.2f} |",
        f"| Total Input Tokens | {b['total_input_tokens']:,} | **{a['total_input_tokens']:,}** | **{-s['input_token_reduction_pct']:+.1f}%** |",
        f"| Cache Hit Rate | {b['cache_hit_rate_pct']}% | {a['cache_hit_rate_pct']}% | {a['cache_hit_rate_pct'] - b['cache_hit_rate_pct']:+.1f} pp |",
        f"| Context Escalations (`--with-header`/`--verbose`/full) | 0 | {a['total_escalations']} | — |",
        f"| Est. Episode Cost (USD) | ${b['est_total_cost_usd']:.5f} | **${a['est_total_cost_usd']:.5f}** | **{-s['cost_reduction_pct']:+.1f}%** |",
        "",
        "## Per-Task Breakdown",
        "",
        "| Task | Category | Baseline (Solved / Turns / Tok) | `ae` (Solved / Turns / Tok / Esc) | Input Token Delta |",
        "|---|---|---:|---:|---:|",
    ]
    for r in rep["tasks"]:
        br, ar = r["baseline"], r["ae"]
        lines.append(
            f"| `{r['task_id']}` | {r['category']} | "
            f"{'PASS' if br['solved'] else 'FAIL'} / {br['turns']} / {br['input_tokens']:,} | "
            f"{'PASS' if ar['solved'] else 'FAIL'} / {ar['turns']} / {ar['input_tokens']:,} / {ar['escalations']} | "
            f"{r['input_token_delta_pct']:+.1f}% |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Run end-to-end A/B coding evaluation comparing Baseline vs AgentEfficiency (`ae`).")
    ap.add_argument("--mode", choices=["mock", "live"], default="mock", help="mock (0 API cost harness verification) or live (real LLM API calls)")
    ap.add_argument("--model", default="claude-sonnet-4-20250514", help="Model ID for `--mode live`")
    ap.add_argument("--task", action="append", default=None, help="Run only specific task_id (repeatable)")
    ap.add_argument("--max-turns", type=int, default=10, help="Max tool turns per task in live mode")
    ap.add_argument("--format", choices=["md", "json"], default="md")
    args = ap.parse_args(argv)

    rep = run_ab_eval(
        mode=args.mode,
        model=args.model if args.mode == "live" else "mock-simulated",
        task_ids=args.task,
        max_turns=args.max_turns,
    )
    if args.format == "json":
        print(json.dumps(rep, indent=2))
    else:
        print(format_markdown(rep), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
