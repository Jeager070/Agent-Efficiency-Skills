import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "shared"))
from _ae_core import io_lock  # noqa: E402
import setup_hooks  # noqa: E402


class TestMCPServerStdio(unittest.TestCase):
    def test_mcp_stdio_jsonl_and_lsp_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "auth.py").write_text(
                '"""Auth module."""\n\ndef verify_token(tok: str) -> bool:\n    return len(tok) > 8\n',
                encoding="utf-8",
            )

            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "mcp" / "server.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert proc.stdin is not None and proc.stdout is not None

            def send_jsonl(obj):
                proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
                proc.stdin.flush()
                return json.loads(proc.stdout.readline().decode("utf-8"))

            def send_lsp(obj):
                raw = json.dumps(obj).encode("utf-8")
                proc.stdin.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
                proc.stdin.flush()
                hdr = proc.stdout.readline().decode("ascii")
                self.assertTrue(hdr.lower().startswith("content-length:"))
                length = int(hdr.split(":", 1)[1].strip())
                proc.stdout.readline()  # blank line
                return json.loads(proc.stdout.read(length).decode("utf-8"))

            try:
                # 1. Initialize (JSONL framing)
                init_resp = send_jsonl({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                self.assertEqual(init_resp["result"]["serverInfo"]["name"], "agent-efficiency")

                # 2. List tools (LSP Content-Length framing)
                list_resp = send_lsp({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                tool_names = {t["name"] for t in list_resp["result"]["tools"]}
                self.assertGreaterEqual(len(tool_names), 14)
                self.assertIn("ae_slice", tool_names)
                self.assertIn("ae_route_task", tool_names)
                self.assertIn("ae_brief", tool_names)
                self.assertIn("ae_cache_lint", tool_names)

                # 3. Call ae_index + ae_slice + ae_route_task + ae_brief + ae_cache_lint
                r_idx = send_jsonl({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ae_index", "arguments": {"repo": str(repo)}}})
                self.assertFalse(r_idx["result"]["isError"])
                self.assertEqual(json.loads(r_idx["result"]["content"][0]["text"])["indexed"], 1)

                r_sl = send_jsonl({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "ae_slice", "arguments": {"repo": str(repo), "path": "src/auth.py", "symbol": "verify_token"}}})
                self.assertFalse(r_sl["result"]["isError"])
                self.assertIn("def verify_token", json.loads(r_sl["result"]["content"][0]["text"])["text"])

                r_rt = send_jsonl({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "ae_route_task", "arguments": {"task": "Audit auth security", "risk": "high"}}})
                self.assertEqual(json.loads(r_rt["result"]["content"][0]["text"])["tier"], "high")

                r_br = send_jsonl({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "ae_brief", "arguments": {"repo": str(repo)}}})
                self.assertFalse(json.loads(r_br["result"]["content"][0]["text"])["has_task"])

                # 4. Error in tool returns isError=True without crashing server
                r_err = send_jsonl({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "ae_slice", "arguments": {"repo": str(repo), "path": ".env"}}})
                self.assertTrue(r_err["result"]["isError"])

                # 5. Server is still alive for ping
                r_ping = send_jsonl({"jsonrpc": "2.0", "id": 8, "method": "ping", "params": {}})
                self.assertEqual(r_ping["result"], {})
            finally:
                proc.stdin.close()
                proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
                proc.wait(timeout=5)
                self.assertEqual(proc.returncode, 0)


class TestSetupHooksAndWindowsLocking(unittest.TestCase):
    def test_git_hooks_preserve_existing_and_remove_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            hooks_dir = repo / ".git" / "hooks"
            hooks_dir.mkdir(parents=True)
            pc = hooks_dir / "post-commit"
            pc.write_text("#!/bin/sh\necho 'custom user hook'\n", encoding="utf-8")

            # Install hooks
            res = setup_hooks.manage_git_hooks(repo)
            self.assertEqual(len(res["actions"]), 3)
            content = pc.read_text(encoding="utf-8")
            self.assertIn("custom user hook", content)
            self.assertIn(setup_hooks.MARKER_START, content)

            # Remove hooks -> custom hook preserved, fresh hook removed
            setup_hooks.manage_git_hooks(repo, remove=True)
            cleaned = pc.read_text(encoding="utf-8")
            self.assertIn("custom user hook", cleaned)
            self.assertNotIn(setup_hooks.MARKER_START, cleaned)
            self.assertFalse((hooks_dir / "post-merge").exists())

    def test_runtime_hooks_and_mcp_config_generation(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            claude_cfg = setup_hooks.generate_runtime_hooks("claude", repo)
            self.assertIn("SessionStart", claude_cfg["config"]["hooks"])
            self.assertIn("PostToolUse", claude_cfg["config"]["hooks"])

            gemini_cfg = setup_hooks.generate_runtime_hooks("gemini", repo)
            self.assertIn("SessionStart", gemini_cfg["config"]["hooks"])
            self.assertIn("AfterTool", gemini_cfg["config"]["hooks"])

            mcp_cfg = setup_hooks.generate_mcp_config("claude")
            self.assertIn("agent-efficiency", mcp_cfg["mcpServers"])

    def test_windows_msvcrt_lock_path_with_retry_and_unlock(self):
        calls = []

        class MockMsvcrt:
            LK_NBLCK = 2
            LK_UNLCK = 0

            def locking(self, fd, mode, nbytes):
                calls.append((mode, nbytes))
                if len(calls) == 1 and mode == self.LK_NBLCK:
                    raise OSError("Simulated lock contention")

        old_fcntl = io_lock.fcntl
        old_msvcrt = io_lock.msvcrt
        try:
            io_lock.fcntl = None
            io_lock.msvcrt = MockMsvcrt()
            with tempfile.TemporaryDirectory() as td:
                lock_file = Path(td) / ".win.lock"
                with io_lock.file_lock(lock_file, timeout_s=2.0):
                    self.assertTrue(lock_file.is_file())
            self.assertEqual(calls, [(2, 1), (2, 1), (0, 1)])
        finally:
            io_lock.fcntl = old_fcntl
            io_lock.msvcrt = old_msvcrt


if __name__ == "__main__":
    unittest.main()
