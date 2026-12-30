"""CLI entrypoint for the Maker-Checker runner (`python -m runner ...`)."""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import accounts, notify, quota, secrets_store, selfupdate
from .config import (
    RunnerLock,
    configure_windowless_stdio,
    get_config_path,
    get_home_dir,
    get_state_path,
    init_default_config,
    load_config,
)
from .github_ops import GitHubClient
from .loop import RunnerEngine
from .state import choose_next_assignment, load_state


def cmd_status(args: argparse.Namespace) -> int:
    home = get_home_dir()
    active_agy = accounts.get_active_agy_account()
    gui = accounts.detect_antigravity_gui()
    cfg_path = get_config_path(home)
    cfg_exists = cfg_path.exists()
    cfg = load_config(home) if cfg_exists else None
    state = load_state(home)

    out = {
        "home": str(home),
        "config_path": str(cfg_path),
        "config_exists": cfg_exists,
        "state_path": str(get_state_path(home)),
        "active_agy_account": active_agy,
        "antigravity_gui": {
            "running": gui.running,
            "process_count": gui.process_count,
            "window_titles": gui.window_titles,
            "system_idle_ms": gui.system_idle_ms,
        },
        "agy_exe": str(quota.find_agy_exe() or ""),
        "claude_exe": str(quota.find_claude_exe() or ""),
        "grok_exe": str(quota.find_grok_exe() or ""),
        "next_assignment": choose_next_assignment(cfg, state) if cfg else None,
        "watched_repos": [w.repo for w in cfg.watched_repos] if cfg else [],
        "runner_state": state.get("runner"),
        "in_flight": state.get("in_flight"),
        "parked_count": len(state.get("parked") or {}),
    }
    if args.check_quota:
        q_out = {}
        q_out["claude"] = quota.check_claude_quota().to_dict()
        q_out["grok"] = quota.check_grok_quota().to_dict()
        if active_agy:
            q_out[f"agy:{active_agy}"] = quota.check_agy_quota(f"agy:{active_agy}", allow_switch=False).to_dict()
        out["live_quotas"] = q_out

    print(json.dumps(out, indent=2))
    return 0


def cmd_init_config(args: argparse.Namespace) -> int:
    path = init_default_config(overwrite=args.force)
    print(f"Config ready at: {path}")
    return 0


def cmd_ensure_labels(args: argparse.Namespace) -> int:
    gh = GitHubClient()
    created = gh.ensure_labels(args.repo)
    print(json.dumps({"repo": args.repo, "created": created}))
    return 0


def cmd_once(_args: argparse.Namespace) -> int:
    home = get_home_dir()
    with RunnerLock(home):
        engine = RunnerEngine(home=home, alerts=notify.take_config_from_env())
        state = engine.run_once()
        print(json.dumps({"status": state["runner"], "queue_len": len(state["queue"]), "parked": len(state["parked"])}, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    engine = RunnerEngine(home=get_home_dir(), alerts=notify.take_config_from_env(), updater=selfupdate.Updater())
    engine.run_forever(replace=bool(getattr(args, "replace", False)))
    return 0


def cmd_secrets(args: argparse.Namespace) -> int:
    """Reports names only. No subcommand prints a value."""
    try:
        if args.action == "list":
            print(json.dumps({"folder": str(secrets_store.store_dir()), "apps": secrets_store.list_names()}, indent=2))
        elif args.action == "set":
            if args.from_env:
                value = os.environ.get(args.from_env, "")
            else:
                value = secrets_store.read_clipboard()
            secrets_store.set_value(args.app, args.name, value)
            if not args.from_env:
                secrets_store.clear_clipboard()
            print(f"Stored {args.name} for {args.app}" + ("" if args.from_env else "; clipboard cleared"))
        else:
            secrets_store.put_in_cloudflare(args.app, args.names, pages=args.pages)
            print(f"Set on {args.app}: {', '.join(args.names)}")
    except secrets_store.SecretsError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    configure_windowless_stdio("runner_console.log")
    parser = argparse.ArgumentParser(prog="python -m runner", description="Maker-Checker Runner")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show live runner, account, GUI, and optional quota status")
    p_status.add_argument("--check-quota", action="store_true", help="Also query live Claude + active agy quotas")
    p_status.set_defaults(func=cmd_status)

    p_init = sub.add_parser("init-config", help="Create default config.json under %%USERPROFILE%%\\makerchecker")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config.json")
    p_init.set_defaults(func=cmd_init_config)

    p_labels = sub.add_parser("ensure-labels", help="Auto-create the 4 state labels on a GitHub repo")
    p_labels.add_argument("repo", help="GitHub repo slug (owner/name)")
    p_labels.set_defaults(func=cmd_ensure_labels)

    p_once = sub.add_parser("once", help="Run a single poll-and-dispatch cycle")
    p_once.set_defaults(func=cmd_once)

    p_run = sub.add_parser("run", help="Run the continuous polling loop")
    p_run.add_argument("--replace", action="store_true", help="Terminate any existing runner PID before starting")
    p_run.set_defaults(func=cmd_run)

    p_sec = sub.add_parser("secrets", help="Local secrets store (names only are ever shown)")
    actions = p_sec.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="Show which names are stored or missing, per app")
    p_set = actions.add_parser("set", help="Store one value from the clipboard, then clear the clipboard")
    p_set.add_argument("app")
    p_set.add_argument("name")
    p_set.add_argument("--from-env", metavar="VAR", help="Copy from this environment variable instead")
    p_put = actions.add_parser("put", help="Set stored values as Cloudflare secrets through wrangler")
    p_put.add_argument("app", help="Worker name, or Pages project name with --pages")
    p_put.add_argument("names", nargs="+")
    p_put.add_argument("--pages", action="store_true")
    p_sec.set_defaults(func=cmd_secrets)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
