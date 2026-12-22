"""Acting on what happens (the first rule: the waiting list).

A customer who declines their invite (seen through the calendar watch, `watch.py`), or a booking the owner cancels,
frees a slot. The waiting-list rule then offers it:

  freeing      a declined booking is cancelled without telling that customer (they said no; publish removes their
               event quietly: status 'declined'); the staff whose shifts change are told as usual (repair)
  offering     an invite ("Offer: ...") to the first `batch` people on the waiting list who fit the slot (type,
               days, times, dates; someone moving up only to an earlier time), in the order they joined; the reply
               limit is `reply_minutes` (30 minutes when the slot is less than 3 hours away; never past its start)
  answers      "Yes": booked through the same path as a booking by hand (repair, fewest changes, the independent
               checker; nothing is booked if it doesn't fit), the others invited are told it's gone (their offer is
               cancelled); "No": the next person; no reply by the limit: their offer is cancelled, the next person
  chains       someone who moves up from a later booking frees it: offered again the same way, up to 3 offers
               in a chain (the first and two more)
  modes        off (nothing), ask (a proposal in "needs you": confirm or dismiss), auto (done at once); what follows
               a confirmed or automatic start (next people, chains) goes on by itself
  log, undo    every step is an action with its words and who was emailed; undoing one goes through the same
               paths (an undo that would clash with what happened since is refused, with why)

Only guests' answers that changed since the last ones handled count (`watch.new_answers`), so our own writes
(they never answer for a guest) never trigger anything. An answer counts as handled, and a calendar's sync token
moves on, only after acting: a crash or restart in between reads the change again, and acting twice is harmless
because every step checks its state first (a booking is freed only while booked, an invite answered only while
open, an offer claimed with an "only if still open" update, so a slot is never given twice)."""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from app import db
from app.enduser import brand, gcal, store, watch
from app.enduser import place as P
from app.enduser import schedule as S
from app.enduser.api import AppError

log = logging.getLogger("cognex.enduser.automations")
RULE = "waitlist"
MODES = ("off", "ask", "auto")
CHAIN_CAP = 3
SHORT_NOTICE, SHORT_REPLY, TOO_LATE = timedelta(hours=3), timedelta(minutes=30), timedelta(minutes=15)
TICK_SECONDS = 60
WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
UNDOABLE = ("free_slot", "offer", "book", "rework")
_locks: Dict[str, threading.RLock] = {}   # re-entrant: a step that triggers another (a cancel that offers the slot) runs inside it
_locks_guard = threading.Lock()


def _lock(bid: uuid.UUID) -> threading.RLock:
    with _locks_guard:
        return _locks.setdefault(str(bid), threading.RLock())


def _soon(fn: Callable[[], Any]) -> None:
    """Runs fn in the background (tests run it at once)."""
    def go() -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 - logged; the next tick tries again
            log.exception("automation failed")
    threading.Thread(target=go, daemon=True, name="automation").start()


def _dt(x: Any) -> datetime:
    return x if isinstance(x, datetime) else datetime.fromisoformat(str(x))


def _when(start: Any, end: Any = None) -> str:
    s = _dt(start)
    return P._fmt(s) + (f"-{_dt(end):%H:%M}" if end else "")


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="minutes")


# -- settings ---------------------------------------------------------------------------------------------------
def settings(bid: uuid.UUID) -> Dict[str, Any]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT mode, batch, reply_minutes FROM app_automations WHERE business_id = %s AND "
                           "rule = %s", (bid, RULE)).fetchone()
    s = {"rule": RULE, "mode": row[0] if row else "off", "batch": row[1] if row else 1,
         "reply_minutes": row[2] if row else 120}
    return {**s, "words": _settings_words(s)}


def _minutes(m: int) -> str:
    return f"{m // 60} hour{'s' if m >= 120 else ''}" if m % 60 == 0 else f"{m} minutes"


def _settings_words(s: Dict[str, Any]) -> str:
    if s["mode"] == "off":
        return "Waiting list: off. A declined or cancelled booking is left as it is."
    who = "the first person" if s["batch"] == 1 else f"the first {s['batch']} people"
    how = "I ask you first, then offer" if s["mode"] == "ask" else "I offer"
    return (f"Waiting list: when a customer declines or you cancel a booking, {how} the slot to {who} on the waiting "
            f"list who fit{'s' if s['batch'] == 1 else ''} it ({_minutes(s['reply_minutes'])} to reply, 30 minutes "
            f"when it's less than 3 hours away). First yes gets it.")


def set_settings(bid: uuid.UUID, mode: Optional[str] = None, batch: Optional[int] = None,
                 reply_minutes: Optional[int] = None) -> Dict[str, Any]:
    cur = settings(bid)
    new = {"mode": mode or cur["mode"], "batch": batch or cur["batch"], "reply_minutes": reply_minutes or
           cur["reply_minutes"]}
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_automations (business_id, rule, mode, batch, reply_minutes) VALUES "
                     "(%s, %s, %s, %s, %s) ON CONFLICT (business_id, rule) DO UPDATE SET mode = EXCLUDED.mode, "
                     "batch = EXCLUDED.batch, reply_minutes = EXCLUDED.reply_minutes, updated_at = now()",
                     (bid, RULE, new["mode"], new["batch"], new["reply_minutes"]))
    if new["mode"] != "off":
        kick(bid)                                   # start watching the calendars now, not at the next tick
    return settings(bid)


def businesses() -> List[uuid.UUID]:
    """Businesses with a rule on, or offers still open."""
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT business_id FROM app_automations WHERE mode <> 'off' UNION "
                            "SELECT business_id FROM app_offers WHERE status = 'open'").fetchall()
    return [r[0] for r in rows]


# -- the waiting list ---------------------------------------------------------------------------------------------
W_COLS = "id, email, name, type, days, from_time, to_time, first_day, last_day, move_from, status, booked, created_at"


def _w(row) -> Dict[str, Any]:
    keys = W_COLS.split(", ")
    w = dict(zip(keys, row))
    w["id"] = str(w["id"])
    for k in ("from_time", "to_time"):
        w[k] = w[k].strftime("%H:%M") if w[k] else None
    for k in ("first_day", "last_day"):
        w[k] = w[k].isoformat() if w[k] else None
    for k in ("move_from", "booked"):
        w[k] = str(w[k]) if w[k] else None
    w["created_at"] = w["created_at"].isoformat()
    return w


def waitlist(bid: uuid.UUID, everyone: bool = False) -> List[Dict[str, Any]]:
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {W_COLS} FROM app_waitlist WHERE business_id = %s"
                            + ("" if everyone else " AND status IN ('waiting', 'offered')") +
                            " ORDER BY created_at, id", (bid,)).fetchall()
    return [_w(r) for r in rows]


def add_waiting(bid: uuid.UUID, e: Dict[str, Any]) -> Dict[str, Any]:
    with db.pool().connection() as conn:
        row = conn.execute(
            f"INSERT INTO app_waitlist (id, business_id, email, name, type, days, from_time, to_time, first_day, "
            f"last_day, move_from) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {W_COLS}",
            (uuid.uuid4(), bid, e["email"], e.get("name"), e["type"], e.get("days"), e.get("from_time"),
             e.get("to_time"), e.get("first_day"), e.get("last_day"), e.get("move_from"))).fetchone()
    return _w(row)


def remove_waiting(bid: uuid.UUID, wid: uuid.UUID) -> bool:
    with db.pool().connection() as conn:
        return conn.execute("UPDATE app_waitlist SET status = 'removed' WHERE business_id = %s AND id = %s AND "
                            "status IN ('waiting', 'offered') RETURNING id", (bid, wid)).fetchone() is not None


def _set_waiting(wid: Any, status: str, booked: Optional[str] = None) -> None:
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_waitlist SET status = %s, booked = COALESCE(%s, booked) WHERE id = %s AND "
                     "status <> 'removed'", (status, uuid.UUID(booked) if booked else None, uuid.UUID(str(wid))))


def _one_waiting(wid: Any) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute(f"SELECT {W_COLS} FROM app_waitlist WHERE id = %s", (uuid.UUID(str(wid)),)).fetchone()
    return _w(row) if row else None


