"""A business's Google access token, from its stored refresh token (kept in memory only, never stored)."""
from __future__ import annotations

import threading
import time
import uuid
from typing import Dict, Tuple

from app.enduser import google, store

_cache: Dict[uuid.UUID, Tuple[str, float]] = {}
_lock = threading.Lock()


class NeedsReconnect(Exception):
    """The business must sign in with Google again (no token, or Google no longer accepts it)."""


def access_token(business_id: uuid.UUID) -> str:
    with _lock:
        hit = _cache.get(business_id)
        if hit and hit[1] > time.time() + 60:
            return hit[0]
    conn = store.connection(business_id)
    token = store.refresh_token(business_id) if conn and conn["status"] == "ok" else None
    if not token:
        raise NeedsReconnect("the calendar isn't connected")
    try:
        got = google.refresh(token)
    except google.GoogleError as exc:
        if exc.code == "invalid_grant":     # revoked, unused for 6 months, or a Testing app's 7-day limit
            store.set_status(business_id, "needs_reconnect")
            forget(business_id)
            raise NeedsReconnect("Google no longer accepts the connection; sign in with Google again") from None
        raise
    with _lock:
        _cache[business_id] = (got["access_token"], time.time() + float(got.get("expires_in", 3600)))
    return got["access_token"]


def forget(business_id: uuid.UUID) -> None:
    with _lock:
        _cache.pop(business_id, None)
