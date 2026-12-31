"""CLI entrypoint for the Maker-Checker PC-hosted dashboard (`python -m dashboard`)."""

from __future__ import annotations

import argparse
import os
import sys

from runner.config import (
    atomic_write_json,
    configure_windowless_stdio,
    get_home_dir,
    read_json,
    terminate_pid,
    utc_now_iso,
)

from .oauth import OAuthProvider
from .server import DEFAULT_HOST, DEFAULT_PORT, create_server
from .watch import start as start_runner_watch


def main(argv: list[str] | None = None) -> int:
    configure_windowless_stdio("dashboard.log")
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
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Terminate any existing dashboard PID before binding",
    )
    parser.add_argument(
        "--mint-token",
        action="store_true",
        help="Mint/rotate the static MCP bearer token (stores scrypt hash in Credential Manager and copies plaintext to clipboard)",
    )
    parser.add_argument(
        "--revoke-oauth",
        action="store_true",
        help="Immediately revoke all OAuth 2.1 access and refresh tokens (static bearer token unaffected)",
    )
    args = parser.parse_args(argv)

    if args.mint_token:
        provider = OAuthProvider()
        provider.mint_bearer_token(clipboard=True)
        print("Minted new MCP bearer token: scrypt hash stored in Windows Credential Manager; raw token copied to clipboard.", flush=True)
        return 0

    if args.revoke_oauth:
        provider = OAuthProvider()
        provider.revoke_all_oauth_grants()
        print("Revoked all OAuth 2.1 grants and rotated signing key (static bearer token unaffected).", flush=True)
        return 0

    pid_path = get_home_dir() / "dashboard.pid"
    if args.replace and pid_path.exists():
        existing = read_json(pid_path, default={})
        old_pid = int(existing.get("pid", 0)) if isinstance(existing, dict) else 0
        if old_pid:
            terminate_pid(old_pid)

    server = create_server(host=args.host, port=args.port)
    atomic_write_json(pid_path, {"pid": os.getpid(), "started_at": utc_now_iso(), "port": args.port})
    start_runner_watch(get_home_dir())
    print(f"Maker-Checker dashboard listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        try:
            existing = read_json(pid_path, default={})
            if isinstance(existing, dict) and existing.get("pid") == os.getpid():
                pid_path.unlink(missing_ok=True)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
