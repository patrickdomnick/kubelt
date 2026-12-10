"""Run the hub: ``python -m kublet_hub [--config config.yml] [--port 8199]``.

``KUBLET_MODE`` picks what runs: ``home`` (default) is the LAN hub with every source, the photo
publisher and /admin; ``frame`` is the sealed internet-facing frame server (see frame.py), which
imports nothing but the stdlib and aiohttp.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys


def main() -> None:
    mode = os.environ.get("KUBLET_MODE", "home").strip().lower()
    if mode == "frame":
        from .frame import main as frame_main

        frame_main()
        return
    if mode != "home":
        sys.exit(f"KUBLET_MODE must be home or frame, not {mode!r}")

    from aiohttp import web

    from .config import load
    from .hub import Hub
    from .web import make_app

    parser = argparse.ArgumentParser(prog="kublet-hub", description=__doc__)
    parser.add_argument("--config", help="config.yml (default: $KUBLET_HUB_CONFIG or ./config.yml)")
    parser.add_argument("--port", type=int, help="override hub.port")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load(args.config)
    if args.port:
        config.port = args.port
    web.run_app(make_app(Hub(config)), host=args.host, port=config.port, access_log=None)


if __name__ == "__main__":
    main()
