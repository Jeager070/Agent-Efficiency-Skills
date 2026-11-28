#!/usr/bin/env python3
"""v2.0 Phase 3 tests: Zero-Bloat Indexer (Schema v6 external-content FTS5 + Smart Auto-Ignore)."""
from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CTX_SCRIPTS = ROOT / "skills" / "local-context-index" / "scripts"
if str(CTX_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(CTX_SCRIPTS))

import idx_db  # noqa: E402
import idx_ignore  # noqa: E402
import idx_indexer  # noqa: E402
import idx_search  # noqa: E402


class TestV2Indexer(unittest.TestCase):
    def test_schema_v6_external_content_fts5_and_auto_vacuum(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "alpha.py").write_text(
                "def compute_vulkan_pipeline(depth: int) -> int:\n    return depth * 2\n",
                encoding="utf-8",
            )
            res = idx_indexer.index(repo, force=True)
            self.assertEqual(res["indexed"], 1)
            st = idx_db.status(repo)
            self.assertEqual(st["schema_version"], 6)
            self.assertTrue(st["fts5_enabled"])

            db_path = repo / ".agent-index" / "index.sqlite3"
            conn = sqlite3.connect(db_path)
            try:
                av = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
                self.assertEqual(av, 2)  # 2 = INCREMENTAL
                ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='files_fts'").fetchone()[0]
                self.assertIn("content='files'", ddl)
                self.assertIn("content_rowid='id'", ddl)
            finally:
                conn.close()

    def test_fts5_sync_on_update_and_delete_no_ghost_hits(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            f1 = repo / "alpha.py"
            f2 = repo / "beta.py"
            f1.write_text("def zxqQuantumFoo():\n    return 1\n", encoding="utf-8")
            f2.write_text("def wkvEphemeralBar():\n    return 2\n", encoding="utf-8")

            idx_indexer.index(repo)
            self.assertEqual(idx_search.search(repo, "zxqQuantumFoo")[0]["path"], "alpha.py")
            self.assertEqual(idx_search.search(repo, "wkvEphemeralBar")[0]["path"], "beta.py")

            # Update alpha.py and delete beta.py
            f1.write_text("def mnbVectorBaz():\n    return 3\n", encoding="utf-8")
            f2.unlink()
            res = idx_indexer.index(repo)
            self.assertEqual(res["changed"], 1)
            self.assertEqual(res["removed"], 1)

            # Old tokens must NOT return ghost hits
            self.assertEqual(idx_search.search(repo, "zxqQuantumFoo"), [])
            self.assertEqual(idx_search.search(repo, "wkvEphemeralBar"), [])
            self.assertEqual(idx_search.search(repo, "mnbVectorBaz")[0]["path"], "alpha.py")

    def test_auto_skip_large_dumps_traps_and_smaller_db_size(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            self.assertEqual(idx_ignore.MAX_BYTES_DEFAULT, 350_000)

            (repo / "src").mkdir()
            corpus_bytes = 0
            for i in range(10):
                body = f"def handler_{i}(x: int) -> int:\n" + ("    # diagnostic comment padding 0123456789abcdef\n" * 320) + f"    return x + {i}\n"
                p = repo / "src" / f"mod_{i}.py"
                p.write_text(body, encoding="utf-8")
                corpus_bytes += len(body.encode("utf-8"))

            # Context traps that must be skipped automatically
            (repo / "big_dump.json").write_text('{"item": "value"}\n' * 7500, encoding="utf-8")  # > 100 KB
            (repo / "shader.spv").write_bytes(b"\x03\x02\x23\x07" + b"\x01\x02\x03\x04" * 500)
            (repo / "bundle.min.js").write_text("var a=1;var b=2;", encoding="utf-8")

            res = idx_indexer.index(repo, force=True)
            self.assertEqual(res["indexed"], 10)
            reasons = {item["path"]: item["reason"] for item in res["skipped_large"]}
            self.assertEqual(reasons.get("big_dump.json"), "large_data_dump")
            self.assertEqual(reasons.get("shader.spv"), "context_trap")
            self.assertEqual(reasons.get("bundle.min.js"), "minified_blob")

            # External-content FTS5 avoids duplicating raw content in files_fts
            db_size = (repo / ".agent-index" / "index.sqlite3").stat().st_size
            self.assertLess(db_size, corpus_bytes * 1.9)


if __name__ == "__main__":
    unittest.main()
