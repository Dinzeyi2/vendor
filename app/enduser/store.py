"""Postgres storage for the end-user app (tables app_*, migration 13). Every query is scoped to one user or
business; ids come from the session, never from the browser."""
from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app import db
from app.enduser import config, crypto


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# -- OAuth states and login codes -------------------------------------------------------------------
def new_state(verifier: str, return_to: str, time_zone: Optional[str], force_consent: bool) -> str:
    state = secrets.token_urlsafe(32)
    with db.pool().connection() as conn:
        conn.execute("DELETE FROM app_oauth_states WHERE expires_at < now() - interval '1 day'")
        conn.execute("INSERT INTO app_oauth_states (state_hash, code_verifier, return_to, time_zone, force_consent, "
                     "expires_at) VALUES (%s, %s, %s, %s, %s, %s)",
                     (_hash(state), verifier, return_to, time_zone, force_consent,
                      _now() + timedelta(seconds=config.STATE_SECONDS)))
    return state


def take_state(state: str) -> Optional[Dict[str, Any]]:
    """The state's data, once: used, expired or unknown states give None."""
    with db.pool().connection() as conn:
        row = conn.execute("UPDATE app_oauth_states SET used_at = now() WHERE state_hash = %s AND used_at IS NULL "
                           "AND expires_at > now() RETURNING code_verifier, return_to, time_zone, force_consent",
                           (_hash(state),)).fetchone()
    if row is None:
        return None
    return {"verifier": row[0], "return_to": row[1], "time_zone": row[2], "force_consent": row[3]}


def new_login_code(user_id: uuid.UUID) -> str:
    code = secrets.token_urlsafe(32)
    with db.pool().connection() as conn:
        conn.execute("DELETE FROM app_login_codes WHERE expires_at < now() - interval '1 day'")
        conn.execute("INSERT INTO app_login_codes (code_hash, user_id, expires_at) VALUES (%s, %s, %s)",
                     (_hash(code), user_id, _now() + timedelta(seconds=config.LOGIN_CODE_SECONDS)))
    return code


def take_login_code(code: str) -> Optional[uuid.UUID]:
    with db.pool().connection() as conn:
        row = conn.execute("UPDATE app_login_codes SET used_at = now() WHERE code_hash = %s AND used_at IS NULL "
                           "AND expires_at > now() RETURNING user_id", (_hash(code),)).fetchone()
    return row[0] if row else None


# -- sessions ----------------------------------------------------------------------------------------
def new_session(user_id: uuid.UUID) -> Dict[str, Any]:
    token = "cas_" + secrets.token_urlsafe(32)
    expires = _now() + timedelta(days=config.SESSION_MAX_DAYS)
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
                     (_hash(token), user_id, expires))
    return {"token": token, "expires_at": min(expires, _now() + timedelta(days=config.SESSION_IDLE_DAYS))}


def session(token: str) -> Optional[Dict[str, Any]]:
    """The signed-in user and their business for a live session token (and marks it used)."""
    with db.pool().connection() as conn:
        row = conn.execute(
            "UPDATE app_sessions s SET last_used_at = now() FROM app_users u "
            "LEFT JOIN app_businesses b ON b.owner_id = u.id "
            "WHERE s.token_hash = %s AND s.user_id = u.id AND s.revoked_at IS NULL AND s.expires_at > now() "
            "AND s.last_used_at > now() - make_interval(days => %s) "
            "RETURNING u.id, u.email, u.name, b.id", (_hash(token), config.SESSION_IDLE_DAYS)).fetchone()
    if row is None:
        return None
    return {"user_id": row[0], "email": row[1], "name": row[2], "business_id": row[3]}


def end_session(token: str) -> None:
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_sessions SET revoked_at = now() WHERE token_hash = %s", (_hash(token),))


# -- users and businesses -------------------------------------------------------------------------------
def sign_in(sub: str, email: str, name: Optional[str], time_zone: str) -> Dict[str, Any]:
    """The user (created on first sign-in) and their business (one per user, created with them)."""
    with db.pool().connection() as conn:
        row = conn.execute(
            "INSERT INTO app_users (id, google_sub, email, name) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (google_sub) DO UPDATE SET email = EXCLUDED.email, name = COALESCE(EXCLUDED.name, "
            "app_users.name), last_login_at = now() RETURNING id, (xmax = 0)",
            (uuid.uuid4(), sub, email, name)).fetchone()
        user_id, new_user = row
        biz = conn.execute("SELECT id FROM app_businesses WHERE owner_id = %s", (user_id,)).fetchone()
        if biz is None:
            label = (name or email.split("@")[0]).strip()
            biz = conn.execute("INSERT INTO app_businesses (id, owner_id, name, time_zone) VALUES (%s, %s, %s, %s) "
                               "RETURNING id", (uuid.uuid4(), user_id, f"{label}'s business", time_zone)).fetchone()
    return {"user_id": user_id, "business_id": biz[0], "new_user": bool(new_user)}


def business(business_id: uuid.UUID) -> Dict[str, Any]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT id, name, time_zone, country, group_label, created_at FROM app_businesses "
                           "WHERE id = %s", (business_id,)).fetchone()
    return {"id": str(row[0]), "name": row[1], "time_zone": row[2], "country": row[3], "group_label": row[4],
            "created_at": row[5].isoformat()}


