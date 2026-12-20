"""Milestone 2 logic: a business's hours, staff, rooms and rules -> a scheduling request; the built schedule ->
shifts (one per staff member and stretch of work) and the Google Calendar events that show it; and the check
that reads the calendars back.

Staff calendars get one event per shift, with its appointments listed inside; room calendars get one event per
appointment. Every event carries `cognex_key` (stable across rebuilds, so re-publishing updates in place) and,
in private extended properties, the slots and people it stands for.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.errors import OperationError
from app.scheduling import rules as R

SHIFT_GAP_MINUTES = 60          # appointments closer than this belong to one shift
MAX_DAYS = 62
MAX_HOURS_ENTRIES = 100
BUILD_SECONDS = 20


# -- hours ------------------------------------------------------------------------------------------------
def check_hours(slots: Any, room_ids: set) -> List[Dict[str, Any]]:
    """The owner's recurring hours. Each entry is
      fixed (default): {"type", "room_id"?, "days", "times": [{"start", "end"}]}, slots that always run, or
      bookable: {"type", "kind": "bookable", "room_ids"?, "days", "from", "to", "length_minutes"}, a window in
        which appointments of that type may be placed (only booked appointments become slots)."""
    import re
    hhmm = re.compile(R.TIME["pattern"])
    if not isinstance(slots, list) or len(slots) > MAX_HOURS_ENTRIES:
        raise OperationError(f"slots must be a list of at most {MAX_HOURS_ENTRIES} entries")
    out = []
    for i, s in enumerate(slots):
        where = f"slots[{i}]"
        if isinstance(s, dict) and s.get("kind") == "bookable":
            out.append(_bookable(s, where, room_ids, hhmm))
            continue
        if not isinstance(s, dict) or set(s) - {"type", "room_id", "days", "times", "kind"} or \
                s.get("kind", "fixed") != "fixed":
            raise OperationError(f"{where} must be {{type, room_id, days, times}} or a bookable window "
                                 f"{{type, kind: \"bookable\", room_ids, days, from, to, length_minutes}}")
        kind = s.get("type")
        if not isinstance(kind, str) or not 0 < len(kind.strip()) <= 40:
            raise OperationError(f"{where}.type must be a short name such as \"exam\" or \"shift\"")
        days = s.get("days")
        if not isinstance(days, list) or not days or any(d not in R.DAYS for d in days):
            raise OperationError(f"{where}.days must list days such as [\"MO\", \"TU\"]")
        room = s.get("room_id")
        if room is not None and room not in room_ids:
            raise OperationError(f"{where}.room_id is not one of your rooms")
        times = s.get("times")
        if not isinstance(times, list) or not 0 < len(times) <= 48:
            raise OperationError(f"{where}.times must list 1-48 times like {{\"start\": \"09:00\", \"end\": \"09:45\"}}")
        for j, t in enumerate(times):
            if not (isinstance(t, dict) and isinstance(t.get("start"), str) and isinstance(t.get("end"), str)
                    and hhmm.match(t["start"]) and hhmm.match(t["end"]) and t["start"] < t["end"]):
                raise OperationError(f"{where}.times[{j}] must be {{\"start\": \"09:00\", \"end\": \"09:45\"}} "
                                     f"(start before end)")
        out.append({"kind": "fixed", "type": kind.strip().lower(), "room_id": room,
                    "days": sorted(set(days), key=R.DAYS.index),
                    "times": [{"start": t["start"], "end": t["end"]} for t in times]})
    return out


def _bookable(s: Dict[str, Any], where: str, room_ids: set, hhmm) -> Dict[str, Any]:
    if set(s) - {"type", "kind", "room_ids", "days", "from", "to", "length_minutes"}:
        raise OperationError(f"{where} must be {{type, kind: \"bookable\", room_ids, days, from, to, length_minutes}}")
    kind = s.get("type")
    if not isinstance(kind, str) or not 0 < len(kind.strip()) <= 40:
        raise OperationError(f"{where}.type must be a short name such as \"cleaning\"")
    days = s.get("days")
    if not isinstance(days, list) or not days or any(d not in R.DAYS for d in days):
        raise OperationError(f"{where}.days must list days such as [\"MO\", \"TU\"]")
    rooms = s.get("room_ids") or []
    if not isinstance(rooms, list) or any(r not in room_ids for r in rooms):
        raise OperationError(f"{where}.room_ids must list your rooms")
    a, b = s.get("from"), s.get("to")
    if not (isinstance(a, str) and isinstance(b, str) and hhmm.match(a) and hhmm.match(b) and a < b):
        raise OperationError(f"{where}: from and to must be times like 09:00 and 17:00 (from before to)")
    n = s.get("length_minutes")
    if not isinstance(n, int) or isinstance(n, bool) or not 5 <= n <= 600:
        raise OperationError(f"{where}.length_minutes must be 5-600")
    return {"kind": "bookable", "type": kind.strip().lower(), "room_ids": list(dict.fromkeys(rooms)),
            "days": sorted(set(days), key=R.DAYS.index), "from": a, "to": b, "length_minutes": n}


def fixed(hours: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [h for h in hours if h.get("kind", "fixed") == "fixed"]


APPT_ID = re.compile(r"\ba-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b")
HOURS_ID = re.compile(r"\bh(\d+)t\d+-\d{4}-\d{2}-\d{2}T\d{4}\b")


def readable(text: str, staff, rooms, hours, appts) -> str:
    """Words from the solver (a conflict, a change) as the owner reads them: a booking's slot id becomes
    "Test 26's cleaning", a slot of the hours "the cleaning from your hours", a staff or room ref its name."""
    by_appt = {str(a["id"]): a for a in appts or []}

    def appt(m):
        a = by_appt.get(m.group(1))
        if a is None:
            return "a booking"
        c = (a.get("customers") or [{}])[0]
        return f"{c.get('name') or c.get('email') or 'a customer'}'s {a['type']}"

    fx = fixed(hours or [])
    text = APPT_ID.sub(appt, text)
    text = re.sub(r"\ba-new\b", "the new booking", text)
    text = HOURS_ID.sub(lambda m: f"the {fx[int(m.group(1))]['type']} from your hours" if int(m.group(1)) < len(fx)
                        else "a slot from your hours", text)
    refs = {x["ref"]: x["name"] for x in list(staff or []) + list(rooms or []) if x.get("ref") and x.get("name")}
    if refs:
        pat = re.compile(r"(?<![\w-])(" + "|".join(sorted(map(re.escape, refs), key=len, reverse=True)) + r")(?![\w-])")
        text = pat.sub(lambda m: refs[m.group(1)], text)
    return text.replace(" has two required slots at once: ", " would have two bookings at once: ")


def say(bid, texts: List[str]) -> List[str]:
    """readable() for one business's words, loading only what they mention."""
    texts = list(texts or [])
    if not texts:
        return texts
    from app.enduser import store
    appts = store.appointments(bid, None, None, False) if any(APPT_ID.search(t) for t in texts) else []
    staff, rooms, hours = store.list_items("staff", bid), store.list_items("rooms", bid), store.hours(bid)
    return [readable(t, staff, rooms, hours, appts) for t in texts]


