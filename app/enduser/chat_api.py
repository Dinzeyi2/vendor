"""Appointments, absences and changes to the business in plain English (APP_PLAN.md section 7, step C): what the
thread (thread.py, POST /app/v1/thread, the only chat) does with a request.

chat.py reads the text into a request; this module works out exactly what would change, without changing
anything, and the owner confirms:
  add     B's placing (the earliest time that fits + 2 alternatives, nobody else's work changes)
  move    B's placing with the appointment taken out; confirmed, the same appointment gets its new time (one
          update email to the customer)
  cancel  repair without the appointment
  absence anyone or anything the business has is unavailable for a time (absences.py): a staff member (repair
          with them away) or a resource such as a room, chair, car or machine (its slots then taken out: the
          staff on them freed, its fixed hours left open). An appointment nobody qualified can take, or on the
          unavailable resource, is listed with new times from B; the owner picks one for each (or cancels it),
          and the customer gets one update.
Every proposal says who will be emailed (invite, update, cancellation, shift update), computed from the very
schedule the confirm saves. Cancel and absence proposals hold the repaired schedule; the confirm saves exactly
that, or refuses (409 changed) if the published schedule changed meanwhile. Add and move are checked again
against the schedule as it is at confirm time.
"""
import contextvars
import logging
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from fastapi import Depends

from app.enduser import absences as AB
from app.enduser import appointments_api as A
from app.enduser import chat as C
from app.enduser import place as P
from app.enduser import publish, schedule as S, store
from app.enduser.api import AppError, _db, _id, ai_call, router, signed_in
from app.errors import OperationError
from app.scheduling import rules as R

log = logging.getLogger(__name__)
UPCOMING_DAYS = 120
MAX_MOVED = 30           # an absence's slots checked one by one at most


# -- the context the model sees ------------------------------------------------------------------------------
def _d(x: Any) -> date:
    return x if isinstance(x, date) and not isinstance(x, datetime) else date.fromisoformat(str(x)[:10])


def context(bid: uuid.UUID, setup) -> Dict[str, Any]:
    business, staff, rooms, hours = setup
    today = P.now_local(business["time_zone"]).date()
    types = []
    for t in sorted({h["type"] for h in hours}):
        b = [h for h in hours if h["type"] == t and h.get("kind") == "bookable"]
        f = [h for h in hours if h["type"] == t and h.get("kind", "fixed") == "fixed"]
        types.append({"type": t, "bookable": bool(b),
                      **({"length_minutes": b[0]["length_minutes"],
                          "hours": "; ".join(f"{R._days(h['days'])} {h['from']}-{h['to']}" for h in b)} if b else {}),
                      **({"fixed": "; ".join(f"{R._days(h['days'])} " + ", ".join(f"{x['start']}-{x['end']}"
                                                                                   for x in h["times"]) for h in f)}
                         if f else {})})
    people = {}
    for a in sorted(_db(store.appointments, bid, None, None, False), key=lambda a: a["start"]):
        for c in a.get("customers", []):
            k = c["email"].lower()
            people.setdefault(k, {"email": c["email"]})
            if c.get("name"):
                people[k]["name"] = c["name"]
    customers = [{"id": f"c{i + 1}", **c} for i, c in
                 enumerate(sorted(people.values(), key=lambda c: ((c.get("name") or c["email"]).lower(), c["email"])))]
    cid = {c["email"].lower(): c["id"] for c in customers}
    names = {s["ref"]: s["name"] for s in staff}
    rooms_by = {r["id"]: r for r in rooms}
    cache: Dict[date, Any] = {}
    appts = []
    for a in sorted(_db(store.appointments, bid, today, today + timedelta(days=UPCOMING_DAYS)), key=lambda a: a["start"]):
        if not a.get("customers") or datetime.fromisoformat(a["start"]) < P.now_local(business["time_zone"]):
            continue
        day = _d(a["start"])
        if day not in cache:
            cache[day] = _db(store.latest_schedule, bid, day, True)
        rows = (cache[day] or {}).get("result", {}).get("schedule", [])
        appts.append({"id": f"a{len(appts) + 1}", "ref": a["id"], "customer": cid[a["customers"][0]["email"].lower()],
                      "type": a["type"], "start": a["start"], "end": a["end"],
                      "staff": [names.get(r["person"], r["person"]) for r in rows if r["slot"] == S.slot_id(a["id"])],
                      "room": (rooms_by.get(a.get("room_id")) or {}).get("name")})
    return {"today": today.isoformat(), "time_zone": business["time_zone"], "types": types,
            "hours": hours_refs(hours, rooms),
            "staff": [{"id": s["ref"], "name": s["name"], "skills": s["skills"],
                       **({"email": s["email"]} if s.get("email") else {})} for s in staff if s["active"]],
            "resources": [{"id": r["ref"], "name": r["name"], **({"type": r["type"]} if r.get("type") else {}),
                           **({"location": r["location"]} if r.get("location") else {})} for r in rooms],
            "customers": customers, "appointments": appts}


# -- shared helpers ------------------------------------------------------------------------------------------
def hours_refs(hours: List[Dict[str, Any]], rooms) -> List[Dict[str, Any]]:
    """The hours with rooms named by ref (as the chat and its proposals see them)."""
    ref = {r["id"]: r["ref"] for r in rooms}
    return [{**h, "room_ids": [ref.get(i, i) for i in h["room_ids"]]} if h.get("kind") == "bookable" else
            {**h, "room_id": ref.get(h.get("room_id"), h.get("room_id"))} for h in hours]


def hours_ids(hours: List[Dict[str, Any]], rooms) -> List[Dict[str, Any]]:
    """hours_refs reversed: what PUT /hours stores."""
    rid = {r["ref"]: r["id"] for r in rooms}
    return [{**h, "room_ids": [rid.get(i, i) for i in h["room_ids"]]} if h.get("kind") == "bookable" else
            {**h, "room_id": rid.get(h.get("room_id"), h.get("room_id"))} for h in hours]


def _customer(ctx: Dict[str, Any], ref: Dict[str, Any]) -> Dict[str, Any]:
    if ref.get("new"):
        return {"email": ref["email"], **({"name": ref["name"]} if ref.get("name") else {})}
    c = next(c for c in ctx["customers"] if c["id"] == ref["id"])
    return {"email": c["email"], **({"name": c["name"]} if c.get("name") else {})}


def _cname(c: Dict[str, Any]) -> str:
    return c.get("name") or c["email"]


def _window(req: Dict[str, Any]) -> Tuple[datetime, datetime, Optional[Dict[str, str]]]:
    d0, d1 = date.fromisoformat(req["from_day"]), date.fromisoformat(req["to_day"])
    part = req.get("part") or {"name": "any", "from": "00:00", "to": "24:00"}
    w0, w1 = datetime.combine(d0, datetime.min.time()), datetime.combine(d1 + timedelta(days=1), datetime.min.time())
    return w0, w1, (None if part["name"] == "any" else part)


def _span(req: Dict[str, Any]) -> str:
    d0, d1 = date.fromisoformat(req["from_day"]), date.fromisoformat(req["to_day"])
    days = P._day(d0) if d0 == d1 else f"{P._day(d0)} to {P._day(d1)}"
    part = req.get("part") or {}
    if part.get("name") in ("morning", "afternoon", "evening"):
        return f"{days} ({part['name']})"
    if part.get("name") not in (None, "any"):
        return f"{days} ({part['from']}-{part['to']})"
    return days


def _when(a: Dict[str, Any]) -> str:
    return P._fmt(datetime.fromisoformat(a["start"]))


