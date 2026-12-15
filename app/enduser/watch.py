"""Watching our Google calendars for changes: customers declining an invite, the owner editing an event by hand.

  start   one push channel per calendar we created for the business (Google POSTs to /app/v1/google/push when an
          event changes; the notification carries no content, only the channel id, our per-channel token and a
          state) and a sync token per calendar (read from the full listing once)
  sync    reads what changed since each calendar's sync token (deleted events too); a token Google no longer
          accepts starts again from the full listing
  stop    stops the channels

Only the hash of a channel's token is stored; a notification whose channel is unknown or stopped, or whose token
doesn't match, is refused and changes nothing. Operator only for now (/v1/admin/app/watch...): the automations
build on it (reacting to what sync finds)."""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from fastapi import Header, Response

from app import db
from app.enduser import config, gcal, store
from app.enduser.api import AppError, _db, router

PATH = "/app/v1/google/push"
TTL_SECONDS = 7 * 24 * 3600          # Google may grant less; the expiry it grants is stored


def address() -> str:
    """Where Google sends notifications: this server's public origin (the one Google sign-in returns to)."""
    u = urlsplit(config.redirect_uri())
    if u.scheme != "https" or not u.netloc:
        raise AppError(503, "app_not_configured", "push notifications need an https GOOGLE_REDIRECT_URI")
    return f"https://{u.netloc}{PATH}"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _labels(business_id: uuid.UUID) -> Dict[str, str]:
    """{calendar id: what it is ("appointments", "staff:Hana", "room:Downtown 1")}."""
    names = {("staff", uuid.UUID(str(s["id"]))): s["name"] for s in store.list_items("staff", business_id)}
    names.update({("room", uuid.UUID(str(r["id"]))): r["name"] for r in store.list_items("rooms", business_id)})
    out = {}
    for (kind, oid), cid in store.calendars(business_id).items():
        out[cid] = "appointments" if kind == "business" else f"{kind}:{names.get((kind, oid), oid)}"
    return out


def _active(business_id: uuid.UUID) -> List[Dict[str, Any]]:
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT id, calendar_id, resource_id, expires_at, created_at, received, last_state, "
                            "last_message, last_at FROM app_watch_channels WHERE business_id = %s AND stopped_at "
                            "IS NULL ORDER BY created_at", (business_id,)).fetchall()
    keys = ("id", "calendar_id", "resource_id", "expires_at", "created_at", "received", "last_state",
            "last_message", "last_at")
    return [dict(zip(keys, r)) for r in rows]


def _save_token(business_id: uuid.UUID, calendar_id: str, token: str) -> None:
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_calendar_sync (business_id, calendar_id, sync_token) VALUES (%s, %s, %s) "
                     "ON CONFLICT (business_id, calendar_id) DO UPDATE SET sync_token = EXCLUDED.sync_token, "
                     "synced_at = now()", (business_id, calendar_id, token))


def _tokens(business_id: uuid.UUID) -> Dict[str, str]:
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT calendar_id, sync_token FROM app_calendar_sync WHERE business_id = %s",
                            (business_id,)).fetchall()
    return dict(rows)


def stop(business_id: uuid.UUID, client: Optional[gcal.Client] = None) -> int:
    client = client or gcal.Client(business_id)
    found = _active(business_id)
    for ch in found:
        try:
            client.stop_channel(str(ch["id"]), ch["resource_id"])
        except gcal.CalendarError:
            pass                                    # it expires by itself; we refuse its notifications anyway
        with db.pool().connection() as conn:
            conn.execute("UPDATE app_watch_channels SET stopped_at = now() WHERE id = %s", (ch["id"],))
    return len(found)


def start(business_id: uuid.UUID, client: Optional[gcal.Client] = None) -> Dict[str, Any]:
    """Watches every calendar we created for the business (stopping its earlier channels first). What Google
    refuses is reported per calendar, not raised."""
    client = client or gcal.Client(business_id)
    where = address()
    stop(business_id, client)
    labels = _labels(business_id)
    channels, errors = [], []
    for cid, label in labels.items():
        try:
            _, token = client.changes(cid, None)
            _save_token(business_id, cid, token)
            ch_id, secret = uuid.uuid4(), secrets.token_urlsafe(32)
            got = client.watch_events(cid, str(ch_id), where, secret, TTL_SECONDS)
        except gcal.CalendarError as exc:
            errors.append({"calendar": label, "status": exc.status, "error": str(exc)})
            continue
        expires = datetime.fromtimestamp(int(got["expiration"]) / 1000, timezone.utc) if got.get("expiration") \
            else None
        with db.pool().connection() as conn:
            conn.execute("INSERT INTO app_watch_channels (id, business_id, calendar_id, resource_id, token_hash, "
                         "expires_at) VALUES (%s, %s, %s, %s, %s, %s)",
                         (ch_id, business_id, cid, got.get("resourceId", ""), _hash(secret), expires))
        channels.append({"calendar": label, "channel": str(ch_id), "expires_at": expires})
    return {"address": where, "channels": channels, "errors": errors}


