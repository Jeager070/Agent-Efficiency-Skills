import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/local-context-index/scripts"))
import context_index  # noqa: E402


class TestContextIndex(unittest.TestCase):
    def _make_repo(self, root: Path) -> None:
        (root / "src").mkdir()
        (root / "node_modules" / "pkg").mkdir(parents=True)
        (root / ".gitignore").write_text("ignored_dir/\n*.log\n", encoding="utf-8")
        (root / "ignored_dir").mkdir()
        (root / "ignored_dir" / "skip.py").write_text("def hidden(): pass\n", encoding="utf-8")
        (root / "debug.log").write_text("verbose log\n", encoding="utf-8")
        (root / "node_modules" / "pkg" / "index.js").write_text("export function dep() {}\n", encoding="utf-8")

        # Sensitive files that MUST be excluded (including .env.yaml / .env.json / tfvars.json / client_secret!)
        (root / ".env").write_text("OPENAI_API_KEY=sk-proj-12345678901234567890123456\n", encoding="utf-8")
        (root / ".env.production").write_text("SECRET=topsecret\n", encoding="utf-8")
        (root / ".env.yaml").write_text("api_key: supersecretvalue1234\n", encoding="utf-8")
        (root / ".env.json").write_text('{"secret":"123"}\n', encoding="utf-8")
        (root / "prod_secrets.yaml").write_text("db_pass: secretpass123\n", encoding="utf-8")
        (root / "terraform.tfvars.json").write_text('{"token":"abc"}\n', encoding="utf-8")
        (root / "client_secret_app.json").write_text('{"secret":"xyz"}\n', encoding="utf-8")
        (root / ".env.example").write_text("OPENAI_API_KEY=replace-me\n", encoding="utf-8")
        (root / ".github" / "workflows").mkdir(parents=True)
        (root / ".github" / "workflows" / "ci.yml").write_text("name: CI\non: [push]\n", encoding="utf-8")
        (root / "private.pem").write_text("-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----\n", encoding="utf-8")
        (root / "server.key").write_text("keydata\n", encoding="utf-8")
        (root / "credentials.json").write_text('{"secret":"123"}\n', encoding="utf-8")
        (root / "binary.py").write_bytes(b"\x00\x01\x02binary")
        # Intra-repo symlink pointing to .env MUST be rejected by both index() and slice_file()
        (root / "safe_alias.txt").symlink_to(root / ".env")

        # Valid multi-language source files
        (root / "src" / "store.py").write_text(
            '"""Token storage backend."""\n\n'
            "class TokenStore:\n"
            '    """In-memory store."""\n'
            "    def get(self, tid: str) -> dict:\n"
            "        return {}\n\n"
            "    def revoke_family(self, family_id: str) -> None:\n"
            "        pass\n",
            encoding="utf-8",
        )
        (root / "src" / "auth.py").write_text(
            '"""Auth service with secret-redaction check: sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"""\n'
            "from src.store import TokenStore\n\n"
            "class AuthService:\n"
            "    def rotate_token(self, token_id: str) -> bool:\n"
            '        """Rotate token safely."""\n'
            "        store = TokenStore()\n"
            "        store.revoke_family(token_id)\n"
            "        return True\n",
            encoding="utf-8",
        )
        (root / "src" / "client.ts").write_text(
            "import { helper } from './helper';\n\n"
            "export interface SessionConfig {\n"
            "  ttlSeconds: number;\n"
            "}\n\n"
            "export async function refreshSession(id: string): Promise<boolean> {\n"
            "  return helper(id);\n"
            "}\n",
            encoding="utf-8",
        )
        (root / "src" / "helper.ts").write_text(
            "export const helper = (id: string): boolean => {\n  return id.length > 0;\n};\n",
            encoding="utf-8",
        )
        (root / "src" / "worker.go").write_text(
            'package main\n\nimport "fmt"\n\ntype JobRunner struct{}\n\nfunc (j *JobRunner) RunBatch(n int) {\n\tfmt.Println(n)\n}\n',
            encoding="utf-8",
        )
        (root / "README.md").write_text(
            "# Demo Repo\n\nIntro paragraph.\n\n## Authentication\n\nToken rotation overview.\n\n## Deployment\n\nSteps.\n",
            encoding="utf-8",
        )

    def test_secret_and_gitignore_exclusion_and_redaction(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            self._make_repo(repo)
            res = context_index.index(repo)
            self.assertGreaterEqual(res["indexed"], 6)
            self.assertTrue(res["fts5_enabled"])

            db, _ = context_index.db_open(repo)
            paths = {r[0] for r in db.execute("SELECT path FROM files")}
            db.close()

            # Secrets, intra-repo secret symlinks, binaries, node_modules, gitignored MUST be absent
            for forbidden in (
                ".env",
                ".env.production",
                ".env.yaml",
                ".env.json",
                "prod_secrets.yaml",
                "terraform.tfvars.json",
                "client_secret_app.json",
                "safe_alias.txt",
                "private.pem",
                "server.key",
                "credentials.json",
                "binary.py",
                "ignored_dir/skip.py",
                "debug.log",
                "node_modules/pkg/index.js",
            ):
                self.assertNotIn(forbidden, paths, f"Should have excluded {forbidden}")
            # Safe template & legitimate root dotdir (.github) MUST be indexed and sliceable!
            self.assertIn(".env.example", paths)
            self.assertIn(".github/workflows/ci.yml", paths)
            ci_sl = context_index.slice_file(repo, ".github/workflows/ci.yml", start=1, end=2)
            self.assertIn("name: CI", ci_sl["text"])

            # Symlink to .env MUST be refused by slice_file()
            with self.assertRaises(SystemExit):
                context_index.slice_file(repo, "safe_alias.txt")

            # Git --base argument injection MUST be rejected!
            with self.assertRaises(SystemExit):
                context_index.git_changed(repo, base="--output=/tmp/pwn")

            # Secret inside auth.py docstring MUST be redacted in PROJECT_MAP.md and search snippets
            map_text = (repo / ".agent-index" / "PROJECT_MAP.md").read_text(encoding="utf-8")
            self.assertNotIn("sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ", map_text)
            hits = context_index.search(repo, "rotate_token")
            self.assertEqual(hits[0]["path"], "src/auth.py")
            for sn in hits[0]["snippets"]:
                self.assertNotIn("sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ", sn["text"])

    def test_deterministic_project_map_preserves_prompt_cache(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            self._make_repo(repo)
            r1 = context_index.index(repo)
            self.assertTrue(r1["map_updated"])
            map1 = (repo / ".agent-index" / "PROJECT_MAP.md").read_text(encoding="utf-8")

            # Re-indexing with no changes must skip every file AND keep PROJECT_MAP.md byte-identical
            r2 = context_index.index(repo)
            self.assertEqual(r2["changed"], 0)
            self.assertFalse(r2["map_updated"])
            map2 = (repo / ".agent-index" / "PROJECT_MAP.md").read_text(encoding="utf-8")
            self.assertEqual(map1, map2)

    def test_multilang_symbols_outline_slice_deps_refs_pack(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            self._make_repo(repo)
            context_index.index(repo)

            # Multi-language symbol extraction
            ts_syms = context_index.list_symbols(repo, "refreshSession")
            self.assertEqual(len(ts_syms), 1)
            self.assertEqual(ts_syms[0]["path"], "src/client.ts")

            go_syms = context_index.list_symbols(repo, "RunBatch")
            self.assertEqual(len(go_syms), 1)
            self.assertEqual(go_syms[0]["path"], "src/worker.go")

            md_syms = context_index.list_symbols(repo, "Authentication", path_filter="README.md")
            self.assertEqual(md_syms[0]["kind"], "h2")

            # Outline
            ol = context_index.file_outline(repo, "src/auth.py")
            self.assertTrue(any(s["qualified_name"] == "AuthService.rotate_token" for s in ol["symbols"]))

            # Slice by qualified symbol (reads live disk, checks staleness)
            sl = context_index.slice_file(repo, "src/auth.py", symbol="AuthService.rotate_token", context=0)
            self.assertFalse(sl["index_stale"])
            self.assertIn("def rotate_token", sl["text"])

            # Modify disk file without re-indexing -> slice MUST detect index_stale and return fresh disk code!
            (repo / "src" / "auth.py").write_text(
                (repo / "src" / "auth.py").read_text(encoding="utf-8").replace("return True", "return False"),
                encoding="utf-8",
            )
            sl_stale = context_index.slice_file(repo, "src/auth.py", symbol="AuthService.rotate_token", context=0)
            self.assertTrue(sl_stale["index_stale"])
            self.assertIn("return False", sl_stale["text"])

            st = context_index.status(repo, check_stale=True)
            self.assertEqual(st["stale_count"], 1)
            self.assertIn("modified:src/auth.py", st["stale_files"])

            # Import graph & blast radius (deps) + refs
            deps_store = context_index.file_deps(repo, "src/store.py")
            self.assertEqual(deps_store["blast_radius_dependents"], 1)
            self.assertEqual(deps_store["imported_by"][0]["path"], "src/auth.py")

            deps_helper = context_index.file_deps(repo, "src/helper.ts")
            self.assertEqual(deps_helper["blast_radius_dependents"], 1)
            self.assertEqual(deps_helper["imported_by"][0]["path"], "src/client.ts")

            refs = context_index.find_refs(repo, "revoke_family")
            self.assertGreaterEqual(refs["reference_files_count"], 2)

            # Context pack strictly respects token budget
            pack = context_index.context_pack(repo, "rotate_token TokenStore", budget_tokens=400, include_map=False)
            self.assertLessEqual(pack["tokens_used_est"], 400)
            self.assertIn("src/auth.py", pack["files_covered"])

    def test_prototype_v1_schema_migrates_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agent-index").mkdir()
            db = sqlite3.connect(repo / ".agent-index" / "index.sqlite3")
            db.executescript(
                "CREATE TABLE files(path TEXT PRIMARY KEY, sha TEXT, size INTEGER, mtime REAL, language TEXT, summary TEXT, content TEXT);"
                "CREATE TABLE symbols(path TEXT, name TEXT, kind TEXT, line INTEGER, signature TEXT);"
            )
            db.close()
            (repo / "app.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
            res = context_index.index(repo)
            self.assertEqual(res["indexed"], 1)
            self.assertEqual(res["symbols"], 1)


if __name__ == "__main__":
    unittest.main()
