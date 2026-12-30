"""Dual-auth (scrypt-hashed static Bearer token + OAuth 2.1 PKCE S256) for Maker-Checker MCP."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from runner import accounts
from runner.config import NO_WINDOW, atomic_write_json, get_home_dir, read_json

DEFAULT_PUBLIC_ORIGIN = "https://makerchecker.nickweseman.com"

SCOPE_READ = "makerchecker:read"
SCOPE_WRITE = "makerchecker:write"
ALL_SCOPES = (SCOPE_READ, SCOPE_WRITE)
DEFAULT_SCOPES = (SCOPE_READ,)

CRED_BEARER_HASH = "makerchecker:mcp-bearer-hash"
CRED_SIGNING_KEY = "makerchecker:oauth-signing-key"
CRED_STATIC_CLIENT_SECRET_HASH = "makerchecker:oauth-static-client-secret-hash"

ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600
AUTH_CODE_TTL_SECONDS = 300
CSRF_TTL_SECONDS = 600
DCR_RATE_LIMIT_MAX = 10
DCR_RATE_LIMIT_WINDOW_SECONDS = 60
DCR_MAX_CLIENTS = 50


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


def hash_secret(plaintext: str) -> str:
    """Hash a secret with scrypt; returns self-describing string."""
    salt = secrets.token_bytes(16)
    n, r, p = 16384, 8, 1
    dk = hashlib.scrypt(plaintext.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${_b64url_encode(salt)}${_b64url_encode(dk)}"


def verify_secret(plaintext: str, stored_hash: str) -> bool:
    """Constant-time verification of a secret against a scrypt hash."""
    if not plaintext or not stored_hash:
        return False
    parts = stored_hash.strip().split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = _b64url_decode(parts[4])
        expected_dk = _b64url_decode(parts[5])
        actual_dk = hashlib.scrypt(plaintext.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected_dk))
        return hmac.compare_digest(actual_dk, expected_dk)
    except Exception:
        return False


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def copy_to_clipboard(text: str) -> None:
    """Copy text directly to Windows clipboard via clip.exe without printing to stdout."""
    if os.name != "nt":
        raise RuntimeError("Clipboard copy via clip.exe is only supported on Windows")
    subprocess.run(
        ["clip.exe"],
        input=text.encode("utf-8"),
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
    )


class SecretStore:
    """Stores hashed credentials and signing keys in Windows Credential Manager (or local JSON in tests)."""

    def __init__(self, home: Path | None = None, use_credential_manager: bool | None = None):
        self.home = home or get_home_dir()
        if use_credential_manager is None:
            # Use Windows Credential Manager in production (default home on Windows);
            # use isolated file store when tests pass a custom temp home.
            self.use_credential_manager = os.name == "nt" and self.home.resolve() == get_home_dir().resolve()
        else:
            self.use_credential_manager = use_credential_manager
        self._file_path = self.home / "oauth_secrets.json"

    def get(self, target: str) -> str | None:
        if self.use_credential_manager:
            raw = accounts.read_credential_bytes(target)
            if raw is None:
                return None
            return raw.decode("utf-8").strip() or None
        data = read_json(self._file_path, default={})
        if isinstance(data, dict):
            val = data.get(target)
            return str(val).strip() if val else None
        return None

    def set(self, target: str, value: str) -> None:
        if self.use_credential_manager:
            accounts.write_credential_bytes(target, "makerchecker", value.encode("utf-8"))
            return
        data = read_json(self._file_path, default={})
        if not isinstance(data, dict):
            data = {}
        data[target] = value
        atomic_write_json(self._file_path, data)


@dataclass
class AuthContext:
    kind: str  # "bearer" or "oauth"
    scopes: frozenset[str]
    subject: str = "nick"
    client_id: str | None = None


def _is_valid_redirect_uri(uri: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(uri)
        if parsed.scheme == "https" and parsed.netloc:
            return True
        if parsed.scheme == "http" and (parsed.hostname or "").lower() in ("localhost", "127.0.0.1", "::1"):
            return True
        return False
    except Exception:
        return False


def _parse_cookies(cookie_header: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not cookie_header:
        return out
    for part in cookie_header.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


class OAuthProvider:
    """Pure-stdlib OAuth 2.1 (PKCE S256, DCR, rotating refresh tokens) + scrypt-hashed Bearer auth."""

    def __init__(
        self,
        home: Path | None = None,
        public_origin: str | None = None,
        use_credential_manager: bool | None = None,
        bearer_token_override: str | None = None,
    ):
        self.home = home or get_home_dir()
        origin = (public_origin or os.environ.get("MAKERCHECKER_PUBLIC_ORIGIN") or DEFAULT_PUBLIC_ORIGIN).strip()
        self.public_origin = origin.rstrip("/")
        self.resource_url = f"{self.public_origin}/mcp"
        self.store = SecretStore(home=self.home, use_credential_manager=use_credential_manager)
        self._store_path = self.home / "oauth_store.json"
        self._lock = threading.Lock()
        self._auth_codes: dict[str, dict[str, Any]] = {}
        self._csrf_tokens: dict[str, dict[str, Any]] = {}
        self._dcr_timestamps: dict[str, list[float]] = {}

        if bearer_token_override is not None:
            self.store.set(CRED_BEARER_HASH, hash_secret(bearer_token_override))
        else:
            self._migrate_legacy_plaintext_token()

        # Ensure a signing key exists for OAuth JWTs
        if not self.store.get(CRED_SIGNING_KEY):
            self.store.set(CRED_SIGNING_KEY, _b64url_encode(secrets.token_bytes(32)))

    def _migrate_legacy_plaintext_token(self) -> None:
        """If legacy plaintext `<home>/mcp_token` exists, hash it into SecretStore and delete plaintext."""
        legacy = self.home / "mcp_token"
        if legacy.exists():
            raw = legacy.read_text(encoding="utf-8").strip()
            if raw and not self.store.get(CRED_BEARER_HASH):
                self.store.set(CRED_BEARER_HASH, hash_secret(raw))
            try:
                legacy.unlink()
            except OSError:
                pass

    def mint_bearer_token(self, clipboard: bool = False) -> str:
        """Generate a new static bearer token, persist ONLY its scrypt hash, optionally copy to clipboard."""
        token = secrets.token_urlsafe(32)
        self.store.set(CRED_BEARER_HASH, hash_secret(token))
        if clipboard:
            copy_to_clipboard(token)
        return token

    def has_bearer_token(self) -> bool:
        return bool(os.environ.get("MAKERCHECKER_MCP_TOKEN", "").strip() or self.store.get(CRED_BEARER_HASH))

    def www_authenticate_header(self) -> str:
        return (
            f'Bearer realm="makerchecker-mcp", '
            f'resource_metadata="{self.public_origin}/.well-known/oauth-protected-resource"'
        )

    # ── Discovery metadata ───────────────────────────────────────────────

    def protected_resource_metadata(self) -> dict[str, Any]:
        return {
            "resource": self.resource_url,
            "authorization_servers": [self.public_origin],
            "scopes_supported": list(ALL_SCOPES),
            "bearer_methods_supported": ["header"],
        }

    def authorization_server_metadata(self) -> dict[str, Any]:
        return {
            "issuer": self.public_origin,
            "authorization_endpoint": f"{self.public_origin}/oauth/authorize",
            "token_endpoint": f"{self.public_origin}/oauth/token",
            "registration_endpoint": f"{self.public_origin}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "scopes_supported": list(ALL_SCOPES),
        }

    # ── Persistent OAuth store (clients + hashed refresh tokens) ─────────

    def _load_oauth_store(self) -> dict[str, Any]:
        raw = read_json(self._store_path, default={})
        if not isinstance(raw, dict):
            raw = {}
        raw.setdefault("clients", {})
        raw.setdefault("refresh_tokens", {})
        raw.setdefault("revoked_families", [])
        return raw

    def _save_oauth_store(self, data: dict[str, Any]) -> None:
        atomic_write_json(self._store_path, data)

    def revoke_all_oauth_grants(self) -> None:
        """Instantly revoke all OAuth access & refresh tokens without affecting the static bearer token."""
        with self._lock:
            self.store.set(CRED_SIGNING_KEY, _b64url_encode(secrets.token_bytes(32)))
            self._auth_codes.clear()
            data = self._load_oauth_store()
            data["refresh_tokens"] = {}
            data["revoked_families"] = []
            self._save_oauth_store(data)

    def _get_client(self, client_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
        # Optional pre-configured static client fallback
        static_id = os.environ.get("MAKERCHECKER_OAUTH_STATIC_CLIENT_ID", "").strip()
        if static_id and hmac.compare_digest(client_id, static_id):
            raw_uris = os.environ.get("MAKERCHECKER_OAUTH_STATIC_REDIRECT_URIS", "").strip()
            uris = [u.strip() for u in raw_uris.split(",") if u.strip()]
            secret_hash = self.store.get(CRED_STATIC_CLIENT_SECRET_HASH)
            env_secret = os.environ.get("MAKERCHECKER_OAUTH_STATIC_CLIENT_SECRET", "").strip()
            return {
                "client_id": static_id,
                "client_name": "Static OAuth Client",
                "redirect_uris": uris,
                "token_endpoint_auth_method": "client_secret_post" if (secret_hash or env_secret) else "none",
                "client_secret_hash": secret_hash,
                "client_secret_env": env_secret,
                "static": True,
            }
        client = data.get("clients", {}).get(client_id)
        return client if isinstance(client, dict) else None

    # ── Dynamic Client Registration (RFC 7591) ───────────────────────────

    def register_client(self, body: dict[str, Any], remote_ip: str = "127.0.0.1") -> tuple[int, dict[str, Any]]:
        now = time.time()
        with self._lock:
            hits = [t for t in self._dcr_timestamps.get(remote_ip, []) if now - t < DCR_RATE_LIMIT_WINDOW_SECONDS]
            if len(hits) >= DCR_RATE_LIMIT_MAX:
                return 429, {"error": "too_many_requests", "error_description": "DCR rate limit exceeded"}
            hits.append(now)
            self._dcr_timestamps[remote_ip] = hits

            data = self._load_oauth_store()
            if len(data["clients"]) >= DCR_MAX_CLIENTS:
                return 429, {"error": "too_many_requests", "error_description": "Registered client cap reached"}

            redirect_uris = body.get("redirect_uris")
            if not isinstance(redirect_uris, list) or not redirect_uris:
                return 400, {"error": "invalid_redirect_uri", "error_description": "redirect_uris must be a non-empty array"}
            cleaned_uris: list[str] = []
            for uri in redirect_uris:
                if not isinstance(uri, str) or not _is_valid_redirect_uri(uri.strip()):
                    return 400, {"error": "invalid_redirect_uri", "error_description": f"Invalid redirect_uri: {uri!r}"}
                cleaned_uris.append(uri.strip())

            auth_method = str(body.get("token_endpoint_auth_method") or "none").strip()
            if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
                return 400, {"error": "invalid_client_metadata", "error_description": f"Unsupported auth method: {auth_method}"}

            client_name = str(body.get("client_name") or "MCP Client").strip()[:120]
            client_id = f"mc_cli_{secrets.token_hex(12)}"
            client_secret: str | None = None
            secret_hash: str | None = None
            if auth_method != "none":
                client_secret = secrets.token_urlsafe(32)
                secret_hash = hash_secret(client_secret)

            record = {
                "client_id": client_id,
                "client_name": client_name,
                "redirect_uris": cleaned_uris,
                "token_endpoint_auth_method": auth_method,
                "client_secret_hash": secret_hash,
                "created_at": int(now),
            }
            data["clients"][client_id] = record
            self._save_oauth_store(data)

            resp: dict[str, Any] = {
                "client_id": client_id,
                "client_name": client_name,
                "redirect_uris": cleaned_uris,
                "token_endpoint_auth_method": auth_method,
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "client_id_issued_at": int(now),
            }
            if client_secret is not None:
                resp["client_secret"] = client_secret
                resp["client_secret_expires_at"] = 0
            return 201, resp

    # ── Authorization & Consent Screen (behind Cloudflare Access PIN) ────

    def _validate_authorize_params(self, params: dict[str, str], data: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        response_type = params.get("response_type", "").strip()
        if response_type != "code":
            return None, "unsupported_response_type: only 'code' is supported"
        client_id = params.get("client_id", "").strip()
        client = self._get_client(client_id, data)
        if not client:
            return None, "invalid_client: unknown client_id"
        redirect_uri = params.get("redirect_uri", "").strip()
        if not redirect_uri or redirect_uri not in client.get("redirect_uris", []):
            return None, "invalid_redirect_uri: redirect_uri does not match registered client"
        code_challenge = params.get("code_challenge", "").strip()
        code_challenge_method = params.get("code_challenge_method", "").strip()
        if not code_challenge or code_challenge_method != "S256":
            return None, "invalid_request: PKCE with code_challenge_method=S256 is required"
        return client, None

    def render_authorize_page(self, params: dict[str, str]) -> tuple[int, str, str | None]:
        """Validate OAuth authorize query params and render CSRF-protected consent HTML."""
        with self._lock:
            data = self._load_oauth_store()
            client, err = self._validate_authorize_params(params, data)
            if err or not client:
                return 400, f"<h1>OAuth Error</h1><p>{html.escape(err or 'Invalid request')}</p>", None

            csrf_token = secrets.token_urlsafe(24)
            now = time.time()
            # Prune expired CSRF tokens
            self._csrf_tokens = {k: v for k, v in self._csrf_tokens.items() if v["exp"] > now}
            self._csrf_tokens[csrf_token] = {"exp": now + CSRF_TTL_SECONDS}

            requested_scopes = [s for s in params.get("scope", "").split() if s in ALL_SCOPES]
            read_checked = "checked"
            # Least-privilege: write scope is NEVER pre-checked; user must explicitly check it
            write_hint = " (requested by client — opt-in required)" if SCOPE_WRITE in requested_scopes else " (optional — opt-in required)"

            hidden_fields = []
            for key in ("response_type", "client_id", "redirect_uri", "state", "code_challenge", "code_challenge_method", "resource"):
                val = params.get(key, "")
                if val:
                    hidden_fields.append(f'<input type="hidden" name="{html.escape(key)}" value="{html.escape(val)}">')
            hidden_fields.append(f'<input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">')

            page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Approve Maker-Checker MCP</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f1117; color: #e6edf3; display: grid; place-items: center; min-height: 100vh; margin: 0; padding: 16px; }}
  .card {{ background: #161b22; border: 1px solid #30363d; border-radius: 12px; max-width: 460px; width: 100%; padding: 24px; box-shadow: 0 12px 32px rgba(0,0,0,.4); }}
  h1 {{ margin: 0 0 8px; font-size: 1.25rem; }}
  .meta {{ color: #8b949e; font-size: .9rem; margin-bottom: 18px; word-break: break-all; }}
  .scope {{ display: flex; gap: 10px; align-items: flex-start; padding: 10px 12px; border: 1px solid #30363d; border-radius: 8px; margin-bottom: 10px; background: #0d1117; }}
  .scope strong {{ display: block; }}
  .scope small {{ color: #8b949e; }}
  .actions {{ display: flex; gap: 10px; margin-top: 18px; }}
  button {{ flex: 1; padding: 10px 14px; border-radius: 8px; border: 1px solid transparent; font-weight: 600; cursor: pointer; font-size: .95rem; }}
  .approve {{ background: #238636; color: #fff; }}
  .deny {{ background: #21262d; color: #c9d1d9; border-color: #30363d; }}
</style>
</head>
<body>
  <div class="card">
    <h1>Approve Maker-Checker MCP</h1>
    <div class="meta">
      <div><strong>Client:</strong> {html.escape(client.get("client_name", client["client_id"]))}</div>
      <div><strong>Redirect:</strong> {html.escape(params.get("redirect_uri", ""))}</div>
    </div>
    <form method="POST" action="/oauth/authorize">
      {"".join(hidden_fields)}
      <label class="scope">
        <input type="checkbox" name="scope" value="{SCOPE_READ}" {read_checked}>
        <span><strong>{SCOPE_READ}</strong><small>Inspect runner status, queue, logs, and GitHub repos.</small></span>
      </label>
      <label class="scope">
        <input type="checkbox" name="scope" value="{SCOPE_WRITE}">
        <span><strong>{SCOPE_WRITE}</strong><small>Modify assignments, watched repos, parked items, refresh quotas, and create issues{html.escape(write_hint)}.</small></span>
      </label>
      <div class="actions">
        <button type="submit" name="decision" value="deny" class="deny">Deny</button>
        <button type="submit" name="decision" value="approve" class="approve">Approve</button>
      </div>
    </form>
  </div>
</body>
</html>"""
            cookie = f"mc_oauth_csrf={csrf_token}; Path=/oauth/authorize; HttpOnly; SameSite=Lax; Max-Age={CSRF_TTL_SECONDS}"
            return 200, page, cookie

    def handle_authorize_submit(
        self,
        form_values: dict[str, list[str]],
        cookie_header: str | None,
    ) -> tuple[int, str, str | None]:
        """Process POST /oauth/authorize consent form submission. Returns (status, body_or_location, is_redirect_url)."""
        params = {k: (v[0] if v else "") for k, v in form_values.items()}
        csrf_form = params.get("csrf_token", "").strip()
        cookies = _parse_cookies(cookie_header)
        csrf_cookie = cookies.get("mc_oauth_csrf", "").strip()

        with self._lock:
            now = time.time()
            csrf_rec = self._csrf_tokens.pop(csrf_form, None)
            if not csrf_form or not csrf_cookie or not hmac.compare_digest(csrf_form, csrf_cookie) or not csrf_rec or csrf_rec["exp"] < now:
                return 403, "<h1>Forbidden</h1><p>Invalid or expired CSRF token.</p>", None

            data = self._load_oauth_store()
            client, err = self._validate_authorize_params(params, data)
            if err or not client:
                return 400, f"<h1>OAuth Error</h1><p>{html.escape(err or 'Invalid request')}</p>", None

            redirect_uri = params["redirect_uri"].strip()
            state = params.get("state", "").strip()
            decision = params.get("decision", "").strip().lower()
            if decision != "approve":
                q = {"error": "access_denied"}
                if state:
                    q["state"] = state
                sep = "&" if "?" in redirect_uri else "?"
                return 302, "", f"{redirect_uri}{sep}{urllib.parse.urlencode(q)}"

            submitted_scopes = form_values.get("scope", [])
            granted = [s for s in submitted_scopes if s in ALL_SCOPES]
            if not granted:
                granted = list(DEFAULT_SCOPES)

            code = f"mc_code_{secrets.token_urlsafe(24)}"
            self._auth_codes = {k: v for k, v in self._auth_codes.items() if v["exp"] > now}
            self._auth_codes[code] = {
                "client_id": client["client_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": params["code_challenge"].strip(),
                "scopes": granted,
                "exp": now + AUTH_CODE_TTL_SECONDS,
            }
            q = {"code": code}
            if state:
                q["state"] = state
            sep = "&" if "?" in redirect_uri else "?"
            return 302, "", f"{redirect_uri}{sep}{urllib.parse.urlencode(q)}"

    # ── Token Endpoint (authorization_code + refresh_token) ──────────────

    def _extract_client_credentials(
        self,
        form: dict[str, str],
        auth_header: str | None,
    ) -> tuple[str, str | None]:
        client_id = form.get("client_id", "").strip()
        client_secret = form.get("client_secret")
        if auth_header and auth_header.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_header.split(None, 1)[1].strip()).decode("utf-8")
                if ":" in decoded:
                    cid, csec = decoded.split(":", 1)
                    if not client_id:
                        client_id = urllib.parse.unquote_plus(cid)
                    if client_secret is None:
                        client_secret = urllib.parse.unquote_plus(csec)
            except Exception:
                pass
        return client_id, client_secret

    def _verify_client_auth(self, client: dict[str, Any], client_secret: str | None) -> bool:
        method = client.get("token_endpoint_auth_method", "none")
        if method == "none":
            return True
        if not client_secret:
            return False
        if client.get("client_secret_hash"):
            return verify_secret(client_secret, str(client["client_secret_hash"]))
        if client.get("client_secret_env"):
            return hmac.compare_digest(client_secret, str(client["client_secret_env"]))
        return False

    def _sign_jwt(self, payload: dict[str, Any]) -> str:
        key_b64 = self.store.get(CRED_SIGNING_KEY)
        if not key_b64:
            key_b64 = _b64url_encode(secrets.token_bytes(32))
            self.store.set(CRED_SIGNING_KEY, key_b64)
        key = _b64url_decode(key_b64)
        header_b64 = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        sig = hmac.new(key, signing_input, hashlib.sha256).digest()
        return f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"

    def _verify_jwt(self, token: str) -> dict[str, Any] | None:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        key_b64 = self.store.get(CRED_SIGNING_KEY)
        if not key_b64:
            return None
        try:
            key = _b64url_decode(key_b64)
            signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
            expected_sig = hmac.new(key, signing_input, hashlib.sha256).digest()
            actual_sig = _b64url_decode(parts[2])
            if not hmac.compare_digest(expected_sig, actual_sig):
                return None
            header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
            if not isinstance(header, dict) or header.get("alg") != "HS256":
                return None
            payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
            if not isinstance(payload, dict):
                return None
            now = time.time()
            if payload.get("iss") != self.public_origin:
                return None
            aud = payload.get("aud")
            if isinstance(aud, list):
                if self.resource_url not in aud:
                    return None
            elif aud != self.resource_url:
                return None
            if float(payload.get("exp") or 0) <= now:
                return None
            return payload
        except Exception:
            return None

    def _issue_token_pair(
        self,
        data: dict[str, Any],
        client_id: str,
        scopes: list[str],
        family_id: str | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        fid = family_id or f"fam_{secrets.token_hex(10)}"
        access_payload = {
            "iss": self.public_origin,
            "sub": "nick",
            "aud": self.resource_url,
            "client_id": client_id,
            "scope": " ".join(scopes),
            "fid": fid,
            "jti": secrets.token_hex(12),
            "iat": now,
            "exp": now + ACCESS_TOKEN_TTL_SECONDS,
        }
        access_token = self._sign_jwt(access_payload)
        refresh_token = f"mc_rt_{secrets.token_urlsafe(32)}"
        rt_hash = _sha256_hex(refresh_token)
        data["refresh_tokens"][rt_hash] = {
            "family_id": fid,
            "client_id": client_id,
            "scopes": list(scopes),
            "used": False,
            "revoked": False,
            "created_at": now,
            "exp": now + REFRESH_TOKEN_TTL_SECONDS,
        }
        self._save_oauth_store(data)
        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SECONDS,
            "refresh_token": refresh_token,
            "scope": " ".join(scopes),
        }

    def handle_token_request(
        self,
        form: dict[str, str],
        auth_header: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        grant_type = form.get("grant_type", "").strip()
        client_id, client_secret = self._extract_client_credentials(form, auth_header)

        with self._lock:
            data = self._load_oauth_store()
            client = self._get_client(client_id, data) if client_id else None
            if not client:
                return 401, {"error": "invalid_client", "error_description": "Unknown client_id"}
            if not self._verify_client_auth(client, client_secret):
                return 401, {"error": "invalid_client", "error_description": "Client authentication failed"}

            if grant_type == "authorization_code":
                code = form.get("code", "").strip()
                redirect_uri = form.get("redirect_uri", "").strip()
                code_verifier = form.get("code_verifier", "").strip()
                rec = self._auth_codes.pop(code, None)
                if not rec or rec["exp"] < time.time():
                    return 400, {"error": "invalid_grant", "error_description": "Invalid or expired authorization code"}
                if rec["client_id"] != client["client_id"] or rec["redirect_uri"] != redirect_uri:
                    return 400, {"error": "invalid_grant", "error_description": "Client or redirect_uri mismatch"}
                if not code_verifier:
                    return 400, {"error": "invalid_grant", "error_description": "Missing PKCE code_verifier"}
                try:
                    verifier_bytes = code_verifier.encode("ascii")
                except UnicodeEncodeError:
                    return 400, {"error": "invalid_grant", "error_description": "Invalid PKCE code_verifier"}
                computed_challenge = _b64url_encode(hashlib.sha256(verifier_bytes).digest())
                if not hmac.compare_digest(computed_challenge, rec["code_challenge"]):
                    return 400, {"error": "invalid_grant", "error_description": "PKCE verification failed"}
                return 200, self._issue_token_pair(data, client["client_id"], rec["scopes"])

            if grant_type == "refresh_token":
                rt = form.get("refresh_token", "").strip()
                if not rt:
                    return 400, {"error": "invalid_request", "error_description": "Missing refresh_token"}
                rt_hash = _sha256_hex(rt)
                rec = data["refresh_tokens"].get(rt_hash)
                if not rec or rec.get("client_id") != client["client_id"]:
                    return 400, {"error": "invalid_grant", "error_description": "Invalid refresh_token"}
                fid = rec["family_id"]
                if rec.get("used") or rec.get("revoked") or fid in data.get("revoked_families", []):
                    # Refresh token reuse detected -> revoke entire family
                    if fid not in data["revoked_families"]:
                        data["revoked_families"].append(fid)
                    for item in data["refresh_tokens"].values():
                        if item.get("family_id") == fid:
                            item["revoked"] = True
                    self._save_oauth_store(data)
                    return 400, {"error": "invalid_grant", "error_description": "Refresh token reuse detected; token family revoked"}
                if float(rec.get("exp") or 0) <= time.time():
                    return 400, {"error": "invalid_grant", "error_description": "Refresh token expired"}

                rec["used"] = True
                return 200, self._issue_token_pair(data, client["client_id"], rec["scopes"], family_id=fid)

            return 400, {"error": "unsupported_grant_type", "error_description": f"Unsupported grant_type: {grant_type}"}

    # ── Dual Auth Verification for /mcp ──────────────────────────────────

    def authenticate_mcp_request(self, auth_header: str | None) -> AuthContext | None:
        """Accept either a valid static Bearer token (scrypt hash) OR a valid OAuth 2.1 JWT."""
        if not auth_header:
            return None
        parts = auth_header.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        if not token:
            return None

        # 1. Try OAuth 2.1 JWT first (3 dot-separated segments)
        if token.count(".") == 2:
            payload = self._verify_jwt(token)
            if payload is not None:
                fid = str(payload.get("fid") or "")
                with self._lock:
                    data = self._load_oauth_store()
                    if fid and fid in data.get("revoked_families", []):
                        return None
                scopes = frozenset(s for s in str(payload.get("scope") or "").split() if s in ALL_SCOPES)
                return AuthContext(
                    kind="oauth",
                    scopes=scopes,
                    subject=str(payload.get("sub") or "nick"),
                    client_id=str(payload.get("client_id") or "") or None,
                )
            return None

        # 2. Static Bearer token (env override or scrypt hash in SecretStore)
        env_tok = os.environ.get("MAKERCHECKER_MCP_TOKEN", "").strip()
        if env_tok and hmac.compare_digest(token, env_tok):
            return AuthContext(kind="bearer", scopes=frozenset(ALL_SCOPES))

        stored_hash = self.store.get(CRED_BEARER_HASH)
        if stored_hash and verify_secret(token, stored_hash):
            return AuthContext(kind="bearer", scopes=frozenset(ALL_SCOPES))

        return None
