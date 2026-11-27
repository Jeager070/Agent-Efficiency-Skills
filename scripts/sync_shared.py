#!/usr/bin/env python3
"""Sync `shared/_ae_core/` package into every standalone skill folder (or verify with `--check`)."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = ROOT / "shared" / "_ae_core"
SKILLS_DIR = ROOT / "skills"


def source_files() -> List[Path]:
    return sorted(p for p in SOURCE_DIR.glob("*.py") if p.is_file())


def skill_script_dirs(skills_dir: Path = SKILLS_DIR) -> List[Path]:
    return [
        d / "scripts"
        for d in sorted(skills_dir.iterdir())
        if d.is_dir() and (d / "SKILL.md").is_file() and (d / "scripts").is_dir()
    ]


def sync_shared(check: bool = False, skills_dir: Path = SKILLS_DIR) -> Dict[str, object]:
    srcs = source_files()
    src_map = {p.name: p.read_bytes() for p in srcs}
    digest = hashlib.sha256()
    for name, raw in sorted(src_map.items()):
        digest.update(name.encode("utf-8") + b":" + raw)

    results: List[Dict[str, str]] = []
    drifted: List[str] = []

    for sdir in skill_script_dirs(skills_dir):
        dst_pkg = sdir / "_ae_core"
        if not check:
            dst_pkg.mkdir(parents=True, exist_ok=True)
            # Clean obsolete extra files inside _ae_core
            for old in list(dst_pkg.glob("*.py")):
                if old.name not in src_map:
                    old.unlink()
        for name, raw in sorted(src_map.items()):
            dst = dst_pkg / name
            rel = str(dst.relative_to(ROOT))
            if dst.is_file() and dst.read_bytes() == raw:
                results.append({"path": rel, "status": "in_sync"})
            elif check:
                drifted.append(rel)
                results.append({"path": rel, "status": "drifted"})
            else:
                dst.write_bytes(raw)
                results.append({"path": rel, "status": "synced"})

        # Ensure no stray extra .py files in dst_pkg when checking
        if check and dst_pkg.is_dir():
            for extra in sorted(dst_pkg.glob("*.py")):
                if extra.name not in src_map:
                    rel = str(extra.relative_to(ROOT))
                    drifted.append(rel)
                    results.append({"path": rel, "status": "unexpected_extra"})

    return {
        "ok": len(drifted) == 0,
        "source_sha": digest.hexdigest()[:12],
        "file_count": len(src_map),
        "drifted": drifted,
        "targets": results,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Sync shared/_ae_core/ into standalone skill scripts directories.")
    ap.add_argument("--check", action="store_true", help="Exit 1 if any skill copy differs from shared/_ae_core/")
    args = ap.parse_args(argv)
    res = sync_shared(check=args.check)
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