def notified(channel_id: str, token: str, state: str, message: Optional[str]) -> bool:
    """Records one notification; False (nothing recorded) for an unknown or stopped channel or a wrong token."""
    try:
        ch = uuid.UUID(channel_id)
    except ValueError:
        return False
    with db.pool().connection() as conn:
        row = conn.execute("SELECT token_hash FROM app_watch_channels WHERE id = %s AND stopped_at IS NULL",
                           (ch,)).fetchone()
        if not row or not secrets.compare_digest(row[0], _hash(token or "")):
            return False
        conn.execute("UPDATE app_watch_channels SET received = received + 1, last_state = %s, last_message = %s, "
                     "last_at = now() WHERE id = %s",
                     (state[:40], int(message) if (message or "").isdigit() else None, ch))
    return True


def status(business_id: uuid.UUID) -> Dict[str, Any]:
    labels = _labels(business_id)
    return {"channels": [{"calendar": labels.get(c["calendar_id"], c["calendar_id"]), "channel": str(c["id"]),
                          "expires_at": c["expires_at"], "received": c["received"], "last_state": c["last_state"],
                          "last_at": c["last_at"]} for c in _active(business_id)]}


def _event(label: str, e: Dict[str, Any], keys: Dict[str, str]) -> Dict[str, Any]:
    return {"calendar": label, "event_id": e.get("id"), "ours": keys.get(e.get("id", "")),
            "status": e.get("status"), "updated": e.get("updated"), "summary": e.get("summary"),
            "start": (e.get("start") or {}).get("dateTime"), "end": (e.get("end") or {}).get("dateTime"),
            "attendees": [{"email": a.get("email"), "response": a.get("responseStatus")}
                          for a in e.get("attendees") or []]}


def sync(business_id: uuid.UUID, client: Optional[gcal.Client] = None) -> Dict[str, Any]:
    """What changed in each watched calendar since its last sync (and the sync tokens moved on)."""
    client = client or gcal.Client(business_id)
    labels = _labels(business_id)
    with db.pool().connection() as conn:
        keys = dict(conn.execute("SELECT event_id, key FROM app_event_links WHERE business_id = %s",
                                 (business_id,)).fetchall())
    changed, restarted, tokens = [], [], _tokens(business_id)
    for cid, token in tokens.items():
        label = labels.get(cid, cid)
        try:
            items, nxt = client.changes(cid, token)
        except gcal.Gone:
            restarted.append(label)                 # the token expired: start again from the full listing
            _, nxt = client.changes(cid, None)
            items = []
        _save_token(business_id, cid, nxt)
        changed += [_event(label, e, keys) for e in items]
    return {"changed": changed, "restarted": restarted,
            "not_watched": sorted(label for cid, label in labels.items() if cid not in tokens)}


def _business(email: str) -> uuid.UUID:
    who = _db(store.business_of_email, email)
    if who is None:
        raise AppError(404, "not_found", "no user with that email")
    return who["business_id"]


def operator(action: str, email: str) -> Dict[str, Any]:
    """The operator's controls (main.py, operator key): start, stop, status, sync for one business."""
    bid = _business(email)
    if action == "start":
        return _db(start, bid)
    if action == "stop":
        return {"stopped": _db(stop, bid)}
    if action == "sync":
        return _db(sync, bid)
    return _db(status, bid)


@router.post("/google/push", include_in_schema=False)
def google_push(x_goog_channel_id: str = Header(default=""), x_goog_channel_token: str = Header(default=""),
                x_goog_resource_state: str = Header(default=""), x_goog_message_number: str = Header(default="")):
    """Google's push notification for a watched calendar (no session: the channel's own token is the proof)."""
    if not _db(notified, x_goog_channel_id, x_goog_channel_token, x_goog_resource_state, x_goog_message_number):
        raise AppError(404, "unknown_channel", "no such channel")
    return Response(status_code=204)