def fits(bid: uuid.UUID, w: Dict[str, Any], slot: Dict[str, Any]) -> bool:
    """Does this waiting-list entry want this slot ({type, start, end})?"""
    s, e = _dt(slot["start"]), _dt(slot["end"])
    if w["type"] != slot["type"]:
        return False
    if w["days"] and WEEKDAYS[s.weekday()] not in w["days"]:
        return False
    if w["from_time"] and s.time() < dtime.fromisoformat(w["from_time"]):
        return False
    if w["to_time"] and e.time() > dtime.fromisoformat(w["to_time"]):
        return False
    if w["first_day"] and s.date() < date.fromisoformat(w["first_day"]):
        return False
    if w["last_day"] and s.date() > date.fromisoformat(w["last_day"]):
        return False
    if w["move_from"]:                               # moving up: only to an earlier time
        mine = store.appointment(bid, uuid.UUID(w["move_from"]))
        if mine is None or mine["status"] != "booked" or _dt(mine["start"]) <= s:
            return False
    return True


# -- the log ------------------------------------------------------------------------------------------------------
A_COLS = "id, rule, kind, status, words, emails, data, parent_id, undo_of, created_at"


def _a(row) -> Dict[str, Any]:
    a = dict(zip(A_COLS.split(", "), row))
    for k in ("id", "parent_id", "undo_of"):
        a[k] = str(a[k]) if a[k] else None
    a["created_at"] = a["created_at"].isoformat()
    a["undo"] = a["kind"] in UNDOABLE and a["status"] == "done"
    return a


def _log(bid: uuid.UUID, kind: str, status: str, words: str, emails=(), data=None, parent=None,
         undo_of=None, rule: str = RULE) -> str:
    aid = uuid.uuid4()
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_actions (id, business_id, rule, kind, status, words, emails, data, parent_id, "
                     "undo_of) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                     (aid, bid, rule, kind, status, words, json.dumps(list(emails)), json.dumps(data or {}),
                      uuid.UUID(str(parent)) if parent else None, uuid.UUID(str(undo_of)) if undo_of else None))
    return str(aid)


def _update(aid: str, **kw) -> None:
    sets, args = [], []
    for k, v in kw.items():
        sets.append(f"{k} = %s")
        args.append(json.dumps(v) if k in ("emails", "data") else v)
    with db.pool().connection() as conn:
        conn.execute(f"UPDATE app_actions SET {', '.join(sets)}, updated_at = now() WHERE id = %s",
                     (*args, uuid.UUID(aid)))


def actions(bid: uuid.UUID, limit: int = 50, status: Optional[str] = None) -> List[Dict[str, Any]]:
    """The log, newest first; `undo` is true only when undoing the step would do something now."""
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {A_COLS} FROM app_actions WHERE business_id = %s"
                            + (" AND status = %s" if status else "") + " ORDER BY created_at DESC, id LIMIT %s",
                            (bid, status, limit) if status else (bid, limit)).fetchall()
    out = [_a(r) for r in rows]
    for a in out:
        if a["undo"]:
            a["undo"] = _plan_undo(bid, a)["can"]
    return out


def action(bid: uuid.UUID, aid: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute(f"SELECT {A_COLS} FROM app_actions WHERE business_id = %s AND id = %s",
                           (bid, aid)).fetchone()
    return _a(row) if row else None


def _children(aid: str) -> List[Dict[str, Any]]:
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {A_COLS} FROM app_actions WHERE parent_id = %s ORDER BY created_at",
                            (uuid.UUID(aid),)).fetchall()
    return [_a(r) for r in rows]


def _email_words(emails: List[Dict[str, str]]) -> str:
    from app.enduser.chat_api import email_words
    return email_words(emails)


# -- offers -------------------------------------------------------------------------------------------------------
O_COLS = "id, action_id, type, start_at, end_at, room_id, depth, skip_email, status, expires_at, taken_by"


def _o(row) -> Dict[str, Any]:
    o = dict(zip(O_COLS.split(", "), row))
    for k in ("id", "action_id", "room_id", "taken_by"):
        o[k] = str(o[k]) if o[k] else None
    o["start"], o["end"] = _iso(o.pop("start_at")), _iso(o.pop("end_at"))
    return o


def _offer(oid: Any) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute(f"SELECT {O_COLS} FROM app_offers WHERE id = %s", (uuid.UUID(str(oid)),)).fetchone()
    return _o(row) if row else None


def _offers_of_action(aid: str) -> List[Dict[str, Any]]:
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {O_COLS} FROM app_offers WHERE action_id = %s", (uuid.UUID(aid),)).fetchall()
    return [_o(r) for r in rows]


def _people(oid: Any, status: Optional[str] = None) -> List[Dict[str, Any]]:
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT p.waitlist_id, p.email, p.calendar_id, p.event_id, p.status, w.name, w.move_from "
                            "FROM app_offer_people p JOIN app_waitlist w ON w.id = p.waitlist_id WHERE p.offer_id = %s"
                            + (" AND p.status = %s" if status else "") + " ORDER BY p.invited_at",
                            (uuid.UUID(str(oid)), status) if status else (uuid.UUID(str(oid)),)).fetchall()
    return [{"waitlist_id": str(r[0]), "email": r[1], "calendar_id": r[2], "event_id": r[3], "status": r[4],
             "name": r[5] or r[1], "move_from": str(r[6]) if r[6] else None} for r in rows]


def _person_status(oid: Any, wid: Any, status: str, only_if: str = "invited") -> bool:
    with db.pool().connection() as conn:
        return conn.execute("UPDATE app_offer_people SET status = %s WHERE offer_id = %s AND waitlist_id = %s AND "
                            "status = %s RETURNING 1", (status, uuid.UUID(str(oid)), uuid.UUID(str(wid)), only_if)
                            ).fetchone() is not None


def _appointments_calendar(bid: uuid.UUID, client: gcal.Client) -> str:
    cid = store.calendars(bid).get(("business", bid))
    if cid:
        return cid
    business = store.business(bid)
    name = S.calendar_name(business, business)
    cid = client.create_calendar(name, business["time_zone"], brand.CALENDAR_DESCRIPTION)
    store.save_calendar(bid, "business", bid, cid, name)
    return cid


def _offer_body(bid: uuid.UUID, business: Dict[str, Any], o: Dict[str, Any], w: Dict[str, Any],
                deadline: datetime) -> Dict[str, Any]:
    room = {str(r["id"]): r for r in store.list_items("rooms", bid)}.get(o["room_id"] or "") or {}
    tz = business["time_zone"]
    what = o["type"]
    moving = ""
    if w.get("move_from"):
        mine = store.appointment(bid, uuid.UUID(w["move_from"]))
        if mine:
            moving = f" Yes moves your {what} on {_when(mine['start'])} to this time."
    return {"summary": f"Offer: {what} at {business['name']}, {_when(o['start'], o['end'])}",
            "description": (f"A {what} opened up at {business['name']}: {_when(o['start'], o['end'])}. Reply Yes to "
                            f"book it, by {_when(deadline)}.{moving} If you reply No, or don't reply by then, it goes "
                            f"to the next person on the waiting list; you stay on the list either way."),
            "start": S._when(o["start"], tz), "end": S._when(o["end"], tz),
            "location": room.get("location") or business["name"],
            "attendees": [{"email": w["email"], **({"displayName": w["name"]} if w.get("name") else {})}],
            "guestsCanModify": False, "guestsCanInviteOthers": False, "guestsCanSeeOtherGuests": False,
            "extendedProperties": {"private": {"cognex": "1", "cognex_offer": o["id"]}}}


def _drop_event(client: gcal.Client, p: Dict[str, Any], tell: bool) -> None:
    if p.get("event_id"):
        try:
            client.delete_event(p["calendar_id"], p["event_id"], "all" if tell else "none")
        except gcal.CalendarError:
            log.warning("couldn't remove offer event %s", p["event_id"])


