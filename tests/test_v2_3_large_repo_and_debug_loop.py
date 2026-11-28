#!/usr/bin/env python3
"""v2.3.0 tests: C++ parser speed, giant-file indexing/slicing, incremental fast-path, COLLATE NOCASE graph, scoped map & debug-loop delta."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CTX_SCRIPTS = ROOT / "skills" / "local-context-index" / "scripts"
MCP_DIR = ROOT / "mcp"
for p in (str(CTX_SCRIPTS), str(MCP_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import compact_run  # noqa: E402
import context_index  # noqa: E402
import idx_parsers  # noqa: E402
import server  # noqa: E402


class TestV23LargeRepoAndDebugLoop(unittest.TestCase):
    def test_c_like_parser_no_redos_on_deeply_indented_lines(self):
        # Previously `(?:\s|...)*` in _C_LIKE_TYPE_RE caused exponential backtracking on deeply indented non-class lines
        bad_lines = [(" " * 32 + f"static const float val_{i} = 1.0f;") for i in range(400)]
        bad_lines.extend([
            "class VulkanRenderer {",
            "public:",
            "    void drawFrame() {",
            "        return;",
            "    }",
            "};",
            "int renderScene(int pass) {",
            "    return pass + 1;",
            "}",
        ])
        text = "\n".join(bad_lines) + "\n"
        t0 = time.perf_counter()
        syms, _imps, _summ = idx_parsers.extract_file_metadata(text, "cpp", already_redacted=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertLess(elapsed_ms, 250.0)
        names = {s[0] for s in syms}
        self.assertIn("VulkanRenderer", names)
        self.assertIn("renderScene", names)

    def test_giant_code_file_indexed_outlined_and_sliced(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            # Build a ~550 KB C++ file (> MAX_BYTES_DEFAULT = 350 KB, < MAX_CODE_BYTES_DEFAULT = 2.5 MB)
            blocks = [
                f"int compute_block_{i}(int x) {{\n    // padding comment {'x' * 80}\n    return x + {i};\n}}\n"
                for i in range(4200)
            ]
            giant = repo / "src" / "renderer_vulkan.cpp"
            giant.write_text("\n".join(blocks), encoding="utf-8")
            self.assertGreater(giant.stat().st_size, 400_000)

            idx_res = context_index.index(repo)
            self.assertEqual(idx_res["indexed"], 1)
            self.assertGreaterEqual(idx_res["symbols"], 4000)

            # Stored content in SQLite is capped while live slice reads exact late lines from disk
            db, _ = context_index.db_open(repo, read_only=True)
            stored_len = db.execute("SELECT LENGTH(content) FROM files WHERE path='src/renderer_vulkan.cpp'").fetchone()[0]
            db.close()
            self.assertLessEqual(stored_len, 65_536)

            ol_filtered = context_index.file_outline(repo, "src/renderer_vulkan.cpp", pattern="compute_block_4199", max_tokens=400)
            self.assertEqual(len(ol_filtered["symbols"]), 1)
            self.assertEqual(ol_filtered["symbols"][0]["name"], "compute_block_4199")

            ol_capped = context_index.file_outline(repo, "src/renderer_vulkan.cpp", max_tokens=250)
            self.assertTrue(ol_capped["truncated"])
            self.assertLess(ol_capped["shown_symbols"], ol_capped["total_symbols"])

            sl = context_index.slice_file(repo, "src/renderer_vulkan.cpp:compute_block_4199", context=0)
            self.assertIn("return x + 4199;", sl["text"])

            st = context_index.status(repo, check_stale=True)
            self.assertEqual(st["stale_count"], 0)

    def test_incremental_stat_fast_path_and_single_file_edit(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "a.py").write_text("def helper_a():\n    return 1\n", encoding="utf-8")
            (repo / "b.py").write_text("from a import helper_a\ndef run_b():\n    return helper_a()\n", encoding="utf-8")
            (repo / "c.py").write_text("def c_fn():\n    return 3\n", encoding="utf-8")
            context_index.index(repo)

            # Age mtimes > 2s to exercise mtime+size fast-path cleanly
            old_ts = time.time() - 10.0
            for fn in ("a.py", "b.py", "c.py"):
                os.utime(repo / fn, (old_ts, old_ts))
            inc_noop = context_index.index(repo)
            self.assertEqual(inc_noop["changed"], 0)
            self.assertEqual(inc_noop["unchanged"], 3)

            # Edit 1 file (`b.py` switches import from `a` to `c`) -> incremental edges + calls updated!
            (repo / "b.py").write_text("from c import c_fn\ndef run_b():\n    return c_fn()\n", encoding="utf-8")
            inc_1 = context_index.index(repo)
            self.assertEqual(inc_1["changed"], 1)
            deps_b = context_index.file_deps(repo, "b.py")
            imp_paths = [i["path"] for i in deps_b["imports"]]
            self.assertIn("c.py", imp_paths)
            self.assertNotIn("a.py", imp_paths)
            cg = context_index.call_graph(repo, "c_fn", direction="callers")
            self.assertTrue(any(c["caller_symbol"] == "run_b" for c in cg["callers"]))

    def test_tests_for_and_callgraph_case_insensitive_indexed(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "pkg").mkdir()
            (repo / "tests").mkdir()
            (repo / "pkg" / "engine.py").write_text("def computeScore(x):\n    return x * 2\n", encoding="utf-8")
            (repo / "tests" / "test_engine.py").write_text(
                "from pkg.engine import computeScore\ndef test_score():\n    assert computeScore(3) == 6\n",
                encoding="utf-8",
            )
            context_index.index(repo)
            tf = context_index.find_affected_tests(repo, ["pkg/engine.py"])
            self.assertTrue(any(t["path"] == "tests/test_engine.py" for t in tf["affected_tests"]))
            cg = context_index.call_graph(repo, "COMPUTESCORE", direction="callers")
            self.assertTrue(any(c["caller_symbol"] == "test_score" for c in cg["callers"]))

    def test_monorepo_scoped_project_map(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "apps" / "web").mkdir(parents=True)
            (repo / "apps" / "api").mkdir(parents=True)
            (repo / "apps" / "web" / "page.ts").write_text("export function renderPage() { return 1; }\n", encoding="utf-8")
            (repo / "apps" / "api" / "server.ts").write_text("export function startApi() { return 2; }\n", encoding="utf-8")
            context_index.index(repo)

            scoped = server._call_tool("ae_map", {"repo": str(repo), "scope": "apps/web"})["map"]
            self.assertIn("(scope: apps/web)", scoped)
            self.assertIn("page.ts", scoped)
            self.assertNotIn("server.ts", scoped)
            self.assertIn("Fingerprint:", scoped.splitlines()[-1])

    def test_compact_run_debug_loop_delta_mode(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            py = sys.executable

            # Run 1: fails on test_a and test_b
            r1 = compact_run.run_compact(
                repo,
                [py, "-c", "print('FAILED test_a - AssertionError'); print('FAILED test_b - ValueError'); import sys; sys.exit(1)"],
                budget_tokens=400,
            )
            self.assertEqual(r1["exit_code"], 1)
            self.assertNotIn("delta", r1)

            # Ensure distinct log filename timestamp if both run within same second
            logs = list((repo / ".agent-index" / "logs").glob("*.log"))
            self.assertEqual(len(logs), 1)
            time.sleep(1.05)

            # Run 2: test_a fixed, test_b unchanged, test_c new
            r2 = compact_run.run_compact(
                repo,
                [py, "-c", "print('FAILED test_b - ValueError'); print('FAILED test_c - KeyError'); import sys; sys.exit(1)"],
                budget_tokens=400,
            )
            self.assertEqual(r2["exit_code"], 1)
            self.assertEqual(r2["delta"]["new_count"], 1)
            self.assertEqual(r2["delta"]["unchanged_count"], 1)
            self.assertEqual(r2["delta"]["fixed_count"], 1)
            self.assertIn("[delta vs prev run: +1 new, 1 unchanged, 1 fixed", r2["output"])

            time.sleep(1.05)

            # Run 3: all fixed -> exit 0 recovery banner
            r3 = compact_run.run_compact(
                repo,
                [py, "-c", "print('2 passed in 0.01s')"],
                budget_tokens=400,
            )
            self.assertEqual(r3["exit_code"], 0)
            self.assertTrue(r3["delta"]["recovered"])
            self.assertIn("all previous failures fixed", r3["output"])


if __name__ == "__main__":
    unittest.main()
