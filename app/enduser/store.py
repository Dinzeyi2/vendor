"""Postgres storage for the end-user app (tables app_*, migration 13). Every query is scoped to one user or
business; ids come from the session, never from the browser."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app import db
from app.enduser import brand, config, crypto


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# -- OAuth states and login codes -------------------------------------------------------------------
def new_state(verifier: str, return_to: str, time_zone: Optional[str], force_consent: bool,
              business_name: Optional[str] = None) -> str:
    state = secrets.token_urlsafe(32)
    with db.pool().connection() as conn:
        conn.execute("DELETE FROM app_oauth_states WHERE expires_at < now() - interval '1 day'")
        conn.execute("INSERT INTO app_oauth_states (state_hash, code_verifier, return_to, time_zone, force_consent, "
                     "expires_at, business_name) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                     (_hash(state), verifier, return_to, time_zone, force_consent,
                      _now() + timedelta(seconds=config.STATE_SECONDS), business_name))
    return state


def take_state(state: str) -> Optional[Dict[str, Any]]:
    """The state's data, once: used, expired or unknown states give None."""
    with db.pool().connection() as conn:
        row = conn.execute("UPDATE app_oauth_states SET used_at = now() WHERE state_hash = %s AND used_at IS NULL "
                           "AND expires_at > now() RETURNING code_verifier, return_to, time_zone, force_consent, business_name",
                           (_hash(state),)).fetchone()
    if row is None:
        return None
    return {"verifier": row[0], "return_to": row[1], "time_zone": row[2], "force_consent": row[3],
            "business_name": row[4]}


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
def sign_in(sub: str, email: str, name: Optional[str], time_zone: str,
            business_name: Optional[str] = None) -> Dict[str, Any]:
    """The user (created on first sign-in) and their business (one per user, created with them, named
    `business_name` when the sign-up gave one, else "<name>'s business" until the owner names it)."""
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
            given = (business_name or "").strip()
            biz = conn.execute("INSERT INTO app_businesses (id, owner_id, name, time_zone, name_set) VALUES "
                               "(%s, %s, %s, %s, %s) RETURNING id",
                               (uuid.uuid4(), user_id, given or f"{label}'s business", time_zone,
                                bool(given))).fetchone()
    return {"user_id": user_id, "business_id": biz[0], "new_user": bool(new_user)}


def business(business_id: uuid.UUID) -> Dict[str, Any]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT id, name, time_zone, country, group_label, created_at, name_set, horizon_weeks "
                           "FROM app_businesses WHERE id = %s", (business_id,)).fetchone()
    return {"id": str(row[0]), "name": row[1], "name_set": row[6], "time_zone": row[2], "country": row[3],
            "group_label": row[4], "created_at": row[5].isoformat(), "horizon_weeks": row[7]}


def update_business(business_id: uuid.UUID, fields: Dict[str, Any]) -> Dict[str, Any]:
    allowed = {"name", "time_zone", "country", "group_label", "horizon_weeks"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if "name" in sets:
        sets["name_set"] = True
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
TABLES = {"staff": ("app_staff", ("ref", "name", "email", "skills", "active")),
          "rooms": ("app_rooms", ("ref", "name", "type", "location"))}
TITLES = {"dr", "doctor", "mr", "mrs", "ms", "miss", "mx", "prof", "nurse"}


def _slug(name: str, fallback: str) -> str:
    """A short readable id from a name ("Dr. Lee" -> "lee", "Chair 1" -> "chair-1"): used in rule blocks, so the
    translator and the plain words can name things. Set once; renaming keeps it."""
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in TITLES]
    return "-".join(words)[:40].strip("-") or fallback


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
    given = {k: v for k, v in fields.items() if k in cols and k != "ref" and v is not None}
    base = _slug(given.get("name", ""), "staff" if kind == "staff" else "room")
    with db.pool().connection() as conn:
        taken = {r[0] for r in conn.execute(f"SELECT ref FROM {table} WHERE business_id = %s", (business_id,))}
        ref, n = base, 2
        while ref in taken:
            ref, n = f"{base}-{n}", n + 1
        given = {"ref": ref, **given}
        row = conn.execute(f"INSERT INTO {table} (id, business_id, {', '.join(given)}) VALUES (%s, %s"
                           f"{', %s' * len(given)}) RETURNING id, {', '.join(cols)}, created_at",
                           (uuid.uuid4(), business_id, *given.values())).fetchone()
    return _row(kind, row)