def offer_slot(bid: uuid.UUID, slot: Dict[str, Any], depth: int, skip_email: Optional[str], parent: Optional[str],
               client: gcal.Client) -> Optional[str]:
    """Offers a free slot {type, start, end, room_id} to the waiting list (the first batch). Returns the offer id."""
    business = store.business(bid)
    now = P.now_local(business["time_zone"])
    what = f"{_when(slot['start'], slot['end'])} {slot['type']}"
    if _dt(slot["start"]) - now < TOO_LATE:
        _log(bid, "offer", "done", f"{what} starts too soon to offer; it stays open.", parent=parent)
        return None
    aid = _log(bid, "offer", "done", f"Offering {what}.", parent=parent)
    oid = uuid.uuid4()
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_offers (id, business_id, action_id, type, start_at, end_at, room_id, depth, "
                     "skip_email) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                     (oid, bid, uuid.UUID(aid), slot["type"], _dt(slot["start"]), _dt(slot["end"]),
                      uuid.UUID(slot["room_id"]) if slot.get("room_id") else None, depth, (skip_email or "").lower()))
    _update(aid, data={"offer_id": str(oid), "depth": depth})
    _invite_next(bid, str(oid), client, first_action=aid)
    return str(oid)


def _fitting(bid: uuid.UUID, o: Dict[str, Any]) -> List[Dict[str, Any]]:
    tried = {p["waitlist_id"] for p in _people(o["id"])}
    return [w for w in waitlist(bid) if w["status"] == "waiting" and w["id"] not in tried
            and w["email"].lower() != (o["skip_email"] or "") and fits(bid, w, o)]


def _invite_next(bid: uuid.UUID, oid: str, client: gcal.Client, first_action: Optional[str] = None) -> List[str]:
    o = _offer(oid)
    if o is None or o["status"] != "open":
        return []
    business = store.business(bid)
    s = settings(bid)
    now = P.now_local(business["time_zone"])
    what = f"{_when(o['start'], o['end'])} {o['type']}"
    batch = _fitting(bid, o)[:s["batch"]]
    if not batch or _dt(o["start"]) - now < TOO_LATE:
        with db.pool().connection() as conn:
            conn.execute("UPDATE app_offers SET status = 'nobody' WHERE id = %s AND status = 'open'",
                         (uuid.UUID(oid),))
        words = (f"Nobody {'' if first_action else 'else '}on the waiting list fits {what}; it stays open."
                 if batch == [] else f"{what} starts too soon to offer again; it stays open.")
        if first_action:
            _update(first_action, words=words)
        else:
            _log(bid, "offer_next", "done", words, parent=o["action_id"])
        return []
    reply = SHORT_REPLY if _dt(o["start"]) - now < SHORT_NOTICE else timedelta(minutes=s["reply_minutes"])
    deadline = min(now + reply, _dt(o["start"]))
    cid = _appointments_calendar(bid, client)
    sent = []
    for w in batch:
        eid = client.insert_event(cid, _offer_body(bid, business, o, w, deadline), "all")
        with db.pool().connection() as conn:
            conn.execute("INSERT INTO app_offer_people (offer_id, waitlist_id, email, calendar_id, event_id) VALUES "
                         "(%s, %s, %s, %s, %s)", (uuid.UUID(oid), uuid.UUID(w["id"]), w["email"].lower(), cid, eid))
        _set_waiting(w["id"], "offered")
        sent.append(w)
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_offers SET expires_at = %s WHERE id = %s", (deadline, uuid.UUID(oid)))
    emails = [{"email": w["email"], "name": w["name"] or w["email"], "what": "offer"} for w in sent]
    words = (f"Offered {what} to {', '.join(w['name'] or w['email'] for w in sent)} (reply by "
             f"{_when(deadline)}). {_email_words(emails)}")
    if first_action:
        _update(first_action, words=words, emails=emails)
    else:
        _log(bid, "offer_next", "done", words, emails, {"offer_id": oid}, parent=o["action_id"])
    return [w["id"] for w in sent]


def _withdraw(bid: uuid.UUID, o: Dict[str, Any], client: gcal.Client, status: str = "withdrawn") -> List[Dict[str, str]]:
    """Ends an open offer: everyone still invited is told it's gone. Returns who was emailed."""
    with db.pool().connection() as conn:
        if conn.execute("UPDATE app_offers SET status = %s WHERE id = %s AND status = 'open' RETURNING 1",
                        (status, uuid.UUID(o["id"]))).fetchone() is None:
            return []
    emails = []
    for p in _people(o["id"], "invited"):
        if _person_status(o["id"], p["waitlist_id"], "withdrawn"):
            _drop_event(client, p, tell=True)
            _set_waiting(p["waitlist_id"], "waiting")
            emails.append({"email": p["email"], "name": p["name"], "what": "cancellation"})
    return emails


def _wait_idle(bid: uuid.UUID, seconds: float = 120) -> None:
    end = time.monotonic() + seconds
    while store.publishing(bid) and time.monotonic() < end:
        time.sleep(0.5)


def _retrying(bid: uuid.UUID, fn: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """fn (a booking change) once the calendars aren't being updated; once more if it was 'busy' anyway."""
    _wait_idle(bid)
    try:
        return fn()
    except AppError as exc:
        if exc.code != "busy":
            raise
        _wait_idle(bid)
        return fn()


def _take(bid: uuid.UUID, o: Dict[str, Any], p: Dict[str, Any], client: gcal.Client) -> None:
    """p said yes: book them (or move them up), tell the others it's gone, offer the slot they left (a chain)."""
    from app.enduser import appointments_api as A
    with db.pool().connection() as conn:
        won = conn.execute("UPDATE app_offers SET status = 'taken', taken_by = %s WHERE id = %s AND status = 'open' "
                           "RETURNING 1", (uuid.UUID(p["waitlist_id"]), uuid.UUID(o["id"]))).fetchone()
    if not won:
        return
    w = _one_waiting(p["waitlist_id"]) or {"name": p["name"], "email": p["email"], "move_from": None}
    who = w.get("name") or w["email"]
    what = f"{_when(o['start'], o['end'])} {o['type']}"
    old = store.appointment(bid, uuid.UUID(w["move_from"])) if w.get("move_from") else None
    if old is not None and old["status"] != "booked":
        old = None
    to = {"start": o["start"], "end": o["end"], "room_id": o["room_id"]}
    try:
        if old:
            try:
                done = _retrying(bid, lambda: A.move_internal(bid, uuid.UUID(old["id"]), to))
            except AppError as exc:
                if exc.code != "other_schedule":
                    raise
                done = _retrying(bid, lambda: A.book_internal(bid, {**old, **to, "id": str(uuid.uuid4())}))
                _retrying(bid, lambda: A.cancel_internal(bid, uuid.UUID(old["id"]), "declined"))
        else:
            done = _retrying(bid, lambda: A.book_internal(bid, {
                "id": str(uuid.uuid4()), "type": o["type"], **to, "status": "booked", "source": "waitlist",
                "customers": [{"email": w["email"], **({"name": w["name"]} if w.get("name") else {})}]}))
    except AppError as exc:
        _person_status(o["id"], p["waitlist_id"], "failed", only_if="invited")
        _drop_event(client, p, tell=True)
        _set_waiting(p["waitlist_id"], "waiting")
        with db.pool().connection() as conn:
            conn.execute("UPDATE app_offers SET status = 'open', taken_by = NULL WHERE id = %s", (uuid.UUID(o["id"]),))
        gone = _withdraw(bid, o, client)
        _log(bid, "book", "failed", f"{who} said yes to {what}, but it couldn't be booked: {exc.message}. The offer "
             f"is withdrawn. " + _email_words([{"email": w["email"], "name": who, "what": "cancellation"}] + gone),
             parent=o["action_id"])
        return
    _person_status(o["id"], p["waitlist_id"], "accepted")
    _drop_event(client, p, tell=False)              # their booking's own invite (or update) replaces it
    appt = (done.get("appointment") or {}).get("id")
    _set_waiting(p["waitlist_id"], "booked", appt)
    lost = []
    for q in _people(o["id"], "invited"):
        if _person_status(o["id"], q["waitlist_id"], "lost"):
            _drop_event(client, q, tell=True)
            _set_waiting(q["waitlist_id"], "waiting")
            lost.append({"email": q["email"], "name": q["name"], "what": "cancellation: taken"})
    emails = [{"email": w["email"], "name": who, "what": "update: new time" if old else "invite"}] + lost
    words = (f"{who} said yes: " + (f"moved from {_when(old['start'])} to {what}." if old else f"booked {what}.")
             + f" {_email_words(emails)}")
    aid = _log(bid, "book", "done", words, emails, {"appointment_id": appt, "offer_id": o["id"],
               "waitlist_id": p["waitlist_id"], "moved_from": {k: old[k] for k in ("start", "end", "room_id")}
               if old else None}, parent=o["action_id"])
    if old:                                          # the slot they left: offered again, up to the chain's cap
        freed = {"type": old["type"], "start": old["start"], "end": old["end"], "room_id": old["room_id"]}
        if o["depth"] < CHAIN_CAP:
            offer_slot(bid, freed, o["depth"] + 1, w["email"], aid, client)
        else:
            _log(bid, "offer", "done", f"{_when(old['start'], old['end'])} {old['type']} is free again; not offered "
                 f"(a chain stops after {CHAIN_CAP} offers).", parent=aid)


def _on_offer_answer(bid: uuid.UUID, oid: str, p: Dict[str, Any], answer: str, client: gcal.Client) -> None:
    o = _offer(oid)
    if o is None or p["status"] != "invited":
        return
    if answer == "accepted":
        if o["status"] == "open":
            _take(bid, o, p, client)
        return
    if not _person_status(oid, p["waitlist_id"], "declined"):
        return
    _drop_event(client, p, tell=False)
    _set_waiting(p["waitlist_id"], "waiting")
    _log(bid, "offer_answer", "done", f"{p['name']} said no to {_when(o['start'], o['end'])} {o['type']}.",
         parent=o["action_id"])
    if o["status"] == "open" and not _people(oid, "invited"):
        _invite_next(bid, oid, client)


def expire(bid: uuid.UUID, client: gcal.Client) -> int:
    """Offers past their reply limit: those who didn't answer are told it's gone; the next people are invited."""
    business = store.business(bid)
    now = P.now_local(business["time_zone"])
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {O_COLS} FROM app_offers WHERE business_id = %s AND status = 'open' AND "
                            "expires_at <= %s", (bid, now)).fetchall()
    for o in map(_o, rows):
        late = []
        for p in _people(o["id"], "invited"):
            if _person_status(o["id"], p["waitlist_id"], "expired"):
                _drop_event(client, p, tell=True)
                _set_waiting(p["waitlist_id"], "waiting")
                late.append(p)
        if late:
            emails = [{"email": p["email"], "name": p["name"], "what": "cancellation: no reply"} for p in late]
            _log(bid, "offer_answer", "done", f"No reply from {', '.join(p['name'] for p in late)} by the limit for "
                 f"{_when(o['start'], o['end'])} {o['type']}. {_email_words(emails)}", emails, parent=o["action_id"])
        _invite_next(bid, o["id"], client)
    return len(rows)


