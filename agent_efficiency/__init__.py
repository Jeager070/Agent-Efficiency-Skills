"""AgentEfficiency Python package entrypoints for `uvx`, `pipx`, and `pip` installs."""
from __future__ import annotations

from pathlib import Path

__version__ = "2.0.0"


def bundle_root() -> Path:
    """Return the package root containing `skills/`, `scripts/`, `mcp/`, and `rules/`."""
    pkg_dir = Path(__file__).resolve().parent
    bundled = pkg_dir / "_bundle"
    if (bundled / "skills").is_dir():
        return bundled
    return pkg_dir.parent