def update_item(kind: str, business_id: uuid.UUID, item_id: uuid.UUID,
                fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    table, cols = TABLES[kind]
    sets = {k: v for k, v in fields.items() if k in cols and k != "ref"}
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


# -- milestone 2: hours, rules, proposals, schedules, calendars, event links, publish jobs ----------------------
def hours(business_id: uuid.UUID) -> List[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT slots FROM app_hours WHERE business_id = %s", (business_id,)).fetchone()
    return row[0] if row else []


def set_hours(business_id: uuid.UUID, slots: List[Dict[str, Any]]) -> None:
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_hours (business_id, slots) VALUES (%s, %s) ON CONFLICT (business_id) DO UPDATE "
                     "SET slots = EXCLUDED.slots, updated_at = now()", (business_id, json.dumps(slots)))


def rule_set(business_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    """The current rules (the newest version), or None."""
    with db.pool().connection() as conn:
        row = conn.execute("SELECT id, version, rules, text, created_at FROM app_rule_sets WHERE business_id = %s "
                           "ORDER BY version DESC LIMIT 1", (business_id,)).fetchone()
    if row is None:
        return None
    return {"id": row[0], "version": row[1], "rules": row[2], "text": row[3], "created_at": row[4].isoformat()}


def rule_set_by_id(business_id: uuid.UUID, rid) -> Optional[Dict[str, Any]]:
    if rid is None:
        return None
    with db.pool().connection() as conn:
        row = conn.execute("SELECT id, version, rules, text, created_at FROM app_rule_sets WHERE id = %s AND "
                           "business_id = %s", (rid, business_id)).fetchone()
    return {"id": row[0], "version": row[1], "rules": row[2], "text": row[3], "created_at": row[4].isoformat()} \
        if row else None


def save_rule_set(business_id: uuid.UUID, rules: List[Dict[str, Any]], text: Optional[str]) -> Dict[str, Any]:
    with db.pool().connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"rules:{business_id}",))
        v = conn.execute("SELECT coalesce(max(version), 0) + 1 FROM app_rule_sets WHERE business_id = %s",
                         (business_id,)).fetchone()[0]
        conn.execute("INSERT INTO app_rule_sets (id, business_id, version, rules, text) VALUES (%s, %s, %s, %s, %s)",
                     (uuid.uuid4(), business_id, v, json.dumps(rules), text))
    return rule_set(business_id)


def new_proposal(business_id: uuid.UUID, kind: str, request: Dict[str, Any], result: Dict[str, Any]) -> uuid.UUID:
    """A request in plain English (or a placing) and what it gave. It can be confirmed for a day (expires_at); it
    is kept until the owner deletes it (chat history) or their account."""
    pid = uuid.uuid4()
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_proposals (id, business_id, kind, request, result, expires_at) VALUES "
                     "(%s, %s, %s, %s, %s, now() + interval '1 day')",
                     (pid, business_id, kind, json.dumps(request), json.dumps(result)))
    return pid


def proposal(business_id: uuid.UUID, pid: uuid.UUID, kind: str) -> Optional[Dict[str, Any]]:
    """A live proposal of this business (not used, not expired)."""
    with db.pool().connection() as conn:
        row = conn.execute("SELECT request, result FROM app_proposals WHERE id = %s AND business_id = %s AND kind = %s "
                           "AND used_at IS NULL AND expires_at > now()", (pid, business_id, kind)).fetchone()
    return {"id": pid, "request": row[0], "result": row[1]} if row else None


def update_proposal(pid: uuid.UUID, request: Dict[str, Any], result: Dict[str, Any]) -> None:
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_proposals SET request = %s, result = %s WHERE id = %s",
                     (json.dumps(request), json.dumps(result), pid))


def proposals(business_id: uuid.UUID, kind: str, limit: int, before: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """This business's requests of one kind, newest first (`before`: older than that time)."""
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT id, request, result, created_at, expires_at, used_at FROM app_proposals WHERE "
                            "business_id = %s AND kind = %s" + (" AND created_at < %s" if before else "") +
                            " ORDER BY created_at DESC, id DESC LIMIT %s",
                            (business_id, kind, before, limit) if before else (business_id, kind, limit)).fetchall()
    return [{"id": r[0], "request": r[1], "result": r[2], "created_at": r[3], "expires_at": r[4], "used_at": r[5]}
            for r in rows]


def delete_proposals(business_id: uuid.UUID, kind: str, pid: Optional[uuid.UUID] = None) -> int:
    """Deletes one request of this kind (pid) or all of them; returns how many."""
    with db.pool().connection() as conn:
        return conn.execute("DELETE FROM app_proposals WHERE business_id = %s AND kind = %s"
                            + (" AND id = %s" if pid else ""),
                            (business_id, kind, pid) if pid else (business_id, kind)).rowcount


# -- the thread (the owner's conversation with Cognex) ----------------------------------------------------------
_MSG = "id, role, text, buttons, proposal_id, about, state, item_key, data, created_at, seq"


