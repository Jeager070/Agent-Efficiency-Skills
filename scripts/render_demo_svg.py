#!/usr/bin/env python3
"""Generate crisp, zero-dependency dark-mode terminal demo SVGs for README.md."""
from __future__ import annotations

import html
from pathlib import Path
from typing import List, Tuple

ROOT = Path(__file__).resolve().parents[1]
ASSETS_DIR = ROOT / "docs" / "assets"

# Color palette (GitHub dark-dimmed inspired)
BG = "#0d1117"
PANEL_BG = "#161b22"
BORDER = "#30363d"
TEXT = "#e6edf3"
MUTED = "#8b949e"
RED = "#ff7b72"
RED_BG = "#3c1618"
GREEN = "#3fb950"
GREEN_BG = "#132f1e"
CYAN = "#58a6ff"
YELLOW = "#d29922"
PURPLE = "#bc8cff"


def _esc(s: str) -> str:
    return html.escape(s, quote=True)


def _render_lines(lines: List[Tuple[str, str]], x: int, start_y: int, line_h: int = 19) -> str:
    out: List[str] = []
    y = start_y
    for color, txt in lines:
        out.append(
            f'<text x="{x}" y="{y}" fill="{color}" font-family="ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace" '
            f'font-size="12.5" xml:space="preserve">{_esc(txt)}</text>'
        )
        y += line_h
    return "\n  ".join(out)


def render_before_after_run_svg() -> str:
    left_lines = [
        (CYAN, "$ pytest -v"),
        (MUTED, "tests/test_auth.py::test_login_001 PASSED  [  1%]"),
        (MUTED, "tests/test_auth.py::test_login_002 PASSED  [  2%]"),
        (MUTED, "tests/test_auth.py::test_login_003 PASSED  [  3%]"),
        (MUTED, "... [176 more PASSED lines + fixture teardown] ..."),
        (MUTED, "DEBUG: teardown pool connection #28"),
        (MUTED, "DEBUG: teardown pool connection #29"),
        (RED, "FAILED tests/test_auth.py::test_replay_revokes"),
        (MUTED, "  /usr/lib/python3.11/unittest/case.py:59"),
        (MUTED, "  /app/.venv/lib/site-packages/pytest/runner.py:114"),
        (TEXT, '  File "src/auth/refresh.py", line 74, in rotate'),
        (RED, "AssertionError: expected family_revoked=True"),
        (MUTED, ""),
        (YELLOW, "-> Agent reads full refresh.py (420 lines)"),
        (YELLOW, "-> 3,395 tokens stay in context every next turn"),
    ]
    right_lines = [
        (CYAN, "$ ae run -- pytest -v"),
        (GREEN, "$ pytest -v -> exit 1 (240ms, ~3,395 -> ~210 tok, -94%)"),
        (MUTED, "[compressed 214 lines | full_log=.agent-state/logs/...]"),
        (RED, "FAILED tests/test_auth.py::test_replay_revokes"),
        (RED, "AssertionError: expected family_revoked=True"),
        (MUTED, "--- summary ---  1 failed, 180 passed in 1.18s"),
        (MUTED, ""),
        (PURPLE, "# Trace Code Slices (1/1 frame, budget 210 tok)"),
        (CYAN, "## src/auth/refresh.py:74 :: rotate_refresh_token"),
        (TEXT, "  71: if rec['used']:"),
        (TEXT, "  72:     self.store.revoke_family(rec['family_id'])"),
        (RED, ">>> 74:     raise PermissionError('replay detected')"),
        (MUTED, ""),
        (GREEN, "-> Root-cause line already sliced in 1 tool call"),
        (GREEN, "-> Saved ~3,185 tok (~94%) across every follow-up turn"),
    ]

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="960" height="404" viewBox="0 0 960 404" role="img" aria-label="Before and after comparison of pytest output vs ae run">
  <rect width="960" height="404" rx="14" fill="{BG}"/>

  <!-- Left Panel: Without ae -->
  <rect x="16" y="16" width="456" height="372" rx="10" fill="{PANEL_BG}" stroke="{BORDER}" stroke-width="1"/>
  <circle cx="36" cy="36" r="5" fill="#ff5f56"/>
  <circle cx="52" cy="36" r="5" fill="#ffbd2e"/>
  <circle cx="68" cy="36" r="5" fill="#27c93f"/>
  <text x="86" y="40" fill="{TEXT}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="13" font-weight="600">Without ae (raw shell + full file read)</text>
  <rect x="358" y="24" width="102" height="22" rx="11" fill="{RED_BG}" stroke="{RED}" stroke-width="0.8"/>
  <text x="409" y="39" text-anchor="middle" fill="{RED}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace" font-size="11.5" font-weight="700">~3,395 tok</text>
  <line x1="16" y1="56" x2="472" y2="56" stroke="{BORDER}" stroke-width="1"/>
  {_render_lines(left_lines, 28, 82, 19)}

  <!-- Right Panel: With ae -->
  <rect x="488" y="16" width="456" height="372" rx="10" fill="{PANEL_BG}" stroke="{GREEN}" stroke-width="1.2"/>
  <circle cx="508" cy="36" r="5" fill="#ff5f56"/>
  <circle cx="524" cy="36" r="5" fill="#ffbd2e"/>
  <circle cx="540" cy="36" r="5" fill="#27c93f"/>
  <text x="558" y="40" fill="{TEXT}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="13" font-weight="600">With ae run (compressed + crash sliced)</text>
  <rect x="802" y="24" width="130" height="22" rx="11" fill="{GREEN_BG}" stroke="{GREEN}" stroke-width="0.8"/>
  <text x="867" y="39" text-anchor="middle" fill="{GREEN}" font-family="ui-monospace,SFMono-Regular,Menlo,monospace" font-size="11.5" font-weight="700">~210 tok (-94%)</text>
  <line x1="488" y1="56" x2="944" y2="56" stroke="{BORDER}" stroke-width="1"/>
  {_render_lines(right_lines, 500, 82, 19)}
