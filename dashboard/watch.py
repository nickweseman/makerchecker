"""Emails once when the runner has gone quiet. The runner cannot report this itself."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from runner import notify
from runner.config import atomic_write_json, read_json, utc_now_iso
from runner.state import load_state

CHECK_SECONDS = 300
QUIET_SECONDS = 30 * 60


class RunnerWatch:
    """The quiet time counts only while this PC is awake: a gap between two checks means it slept."""

    def __init__(
        self, home: Path, alerts: notify.AlertConfig, send: Callable[..., str] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.home, self.alerts, self.clock = home, alerts, clock
        self.send = send or notify.send_email
        self.record = home / "runner_watch.json"  # so that a dashboard restart does not repeat the email
        self.quiet_for = 0.0
        self.last_check: float | None = None

    def check(self) -> str:
        """One look. Returns "ok", "quiet", "sent", "already sent" or "failed"."""
        now = self.clock()
        awake = min(now - self.last_check, CHECK_SECONDS * 2) if self.last_check is not None else 0.0
        if awake >= CHECK_SECONDS * 2:
            awake, self.quiet_for = 0.0, 0.0  # slept: give the runner time to catch up
        self.last_check = now
        runner = load_state(self.home).get("runner") or {}
        last_poll = str(runner.get("last_poll_at") or "")
        failing = runner.get("status") == "error"
        try:
            age = now - datetime.fromisoformat(last_poll.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
        except ValueError:
            age = float("inf")
        if age < QUIET_SECONDS and not failing:
            self.quiet_for = 0.0
            self.record.unlink(missing_ok=True)
            return "ok"
        self.quiet_for += awake
        if self.quiet_for < QUIET_SECONDS:
            return "quiet"
        if read_json(self.record, default={}).get("sent_at"):
            return "already sent"
        why = f"Its last error: {runner.get('status_reason')}" if failing else "It has not checked GitHub in that time."
        text = (
            f"The maker-checker runner has done nothing useful for at least {QUIET_SECONDS // 60} minutes.\n{why}\n"
            f"Last finished check: {last_poll or 'never'}\n\n"
            "To restart it, run the MakerChecker-Runner task in Task Scheduler.\n\n"
            f"Dashboard: {notify.DASHBOARD_NEEDS_NICK_URL}\n"
        )
        try:
            self.send(self.alerts, "[MC] The runner has gone quiet", text)
        except Exception as exc:  # tried again at the next check
            print(f"Runner watch: email failed: {type(exc).__name__}", flush=True)
            return "failed"
        atomic_write_json(self.record, {"sent_at": utc_now_iso()})
        return "sent"

    def run_forever(self) -> None:
        while True:
            try:
                self.check()
            except Exception as exc:
                print(f"Runner watch: {type(exc).__name__}: {exc}", flush=True)
            time.sleep(CHECK_SECONDS)


def start(home: Path) -> bool:
    """Start watching in the background. False if email is off. Always takes the token out of the environment."""
    alerts = notify.take_config_from_env()
    if alerts.disabled_reason:
        print(f"Runner watch is off: {alerts.disabled_reason}", flush=True)
        return False
    threading.Thread(target=RunnerWatch(home, alerts).run_forever, name="runner-watch", daemon=True).start()
    return True
