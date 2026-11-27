"""Regression tests for large-repo, C++/Vulkan, shader, and third_party indexing improvements."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IDX_SCRIPTS = str(ROOT / "skills" / "local-context-index" / "scripts")
if IDX_SCRIPTS not in sys.path:
    sys.path.insert(0, IDX_SCRIPTS)

import idx_ignore  # noqa: E402
import idx_indexer  # noqa: E402
import idx_parsers  # noqa: E402
import idx_search  # noqa: E402
import idx_slice  # noqa: E402


class TestLargeRepoIndexing(unittest.TestCase):
    def test_1_shader_extensions_and_glsl_wgsl_cmake_symbols(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            sh = repo / "engine" / "shaders"
            sh.mkdir(parents=True)
            (sh / "mgs_surface_effects.glsl").write_text(
                "float mgs_segment_distance(vec2 p, vec2 a, vec2 b) {\n"
                "    vec2 ab = b - a;\n"
                "    return length(p - a - ab * clamp(dot(p - a, ab), 0.0, 1.0));\n"
                "}\n\n"
                "float mgs_particle_intersection(int kind, vec2 p, float sceneDepth) {\n"
                "    if (kind == 4) {\n"
                "        return sceneDepth * 0.5;\n"
                "    }\n"
                "    return 0.0;\n"
                "}\n",
                encoding="utf-8",
            )
            (sh / "replay_semi_textured.frag").write_text(
                "#version 450\n"
                "vec4 apply_tanker_fog(vec3 color, float depth) {\n"
                "    return vec4(color * depth, 1.0);\n"
                "}\n",
                encoding="utf-8",
            )
            (sh / "post.wgsl").write_text(
                "fn fragment_main(uv: vec2<f32>) -> vec4<f32> {\n"
                "    return vec4<f32>(uv, 0.0, 1.0);\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "cmake").mkdir()
            (repo / "cmake" / "shaders.cmake").write_text(
                "function(compile_spv_shader TARGET_NAME)\n"
                "    message(STATUS \"compiling ${TARGET_NAME}\")\n"
                "endfunction()\n",
                encoding="utf-8",
            )

            res = idx_indexer.index(repo, force=True)
            self.assertEqual(res["indexed"], 4)

            hits = idx_search.search(repo, "mgs_particle_intersection", limit=5)
            self.assertEqual(hits[0]["path"], "engine/shaders/mgs_surface_effects.glsl")
            self.assertIn("mgs_particle_intersection", [s["name"] for s in hits[0]["symbols"]])

            frag_hits = idx_search.search(repo, "apply_tanker_fog", limit=5)
            self.assertEqual(frag_hits[0]["path"], "engine/shaders/replay_semi_textured.frag")

            sl = idx_slice.slice_file(repo, "engine/shaders/mgs_surface_effects.glsl", symbol="mgs_particle_intersection")
            self.assertIn("if (kind == 4)", sl["text"])

            cmake_syms = idx_search.list_symbols(repo, pattern="compile_spv_shader")
            self.assertEqual(len(cmake_syms), 1)
            self.assertEqual(cmake_syms[0]["line"], 1)

    def test_2_multiline_cpp_noexcept_and_files_over_1_5mb_with_legacy_config_upgrade(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            src = repo / "engine" / "gpu"
            src.mkdir(parents=True)
            (repo / ".agent-index").mkdir()
            # Simulate an untouched 1.4.1 legacy config.json with max_file_bytes=1500000
            (repo / ".agent-index" / "config.json").write_text(
                json.dumps({
                    "exclude": [],
                    "include": [],
                    "max_file_bytes": 1500000,
                    "map_budget_tokens": 1500,
                    "use_gitignore": True,
                    "auto_git_exclude": True,
                }),
                encoding="utf-8",
            )

            filler = "// padding line for large handwritten Vulkan renderer simulation 0123456789\n" * 21500
            cpp_body = (
                '#include "renderer_vulkan.h"\n\n'
                + filler
                + "\nbool validDisplayScanoutPlan(const DisplayScanoutPlan &plan) noexcept {\n"
                "    return plan.width > 0;\n"
                "}\n\n"
                "uint64_t hashCrash3PresentationDrawState(\n"
                "    uint64_t state,\n"
                "    bool first,\n"
                "    bool second) noexcept {\n"
                "    if (first && second) {\n"
                "        return state ^ 1;\n"
                "    }\n"
                "    return state;\n"
                "}\n\n"
                "std::vector<VkImage>\n"
                "diagnosticApertureForScanout(const DisplayScanoutPlan &plan) noexcept {\n"
                "    return {};\n"
                "}\n\n"
                "DisplayRenderer::DisplayRenderer(VkDevice dev) : device_(dev) {\n"
                "    init();\n"
                "}\n"
            )
            vk_path = src / "renderer_vulkan.cpp"
            vk_path.write_text(cpp_body, encoding="utf-8")
            self.assertGreater(vk_path.stat().st_size, 1_510_000)

            res = idx_indexer.index(repo, force=True)
            self.assertEqual(res["indexed"], 1)
            self.assertEqual(res["skipped_large_count"], 0)

            sym_names = {s["qualified_name"] for s in idx_search.list_symbols(repo, limit=20)}
            self.assertIn("validDisplayScanoutPlan", sym_names)
            self.assertIn("hashCrash3PresentationDrawState", sym_names)
            self.assertIn("diagnosticApertureForScanout", sym_names)
            self.assertIn("DisplayRenderer.DisplayRenderer", sym_names)

            sl = idx_slice.slice_file(repo, "engine/gpu/renderer_vulkan.cpp", symbol="hashCrash3PresentationDrawState")
            self.assertIn("return state ^ 1;", sl["text"])

    def test_3_nested_third_party_pruned_minified_skipped_and_include_override(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "main.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
            (repo / "src" / "vendor_bundle.min.js").write_text("var x=1;" * 40000, encoding="utf-8")
            (repo / "engine" / "third_party" / "SDL").mkdir(parents=True)
            (repo / "engine" / "third_party" / "SDL" / "sdl.c").write_text("void SDL_Init() {}\n", encoding="utf-8")
            (repo / "engine" / "third_party" / "custom").mkdir(parents=True)
            (repo / "engine" / "third_party" / "custom" / "patch.cpp").write_text("void mgsPatch() {}\n", encoding="utf-8")
            (repo / "cmake-build-debug").mkdir()
            (repo / "cmake-build-debug" / "gen.cpp").write_text("void generated() {}\n", encoding="utf-8")

            res = idx_indexer.index(repo, force=True)
            self.assertEqual(res["indexed"], 1)
            self.assertEqual(res["skipped_large_count"], 1)
            self.assertEqual(res["skipped_large"][0]["path"], "src/vendor_bundle.min.js")
            self.assertEqual(res["skipped_large"][0]["reason"], "minified_blob")

            # Explicit config include overrides nested third_party exclusion
            (repo / ".agent-index" / "config.json").write_text(
                json.dumps({"include": ["engine/third_party/custom/**"]}),
                encoding="utf-8",
            )
            res2 = idx_indexer.index(repo, force=True)
            self.assertEqual(res2["indexed"], 2)
            self.assertEqual(len(idx_search.list_symbols(repo, pattern="mgsPatch")), 1)
            self.assertEqual(len(idx_search.list_symbols(repo, pattern="SDL_Init")), 0)

    def test_4_search_ranks_multi_term_symbols_first_on_large_files(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            lines = ["#header\n"]
            for idx in range(12):
                lines.append(f"void helperTanker_{idx}() {{\n    int a = {idx};\n}}\n")
            lines.append("void fixTankerGlitchPass() {\n    int ok = 1;\n}\n")
            lines.extend(["// filler line\n" * 420])
            (repo / "pass.cpp").write_text("".join(lines), encoding="utf-8")

            idx_indexer.index(repo, force=True)
            hits = idx_search.search(repo, "tanker glitch", limit=3)
            self.assertEqual(hits[0]["symbols"][0]["name"], "fixTankerGlitchPass")


if __name__ == "__main__":
    unittest.main()