# -- what triggers it ---------------------------------------------------------------------------------------------
def _slot_of(a: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": a["type"], "start": a["start"], "end": a["end"], "room_id": a.get("room_id")}


def _preview(bid: uuid.UUID, slot: Dict[str, Any], skip: str) -> List[str]:
    """Who would be offered the slot now (names; empty: nobody on the waiting list fits it)."""
    o = {**slot, "id": str(uuid.uuid4()), "skip_email": skip.lower()}
    n = settings(bid)["batch"]
    fit = [w for w in waitlist(bid) if w["status"] == "waiting" and w["email"].lower() != skip.lower()
           and fits(bid, w, o)][:n]
    return [w["name"] or w["email"] for w in fit]


def _customer_name(a: Dict[str, Any], email: str) -> str:
    c = next((c for c in a["customers"] if c["email"].lower() == email.lower()), {})
    return c.get("name") or email


def _on_appt_decline(bid: uuid.UUID, appt_id: uuid.UUID, email: str, client: gcal.Client) -> None:
    a = store.appointment(bid, appt_id)
    if a is None or a["status"] != "booked" or email not in {c["email"].lower() for c in a["customers"]}:
        return
    business = store.business(bid)
    if _dt(a["start"]) <= P.now_local(business["time_zone"]):
        return
    who, what = _customer_name(a, email), f"{_when(a['start'], a['end'])} {a['type']}"
    mode = settings(bid)["mode"]
    data = {"appointment_id": a["id"], "email": email}
    if mode == "off":
        _log(bid, "declined", "done", f"{who} declined {what}. The waiting list is off, so it stays booked.", data=data)
    elif mode == "ask":
        fit = _preview(bid, _slot_of(a), email)
        _log(bid, "declined", "proposed", f"{who} declined {what}. Free it ({who} isn't emailed) and offer it to "
             f"{', '.join(fit)}?" if fit else f"{who} declined {what}. Free it ({who} isn't emailed)? Nobody on the "
             "waiting list fits it now.", data=data)
    else:
        aid = _log(bid, "declined", "done", f"{who} declined {what}.", data=data)
        _free_declined(bid, a, email, aid, client)


def _free_declined(bid: uuid.UUID, a: Dict[str, Any], email: str, parent: str, client: gcal.Client) -> None:
    from app.enduser import appointments_api as A
    who, what = _customer_name(a, email), f"{_when(a['start'], a['end'])} {a['type']}"
    _retrying(bid, lambda: A.cancel_internal(bid, uuid.UUID(a["id"]), "declined"))
    fid = _log(bid, "free_slot", "done", f"Freed {what} ({who} declined; not emailed).",
               data={"appointment_id": a["id"]}, parent=parent)
    offer_slot(bid, _slot_of(a), 1, email, fid, client)


def freed(bid: uuid.UUID, a: Optional[Dict[str, Any]], why: str) -> None:
    """The owner cancelled a booking (by hand or in chat): the waiting-list rule may offer the slot. Never fails the
    cancel itself."""
    try:
        if a is None or settings(bid)["mode"] == "off":
            return
        business = store.business(bid)
        if _dt(a["start"]) - P.now_local(business["time_zone"]) < TOO_LATE:
            return
        skip = (a["customers"][0]["email"] if a.get("customers") else "")
        what = f"{_when(a['start'], a['end'])} {a['type']}"
        data = {"slot": _slot_of(a), "skip_email": skip}
        if settings(bid)["mode"] == "ask":
            fit = _preview(bid, _slot_of(a), skip)
            if not fit:                              # nothing to ask: noted in the log, no buttons
                _log(bid, "cancelled", "done", f"You cancelled {what}. Nobody on the waiting list fits it.", data=data)
                return
            _log(bid, "cancelled", "proposed", f"You cancelled {what}: offer it to {', '.join(fit)}?", data=data)
            return
        aid = _log(bid, "cancelled", "done", f"You cancelled {what}.", data=data)
        _soon(lambda: _locked(bid, lambda c: offer_slot(bid, _slot_of(a), 1, skip, aid, c)))
    except Exception:  # noqa: BLE001
        log.exception("waiting list after a cancel failed")


def _locked(bid: uuid.UUID, fn: Callable[[gcal.Client], Any]) -> Any:
    with _lock(bid):
        return fn(gcal.Client(bid))


# -- staff rework: someone declines a shift in their calendar -------------------------------------------------------
def rework_settings(bid: uuid.UUID) -> Dict[str, Any]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT mode, move_customers FROM app_automations WHERE business_id = %s AND rule = "
                           "'rework'", (bid,)).fetchone()
    s = {"rule": "rework", "mode": row[0] if row else "off", "move_customers": bool(row[1]) if row else False}
    return {**s, "words": _rework_words(s)}


def _rework_words(s: Dict[str, Any]) -> str:
    when = "when a staff member declines a shift in their calendar"
    if s["mode"] == "off":
        return f"Staff rework: off. Nothing changes {when}; tell me in chat if someone is out."
    if s["mode"] == "ask":
        return f"Staff rework: {when}, I work out who covers it and ask you first."
    return (f"Staff rework: {when}, I hand their work to others right away (the staff whose shifts change are "
            "told); " + ("an appointment that would need a new time gets the first one (its customer is told)."
                         if s["move_customers"] else "an appointment that would need a new time is left to you."))


