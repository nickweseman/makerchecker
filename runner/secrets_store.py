"""Values that agents need again and again, kept on this PC only. See AGENTS.md "Local secrets store".

One `<app>.env` file per Worker or Pages project under `<home>/secrets`, outside every repo and
readable only by this Windows user and SYSTEM. Values are never printed; commands report names.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .config import NO_WINDOW, get_home_dir, read_json

MAKER_APP = "maker-cloudflare"  # its CLOUDFLARE_* values go into maker sessions, and nowhere else
MAKER_NAMES = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID")
_APP_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SecretsError(Exception):
    """Message is safe to show: it never holds a value."""


def store_dir(home: Path | None = None) -> Path:
    return (home or get_home_dir()) / "secrets"


def _app_path(app: str, home: Path | None) -> Path:
    if not _APP_RE.match(app):
        raise SecretsError("App names use lowercase letters, digits and dashes")
    return store_dir(home) / f"{app}.env"


def ensure_store(home: Path | None = None) -> Path:
    """Create the folder and cut it off from inherited permissions before anything is written to it."""
    path = store_dir(home)
    if path.is_dir():
        return path
    path.mkdir(parents=True)
    if os.name == "nt":
        user = f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}"
        proc = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F"],
            capture_output=True, text=True, creationflags=NO_WINDOW,
        )
        if proc.returncode:
            path.rmdir()
            raise SecretsError(f"Could not restrict access to {path}")
    return path


def read_app(app: str, home: Path | None = None) -> dict[str, str]:
    path = _app_path(app, home)
    if not path.is_file():
        return {}
    pairs = (line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)
    return {name: value for name, value in pairs}


def set_value(app: str, name: str, value: str, home: Path | None = None) -> None:
    if not _NAME_RE.match(name):
        raise SecretsError("Not a valid setting name")
    value = value.strip()
    if not value or not value.isprintable():
        raise SecretsError(f"{name}: the value is empty or is not one line of text; nothing was saved")
    if name.endswith("_API_TOKEN") and (len(value) < 30 or re.search(r"\s", value)):
        raise SecretsError(f"{name}: that does not look like an API token; nothing was saved")
    path = _app_path(app, home)
    ensure_store(home)
    values = {**read_app(app, home), name: value}
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write("".join(f"{k}={v}\n" for k, v in sorted(values.items())))
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(10):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.05)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def list_names(home: Path | None = None) -> dict[str, dict[str, str]]:
    """{app: {name: "stored" or why it is missing}} from the files plus `needed.json`."""
    folder = store_dir(home)
    out = {p.stem: dict.fromkeys(read_app(p.stem, home), "stored") for p in sorted(folder.glob("*.env"))}
    for app, names in read_json(folder / "needed.json", default={}).items():
        for name, note in names.items():
            out.setdefault(app, {}).setdefault(name, f"missing: {note}")
    return out


def maker_env(home: Path | None = None) -> dict[str, str]:
    """Cloudflare login for a maker session, or {} until a token is stored."""
    values = read_app(MAKER_APP, home)
    return {n: values[n] for n in MAKER_NAMES if n in values} if values.get("CLOUDFLARE_API_TOKEN") else {}


def read_clipboard() -> str:
    return subprocess.run(
        ["powershell", "-NoProfile", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"],
        capture_output=True, text=True, encoding="utf-8", creationflags=NO_WINDOW,
    ).stdout


def clear_clipboard() -> None:
    subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command",
         "Add-Type -AssemblyName System.Windows.Forms; [Windows.Forms.Clipboard]::Clear()"],
        capture_output=True, creationflags=NO_WINDOW,
    )


def put_in_cloudflare(app: str, names: list[str], pages: bool = False, home: Path | None = None) -> None:
    """`wrangler secret put` from the store. The value goes over stdin, so it is on no command line."""
    values = read_app(app, home)
    missing = [n for n in names if n not in values]
    if missing:
        raise SecretsError(f"Not in the store for {app}: {', '.join(missing)}")
    npx = shutil.which("npx")
    if not npx:
        raise SecretsError("npx was not found on PATH")
    maker = maker_env(home)
    for name in names:
        target = ["pages", "secret", "put", name, "--project-name", app] if pages else ["secret", "put", name, "--name", app]
        try:
            proc = subprocess.run(
                [npx, "--yes", "wrangler", *target], input=values[name], capture_output=True, text=True, encoding="utf-8",
                errors="replace", env={**os.environ, **maker}, timeout=120, creationflags=NO_WINDOW,
            )
        except subprocess.TimeoutExpired:
            raise SecretsError(f"wrangler timed out while setting {name} on {app}") from None
        if proc.returncode:
            detail = proc.stderr or proc.stdout
            for secret in (values[name], maker.get("CLOUDFLARE_API_TOKEN", "")):
                if secret:
                    detail = detail.replace(secret, "<value>")
            raise SecretsError(f"wrangler could not set {name} on {app}: {detail.strip()[-600:]}")