# -- the scheduling request --------------------------------------------------------------------------------
def people(staff: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{"id": s["ref"], "name": s["name"], "skills": s["skills"]} for s in staff if s["active"]]


def resources(rooms: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{"id": r["ref"], **({"type": r["type"]} if r["type"] else {}),
             **({"location": r["location"]} if r["location"] else {})} for r in rooms]


def translate_context(business: Dict[str, Any], staff, rooms, hours) -> Dict[str, Any]:
    if not people(staff):
        raise OperationError("add your staff first, so the rules can name them")
    ctx: Dict[str, Any] = {"people": people(staff),
                           "resources": resources(rooms),
                           "slot_types": sorted({h["type"] for h in hours}),
                           "locations": sorted({r["location"] for r in rooms if r["location"]})}
    if group_word(business, hours):
        ctx["group_label"] = group_word(business, hours)
    return {k: v for k, v in ctx.items() if v != []}


def group_word(business: Dict[str, Any], hours) -> str:
    """What a slot group is called in rules: the business's own word, else "customer" when it takes bookings
    (bookings are grouped by customer), else ""."""
    return business.get("group_label") or ("customer" if any(h.get("kind") == "bookable" for h in hours or []) else "")


def slot_id(appointment_id: str) -> str:
    return f"a-{appointment_id}"


def customer_key(a: Dict[str, Any]) -> Optional[str]:
    """The slot group of an appointment: its first customer (so "keep the same hygienist" follows them)."""
    return ("c:" + a["customers"][0]["email"].lower())[:100] if a.get("customers") else None