def _msg(row) -> Dict[str, Any]:
    return dict(zip(("id", "role", "text", "buttons", "proposal_id", "about", "state", "item_key", "data",
                     "created_at", "seq"), row))


_SIDE = ("item", "which", "action_id")      # open messages that wait side by side (a needs-you item, "Yes to which?")


def add_message(business_id: uuid.UUID, role: str, text: str, *, buttons=(), proposal_id=None, about=None,
                state: str = "done", item_key: Optional[str] = None, data=None) -> Optional[Dict[str, Any]]:
    """Adds a message. An open reply to a request closes the request's earlier open message (one request waits
    at a time); needs-you items (item_key, or data item / which / action_id) wait side by side and close nothing.
    With item_key, nothing is added if that item was posted already (None)."""
    side = item_key is not None or any(k in (data or {}) for k in _SIDE)
    if role != "owner":                     # what the owner reads carries our product name only
        text = brand.say(text)
        buttons = [{**b, "label": brand.say(b.get("label"))} if isinstance(b, dict) else b for b in buttons or ()]
    with db.pool().connection() as conn:
        if state == "open" and not side:
            conn.execute("UPDATE app_thread SET state = 'done' WHERE business_id = %s AND state = 'open' AND "
                         "item_key IS NULL AND NOT (data ?| %s)", (business_id, list(_SIDE)))
        row = conn.execute(
            f"INSERT INTO app_thread (id, business_id, role, text, buttons, proposal_id, about, state, item_key, data) "
            f"VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING {_MSG}",
            (uuid.uuid4(), business_id, role, text, json.dumps(list(buttons)), proposal_id, json.dumps(about or {}),
             state, item_key, json.dumps(data or {}))).fetchone()
    return _msg(row) if row else None


def thread(business_id: uuid.UUID, limit: int, before: Optional[int] = None) -> List[Dict[str, Any]]:
    """The newest messages first (before: older than that seq)."""
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {_MSG} FROM app_thread WHERE business_id = %s" +
                            (" AND seq < %s" if before else "") + " ORDER BY seq DESC LIMIT %s",
                            (business_id, before, limit) if before else (business_id, limit)).fetchall()
    return [_msg(r) for r in rows]


def open_message(business_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute(f"SELECT {_MSG} FROM app_thread WHERE business_id = %s AND state = 'open' "
                           "ORDER BY seq DESC LIMIT 1", (business_id,)).fetchone()
    return _msg(row) if row else None


def open_messages(business_id: uuid.UUID) -> List[Dict[str, Any]]:
    """Every Cognex message waiting for a reply, newest first."""
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {_MSG} FROM app_thread WHERE business_id = %s AND state = 'open' "
                            "ORDER BY seq DESC", (business_id,)).fetchall()
    return [_msg(r) for r in rows]


def item_messages(business_id: uuid.UUID) -> List[Dict[str, Any]]:
    """The needs-you items posted (item_key), and open messages carrying one on (data key)."""
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {_MSG} FROM app_thread WHERE business_id = %s AND (item_key IS NOT NULL OR "
                            "(state = 'open' AND data ? 'key'))", (business_id,)).fetchall()
    return [_msg(r) for r in rows]


def thread_businesses() -> List[uuid.UUID]:
    """The businesses whose owner has used the thread or linked a phone (needs-you items are posted into theirs)."""
    with db.pool().connection() as conn:
        return [r[0] for r in conn.execute("SELECT DISTINCT business_id FROM app_thread WHERE role = 'owner' UNION "
                                           "SELECT business_id FROM app_phones WHERE verified_at IS NOT NULL")]


def update_message(business_id: uuid.UUID, mid: uuid.UUID, **fields) -> None:
    cols = {k: (json.dumps(v) if k in ("buttons", "about", "data") else v) for k, v in fields.items()}
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_thread SET " + ", ".join(f"{k} = %s" for k in cols) +
                     " WHERE business_id = %s AND id = %s", (*cols.values(), business_id, mid))


def delete_thread(business_id: uuid.UUID) -> int:
    with db.pool().connection() as conn:
        return conn.execute("DELETE FROM app_thread WHERE business_id = %s", (business_id,)).rowcount


def use_proposal(business_id: uuid.UUID, pid: uuid.UUID) -> bool:
    with db.pool().connection() as conn:
        n = conn.execute("UPDATE app_proposals SET used_at = now() WHERE id = %s AND business_id = %s AND used_at IS NULL",
                         (pid, business_id)).rowcount
    return n > 0


