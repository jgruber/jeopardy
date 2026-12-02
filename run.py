"""Entry point.

    python run.py [--host 0.0.0.0] [--port 8000] [--reload]
"""

from __future__ import annotations

import argparse

import uvicorn


def main() -> None:
    ap = argparse.ArgumentParser(description="JParty web app")
    ap.add_argument("--host", default="0.0.0.0",
                    help="Bind host (default 0.0.0.0, LAN-reachable)")
    ap.add_argument("--port", type=int, default=8000, help="Port (default 8000)")
    ap.add_argument("--reload", action="store_true", help="Dev auto-reload")
    args = ap.parse_args()
    uvicorn.run("server.main:app", host=args.host, port=args.port, reload=args.reload)


if __name__ == "__main__":
    main()
