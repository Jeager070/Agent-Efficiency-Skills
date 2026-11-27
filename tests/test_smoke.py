import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/local-context-index/scripts"))
sys.path.insert(0, str(ROOT / "skills/adaptive-orchestration-handoff/scripts"))
import context_index  # noqa: E402
import route_task  # noqa: E402


class Smoke(unittest.TestCase):
    def test_index_search(self):
        with tempfile.TemporaryDirectory() as td:
            r = Path(td)
            (r / "a.py").write_text("def authenticate(token):\n    return token\n", encoding="utf-8")
            self.assertEqual(context_index.index(r)["changed"], 1)
            hits = context_index.search(r, "authenticate")
            self.assertEqual(hits[0]["path"], "a.py")
            self.assertTrue(any(s["name"] == "authenticate" for s in hits[0]["symbols"]))

    def test_route(self):
        c = json.loads((ROOT / "skills/adaptive-orchestration-handoff/config/models.json").read_text(encoding="utf-8"))
        self.assertEqual(route_task.choose("security review", "auto", "high", c)["tier"], "high")


if __name__ == "__main__":
    unittest.main()