def save_schedule(business_id: uuid.UUID, from_date, to_date, rule_set_id, status: str, request: Dict[str, Any],
                  result: Dict[str, Any]) -> uuid.UUID:
    sid = uuid.uuid4()
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_schedules (id, business_id, from_date, to_date, rule_set_id, status, request, "
                     "result) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                     (sid, business_id, from_date, to_date, rule_set_id, status, json.dumps(request), json.dumps(result)))
    return sid


def next_ref(kind: str, business_id: uuid.UUID, name: str, also_taken=()) -> str:
    """The ref add_item would give a new item with this name now (also_taken: refs about to be used)."""
    table, _ = TABLES[kind]
    base = _slug(name, "staff" if kind == "staff" else "room")
    with db.pool().connection() as conn:
        taken = {r[0] for r in conn.execute(f"SELECT ref FROM {table} WHERE business_id = %s", (business_id,))}
    taken |= set(also_taken)
    ref, n = base, 2
    while ref in taken:
        ref, n = f"{base}-{n}", n + 1
    return ref


def join_schedules(business_id: uuid.UUID, person: Dict[str, Any], from_day, key: str = "people") -> int:
    """A staff member who starts now becomes one of the people of every schedule still running (built or published
    before they joined): nobody's work changes, but the next booking or change can give them work. key "resources":
    a new room, chair, car... the same way (the next booking can use it)."""
    n = 0
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT id, request FROM app_schedules WHERE business_id = %s AND to_date >= %s FOR UPDATE",
                            (business_id, from_day)).fetchall()
        for sid, req in rows:
            have = list((req or {}).get(key) or [])
            if any(p.get("id") == person["id"] for p in have):
                continue
            conn.execute("UPDATE app_schedules SET request = %s WHERE id = %s",
                         (json.dumps({**req, key: have + [person]}), sid))
            n += 1
    return n


def update_person_in_schedules(business_id: uuid.UUID, person: Dict[str, Any], from_day) -> int:
    """A staff member's new name or skills in every schedule still running (their work there is unchanged)."""
    n = 0
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT id, request FROM app_schedules WHERE business_id = %s AND to_date >= %s FOR UPDATE",
                            (business_id, from_day)).fetchall()
        for sid, req in rows:
            people = list((req or {}).get("people") or [])
            if not any(p.get("id") == person["id"] for p in people):
                continue
            conn.execute("UPDATE app_schedules SET request = %s WHERE id = %s", (json.dumps(
                {**req, "people": [{**p, **person} if p.get("id") == person["id"] else p for p in people]}), sid))
            n += 1
    return n


def leave_schedules(business_id: uuid.UUID, ref: str, from_day) -> int:
    """Undoes join_schedules for someone who has no work in them (a creation rolled back)."""
    n = 0
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT id, request, result FROM app_schedules WHERE business_id = %s AND to_date >= %s "
                            "FOR UPDATE", (business_id, from_day)).fetchall()
        for sid, req, result in rows:
            if any(r.get("person") == ref for r in (result or {}).get("schedule") or []):
                continue
            people = [p for p in (req or {}).get("people") or [] if p.get("id") != ref]
            if len(people) != len((req or {}).get("people") or []):
                conn.execute("UPDATE app_schedules SET request = %s WHERE id = %s",
                             (json.dumps({**req, "people": people}), sid))
                n += 1
    return n


def schedule(business_id: uuid.UUID, sid: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT id, from_date, to_date, rule_set_id, status, request, result, created_at, "
                           "published_at FROM app_schedules WHERE id = %s AND business_id = %s",
                           (sid, business_id)).fetchone()
    return _schedule_row(row) if row else None


def latest_schedule(business_id: uuid.UUID, day=None, published_only: bool = False) -> Optional[Dict[str, Any]]:
    """The newest schedule (covering `day` if given)."""
    where, args = "business_id = %s", [business_id]
    if day is not None:
        where += " AND from_date <= %s AND to_date >= %s"
        args += [day, day]
    where += " AND status = 'published'" if published_only else " AND status <> 'superseded'"
    with db.pool().connection() as conn:
        row = conn.execute("SELECT id, from_date, to_date, rule_set_id, status, request, result, created_at, "
                           f"published_at FROM app_schedules WHERE {where} ORDER BY created_at DESC LIMIT 1",
                           args).fetchone()
    return _schedule_row(row) if row else None


def _schedule_row(row) -> Dict[str, Any]:
    return {"id": row[0], "from": row[1], "to": row[2], "rule_set_id": row[3], "status": row[4], "request": row[5],
            "result": row[6], "created_at": row[7].isoformat(), "published_at": row[8].isoformat() if row[8] else None}


def mark_published(business_id: uuid.UUID, sid: uuid.UUID) -> None:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT from_date, to_date FROM app_schedules WHERE id = %s", (sid,)).fetchone()
        conn.execute("UPDATE app_schedules SET status = 'superseded' WHERE business_id = %s AND id <> %s AND "
                     "status IN ('published', 'draft') AND from_date <= %s AND to_date >= %s",
                     (business_id, sid, row[1], row[0]))
        conn.execute("UPDATE app_schedules SET status = 'published', published_at = now() WHERE id = %s", (sid,))


