"""Console script entrypoint for `ae` / `agent-efficiency`."""
from __future__ import annotations

import os
import sys
from typing import Optional, Sequence

from agent_efficiency import bundle_root


def main(argv: Optional[Sequence[str]] = None) -> int:
    root = bundle_root()
    scripts_dir = str(root / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    if not os.getenv("AGENT_EFFICIENCY_SKILLS_DIR"):
        os.environ["AGENT_EFFICIENCY_SKILLS_DIR"] = str(root / "skills")
    import ae_cli  # type: ignore[import-not-found]
    return int(ae_cli.main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