def _touched(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> Set[str]:
    """People whose work changes (so their shift events change, and a repair emails them)."""
    def by(rows):
        out: Dict[str, Set[tuple]] = {}
        for r in rows:
            out.setdefault(r["person"], set()).add((r["slot"], r["start"], r["end"], r.get("resource")))
        return out
    a, b = by(old), by(new)
    return {p for p in set(a) | set(b) if a.get(p) != b.get(p)}


def _emails(staff: List[Dict[str, Any]], touched: Set[str], customers: List[Tuple[Dict[str, Any], str]]
            ) -> List[Dict[str, str]]:
    out = [{"name": _cname(c), "email": c["email"], "what": what} for c, what in customers]
    for s in sorted(staff, key=lambda s: s["name"]):
        if s["ref"] in touched and s.get("email"):
            out.append({"name": s["name"], "email": s["email"], "what": "shift update"})
    return out


def email_words(emails: List[Dict[str, str]]) -> str:
    if not emails:
        return "Nobody is emailed."
    return "Emails: " + "; ".join(f"{e['name']} <{e['email']}> ({e['what']})" for e in emails) + "."


def _diff_words(old: List[Dict[str, Any]], new: List[Dict[str, Any]], names: Dict[str, str], skip: Set[str],
                rooms=(), named: bool = False) -> List[str]:
    """Each changed slot in words. `named`: a booking by its slot id (schedule.say makes it "Amy Test's lesson")."""
    place = {r["ref"]: r["name"] for r in rooms}
    kind = lambda r: r["slot"] if named and S.APPT_ID.fullmatch(r["slot"]) else r.get("type") or "slot"  # noqa: E731
    def by(rows):
        out: Dict[str, Tuple[Dict[str, Any], Set[str]]] = {}
        for r in rows:
            out.setdefault(r["slot"], (r, set()))[1].add(r["person"])
        return out
    a, b = by(old), by(new)
    who = lambda ps: ", ".join(sorted(names.get(p, p) for p in ps))   # noqa: E731
    words = []
    for slot in sorted(set(a) | set(b), key=lambda s: (a.get(s) or b.get(s))[0]["start"]):
        if slot in skip:
            continue
        o, n = a.get(slot, (None, set()))[1], b.get(slot, (None, set()))[1]
        if slot in a and slot in b and a[slot][0]["start"] != b[slot][0]["start"]:     # the same appointment, moved
            r0, r1 = a[slot][0], b[slot][0]
            words.append(f"{kind(r1)} moved from {P._fmt(datetime.fromisoformat(r0['start']))} to "
                         f"{P._fmt(datetime.fromisoformat(r1['start']))}" +
                         (f" ({place.get(r1['resource'], r1['resource'])})" if r1.get("resource") else "") +
                         f": {who(n)}")
            continue
        if o == n:
            continue
        row = (b.get(slot) or a.get(slot))[0]
        what = f"{P._fmt(datetime.fromisoformat(row['start']))} {kind(row)}" + \
               (f" ({place.get(row['resource'], row['resource'])})" if row.get("resource") else "")
        if not n:
            words.append(f"{what}: nobody now (was {who(o)})")
        elif not o:
            words.append(f"{what}: now {who(n)}")
        else:
            words.append(f"{what}: {who(n - o) or who(n)} instead of {who(o - n) or who(o)}")
    return words


# The rules a request changes along with itself ("Tom is sick tomorrow. Rules to respect: ..."): its proposal is
# worked out with them and its confirm saves them as a new rules version, the schedule with that version
# (`_with_rules`; {"op": the rules op, "saved": its rule set once saved}).
_NEW_RULES: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar("new_rules", default=None)
WITH_RULES = ("absence", "cancel")   # the requests worked out with the rules said with them (setup: its own preview)


def _unchanged(bid: uuid.UUID, old: List[Dict[str, Any]], new: List[Dict[str, Any]], names: Dict[str, str],
               w0: datetime, w1: datetime, rooms=(), most: int = 12) -> str:
    """What stays as it was on the days a change touches: the bookings there with the same time, place and people
    (" Unchanged: Amy Test's lesson 08:00 with Mia; ...")."""
    place = {r["ref"]: r["name"] for r in rooms}
    def by(rows):
        out: Dict[str, Tuple[Dict[str, Any], Set[str]]] = {}
        for r in rows:
            out.setdefault(r["slot"], (r, set()))[1].add(r["person"])
        return out
    a, b = by(old), by(new)
    d0 = datetime.combine(w0.date(), datetime.min.time())
    d1 = datetime.combine((w1 - timedelta(microseconds=1)).date() + timedelta(days=1), datetime.min.time())
    same = []
    for slot, (r, ps) in sorted(a.items(), key=lambda kv: (kv[1][0]["start"], kv[0])):
        start = datetime.fromisoformat(r["start"])
        if not S.APPT_ID.fullmatch(slot) or not d0 <= start < d1 or slot not in b:
            continue
        r1, ps1 = b[slot]
        if (r1["start"], r1.get("resource"), ps1) == (r["start"], r.get("resource"), ps):
            same.append(f"{slot} {start:%H:%M}" + (f" ({place.get(r['resource'], r['resource'])})" if r.get("resource")
                                                    else "") + " with " + ", ".join(sorted(names.get(p, p) for p in ps)))
    if not same:
        return ""
    more = len(same) - most
    words = S.say(bid, same[:most])
    return " Unchanged: " + "; ".join(words) + (f"; and {more} more" if more > 0 else "") + "."


def _rules(bid: uuid.UUID, sched: Dict[str, Any], request: Dict[str, Any], hours, rooms,
           extra: Tuple[Dict[str, Any], ...] = (), skip: Set[str] = frozenset()) -> List[Dict[str, Any]]:
    """The rules a change to `sched` keeps: its rule set (or the new rules said with the request), the absences of
    its days (but `skip`), and `extra`."""
    new = _NEW_RULES.get()
    rs = _db(store.rule_set_by_id, bid, sched["rule_set_id"]) if sched.get("rule_set_id") and new is None else None
    own = [r for r in (new["op"]["rules"] if new is not None else rs["rules"] if rs else
                       sched["request"].get("rules", []))
           if not str(r.get("id", "")).startswith(S.ABSENCE)]
    rules = S.with_absences(own, [r for r in AB.for_schedule(bid, sched) if r["id"] not in skip]) + \
        [r for r in extra if r["id"] not in skip]
    known = S.known_names(hours, rooms, _db(store.appointments, bid, None, None, False))
    send, _ = S.split_rules(rules, request, known)
    return send


def _repair(request: Dict[str, Any], rows: List[Dict[str, Any]], changes: List[Dict[str, Any]],
            rules: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Repairs with the rules that apply to the schedule as it will be after `changes`: a rule about a type,
    location or customer with no slot left then (e.g. the only cleaning taken out for a moment while someone's
    work is put back one slot at a time) constrains nothing, so it is left out, as a build leaves it out."""
    gone = {c["remove_slot"] for c in changes if "remove_slot" in c}
    added = [c["add_slot"] for c in changes if "add_slot" in c]
    before = list(request.get("slots", []))
    after = {**request, "slots": [x for x in before if x["id"] not in gone] + added}
    loc_of = {r["id"]: r.get("location") for r in request.get("resources", [])}
    every = before + added + list(request.get("slot_templates", []))
    known = {"types": {x.get("type") for x in every},
             "locations": {x.get("location") or loc_of.get(x.get("resource")) for x in every} | set(loc_of.values())}
    rules, _ = S.split_rules(rules, after, known)
    return A._repair({"request": request, "result": {"schedule": rows}}, changes, rules)


def _last_person(bid: uuid.UUID, kind: str, email: str, before: datetime, staff) -> Optional[str]:
    """Who saw this customer last ("same as last time"): their latest earlier appointment of this type, else of
    any type."""
    active = {s["ref"] for s in staff if s["active"]}
    past = [a for a in _db(store.appointments, bid, None, None) if a.get("customers")
            and any(c["email"].lower() == email.lower() for c in a["customers"])
            and datetime.fromisoformat(a["start"]) < before]
    for same_type in (True, False):
        for a in sorted(past, key=lambda a: a["start"], reverse=True):
            if same_type and a["type"] != kind:
                continue
            sched = _db(store.latest_schedule, bid, _d(a["start"]), True)
            for r in (sched or {}).get("result", {}).get("schedule", []):
                if r["slot"] == S.slot_id(a["id"]) and r["person"] in active:
                    return r["person"]
    return None


def _seen_change(old: Dict[str, Any], o: Dict[str, Any], rooms) -> bool:
    """Whether a new time/room changes what the customer's own event shows (its time, or its place: the room's
    location): only then is the customer emailed an update. Another chair at the same time and place isn't."""
    loc = {str(r["id"]): r.get("location") for r in rooms}
    return (old["start"], old["end"]) != (o["start"], o["end"]) or         loc.get(str(old.get("room_id"))) != loc.get(str(o.get("room_id")))


def _options(out: Dict[str, Any], staff, customer_what: List[Tuple[Dict[str, Any], str]],
             also: Set[str] = frozenset(), old: Optional[Dict[str, Any]] = None, rooms=()) -> List[Dict[str, Any]]:
    """B's options with who each one emails (the customers, and the staff whose shifts change). `old`: the
    appointment being given a new time (its customers are emailed only when what they see changes)."""
    opts = []
    for o in out["options"]:
        told = customer_what if old is None or _seen_change(old, o, rooms) else []
        opts.append({**o, "emails": _emails(staff, set(o["staff_refs"]) | set(also), told)})
    return opts


# -- setup in chat: what a request adds to the business (a new staff member), applied on confirm -----------------
def _published(bid: uuid.UUID, req: Dict[str, Any]):
    """The published schedule of a day, as it will be once this request's new staff members have joined it."""
    extra = {"people": req.get("_people") or [], "resources": req.get("_resources") or []}
    cache: Dict[Any, Any] = {}

    def published(day):
        if day not in cache:
            s = _db(store.latest_schedule, bid, day, True)
            for key, more in extra.items():
                if s is not None and more:
                    have = {p["id"] for p in s["request"].get(key, [])}
                    s = {**s, "request": {**s["request"], key: list(s["request"].get(key, [])) +
                                          [p for p in more if p["id"] not in have]}}
            cache[day] = s
        return cache[day]
    return published


def _pending(bid: uuid.UUID, setup, req: Dict[str, Any]):
    """This request's setup changes with the refs they will get, the setup as it will be, and the request (its new
    staff member named by ref, the people for the published weeks)."""
    ops, taken, taken_rooms = [], [], []
    for op in req.get("setup") or []:
        if op["op"] == "add_staff":
            ref = _db(store.next_ref, "staff", bid, op["name"], taken)
            taken.append(ref)
            ops.append({**op, "ref": ref})
        elif op["op"] == "add_resource" and op.get("with_request"):   # added so the request can name it
            ref = _db(store.next_ref, "rooms", bid, op["name"], taken_rooms)
            taken_rooms.append(ref)
            ops.append({**op, "ref": ref})
        elif op["op"] == "service_roles":
            ops.append(_service_roles(bid, setup, op))
        elif op["op"] in REMOVALS:                 # what goes with it: its hours and the rules about it
            ops += [op] + _removal_ops(bid, setup, op)
        else:
            ops.append(op)
    if not ops:
        return [], setup, req
    business, staff, rooms, hours = setup
    edits = {o["staff"]: o for o in ops if o["op"] == "edit_staff"}
    staff = [{**s, **{k: v for k, v in edits[s["ref"]].items() if k in ("name", "email", "skills")}}
             if s["ref"] in edits else s for s in staff]
    added = [o for o in ops if o["op"] == "add_resource" and o.get("ref")]
    rooms = list(rooms) + [{"id": f"new:{o['ref']}", "ref": o["ref"], "name": o["name"], "type": o.get("type"),
                            "location": o.get("location")} for o in added]
    if added and req.get("new_resource") is not None:
        req = {**req, "resource": added[req["new_resource"]]["ref"]}
    by_name = {f"@new:{o['name']}": o["ref"] for o in added}
    ops = [{**o, "hours": [{**h, "room_ids": [by_name.get(i, i) for i in h["room_ids"]]} if h.get("kind") == "bookable"
                           else h for h in o["hours"]]} if o["op"] == "hours" else o for o in ops]
    for o in ops:
        if o["op"] == "hours":
            hours = hours_ids(o["hours"], rooms)
    if added:                                    # the published weeks as they will be: with the new resources
        req = {**req, "_resources": S.resources([{**r, "type": r.get("type"), "location": r.get("location")}
                                                 for r in rooms if str(r["id"]).startswith("new:")])}
    ops = [o for o in ops if o["op"] in MORE] + [o for o in ops if o["op"] == "add_staff"] + list(edits.values()) + \
        [o for o in ops if o["op"] in ("hours", "rules")]
    if not any(o["op"] == "add_staff" for o in ops):
        return ops, (business, staff, rooms, hours), req
    new = [{"id": f"new:{o['ref']}", "ref": o["ref"], "name": o["name"], "email": o.get("email"),
            "skills": o["skills"], "active": True} for o in ops if o["op"] == "add_staff"]
    req = {**req, "_people": S.people(new)}
    if req.get("new_staff") is not None:
        req["staff"] = [o for o in ops if o["op"] == "add_staff"][req["new_staff"]]["ref"]
    return ops, (business, list(staff) + new, rooms, hours), req


def _rules_now(bid: uuid.UUID) -> List[Dict[str, Any]]:
    rs = _db(store.rule_set, bid)
    return rs["rules"] if rs else []


def _a(word: str) -> str:
    return ("an " if word[:1].lower() in "aeiou" else "a ") + word


def _who_rule(r: Dict[str, Any], t: str) -> bool:
    """Is this rule one that says who does a service ("every cleaning needs 1 hygienist", nothing more)?"""
    return r.get("rule") == "requires" and r.get("slot_type") == t and bool(r.get("skill")) and \
        set(r) <= {"id", "rule", "slot_type", "count", "skill"}


def _service_roles(bid: uuid.UUID, setup, o: Dict[str, Any]) -> Dict[str, Any]:
    """"cleanings are now done by dentists": the service's own "needs a <role>" rules replaced by one per role
    said (the count kept when there was one such rule; "anyone": none), as a rules op."""
    from app.scheduling import translate as T
    t, roles = o["type"], o["roles"]
    have = _rules_now(bid)
    old = [r for r in have if _who_rule(r, t)]
    count = old[0]["count"] if len(old) == 1 else 1
    if sorted((r["skill"], r["count"]) for r in old) == sorted((x, count) for x in roles):
        return {"op": "rules", "same": f"Nothing to change: {t} is already done by " +
                (" and ".join(f"a {x}" for x in roles) if roles else "anyone on your staff") + ".",
                "rules_was": have, "rules": have, "words": [], "text": ""}
    new = [r for r in have if r not in old]
    new += [{"id": i, "rule": "requires", "slot_type": t, "count": count, "skill": x}
            for i, x in zip(T._ids(have, len(roles)), roles)]
    known = {x for p in setup[1] for x in p.get("skills") or []}
    nobody = [x for x in roles if x not in known]
    if nobody:                     # the service's bookings and hours would have nobody who may do them
        return {"op": "rules", "same": f"Nobody on your staff is {_a(nobody[0])} yet: add one first (e.g. \"add "
                f"Jo as {_a(nobody[0])}\"), then ask again.", "rules_was": have, "rules": have, "words": [], "text": ""}
    words: List[str] = []
    return {"op": "rules", "rules_was": have, "rules": new, "words": words,
            "text": f"{t}: done by " + (" and ".join(roles) if roles else "anyone")}


_PLAIN = [
    (re.compile(r"\s*\((?:rules?\s+)?r\d+(?:\s*(?:,|and)\s*r\d+)*\)"), ""),           # "(r4, r7)"
    (re.compile(r"\b[Rr]ules?\s+r\d+(?:\s*(?:,|and)\s*r\d+)*"), "Your rules"),        # "Rules r1, r2 set ..."
    (re.compile(r"\b(?:[Rr]ule\s+)?r\d+\b"), "a rule"),
    (re.compile(r"\s*\(weight \d+\)"), ""),
    (re.compile(r"\b[Ss]lot[ _]types?\b"), "type"),
    (re.compile(r"\b(?:rule\s+)?blocks?\b"), "rule"),
    (re.compile(r"\bskills\b"), "roles"),
    (re.compile(r"\bskill\b"), "role"),
    (re.compile(r"\b(\w+)_(\w+)\b"), r"\1 \2"),
]


def plain(text: str) -> str:
    """Words the owner sees, without Cognex's own terms: no rule ids ("r4"), weights, slot types or blocks."""
    for rx, to in _PLAIN:
        text = rx.sub(to, text)
    return re.sub(r"\s{2,}", " ", text).strip()


def _why(text: str) -> str:
    """A reason as one short plain phrase, whole (never cut) and without quotes: its first clause ("There is no
    'advanced lesson' type, and ..." -> "there is no advanced lesson type")."""
    w = re.split(r"[.;:]\s|,\s+(?:and|but|so)\s|\s+-\s|\s+\(", plain(text).rstrip(". "))[0].strip()
    if len(w) > 80:
        w = w.split(", ")[0]
    w = re.sub(r"[\"\u201c\u201d]|(?<!\w)['\u2018]|['\u2019](?!\w)", "", w).strip()
    return w[:1].lower() + w[1:] if w[:2] != w[:2].upper() else w


_NO_SUCH = re.compile(r"^(?:there (is|are) )?no (?:separate |such )?(?:an? )?(.+?)(?: types?| kinds?)?"
                      r"(?: here| in (?:your|this) business)?$", re.I)


def _or(items: List[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


def cant_line(cant: List[Dict[str, Any]]) -> str:
    """Rules that can't apply, as one short line: "Can't apply 2 rules: there are no advanced lessons or cars
    here." (the reasons merged, no quotes, never cut)."""
    if not cant:
        return ""
    things: List[str] = []
    other: List[str] = []
    for c in cant:
        why = _why(c.get("why") or "")
        m = _NO_SUCH.match(why)
        if m:
            thing = _plural_words(m.group(2)) if (m.group(1) or "").lower() == "is" else m.group(2)
            if thing not in things:
                things.append(thing)
        elif why and why not in other:
            other.append(why)
    reasons = ([f"there are no {_or(things)} here"] if things else []) + other
    n = len(cant)
    return f"Can't apply {'a rule' if n == 1 else f'{n} rules'}" + (": " + "; ".join(reasons) if reasons else "") + "."


ALREADY = "Your other rules are already in place."


def rule_words(bid: uuid.UUID, was: List[Dict[str, Any]], now: List[Dict[str, Any]], setup) -> List[str]:
    """The rules a change adds and removes, in the words the rules screen uses (a new rule about something with
    nothing booked yet says so)."""
    business, staff, rooms, hours = setup
    names = {s["ref"]: s["name"] for s in staff}
    say = lambda r: plain(R.words(r, lambda x: names.get(x, x), S.group_word(business, hours)))  # noqa: E731
    gone = [r for r in was if r not in now]
    new = [r for r in now if r not in was]
    out = [f"Remove the rule \"{say(r)}\"." for r in gone] + [f"Add the rule \"{say(r)}\"." for r in new]
    if new:
        today = P.now_local(business["time_zone"]).date()
        every = _db(store.appointments, bid, None, None, False)
        upcoming = _db(store.appointments, bid, today - timedelta(days=1), None)
        _, off = S.split_rules(new, S.status_request(hours, rooms, upcoming), S.known_names(hours, rooms, every))
        out += [f"\"{say(r)}\" is not active yet: {why}." for r, why in off]
    return out


def _rule_request(bid: uuid.UUID, setup, interp: Dict[str, Any], text: str, answers: List[Dict[str, str]]
                  ) -> Dict[str, Any]:
    """A standing rule in plain English ("Hana never works Fridays", "Dr. Lee now works Fridays too", "drop the
    Saturday limit"): the rules translator writes the new rules against the current ones (its questions are
    asked here), and the request becomes a rules op, previewed on the published weeks like any setup change."""
    from app.scheduling import translate as T
    business, staff, rooms, hours = setup
    have = _rules_now(bid)
    said = [{k: a[k] for k in ("question", "answer", "about") if a.get(k)} for a in answers][-T.MAX_ANSWERS:]
    try:
        ctx = S.translate_context(business, staff, rooms, hours)
        res = T.translate({"text": text, "context": ctx, **({"rules": have} if have else {}),
                           **({"answers": said} if said else {})})
    except OperationError as exc:
        return {**interp, "status": "cant", "message": f"That rule can't be added: {exc}."}
    except T.TranslatorUnavailable as exc:
        raise AppError(503, "translator_unavailable", str(exc)) from None
    if res["status"] == "needs_answers":
        return {**interp, "status": "needs_answers", "questions": [_named(q, staff, rooms) for q in res["questions"]]}
    cant = [{"quote": u["quote"], "why": _why(u["why"])} for u in res["unsupported"] if u["quote"]]
    already = len(res.get("already") or [])
    if res["status"] != "ready":
        return {**interp, "status": "cant", "cant": cant, "already": already, "not_rules": res["not_rules"],
                "message": (cant_line(cant) + (" " + ALREADY if already else "")) if cant else
                "Nothing to change: " + ("your rules already say that." if not res["not_rules"] else
                                         "this doesn't read as a rule for every week (" +
                                         "; ".join(res["not_rules"]) + ").")}
    words = [cant_line(cant)] if cant else []
    words += [ALREADY] if already else []
    words += [w if w.endswith(".") else w + "." for w in (plain(x) for x in res["warnings"])]
    return {**interp, "request": {"kind": "setup", "setup": [
        {"op": "rules", "rules_was": have, "rules": res["rules"], "words": words, "text": text, "cant": cant,
         "already": already}]}}


def _named(q: Dict[str, Any], staff, rooms) -> Dict[str, Any]:
    """A rules-translator question as the owner sees it: its options by name, not by ref; "Who is Zara?" about
    someone nobody on the staff is offers to add them (chat._rule then asks their role and email)."""
    m = re.match(r"^Who is (.+?)\?", q.get("question") or "")
    name = C._clean_name(m.group(1)) if m else ""
    if name and not any(C._tokens(x["name"]) == C._tokens(name) for x in list(staff) + list(rooms)):
        return {**q, **C.who_new(name, staff)}
    names = {x["ref"]: x["name"] for x in list(staff) + list(rooms)}
    return {**q, "question": plain(q.get("question") or ""), "options": [names.get(o, o) for o in q.get("options") or []]}


def setup_words(ops: List[Dict[str, Any]], staff) -> List[str]:
    known = {s for p in staff for s in p.get("skills") or []}
    out = []
    for o in ops:
        if o["op"] == "edit_staff":
            out += _edit_words(o, known)
            continue
        if o["op"] in MORE:
            out.append(more_words(o))
            continue
        if o["op"] in ("hours", "rules"):
            out += o["words"]
            continue
        new_roles = [s for s in o["skills"] if s not in known]
        role = ", ".join(o["skills"]) + (f" (new role{'s' if len(new_roles) > 1 else ''}: no rule mentions "
                                         f"{'them' if len(new_roles) > 1 else 'it'} yet)" if new_roles else "")
        mail = (f"email {o['email']}: their shifts go to their calendar" if o.get("email") else
                "no email: they get no calendar invites")
        out.append(f"Add {o['name']} to your staff: {role}; {mail}.")
    return out


def _edit_words(o: Dict[str, Any], known) -> List[str]:
    who, was, out = o["was"]["name"], o["was"], []
    if "name" in o:
        out.append(f"Rename {who} to {o['name']}: their calendar and shift titles follow.")
    if "email" in o:
        out.append(f"Remove {who}'s email: they get no calendar invites from now." if o["email"] is None else
                   f"Change {who}'s email to {o['email']}: their shifts go to that calendar from now; "
                   f"{was['email']} stops getting them." if was.get("email") else
                   f"Give {who} the email {o['email']}: their shifts go to that calendar from now.")
    if "skills" in o:
        new_roles = [s for s in o["skills"] if s not in known]
        out.append(f"{who}'s role: {', '.join(was['skills']) or 'none'} -> {', '.join(o['skills']) or 'none'}" +
                   (f" ({', '.join(new_roles)}: a new role, no rule mentions it yet)" if new_roles else "") + ".")
    return out


def _weeks(bid: uuid.UUID, today) -> List[Dict[str, Any]]:
    """The schedule published for each week still running (the newest of each)."""
    seen, out = set(), []
    for sid in _db(store.published_schedules, bid, today):
        s = _db(store.schedule, bid, sid)
        cur = _db(store.latest_schedule, bid, _d(s["from"]), True)
        if cur is not None and cur["id"] not in seen:
            seen.add(cur["id"])
            out.append(cur)
    return out


def _role_change(bid: uuid.UUID, setup, ref: str, skills: List[str]):
    """Someone's new role in every week still running: the work that no longer fits moves (repair's person_changed,
    the fewest changes), work already started stays. -> (weeks to save, None) or (None, why not in words)."""
    from app.scheduling.problem import with_templates
    business, staff, rooms, hours = setup
    now = P.now_local(business["time_zone"]).replace(tzinfo=None).isoformat(timespec="minutes")
    out = []
    for sched in _weeks(bid, now[:10]):
        rows = sched["result"].get("schedule", [])
        if not any(r["person"] == ref and r["start"] >= now for r in rows):
            continue                                 # nothing of theirs ahead that week: their record is enough
        started = {r["slot"] for r in rows if r["start"] < now}
        slots = [s for s in with_templates(sched["request"], allow_empty=True) if s["start"] >= now and s["id"] not in started]
        req = {k: v for k, v in sched["request"].items() if k != "slot_templates"}
        req["slots"] = slots
        rules = _rules(bid, sched, req, hours, rooms)
        ahead = [r for r in rows if r["slot"] not in started and r["start"] >= now]
        res = _repair({**req, "rules": rules}, ahead, [{"person_changed": {"person": ref, "skills": skills}}], rules)
        if res.get("status") == "conflict":
            return None, S.say(bid, (res.get("conflicts") or {}).get("words", []))
        new_rows = sorted([r for r in rows if not (r["slot"] not in started and r["start"] >= now)] +
                          res.get("schedule", []), key=lambda x: (x["start"], x["slot"], x["person"]))
        people = [{**p, "skills": skills} if p["id"] == ref else p for p in sched["request"].get("people", [])]
        out.append({"schedule_id": str(sched["id"]), "from": str(sched["from"]),
                    "request": {**sched["request"], "people": people},
                    "result": {**sched["result"], "schedule": new_rows,
                               "changes": [{"words": w} for w in S.say(bid, [c["words"] for c in res.get("changes", [])])]},
                    "touched": sorted(_touched(rows, new_rows))})
    return out, None


def propose_setup(bid, setup, ctx, req) -> Dict[str, Any]:
    """A change to the business on its own: nobody is emailed for a new person or a new email; a new role moves
    the work that no longer fits (shown here, with whose shifts change) or, when nobody can take it, says why."""
    business, staff, rooms, hours = setup
    out: Dict[str, Any] = {"status": "ready", "kind": "setup", "words": "", "emails": []}
    ops = req.get("setup") or []
    same = next((o["same"] for o in ops if o.get("same")), None)
    if same:
        return {"status": "cant", "kind": "setup", "words": same}
    more = propose_more(bid, setup, ops)
    if more is not None:
        return more
    if any(o["op"] in ("hours", "rules") for o in ops):
        return _propose_hours(bid, setup, next((o for o in ops if o["op"] == "hours"), None),
                              next((o for o in ops if o["op"] == "rules"), None))
    for o in ops:
        if o["op"] != "edit_staff" or "skills" not in o:
            continue
        weeks, why = _role_change(bid, setup, o["staff"], o["skills"])
        if why is not None:
            return {"status": "cant", "kind": "setup",
                    "words": f"{o['was']['name']}'s role can't change yet: {'; '.join(why)}. Change who does that "
                             f"work first (or a rule), then ask again."}
        changes = [c["words"] for w in weeks for c in w["result"]["changes"]]
        touched = {p for w in weeks for p in w["touched"]}
        out.update({"_weeks": weeks, "changes": changes,
                    "emails": _emails(staff, touched, []),
                    "words": f"Changes: {'; '.join(changes)}." if changes else "Nobody's work changes."})
    return out


def _outside(a: Dict[str, Any], hours: List[Dict[str, Any]]) -> bool:
    """Is a booked appointment outside its type's bookable hours (day, time or room)?"""
    s, e = datetime.fromisoformat(a["start"]), datetime.fromisoformat(a["end"])
    day = R.DAYS[s.weekday()]
    for h in hours:
        if h.get("kind") != "bookable" or h["type"] != a["type"] or day not in h["days"]:
            continue
        if a.get("room_id") and a["room_id"] not in h["room_ids"]:
            continue
        if h["from"] <= s.strftime("%H:%M") and (e.strftime("%H:%M") <= h["to"] or h["to"] == "24:00" or
                                                  e.date() > s.date() and e.strftime("%H:%M") == "00:00"):
            return False
    return True


def _propose_hours(bid: uuid.UUID, setup, o: Optional[Dict[str, Any]], ro: Optional[Dict[str, Any]] = None
                   ) -> Dict[str, Any]:
    """New hours for a service (`o`, a new service or a change) and/or new rules (`ro`), as they will be: refused
    with why if the hours don't hold; booked appointments outside new bookable hours are listed (they stay as
    booked); changed fixed hours and changed rules are applied to the published weeks starting after today, each
    booked week previewed with the repair's changes and who is told (a week that can't take them: refused with
    why), the others rebuilt quietly after Confirm."""
    from app.enduser import horizon as H
    business, staff, rooms, hours = setup
    rs = _db(store.rule_set, bid)
    out: Dict[str, Any] = {"status": "ready", "kind": "setup", "words": "", "emails": [],
                           "_rules_was": str(rs["id"]) if rs else None}
    words: List[str] = []
    now = P.now_local(business["time_zone"]).replace(tzinfo=None)
    reasons: Set[str] = set()
    if o is not None:
        try:
            S.check_hours(hours, {r["id"] for r in rooms})
        except OperationError as exc:
            return {"status": "cant", "kind": "setup", "words": f"Those hours don't work: {exc}."}
        for t in ([o["type"]] if o.get("type") else sorted({h["type"] for h in o["hours_was"] + o["hours"]})):
            booked = [a for a in _db(store.appointments, bid, now.date(), None)
                      if a["type"] == t and datetime.fromisoformat(a["start"]) >= now]
            if any(h.get("kind") == "bookable" for h in o["hours"] if h["type"] == t):
                off = [a for a in booked if _outside(a, hours)]
                if off:
                    words.append(f"Already booked outside the new hours (they stay as booked): " + "; ".join(
                        f"{_cname(a['customers'][0]) if a.get('customers') else 'A'}'s "
                        f"{P._fmt(datetime.fromisoformat(a['start']))} {t}" for a in off) + ".")
            fixed_was = [h for h in o["hours_was"] if h["type"] == t and h.get("kind", "fixed") == "fixed"]
            fixed_now = [h for h in o["hours"] if h["type"] == t and h.get("kind", "fixed") == "fixed"]
            if fixed_was != fixed_now:
                reasons.add("hours")
    target = rs
    if ro is not None:
        reasons.add("rules")
        target = {"id": "new", "rules": ro["rules"]}
    if reasons:
        what = " and ".join(x for x in ("hours", "rules") if x in reasons)
        today = now.date()
        weeks, quiet, first = [], 0, None
        for sid in _db(store.published_schedules, bid, today + timedelta(days=1)):
            sched = _db(store.schedule, bid, sid)
            if _d(sched["from"]) <= today or not reasons & set(_db(H.outdated, bid, sched, setup, target)):
                continue
            first = first or _d(sched["from"])
            f0, f1 = _d(sched["from"]), _d(sched["to"])
            if not (any(str(x.get("id", "")).startswith("a-") for x in sched["request"].get("slots", [])) or
                    _db(store.absences, bid, f0, f1)):
                quiet += 1
                continue
            status, req2, res, why = _db(H.repair_plan, bid, sched, setup, target["rules"] if target else [])
            if status != "built":
                return {"status": "cant", "kind": "setup",
                        "words": _cant_week(bid, f0, status, res, why, o if ro is None else None,
                                            {r["id"] for r in ro["rules"] if r not in ro["rules_was"]} if ro else set(),
                                            ro["rules_was"] if ro else None)}
            if req2 is None:
                continue
            rows = sched["result"].get("schedule", [])
            new_rows = res.get("schedule", [])
            weeks.append({"schedule_id": str(sched["id"]), "from": str(sched["from"]), "request": req2,
                          "rule_set_id": "new" if ro is not None else (str(rs["id"]) if rs else None),
                          "result": {**res, "changes": [{"words": w} for w in
                                                        S.say(bid, [c["words"] for c in res.get("changes", [])])]},
                          "touched": sorted(_touched(rows, new_rows))})
        changes = [c["words"] for w in weeks for c in w["result"]["changes"]]
        if first is None:
            words.append(f"No published week changes (the week already running keeps its {what}).")
        else:
            words.append(f"From the week of {first:%a} {first.day} {first:%b} (the week already running keeps its "
                         f"{what}): " +
                         (f"{quiet} week{'s' if quiet != 1 else ''} without bookings rebuilt quietly; " if quiet else "")
                         + (f"changes: {'; '.join(changes)}." if changes else "nobody's booked work changes."))
        out.update({"_weeks": weeks, "_rebuild": bool(quiet), "changes": changes,
                    "emails": _emails(staff, {p for w in weeks for p in w["touched"]}, [])})
    out["words"] = " ".join(words)
    return out


def _cant_week(bid: uuid.UUID, f0: date, status: str, res: Optional[Dict[str, Any]], why: List[str],
               o: Optional[Dict[str, Any]], new_ids: Set[str] = frozenset(),
               was: Optional[List[Dict[str, Any]]] = None) -> str:
    """Why a change can't reach a booked week, from the repair's conflict: the clashing rules, the facts behind
    them ("only Hana is a hygienist") and the fixes, each tested by the solver ("add a hygienist", or a milder
    rule), e.g. "Every cleaning needs 2 hygienists can't work the week of Mon 2 Mar: only Hana is a hygienist.
    Fixes: add a hygienist, or change it to "Every cleaning needs 1 hygienist" (a milder rule)."""
    week = f"the week of {f0:%a} {f0.day} {f0:%b}"
    if status != "conflict" or not res:
        return f"That can't apply yet: {week}: {'; '.join(why)}. Change a rule or who works then, then ask again."
    c = res.get("conflicts") or {}
    ids = c.get("rules") or [None] * len(c.get("words") or [])
    internal = lambda rid: str(rid or "").startswith((S.ABSENCE, "change-"))   # noqa: E731  (someone away)
    order = sorted((i for i in range(len(c.get("words") or [])) if not internal(ids[i])),
                   key=lambda i: ids[i] not in new_ids)             # the rule being added named first
    rules = S.say(bid, [c["words"][i] for i in order])
    facts = S.say(bid, c.get("reasons") or [] if c.get("rules") else c.get("words") or [])
    if o is not None:
        head = o.get("head") or f"{o['type'].capitalize()}'s new hours"
    elif c.get("rules") and rules:
        q = [f'"{r}"' for r in rules]
        head = rules[0] if len(rules) == 1 else " and ".join(q) if len(q) == 2 else ", ".join(q[:-1]) + " and " + q[-1]
    else:
        head = "That"
    verb = "can't all hold in" if c.get("rules") and len(rules) > 1 and o is None else "can't work"
    out = f"{head} {verb} {week}" + (f": {'; '.join(facts)}." if facts else ".")
    if o is not None and rules and c.get("rules"):
        out += f" It clashes with: {'; '.join(rules)}."
    one = len(rules) == 1 and o is None
    fixes = [x["words"][:1].lower() + x["words"][1:] for x in res.get("staffing") or []]
    for x in res.get("suggestions") or []:
        if (x.get("change") or {}).get("remove_rule") in new_ids or internal(x.get("rule")):
            continue                                  # "drop" the rule being added (or someone's absence): not a fix
        w = S.say(bid, [x["words"]])[0]
        back = (x.get("change") or {}).get("replace_rule")
        if back and x.get("rule") in new_ids and _bare(back) in [_bare(r) for r in was or []]:
            fixes.append(f'keep "{w.rsplit(chr(34) + " to " + chr(34), 1)[-1].rstrip(chr(34))}" as it is '
                         "(don't add this change)")      # the milder rule is the one there before this request
            continue
        if one:                                       # "change "Every cleaning needs 2 ..." to ..." -> "change it to"
            w = w.replace(f'"{rules[0]}"', "it", 1)
        fixes.append(w[:1].lower() + w[1:])
    if fixes:
        out += " Fixes: " + (", ".join(fixes[:-1]) + ", or " + fixes[-1] if len(fixes) > 1 else fixes[0]) + "."
    else:
        out += " Change a rule or who works then, then ask again."
    return out


def _bare(r: Dict[str, Any]) -> str:
    """A rule block without its id, to compare two rules by what they say."""
    import json
    return json.dumps({k: v for k, v in r.items() if k != "id"}, sort_keys=True)


def _service_rules(ops: List[Dict[str, Any]], have: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The rules a new service brings: "a <role> does every <service>" (requires, one per role), ids after `have`."""
    from app.scheduling import translate as T
    want = [(t, r) for o in ops if o["op"] == "hours" for t, roles in
            (o.get("roles_by_type") or {o["type"]: o.get("roles") or []}).items() for r in roles]
    ids = T._ids(have, len(want))
    return [{"id": i, "rule": "requires", "slot_type": t, "count": 1, "skill": r} for i, (t, r) in zip(ids, want)]


def _save_service(bid: uuid.UUID, prop: Dict[str, Any]) -> Optional[Tuple[Any, Any]]:
    """A request that brings a new service with it (a booking of it, an absence...): its hours and who may do it are
    saved before the request itself, exactly as previewed (409 changed otherwise). -> what to put back if the
    request then fails, or None."""
    ops = [o for o in prop.get("_setup") or [] if o["op"] == "hours"]
    if not ops or prop["kind"] == "setup":
        return None
    rooms = _db(store.list_items, "rooms", bid)
    was = _db(store.hours, bid)
    known = {r["ref"] for r in rooms}
    if [h for h in hours_refs(was, rooms)] != [h for h in ops[0]["hours_was"]
                                                  if all(i in known for i in h.get("room_ids", []))]:
        raise AppError(409, "changed", "your hours changed since this was proposed; nothing was done, ask again")
    rs = _db(store.rule_set, bid)
    have = rs["rules"] if rs else []
    _db(store.set_hours, bid, S.check_hours(hours_ids(ops[-1]["hours"], rooms), {r["id"] for r in rooms}))
    new = _service_rules(ops, have)
    saved = _db(store.save_rule_set, bid, have + new, " ".join(f"{t}: done by " + " and ".join(r)
                                                               for o in ops for t, r in
                                                               (o.get("roles_by_type") or {}).items() if r))         if new else None
    return was, rs, saved


def _unsave_service(bid: uuid.UUID, saved: Optional[Tuple[Any, Any]]) -> None:
    if saved is None:
        return
    was, rs, _ = saved
    rooms = _db(store.list_items, "rooms", bid)
    _db(store.set_hours, bid, S.check_hours(was, {r["id"] for r in rooms}))
    now = _db(store.rule_set, bid)
    if (now["rules"] if now else []) != (rs["rules"] if rs else []):
        _db(store.save_rule_set, bid, rs["rules"] if rs else [], "put back")


def _apply_setup(bid: uuid.UUID, ops: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Creates what the proposal adds, exactly as previewed (409 changed otherwise, nothing left behind)."""
    from app.enduser import api
    created: List[Dict[str, Any]] = []
    try:
        for o in ops:
            if o["op"] == "add_resource" and o.get("with_request"):
                if any(C._tokens(r["name"]) == C._tokens(o["name"]) for r in _db(store.list_items, "rooms", bid)):
                    raise AppError(409, "changed", f"You have {o['name']} now; nothing was done")
                r = _db(store.add_item, "rooms", bid, {"name": o["name"], "type": o.get("type"),
                                                       "location": o.get("location")})
                created.append({**r, "_kind": "rooms"})
                if r["ref"] != o["ref"]:
                    raise AppError(409, "changed", "what you have changed since this was proposed; nothing was "
                                                   "done, ask again")
                today = P.now_local(_db(store.business, bid)["time_zone"]).date()
                _db(store.join_schedules, bid, S.resources([r])[0], today, "resources")   # usable this week
                continue
            if o["op"] != "add_staff":
                continue
            if any(C._tokens(s["name"]) == C._tokens(o["name"]) for s in _db(store.list_items, "staff", bid)):
                raise AppError(409, "changed", f"{o['name']} is on your staff now; nothing was done")
            s = _db(store.add_item, "staff", bid, {"name": o["name"], "email": o.get("email"), "skills": o["skills"]})
            created.append(s)
            if s["ref"] != o["ref"]:
                raise AppError(409, "changed", "your staff changed since this was proposed; nothing was done, ask again")
            api.join(bid, s)
    except BaseException:
        _undo_setup(bid, created)
        raise
    return created


def _undo_setup(bid: uuid.UUID, created: List[Dict[str, Any]]) -> None:
    today = P.now_local(_db(store.business, bid)["time_zone"]).date()
    for s in created:
        if s.get("_kind") == "rooms":
            _db(store.delete_item, "rooms", bid, _id(str(s["id"])))
            continue
        _db(store.leave_schedules, bid, s["ref"], today)
        _db(store.delete_item, "staff", bid, _id(str(s["id"])))


# -- proposals -------------------------------------------------------------------------------------------------
def _not_bookable(kind: str, hours) -> Optional[str]:
    if any(h.get("kind") == "bookable" and h["type"] == kind for h in hours):
        return None
    types = sorted({h["type"] for h in hours if h.get("kind") == "bookable"})
    return f"{kind} has no bookable hours" + (f" (bookable: {', '.join(types)})" if types else "")


def propose_add(bid, setup, ctx, req) -> Dict[str, Any]:
    business, staff, rooms, hours = setup
    kind, cust = req["type"], _customer(ctx, req["customer"])
    if _not_bookable(kind, hours):
        return {"status": "nothing_fits", "kind": "add", "why": [_not_bookable(kind, hours)],
                "words": f"Nothing fits for {_cname(cust)}'s {kind}."}
    w0, w1, part = _window(req)
    names = {s["ref"]: s["name"] for s in staff}
    preferred, why, note = None, "", None
    if req.get("staff"):
        preferred, why = req["staff"], "as asked"
    elif req.get("same_as_last"):
        preferred = _last_person(bid, kind, cust["email"], w0, staff)
        if preferred:
            why = f"{names.get(preferred, preferred)} saw {_cname(cust)} last time"
        else:
            note = f"no earlier appointment for {_cname(cust)}: booked with whoever is free"
    out = A.run_place(bid, kind, w0, w1, [cust], preferred, why, part=part, setup=setup,
                      schedule_for=_published(bid, req), extra_rules=_service_rules(req.get("setup") or [], _rules_now(bid)))
    if out["status"] != "fits":
        return {"status": "nothing_fits", "kind": "add", "why": out["why"],
                "words": f"Nothing fits for {_cname(cust)}'s {kind} {_span(req)}."}
    opts = _options(out, staff, [(cust, "invite")])
    pick = opts[0]
    words = f"Book {_cname(cust)} for a {kind}: {pick['words']}" + \
            (f" ({pick['note']})" if pick.get("note") else "") + (f" ({note})" if note else "") + "."
    return {"status": "ready", "kind": "add", "words": words, "options": opts, "emails": pick["emails"],
            "_customers": [cust], "_type": kind}


def propose_move(bid, setup, ctx, req) -> Dict[str, Any]:
    business, staff, rooms, hours = setup
    ref = next(a for a in ctx["appointments"] if a["id"] == req["appointment"])
    old = _db(store.appointment, bid, _id(ref["ref"]))
    if old is None or old["status"] != "booked":
        return {"status": "not_found", "kind": "move", "words": "That appointment is no longer booked."}
    cust = old["customers"][0]
    w0, w1, part = _window(req)
    length = int((datetime.fromisoformat(old["end"]) - datetime.fromisoformat(old["start"])).total_seconds() // 60)
    names = {s["ref"]: s["name"] for s in staff}
    pub = _published(bid, req)
    home = pub(_d(old["start"]))
    sid = S.slot_id(old["id"])
    in_home = home is not None and any(x["id"] == sid for x in home["request"].get("slots", []))
    now_staff = [r["person"] for r in home["result"].get("schedule", []) if r["slot"] == sid] if in_home else []
    other_week = []
    cache: Dict[date, Any] = {}

    def schedule_for(day):
        if day not in cache:
            s = pub(day)
            if s is not None and in_home and s["id"] != home["id"]:
                other_week.append(day)
                s = None
            elif s is not None and in_home:
                s = {**s, "request": {**s["request"], "slots": [x for x in s["request"].get("slots", []) if x["id"] != sid]},
                     "result": {**s["result"], "schedule": [r for r in s["result"].get("schedule", []) if r["slot"] != sid]}}
            cache[day] = s
        return cache[day]

    preferred, why = None, ""
    if req.get("staff"):
        preferred, why = req["staff"], "as asked"
    elif now_staff:
        preferred, why = now_staff[0], f"{names.get(now_staff[0], now_staff[0])} has it now"
    out = A.run_place(bid, old["type"], w0, w1, old["customers"], preferred, why, part=part, length=length,
                      room_ids=None, schedule_for=schedule_for, setup=setup)
    what = f"{_cname(cust)}'s {old['type']} on {_when(old)}"
    if out["status"] != "fits":
        why_ = list(out["why"])
        if other_week:
            why_.append("moving it to another published week isn't possible yet: cancel it and book it again")
        return {"status": "nothing_fits", "kind": "move", "why": why_, "words": f"Nothing fits to move {what} to {_span(req)}."}
    opts = _options(out, staff, [(c, "update: new time") for c in old["customers"]], set(now_staff), old, rooms)
    pick = opts[0]
    words = f"Move {what} to {pick['words']}" + (f" ({pick['note']})" if pick.get("note") else "") + "."
    return {"status": "ready", "kind": "move", "words": words, "options": opts, "emails": pick["emails"],
            "_appointment": old, "_in_home": in_home}


def propose_cancel(bid, setup, ctx, req) -> Dict[str, Any]:
    business, staff, rooms, hours = setup
    ref = next(a for a in ctx["appointments"] if a["id"] == req["appointment"])
    old = _db(store.appointment, bid, _id(ref["ref"]))
    if old is None or old["status"] != "booked":
        return {"status": "not_found", "kind": "cancel", "words": "That appointment is no longer booked."}
    what = f"{_cname(old['customers'][0])}'s {old['type']} on {_when(old)}" + \
           (f" with {', '.join(ref['staff'])}" if ref.get("staff") else "")
    sched = _db(store.latest_schedule, bid, _d(old["start"]), True)
    sid = S.slot_id(old["id"])
    customers = [(c, "cancellation") for c in old["customers"]]
    if sched is None or not any(x["id"] == sid for x in sched["request"].get("slots", [])):
        emails = _emails(staff, set(), customers)
        return {"status": "ready", "kind": "cancel", "words": f"Cancel {what}.", "emails": emails,
                "_appointment": old, "_base": None}
    request = {**sched["request"], "slots": [x for x in sched["request"].get("slots", []) if x["id"] != sid]}
    rules = _rules(bid, sched, request, hours, rooms)
    request["rules"] = rules
    result = _repair({**sched["request"], "rules": rules}, sched["result"].get("schedule", []),
                     [{"remove_slot": sid}], rules)
    if result.get("status") == "conflict":
        c = result.get("conflicts") or {}
        return {"status": "cant", "kind": "cancel", "words": f"{what} can't be cancelled without breaking a rule: "
                + "; ".join(S.say(bid, c.get("words", [])))}
    old_rows, new_rows = sched["result"].get("schedule", []), result.get("schedule", [])
    names = {s["ref"]: s["name"] for s in staff}
    changes = _diff_words(old_rows, new_rows, names, {sid}, rooms)
    emails = _emails(staff, _touched(old_rows, new_rows), customers)
    return {"status": "ready", "kind": "cancel", "words": f"Cancel {what}." +
            (f" Also: {'; '.join(changes)}." if changes else ""), "changes": changes, "emails": emails,
            "_appointment": old, "_base": {"request": request, "result": result}, "_expect": str(sched["id"])}


def _record(kind: str, ref: str, w0: datetime, w1: datetime) -> Dict[str, Any]:
    """The absence record (app_absences): a staff member or a resource unavailable in [w0, w1)."""
    rid = f"{S.ABSENCE}{ref}-{w0:%Y%m%dT%H%M}" if kind == AB.STAFF else f"{S.ABSENCE}res-{ref}-{w0:%Y%m%dT%H%M}"
    return {"id": rid, "kind": kind, "resource": ref, "from": w0.isoformat(timespec="minutes"),
            "to": w1.isoformat(timespec="minutes")}


def _absence_window(bid, req) -> Tuple[datetime, datetime, Optional[Dict[str, Any]], List[str], Optional[str]]:
    """[w0, w1) of an absence request, cut to the published schedule covering its first day:
    (w0, w1, that schedule, notes, why not)."""
    w0, w1, part = _window(req)
    if part:
        w0 = datetime.combine(w0.date(), datetime.strptime(part["from"], "%H:%M").time())
        w1 = (datetime.combine(w1.date(), datetime.min.time()) if part["to"] == "24:00" else
              datetime.combine(w1.date() - timedelta(days=1), datetime.strptime(part["to"], "%H:%M").time()))
    find = _published(bid, req)                 # with the staff this request adds, so they can be away too
    sched, notes = find(w0.date()), []
    day = w0.date()
    while sched is None and day < (w1 - timedelta(microseconds=1)).date():   # from its first published day on
        day += timedelta(days=1)
        sched = find(day)
    if sched is None:
        return w0, w1, None, [], f"no published schedule covers {P._day(w0.date())} yet: build and publish it first"
    if day != w0.date():
        notes.append(f"nothing is scheduled before {P._day(day)}")
        w0 = datetime.combine(day, datetime.min.time())
    end_of = datetime.combine(_d(sched["to"]) + timedelta(days=1), datetime.min.time())
    if w1 > end_of:
        notes.append(f"only up to {P._day(_d(sched['to']))} is published; later days aren't changed")
        w1 = end_of
    return w0, w1, sched, notes, None


def _new_times(bid, setup, sched, request, rows, uncovered, why_of, *, away: Optional[str] = None,
               note_away: str = "", closed: Tuple[Dict[str, Any], ...] = ()) -> Tuple[List[Dict[str, Any]], List]:
    """The slots that can't stay as they are: a slot of the fixed hours is listed to be left open; an appointment
    gets new times from B (pick + 2) on the schedule as it would be, each placed around the previous pick.
    `away`: the staff member who is out (their customers aren't kept with them); `closed`: closures to add.
    Returns (items, rows with the picks)."""
    business, staff, rooms, hours = setup
    pending = {**sched, "request": request, "result": {**sched["result"], "schedule": rows}}
    first, last = _d(sched["from"]), _d(sched["to"])
    appts = {S.slot_id(a["id"]): a for a in _db(store.appointments, bid, first, last)}
    rows_final = list(rows)
    items = []
    for i, slot in enumerate(uncovered):
        a = appts.get(slot["id"])
        if a is None:                                   # a slot of the fixed hours: no customer, no new time
            start, end = datetime.fromisoformat(slot["start"]), datetime.fromisoformat(slot["end"])
            room = next((r["name"] for r in rooms if r["ref"] == slot.get("resource")), slot.get("resource"))
            items.append({"ref": f"u{i + 1}", "slot_id": slot["id"], "shift": True, "_slot": slot,
                          "words": f"{P._fmt(start)}-{end:%H:%M} {slot.get('type') or 'slot'}"
                                   + (f" in {room}" if room else "") + " (from your hours)",
                          "why": why_of(pending, slot), "options": []})
            continue
        length = int((datetime.fromisoformat(a["end"]) - datetime.fromisoformat(a["start"])).total_seconds() // 60)
        why_ = why_of(pending, slot)

        def schedule_for(day, _p=pending):
            return _p if first <= day <= last else None
        rs = _db(store.rule_set, bid)
        until = datetime.combine(last + timedelta(days=1), datetime.min.time())
        usual = A._last_staff(bid, a["type"], S.customer_key(a), rs["rules"] if rs else [], until)
        out = A.run_place(bid, a["type"], datetime.combine(_d(a["start"]), datetime.min.time()),   # from its own day
                          datetime.combine(last + timedelta(days=1), datetime.min.time()), a["customers"],
                          "" if away and usual == away else None,   # their usual person is the one away: earliest
                          length=length, schedule_for=schedule_for, rules_for=lambda _s: request["rules"],
                          closed_for=lambda s: AB.closures(bid, s) + list(closed), setup=setup)
        if away and usual == away:
            for o in out["options"]:
                o.setdefault("note", f"{note_away} is out, booked with {', '.join(o['staff'])}")
        what = f"{_cname(a['customers'][0])}'s {a['type']} on {_when(a)}"
        item = {"ref": f"u{i + 1}", "appointment_id": a["id"], "words": what, "why": why_,
                "cancel_emails": _emails(staff, set(), [(c, "cancellation") for c in a["customers"]]),
                "options": [], "_appointment": a}
        if out["status"] == "fits":
            item["options"] = _options(out, staff, [(c, "update: new time") for c in a["customers"]], old=a,
                                       rooms=rooms)
            o = out["options"][0]                       # the next one is placed around this pick
            new = {**a, "start": o["start"], "end": o["end"], "room_id": o["room_id"]}
            nslot = S.appointment_slots([new], rooms)[0]
            add_rows = [{"slot": nslot["id"], "person": pid, "start": nslot["start"], "end": nslot["end"],
                         **{k: nslot[k] for k in ("resource", "type", "group") if nslot.get(k)}} for pid in o["staff_refs"]]
            rows_final += add_rows
            pending = {**pending, "request": {**pending["request"], "slots": pending["request"]["slots"] + [nslot]},
                       "result": {**pending["result"], "schedule": pending["result"]["schedule"] + add_rows}}
        else:
            item["why_no_time"] = out["why"]
        items.append(item)
    return items, rows_final


def _items_words(items: List[Dict[str, Any]], cant: str = "Can't be covered") -> str:
    words = ""
    for it in items:
        if it.get("shift"):
            words += f" {cant}: {it['words']} ({it['why']}): confirming leaves it open that day."
        elif it["options"]:
            pick = it["options"][0]
            words += f" {cant}: {it['words']} ({it['why']}); new time: {pick['words']}" + \
                     (f" ({pick['note']})" if pick.get("note") else "") + "."
        else:
            words += f" {cant}: {it['words']} ({it['why']}), and no new time fits " \
                     f"({'; '.join(it.get('why_no_time', []))}): it can only be cancelled."
    return words


def _item_emails(staff, rows0, rows_final, items, rooms=()) -> List[Dict[str, str]]:
    customers = [(c, "update: new time" if it["options"] else "cancellation") for it in items
                 if not it.get("shift") and (not it["options"] or _seen_change(it["_appointment"], it["options"][0], rooms))
                 for c in it["_appointment"]["customers"]]
    return _emails(staff, _touched(rows0, rows_final), customers)


def propose_absence(bid, setup, ctx, req) -> Dict[str, Any]:
    """Someone or something is unavailable: a staff member (req["staff"]) or a resource (req["resource"])."""
    if req.get("resource"):
        return propose_closure(bid, setup, ctx, req)
    business, staff, rooms, hours = setup
    person = req["staff"]
    names = {s["ref"]: s["name"] for s in staff}
    name = names.get(person, person)
    head = f"{name} is out {_span(req)}."
    w0, w1, sched, notes, nope = _absence_window(bid, req)
    if sched is None:
        return {"status": "nothing_fits", "kind": "absence", "words": head, "why": [nope]}
    record = _record(AB.STAFF, person, w0, w1)
    rule = AB.rule(record)
    rows0 = sched["result"].get("schedule", [])
    mine = sorted({r["slot"] for r in rows0 if r["person"] == person
                   and datetime.fromisoformat(r["start"]) < w1 and w0 < datetime.fromisoformat(r["end"])})
    request = {**sched["request"], "slots": list(sched["request"].get("slots", []))}
    request["rules"] = _rules(bid, sched, request, hours, rooms, (rule,))
    base_rules = [r for r in request["rules"] if r["id"] != rule["id"]]
    result = _repair({**request, "rules": base_rules}, rows0, [{"add_rule": rule}], base_rules)
    uncovered: List[Dict[str, Any]] = []
    rows = result.get("schedule", [])
    if result.get("status") == "conflict":
        # take out all their work in that time (appointments and fixed hours), then put it back one slot at a
        # time: what can't go back is "can't be covered". Fixed hours become dated slots in this schedule, so a
        # slot left open is left out on that day only.
        from app.scheduling.problem import with_templates
        if len(mine) > MAX_MOVED:
            return {"status": "cant", "kind": "absence", "words": f"{head} More than {MAX_MOVED} of their slots "
                    "would have to be checked one by one: change fewer days at once."}
        expanded = {k: v for k, v in request.items() if k != "slot_templates"}
        expanded["slots"] = [dict(x) for x in with_templates(request, allow_empty=True)]
        result = _repair({**expanded, "rules": base_rules}, rows0,
                         [{"add_rule": rule}] + [{"remove_slot": s} for s in mine], base_rules)
        if result.get("status") == "conflict":
            c = result.get("conflicts") or {}
            clash = "; ".join(w for w in S.say(bid, c.get("words", []))
                              if not w.startswith(f"{name} is away from"))      # the head says that
            if _NEW_RULES.get() is not None:              # the rules said with it don't fit what is booked
                return {"status": "cant", "kind": "absence", "words": f"{head} With the rules in your message, "
                        f"what is booked that week can't all be covered: {clash}. Nothing was changed."}
            return {"status": "cant", "kind": "absence", "words": f"{head} Even without their work the schedule "
                    "can't keep every rule: " + clash + "."}
        slot_of = {x["id"]: x for x in expanded["slots"]}
        rows = result.get("schedule", [])
        request = {**expanded, "slots": [x for x in expanded["slots"] if x["id"] not in mine]}
        for s in sorted(mine, key=lambda s: (slot_of[s]["start"], s)):    # back one at a time, earliest first
            again = _repair(request, rows, [{"add_slot": slot_of[s]}], request["rules"])
            if again.get("status") == "conflict":
                uncovered.append(slot_of[s])
            else:
                rows = again.get("schedule", [])
                request = {**request, "slots": request["slots"] + [slot_of[s]]}
    changes = S.say(bid, _diff_words(rows0, rows, names, {u["id"] for u in uncovered}, rooms, named=True))
    items, rows_final = _new_times(bid, setup, sched, request, rows, uncovered,
                                   lambda pending, slot: _why_uncovered(pending, slot, rows, request["rules"]),
                                   away=person, note_away=name)
    emails = _item_emails(staff, rows0, rows_final, items, rooms)
    words = head + (f" ({'; '.join(notes)})" if notes else "")
    brief = head + _cover_brief(person, name, [s for s in mine if s not in {u["id"] for u in uncovered}], rows0,
                                rows_final, names, items, bool(mine))
    if not mine:
        words += f" {name} has no work then; nothing else changes."
    if changes:
        words += " Changes: " + "; ".join(changes) + "."
    words += _items_words(items)
    if mine:
        words += _unchanged(bid, rows0, rows_final, names, w0, w1, rooms)
    return {"status": "ready", "kind": "absence", "words": words, "brief": brief, "changes": changes,
            "uncovered": items, "emails": emails, "_base": {"request": request, "result": {**result, "schedule": rows}},
            "_expect": str(sched["id"]), "_record": record, "_left": []}


def _items_brief(items: List[Dict[str, Any]]) -> List[str]:
    """What YES does with each appointment nobody can cover: its new time (the first), else cancelled."""
    if len(items) > 2:
        moved = sum(1 for it in items if not it.get("shift") and it["options"])
        gone = sum(1 for it in items if not it.get("shift") and not it["options"])
        open_ = sum(1 for it in items if it.get("shift"))
        return [x for x in (f"{moved} booking{'s get' if moved > 1 else ' gets'} a new time" if moved else "",
                            f"{gone} {'are' if gone > 1 else 'is'} cancelled (no time fits)" if gone else "",
                            f"{open_} shift{'s stay' if open_ > 1 else ' stays'} open" if open_ else "") if x]
    return [f"{it['words']} stays open" if it.get("shift") else
            f"{it['words']} gets a new time: {it['options'][0]['words']}" if it["options"] else
            f"{it['words']} is cancelled (no time fits)" for it in items]


def _cover_brief(person, name, mine, rows0, rows_final, names, items, worked: bool) -> str:
    """" Maria and John cover Tom's 3 lessons." (or "Tom has no work then."); `mine`: their slots covered."""
    if not worked:
        return f" {name} has no work then."
    took = sorted({names.get(r["person"], r["person"]) for r in rows_final if r["slot"] in set(mine)
                   and r["person"] != person})
    kinds = {r.get("type") or "slot" for r in rows0 if r["slot"] in set(mine)}
    n = len(mine)
    what = (next(iter(kinds)) if len(kinds) == 1 else "slot") + ("s" if n > 1 else "")
    out = [f"{C._and(took)} cover{'s' if len(took) == 1 else ''} {name}'s {f'{n} ' if n > 1 else ''}{what}"
           if took and n else ""]
    out += _items_brief(items)
    out = [x for x in out if x]
    return (" " + "; ".join(out) + ".") if out else ""


def propose_closure(bid, setup, ctx, req) -> Dict[str, Any]:
    """A resource (room, chair, car, machine...) is unavailable: every slot on it in that time is taken out. The
    staff on them are freed; a slot of the fixed hours is left open (it comes back when the absence is removed);
    each appointment there gets new times from B (pick + 2, never on that resource then), one choice each."""
    from app.scheduling.problem import with_templates
    business, staff, rooms, hours = setup
    ref = req["resource"]
    room = next((r for r in rooms if r["ref"] == ref), None)
    name = room["name"] if room else ref
    names = {s["ref"]: s["name"] for s in staff}
    head = f"{name} is unavailable {_span(req)}."
    w0, w1, sched, notes, nope = _absence_window(bid, req)
    if sched is None:
        return {"status": "nothing_fits", "kind": "absence", "words": head, "why": [nope]}
    record = _record(AB.RESOURCE, ref, w0, w1)
    rows0 = sched["result"].get("schedule", [])
    expanded = {k: v for k, v in sched["request"].items() if k != "slot_templates"}
    try:
        expanded["slots"] = [dict(x) for x in with_templates(sched["request"], allow_empty=True)]
    except OperationError:                              # an empty schedule (no slot on these days)
        expanded["slots"] = [dict(x) for x in sched["request"].get("slots", [])]
    hit = [x for x in expanded["slots"] if AB.overlaps(record, x.get("resource"), x["start"], x["end"])]
    booked = [x for x in hit if x["id"].startswith("a-")]
    fixed = [x for x in hit if not x["id"].startswith("a-")]
    if len(booked) > MAX_MOVED:
        return {"status": "cant", "kind": "absence", "words": f"{head} More than {MAX_MOVED} appointments would "
                "need new times: change fewer days at once."}
    request = {**expanded, "slots": [x for x in expanded["slots"] if x["id"] not in {y["id"] for y in hit}]}
    request["rules"] = _rules(bid, sched, request, hours, rooms)
    result: Dict[str, Any] = {**sched["result"], "schedule": rows0}
    if hit:
        result = _repair({**expanded, "rules": request["rules"]}, rows0, [{"remove_slot": x["id"]} for x in hit],
                         request["rules"])
        if result.get("status") == "conflict":
            c = result.get("conflicts") or {}
            return {"status": "cant", "kind": "absence", "words": f"{head} Without its slots the schedule can't "
                    "keep every rule: " + "; ".join(S.say(bid, c.get("words", []))) + "."}
    rows = result.get("schedule", [])
    gone = {x["id"] for x in hit}
    changes = _diff_words(rows0, rows, names, gone, rooms)
    was = {}
    for r in rows0:
        if r["slot"] in gone:
            was.setdefault(r["slot"], []).append(names.get(r["person"], r["person"]))
    left = [f"{P._fmt(datetime.fromisoformat(x['start']))}-{x['end'][11:16]} {x.get('type') or 'slot'}" +
            (f" (was {', '.join(sorted(was[x['id']]))})" if was.get(x["id"]) else "") for x in fixed]
    items, rows_final = _new_times(bid, setup, sched, request, rows, booked,
                                   lambda _p, _s: f"{name} is unavailable", closed=(record,))
    emails = _item_emails(staff, rows0, rows_final, items, rooms)
    words = head + (f" ({'; '.join(notes)})" if notes else "")
    said = _items_brief(items) + ([f"{len(left)} slot{'s' if len(left) > 1 else ''} of your hours left open"]
                                  if left else [])
    brief = head + (f" Nothing is booked on {name} then." if not hit else
                    (" " + "; ".join(said) + "." if said else " The staff on it move to other work."))
    if not hit:
        words += f" Nothing is booked or scheduled on {name} then; nothing else changes."
    if left:
        words += " Left open: " + "; ".join(left) + "."
    if changes:
        words += " Changes: " + "; ".join(changes) + "."
    words += _items_words(items, "Needs a new time")
    return {"status": "ready", "kind": "absence", "words": words, "brief": brief, "changes": changes,
            "uncovered": items, "left_open": left, "emails": emails, "_base": {"request": request, "result": {**result, "schedule": rows}},
            "_expect": str(sched["id"]), "_record": record, "_left": fixed}


def _why_uncovered(sched_like: Dict[str, Any], slot: Dict[str, Any], rows, rules) -> str:
    from app.scheduling.problem import parse
    slots, assign = P.base({"request": sched_like["request"], "result": {"schedule": rows}})
    start, end = datetime.fromisoformat(slot["start"]), datetime.fromisoformat(slot["end"])
    try:
        p = parse(P.request_with(sched_like["request"], slots, slot, rules), internal=True)
    except OperationError:
        return "nobody can take it"
    _, none = P.staffings(p, slot["id"], P.busy_people(slots, assign, start, end) | P.away(rules, start, end))
    return none or "the rules leave nobody who can take it"


PROPOSE = {"add": propose_add, "move": propose_move, "cancel": propose_cancel, "absence": propose_absence,
           "setup": propose_setup}


# -- endpoints -------------------------------------------------------------------------------------------------
def _interpret(ctx: Dict[str, Any], text: str, answers: List[Dict[str, str]], bid: Optional[uuid.UUID] = None,
               **kw) -> Dict[str, Any]:
    from app.scheduling import translate as T
    if not T.enabled():
        raise AppError(503, "translator_not_configured", "the plain-English requests aren't set up on this server")
    if bid is not None:
        ai_call(bid)
    try:
        return C.interpret(ctx, text, answers, **kw)
    except T.TranslatorUnavailable as exc:
        raise AppError(503, "translator_unavailable", str(exc)) from None


def run_plan(bid: uuid.UUID, conversation: List[str], so_far: Optional[Dict[str, Any]] = None, *,
             ctx: Optional[Dict[str, Any]] = None, setup=None, count: bool = True):
    """The conversation (oldest first, the new message last) -> (interpretation, proposal): the model's one complete
    plan (plan.py), checked against the business, then worked out like any request (the rules said are read by the
    rules translator; nothing changes before YES)."""
    from app.enduser import plan as PL
    from app.scheduling import translate as T
    if not T.enabled():
        raise AppError(503, "translator_not_configured", "the plain-English requests aren't set up on this server")
    setup = setup or A._setup_all(bid)
    ctx = ctx or context(bid, setup)
    if count:
        ai_call(bid)
    try:
        interp = PL.interpret(ctx, conversation, so_far)
    except T.TranslatorUnavailable as exc:
        raise AppError(503, "translator_unavailable", str(exc)) from None
    text = interp["request"].get("text") or ""
    return _propose(bid, setup, ctx, interp, text, [])


def _view(pid: uuid.UUID, interp: Dict[str, Any], prop: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"proposal_id": str(pid), "kind": interp["request"].get("kind")}
    if interp["status"] != "ready" or prop is None:
        out.update({"status": interp["status"], "questions": interp.get("questions", []),
                    **({"message": interp["message"]} if interp.get("message") else {})})
        return out

    def clean(x):
        if isinstance(x, dict):
            return {k: clean(v) for k, v in x.items() if not k.startswith("_") and k not in ("staff_refs", "schedule_id")}
        if isinstance(x, list):
            return [clean(v) for v in x]
        return x
    out.update(clean(prop))
    if prop.get("emails") is not None:
        out["emails_words"] = email_words(prop["emails"])
        out["words"] = prop["words"] + " " + out["emails_words"]
        if out.get("summary"):
            out["summary"] += " " + emails_brief(prop["emails"])
    return out


def _run(bid: uuid.UUID, text: str, answers: List[Dict[str, str]], ctx: Optional[Dict[str, Any]] = None,
         history: Optional[List[str]] = None, then=None, seen: Optional[Dict[str, Any]] = None, count: bool = True,
         kind: Optional[str] = None):
    """The request in `text` (with its answers) -> (context, interpretation, proposal). In a thread (thread.py):
    `history` is the conversation so far, `then` decides from the model's reading which words the checks read
    (the open request's plus this message, or this message alone), and `seen` gets them. `count`: False for a
    second try of the same message (it counts once against the daily limit)."""
    setup = A._setup_all(bid)
    ctx = ctx or context(bid, setup)
    seen = seen if seen is not None else {}

    def read(raw):
        got = then(raw)
        seen.update(text=got[0], answers=got[1], follow=got[2] if len(got) > 2 else {})
        return got
    interp = _interpret(ctx, text, answers, bid if count else None, **({"history": history, "then": read} if then else {}),
                        **({"kind": kind} if kind else {}))
    if "answers" in (seen.get("follow") or {}):          # the thread's earlier answers that were used (chat.fill)
        seen["answers"] = seen["follow"]["answers"]
    text, answers = seen.get("text", text), seen.get("answers", answers)
    interp, prop = _propose(bid, setup, ctx, interp, text, answers)
    return ctx, interp, prop


def _propose(bid: uuid.UUID, setup, ctx: Dict[str, Any], interp: Dict[str, Any], text: str,
             answers: List[Dict[str, str]]):
    """A request read (by the model, or made by Cognex itself, e.g. a week's tested fix) -> (interpretation,
    proposal): what it adds to the business first, then the request worked out as if that existed."""
    prop = None
    if interp["status"] == "ready" and interp["request"].get("also_rules"):
        interp = _with_rules(bid, setup, interp, answers)
    if interp["status"] == "ready" and interp["request"].get("kind") == "rule":
        adds = _adds(interp["request"])
        interp = _rule_request(bid, _pending(bid, setup, {"setup": adds})[1] if adds else setup, interp,
                               C.with_aliases(text, interp["request"].get("aliases")), answers)
        if adds and interp["status"] == "ready":        # the people added for it come first
            interp = {**interp, "request": {**interp["request"], "setup": adds + interp["request"]["setup"]}}
    if interp["status"] == "ready":
        ops, setup2, req = _pending(bid, setup, interp["request"])
        ops = [{**o, "words": rule_words(bid, o["rules_was"], o["rules"], setup2) + o["words"]}
               if o["op"] == "rules" and not o.get("same") else o for o in ops]
        req = {**req, "setup": ops} if ops else req
        new = next((o for o in ops if o["op"] == "rules"), None) if req["kind"] in WITH_RULES else None
        token = _NEW_RULES.set({"op": new, "saved": None}) if new is not None else None
        try:
            prop = PROPOSE[req["kind"]](bid, setup2, ctx, req)
        finally:
            if token is not None:
                _NEW_RULES.reset(token)
        brief = [] if prop is None else [prop.get("brief") or _first(prop.get("words") or "")]
        if prop is not None and req.get("_rules_note"):
            prop = {**prop, "words": (prop.get("words") or "") + " " + req["_rules_note"]}
            brief.append(req["_rules_note"])
        if new is not None and prop is not None and prop.get("status") == "ready":
            more = _other_weeks(bid, prop)
            prop = {**prop, "words": prop["words"] + more, **({"_apply_future": True} if more else {})}
            brief.append(more.strip())
        if ops and prop is not None and prop.get("status") == "cant" and (
                all(o["op"] == "rules" for o in ops) or any(o["op"] in MORE for o in ops)):
            prop = {**prop, "setup": [], "_setup": ops}  # the refusal names the rules itself
        elif ops and prop is not None:                   # what the business gains comes first, then the request
            said = setup_words(ops, setup[1])
            prop = {**prop, "setup": said, "_setup": ops, "words": " ".join(said + ([prop["words"]] if prop.get("words")
                                                                                       else []))}
        if prop is not None and prop.get("status") == "ready":
            prop = {**prop, "summary": summary(ops, setup[1], brief, req["kind"])}
    return interp, prop


# -- the short summary a proposal is shown as (the owner asks for the details) ---------------------------------
SUMMARY_MAX = 300           # with " Nobody is emailed." / "YES?" it stays a text message (thread.SMS_MAX 320)


def _first(words: str, n: int = 200) -> str:
    """The first sentences of a request's words, at most `n` characters."""
    out = ""
    for sent in re.split(r"(?<=[.!?])\s+", words.strip()):
        if out and len(out) + len(sent) + 1 > n:
            break
        out = (out + " " + sent).strip()
    return out                                  # a first sentence longer than n is kept whole, never cut


def _plural(role: str) -> str:
    return role if role.endswith("s") else role[:-1] + "ies" if re.search(r"[^aeiou]y$", role) else role + "s"


def _plural_words(words: str) -> str:
    """"advanced lesson" -> "advanced lessons" (the last word)."""
    head, _, last = words.rpartition(" ")
    return (head + " " if head else "") + _plural(last)


def _staff_brief(ops: List[Dict[str, Any]]) -> str:
    """"Add Tom (dentist), Lisa, Sarah and Mia (hygienists)": new staff grouped by what they do."""
    groups: Dict[Tuple[str, ...], List[str]] = {}
    for o in ops:
        if o["op"] == "add_staff":
            groups.setdefault(tuple(o.get("skills") or []), []).append(o["name"])
    if not groups:
        return ""
    return "Add " + ", ".join(C._and(names) + (f" ({', '.join(_plural(r) if len(names) > 1 else r for r in roles)})"
                                               if roles else "") for roles, names in groups.items()) + "."


def _rules_brief(o: Dict[str, Any], short: bool) -> List[str]:
    lines = [w for w in o["words"] if w.startswith(("Add the rule", "Remove the rule"))]
    new = len([r for r in o["rules"] if r not in o["rules_was"]])
    gone = len([r for r in o["rules_was"] if r not in o["rules"]])
    if lines and not short and len(lines) <= 2 and sum(map(len, lines)) <= 140:
        return lines
    out = []
    if new:
        out.append(f"Add {new} rule{'s' if new > 1 else ''}")
    if gone:
        out.append(f"remove {gone}" if new else f"Remove {gone} rule{'s' if gone > 1 else ''}")
    return [" and ".join(out) + "."] if out else []


def summary(ops: List[Dict[str, Any]], staff, brief: List[str], kind: str) -> str:
    """What a proposal does, in a few plain lines (2-4, under SUMMARY_MAX characters): what is added (grouped),
    the rules as a count when there are several, the request itself, what can't be kept with its reason; the
    full words are the details."""
    known = {x for p in staff for x in p.get("skills") or []}
    rules = [o for o in ops if o["op"] == "rules" and not o.get("same")]

    def build(short: bool, counted: bool = False, spare: bool = False) -> str:
        parts = [_staff_brief(ops)]
        for o in ops:
            if o["op"] == "edit_staff":
                parts += _edit_words(o, known)
            elif o["op"] in MORE:
                parts.append(more_words(o) or "")
            elif o["op"] == "hours":
                parts += o["words"][:1]
        for o in rules:
            parts += _rules_brief(o, short or counted)
            parts += [ALREADY] if o.get("already") and not spare else []
        req = [b for b in brief if b]
        if req and (kind != "setup" or not ops):
            parts.append(_first(req[0], 90) if short else req[0])
        parts += req[1:] if not spare else req[1:2]
        parts += [cant_line(o.get("cant") or []) for o in rules]
        return " ".join(p.strip() for p in parts if p and p.strip())
    out = build(False)
    if len(out) > SUMMARY_MAX:                   # first the rules as a count, then everything shorter, then only
        out = build(False, True)                 # the essentials: whole sentences, never cut
    if len(out) > SUMMARY_MAX:
        out = build(True)
    if len(out) > SUMMARY_MAX:
        out = build(True, spare=True)
    return out


def emails_brief(emails: List[Dict[str, str]]) -> str:
    n = len({e["email"] for e in emails})
    return "Nobody is emailed." if not n else f"{n} {'person is' if n == 1 else 'people are'} emailed."


def _with_rules(bid: uuid.UUID, setup, interp: Dict[str, Any], answers: List[Dict[str, str]]) -> Dict[str, Any]:
    """A request with rules said along with it ("Tom is sick tomorrow. Rules to respect: ..."): the rules
    translator reads those (its questions asked here, with the request's), and they become a rules op of the
    request, which is then worked out with them (absence, cancel) or previewed with its own changes (setup). With
    a booking or a move they are not kept, and the proposal says so: send them on their own."""
    req = dict(interp["request"])
    said = req.pop("also_rules")
    if req["kind"] not in WITH_RULES + ("setup",):
        req["_rules_note"] = (f"The rules in your message weren't added with this "
                              f"{_KIND_WORD.get(req['kind'], 'request')}: send them as a message of their own.")
        return {**interp, "request": req}
    adds = _adds(req)                       # the people and things added with the request: the rules may name them
    got = _rule_request(bid, _pending(bid, setup, {"setup": adds})[1] if adds else setup,
                        {**interp, "request": {"kind": "rule"}}, C.with_aliases(said, req.get("aliases")), answers)
    if got["status"] == "needs_answers":
        return {**interp, "status": "needs_answers", "request": req, "questions": got["questions"]}
    if got["status"] != "ready":
        req["_rules_note"] = (got["message"] if got.get("cant") else
                              "The rules in your message are already in place." if got.get("not_rules") == [] else
                              "The rules in your message: " + got["message"].removeprefix("Nothing to change: "))
        return {**interp, "request": req}
    op = got["request"]["setup"][0]
    return {**interp, "request": {**req, "setup": list(req.get("setup") or []) + [op]}}


_KIND_WORD = {"add": "booking", "move": "move"}


def _adds(req: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [o for o in req.get("setup") or [] if o["op"] == "add_staff" or
            (o["op"] == "add_resource" and o.get("with_request"))]


def _other_weeks(bid: uuid.UUID, prop: Dict[str, Any]) -> str:
    """The published weeks a rules change with a request doesn't touch: YES brings them up to the new rules too
    (`_apply_later`, after the request's own week; a week that can't take them is listed in needs-you)."""
    today = P.now_local(_db(store.business, bid)["time_zone"]).date()
    others = [w for w in _db(store.published_schedules, bid, today) if str(w) != prop.get("_expect")]
    if not others:
        return ""
    n = len(others)
    return f" The new rules also apply to your {n} other week{'s' if n > 1 else ''}."


def confirm_proposal(bid: uuid.UUID, pid: uuid.UUID, option: int = 0,
                     choices: Optional[Dict[str, Union[int, str]]] = None) -> Dict[str, Any]:
    """Confirms a chat proposal (a YES in the thread, and the automations through the very same path). What it adds to the
    business (a new staff member) is created first, exactly as previewed; if the request itself then fails,
    that is undone, so nothing is half done."""
    choices = choices or {}
    p = _db(store.proposal, bid, pid, "chat")
    if p is None:
        raise AppError(404, "not_found", "no such request (it may be used or expired)")
    interp, prop = p["result"]["interpret"], p["result"]["proposal"]
    if interp["status"] != "ready" or prop is None:
        raise AppError(409, "needs_answers", "answer the questions first")
    if prop["status"] != "ready":
        raise AppError(409, "nothing_to_confirm", prop.get("words") or "nothing fits")
    new = next((o for o in prop.get("_setup") or [] if o["op"] == "rules"), None) \
        if prop["kind"] in WITH_RULES else None
    if new is not None:
        rs = _db(store.rule_set, bid)
        if (rs["rules"] if rs else []) != new["rules_was"]:
            raise AppError(409, "changed", "your rules changed since this was proposed; nothing was done, ask again")
    created = _apply_setup(bid, prop.get("_setup") or [])
    try:
        service = _save_service(bid, prop)
    except BaseException:
        _undo_setup(bid, created)
        raise
    token = _NEW_RULES.set({"op": new, "saved": None}) if new is not None else None
    if token is None and service is not None and service[2] is not None:   # the week booked follows the rules the
        token = _NEW_RULES.set({"op": {"rules": service[2]["rules"]}, "saved": service[2]})   # new service brought
    try:
        if prop["kind"] == "setup":
            out: Dict[str, Any] = _confirm_setup(bid, p, prop)
        else:
            out = _confirm(bid, p, prop, option, choices)
            held = _NEW_RULES.get()
            if held is not None and held["saved"] is None:   # nothing published to repair: the rules alone
                held["saved"] = _db(store.save_rule_set, bid, new["rules"], new.get("text") or None)
    except BaseException:
        _unsave_service(bid, service)
        _undo_setup(bid, created)
        raise
    finally:
        if token is not None:
            _NEW_RULES.reset(token)
    if prop.get("_apply_future"):                    # the other published weeks follow the new rules too
        _apply_later(bid)
    if created:
        said = [w for w in prop.get("setup") or [] if w not in (out.get("words") or "")]   # said once
        out = {**out, "created": [{"kind": "resource" if s.get("_kind") == "rooms" else "staff", "id": str(s["id"]),
                                   "name": s["name"], "ref": s["ref"]}
                                  for s in created],
               "words": " ".join(said + ([out["words"]] if out.get("words") else []))}
    return out


def _confirm_setup(bid: uuid.UUID, p: Dict[str, Any], prop: Dict[str, Any]) -> Dict[str, Any]:
    """A change to the business on its own: the staff record changed exactly as previewed (409 changed if it is
    no longer as it was), each week whose work moves saved and published (the staff told), the rest of the weeks
    given the new role, and a new name or email on their shift events at once."""
    from app.enduser import api
    edits = [o for o in prop.get("_setup") or [] if o["op"] == "edit_staff"]
    hours_ops = [o for o in prop.get("_setup") or [] if o["op"] == "hours"]
    rules_ops = [o for o in prop.get("_setup") or [] if o["op"] == "rules"]
    staff = _db(store.list_items, "staff", bid)
    rooms = _db(store.list_items, "rooms", bid)
    rs = _db(store.rule_set, bid)
    for o in hours_ops:
        if hours_refs(_db(store.hours, bid), rooms) != o["hours_was"]:
            raise AppError(409, "changed", "your hours changed since this was proposed; nothing was done, ask again")
        if o["roles"] and (str(rs["id"]) if rs else None) != prop.get("_rules_was"):
            raise AppError(409, "changed", "your rules changed since this was proposed; nothing was done, ask again")
    for o in rules_ops:
        if (rs["rules"] if rs else []) != o["rules_was"]:
            raise AppError(409, "changed", "your rules changed since this was proposed; nothing was done, ask again")
    for o in edits:
        s = next((x for x in staff if x["ref"] == o["staff"]), None)
        if s is None or any((s.get(k) or None) != (o["was"].get(k) or None) for k in ("name", "email")) or \
                sorted(s.get("skills") or []) != sorted(o["was"]["skills"]):
            raise AppError(409, "changed", f"{o['was']['name']} changed since this was proposed; nothing was done, "
                                           "ask again")
    confirm_more(bid, prop, None, check=True)
    weeks = prop.get("_weeks") or []
    for w in weeks:
        cur = _db(store.latest_schedule, bid, _d(w["from"]), True)
        if cur is None or str(cur["id"]) != w["schedule_id"]:
            raise AppError(409, "changed", "the schedule changed since this was proposed; nothing was done, ask again")
    if weeks and _db(store.publishing, bid):
        raise AppError(409, "busy", "the calendars are being updated; try again in a moment")
    if not _db(store.use_proposal, bid, p["id"]):
        raise AppError(409, "used", "this request was already confirmed")
    today = P.now_local(_db(store.business, bid)["time_zone"]).date()
    for o in hours_ops:
        _db(store.set_hours, bid, S.check_hours(hours_ids(o["hours"], rooms), {r["id"] for r in rooms}))
        if o["roles"] or any((o.get("roles_by_type") or {}).values()):
            cur = _db(store.rule_set, bid)
            have = cur["rules"] if cur else []
            _db(store.save_rule_set, bid, have + _service_rules([o], have),
                " ".join(f"{t}: done by " + " and ".join(r)
                         for t, r in (o.get("roles_by_type") or {o["type"]: o["roles"]}).items() if r))
    new_rs = None
    for o in rules_ops:
        new_rs = _db(store.save_rule_set, bid, o["rules"], o.get("text") or None)
    republish = confirm_more(bid, prop, today)
    for o in edits:
        s = next(x for x in staff if x["ref"] == o["staff"])
        fields = {k: o[k] for k in ("name", "email", "skills") if k in o}
        _db(store.update_item, "staff", bid, _id(str(s["id"])), fields)
        if "skills" in o or "name" in o:
            _db(store.update_person_in_schedules, bid, {"id": o["staff"], **{k: o[k] for k in ("name", "skills")
                                                                             if k in o}}, today)
        republish = republish or "name" in o or "email" in o
    jobs = []
    for i, w in enumerate(weeks):
        if i:
            _wait_free(bid)
        old = _db(store.schedule, bid, _id(w["schedule_id"])) or {}
        rid = w["rule_set_id"] if "rule_set_id" in w else old.get("rule_set_id")
        if rid == "new":
            rid = str(new_rs["id"]) if new_rs else None
        sid = _db(store.save_schedule, bid, w["from"], old["to"], rid, "draft", w["request"], w["result"])
        jobs.append(_db(publish.start, bid, sid, "repair"))
    if republish:
        api._republish_now(bid)                      # their shift events: the new name or address at once
    if prop.get("_rebuild"):
        _apply_later(bid)                            # the weeks without bookings: rebuilt quietly
    return {"scheduled": bool(weeks), "job_ids": [str(j) for j in jobs if j], "changes": prop.get("changes", []),
            "words": "", "emails": prop["emails"], "emails_words": email_words(prop["emails"])}


def _apply_later(bid: uuid.UUID) -> None:
    """"Apply to future weeks" in the background once the calendars are free (the weeks just repaired are then up
    to date, so only the weeks without bookings are rebuilt); GET /future shows it running."""
    import threading
    from app.enduser import horizon as H
    from app.enduser import horizon_api as HA
    with HA._lock:
        HA._applying.add(bid)

    def go() -> None:
        try:
            _wait_free(bid)
            H.apply_future(bid)
        except Exception:  # noqa: BLE001 - the weeks stay listed in needs-you as following the old hours
            log.exception("applying new hours to future weeks failed")
        finally:
            with HA._lock:
                HA._applying.discard(bid)
    threading.Thread(target=go, daemon=True, name=f"apply-hours-{bid}").start()


def _wait_free(bid: uuid.UUID, seconds: int = 300) -> None:
    import time
    end = time.monotonic() + seconds
    while _db(store.publishing, bid) and time.monotonic() < end:
        time.sleep(1)


def _confirm(bid: uuid.UUID, p: Dict[str, Any], prop: Dict[str, Any], option: int,
             choices: Dict[str, Union[int, str]]) -> Dict[str, Any]:
    kind = prop["kind"]
    setup = A._setup_all(bid)
    if kind in ("add", "move"):
        opts = prop["options"]
        if option >= len(opts):
            raise AppError(400, "invalid_input", f"option must be 0-{len(opts) - 1}")
        o = opts[option]
        if kind == "add":
            a = {"id": str(uuid.uuid4()), "type": prop["_type"], "customers": prop["_customers"], "status": "booked",
                 "source": "chat"}
            remove: Set[str] = set()
        else:
            a = dict(prop["_appointment"])
            remove = {S.slot_id(a["id"])} if prop.get("_in_home") else set()
        room = o["room_id"]
        if str(room).startswith("new:"):                 # a resource this YES created: its real id
            room = next(r["id"] for r in setup[2] if r["ref"] == str(room)[4:])
        a.update({"start": o["start"], "end": o["end"], "room_id": room})
        done = commit(bid, setup, p["id"], day=o["start"], remove=remove, add=[(a, o["staff_refs"])], saves=[a])
        return {**_public(done), "appointment": done["saved"][0], "words": o["words"], "emails": o["emails"],
                "emails_words": email_words(o["emails"])}
    if kind == "cancel":
        a = {**prop["_appointment"], "status": "cancelled"}
        if prop.get("_base") is None:
            if not _db(store.use_proposal, bid, p["id"]):
                raise AppError(409, "used", "this request was already confirmed")
            return {"appointment": _db(store.save_appointment, bid, a), "scheduled": False, "emails": prop["emails"],
                    "emails_words": email_words(prop["emails"])}
        done = commit(bid, setup, p["id"], day=a["start"], base=prop["_base"], expect=prop["_expect"], saves=[a])
        from app.enduser import automations
        automations.freed(bid, prop["_appointment"], "cancelled")     # the waiting-list rule may offer the slot
        return {**_public(done), "appointment": done["saved"][0], "emails": prop["emails"],
                "emails_words": email_words(prop["emails"])}
    # absence (staff or a resource)
    record = prop.get("_record") or {"id": prop["_rule"]["id"], "kind": AB.STAFF,          # proposed before
                                     "resource": prop["_rule"]["person"], "from": prop["_rule"]["from"],
                                     "to": prop["_rule"]["to"]}
    items = prop.get("uncovered", [])
    missing = [f"{it['ref']} ({it['words']})" for it in items if it["ref"] not in choices]
    if missing:
        raise AppError(400, "choose", "for each slot that can't be covered, choose a new time (0-2) or \"cancel\" "
                                      "(an appointment), or \"leave_open\" (a slot of your hours): " + "; ".join(missing))
    adds, saves, customers, left = [], [], [], list(prop.get("_left") or [])
    for it in items:
        c = choices[it["ref"]]
        if it.get("shift"):
            if c not in ("leave_open", "cancel"):
                raise AppError(400, "invalid_input", f"{it['ref']}: a slot of your hours can only be \"leave_open\"")
            left.append(it["_slot"])
            continue
        a = dict(it["_appointment"])
        if c == "cancel":
            saves.append({**a, "status": "cancelled"})
            customers += [(x, "cancellation") for x in a["customers"]]
            continue
        if not isinstance(c, int) or not 0 <= c < len(it["options"]):
            raise AppError(400, "invalid_input", f"{it['ref']}: choose " +
                           (f"0-{len(it['options']) - 1} or " if it["options"] else "") + "\"cancel\"")
        o = it["options"][c]
        a.update({"start": o["start"], "end": o["end"], "room_id": o["room_id"]})
        adds.append((a, o["staff_refs"]))
        saves.append(a)
        if _seen_change(it["_appointment"], o, setup[2]):
            customers += [(x, "update: new time") for x in a["customers"]]
    done = commit(bid, setup, p["id"], day=record["from"], base=prop["_base"], expect=prop["_expect"],
                  add=adds, saves=saves, new_absence=record)
    _db(store.save_absence, bid, record, left)             # the record; what was left open comes back with it
    staff = setup[1]
    emails = _emails(staff, done["touched"], customers)
    head = prop["words"].split(" Changes:")[0].split(" Left open:")[0].split(" Needs a new time:")[0]
    chosen = [f"{it['words']}: " + ("cancelled" if choices[it["ref"]] == "cancel" else "left open" if it.get("shift")
                                   else f"moved to {it['options'][choices[it['ref']]]['words']}") for it in items]
    words = " ".join([head] + ([f"Changes: {'; '.join(prop['changes'])}."] if prop.get("changes") else []) +
                     ([f"{'; '.join(chosen)}."] if chosen else []))
    return {**_public(done), "words": words, "emails": emails, "emails_words": email_words(emails)}


def _public(done: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in done.items() if k not in ("saved", "touched")}


def commit(bid: uuid.UUID, setup, pid: Optional[uuid.UUID], *, day: str, base: Optional[Dict[str, Any]] = None,
           expect: Optional[str] = None, remove: Set[str] = frozenset(), add=(), saves=(),
           new_absence: Optional[Dict[str, Any]] = None, skip_absence: Optional[str] = None) -> Dict[str, Any]:
    """Saves one change to the published schedule covering `day` and publishes it in repair mode. `base` (the
    repaired request + result a proposal holds) is used only if that schedule is still the one published
    (`expect`); `remove` takes slots out; `add` puts in appointments with their staff, each checked against the
    schedule as it is now (people busy or away, the room taken or unavailable, every rule). `new_absence`: an
    absence record being added; `skip_absence`: the id of one being removed."""
    from app.scheduling import check as checker
    from app.scheduling.problem import parse
    business, staff, rooms, hours = setup
    cur = _db(store.latest_schedule, bid, _d(day), True)
    if cur is None:
        raise AppError(409, "changed", "that day's schedule is no longer published; ask again")
    if expect and str(cur["id"]) != expect:
        raise AppError(409, "changed", "the schedule changed since this was proposed; ask again")
    if _db(store.publishing, bid):
        raise AppError(409, "busy", "the calendars are being updated; try again in a moment")
    breq, bres = (base["request"], base["result"]) if base else (cur["request"], cur["result"])
    req_slots = [s for s in breq.get("slots", []) if s["id"] not in remove]
    rows = [r for r in bres.get("schedule", []) if r["slot"] not in remove]
    slots, assign = P.base({"request": {**breq, "slots": req_slots}, "result": {"schedule": rows}})
    probe = {**breq, "slots": req_slots + [S.appointment_slots([a], rooms)[0] for a, _ in add]}
    staff_away = new_absence is not None and new_absence["kind"] == AB.STAFF
    rules = _rules(bid, cur, probe, hours, rooms, (AB.rule(new_absence),) if staff_away else (),
                   {skip_absence} if skip_absence else frozenset())
    shut = [c for c in AB.closures(bid, cur) if c["id"] != skip_absence] + \
        ([new_absence] if new_absence is not None and not staff_away else [])
    new_slots = []
    for a, people in add:
        slot = S.appointment_slots([a], rooms)[0]
        start, end = datetime.fromisoformat(slot["start"]), datetime.fromisoformat(slot["end"])
        clash = set(people) & (P.busy_people(slots, assign, start, end) | P.away(rules, start, end))
        room_taken = any(x.get("resource") == slot.get("resource") and (assign.get(x["id"]) or x.get("required", True))
                         and datetime.fromisoformat(x["start"]) < end and start < datetime.fromisoformat(x["end"])
                         for x in slots) or AB.closed(shut, slot.get("resource"), start, end) is not None
        if clash or room_taken:
            raise AppError(409, "taken", f"{P._fmt(start)} no longer fits the schedule as it is now (or two of the "
                                         "chosen times clash); ask again")
        slots.append(slot)
        assign[slot["id"]] = list(people)
        new_slots.append(slot)
    if slots:
        p = parse({"people": breq["people"], "resources": breq.get("resources", []), "slots": slots, "rules": rules,
                   **({"group_label": breq["group_label"]} if breq.get("group_label") else {})}, internal=True)
        rep = checker.check(p, assign)
    else:                                     # no slot left (the week's only booking cancelled): nothing to check
        rep = {"violations": [], "rules_met": [], "soft_score": 0}
    if rep["violations"]:
        raise AppError(409, "taken", "that no longer keeps every rule with the schedule as it is now; ask again")
    if pid is not None and not _db(store.use_proposal, bid, pid):
        raise AppError(409, "used", "this request was already confirmed")
    rid = cur["rule_set_id"]
    new = _NEW_RULES.get()
    if new is not None:                                   # the rules said with the request: this week follows them
        if new.get("saved") is None:
            new["saved"] = _db(store.save_rule_set, bid, new["op"]["rules"], new["op"].get("text") or None)
        rid = new["saved"]["id"]
    saved = [_db(store.save_appointment, bid, a) for a in saves]
    new_rows = rows + [r for s in new_slots for r in P.rows_for(p, s["id"], assign[s["id"]])]
    new_rows.sort(key=lambda x: (x["start"], x["slot"], x["person"]))
    names = {s["ref"]: s["name"] for s in staff}
    old_rows = cur["result"].get("schedule", [])
    changes = _diff_words(old_rows, new_rows, names, set(), rooms)
    request = {**breq, "slots": req_slots + new_slots, "rules": rules}
    result = {**bres, "schedule": new_rows, "changes": [{"words": w} for w in changes],
              "rules_met": rep["rules_met"], "soft_score": rep["soft_score"]}
    sid = _db(store.save_schedule, bid, cur["from"], cur["to"], rid, "draft", request, result)
    jid = _db(publish.start, bid, sid, "repair")
    return {"scheduled": True, "schedule_id": str(sid), "job_id": str(jid) if jid else None, "changes": changes,
            "saved": saved, "touched": sorted(_touched(old_rows, new_rows))}


# -- absences: list and take back ("Hana is back") -------------------------------------------------------------
def _absences(bid: uuid.UUID, names: Dict[Tuple[str, str], str]) -> List[Dict[str, Any]]:
    business = _db(store.business, bid)
    today = P.now_local(business["time_zone"]).date()
    out = []
    for a in _db(store.absences, bid, today, None):
        f, t = datetime.fromisoformat(a["from"]), datetime.fromisoformat(a["to"])
        who = names.get((a["kind"], a["resource"]), a["resource"])
        out.append({"id": a["id"], "kind": a["kind"], "name": who, "person": who, "from": a["from"], "to": a["to"],
                    "words": f"{who} is {'out' if a['kind'] == AB.STAFF else 'unavailable'} {P._fmt(f)} to {P._fmt(t)}",
                    "left_open": [f"{P._fmt(datetime.fromisoformat(x['start']))} {x.get('type') or 'slot'}"
                                  for x in a["left_open"]], "_record": a})
    return out


@router.get("/absences")
def list_absences(who: Dict[str, Any] = Depends(signed_in)):
    """Absences from today on (staff away, resources unavailable), with the slots of the hours left open because
    of them."""
    return {"absences": [{k: v for k, v in a.items() if not k.startswith("_")}
                         for a in _absences(who["business_id"], _away_names(who["business_id"]))]}


def _away_names(bid: uuid.UUID) -> Dict[Tuple[str, str], str]:
    return {**{(AB.STAFF, s["ref"]): s["name"] for s in _db(store.list_items, "staff", bid)},
            **{(AB.RESOURCE, r["ref"]): r["name"] for r in _db(store.list_items, "rooms", bid)}}


@router.delete("/absences/{absence_id}")
def delete_absence(absence_id: str, who: Dict[str, Any] = Depends(signed_in)):
    """The person is back, or the resource usable again: the schedule is repaired without the absence (the
    fewest changes; nobody is moved back automatically), the slots of the hours left open because of it come back
    and are staffed, and it is published; the staff whose shifts change are emailed."""
    return remove_absence(who["business_id"], absence_id)


def remove_absence(bid: uuid.UUID, absence_id: str) -> Dict[str, Any]:
    """The route, and an automation's undo."""
    setup = A._setup_all(bid)
    business, staff, rooms, hours = setup
    found = next((a["_record"] for a in _absences(bid, {}) if a["id"] == absence_id), None)
    if found is None:
        raise AppError(404, "not_found", "no such absence")
    sched = _db(store.latest_schedule, bid, _d(found["from"]), True)
    if sched is None:                               # nothing published for those days: just forget it
        _db(store.delete_absence, bid, absence_id)
        return {"removed": absence_id, "scheduled": False, "reopened": 0, "emails": [],
                "emails_words": email_words([])}
    rules = _rules(bid, sched, sched["request"], hours, rooms)
    keep = [r for r in rules if r.get("id") != absence_id]
    req0 = sched["request"]
    if found["left_open"] and req0.get("slot_templates"):   # dated slots, so that day's slot can come back alone
        from app.scheduling.problem import with_templates
        req0 = {k: v for k, v in req0.items() if k != "slot_templates"}
        req0["slots"] = [dict(x) for x in with_templates(sched["request"], allow_empty=True)]
    have = {AB.slot_key(x) for x in req0.get("slots", [])}
    back = [x for x in found["left_open"] if AB.slot_key(x) not in have]
    changes = ([{"remove_rule": absence_id}] if found["kind"] == AB.STAFF else []) + [{"add_slot": x} for x in back]
    if not changes:                                 # a resource with nothing left open: only the record goes
        _db(store.delete_absence, bid, absence_id)
        return {"removed": absence_id, "scheduled": False, "reopened": 0, "emails": [],
                "emails_words": email_words([])}
    result = _repair({**req0, "rules": rules}, sched["result"].get("schedule", []), changes, rules)
    if result.get("status") == "conflict":
        c = result.get("conflicts") or {}
        raise AppError(409, "does_not_fit", "the slots left open can't be staffed again: " +
                       "; ".join(S.say(bid, c.get("words", []))))
    base = {"request": {**req0, "rules": keep, "slots": list(req0.get("slots", [])) + back}, "result": result}
    done = commit(bid, setup, None, day=found["from"], base=base, expect=str(sched["id"]), skip_absence=absence_id)
    _db(store.delete_absence, bid, absence_id)
    emails = _emails(staff, set(done["touched"]), [])
    return {**_public(done), "removed": absence_id, "emails": emails,
            "emails_words": email_words(emails), "reopened": len(back)}


# -- resources, customers and removals (phase T3) ----------------------------------------------------------------
REMOVALS = ("remove_staff", "remove_resource", "remove_service")
MORE = ("add_resource", "edit_resource", "edit_customer") + REMOVALS


def _without(rules: List[Dict[str, Any]], ref: Optional[str] = None, t: Optional[str] = None) -> List[Dict[str, Any]]:
    """The rules once a staff member or resource (`ref`) or a service (`t`) is gone: a rule about it is dropped; a
    list it is one of keeps the others ("the trainee is always with Dr. Patel or Dr. Kim" without Dr. Kim: "... with
    Dr. Patel"), unless too few are left ("never together" needs two)."""
    out = []
    for r in rules:
        if t is not None and r.get("slot_type") == t:
            continue
        if ref is None:
            out.append(r)
            continue
        new, drop = {}, False
        for k, v in r.items():
            if k != "id" and v == ref:
                drop = True
            elif isinstance(v, list) and ref in v:
                left = [x for x in v if x != ref]
                drop = drop or len(left) < (2 if k == "people" else 1)
                new[k] = left
            else:
                new[k] = v
        if not drop:
            out.append(new)
    return out


def _removal_ops(bid: uuid.UUID, setup, op: Dict[str, Any]) -> List[Dict[str, Any]]:
    """What a removal changes besides the record: the hours without it (a resource out of every service's rooms,
    its fixed hours gone; a service's hours gone) and the rules without it, as the hours and rules ops the chat
    previews and confirms everywhere else."""
    business, staff, rooms, hours = setup
    out: List[Dict[str, Any]] = []
    name = op["was"]["name"] if "was" in op else op["type"]
    if op["op"] in ("remove_resource", "remove_service"):
        was = hours_refs(hours, rooms)
        if op["op"] == "remove_service":
            now = [h for h in was if h["type"] != op["type"]]
        else:
            now = []
            for h in was:
                if h.get("kind") == "bookable":
                    left = [x for x in h["room_ids"] if x != op["resource"]]
                    if left:
                        now.append({**h, "room_ids": left})
                elif h.get("room_id") != op["resource"]:
                    now.append(h)
        if now != was:
            said: List[str] = []
            if op["op"] == "remove_resource":
                named = [{"id": r["ref"], "name": r["name"]} for r in rooms]
                used = sorted({h["type"] for h in was if h.get("kind") == "bookable" and op["resource"] in h["room_ids"]})
                if used:
                    said.append(f"It is no longer used for {' and '.join(used)}.")
                ended = [h for h in was if h.get("kind") != "bookable" and h.get("room_id") == op["resource"]]
                if ended:
                    said.append("Its fixed hours end: " + "; ".join(f"{h['type']} {C.hours_words(h, named)}"
                                                                    for h in ended) + ".")
            out.append({"op": "hours", "type": op.get("type") or "", "hours_was": was, "hours": now, "roles": [],
                        "words": said, "head": f"Removing {name}" if op["op"] == "remove_resource" else f"No more {name}"})
    have = _rules_now(bid)
    new = _without(have, op.get("staff") or op.get("resource"), op.get("type"))
    if new != have:
        out.append({"op": "rules", "rules_was": have, "rules": new, "words": [], "text": f"{name} removed"})
    return out


def _leaves(bid: uuid.UUID, setup, ref: str, rules: Optional[List[Dict[str, Any]]]):
    """Someone leaving, in every week still running: their work from now on goes to others (repair, the person
    unavailable from now; the fewest changes), with the rules as they will be. -> (weeks, None) or (None, why)."""
    from app.scheduling.problem import with_templates
    business, staff, rooms, hours = setup
    now = P.now_local(business["time_zone"]).replace(tzinfo=None).isoformat(timespec="minutes")
    out = []
    for sched in _weeks(bid, now[:10]):
        rows = sched["result"].get("schedule", [])
        if not any(r["person"] == ref and r["start"] >= now for r in rows):
            continue
        started = {r["slot"] for r in rows if r["start"] < now}
        slots = [s for s in with_templates(sched["request"], allow_empty=True) if s["start"] >= now and s["id"] not in started]
        req = {k: v for k, v in sched["request"].items() if k != "slot_templates"}
        req["slots"] = slots
        own = sched if rules is None else {**sched, "rule_set_id": None, "request": {**sched["request"], "rules": rules}}
        week_rules = _rules(bid, own, req, hours, rooms)
        ahead = [r for r in rows if r["slot"] not in started and r["start"] >= now]
        end = (_d(sched["to"]) + timedelta(days=1)).isoformat() + "T00:00"
        res = _repair({**req, "rules": week_rules}, ahead,
                      [{"person_unavailable": {"person": ref, "from": now, "to": end}}], week_rules)
        if res.get("status") == "conflict":
            return None, (_d(sched["from"]), res)
        new_rows = sorted([r for r in rows if not (r["slot"] not in started and r["start"] >= now)] +
                          res.get("schedule", []), key=lambda x: (x["start"], x["slot"], x["person"]))
        out.append({"schedule_id": str(sched["id"]), "from": str(sched["from"]),
                    "request": {**sched["request"], "rules": week_rules} if rules is not None else sched["request"],
                    **({"rule_set_id": "new"} if rules is not None else {}),
                    "result": {**sched["result"], "schedule": new_rows,
                               "changes": [{"words": w} for w in S.say(bid, [c["words"] for c in res.get("changes", [])])]},
                    "touched": sorted(_touched(rows, new_rows))})
    return out, None


def _upcoming(bid: uuid.UUID, setup, keep) -> List[Dict[str, Any]]:
    business = setup[0]
    now = P.now_local(business["time_zone"]).replace(tzinfo=None)
    return [a for a in _db(store.appointments, bid, now.date(), None)
            if datetime.fromisoformat(a["start"]) >= now and keep(a)]


def _booking_list(appts: List[Dict[str, Any]], n: int = 4) -> str:
    out = "; ".join(f"{_cname(a['customers'][0]) if a.get('customers') else 'A'}'s {P._fmt(datetime.fromisoformat(a['start']))} "
                    f"{a['type']}" for a in appts[:n])
    return out + (f" and {len(appts) - n} more" if len(appts) > n else "")


def propose_more(bid: uuid.UUID, setup, ops: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The preview of a resource, customer or removal op (None: not one of those)."""
    business, staff, rooms, hours = setup
    o = next((x for x in ops if x["op"] in ("add_resource", "edit_resource", "edit_customer") + REMOVALS
              and not x.get("with_request")), None)     # one added for a request is created by _apply_setup
    if o is None:
        return None
    out: Dict[str, Any] = {"status": "ready", "kind": "setup", "words": "", "emails": []}
    hours_op = next((x for x in ops if x["op"] == "hours"), None)
    rules_op = next((x for x in ops if x["op"] == "rules"), None)
    if o["op"] == "add_resource":
        out["words"] = f"No service uses {o['name']} yet (say e.g. \"cleanings also in {o['name']}\")."
        return out
    if o["op"] == "edit_resource":
        if "location" in o and any(r.get("location") for r in _rules_now(bid)):
            named = [w for r in _rules_now(bid) if r.get("location") for w in [R.words(r)]]
            return {"status": "cant", "kind": "setup",
                    "words": f"{o['was']['name']} can't move to {o['location']} while rules name places ("
                             + "; ".join(f'"{w}"' for w in named[:3]) + "): change or drop those rules first, then "
                                                                       "ask again."}
        return out
    if o["op"] == "edit_customer":
        mine = _upcoming(bid, setup, lambda a: any(c["email"].lower() == o["email"].lower() for c in a["customers"]))
        who = o["was"].get("name") or o["email"]
        if "new_email" not in o:
            out["words"] = "" if mine else "They have no upcoming bookings."
            return out
        if not mine:
            out["words"] = "They have no upcoming bookings."
            return out
        out["words"] = (f"Their upcoming booking{'s' if len(mine) > 1 else ''} ({_booking_list(mine)}) "
                        f"{'go' if len(mine) > 1 else 'goes'} to {o['new_email']} as "
                        f"{'invitations' if len(mine) > 1 else 'an invitation'}; {o['email']} gets "
                        f"{'a cancellation for each' if len(mine) > 1 else 'a cancellation'}.")
        name = o.get("name") or o["was"].get("name") or o["new_email"]
        out["emails"] = [{"email": o["new_email"], "name": name, "what": "invite"},
                         {"email": o["email"], "name": who, "what": "cancellation"}]
        return out
    words: List[str] = []
    if o["op"] == "remove_staff":
        weeks, why = _leaves(bid, setup, o["staff"], rules_op["rules"] if rules_op else None)
        if why is not None:
            f0, res = why
            return {"status": "cant", "kind": "setup",
                    "words": _cant_week(bid, f0, "conflict", res, [], None).replace(
                        "can't work the week of", f"can't hold without {o['was']['name']} the week of", 1)
                    .replace("That can't hold", f"{o['was']['name']} can't leave yet:", 1)}
        changes = [c["words"] for w in weeks for c in w["result"]["changes"]]
        out.update({"_weeks": weeks, "changes": changes, "emails": _emails(staff, {p for w in weeks for p in w["touched"]}, []),
                    "_rebuild": bool(rules_op)})
        words.append(f"Their work from now on: {'; '.join(changes)}." if changes else "They have no work ahead.")
        out["words"] = " ".join(words)
        return out
    gone = (lambda a: a.get("room_id") and str(a["room_id"]) == next(
        (str(r["id"]) for r in rooms if r["ref"] == o["resource"]), None)) if o["op"] == "remove_resource" else \
        (lambda a: a["type"] == o["type"])
    booked = _upcoming(bid, setup, gone)
    if o["op"] == "remove_resource" and booked:
        return {"status": "cant", "kind": "setup",
                "words": f"{o['was']['name']} can't be removed yet: it has upcoming bookings ({_booking_list(booked)}). "
                         f"Move them first (e.g. \"move {_cname(booked[0]['customers'][0]) if booked[0].get('customers') else 'it'}'s "
                         f"{booked[0]['type']} to another day\"), then ask again."}
    if booked:
        words.append(f"Already booked (they stay as booked): {_booking_list(booked)}.")
    if hours_op is not None or rules_op is not None:
        prop = _propose_hours(bid, setup, hours_op, rules_op)
        if prop["status"] != "ready":
            return prop
        prop["words"] = " ".join(words + ([prop["words"]] if prop.get("words") else []))
        return prop
    out["words"] = " ".join(words) or "Nothing else changes."
    return out


def more_words(o: Dict[str, Any]) -> Optional[str]:
    """The headline of a resource, customer or removal op."""
    w = o.get("was") or {}
    if o["op"] == "add_resource":
        what = ", ".join(x for x in (o.get("type"), o.get("location")) if x)
        return f"Add {o['name']}" + (f" ({what})" if what else "") + "."
    if o["op"] == "edit_resource":
        out = []
        if "name" in o:
            out.append(f"Rename {w['name']} to {o['name']}: its calendar follows.")
        if "type" in o:
            out.append(f"{o.get('name') or w['name']} is now a {o['type']}.")
        if "location" in o:
            out.append(f"{o.get('name') or w['name']} moves to {o['location']}.")
        return " ".join(out)
    if o["op"] == "edit_customer":
        who = w.get("name") or w["email"]
        out = []
        if "name" in o:
            out.append(f"Rename the customer {who} to {o['name']} (in all their bookings).")
        if "new_email" in o:
            out.append(f"Change {o.get('name') or who}'s email from {w['email']} to {o['new_email']}.")
        return " ".join(out)
    if o["op"] == "remove_staff":
        return f"{w['name']} leaves your staff: no more shifts for them (their past work stays on record)."
    if o["op"] == "remove_resource":
        return f"Remove {w['name']}."
    if o["op"] == "remove_service":
        return f"Stop offering {o['type']}: it can't be booked any more."
    return None


def confirm_more(bid: uuid.UUID, prop: Dict[str, Any], today, check: bool = False) -> bool:
    """Saves a resource, customer or removal op exactly as previewed (409 changed otherwise; `check`: only that).
    True when the calendars need a quiet re-publish (a rename, a customer's new email)."""
    from app.enduser import api
    ops = prop.get("_setup") or []
    o = next((x for x in ops if x["op"] in ("add_resource", "edit_resource", "edit_customer") + REMOVALS
              and not x.get("with_request")), None)     # one added for a request is created by _apply_setup
    if o is None:
        return False
    rooms = _db(store.list_items, "rooms", bid)
    staff = _db(store.list_items, "staff", bid)
    if o["op"] == "add_resource":
        if not check:
            _db(store.add_item, "rooms", bid, {"name": o["name"], "type": o.get("type"), "location": o.get("location")})
        return False
    if o["op"] in ("edit_resource", "remove_resource"):
        r = next((x for x in rooms if x["ref"] == o["resource"]), None)
        if r is None or any((r.get(k) or None) != (o["was"].get(k) or None) for k in ("name", "type", "location")):
            raise AppError(409, "changed", f"{o['was']['name']} changed since this was proposed; nothing was done, "
                                           "ask again")
        if check:
            return False
        if o["op"] == "remove_resource":
            _db(store.delete_item, "rooms", bid, _id(str(r["id"])))
            return False
        fields = {k: o[k] for k in ("name", "type", "location") if k in o}
        _db(store.update_item, "rooms", bid, _id(str(r["id"])), fields)
        if "location" in o:
            _db(store.update_resource_in_schedules, bid, {"id": o["resource"], "location": o["location"]}, today)
        return "name" in o
    if o["op"] == "remove_staff":
        s = next((x for x in staff if x["ref"] == o["staff"]), None)
        if s is None or not s["active"] or s["name"] != o["was"]["name"]:
            raise AppError(409, "changed", f"{o['was']['name']} changed since this was proposed; nothing was done, "
                                           "ask again")
        if not check:
            _db(store.update_item, "staff", bid, _id(str(s["id"])), {"active": False})
            # the weeks already published still list them: out from now to their end, as an absence (every repair,
            # placing and confirm then leaves them out); the weeks built from now on don't have them at all
            business = _db(store.business, bid)
            now = P.now_local(business["time_zone"]).replace(tzinfo=None, second=0, microsecond=0)
            ends = [_d(_db(store.schedule, bid, sid)["to"]) for sid in _db(store.published_schedules, bid, now.date())]
            if ends:
                end = datetime.combine(max(ends) + timedelta(days=1), datetime.min.time())
                _db(store.save_absence, bid, _record(AB.STAFF, o["staff"], now, end), [])
        return False
    if o["op"] == "edit_customer":
        if check:
            if not _db(store.customer_bookings, bid, o["email"]):
                raise AppError(409, "changed", "that customer's bookings changed since this was proposed; nothing "
                                               "was done, ask again")
            return False
        _db(store.update_customer, bid, o["email"], o.get("name"), o.get("new_email"))
        return "new_email" in o
    return False
