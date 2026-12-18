#!/usr/bin/env python3
"""Initialize a live PkDE discovery session from the user's prompt and start the dashboard server."""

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
        f"start_live_session.py: cannot locate the PkDE repository root above {here} "
        "(expected sibling 'pkde_plugin/' and 'tools/pkde/' directories)"
    )


REPO_ROOT = _resolve_repo_root()
for _p in (str(REPO_ROOT / "tools"), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pkde_plugin.tool_bridge import pkde_bootstrap_session  # noqa: E402


def main() -> int:
    import os

    default_host = os.environ.get("PKDE_DASHBOARD_HOST", "127.0.0.1").strip() or "127.0.0.1"
    parser = argparse.ArgumentParser(
        description="Bootstrap a PkDE session from the user prompt and start the live dashboard server on 127.0.0.1:8765."
    )
    parser.add_argument(
        "--prompt",
        required=True,
        help="User prompt or scientific question initiating the discovery session.",
    )
    parser.add_argument(
        "--program-name",
        default=None,
        help="Optional program display name.",
    )
    parser.add_argument(
        "--stage",
        type=int,
        default=None,
        help="Optional initial stage number (0-4).",
    )
    parser.add_argument("--target", default=None, help="Optional target gene/protein symbol.")
    parser.add_argument("--indication", default=None, help="Optional disease indication.")
    parser.add_argument("--modality", default=None, help="Optional therapeutic modality.")
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Clear prior raw/, findings/, and control-plane state in the workspace first.",
    )
    parser.add_argument(
        "--project",
        default=None,
        help="Optional PkDE project workspace directory override.",
    )
    parser.add_argument(
        "--host",
        default=default_host,
        help="Host interface to bind (default: 127.0.0.1 or $PKDE_DASHBOARD_HOST).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port to bind (default: 8765 or $PKDE_DASHBOARD_PORT).",
    )
    parser.add_argument(
        "--no-serve",
        action="store_true",
        help="Build the initial dashboard without starting the background HTTP/SSE server.",
    )
    args = parser.parse_args()
    if args.stage is not None and not (0 <= args.stage <= 4):
        parser.error("--stage must be between 0 and 4")
    if args.port is None:
        raw_port = os.environ.get("PKDE_DASHBOARD_PORT", "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(
                    f"PKDE_DASHBOARD_PORT must be an integer between 1 and 65535 (got {raw_port!r})"
                )
        else:
            args.port = 8765
    if not (1 <= args.port <= 65535):
        parser.error("--port / PKDE_DASHBOARD_PORT must be between 1 and 65535")

    res = pkde_bootstrap_session(
        prompt=args.prompt,
        program_name=args.program_name,
        stage=args.stage,
        project_dir=args.project,
        host=args.host,
        port=args.port,
        start_server=not args.no_serve,
        fresh=args.fresh,
        target=args.target,
        indication=args.indication,
        modality=args.modality,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
