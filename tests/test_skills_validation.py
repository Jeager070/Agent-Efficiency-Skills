import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "benchmarks"))
import benchmark_efficiency  # noqa: E402
import install  # noqa: E402
import sync_shared  # noqa: E402
import validate_skills  # noqa: E402


class TestSkillSuiteValidationAndTooling(unittest.TestCase):
    def test_shared_core_in_sync_across_all_skills(self):
        res = sync_shared.sync_shared(check=True)
        self.assertTrue(res["ok"], f"Shared core drifted: {res}")
        self.assertEqual(len(res["targets"]), res["file_count"] * 3)

    def test_all_skills_pass_validation(self):
        report = validate_skills.validate_all(ROOT / "skills")
        self.assertTrue(report["ok"], f"Skill validation errors: {report}")
        self.assertEqual(report["skill_count"], 3)
        # Total always-loaded description overhead across all 3 skills should stay ultra-compact (<250 tokens)
        self.assertLess(report["always_loaded_description_tokens_est"], 250)

    def test_installer_copy_and_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "installed-skills"
            dry = install.install_skills(target, mode="copy", dry_run=True)
            self.assertEqual(len(dry["actions"]), 3)
            self.assertFalse(target.exists())

            real = install.install_skills(target, mode="copy", force=True)
            self.assertEqual(len(real["actions"]), 3)
            for name in ("local-context-index", "adaptive-orchestration-handoff", "prompt-cache-manager"):
                self.assertTrue((target / name / "SKILL.md").is_file())

            # Validate installed copies too!
            installed_report = validate_skills.validate_all(target)
            self.assertTrue(installed_report["ok"])

            # Refusing overlapping source target prevents in-place self-deletion!
            with self.assertRaises(SystemExit):
                install.install_skills(ROOT / "skills", mode="copy", force=True)

    def test_benchmark_demonstrates_strong_savings(self):
        res = benchmark_efficiency.run_benchmark()
        self.assertGreaterEqual(res["pillar_1_minimal_context"]["savings_vs_naive_explore_pct"], 50.0)
        self.assertGreaterEqual(res["pillar_2_adaptive_routing"]["cost_savings_pct"], 50.0)
        self.assertGreaterEqual(res["pillar_4_prompt_caching_10_turns"]["effective_input_cost_savings_pct"], 50.0)
        self.assertGreaterEqual(res["pillar_5_agent_handoff"]["handoff_token_savings_pct"], 70.0)


if __name__ == "__main__":
    unittest.main()