def calendar_names(business_id: uuid.UUID) -> Dict[str, Optional[str]]:
    """{Google calendar id: the name we last gave it}."""
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT calendar_id, summary FROM app_calendars WHERE business_id = %s",
                            (business_id,)).fetchall()
    return {cid: s for cid, s in rows}


def set_calendar_name(business_id: uuid.UUID, calendar_id: str, summary: str) -> None:
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_calendars SET summary = %s WHERE business_id = %s AND calendar_id = %s",
                     (summary, business_id, calendar_id))


def published_schedules(business_id: uuid.UUID, from_day) -> List[uuid.UUID]:
    """The published schedules that end on or after from_day, oldest first."""
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT id FROM app_schedules WHERE business_id = %s AND status = 'published' AND "
                            "to_date >= %s ORDER BY from_date", (business_id, from_day)).fetchall()
    return [r[0] for r in rows]


def calendars(business_id: uuid.UUID) -> Dict[tuple, str]:
    """{(owner_kind, owner_id): Google calendar id}."""
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT owner_kind, owner_id, calendar_id FROM app_calendars WHERE business_id = %s",
                            (business_id,)).fetchall()
    return {(k, oid): cid for k, oid, cid in rows}


def save_calendar(business_id: uuid.UUID, kind: str, owner_id: uuid.UUID, calendar_id: str,
                  summary: Optional[str] = None) -> None:
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_calendars (business_id, owner_kind, owner_id, calendar_id, summary) VALUES "
                     "(%s, %s, %s, %s, %s) ON CONFLICT (business_id, owner_kind, owner_id) DO UPDATE SET "
                     "calendar_id = EXCLUDED.calendar_id, summary = EXCLUDED.summary",
                     (business_id, kind, owner_id, calendar_id, summary))


def forget_calendars(business_id: uuid.UUID) -> None:
    with db.pool().connection() as conn:
        conn.execute("DELETE FROM app_event_links WHERE business_id = %s", (business_id,))
        conn.execute("DELETE FROM app_calendars WHERE business_id = %s", (business_id,))


def event_links(business_id: uuid.UUID, first_day, last_day) -> Dict[str, Dict[str, Any]]:
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT key, day, calendar_id, event_id, content_hash, guest_hash, guests FROM "
                            "app_event_links WHERE business_id = %s AND day BETWEEN %s AND %s",
                            (business_id, first_day, last_day)).fetchall()
    return {k: {"day": d, "calendar_id": c, "event_id": e, "hash": h, "guest_hash": g, "guests": n}
            for k, d, c, e, h, g, n in rows}


def save_link(business_id: uuid.UUID, key: str, day, calendar_id: str, event_id: str, content_hash: str,
              schedule_id: uuid.UUID, guest_hash: Optional[str] = None, guests: Optional[int] = None) -> None:
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_event_links (business_id, key, day, calendar_id, event_id, content_hash, "
                     "schedule_id, guest_hash, guests) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT "
                     "(business_id, key) DO UPDATE SET day = EXCLUDED.day, calendar_id = EXCLUDED.calendar_id, "
                     "event_id = EXCLUDED.event_id, content_hash = EXCLUDED.content_hash, "
                     "schedule_id = EXCLUDED.schedule_id, guest_hash = EXCLUDED.guest_hash, guests = EXCLUDED.guests, "
                     "updated_at = now()",
                     (business_id, key, day, calendar_id, event_id, content_hash, schedule_id, guest_hash, guests))


def drop_link(business_id: uuid.UUID, key: str) -> None:
    with db.pool().connection() as conn:
        conn.execute("DELETE FROM app_event_links WHERE business_id = %s AND key = %s", (business_id, key))


def drop_calendar_links(business_id: uuid.UUID, calendar_id: str) -> None:
    with db.pool().connection() as conn:
        conn.execute("DELETE FROM app_event_links WHERE business_id = %s AND calendar_id = %s", (business_id, calendar_id))


def new_publish_job(business_id: uuid.UUID, schedule_id: uuid.UUID, mode: str = "publish") -> Optional[uuid.UUID]:
    """A queued job, or None while another publish of this business is still running."""
    jid = uuid.uuid4()
    with db.pool().connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"publish:{business_id}",))
        busy = conn.execute("SELECT 1 FROM app_publish_jobs WHERE business_id = %s AND status IN ('queued', 'running') "
                            "AND created_at > now() - interval '30 minutes'", (business_id,)).fetchone()
        if busy:
            return None
        conn.execute("INSERT INTO app_publish_jobs (id, business_id, schedule_id, status, mode) VALUES "
                     "(%s, %s, %s, 'queued', %s)", (jid, business_id, schedule_id, mode))
    return jid


