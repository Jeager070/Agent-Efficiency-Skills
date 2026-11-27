"""Console script entrypoint for `ae-mcp` (defaults to lean 7-tool `--profile core`)."""
from __future__ import annotations

import os
import sys
from typing import Optional, Sequence

from agent_efficiency import bundle_root


def main(argv: Optional[Sequence[str]] = None) -> int:
    root = bundle_root()
    mcp_dir = str(root / "mcp")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    if not os.getenv("AGENT_EFFICIENCY_SKILLS_DIR"):
        os.environ["AGENT_EFFICIENCY_SKILLS_DIR"] = str(root / "skills")
    if not os.getenv("AGENT_EFFICIENCY_MCP_PROFILE"):
        os.environ["AGENT_EFFICIENCY_MCP_PROFILE"] = "core"
    import server  # type: ignore[import-not-found]
    return int(server.main(list(argv) if argv is not None else None))


if __name__ == "__main__":
    raise SystemExit(main())