def set_rework(bid: uuid.UUID, mode: Optional[str] = None, move_customers: Optional[bool] = None) -> Dict[str, Any]:
    cur = rework_settings(bid)
    new = {"mode": mode or cur["mode"],
           "move_customers": cur["move_customers"] if move_customers is None else move_customers}
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO app_automations (business_id, rule, mode, move_customers) VALUES (%s, 'rework', %s, "
                     "%s) ON CONFLICT (business_id, rule) DO UPDATE SET mode = EXCLUDED.mode, move_customers = "
                     "EXCLUDED.move_customers, updated_at = now()", (bid, new["mode"], new["move_customers"]))
    if new["mode"] != "off":
        kick(bid)
    return rework_settings(bid)


def _absence(bid: uuid.UUID, absence_id: str) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT id FROM app_absences WHERE business_id = %s AND id = %s",
                           (bid, absence_id)).fetchone()
    return {"id": row[0]} if row else None


def _local(when: Dict[str, Any], tz: str) -> Optional[datetime]:
    from zoneinfo import ZoneInfo
    if not (when or {}).get("dateTime"):
        return None
    d = datetime.fromisoformat(when["dateTime"].replace("Z", "+00:00"))
    if d.tzinfo is None:                             # a wall-clock time in the event's own time zone
        d = d.replace(tzinfo=ZoneInfo(when.get("timeZone") or tz))
    return d.astimezone(ZoneInfo(tz)).replace(tzinfo=None)


def _on_shift_answer(bid: uuid.UUID, staff_id: str, e: Dict[str, Any], email: str, answer: str) -> None:
    """A staff member answered one of their shift events: "declined" means they're out for it."""
    from app.enduser import absences as AB
    person = next((x for x in store.list_items("staff", bid) if str(x["id"]) == staff_id), None)
    if person is None or (person.get("email") or "").lower() != email or not person.get("active", True):
        return                                       # only the person whose shift it is counts
    business = store.business(bid)
    tz = business["time_zone"]
    s0, s1 = _local(e.get("start"), tz), _local(e.get("end"), tz)
    now = P.now_local(tz).replace(second=0, microsecond=0)
    if s0 is None or s1 is None or s1 <= now:
        return
    s0 = max(s0, now)
    name, what = person["name"], f"{_when(s0, s1)} shift"
    away = [a for a in store.absences(bid, s0.date(), s1.date()) if a["kind"] == AB.STAFF
            and a["resource"] == person["ref"] and AB.overlaps(a, person["ref"], s0, s1)]
    if answer == "accepted":
        if away:
            _log(bid, "staff_back", "done", f"{name} accepted their {what} again. They still count as out then: undo "
                 "the rework if they're working.", rule="rework")
        return
    if away:
        return                                       # already out then (said in chat, or declined before)
    _staff_out(bid, person, s0, s1, f"{name} declined their {what} in their calendar.")


def _staff_out(bid: uuid.UUID, person: Dict[str, Any], s0: datetime, s1: datetime, head: str) -> None:
    """`person` is out in [s0, s1): the staff rework rule decides what happens (the chat's absence, for that time)."""
    name = person["name"]
    cfg = rework_settings(bid)
    if cfg["mode"] == "off":
        _log(bid, "staff_out", "done", head + " Staff rework is off: nothing changed. Tell me in chat if they're out.",
             rule="rework")
        return
    from app.enduser import appointments_api as A
    from app.enduser import chat_api as CA
    setup = A._setup_all(bid)
    ctx = CA.context(bid, setup)
    req = {"kind": "absence", "staff": person["ref"], "from_day": s0.date().isoformat(), "to_day": s0.date().isoformat(),
           "part": {"name": "shift", "from": f"{s0:%H:%M}", "to": "24:00" if s1.date() > s0.date() else f"{s1:%H:%M}"}}
    prop = CA.propose_absence(bid, setup, ctx, req)
    if prop.get("status") != "ready":
        _log(bid, "staff_out", "done", f"{head} {prop.get('words', '')} {' '.join(prop.get('why') or [])}".strip(),
             rule="rework")
        return
    interp = {"status": "ready", "request": req, "questions": []}
    pid = store.new_proposal(bid, "chat", {"text": head, "source": "calendar", "context": ctx, "answers": []},
                             {"interpret": interp, "proposal": prop})
    words = f"{head} {prop['words']} {CA.email_words(prop.get('emails') or [])}"
    data = {"proposal_id": str(pid), "absence_id": prop["_record"]["id"], "name": name}
    appts = [i for i in prop.get("uncovered", []) if not i.get("shift")]
    automatic = cfg["mode"] == "auto" and (not appts or (cfg["move_customers"] and all(i["options"] for i in appts)))
    if not automatic:
        why = ("" if cfg["mode"] == "ask" else " An appointment would need a new time: you choose it." if
               not cfg["move_customers"] else " An appointment has no new time that fits: you choose.")
        _log(bid, "staff_out", "proposed", words + why, data=data, rule="rework")
        return
    aid = _log(bid, "staff_out", "done", head, data=data, rule="rework")
    _rework(bid, action(bid, uuid.UUID(aid)), {}, automatic=True)


def _rework(bid: uuid.UUID, a: Dict[str, Any], choices: Dict[str, Any], automatic: bool = False) -> None:
    """Confirms a staff-out proposal through the same path as the owner's chat confirm: slots of the hours nobody
    can take are left open; appointments that need a new time take the owner's choice (or, automatically with
    move_customers, the first new time)."""
    from app.enduser import chat_api as CA
    p = store.proposal(bid, uuid.UUID(a["data"]["proposal_id"]), "chat")
    if p is None:
        _update(a["id"], status="stale")
        raise AppError(409, "changed", "this proposal is no longer open (older than a day, or already confirmed)")
    items = p["result"]["proposal"].get("uncovered", [])
    picks = {i["ref"]: "leave_open" for i in items if i.get("shift")}
    picks.update({i["ref"]: 0 for i in items if not i.get("shift") and automatic})
    picks.update(choices)
    try:
        done = _retrying(bid, lambda: CA.confirm_proposal(bid, p["id"], 0, picks))
    except AppError as exc:
        if exc.code == "changed":
            _update(a["id"], status="stale")
        raise
    if a["status"] == "proposed":
        _update(a["id"], status="done")
    emails = done.get("emails") or []
    _log(bid, "rework", "done", f"{done.get('words', '')} {_email_words(emails)}".strip(), emails,
         {"absence_id": a["data"]["absence_id"], "name": a["data"].get("name")}, parent=a["id"], rule="rework")


# -- the owner's own edits in Google Calendar --------------------------------------------------------------------
EDITS = "edits"


class _Later(Exception):
    """The calendars are being written right now: this change is looked at again next time."""


def _links(bid: uuid.UUID) -> Dict[str, Dict[str, Any]]:
    """{Google event id: our link (key, when we last wrote it, ...)}."""
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT event_id, key, updated_at, calendar_id, day, content_hash, guest_hash, guests, "
                            "schedule_id FROM app_event_links WHERE business_id = %s", (bid,)).fetchall()
    keys = ("key", "updated_at", "calendar_id", "day", "hash", "guest_hash", "guests", "schedule_id")
    return {r[0]: {"event_id": r[0], **dict(zip(keys, r[1:]))} for r in rows}


def _edited_after_us(e: Dict[str, Any], link: Dict[str, Any]) -> bool:
    """Google says the event changed after we last wrote it (our own writes never count)."""
    u = e.get("updated")
    if not u:
        return True
    return datetime.fromisoformat(u.replace("Z", "+00:00")) > link["updated_at"] + timedelta(seconds=2)


def _shift_window(bid: uuid.UUID, key: str) -> Optional[Tuple[datetime, datetime]]:
    """When the shift event `key` (staff:<id>:<day>:<n>) runs in the schedule as we wrote it."""
    day = date.fromisoformat(key.split(":")[2])
    sched = store.latest_schedule(bid, day, True)
    if sched is None:
        return None
    business = store.business(bid)
    staff = [x for x in store.list_items("staff", bid) if x["active"]]
    events = S.events(business, staff, store.list_items("rooms", bid), sched["result"].get("schedule", []),
                      store.appointments(bid, sched["from"], sched["to"]))
    e = next((x for x in events if x["key"] == key), None)
    if e is None:
        return None
    return (datetime.fromisoformat(e["body"]["start"]["dateTime"][:16]),
            datetime.fromisoformat(e["body"]["end"]["dateTime"][:16]))