def update_business(business_id: uuid.UUID, fields: Dict[str, Any]) -> Dict[str, Any]:
    allowed = {"name", "time_zone", "country", "group_label"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if sets:
        with db.pool().connection() as conn:
            conn.execute(f"UPDATE app_businesses SET {', '.join(f'{k} = %s' for k in sets)} WHERE id = %s",
                         (*sets.values(), business_id))
    return business(business_id)


def business_of_email(email: str) -> Optional[Dict[str, Any]]:
    """The user with this Google email and their business (operator diagnostics)."""
    with db.pool().connection() as conn:
        row = conn.execute("SELECT u.id, u.created_at, u.last_login_at, b.id FROM app_users u "
                           "JOIN app_businesses b ON b.owner_id = u.id WHERE lower(u.email) = lower(%s)",
                           (email,)).fetchone()
    if row is None:
        return None
    return {"user_id": row[0], "created_at": row[1].isoformat(), "last_login_at": row[2].isoformat(),
            "business_id": row[3]}


def delete_user(user_id: uuid.UUID) -> None:
    with db.pool().connection() as conn:
        conn.execute("DELETE FROM app_users WHERE id = %s", (user_id,))


# -- the Google connection ---------------------------------------------------------------------------
def connection(business_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT google_email, refresh_token_enc, scopes, status, updated_at "
                           "FROM app_google_connections WHERE business_id = %s", (business_id,)).fetchone()
    if row is None:
        return None
    return {"email": row[0], "has_token": row[1] is not None, "scopes": list(row[2]), "status": row[3],
            "updated_at": row[4].isoformat()}


def save_connection(business_id: uuid.UUID, email: str, scopes: List[str], status: str,
                    refresh_token: Optional[str] = None, keep_token: bool = False) -> None:
    """Store the connection; the refresh token encrypted (keep_token: leave the stored one as it is)."""
    enc = crypto.encrypt(refresh_token, str(business_id)) if refresh_token else None
    with db.pool().connection() as conn:
        conn.execute(
            "INSERT INTO app_google_connections (business_id, google_email, refresh_token_enc, key_version, scopes, "
            "status) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (business_id) DO UPDATE SET "
            "google_email = EXCLUDED.google_email, scopes = EXCLUDED.scopes, status = EXCLUDED.status, "
            "updated_at = now()" + ("" if keep_token else ", refresh_token_enc = EXCLUDED.refresh_token_enc, "
                                    "key_version = EXCLUDED.key_version"),
            (business_id, email, enc, crypto.KEY_VERSION, scopes, status))


def refresh_token(business_id: uuid.UUID) -> Optional[str]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT refresh_token_enc FROM app_google_connections WHERE business_id = %s",
                           (business_id,)).fetchone()
    return crypto.decrypt(row[0], str(business_id)) if row and row[0] is not None else None


def set_status(business_id: uuid.UUID, status: str, drop_token: bool = False) -> None:
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_google_connections SET status = %s, updated_at = now()"
                     + (", refresh_token_enc = NULL" if drop_token else "") + " WHERE business_id = %s",
                     (status, business_id))


# -- staff and rooms ---------------------------------------------------------------------------------
TABLES = {"staff": ("app_staff", ("name", "email", "skills", "active")),
          "rooms": ("app_rooms", ("name", "type", "location"))}


def _row(kind: str, row) -> Dict[str, Any]:
    cols = ("id",) + TABLES[kind][1] + ("created_at",)
    out = dict(zip(cols, row))
    out["id"] = str(out["id"])
    out["created_at"] = out["created_at"].isoformat()
    if "skills" in out:
        out["skills"] = list(out["skills"])
    return out


def list_items(kind: str, business_id: uuid.UUID) -> List[Dict[str, Any]]:
    table, cols = TABLES[kind]
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT id, {', '.join(cols)}, created_at FROM {table} WHERE business_id = %s "
                            f"ORDER BY created_at, id", (business_id,)).fetchall()
    return [_row(kind, r) for r in rows]


def add_item(kind: str, business_id: uuid.UUID, fields: Dict[str, Any]) -> Dict[str, Any]:
    table, cols = TABLES[kind]
    given = {k: v for k, v in fields.items() if k in cols and v is not None}
    with db.pool().connection() as conn:
        row = conn.execute(f"INSERT INTO {table} (id, business_id, {', '.join(given)}) VALUES (%s, %s"
                           f"{', %s' * len(given)}) RETURNING id, {', '.join(cols)}, created_at",
                           (uuid.uuid4(), business_id, *given.values())).fetchone()
    return _row(kind, row)


def update_item(kind: str, business_id: uuid.UUID, item_id: uuid.UUID,
                fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    table, cols = TABLES[kind]
    sets = {k: v for k, v in fields.items() if k in cols}
    with db.pool().connection() as conn:
        if sets:
            row = conn.execute(f"UPDATE {table} SET {', '.join(f'{k} = %s' for k in sets)} WHERE id = %s AND "
                               f"business_id = %s RETURNING id, {', '.join(cols)}, created_at",
                               (*sets.values(), item_id, business_id)).fetchone()
        else:
            row = conn.execute(f"SELECT id, {', '.join(cols)}, created_at FROM {table} WHERE id = %s AND "
                               f"business_id = %s", (item_id, business_id)).fetchone()
    return _row(kind, row) if row else None


def delete_item(kind: str, business_id: uuid.UUID, item_id: uuid.UUID) -> bool:
    table, _ = TABLES[kind]
    with db.pool().connection() as conn:
        n = conn.execute(f"DELETE FROM {table} WHERE id = %s AND business_id = %s", (item_id, business_id)).rowcount
    return n > 0
