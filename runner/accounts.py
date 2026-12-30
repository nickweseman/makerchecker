"""Antigravity credential reading, interactive GUI detection, and headless account switching."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import NO_WINDOW

UNIFIED_TARGET = "gemini:antigravity-unified"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2


@dataclass
class GuiStatus:
    running: bool
    process_count: int
    window_titles: list[str]
    system_idle_ms: int


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def _advapi32() -> Any:
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))]
    adv.CredReadW.restype = wintypes.BOOL
    adv.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
    adv.CredWriteW.restype = wintypes.BOOL
    adv.CredFree.argtypes = [ctypes.c_void_p]
    adv.CredFree.restype = None
    return adv


def read_credential_bytes(target: str) -> bytes | None:
    """Read raw bytes from Windows Credential Manager generic target."""
    if os.name != "nt":
        return None
    adv = _advapi32()
    cred_ptr = ctypes.POINTER(_CREDENTIALW)()
    if not adv.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(cred_ptr)):
        return None
    try:
        cred = cred_ptr.contents
        size = int(cred.CredentialBlobSize)
        if size <= 0 or not cred.CredentialBlob:
            return b""
        return bytes(ctypes.string_at(cred.CredentialBlob, size))
    finally:
        adv.CredFree(cred_ptr)


def write_credential_bytes(target: str, username: str, data: bytes) -> None:
    """Write raw bytes to Windows Credential Manager generic target."""
    if os.name != "nt":
        raise RuntimeError("Windows Credential Manager is only available on Windows")
    adv = _advapi32()
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    cred = _CREDENTIALW()
    cred.Flags = 0
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.UserName = username
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.CredentialBlobSize = len(data)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    if not adv.CredWriteW(ctypes.byref(cred), 0):
        err = ctypes.get_last_error()
        raise OSError(f"CredWriteW failed for '{target}' (WinError {err})")


def get_active_agy_account() -> str | None:
    """Live credential-store read of the active Antigravity account email."""
    raw = read_credential_bytes(UNIFIED_TARGET)
    if not raw:
        return None
    try:
        obj = json.loads(raw.decode("utf-8"))
        email = obj.get("id_token_email")
        return str(email).strip() if email else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def get_system_idle_ms() -> int:
    if os.name != "nt":
        return 0
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    lii = _LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0
    tick = kernel32.GetTickCount()
    return int((tick - lii.dwTime) & 0xFFFFFFFF)


def detect_antigravity_gui() -> GuiStatus:
    """Detect whether the Antigravity desktop GUI is currently running."""
    if os.name != "nt":
        return GuiStatus(running=False, process_count=0, window_titles=[], system_idle_ms=0)
    ps = (
        "$p = Get-Process -Name 'Antigravity' -ErrorAction SilentlyContinue; "
        "$titles = @($p | Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle } | "
        "Select-Object -ExpandProperty MainWindowTitle); "
        "[pscustomobject]@{ count = @($p).Count; titles = $titles } | ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=NO_WINDOW,
    )
    count = 0
    titles: list[str] = []
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            data = json.loads(proc.stdout.strip())
            count = int(data.get("count", 0))
            raw_titles = data.get("titles", [])
            if isinstance(raw_titles, str):
                titles = [raw_titles] if raw_titles else []
            elif isinstance(raw_titles, list):
                titles = [str(t) for t in raw_titles if t]
        except json.JSONDecodeError:
            pass
    return GuiStatus(
        running=count > 0,
        process_count=count,
        window_titles=titles,
        system_idle_ms=get_system_idle_ms(),
    )


def find_agy_switch_exe() -> Path | None:
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if not local_app_data:
        return None
    candidate = Path(local_app_data) / "agy-switch" / "agy-switch.exe"
    return candidate if candidate.exists() else None


def switch_agy_headless(target_email: str) -> str | None:
    """Switch active agy account WITHOUT relaunching Antigravity GUI.

    Refuses to switch if Antigravity GUI is running (never kills Nick's interactive session).
    Returns the previously active email (or None if unchanged / unknown).
    """
    current = get_active_agy_account()
    if current and current.lower() == target_email.lower():
        return current

    gui = detect_antigravity_gui()
    if gui.running:
        raise RuntimeError(
            f"Cannot switch agy account to {target_email}: Antigravity GUI is running "
            f"({gui.process_count} process(es))"
        )

    # Re-save outgoing account's unified credential if a capture already exists
    current_bytes = read_credential_bytes(UNIFIED_TARGET)
    if current_bytes and current:
        outgoing_capture = f"{UNIFIED_TARGET}-{current}"
        if read_credential_bytes(outgoing_capture) is not None:
            write_credential_bytes(outgoing_capture, "antigravity-unified", current_bytes)

    # Switch CLI/app session via agy-switch without launching GUI
    agy_switch = find_agy_switch_exe()
    if not agy_switch:
        raise RuntimeError("agy-switch.exe not found under %LOCALAPPDATA%\\agy-switch")

    proc = subprocess.run(
        [str(agy_switch), "switch", target_email, "--target", "agy"],
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=NO_WINDOW,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"agy-switch failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()}")

    # Restore captured genuine unified credential (preferred, matching switch-agy.ps1)
    captured = read_credential_bytes(f"{UNIFIED_TARGET}-{target_email}")
    if captured:
        write_credential_bytes(UNIFIED_TARGET, "antigravity-unified", captured)

    # Guard verification: live credential-store must now match target_email
    verified = get_active_agy_account()
    if not verified or verified.lower() != target_email.lower():
        raise RuntimeError(
            f"Account switch guard failed: expected '{target_email}', active credential is '{verified}'"
        )
    return current


def restore_agy_account_if_safe(previous_email: str | None) -> bool:
    """Restore Nick's previously active account after a round, unless GUI is now running."""
    if not previous_email:
        return False
    current = get_active_agy_account()
    if current and current.lower() == previous_email.lower():
        return True
    gui = detect_antigravity_gui()
    if gui.running:
        return False
    switch_agy_headless(previous_email)
    return True


class AgyLease:
    """Guards the one machine-wide agy login.

    agy has no --account flag, so sessions may overlap only when they use the SAME account.
    A different account waits until every current session ends; the login is never switched
    under a running session.
    """

    def __init__(
        self,
        active_getter: Callable[[], str | None],
        gui_detector: Callable[[], GuiStatus],
        switcher: Callable[[str], str | None],
        restorer: Callable[[str | None], bool],
    ):
        self.lock = threading.RLock()
        self._active_getter = active_getter
        self._gui_detector = gui_detector
        self._switcher = switcher
        self._restorer = restorer
        self.email: str | None = None
        self.count = 0
        self._restore_to: str | None = None

    def is_free_for(self, email: str) -> bool:
        with self.lock:
            return self.count == 0 or (self.email or "").lower() == email.lower()

    def adopt(self, email: str) -> None:
        """Count a session left running by a previous runner process."""
        with self.lock:
            self.email = email
            self.count += 1

    def acquire(self, email: str) -> tuple[str, str]:
        """Returns ("ok", previous account if switched), ("busy", reason) or ("gui", reason)."""
        with self.lock:
            if not self.is_free_for(email):
                return "busy", f"agy login is in use by {self.email}"
            active = self._active_getter()
            switched_from = ""
            if not active or active.lower() != email.lower():
                if self.count:
                    return "busy", f"agy login changed to {active} while a session was running"
                gui = self._gui_detector()
                if gui.running:
                    return "gui", (
                        f"Antigravity GUI is running ({gui.process_count} process(es)); deferring switch to {email}."
                    )
                switched_from = self._switcher(email) or ""
                self._restore_to = switched_from or None
            self.email = email
            self.count += 1
            return "ok", switched_from

    def release(self) -> tuple[str, bool] | None:
        """End one session. Returns (account, restored) when the last one put a previous login back."""
        with self.lock:
            self.count = max(0, self.count - 1)
            if self.count:
                return None
            self.email = None
            previous, self._restore_to = self._restore_to, None
            if not previous:
                return None
            return previous, self._restorer(previous)
