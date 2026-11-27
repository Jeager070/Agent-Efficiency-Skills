#!/usr/bin/env python3
"""Validate all skills in this repository against agentskills.io & efficiency standards."""
from __future__ import annotations

import argparse
import json
import py_compile
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = ROOT / "skills"

NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def parse_frontmatter(text: str) -> Tuple[Dict[str, str], str]:
    norm = text.replace("\r\n", "\n")
    if not norm.startswith("---\n"):
        return {}, norm
    end = norm.find("\n---\n", 4)
    if end == -1:
        return {}, norm
    raw_fm = norm[4:end]
    body = norm[end + 5 :]
    meta: Dict[str, str] = {}
    for line in raw_fm.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip().strip('"').strip("'")
    return meta, body


def validate_skill(skill_dir: Path) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []
    skill_dir_r = skill_dir.resolve()
    skill_md = skill_dir_r / "SKILL.md"
    if not skill_md.is_file():
        return {"skill": skill_dir.name, "ok": False, "errors": ["Missing SKILL.md"], "warnings": []}

    raw = skill_md.read_text(encoding="utf-8")
    if "\\n" in raw and raw.count("\n") < 5:
        errors.append("SKILL.md appears to contain escaped literal \\n newlines.")

    meta, body = parse_frontmatter(raw)
    name = meta.get("name", "")
    desc = meta.get("description", "")

    if not name:
        errors.append("Missing required frontmatter field: name")
    elif not NAME_RE.match(name):
        errors.append(f"Invalid skill name '{name}': use lowercase letters, digits, and hyphens only.")
    elif name != skill_dir.name:
        errors.append(f"Frontmatter name '{name}' does not match directory name '{skill_dir.name}'.")

    if not desc:
        errors.append("Missing required frontmatter field: description")
    else:
        if len(desc) > 1024:
            errors.append(f"Description exceeds 1024 chars ({len(desc)}).")
        if len(desc) > 400:
            warnings.append(f"Description is {len(desc)} chars; keep concise (<400 chars) to minimize permanent context load.")
        if not desc.startswith("Use when"):
            errors.append("Description must start with 'Use when' to focus on trigger conditions.")
        if re.search(r"\bI\b", desc) or re.search(r"(?i)\b(?:you|your)\b", desc):
            warnings.append("Description should be third-person.")

    words = len(body.split())
    lines = len(raw.splitlines())
    if lines > 500:
        errors.append(f"SKILL.md has {lines} lines (>500 max).")
    if words > 850:
        warnings.append(f"SKILL.md body has {words} words; consider pushing heavy reference to references/.")

    for target in LINK_RE.findall(body):
        if target.startswith(("http://", "https://", "#", "mailto:")):
            continue
        clean_target = target.split("#", 1)[0]
        resolved = (skill_dir_r / clean_target).resolve()
        try:
            resolved.relative_to(skill_dir_r)
        except ValueError:
            errors.append(f"Relative link escapes skill directory (breaks standalone install): {target}")
            continue
        if not resolved.exists():
            errors.append(f"Broken relative link in SKILL.md: {target}")
        elif resolved.is_file() and resolved.suffix == ".md":
            ref_text = resolved.read_text(encoding="utf-8", errors="replace")
            if len(ref_text.splitlines()) > 100 and "## Contents" not in ref_text:
                warnings.append(f"Long reference '{clean_target}' (>100 lines) should include a '## Contents' TOC.")

    scripts_dir = skill_dir_r / "scripts"
    checked_scripts: List[str] = []
    if scripts_dir.is_dir():
        for py in sorted(scripts_dir.glob("*.py")):
            checked_scripts.append(py.name)
            try:
                py_compile.compile(str(py), doraise=True)
            except py_compile.PyCompileError as e:
                errors.append(f"Syntax error in {py.name}: {e}")
                continue
            src = py.read_text(encoding="utf-8")
            if 'if __name__ == "__main__"' in src or "if __name__=='__main__'" in src:
                try:
                    r = subprocess.run([sys.executable, str(py), "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
                except subprocess.TimeoutExpired:
                    errors.append(f"{py.name} --help timed out after 5s")
                    continue
                if r.returncode != 0:
                    errors.append(f"{py.name} --help failed (exit {r.returncode}): {r.stderr.strip()[:200]}")

    return {
        "skill": skill_dir.name,
        "ok": len(errors) == 0,
        "description_chars": len(desc),
        "body_words": words,
        "lines": lines,
        "scripts": checked_scripts,
        "errors": errors,
        "warnings": warnings,
    }


def validate_all(skills_dir: Path = SKILLS_DIR) -> Dict[str, Any]:
    results = [validate_skill(d) for d in sorted(skills_dir.iterdir()) if d.is_dir() and not d.name.startswith(".")]
    total_desc_chars = sum(r.get("description_chars", 0) for r in results)
    return {
        "ok": all(r["ok"] for r in results) and len(results) > 0,
        "skill_count": len(results),
        "always_loaded_description_tokens_est": max(1, (total_desc_chars + 3) // 4),
        "results": results,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Validate skill frontmatter, progressive disclosure, links, and scripts.")
    ap.add_argument("--skills-dir", type=Path, default=SKILLS_DIR)
    args = ap.parse_args()
    report = validate_all(args.skills_dir.resolve())
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
