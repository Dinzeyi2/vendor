"""Settings for the end-user app (Railway variables). Without them every /app/v1 endpoint answers 503."""
from __future__ import annotations

import base64
import os
from typing import List
from urllib.parse import urlparse

SCOPES = ["openid", "email", "profile", "https://www.googleapis.com/auth/calendar.app.created"]
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.app.created"
SESSION_IDLE_DAYS = 30          # a session ends after 30 days without use...
SESSION_MAX_DAYS = 90           # ...and after 90 days in any case
LOGIN_CODE_SECONDS = 120
STATE_SECONDS = 600


class NotConfigured(RuntimeError):
    pass


def client_id() -> str:
    return os.environ.get("GOOGLE_CLIENT_ID", "")


def client_secret() -> str:
    return os.environ.get("GOOGLE_CLIENT_SECRET", "")


def redirect_uri() -> str:
    return os.environ.get("GOOGLE_REDIRECT_URI", "")


def frontend_origins() -> List[str]:
    return [o.strip().rstrip("/") for o in os.environ.get("APP_FRONTEND_ORIGINS", "").split(",") if o.strip()]


def token_key() -> bytes:
    raw = os.environ.get("APP_TOKEN_KEY", "")
    try:
        key = base64.b64decode(raw, validate=True)
    except ValueError:
        key = b""
    if len(key) != 32:
        raise NotConfigured("APP_TOKEN_KEY must be 32 random bytes in base64")
    return key


def missing() -> List[str]:
    """The settings that are not set (empty when the app is configured)."""
    out = [k for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_REDIRECT_URI", "APP_FRONTEND_ORIGINS",
                       "DATABASE_URL") if not os.environ.get(k)]
    try:
        token_key()
    except NotConfigured:
        out.append("APP_TOKEN_KEY")
    return out


def allowed_return_to(url: str) -> bool:
    """return_to must be an https page (http only for localhost) on one of the frontend origins."""
    try:
        u = urlparse(url)
    except ValueError:
        return False
    if u.scheme not in ("https", "http") or not u.netloc or u.username or u.password:
        return False
    if u.scheme == "http" and u.hostname not in ("localhost", "127.0.0.1"):
        return False
    return f"{u.scheme}://{u.netloc}" in frontend_origins()