def set_job(jid: uuid.UUID, status: str, counts: Optional[Dict[str, Any]] = None, error: Optional[str] = None) -> None:
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_publish_jobs SET status = %s, counts = coalesce(%s, counts), error = %s, "
                     "finished_at = CASE WHEN %s IN ('done', 'error') THEN now() ELSE NULL END WHERE id = %s",
                     (status, json.dumps(counts) if counts is not None else None, error, status, jid))


def publishing(business_id: uuid.UUID) -> bool:
    with db.pool().connection() as conn:
        return conn.execute("SELECT 1 FROM app_publish_jobs WHERE business_id = %s AND status IN ('queued', 'running') "
                            "AND created_at > now() - interval '30 minutes'", (business_id,)).fetchone() is not None


def job(business_id: uuid.UUID, jid: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT id, schedule_id, status, counts, error, created_at, finished_at, mode "
                           "FROM app_publish_jobs WHERE id = %s AND business_id = %s", (jid, business_id)).fetchone()
        notes = conn.execute("SELECT event_key, action, recipients FROM app_notifications WHERE job_id = %s ORDER BY id",
                             (jid,)).fetchall() if row else []
    if row is None:
        return None
    return {"id": str(row[0]), "schedule_id": str(row[1]), "status": row[2], "counts": row[3], "error": row[4],
            "created_at": row[5].isoformat(), "finished_at": row[6].isoformat() if row[6] else None,
            "mode": row[7], "notified": [{"event": k, "action": a, "recipients": n} for k, a, n in notes]}


# -- section 7: customer appointments and notifications -------------------------------------------------------
APPT_COLS = ("id, type, start_at, end_at, room_id, customers, status, source, invited_at, created_at, updated_at, "
             "optional")


def _appt(row) -> Dict[str, Any]:
    return {"id": str(row[0]), "type": row[1], "start": row[2].isoformat(timespec="minutes"),
            "end": row[3].isoformat(timespec="minutes"), "room_id": str(row[4]) if row[4] else None,
            "customers": row[5], "status": row[6], "source": row[7],
            "invited_at": row[8].isoformat() if row[8] else None, "created_at": row[9].isoformat(),
            "updated_at": row[10].isoformat(), "optional": bool(row[11])}


def appointments(business_id: uuid.UUID, first=None, last=None, booked_only: bool = True) -> List[Dict[str, Any]]:
    """Appointments starting on [first, last] (dates), earliest first."""
    where, args = "business_id = %s", [business_id]
    if first is not None:
        where += " AND start_at >= %s"
        args.append(datetime.combine(first, datetime.min.time()))
    if last is not None:
        where += " AND start_at < %s"
        args.append(datetime.combine(last, datetime.min.time()) + timedelta(days=1))
    if booked_only:
        where += " AND status = 'booked'"
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {APPT_COLS} FROM app_appointments WHERE {where} ORDER BY start_at, id", args).fetchall()
    return [_appt(r) for r in rows]


def appointment(business_id: uuid.UUID, aid: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute(f"SELECT {APPT_COLS} FROM app_appointments WHERE id = %s AND business_id = %s",
                           (aid, business_id)).fetchone()
    return _appt(row) if row else None


def save_appointment(business_id: uuid.UUID, a: Dict[str, Any]) -> Dict[str, Any]:
    """Insert or update (by id) an appointment: {id, type, start, end, room_id, customers, status, source,
    optional}. optional: kept by the owner where they put it, staffed only if it can be."""
    with db.pool().connection() as conn:
        row = conn.execute(
            f"INSERT INTO app_appointments (id, business_id, type, start_at, end_at, room_id, customers, status, source, "
            f"optional) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO UPDATE SET type = "
            f"EXCLUDED.type, start_at = EXCLUDED.start_at, end_at = EXCLUDED.end_at, room_id = EXCLUDED.room_id, "
            f"customers = EXCLUDED.customers, status = EXCLUDED.status, optional = EXCLUDED.optional, updated_at = now() "
            f"WHERE app_appointments.business_id = EXCLUDED.business_id RETURNING {APPT_COLS}",
            (uuid.UUID(a["id"]), business_id, a["type"], datetime.fromisoformat(a["start"]),
             datetime.fromisoformat(a["end"]), uuid.UUID(a["room_id"]) if a.get("room_id") else None,
             json.dumps(a.get("customers", [])), a.get("status", "booked"), a.get("source", "manual"),
             bool(a.get("optional")))).fetchone()
    return _appt(row)


def mark_invited(business_id: uuid.UUID, aid: uuid.UUID) -> bool:
    """True the first time (the customers are invited once)."""
    with db.pool().connection() as conn:
        n = conn.execute("UPDATE app_appointments SET invited_at = now() WHERE id = %s AND business_id = %s AND "
                         "invited_at IS NULL", (aid, business_id)).rowcount
    return n > 0


def note(business_id: uuid.UUID, job_id: Optional[uuid.UUID], key: str, action: str, recipients: int) -> None:
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_notifications (business_id, job_id, event_key, action, recipients) VALUES "
                     "(%s, %s, %s, %s, %s)", (business_id, job_id, key, action, recipients))