def _expect(bid: uuid.UUID, a: Dict[str, Any], link: Dict[str, Any]) -> Callable[[], None]:
    """Records that the customer's event already shows `a` as the owner set it in Google (so the publish that
    follows doesn't write it again, and nobody gets a second email). Returns how to undo that record."""
    business = store.business(bid)
    key = f"appt:{a['id']}"
    mine = next(x for x in S.events(business, [], store.list_items("rooms", bid), [], [{**a, "status": "booked"}])
                if x["key"] == key)
    store.save_link(bid, key, date.fromisoformat(a["start"][:10]), link["calendar_id"], e_id(link), mine["hash"],
                    link["schedule_id"], mine.get("guest_hash"), link["guests"])

    def back() -> None:
        store.save_link(bid, key, link["day"], link["calendar_id"], e_id(link), link["hash"], link["schedule_id"],
                        link["guest_hash"], link["guests"])
    return back


def e_id(link: Dict[str, Any]) -> str:
    return link["event_id"]


def _who(a: Dict[str, Any]) -> str:
    c = (a.get("customers") or [{}])[0]
    return c.get("name") or c.get("email") or "the customer"


def _hand_edit(bid: uuid.UUID, e: Dict[str, Any], link: Dict[str, Any]) -> None:
    """The owner changed one of our events in Google Calendar (moved or deleted it)."""
    kind = link["key"].split(":")[0]
    if kind not in ("appt", "staff"):
        return                                       # room events are ours alone; nothing to read from them
    gone = e.get("status") == "cancelled"
    if not gone and not _edited_after_us(e, link):
        return
    if store.publishing(bid):
        raise _Later()
    tz = store.business(bid)["time_zone"]
    now = P.now_local(tz)
    if kind == "appt":
        a = store.appointment(bid, uuid.UUID(link["key"].split(":", 1)[1]))
        if a is None or a["status"] != "booked" or _dt(a["end"]) <= now:
            return
        if gone:
            _hand_cancel(bid, a, link)
            return
        s0, s1 = _local(e.get("start"), tz), _local(e.get("end"), tz)
        if s0 is None or s1 is None or (_iso(s0), _iso(s1)) == (a["start"], a["end"]):
            return                                   # its time is as we have it (only an answer or the text changed)
        _hand_move(bid, a, s0, s1, link)
        return
    win = _shift_window(bid, link["key"])
    person = next((x for x in store.list_items("staff", bid) if str(x["id"]) == link["key"].split(":")[1]), None)
    if win is None or person is None or win[1] <= now:
        return
    what = f"{person['name']}'s {_when(*win)} shift"
    if gone:
        _staff_out(bid, person, max(win[0], now.replace(second=0, microsecond=0)), win[1],
                   f"You deleted {what} in Google Calendar.")
        return
    s0, s1 = _local(e.get("start"), tz), _local(e.get("end"), tz)
    if s0 is None or (s0, s1) == win:
        return
    _log(bid, "hand_shift", "proposed", f"You moved {what} to {_when(s0, s1)} in Google Calendar. Shifts follow the "
         f"schedule: put it back, or tell me in chat what changed (for example \"{person['name']} is out\").",
         data={"key": link["key"], "event_id": e_id(link)}, rule=EDITS)


def _hand_cancel(bid: uuid.UUID, a: Dict[str, Any], link: Dict[str, Any]) -> None:
    from app.enduser import appointments_api as A
    _retrying(bid, lambda: A.cancel_internal(bid, uuid.UUID(a["id"]), "removed"))
    _log(bid, "hand_cancel", "done", f"You deleted {_who(a)}'s {_when(a['start'], a['end'])} {a['type']} in Google "
         "Calendar: cancelled.", data={"appointment_id": a["id"]}, rule=EDITS)
    _ask_tell(bid, a, "cancel", link)
    freed(bid, a, "cancelled")                       # the waiting-list rule may offer the slot


def _ask_tell(bid: uuid.UUID, a: Dict[str, Any], what: str, link: Dict[str, Any]) -> None:
    """After the owner moved or deleted a customer's booking in Google Calendar: Google asked them whether to email
    the customer, and nothing tells Cognex what they chose. So the owner is asked, with a one-tap send: never a
    customer left with a wrong time silently."""
    who = _who(a)
    if what == "update":
        words = (f"Tell {who} about the change? You moved their {a['type']} to {_when(a['start'], a['end'])} in "
                 f"Google Calendar; Google asked you whether to email them, and Breachs can't see what you chose. "
                 f"Send: they get the updated invitation.")
    else:
        words = (f"Tell {who} their {a['type']} on {_when(a['start'], a['end'])} is cancelled? You deleted it in "
                 f"Google Calendar; Google asked you whether to email them, and Breachs can't see what you chose. "
                 f"Send: they get the cancellation.")
    _log(bid, "tell", "proposed", words, data={"appointment_id": a["id"], "what": what,
                                               "calendar_id": link["calendar_id"], "event_id": link["event_id"]},
         rule=EDITS)


def _tell(bid: uuid.UUID, act: Dict[str, Any], client: gcal.Client) -> None:
    """The one-tap send: Google emails the customer the updated invitation, or the cancellation."""
    d = act["data"]
    appt = store.appointment(bid, uuid.UUID(d["appointment_id"]))
    if appt is None or (d["what"] == "update" and appt["status"] != "booked"):
        _update(act["id"], status="stale")
        raise AppError(409, "changed", "that booking was changed since; nothing was sent")
    business = store.business(bid)
    key = f"appt:{appt['id']}"
    mine = next(x for x in S.events(business, [], store.list_items("rooms", bid), [], [{**appt, "status": "booked"}])
                if x["key"] == key)
    c = (appt.get("customers") or [{}])[0]
    if d["what"] == "update":
        link = next((x for x in _links(bid).values() if x["key"] == key), None)
        if link is None:
            raise AppError(409, "changed", "that booking's event isn't ours any more; nothing was sent")
        client.update_event(link["calendar_id"], link["event_id"], mine["body"], "all")
        store.save_link(bid, key, link["day"], link["calendar_id"], link["event_id"], mine["hash"],
                        link["schedule_id"], mine.get("guest_hash"), link["guests"])
        emails = [{"email": c.get("email", ""), "name": _who(appt), "what": "update: new time"}]
    else:
        if appt["status"] == "booked":
            _update(act["id"], status="stale")
            raise AppError(409, "changed", "that booking is booked again; nothing was sent")
        try:                                         # the deleted event back for a moment, deleted with an email
            client.update_event(d["calendar_id"], d["event_id"], {**mine["body"], "status": "confirmed"}, "none")
            client.delete_event(d["calendar_id"], d["event_id"], "all")
        except gcal.Gone:                            # gone for good: the same event once more, then cancelled
            eid = client.insert_event(d["calendar_id"], mine["body"], "none")
            client.delete_event(d["calendar_id"], eid, "all")
        emails = [{"email": c.get("email", ""), "name": _who(appt), "what": "cancellation"}]
    _update(act["id"], status="done")
    _log(bid, "told", "done", f"Told {_who(appt)}. {_email_words(emails)}", emails, parent=act["id"], rule=EDITS)


def _hand_move(bid: uuid.UUID, a: Dict[str, Any], s0: datetime, s1: datetime, link: Dict[str, Any]) -> None:
    from app.enduser import appointments_api as A
    to = {"start": _iso(s0), "end": _iso(s1)}
    head = (f"You moved {_who(a)}'s {a['type']} from {_when(a['start'], a['end'])} to {_when(s0, s1)} in Google "
            "Calendar")
    back = _expect(bid, {**a, **to}, link)
    try:
        done = _retrying(bid, lambda: A.move_internal(bid, uuid.UUID(a["id"]), to))
    except AppError as exc:
        back()                                       # Google keeps what the owner set; nothing rewrites it
        _log(bid, "hand_move", "proposed", f"{head}, but {exc.message}. Keep it there (it stays unstaffed until you "
             "change something), or put it back?", data={"appointment_id": a["id"], **to, "reason": exc.message,
                                                         "event_id": e_id(link)}, rule=EDITS)
        return
    changes = "; ".join(done.get("changes") or [])
    _log(bid, "hand_move", "done", f"{head}: done (it fits the rules)." + (f" Changes: {changes}." if changes else ""),
         data={"appointment_id": a["id"], **to}, rule=EDITS)
    _ask_tell(bid, {**a, **to}, "update", link)


