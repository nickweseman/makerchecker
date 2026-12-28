"""CLI entrypoint for the Maker-Checker PC-hosted dashboard (`python -m dashboard`)."""

from __future__ import annotations

import argparse
import os
import sys

from .server import DEFAULT_HOST, DEFAULT_PORT, create_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m dashboard", description="Maker-Checker Dashboard Server")
    parser.add_argument(
        "--host",
        default=os.environ.get("MAKERCHECKER_DASHBOARD_HOST", DEFAULT_HOST),
        help=f"Bind address (default: {DEFAULT_HOST} loopback only)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("MAKERCHECKER_DASHBOARD_PORT", str(DEFAULT_PORT))),
        help=f"Port (default: {DEFAULT_PORT})",
    )
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port)
    print(f"Maker-Checker dashboard listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