</svg>
"""


def render_audit_doctor_svg() -> str:
    left_lines = [
        (CYAN, "$ ae audit --limit 6"),
        (TEXT, "┌───────────────────────────────────────────┐"),
        (TEXT, "│ AgentEfficiency Session Audit · 6 sess    │"),
        (TEXT, "├───────────────────────────────────────────┤"),
        (YELLOW, "│ Est. Cost  : $4.82 (cache saved ~$11.40)  │"),
        (GREEN, "│ Cache Hit  : ███████████░░░  78.4%        │"),
        (TEXT, "├───────────────────────────────────────────┤"),
        (CYAN, "│ File Reads   ███████████████░░ ~48.2k tok │"),
        (RED, "│ Shell/Tests  █████████████████ ~54.6k tok │"),
        (YELLOW, "│ Repeat Waste ██████░░░░░░░░░░░ ~19.1k tok │"),
        (TEXT, "├───────────────────────────────────────────┤"),
        (TEXT, "│ Top Repeated Reads:                       │"),
        (RED, "│  • auth_service.ts   5x (~9.4k waste)     │"),
        (TEXT, "│ Trend (older 3 vs newer 3):               │"),
        (GREEN, "│  Shell logs   24.1k -> 2.8k   ↓ -88.4%    │"),
        (GREEN, "│  Cost/sess    $1.18 -> $0.42  ↓ -64.4%    │"),
        (TEXT, "└───────────────────────────────────────────┘"),
    ]
    right_lines = [
        (CYAN, "$ ae doctor"),
        (TEXT, "┌───────────────────────────────────────────┐"),
        (GREEN, "│ AgentEfficiency Doctor · Grade B (78/100) │"),
        (TEXT, "├───────────────────────────────────────────┤"),
        (YELLOW, "│ Always-On  : ~6.8k tok/turn (~$4.22/mo)   │"),
        (TEXT, "├───────────────────────────────────────────┤"),
        (CYAN, "│ Rules/Prompt ████░░░░░░░░░░ ~1.4k (21%)   │"),
        (PURPLE, "│ Skill Descs  ██░░░░░░░░░░░░ ~0.6k ( 9%)   │"),
        (RED, "│ MCP Schemas  ██████████████ ~4.8k (70%)   │"),
        (GREEN, "│ Enforcement: ACTIVE (ae_gate)             │"),
        (TEXT, "└───────────────────────────────────────────┘"),
        (MUTED, ""),
        (YELLOW, "Top Actionable Fixes:"),
        (RED, "[HIGH] Use --no-mcp or --profile core (-4.2k)"),
        (YELLOW, "[WARN] Cache-buster UUID found in CLAUDE.md"),
        (MUTED, ""),
        (CYAN, "$ ae savings --statusline"),
        (GREEN, "ae: -142.3k tok (-86%, ~$0.43 saved / 7d)"),
    ]

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="960" height="442" viewBox="0 0 960 442" role="img" aria-label="ae audit session waste receipt and ae doctor context bloat analyzer">
  <rect width="960" height="442" rx="14" fill="{BG}"/>

  <!-- Left Panel: ae audit -->
  <rect x="16" y="16" width="456" height="410" rx="10" fill="{PANEL_BG}" stroke="{BORDER}" stroke-width="1"/>
  <circle cx="36" cy="36" r="5" fill="#ff5f56"/>
  <circle cx="52" cy="36" r="5" fill="#ffbd2e"/>
  <circle cx="68" cy="36" r="5" fill="#27c93f"/>
  <text x="86" y="40" fill="{TEXT}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="13" font-weight="600">ae audit — Real IDE Token Waste &amp; Trends</text>
  <line x1="16" y1="56" x2="472" y2="56" stroke="{BORDER}" stroke-width="1"/>
  {_render_lines(left_lines, 28, 80, 19)}

  <!-- Right Panel: ae doctor + savings -->
  <rect x="488" y="16" width="456" height="410" rx="10" fill="{PANEL_BG}" stroke="{BORDER}" stroke-width="1"/>
  <circle cx="508" cy="36" r="5" fill="#ff5f56"/>
  <circle cx="524" cy="36" r="5" fill="#ffbd2e"/>
  <circle cx="540" cy="36" r="5" fill="#27c93f"/>
  <text x="558" y="40" fill="{TEXT}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif" font-size="13" font-weight="600">ae doctor &amp; ae savings — Bloat Audit + Counter</text>
  <line x1="488" y1="56" x2="944" y2="56" stroke="{BORDER}" stroke-width="1"/>
  {_render_lines(right_lines, 500, 80, 19)}
</svg>
"""


def main() -> int:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    (ASSETS_DIR / "before-after-run.svg").write_text(render_before_after_run_svg(), encoding="utf-8")
    (ASSETS_DIR / "audit-doctor-card.svg").write_text(render_audit_doctor_svg(), encoding="utf-8")
    print(f"Generated SVGs in {ASSETS_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