# -- absences (migration 17) ---------------------------------------------------------------------------------------
def _absence(row) -> Dict[str, Any]:
    return {"id": row[0], "resource": row[1], "kind": row[6], "from": row[2].isoformat(timespec="minutes"),
            "to": row[3].isoformat(timespec="minutes"), "left_open": row[4] or [], "created_at": row[5].isoformat()}


def absences(business_id: uuid.UUID, first=None, last=None) -> List[Dict[str, Any]]:
    """Absences (staff away, or a resource unavailable) overlapping the days [first, last] (dates; None =
    open-ended), earliest first."""
    where, args = "business_id = %s", [business_id]
    if first is not None:
        where += " AND to_at > %s"
        args.append(datetime.combine(first, datetime.min.time()))
    if last is not None:
        where += " AND from_at < %s"
        args.append(datetime.combine(last, datetime.min.time()) + timedelta(days=1))
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT id, resource, from_at, to_at, left_open, created_at, kind FROM app_absences "
                            f"WHERE {where} ORDER BY from_at, id", args).fetchall()
    return [_absence(r) for r in rows]


def save_absence(business_id: uuid.UUID, record: Dict[str, Any], left_open: List[Dict[str, Any]]) -> None:
    """record: {id, kind ('staff' | 'resource'), resource (the ref), from, to}."""
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_absences (business_id, id, resource, kind, from_at, to_at, left_open) "
                     "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (business_id, id) DO UPDATE SET "
                     "resource = EXCLUDED.resource, kind = EXCLUDED.kind, from_at = EXCLUDED.from_at, "
                     "to_at = EXCLUDED.to_at, left_open = EXCLUDED.left_open",
                     (business_id, record["id"], record["resource"], record["kind"],
                      datetime.fromisoformat(record["from"]), datetime.fromisoformat(record["to"]),
                      json.dumps(left_open)))


def delete_absence(business_id: uuid.UUID, absence_id: str) -> bool:
    with db.pool().connection() as conn:
        return conn.execute("DELETE FROM app_absences WHERE business_id = %s AND id = %s",
                            (business_id, absence_id)).rowcount > 0


# -- the rolling horizon (migration 19) ----------------------------------------------------------------------------
def horizon_businesses() -> List[uuid.UUID]:
    """Businesses the horizon job keeps published: Google connected, and published at least once."""
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT b.id FROM app_businesses b JOIN app_google_connections g ON g.business_id = b.id "
                            "WHERE g.status = 'ok' AND b.horizon_weeks > 0 AND EXISTS (SELECT 1 FROM app_schedules s "
                            "WHERE s.business_id = b.id AND s.status = 'published') ORDER BY b.created_at").fetchall()
    return [r[0] for r in rows]


def schedules_between(business_id: uuid.UUID, first, last) -> List[Dict[str, Any]]:
    """Published and draft schedules overlapping [first, last] (no request/result)."""
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT id, from_date, to_date, status, created_at, rule_set_id FROM app_schedules "
                            "WHERE business_id = %s AND status IN ('published', 'draft') AND from_date <= %s AND "
                            "to_date >= %s ORDER BY from_date", (business_id, last, first)).fetchall()
    return [{"id": r[0], "from": r[1], "to": r[2], "status": r[3], "created_at": r[4], "rule_set_id": r[5]}
            for r in rows]


def set_week_status(business_id: uuid.UUID, first, last, status: str, words: List[str], fixes=()) -> None:
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_week_status (business_id, first_day, last_day, status, words, fixes) VALUES "
                     "(%s, %s, %s, %s, %s, %s) ON CONFLICT (business_id, first_day) DO UPDATE SET last_day = "
                     "EXCLUDED.last_day, status = EXCLUDED.status, words = EXCLUDED.words, fixes = EXCLUDED.fixes, "
                     "updated_at = now()",
                     (business_id, first, last, status, json.dumps(words), json.dumps(list(fixes))))


def week_statuses(business_id: uuid.UUID, from_day) -> List[Dict[str, Any]]:
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT first_day, last_day, status, words, updated_at, fixes FROM app_week_status "
                            "WHERE business_id = %s AND last_day >= %s ORDER BY first_day", (business_id, from_day)
                            ).fetchall()
    return [{"from": r[0].isoformat(), "to": r[1].isoformat(), "status": r[2], "words": r[3],
             "updated_at": r[4].isoformat(), "fixes": r[5]} for r in rows]


