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
    # proxy_headers=True + forwarded_allow_ips="*" so a reverse proxy
    # (Traefik in prod on compute3, nginx anywhere else) can set
    # X-Forwarded-Proto / X-Forwarded-Host and the app sees the real
    # public URL on request.url.* instead of the container's internal
    # IP + port. When the server is hit directly (same-LAN dev), these
    # headers are absent and request.url reflects the direct bind.
    # sio_app wraps the FastAPI app with the Socket.IO server; all
    # FastAPI routes (HTTP + raw /ws/* endpoints) are still reachable.
    # Socket.IO itself owns /socket.io/.
    uvicorn.run(
        "server.main:sio_app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
