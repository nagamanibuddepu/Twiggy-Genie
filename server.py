"""Entrypoint for Twiggy Genie server."""
from __future__ import annotations

import argparse
import socket
import sys

import uvicorn

from app.config import HOST, PORT
from app.main import app


def _is_port_in_use(host: str, port: int) -> bool:
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((probe_host, port)) == 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Twiggy Genie server.")
    parser.add_argument("--host", default=HOST, help="Bind host (default from HOST env or 0.0.0.0)")
    parser.add_argument("--port", type=int, default=PORT, help="Bind port (default from PORT env or 8000)")
    args = parser.parse_args()

    if _is_port_in_use(args.host, args.port):
        print(
            f"Port {args.port} is already in use (another server instance is already running at http://localhost:{args.port}).\n"
            f"Stop the existing server or run on another port: python server.py --port {args.port + 1}",
            file=sys.stderr,
        )
        sys.exit(1)

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