def appointment_slots(appts: List[Dict[str, Any]], rooms) -> List[Dict[str, Any]]:
    room_ref = {r["id"]: r["ref"] for r in rooms}
    out = []
    for a in appts:
        slot = {"id": slot_id(a["id"]), "start": a["start"], "end": a["end"], "type": a["type"]}
        if a.get("room_id") in room_ref:
            slot["resource"] = room_ref[a["room_id"]]
        if customer_key(a):
            slot["group"] = customer_key(a)
        if a.get("optional"):                           # kept by the owner where they put it: staffed if it can be
            slot["required"] = False
        out.append(slot)
    return out


def request(business: Dict[str, Any], staff, rooms, hours, rules, first: date, last: date,
            appts: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    if not people(staff):
        raise OperationError("add your staff first")
    if not fixed(hours) and not appts:
        raise OperationError("set your hours first (which times each room or shift runs), or book appointments")
    room_ref = {r["id"]: r["ref"] for r in rooms}
    templates = []
    for i, h in enumerate(fixed(hours)):
        for j, t in enumerate(h["times"]):
            templates.append({"id": f"h{i}t{j}", "repeat": "FREQ=WEEKLY;BYDAY=" + ",".join(h["days"]),
                              "from": first.isoformat(), "until": last.isoformat(), "start": t["start"],
                              "end": t["end"], "type": h["type"],
                              **({"resource": room_ref[h["room_id"]]} if h.get("room_id") in room_ref else {})})
    out = {"people": people(staff), "resources": resources(rooms), "slot_templates": templates,
           "slots": appointment_slots(appts or [], rooms), "rules": rules or [], "time_limit_s": BUILD_SECONDS}
    if not templates:
        del out["slot_templates"]
    out["rules"], _ = split_rules(out["rules"], out, known_names(hours, rooms, appts))
    if business.get("country"):
        out["closed_on_holidays"] = business["country"]
    if business.get("group_label"):
        out["group_label"] = business["group_label"]
    return out


ABSENCE = "absence-"


def with_absences(rules: List[Dict[str, Any]], absence_rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The business's rules plus the absences of a schedule's days (app_absences, see absences.py), each once."""
    have = {r.get("id") for r in rules}
    return list(rules) + [r for r in absence_rules if r.get("id") not in have]


def plural(word: str) -> str:
    return word + ("es" if word.endswith(("s", "sh", "ch", "x", "z")) else "s")


def known_names(hours, rooms, appts) -> Dict[str, set]:
    """What the business actually has: appointment and slot types (from all hours, fixed and bookable, and from
    its appointments) and locations (from its rooms)."""
    return {"types": {h["type"] for h in hours} | {a["type"] for a in appts or []},
            "locations": {r["location"] for r in rooms if r.get("location")}}


def split_rules(rules: List[Dict[str, Any]], req: Dict[str, Any], known: Dict[str, set]):
    """(the rules to send, the rules not active yet with why). A rule about a type or location the business has
    but that has no slot in this request (e.g. "every cleaning needs a hygienist" before any cleaning is
    booked) constrains nothing here, so it is left out and reported. A rule naming a type or location the
    business doesn't have at all (a typo) is sent, and the build refuses it with the reason."""
    loc_of = {r["id"]: r.get("location") for r in req.get("resources", [])}
    types, locs, groups = set(), set(), set()
    for t in req.get("slot_templates", []):
        types.add(t.get("type"))
        locs.add(t.get("location") or loc_of.get(t.get("resource")))
    for x in req.get("slots", []):
        types.add(x.get("type"))
        locs.add(x.get("location") or loc_of.get(x.get("resource")))
        groups.add(x.get("group"))
    send, inactive = [], []
    for r in rules:
        t, loc = r.get("slot_type"), r.get("location")
        if t and t not in types and t in known["types"]:
            inactive.append((r, f"no {plural(t)} booked"))
        elif loc and loc not in locs and loc in known["locations"]:
            inactive.append((r, f"nothing scheduled at {loc}"))
        elif r.get("group") and r["group"] not in groups:
            inactive.append((r, "no appointments for them"))
        else:
            send.append(r)
    return send, inactive


def status_request(hours, rooms, appts) -> Dict[str, Any]:
    """What is scheduled now, as a request (for the rules screen): fixed hours and booked appointments."""
    room_ref = {r["id"]: r["ref"] for r in rooms}
    return {"resources": resources(rooms),
            "slot_templates": [{"type": h["type"], **({"resource": room_ref[h["room_id"]]}
                                                      if h.get("room_id") in room_ref else {})} for h in fixed(hours)],
            "slots": appointment_slots(appts or [], rooms)}


def window(first: Any, last: Any) -> Tuple[date, date]:
    try:
        a, b = date.fromisoformat(str(first)), date.fromisoformat(str(last))
    except ValueError:
        raise OperationError("from and to must be dates like 2026-03-02") from None
    if b < a:
        raise OperationError("'to' must not be before 'from'")
    if (b - a).days + 1 > MAX_DAYS:
        raise OperationError(f"build at most {MAX_DAYS} days at a time")
    return a, b


# -- shifts ----------------------------------------------------------------------------------------------
def shifts(rows: List[Dict[str, Any]], gap: int = SHIFT_GAP_MINUTES) -> List[Dict[str, Any]]:
    """Each person's assignments grouped into shifts: same day, less than `gap` minutes apart."""
    by: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by[(r["person"], r["start"][:10])].append(r)
    out = []
    for (person, day), items in sorted(by.items()):
        items.sort(key=lambda r: r["start"])
        cur: List[Dict[str, Any]] = []
        n = 0
        for r in items:
            if cur and (datetime.fromisoformat(r["start"]) - datetime.fromisoformat(max(x["end"] for x in cur))
                        ) > timedelta(minutes=gap):
                out.append(_shift(person, day, n, cur))
                cur, n = [], n + 1
            cur.append(r)
        out.append(_shift(person, day, n, cur))
    return out


def _shift(person: str, day: str, n: int, items: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"person": person, "day": day, "n": n, "start": min(r["start"] for r in items),
            "end": max(r["end"] for r in items), "slots": items}


# -- the events --------------------------------------------------------------------------------------------
def _when(iso: str, tz: str) -> Dict[str, str]:
    return {"dateTime": iso + (":00" if len(iso) == 16 else ""), "timeZone": tz}


def _hash(event: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()


def events(business: Dict[str, Any], staff, rooms, rows: List[Dict[str, Any]],
           appts: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """The events that show this schedule: [{key, kind, owner_id, day, body, hash}]. Kinds: staff (one per shift,
    appointments listed inside, with the customer's name), room (one per slot, internal), business (one per
    customer appointment, customers as the only guests: no staff, so a staff swap never reaches a customer)."""
    tz = business["time_zone"]
    by_ref = {s["ref"]: s for s in staff}
    room_by_ref = {r["ref"]: r for r in rooms}
    by_slot = {slot_id(a["id"]): a for a in appts or []}
    out = []

    def what(r: Dict[str, Any]) -> str:
        room = room_by_ref.get(r.get("resource") or "")
        place = f" · {room['name']}" + (f" ({room['location']})" if room and room.get("location") else "") if room else ""
        a = by_slot.get(r["slot"])
        who = ""
        if a and a.get("customers"):
            who = " · " + ", ".join(c.get("name") or c["email"].split("@")[0] for c in a["customers"])
        return f"{r['start'][11:16]}-{r['end'][11:16]} {(r.get('type') or 'booking').capitalize()}{place}{who}"

    for sh in shifts(rows):
        person = by_ref.get(sh["person"])
        if person is None:
            continue
        key = f"staff:{person['id']}:{sh['day']}:{sh['n']}"
        places = sorted({room_by_ref[r["resource"]]["location"] for r in sh["slots"]
                         if r.get("resource") in room_by_ref and room_by_ref[r["resource"]].get("location")})
        body = {"summary": f"Shift ({len(sh['slots'])})" if len(sh["slots"]) > 1 else
                (sh["slots"][0].get("type") or "Shift").capitalize(),
                "description": "\n".join(what(r) for r in sh["slots"]) + f"\n\n{business['name']}",
                "start": _when(sh["start"], tz), "end": _when(sh["end"], tz),
                "guestsCanModify": False, "guestsCanInviteOthers": False,
                "extendedProperties": {"private": {"cognex": "1", "cognex_key": key,
                                                   "cognex_slots": ",".join(r["slot"] for r in sh["slots"])}}}
        if places:
            body["location"] = ", ".join(places)
        if person.get("email"):
            body["attendees"] = [{"email": person["email"], "displayName": person["name"]}]
        seen = {"start": body["start"], "end": body["end"], "slots": [what(r) for r in sh["slots"]],
                "where": body.get("location"), "guests": body.get("attendees", [])}
        out.append({"key": key, "kind": "staff", "owner_id": person["id"], "day": sh["day"], "body": body,
                    "hash": _hash(body), "guest_hash": _hash(seen)})

    by_slot: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if r.get("resource") in room_by_ref:
            by_slot[r["slot"]].append(r)
    for slot, rs in sorted(by_slot.items()):
        r0 = rs[0]
        room = room_by_ref[r0["resource"]]
        names = [by_ref[r["person"]]["name"] for r in rs if r["person"] in by_ref]
        key = f"room:{room['id']}:{r0['start']}"
        body = {"summary": f"{(r0.get('type') or 'Booking').capitalize()}: {', '.join(names)}",
                "description": business["name"], "start": _when(r0["start"], tz), "end": _when(r0["end"], tz),
                "extendedProperties": {"private": {"cognex": "1", "cognex_key": key, "cognex_slot": slot,
                                                   "cognex_people": ",".join(sorted(r["person"] for r in rs))}}}
        if room.get("location"):
            body["location"] = room["location"]
        out.append({"key": key, "kind": "room", "owner_id": room["id"], "day": r0["start"][:10], "body": body,
                    "hash": _hash(body)})
    rooms_by_id = {r["id"]: r for r in rooms}
    for a in appts or []:
        if a.get("status", "booked") != "booked" or not a.get("customers"):
            continue
        room = rooms_by_id.get(a.get("room_id") or "")
        key = f"appt:{a['id']}"
        body = {"summary": f"{a['type'].capitalize()} at {business['name']}",
                "description": f"Your {a['type']} at {business['name']}.",
                "start": _when(a["start"], tz), "end": _when(a["end"], tz),
                "location": (room or {}).get("location") or business["name"],
                "attendees": [{"email": c["email"], **({"displayName": c["name"]} if c.get("name") else {})}
                              for c in a["customers"]],
                "guestsCanModify": False, "guestsCanInviteOthers": False, "guestsCanSeeOtherGuests": False,
                "extendedProperties": {"private": {"cognex": "1", "cognex_key": key, "cognex_appointment": a["id"]}}}
        seen = {"start": body["start"], "end": body["end"], "room": a.get("room_id"), "type": a["type"],
                "guests": sorted(c["email"].lower() for c in a["customers"])}
        out.append({"key": key, "kind": "business", "owner_id": business["id"], "day": a["start"][:10],
                    "body": body, "hash": _hash(body), "guest_hash": _hash(seen), "appointment_id": a["id"]})
    return out


def calendar_name(owner: Dict[str, Any], business: Dict[str, Any]) -> str:
    if owner.get("id") == business.get("id"):
        return f"Appointments · {business['name']}"
    return f"{owner['name']} · {business['name']}"


# -- reading the calendars back ------------------------------------------------------------------------------
def assignments_from_events(staff_events: Dict[str, List[Dict[str, Any]]]) -> Dict[str, List[str]]:
    """{slot id: [person refs]} from the staff calendars' events (by their private slot lists)."""
    out: Dict[str, List[str]] = defaultdict(list)
    for ref, evs in staff_events.items():
        for ev in evs:
            private = (ev.get("extendedProperties") or {}).get("private") or {}
            if private.get("cognex") != "1":
                continue
            for slot in filter(None, (private.get("cognex_slots") or "").split(",")):
                out[slot].append(ref)
    return out


def summary(result: Dict[str, Any], staff, rooms, bid=None) -> Dict[str, Any]:
    """What the app shows for a built schedule."""
    if result.get("status") == "conflict":
        c = result.get("conflicts") or {}
        sug = result.get("suggestions", [])
        tell = (lambda w: say(bid, w)) if bid else (lambda w: list(w))
        return {"status": "conflict", "conflict": tell(c.get("words", [])),
                "suggestions": [{"words": w, "change": s["change"]}
                                for s, w in zip(sug, tell([s["words"] for s in sug]))]}
    by_ref = {s["ref"]: s for s in staff}
    days: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for sh in shifts(result.get("schedule", [])):
        person = by_ref.get(sh["person"], {"id": None, "name": sh["person"]})
        days[sh["day"]].append({"staff_id": person["id"], "name": person["name"], "start": sh["start"][11:16],
                                "end": sh["end"][11:16], "appointments": [
                                    {"start": r["start"][11:16], "end": r["end"][11:16], "type": r.get("type"),
                                     "room": r.get("resource")} for r in sh["slots"]]})
    return {"status": result.get("status"), "days": [{"date": d, "shifts": v} for d, v in sorted(days.items())],
            "unstaffed": result.get("unstaffed", []),
            "rules": [{"words": r["words"], "met": r.get("met", r.get("kept"))} for r in result.get("rules_met", [])],
            "soft_score": result.get("soft_score")}
