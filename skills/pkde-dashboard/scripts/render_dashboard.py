#!/usr/bin/env python3
"""Render the self-contained PkDE Interactive Scientific Dashboard HTML."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

def _resolve_repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pkde_plugin").is_dir() and (parent / "tools" / "pkde").is_dir():
            return parent
    raise SystemExit(
        f"render_dashboard.py: cannot locate the PkDE repository root above {here} "
        "(expected sibling 'pkde_plugin/' and 'tools/pkde/' directories)"
    )


REPO_ROOT = _resolve_repo_root()
for _p in (str(REPO_ROOT / "tools"), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pkde_plugin.tool_bridge import pkde_render_dashboard  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build the self-contained PkDE Interactive Scientific Dashboard HTML."
    )
    parser.add_argument(
        "--project",
        default=None,
        help="Optional PkDE project workspace directory override.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Optional output path for dashboard.html.",
    )
    args = parser.parse_args()

    res = pkde_render_dashboard(
        project_dir=args.project,
        output_path=args.output,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