def last_publish_error(business_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    """The newest publish job of the last day, if it failed."""
    with db.pool().connection() as conn:
        row = conn.execute("SELECT id, status, error, created_at FROM app_publish_jobs WHERE business_id = %s AND "
                           "created_at > now() - interval '1 day' ORDER BY created_at DESC LIMIT 1",
                           (business_id,)).fetchone()
    return {"id": str(row[0]), "error": row[2], "at": row[3].isoformat()} if row and row[1] == "error" else None


# -- the daily limit on plain-English requests (migration 20) ------------------------------------------------------
def ai_limit(business_id: uuid.UUID, default: int) -> int:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT ai_daily_limit FROM app_businesses WHERE id = %s", (business_id,)).fetchone()
    return row[0] if row and row[0] is not None else default


def ai_take(business_id: uuid.UUID, day, limit: int) -> Optional[int]:
    """Counts one request on `day` if the business is under `limit`: the count now, or None (over the limit)."""
    with db.pool().connection() as conn:
        row = conn.execute("INSERT INTO app_ai_usage (business_id, day, calls) SELECT %s, %s, 1 WHERE %s > 0 "
                           "ON CONFLICT (business_id, day) DO UPDATE SET calls = app_ai_usage.calls + 1 "
                           "WHERE app_ai_usage.calls < %s RETURNING calls", (business_id, day, limit, limit)).fetchone()
    return row[0] if row else None


def ai_used(business_id: uuid.UUID, day) -> int:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT calls FROM app_ai_usage WHERE business_id = %s AND day = %s",
                           (business_id, day)).fetchone()
    return row[0] if row else 0


def update_resource_in_schedules(business_id: uuid.UUID, resource: Dict[str, Any], from_day) -> int:
    """A resource's new place in every schedule still running (the work on it is unchanged)."""
    n = 0
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT id, request FROM app_schedules WHERE business_id = %s AND to_date >= %s FOR UPDATE",
                            (business_id, from_day)).fetchall()
        for sid, req in rows:
            res = list((req or {}).get("resources") or [])
            if not any(r.get("id") == resource["id"] for r in res):
                continue
            conn.execute("UPDATE app_schedules SET request = %s WHERE id = %s", (json.dumps(
                {**req, "resources": [{**r, **resource} if r.get("id") == resource["id"] else r for r in res]}), sid))
            n += 1
    return n


def customer_bookings(business_id: uuid.UUID, email: str) -> int:
    """How many appointments (any status) name this customer."""
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT customers FROM app_appointments WHERE business_id = %s", (business_id,)).fetchall()
    return sum(1 for (cs,) in rows if any(c.get("email", "").lower() == email.lower() for c in cs or []))


def update_customer(business_id: uuid.UUID, email: str, name: Optional[str] = None,
                    new_email: Optional[str] = None) -> int:
    """A customer's new name and/or email in every appointment of theirs and their waiting-list entries; with a new
    email, the slot group in the schedules still running follows (so "keep the same hygienist" still finds them).
    Returns how many appointments changed."""
    old = email.lower()
    n = 0
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT id, customers FROM app_appointments WHERE business_id = %s FOR UPDATE",
                            (business_id,)).fetchall()
        for aid, cs in rows:
            if not any(c.get("email", "").lower() == old for c in cs or []):
                continue
            new = [{**c, **({"name": name} if name else {}), **({"email": new_email} if new_email else {})}
                   if c.get("email", "").lower() == old else c for c in cs]
            conn.execute("UPDATE app_appointments SET customers = %s, updated_at = now() WHERE id = %s",
                         (json.dumps(new), aid))
            n += 1
        sets, args = [], []
        if name:
            sets.append("name = %s")
            args.append(name)
        if new_email:
            sets.append("email = %s")
            args.append(new_email)
        conn.execute(f"UPDATE app_waitlist SET {', '.join(sets)} WHERE business_id = %s AND lower(email) = %s",
                     (*args, business_id, old))
        if new_email:
            was, now = ("c:" + old)[:100], ("c:" + new_email.lower())[:100]
            for sid, req in conn.execute("SELECT id, request FROM app_schedules WHERE business_id = %s AND to_date >= "
                                         "current_date - 1 FOR UPDATE", (business_id,)).fetchall():
                slots = (req or {}).get("slots") or []
                if any(s.get("group") == was for s in slots):
                    conn.execute("UPDATE app_schedules SET request = %s WHERE id = %s", (json.dumps(
                        {**req, "slots": [{**s, "group": now} if s.get("group") == was else s for s in slots]}), sid))
    return n