def _hand_answer(bid: uuid.UUID, a: Dict[str, Any], choice: Optional[str]) -> None:
    """The owner's answer to a held edit: "keep" (the booking where they put it, staffed only if it can be) or
    "put_back" (the calendar back to what Cognex has)."""
    from app.enduser import appointments_api as A
    d = a["data"]
    if a["kind"] == "hand_shift":
        _put_back(bid, d["key"], quiet=True)
        _update(a["id"], status="done")
        _log(bid, "put_back", "done", "Put the shift back as the schedule has it (nobody is emailed).",
             parent=a["id"], rule=EDITS)
        return
    if choice not in ("keep", "put_back"):
        raise AppError(400, "choose", "choose \"keep\" (leave it where you put it) or \"put_back\"")
    appt = store.appointment(bid, uuid.UUID(d["appointment_id"]))
    if appt is None or appt["status"] != "booked":
        _update(a["id"], status="stale")
        raise AppError(409, "changed", "that booking was changed since; nothing was done")
    key = f"appt:{appt['id']}"
    if choice == "put_back":
        _put_back(bid, key, quiet=False)
        _update(a["id"], status="done")
        emails = [{"email": c["email"], "name": c.get("name") or c["email"], "what": "update: new time"}
                  for c in appt.get("customers") or []]
        _log(bid, "put_back", "done", f"Put {_who(appt)}'s {appt['type']} back to {_when(appt['start'], appt['end'])}. "
             f"{_email_words(emails)}", emails, parent=a["id"], rule=EDITS)
        return
    link = next((x for x in _links(bid).values() if x["key"] == key), None)
    to = {"start": d["start"], "end": d["end"], "optional": True}
    back = _expect(bid, {**appt, **to}, link) if link else (lambda: None)
    try:
        _retrying(bid, lambda: A.move_internal(bid, uuid.UUID(appt["id"]), to))
    except AppError:
        back()
        raise
    _update(a["id"], status="done")
    _log(bid, "keep", "done", f"Kept {_who(appt)}'s {appt['type']} at {_when(d['start'], d['end'])}, where you put it. "
         "It has nobody until you change something; then use 'Staff it'.", data={"appointment_id": appt["id"]},
         parent=a["id"], rule=EDITS)
    if link:
        _ask_tell(bid, {**appt, "start": d["start"], "end": d["end"]}, "update", link)


def _put_back(bid: uuid.UUID, key: str, quiet: bool) -> None:
    """Writes our event `key` again as Cognex has it (its link's hash cleared, so the publish rewrites it)."""
    from app.enduser import publish
    link = next((x for x in _links(bid).values() if x["key"] == key), None)
    if link is None:
        raise AppError(409, "changed", "that event isn't ours any more; nothing was done")
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_event_links SET content_hash = '', guest_hash = '' WHERE business_id = %s AND "
                     "key = %s", (bid, key))       # rewritten, and its guests told (a time back where it was)
    sched = store.latest_schedule(bid, link["day"], True)
    if sched is None:
        raise AppError(409, "changed", "no published schedule covers that day any more")
    _wait_idle(bid)
    started = publish.start_quiet(bid, [sched["id"]]) if quiet else publish.start(bid, sched["id"], "repair")
    if not started:
        raise AppError(409, "busy", "the calendars are being updated; try again in a moment")


# -- the owner's answers to proposals, and undo -------------------------------------------------------------------
def confirm(bid: uuid.UUID, aid: uuid.UUID, client: Optional[gcal.Client] = None,
            choices: Optional[Dict[str, Any]] = None, choice: Optional[str] = None) -> Dict[str, Any]:
    a = action(bid, aid)
    if a is None or a["status"] != "proposed":
        raise AppError(404, "not_found", "no such proposal waiting for you")
    if a["kind"] == "staff_out":
        with _lock(bid):
            _rework(bid, a, choices or {})
        return {"action": action(bid, aid), "followed_by": _tree(a["id"])}
    if a["kind"] in ("hand_move", "hand_shift"):
        with _lock(bid):
            _hand_answer(bid, a, choice)
        return {"action": action(bid, aid), "followed_by": _tree(a["id"])}
    if a["kind"] == "tell":
        with _lock(bid):
            _tell(bid, a, client or gcal.Client(bid))
        return {"action": action(bid, aid), "followed_by": _tree(a["id"])}
    business = store.business(bid)
    now = P.now_local(business["time_zone"])
    with _lock(bid):
        client = client or gcal.Client(bid)
        if a["kind"] == "declined":
            appt = store.appointment(bid, uuid.UUID(a["data"]["appointment_id"]))
            if appt is None or appt["status"] != "booked" or _dt(appt["start"]) <= now:
                _update(a["id"], status="stale")
                raise AppError(409, "changed", "that booking was changed since; nothing was done")
            _update(a["id"], status="done")
            _free_declined(bid, appt, a["data"]["email"], a["id"], client)
        else:
            slot = a["data"]["slot"]
            if _dt(slot["start"]) - now < TOO_LATE:
                _update(a["id"], status="stale")
                raise AppError(409, "changed", "that slot starts too soon to offer now; nothing was done")
            _update(a["id"], status="done")
            offer_slot(bid, slot, 1, a["data"].get("skip_email"), a["id"], client)
    return {"action": action(bid, aid), "followed_by": _tree(a["id"])}


def dismiss(bid: uuid.UUID, aid: uuid.UUID) -> Dict[str, Any]:
    a = action(bid, aid)
    if a is None or a["status"] != "proposed":
        raise AppError(404, "not_found", "no such proposal waiting for you")
    _update(a["id"], status="dismissed")
    return {"action": action(bid, aid)}


def _tree(aid: str) -> List[Dict[str, Any]]:
    out = []
    for c in _children(aid):
        out.append(c)
        out += _tree(c["id"])
    return out


def _plan_undo(bid: uuid.UUID, a: Dict[str, Any]) -> Dict[str, Any]:
    """What undoing action `a` does: {can, why, words, emails, steps}."""
    no = lambda why: {"can": False, "why": why, "words": f"Can't undo: {why}.", "emails": []}  # noqa: E731
    if a["kind"] not in UNDOABLE or a["status"] != "done":
        return no("only a step that was done can be undone, once")
    offers = [o for c in [a] + _tree(a["id"]) for o in _offers_of_action(c["id"])]
    taken = [o for o in offers if o["status"] == "taken"]
    if a["kind"] == "offer":                         # only its own offer counts here
        offers = _offers_of_action(a["id"])
        taken = [o for o in offers if o["status"] == "taken"]
    if taken:
        w = _one_waiting(taken[0]["taken_by"]) or {}
        return no(f"{w.get('name') or w.get('email', 'someone')} took {_when(taken[0]['start'])}; undo that "
                  f"booking first")
    open_ = [o for o in offers if o["status"] == "open"]
    if a["kind"] == "offer" and not open_:
        return no("that offer has already ended")
    if a["kind"] == "rework":
        if not _absence(bid, a["data"]["absence_id"]):
            return no("that absence was removed since")
        name = a["data"].get("name", "they")
        return {"can": True, "why": None, "emails": [], "open": [],
                "words": (f"{name} counts as working again then: the absence is removed, the slots left open come back "
                          f"and are staffed, and nobody is moved back (the fewest changes). The staff whose shifts "
                          f"change are told.")}
    invited = [p for o in open_ for p in _people(o["id"], "invited")]
    emails = [{"email": p["email"], "name": p["name"], "what": "cancellation"} for p in invited]
    words = ([f"Withdraws the offer{'s' if len(open_) > 1 else ''} still open"] if open_ else [])
    if a["kind"] == "free_slot":
        appt = store.appointment(bid, uuid.UUID(a["data"]["appointment_id"]))
        if appt is None or appt["status"] != "declined":
            return no("that booking was changed since")
        who = appt["customers"][0].get("name") or appt["customers"][0]["email"] if appt["customers"] else "the"
        words.append(f"brings back {who}'s {_when(appt['start'])} booking ({who} isn't emailed)")
    elif a["kind"] == "book":
        appt = store.appointment(bid, uuid.UUID(a["data"]["appointment_id"])) if a["data"].get("appointment_id") else None
        if appt is None or appt["status"] != "booked":
            return no("that booking was changed since")
        c = appt["customers"][0] if appt["customers"] else {"email": "", "name": "the customer"}
        who = c.get("name") or c["email"]
        if a["data"].get("moved_from"):
            words.append(f"moves {who} back to {_when(a['data']['moved_from']['start'])}")
            emails.append({"email": c["email"], "name": who, "what": "update: new time"})
        else:
            words.append(f"cancels {who}'s {_when(appt['start'])} booking")
            emails.append({"email": c["email"], "name": who, "what": "cancellation"})
        words.append(f"{who} goes back on the waiting list; the slot isn't offered again")
    words_s = "; ".join(words)
    return {"can": True, "why": None, "words": (words_s[0].upper() + words_s[1:] + ". " + _email_words(emails)),
            "emails": emails, "open": open_}


