"""Google OAuth for the end-user app (trusted side; tokens never reach the browser).

Every network call goes through `_post`, which tests replace with a fake Google.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from typing import Any, Dict, Tuple
from urllib.parse import urlencode

from app.enduser import config

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}


class GoogleError(Exception):
    """Google refused (e.g. invalid_grant: the refresh token no longer works)."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


def _post(url: str, data: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
    import httpx
    r = httpx.post(url, data=data, timeout=20)
    try:
        body = r.json()
    except ValueError:
        body = {}
    return r.status_code, body


def pkce() -> Tuple[str, str]:
    """(verifier, S256 challenge)."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def auth_url(state: str, challenge: str, force_consent: bool) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": config.client_id(), "redirect_uri": config.redirect_uri(), "response_type": "code",
        "scope": " ".join(config.SCOPES), "access_type": "offline", "include_granted_scopes": "true",
        "prompt": "consent" if force_consent else "select_account", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})


def exchange(code: str, verifier: str) -> Dict[str, Any]:
    st, body = _post(TOKEN_URL, {"code": code, "client_id": config.client_id(),
                                 "client_secret": config.client_secret(), "redirect_uri": config.redirect_uri(),
                                 "grant_type": "authorization_code", "code_verifier": verifier})
    if st != 200 or "id_token" not in body:
        raise GoogleError(body.get("error", f"http_{st}"), body.get("error_description", ""))
    return body


def id_claims(id_token: str) -> Dict[str, Any]:
    """The ID token's claims. It came straight from Google's token endpoint over TLS, so (as OpenID Connect
    allows) its signature isn't re-checked; the issuer, audience and expiry are."""
    try:
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        raise GoogleError("bad_id_token") from None
    aud = claims.get("aud")
    if claims.get("iss") not in ISSUERS or (aud != config.client_id() and config.client_id() not in (aud or [])):
        raise GoogleError("bad_id_token", "issuer or audience")
    if float(claims.get("exp", 0)) < time.time() - 60:
        raise GoogleError("bad_id_token", "expired")
    if not claims.get("sub") or not claims.get("email"):
        raise GoogleError("bad_id_token", "no subject or email")
    return claims


def refresh(refresh_token: str) -> Dict[str, Any]:
    """A fresh access token ({access_token, expires_in, scope}); GoogleError('invalid_grant') when the refresh
    token no longer works."""
    st, body = _post(TOKEN_URL, {"client_id": config.client_id(), "client_secret": config.client_secret(),
                                 "refresh_token": refresh_token, "grant_type": "refresh_token"})
    if st != 200 or "access_token" not in body:
        raise GoogleError(body.get("error", f"http_{st}"), body.get("error_description", ""))
    return body


def revoke(token: str) -> bool:
    st, _ = _post(REVOKE_URL, {"token": token})
    return st == 200


def scopes_of(token_response: Dict[str, Any]) -> list:
    return sorted(set((token_response.get("scope") or "").split()))


def has_calendar(scopes: list) -> bool:
    return config.CALENDAR_SCOPE in scopes


def email_verified(claims: Dict[str, Any]) -> bool:
    v = claims.get("email_verified")
    return v is True or v == "true"

