#!/usr/bin/env python3
"""v2.2.1 tests: diff-aware compact_run, toolchain capture, MCP output cap & range-overlap audit."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / "mcp"
CTX_SCRIPTS = ROOT / "skills" / "local-context-index" / "scripts"
ORCH_SCRIPTS = ROOT / "skills" / "adaptive-orchestration-handoff" / "scripts"
for p in (str(MCP_DIR), str(CTX_SCRIPTS), str(ORCH_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import agent_state  # noqa: E402
import compact_run  # noqa: E402
import context_index  # noqa: E402
import server  # noqa: E402
import transcript_audit  # noqa: E402


class TestV221Upgrades(unittest.TestCase):
    def test_diff_aware_compact_run_preserves_file_list_and_hunks(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "alpha.py").write_text("\n".join(f"a_{i} = {i}" for i in range(180)) + "\n", encoding="utf-8")
            (repo / "beta.py").write_text("\n".join(f"b_{i} = {i}" for i in range(180)) + "\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

            # Edit multiple sections in both files so raw unified diff exceeds budget
            a_lines = (repo / "alpha.py").read_text(encoding="utf-8").splitlines()
            for idx in range(5, 170, 10):
                a_lines[idx] = f"a_{idx} = {idx * 100}  # changed"
            (repo / "alpha.py").write_text("\n".join(a_lines) + "\n", encoding="utf-8")

            b_lines = (repo / "beta.py").read_text(encoding="utf-8").splitlines()
            for idx in range(5, 170, 10):
                b_lines[idx] = f"b_{idx} = {idx * 200}  # updated"
            (repo / "beta.py").write_text("\n".join(b_lines) + "\n", encoding="utf-8")

            res = compact_run.run_compact(repo, ["git", "diff"], budget_tokens=300)
            self.assertEqual(res["exit_code"], 0)
            self.assertEqual(res["mode"], "diff_focused")
            self.assertTrue(res["truncated"])
            out = res["output"]
            self.assertIn("# Diff files (2):", out)
            self.assertIn("alpha.py", out)
            self.assertIn("beta.py", out)
            self.assertIn("@@ ", out)
            self.assertIn("+a_5 = 500", out)
            self.assertEqual(out.count("ae_diff_pack"), 1)

            # Small diff under budget still passes through cleanly
            (repo / "beta.py").write_text("\n".join(f"b_{i} = {i}" for i in range(180)) + "\n", encoding="utf-8")
            (repo / "alpha.py").write_text("\n".join(f"a_{i} = {i}" for i in range(180)) + "\n", encoding="utf-8")
            (repo / "small.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "small.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "small"], cwd=repo, check=True)
            (repo / "small.txt").write_text("hello\n", encoding="utf-8")
            res_small = compact_run.run_compact(repo, ["git", "diff"], budget_tokens=300)
            self.assertEqual(res_small["mode"], "passthrough")
            self.assertIn("+hello", res_small["output"])

    def test_toolchain_capture_in_index_map_status_brief_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "main.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
            (repo / "build-tests").mkdir()
            (repo / "build-tests" / "CMakeCache.txt").write_text(
                "CMAKE_COMMAND:INTERNAL=/opt/cmake/bin/cmake\n"
                "CMAKE_CTEST_COMMAND:INTERNAL=/opt/cmake/bin/ctest\n"
                "CMAKE_MAKE_PROGRAM:FILEPATH=/usr/local/bin/ninja\n"
                "ANDROID_NDK:PATH=/opt/android-ndk-r26\n"
                "MISSING_TOOL:FILEPATH=MISSING_TOOL-NOTFOUND\n"
                "SECRET_API_KEY:STRING=sk-proj-SHOULDNOTLEAK1234567890\n",
                encoding="utf-8",
            )
            (repo / "android").mkdir()
            (repo / "android" / "local.properties").write_text(
                "sdk.dir=/opt/android-sdk\n"
                "keystore.password=topsecret123\n",
                encoding="utf-8",
            )

            idx_res = context_index.index(repo)
            self.assertIn("toolchains", idx_res)
            tc = idx_res["toolchains"]
            self.assertEqual(tc["build_dirs"], ["build-tests"])
            self.assertEqual(tc["cmake"], "/opt/cmake/bin/cmake")
            self.assertEqual(tc["ctest"], "/opt/cmake/bin/ctest")
            self.assertEqual(tc["ninja"], "/usr/local/bin/ninja")
            self.assertEqual(tc["ndk"], "/opt/android-ndk-r26")
            self.assertEqual(tc["sdk"], "/opt/android-sdk")
            self.assertNotIn("MISSING_TOOL", json.dumps(tc))
            self.assertNotIn("SHOULDNOTLEAK", json.dumps(tc))
            self.assertNotIn("topsecret123", json.dumps(tc))

            map_txt = (repo / ".agent-index" / "PROJECT_MAP.md").read_text(encoding="utf-8")
            self.assertIn("## Local Toolchains", map_txt)
            self.assertIn("/opt/cmake/bin/ctest", map_txt)
            self.assertNotIn("SHOULDNOTLEAK", map_txt)
            self.assertNotIn("topsecret123", map_txt)
            self.assertIn("Fingerprint:", map_txt.splitlines()[-1])

            st_res = context_index.status(repo)
            self.assertEqual(st_res["toolchains"]["ctest"], "/opt/cmake/bin/ctest")

            # Brief & resume surface toolchains without exposing secrets
            _, st_obj, _ = agent_state.load_state_readonly(repo)
            brief_res = agent_state.build_brief(repo, st_obj)
            self.assertIn("Toolchains", brief_res["markdown"])
            self.assertIn("/opt/cmake/bin/ctest", brief_res["markdown"])

            resume_res = agent_state.build_session_start(repo)
            self.assertIn("Toolchains", resume_res["markdown"])
            self.assertIn("/opt/android-sdk", resume_res["markdown"])

        # Repo without CMakeCache/local.properties omits Local Toolchains section cleanly
        with tempfile.TemporaryDirectory() as td2:
            plain = Path(td2)
            (plain / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
            context_index.index(plain)
            plain_map = (plain / ".agent-index" / "PROJECT_MAP.md").read_text(encoding="utf-8")
            self.assertNotIn("## Local Toolchains", plain_map)
            self.assertIn("Fingerprint:", plain_map.splitlines()[-1])

    def test_mcp_compact_output_char_cap_prevents_ide_truncation(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            big_lines = [f"def fn_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(120)]
            (repo / "big.py").write_text("\n".join(big_lines), encoding="utf-8")

            res_slice = server._call_tool("ae_slice", {"repo": str(repo), "path": "big.py", "start": 1, "end": 220})
            out_capped = server._format_tool_output("ae_slice", res_slice, output_format="compact", max_chars=900)
            self.assertLessEqual(len(out_capped), 900)
            self.assertIn("[capped at 900 chars", out_capped)

            out_uncapped = server._format_tool_output("ae_slice", res_slice, output_format="compact", max_chars=0)
            self.assertGreater(len(out_uncapped), 900)
            self.assertNotIn("[capped at", out_uncapped)

            # JSON format is never truncated mid-JSON
            out_json = server._format_tool_output("ae_slice", res_slice, output_format="json", max_chars=300)
            parsed = json.loads(out_json)
            self.assertIn("text", parsed)

            # Live stdio server respects --output-format compact --max-output-chars
            proc = subprocess.Popen(
                [sys.executable, str(MCP_DIR / "server.py"), "--profile", "core", "--output-format", "compact", "--max-output-chars", "900"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdin and proc.stdout
            try:
                req = json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "ae_slice", "arguments": {"repo": str(repo), "path": "big.py", "start": 1, "end": 220, "max_tokens": 4000}},
                }) + "\n"
                proc.stdin.write(req.encode("utf-8"))
                proc.stdin.flush()
                resp = json.loads(proc.stdout.readline().decode("utf-8"))
                out_txt = resp["result"]["content"][0]["text"]
                self.assertLessEqual(len(out_txt), 900)
                self.assertIn("[capped at 900 chars", out_txt)
            finally:
                proc.stdin.close()
                proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
                proc.wait(timeout=5)

    def test_transcript_audit_disjoint_chunked_reads_not_counted_as_repeat_waste(self):
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "audit_chunks.jsonl"
            records = [
                # Disjoint sequential paging of big.py -> NOT repeat-read waste!
                {"step_index": 1, "type": "planner_response", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 50,
                 "tool_calls": [
                     {"name": "read_file", "args": {"Path": "/work/big.py", "StartLine": 1, "EndLine": 800}},
                     {"name": "read_file", "args": {"Path": "/work/big.py", "StartLine": 801, "EndLine": 1600}},
                     {"name": "read_file", "args": {"Path": "/work/big.py", "StartLine": 1601, "EndLine": 1882}},
                 ]},
                # Partial 50% overlap on overlap.py (1-200 then 101-300 -> 100 overlapping lines of 200)
                {"step_index": 2, "type": "planner_response", "input_tokens": 1500, "cache_read_tokens": 500, "output_tokens": 50,
                 "tool_calls": [
                     {"name": "read_file", "args": {"Path": "/work/overlap.py", "StartLine": 1, "EndLine": 200}},
                     {"name": "read_file", "args": {"Path": "/work/overlap.py", "StartLine": 101, "EndLine": 300}},
                 ]},
                # True duplicate full read on dup.py
                {"step_index": 3, "type": "planner_response", "input_tokens": 2000, "cache_read_tokens": 1000, "output_tokens": 50,
                 "tool_calls": [{"name": "read_file", "args": {"Path": "/work/dup.py"}}]},
                {"type": "tool_result", "tool_name": "read_file", "content": "x = 1\n" * 100},
                {"step_index": 4, "type": "planner_response", "input_tokens": 2200, "cache_read_tokens": 1200, "output_tokens": 50,
                 "tool_calls": [{"name": "read_file", "args": {"Path": "/work/dup.py"}}]},
                {"type": "tool_result", "tool_name": "read_file", "content": "x = 1\n" * 100},
            ]
            log_path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            rep = transcript_audit.audit_sessions(source="path", explicit_path=log_path)
            s0 = rep["sessions"][0]
            rep_paths = {r["path"]: r for r in s0["repeated_file_reads"]}
            self.assertNotIn("/work/big.py", rep_paths)
            self.assertEqual(s0["chunked_files_count"], 1)
            self.assertEqual(s0["chunked_file_reads"][0]["path"], "/work/big.py")
            # overlap.py: 200 lines * 10 tok = 2000 fallback tok, 50% overlap -> ~1000 wasted tok (not 2000!)
            self.assertIn("/work/overlap.py", rep_paths)
            self.assertEqual(rep_paths["/work/overlap.py"]["wasted_tokens_est"], 1000)
            # dup.py: full re-read still counted cleanly
            self.assertIn("/work/dup.py", rep_paths)
            self.assertEqual(s0["repeated_full_reads_extra"], 1)
            compact = transcript_audit.format_compact_audit(rep)
            self.assertIn("1 disjoint chunked", compact)


if __name__ == "__main__":
    unittest.main()