def undo_preview(bid: uuid.UUID, aid: uuid.UUID) -> Dict[str, Any]:
    a = action(bid, aid)
    if a is None:
        raise AppError(404, "not_found", "no such action")
    plan = _plan_undo(bid, a)
    return {k: v for k, v in plan.items() if k != "open"}


def undo(bid: uuid.UUID, aid: uuid.UUID, client: Optional[gcal.Client] = None) -> Dict[str, Any]:
    from app.enduser import appointments_api as A
    a = action(bid, aid)
    if a is None:
        raise AppError(404, "not_found", "no such action")
    with _lock(bid):
        client = client or gcal.Client(bid)
        plan = _plan_undo(bid, a)
        if not plan["can"]:
            raise AppError(409, "cant_undo", plan["words"])
        for o in plan["open"]:
            _withdraw(bid, o, client)
        if a["kind"] == "free_slot":
            appt = store.appointment(bid, uuid.UUID(a["data"]["appointment_id"]))
            _retrying(bid, lambda: A.book_internal(bid, {**appt, "status": "booked"}))
        elif a["kind"] == "rework":
            from app.enduser import chat_api as CA
            done = _retrying(bid, lambda: CA.remove_absence(bid, a["data"]["absence_id"]))
            plan = {**plan, "emails": done.get("emails", []),
                    "words": plan["words"].split(" The staff whose")[0] + " " + _email_words(done.get("emails", []))}
        elif a["kind"] == "book":
            appt_id = uuid.UUID(a["data"]["appointment_id"])
            if a["data"].get("moved_from"):
                _retrying(bid, lambda: A.move_internal(bid, appt_id, a["data"]["moved_from"]))
            else:
                _retrying(bid, lambda: A.cancel_internal(bid, appt_id))
            _set_waiting(a["data"]["waitlist_id"], "waiting")
            with db.pool().connection() as conn:             # the slot is free again (not offered again)
                conn.execute("UPDATE app_offers SET status = 'withdrawn' WHERE id = %s",
                             (uuid.UUID(a["data"]["offer_id"]),))
        _update(a["id"], status="undone")
        uid = _log(bid, "undo", "done", "Undone: " + plan["words"], plan["emails"], {"action_id": a["id"]},
                   undo_of=a["id"], rule=a["rule"])
    return {"undone": action(bid, aid), "undo": action(bid, uuid.UUID(uid))}


# -- reading the calendars and acting -----------------------------------------------------------------------------
def _handle(bid: uuid.UUID, e: Dict[str, Any], links: Dict[str, Dict[str, Any]], client: gcal.Client) -> None:
    eid = e.get("id", "")
    if eid in links:
        _hand_edit(bid, e, links[eid])               # the owner moved or deleted it in Google Calendar
    if e.get("status") == "cancelled":               # deleted: nothing to answer
        return
    with db.pool().connection() as conn:
        row = conn.execute("SELECT p.offer_id FROM app_offer_people p JOIN app_offers o ON o.id = p.offer_id WHERE "
                           "o.business_id = %s AND p.event_id = %s", (bid, eid)).fetchone()
    changed = watch.new_answers(bid, e)
    if row:
        for email, answer in changed:
            p = next((x for x in _people(row[0]) if x["email"] == email), None)
            if p:
                _on_offer_answer(bid, str(row[0]), p, answer, client)
    elif (links.get(eid) or {}).get("key", "").startswith("appt:"):
        for email, answer in changed:
            if answer == "declined":
                _on_appt_decline(bid, uuid.UUID(links[eid]["key"].split(":", 1)[1]), email, client)
    elif (links.get(eid) or {}).get("key", "").startswith("staff:"):
        for email, answer in changed:
            _on_shift_answer(bid, links[eid]["key"].split(":")[1], e, email, answer)
    watch.save_answers(bid, e)                       # handled: only now do these answers count as seen


def react(bid: uuid.UUID, client: Optional[gcal.Client] = None) -> Dict[str, Any]:
    """Watches kept up, what changed read and acted on, offers past their limit moved on (one at a time)."""
    with _lock(bid):
        client = client or gcal.Client(bid)
        kept = watch.ensure(bid, client)
        items, _, tokens = watch.pull(bid, client)
        tokens = {**kept["tokens"], **tokens}
        _wait_idle(bid, 30)                          # what we write ourselves is settled before reading edits
        links = _links(bid)
        failed = set()
        for cid, _, e in kept["new_events"] + items:
            try:
                _handle(bid, e, links, client)
            except _Later:
                failed.add(cid)                      # being written now: read again next time
            except Exception:  # noqa: BLE001 - one event never stops the others
                log.exception("automation on event %s failed", e.get("id"))
                failed.add(cid)
        # a calendar's sync token moves on only once all its changes are handled: after a failure (or a restart
        # before this line) they are read again next time
        watch.save_tokens(bid, {cid: t for cid, t in tokens.items() if cid not in failed})
        expired = expire(bid, client)
    return {"events": len(items) + len(kept["new_events"]), "new_channels": len(kept["channels"]),
            "watch_errors": kept["errors"], "expired": expired}


def kick(bid: uuid.UUID) -> None:
    """Something changed in a calendar of this business (a push notification): react in the background (what
    needs the owner then posted into their thread at once)."""
    def go():
        try:
            react(bid)
        finally:
            _post_items([bid])
    _soon(go)


def _post_items(bids) -> None:
    """Needs-you items posted into the thread of each business whose owner uses it (thread.sync)."""
    from app.enduser import thread
    using = set(store.thread_businesses())
    for bid in bids:
        if bid in using:
            thread.sync_quietly(bid, True)


def tick() -> Dict[str, Any]:
    """Every business with a rule on (or offers open): watches kept up, changes read (in case a notification was
    missed), offers past their limit moved on. One server at a time."""
    out: Dict[str, Any] = {}
    with db.pool().connection() as conn:
        if not conn.execute("SELECT pg_try_advisory_lock(727302)").fetchone()[0]:
            return {"skipped": "another server is running the automations"}
        try:
            for bid in businesses():
                try:
                    out[str(bid)] = react(bid)
                except Exception:  # noqa: BLE001 - one business never stops the others
                    log.exception("automations failed for %s", bid)
                    out[str(bid)] = "error"
            _post_items(store.thread_businesses())
            from app.enduser import sms
            try:
                sms.recover()                    # texts whose reading never finished (a restart)
            except Exception:  # noqa: BLE001
                log.exception("texts: recovering failed")
        finally:
            conn.execute("SELECT pg_advisory_unlock(727302)")
    return out


class Loop(threading.Thread):
    def __init__(self) -> None:
        super().__init__(daemon=True, name="automations")
        self.stop = threading.Event()

    def run(self) -> None:
        while not self.stop.wait(TICK_SECONDS):
            try:
                tick()
            except Exception:  # noqa: BLE001 - the database may be down; next tick tries again
                log.exception("automations tick failed")
