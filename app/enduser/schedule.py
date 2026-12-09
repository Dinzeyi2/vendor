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
    """The owner's recurring hours: [{"type", "room_id"?, "days": [...], "times": [{"start", "end"}]}]."""
    import re
    hhmm = re.compile(R.TIME["pattern"])
    if not isinstance(slots, list) or len(slots) > MAX_HOURS_ENTRIES:
        raise OperationError(f"slots must be a list of at most {MAX_HOURS_ENTRIES} entries")
    out = []
    for i, s in enumerate(slots):
        where = f"slots[{i}]"
        if not isinstance(s, dict) or set(s) - {"type", "room_id", "days", "times"}:
            raise OperationError(f"{where} must be {{type, room_id, days, times}}")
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
        out.append({"type": kind.strip().lower(), "room_id": room, "days": sorted(set(days), key=R.DAYS.index),
                    "times": [{"start": t["start"], "end": t["end"]} for t in times]})
    return out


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
    if business.get("group_label"):
        ctx["group_label"] = business["group_label"]
    return {k: v for k, v in ctx.items() if v != []}


def request(business: Dict[str, Any], staff, rooms, hours, rules, first: date, last: date) -> Dict[str, Any]:
    if not people(staff):
        raise OperationError("add your staff first")
    if not hours:
        raise OperationError("set your hours first (which times each room or shift runs)")
    room_ref = {r["id"]: r["ref"] for r in rooms}
    templates = []
    for i, h in enumerate(hours):
        for j, t in enumerate(h["times"]):
            templates.append({"id": f"h{i}t{j}", "repeat": "FREQ=WEEKLY;BYDAY=" + ",".join(h["days"]),
                              "from": first.isoformat(), "until": last.isoformat(), "start": t["start"],
                              "end": t["end"], "type": h["type"],
                              **({"resource": room_ref[h["room_id"]]} if h.get("room_id") in room_ref else {})})
    out = {"people": people(staff), "resources": resources(rooms), "slot_templates": templates,
           "rules": rules or [], "time_limit_s": BUILD_SECONDS}
    if business.get("country"):
        out["closed_on_holidays"] = business["country"]
    if business.get("group_label"):
        out["group_label"] = business["group_label"]
    return out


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


def events(business: Dict[str, Any], staff, rooms, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The events that show this schedule: [{key, kind, owner_id, day, body, hash}]."""
    tz = business["time_zone"]
    by_ref = {s["ref"]: s for s in staff}
    room_by_ref = {r["ref"]: r for r in rooms}
    out = []

    def what(r: Dict[str, Any]) -> str:
        room = room_by_ref.get(r.get("resource") or "")
        place = f" · {room['name']}" + (f" ({room['location']})" if room and room.get("location") else "") if room else ""
        return f"{r['start'][11:16]}-{r['end'][11:16]} {(r.get('type') or 'booking').capitalize()}{place}"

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
        out.append({"key": key, "kind": "staff", "owner_id": person["id"], "day": sh["day"], "body": body,
                    "hash": _hash(body)})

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
    return out


def calendar_name(owner: Dict[str, Any], business: Dict[str, Any]) -> str:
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


def summary(result: Dict[str, Any], staff, rooms) -> Dict[str, Any]:
    """What the app shows for a built schedule."""
    if result.get("status") == "conflict":
        c = result.get("conflicts") or {}
        return {"status": "conflict", "conflict": c.get("words", []),
                "suggestions": [{"words": s["words"], "change": s["change"]} for s in result.get("suggestions", [])]}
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
