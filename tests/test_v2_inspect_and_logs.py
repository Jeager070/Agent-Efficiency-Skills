#!/usr/bin/env python3
"""v2.0 Phase 4 tests: 1-Turn `ae_inspect` and universal build/compiler log compression."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CTX_SCRIPTS = ROOT / "skills" / "local-context-index" / "scripts"
MCP_DIR = ROOT / "mcp"
for p in (str(CTX_SCRIPTS), str(MCP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import compact_run  # noqa: E402
import idx_slice  # noqa: E402
import server  # noqa: E402


class TestV2InspectAndLogs(unittest.TestCase):
    def test_ae_inspect_budget_and_output_structure(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "engine").mkdir()
            (repo / "engine" / "renderer.py").write_text(
                "def init_vulkan_swapchain(width: int, height: int) -> dict:\n"
                "    # Configures Vulkan swapchain extent and image format\n"
                "    return {'width': width, 'height': height}\n\n"
                + ("\n".join(f"def helper_padding_{i}() -> int:\n    return {i}" for i in range(40))),
                encoding="utf-8",
            )
            res = idx_slice.inspect_query(repo, "vulkan swapchain", max_tokens=600)
            rendered = idx_slice.format_compact_inspect(res)
            self.assertLessEqual(res["tokens_used_est"], 600)
            self.assertIn("engine/renderer.py", rendered)
            self.assertIn("Outlines", rendered)
            self.assertIn("init_vulkan_swapchain", rendered)
            self.assertGreaterEqual(len(res["slices"]), 1)

    def test_mcp_core_profile_includes_ae_inspect_under_850_tokens(self):
        r_core = json.loads(
            subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "ae_cli.py"), "mcp", "--profile", "core", "--list-tools"],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        )
        self.assertIn("ae_inspect", r_core["tools"])
        self.assertLess(r_core["schema_tokens_est"], 850)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "app.py").write_text("def verifyAuthToken(tok: str) -> bool:\n    return len(tok) > 3\n", encoding="utf-8")
            out = server._call_tool("ae_inspect", {"repo": str(repo), "query": "verifyAuthToken", "max_tokens": 500})
            self.assertEqual(out["hits"][0]["path"], "app.py")
            self.assertIn("verifyAuthToken", out["slices"][0]["text"])

    def test_compiler_and_pytest_log_compression(self):
        # 1. C++/Clang/Ninja log with 40 duplicate warnings + 25 template backtrace lines + root error
        cpp_lines = [f"[{i}/120] Building CXX object engine/pass_{i}.cpp.o" for i in range(1, 35)]
        for i in range(1, 30):
            cpp_lines.append(f"engine/renderer.cpp:{i * 10}:5: warning: unused variable 'tmp' [-Wunused-variable]")
        cpp_lines.append("FAILED: engine/CMakeFiles/mgs.dir/shader.cpp.o")
        cpp_lines.append("engine/shader.cpp:142:17: error: no matching function for call to 'bindDescriptorSet'")
        for i in range(1, 22):
            cpp_lines.append(f"engine/shader.cpp:{200 + i}:9: note: candidate function not viable: no known conversion #{i}")
        cpp_lines.append("ninja: build stopped: subcommand failed.")
        raw_cpp = "\n".join(cpp_lines)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            res = compact_run.run_compact(
                repo,
                [sys.executable, "-c", f"import sys; sys.stdout.write({raw_cpp!r}); sys.exit(1)"],
                budget_tokens=2000,  # should be clamped to <=1200 when verbose=False
                include_trace_slices=False,
            )
            self.assertEqual(res["exit_code"], 1)
            self.assertLessEqual(res["compact_tokens_est"], 1200)
            self.assertTrue(res["full_log"])
            self.assertIn("engine/shader.cpp:142:17: error:", res["output"])
            self.assertIn("template/note lines collapsed", res["output"])
            self.assertIn("ninja: build stopped", res["output"])

        # 2. tsc error log
        tsc_raw = "\n".join([f"src/file_{i}.ts(10,3): error TS2322: Type 'string' is not assignable to type 'number'." for i in range(60)] + ["Found 60 errors in 60 files."])
        out_tsc, stats_tsc = compact_run.compress_command_output(tsc_raw, exit_code=2, budget_tokens=1500, verbose=False)
        self.assertLessEqual(stats_tsc["compact_tokens_est"], 1200)
        self.assertIn("error TS2322", out_tsc)
        self.assertIn("Found 60 errors", out_tsc)

        # 3. pytest failure log
        py_raw = "\n".join(["tests/test_ok.py::test_a PASSED" for _ in range(120)] + [
            "=================================== FAILURES ===================================",
            "______________________________ test_auth_refresh _______________________________",
            "tests/test_auth.py:44: AssertionError: expected 200 got 401",
            "=========================== 1 failed, 120 passed in 2.1s ===========================",
        ])
        out_py, stats_py = compact_run.compress_command_output(py_raw, exit_code=1, budget_tokens=1200, verbose=False)
        self.assertLessEqual(stats_py["compact_tokens_est"], 1200)
        self.assertIn("tests/test_auth.py:44: AssertionError", out_py)
        self.assertIn("1 failed, 120 passed", out_py)


if __name__ == "__main__":
    unittest.main()
