"""Customer appointments (APP_PLAN.md section 7, step 1): book, move and cancel at a given time.

When the appointment's date is in a published schedule, the change goes through repair (the existing model:
the fewest changed assignments, every rule kept), the result becomes the new schedule, and a publish in
"repair" mode updates Google: the customer's event is created (invite) / updated / cancelled with
sendUpdates=all, the affected staff's shift events with sendUpdates=all, everything else silently.
A change that doesn't fit the rules is refused (409) and nothing is saved. Outside any published schedule
the appointment is just stored; the next build staffs it.
"""
import re
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from app.enduser import publish, schedule as S, store
from app.enduser.api import AppError, _db, _id, router, signed_in

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
REPAIR_SECONDS = 60


class Customer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(max_length=254)
    name: Optional[str] = Field(None, max_length=120)


class AppointmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str = Field(min_length=1, max_length=40)
    start: str
    end: str
    room_id: Optional[str] = None
    customers: List[Customer] = Field(default_factory=list, max_length=5)


class AppointmentPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: Optional[str] = None
    end: Optional[str] = None
    room_id: Optional[str] = None
    customers: Optional[List[Customer]] = Field(None, max_length=5)


def _check(a: Dict[str, Any], rooms: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    try:
        start, end = datetime.fromisoformat(a["start"]), datetime.fromisoformat(a["end"])
    except (TypeError, ValueError):
        raise AppError(400, "invalid_input", "start and end must be local times like 2026-12-15T10:00") from None
    if start.tzinfo or end.tzinfo:
        raise AppError(400, "invalid_input", "start and end are the business's local time, without an offset")
    if end <= start or end.date() != start.date():
        raise AppError(400, "invalid_input", "the appointment must end after it starts, on the same day")
    if a.get("room_id") and a["room_id"] not in rooms:
        raise AppError(400, "invalid_input", "room_id is not one of your rooms")
    for c in a.get("customers", []):
        if not EMAIL.match(c["email"]):
            raise AppError(400, "invalid_input", f"'{c['email']}' isn't an email address")
    return {**a, "type": a["type"].strip().lower(), "start": start.isoformat(timespec="minutes"),
            "end": end.isoformat(timespec="minutes"),
            "customers": [{"email": c["email"].strip(), **({"name": c["name"]} if c.get("name") else {})}
                          for c in a.get("customers", [])]}


def _repair(sched: Dict[str, Any], changes: List[Dict[str, Any]], rules: List[Dict[str, Any]]) -> Dict[str, Any]:
    from app.registry import WORKERS
    from app.workers import WorkerFailure
    current = [{"slot": r["slot"], "person": r["person"]} for r in sched["result"].get("schedule", [])]
    inputs = {**sched["request"], "rules": rules, "current_schedule": current, "change": changes}
    try:
        return WORKERS["scheduling"].call("cognex_scheduling.repair", inputs, REPAIR_SECONDS)
    except WorkerFailure as exc:
        if exc.error_type == "invalid_input":
            raise AppError(400, "invalid_input", str(exc).split("; last stderr:")[0]) from None
        raise AppError(503, "repair_failed", "the schedule couldn't be updated just now; try again") from None


def _apply(bid: uuid.UUID, day: str, changes: List[Dict[str, Any]], slots: List[Dict[str, Any]],
           save) -> Dict[str, Any]:
    """Repairs the published schedule covering `day` with `changes`; on success calls save(), stores the new
    schedule (request slots = `slots`) and publishes it in repair mode. Returns what to tell the app."""
    from datetime import date as _date
    sched = _db(store.latest_schedule, bid, _date.fromisoformat(day[:10]), True)
    if sched is None:
        out = save()
        return {"appointment": out, "scheduled": False,
                "note": "no published schedule covers this day yet; the next build will staff it"}
    if _db(store.publishing, bid):
        raise AppError(409, "busy", "the calendars are being updated; try again in a moment")
    rs = _db(store.rule_set_by_id, bid, sched["rule_set_id"])
    request = {**sched["request"], "slots": slots}
    rooms = _db(store.list_items, "rooms", bid)
    known = S.known_names(_db(store.hours, bid), rooms, _db(store.appointments, bid, None, None, False))
    request["rules"], _ = S.split_rules(S.with_absences(rs["rules"] if rs else sched["request"].get("rules", []),
                                                        _absence_rules(bid, sched)), request, known)
    result = _repair(sched, changes, request["rules"])
    if result.get("status") == "conflict":
        c = result.get("conflicts") or {}
        raise AppError(409, "does_not_fit", "this doesn't fit the rules: " + "; ".join(S.say(bid, c.get("words", []))))
    out = save()
    sid = _db(store.save_schedule, bid, sched["from"], sched["to"], sched["rule_set_id"], "draft", request, result)
    jid = _db(publish.start, bid, sid, "repair")
    return {"appointment": out, "scheduled": True, "schedule_id": str(sid), "job_id": str(jid) if jid else None,
            "changes": S.say(bid, [c["words"] for c in result.get("changes", [])])}


def _absence_rules(bid: uuid.UUID, sched: Dict[str, Any]) -> List[Dict[str, Any]]:
    from app.enduser import absences
    return absences.for_schedule(bid, sched)


def _not_closed(bid: uuid.UUID, a: Dict[str, Any], rooms: Dict[str, Dict[str, Any]]) -> None:
    """409 unavailable when the appointment's room (or other resource) is unavailable then."""
    from datetime import date as _date
    from app.enduser import absences as AB
    room = {str(k): v for k, v in rooms.items()}.get(str(a.get("room_id") or ""))
    if room is None:
        return
    found = [x for x in _db(store.absences, bid, _date.fromisoformat(a["start"][:10]),
                            _date.fromisoformat(a["end"][:10])) if x["kind"] == AB.RESOURCE]
    c = AB.closed(found, room["ref"], a["start"], a["end"])
    if c:
        raise AppError(409, "unavailable", f"{room['name']} is unavailable {c['from'].replace('T', ' ')} to "
                                           f"{c['to'].replace('T', ' ')}")


def _slots_now(sched_request: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [dict(s) for s in sched_request.get("slots", [])]


def _published_request(bid: uuid.UUID, day: str) -> Optional[Dict[str, Any]]:
    from datetime import date as _date
    sched = _db(store.latest_schedule, bid, _date.fromisoformat(day[:10]), True)
    return sched["request"] if sched else None


def _rooms(bid: uuid.UUID) -> Dict[str, Dict[str, Any]]:
    return {r["id"]: r for r in _db(store.list_items, "rooms", bid)}


@router.post("/appointments", status_code=201)
def book(body: AppointmentIn, who: Dict[str, Any] = Depends(signed_in)):
    """Books an appointment at a given time. In a published schedule it is staffed right away (repair) and the
    customers are invited; if it doesn't fit the rules, nothing is booked (409)."""
    return book_internal(who["business_id"], {**body.model_dump(), "id": str(uuid.uuid4()), "status": "booked",
                                              "source": "manual"})


def book_internal(bid: uuid.UUID, raw: Dict[str, Any]) -> Dict[str, Any]:
    """Books {id, type, start, end, room_id, customers, status, source} (the route, and the automations)."""
    rooms = _rooms(bid)
    a = _check(raw, rooms)
    _not_closed(bid, a, rooms)
    slot = S.appointment_slots([a], list(rooms.values()))[0]
    req = _published_request(bid, a["start"])
    slots = (_slots_now(req) if req else []) + [slot]
    return _apply(bid, a["start"], [{"add_slot": slot}], slots, lambda: _db(store.save_appointment, bid, a))


@router.patch("/appointments/{appointment_id}")
def move(appointment_id: str, body: AppointmentPatch, who: Dict[str, Any] = Depends(signed_in)):
    """Moves an appointment (new time or room) or changes its customers. The customer is notified; so are the
    staff whose shifts change. A new day must be in the same published schedule (or in none)."""
    return move_internal(who["business_id"], _id(appointment_id), body.model_dump(exclude_unset=True))


def move_internal(bid: uuid.UUID, appointment_id: uuid.UUID, patch: Dict[str, Any]) -> Dict[str, Any]:
    old = _db(store.appointment, bid, appointment_id)
    if old is None or old["status"] != "booked":
        raise AppError(404, "not_found", "no such booked appointment")
    rooms = _rooms(bid)
    a = _check({**old, **patch}, rooms)
    _not_closed(bid, a, rooms)
    slot = S.appointment_slots([a], list(rooms.values()))[0]
    old_sched, new_sched = _sched(bid, old["start"]), _sched(bid, a["start"])
    in_old = old_sched is not None and any(x["id"] == slot["id"] for x in old_sched["request"].get("slots", []))
    if not in_old:                                     # not staffed yet: like booking it at the new time
        slots = (_slots_now(new_sched["request"]) if new_sched else []) + [slot]
        return _apply(bid, a["start"], [{"add_slot": slot}], slots, lambda: _db(store.save_appointment, bid, a))
    if new_sched is None or new_sched["id"] != old_sched["id"]:
        raise AppError(409, "other_schedule", "move it within the same published schedule, or cancel and book again")
    slots = [x for x in _slots_now(old_sched["request"]) if x["id"] != slot["id"]] + [slot]
    return _apply(bid, old["start"], [{"remove_slot": slot["id"]}, {"add_slot": slot}], slots,
                  lambda: _db(store.save_appointment, bid, a))


def _sched(bid: uuid.UUID, day: str):
    from datetime import date as _date
    return _db(store.latest_schedule, bid, _date.fromisoformat(day[:10]), True)


@router.delete("/appointments/{appointment_id}")
def cancel(appointment_id: str, who: Dict[str, Any] = Depends(signed_in)):
    """Cancels an appointment: the customer's event is cancelled (they are told), the staff whose shifts change
    are told, and the schedule is repaired around the gap."""
    bid = who["business_id"]
    old = _db(store.appointment, bid, _id(appointment_id))
    out = cancel_internal(bid, _id(appointment_id))
    from app.enduser import automations
    automations.freed(bid, old, "cancelled")           # the waiting-list rule may offer the slot
    return out


def cancel_internal(bid: uuid.UUID, appointment_id: uuid.UUID, status: str = "cancelled") -> Dict[str, Any]:
    """Cancels a booked appointment. status "declined": the customer declined the invite, so their event is
    removed without telling them (publish)."""
    old = _db(store.appointment, bid, appointment_id)
    if old is None or old["status"] != "booked":
        raise AppError(404, "not_found", "no such booked appointment")
    gone = {**old, "status": status}
    req = _published_request(bid, old["start"])
    sid = S.slot_id(old["id"])
    if req is None or not any(s["id"] == sid for s in req.get("slots", [])):
        return {"appointment": _db(store.save_appointment, bid, gone), "scheduled": False}
    slots = [s for s in _slots_now(req) if s["id"] != sid]
    return _apply(bid, old["start"], [{"remove_slot": sid}], slots, lambda: _db(store.save_appointment, bid, gone))


@router.post("/appointments/{appointment_id}/staff")
def staff_it(appointment_id: str, who: Dict[str, Any] = Depends(signed_in)):
    """A booking kept where the owner put it (unstaffed): staff it now, through the rules (409 does_not_fit with
    why while it still can't be)."""
    bid = who["business_id"]
    a = _db(store.appointment, bid, _id(appointment_id))
    if a is None or a["status"] != "booked" or not a.get("optional"):
        raise AppError(404, "not_found", "no kept, unstaffed booking with that id")
    return move_internal(bid, _id(appointment_id), {"optional": False})


@router.get("/appointments")
def list_appointments(from_: Optional[str] = Query(None, alias="from"), to: Optional[str] = None,
                      who: Dict[str, Any] = Depends(signed_in)):
    """Booked appointments (with the staff the newest schedule assigns them)."""
    from datetime import date as _date
    try:
        first = _date.fromisoformat(from_) if from_ else None
        last = _date.fromisoformat(to) if to else None
    except ValueError:
        raise AppError(400, "invalid_input", "from and to must be dates like 2026-12-15") from None
    bid = who["business_id"]
    appts = _db(store.appointments, bid, first, last)
    names = {s["ref"]: s["name"] for s in _db(store.list_items, "staff", bid)}
    out = []
    for a in appts:
        sched = _db(store.latest_schedule, bid, _date.fromisoformat(a["start"][:10]))
        staff = [names.get(r["person"], r["person"]) for r in (sched or {}).get("result", {}).get("schedule", [])
                 if r["slot"] == S.slot_id(a["id"])] if sched else []
        out.append({**a, "staff": staff})
    return {"appointments": out}


# -- step B: place an appointment (the earliest time that fits, changing nobody else) ------------------------
class Window(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: str = Field(alias="from")
    to: str


class PlaceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str = Field(min_length=1, max_length=40)
    window: Window
    duration_minutes: Optional[int] = Field(None, ge=5, le=600)
    room_ids: Optional[List[str]] = Field(None, max_length=50)
    preferred_staff_id: Optional[str] = None
    customers: List[Customer] = Field(default_factory=list, max_length=5)


class PlaceConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    option: int = Field(0, ge=0, le=2)


MAX_PLACE_DAYS = 31


def _window(w: Window):
    from datetime import date as _date, timedelta
    try:
        a = datetime.fromisoformat(w.from_) if "T" in w.from_ else datetime.combine(_date.fromisoformat(w.from_),
                                                                                   datetime.min.time())
        b = datetime.fromisoformat(w.to) if "T" in w.to else datetime.combine(_date.fromisoformat(w.to),
                                                                             datetime.min.time()) + timedelta(days=1)
    except ValueError:
        raise AppError(400, "invalid_input", "window.from and window.to must be dates (2026-12-15) or local times "
                                             "(2026-12-15T09:00)") from None
    if a.tzinfo or b.tzinfo:
        raise AppError(400, "invalid_input", "the window is the business's local time, without an offset")
    if b <= a:
        raise AppError(400, "invalid_input", "window.to must be after window.from")
    if (b - a).days > MAX_PLACE_DAYS:
        raise AppError(400, "invalid_input", f"the window can be at most {MAX_PLACE_DAYS} days")
    return a, b


def _last_staff(bid: uuid.UUID, kind: str, group: Optional[str], rules: List[Dict[str, Any]],
                before: datetime) -> Optional[str]:
    """The person who saw this customer last (with the skill a same-person rule names), when a rule says the
    customer should keep the same person: that person is preferred for the new appointment."""
    from datetime import date as _date
    if not group:
        return None
    same = [r for r in rules if r.get("rule") == "prefer" and r.get("same_person")
            and (r.get("all_groups") or r.get("group") == group) and r.get("slot_type") in (None, kind)]
    if not same:
        return None
    skill = same[0].get("skill")
    staff = {s["ref"]: s for s in _db(store.list_items, "staff", bid)}
    past = [a for a in _db(store.appointments, bid, None, None) if S.customer_key(a) == group
            and datetime.fromisoformat(a["start"]) < before]
    for a in sorted(past, key=lambda a: a["start"], reverse=True):
        sched = _db(store.latest_schedule, bid, _date.fromisoformat(a["start"][:10]), True)
        for r in (sched or {}).get("result", {}).get("schedule", []):
            if r["slot"] == S.slot_id(a["id"]) and r["person"] in staff and staff[r["person"]]["active"] and \
                    (not skill or skill in staff[r["person"]]["skills"]):
                return r["person"]
    return None


def _setup_all(bid: uuid.UUID):
    return (_db(store.business, bid), _db(store.list_items, "staff", bid), _db(store.list_items, "rooms", bid),
            _db(store.hours, bid))


def run_place(bid: uuid.UUID, kind: str, w0: datetime, w1: datetime, customers: List[Dict[str, Any]],
              preferred: Optional[str] = None, why: str = "", *, room_ids: Optional[List[str]] = None,
              length: Optional[int] = None, part: Optional[Dict[str, str]] = None, schedule_for=None,
              rules_for=None, closed_for=None, setup=None, extra_rules=()) -> Dict[str, Any]:
    """B's placing for one request (also used by the plain-English requests, step C): with no preferred person,
    a returning customer's last one under a same-person rule. `schedule_for`/`rules_for` default to the published
    schedules and their rules (absences included); `closed_for` the resources unavailable then."""
    from app.enduser import absences as AB
    from app.enduser import place as P
    business, staff, rooms, hours = setup or _setup_all(bid)
    group = S.customer_key({"customers": customers})
    names = {s["ref"]: s["name"] for s in staff}
    if preferred == "":                      # nobody preferred (not even a returning customer's last person)
        preferred = None
    elif preferred is None:
        rs = _db(store.rule_set, bid)
        preferred = _last_staff(bid, kind, group, rs["rules"] if rs else [], w1)
        if preferred:
            whom = (customers[0].get("name") if customers else None) or "this customer"
            why = f"{names.get(preferred, preferred)} saw {whom} last time"
    every = _db(store.appointments, bid, None, None, False)
    known = S.known_names(hours, rooms, every + [{"type": kind}])
    cache: Dict[Any, Any] = {}

    def published(day):
        if day not in cache:
            cache[day] = _db(store.latest_schedule, bid, day, True)
        return cache[day]

    def published_rules(sched):
        key = ("rules", sched["rule_set_id"])
        if key not in cache:
            built = _db(store.rule_set_by_id, bid, sched["rule_set_id"]) if sched["rule_set_id"] else None
            cache[key] = built["rules"] if built else sched["request"].get("rules", [])
        if ("absences", sched["id"]) not in cache:
            cache[("absences", sched["id"])] = _absence_rules(bid, sched)
        return S.with_absences(cache[key] + list(extra_rules), cache[("absences", sched["id"])])

    def published_closures(sched):
        if ("closed", sched["id"]) not in cache:
            cache[("closed", sched["id"])] = AB.closures(bid, sched)
        return cache[("closed", sched["id"])]

    return P.place(business=business, rooms=rooms, hours=hours, rules_for=rules_for or published_rules, known=known,
                   schedule_for=schedule_for or published, kind=kind, length=length, w0=w0, w1=w1,
                   room_ids=room_ids, group=group, preferred=preferred, preferred_why=why, names=names, part=part,
                   closed_for=closed_for or published_closures)


@router.post("/appointments/place")
def place_appointment(body: PlaceIn, who: Dict[str, Any] = Depends(signed_in)):
    """Finds the earliest time in `window` when an appointment of `type` fits: inside its bookable hours, on a
    free room, keeping every rule, with every existing assignment unchanged. Returns it and up to two
    alternatives (a proposal to confirm), or status "nothing_fits" with what blocks it."""
    bid = who["business_id"]
    business, staff, rooms, hours = _setup_all(bid)
    kind = body.type.strip().lower()
    if not any(h.get("kind") == "bookable" and h["type"] == kind for h in hours):
        types = sorted({h["type"] for h in hours if h.get("kind") == "bookable"})
        raise AppError(400, "not_bookable", f"'{kind}' has no bookable hours" +
                       (f"; bookable types: {', '.join(types)}" if types else "; add bookable hours for it first"))
    w0, w1 = _window(body.window)
    room_ids = body.room_ids or None
    if room_ids and any(r not in {x["id"] for x in rooms} for r in room_ids):
        raise AppError(400, "invalid_input", "room_ids must be your rooms")
    customers = _check({"type": kind, "start": "2000-01-01T00:00", "end": "2000-01-01T00:01",
                        "customers": [c.model_dump() for c in body.customers]}, {})["customers"]
    preferred, why = None, ""
    if body.preferred_staff_id:
        match = [s for s in staff if s["id"] == body.preferred_staff_id and s["active"]]
        if not match:
            raise AppError(400, "invalid_input", "preferred_staff_id is not one of your active staff")
        preferred, why = match[0]["ref"], "as asked"
    out = run_place(bid, kind, w0, w1, customers, preferred, why, room_ids=room_ids, length=body.duration_minutes,
                    setup=(business, staff, rooms, hours))
    if out["status"] != "fits":
        return out
    pid = _db(store.new_proposal, bid, "place", {"type": kind, "customers": customers}, out)
    return {"proposal_id": str(pid), "status": "fits", "tried": out["tried"], "options": [
        {k: v for k, v in o.items() if k not in ("staff_refs", "schedule_id")} for o in out["options"]]}


@router.post("/appointments/place/{proposal_id}/confirm", status_code=201)
def confirm_placement(proposal_id: str, body: Optional[PlaceConfirm] = None,
                      who: Dict[str, Any] = Depends(signed_in)):
    """Books the chosen option (0 = the pick, 1-2 the alternatives) exactly as proposed: the same time, room and
    staff, every other assignment unchanged. It is checked again against the schedule as it is now; if that time
    was taken meanwhile, nothing is booked (409 taken: place it again). The customers are invited."""
    from datetime import date as _date
    from app.enduser import place as P
    from app.scheduling import check as checker
    from app.scheduling.problem import parse
    bid = who["business_id"]
    choice = (body or PlaceConfirm()).option
    prop = _db(store.proposal, bid, _id(proposal_id), "place")
    if prop is None:
        raise AppError(404, "not_found", "no such proposal (it may be used or expired)")
    options = prop["result"]["options"]
    if choice >= len(options):
        raise AppError(400, "invalid_input", f"option must be 0-{len(options) - 1}")
    o = options[choice]
    if _db(store.publishing, bid):
        raise AppError(409, "busy", "the calendars are being updated; try again in a moment")
    business, staff, rooms, hours = _setup_all(bid)
    sched = _db(store.latest_schedule, bid, _date.fromisoformat(o["start"][:10]), True)
    if sched is None:
        raise AppError(409, "taken", "that day's schedule is no longer published; place it again")
    a = {"id": str(uuid.uuid4()), "type": prop["request"]["type"], "start": o["start"], "end": o["end"],
         "room_id": o["room_id"], "customers": prop["request"]["customers"], "status": "booked", "source": "placed"}
    try:
        _not_closed(bid, a, {str(r["id"]): r for r in rooms})
    except AppError:
        raise AppError(409, "taken", "that time no longer fits the schedule as it is now; place it again") from None
    slot = S.appointment_slots([a], rooms)[0]
    slots, assign = P.base(sched)
    rs = _db(store.rule_set_by_id, bid, sched["rule_set_id"])
    req = P.request_with(sched["request"], slots, slot, [])
    known = S.known_names(hours, rooms, _db(store.appointments, bid, None, None, False) + [a])
    req["rules"], _ = S.split_rules(S.with_absences(rs["rules"] if rs else sched["request"].get("rules", []),
                                                    _absence_rules(bid, sched)), req, known)
    p = parse(req, internal=True)   # absences are internal unavailable rules
    people = o["staff_refs"]
    start, end = datetime.fromisoformat(o["start"]), datetime.fromisoformat(o["end"])
    clash = set(people) & P.busy_people(slots, assign, start, end)
    room_taken = any(x.get("resource") == slot.get("resource") and (assign.get(x["id"]) or x.get("required", True))
                     and datetime.fromisoformat(x["start"]) < end and start < datetime.fromisoformat(x["end"])
                     for x in slots)
    rep = checker.check(p, {**assign, slot["id"]: people})
    if clash or room_taken or rep["violations"]:
        raise AppError(409, "taken", "that time no longer fits the schedule as it is now; place it again")
    if not _db(store.use_proposal, bid, prop["id"]):
        raise AppError(409, "used", "this proposal was already confirmed")
    saved = _db(store.save_appointment, bid, a)
    names = {s["ref"]: s["name"] for s in staff}
    s = p.slot[slot["id"]]
    place = {r["ref"]: r["name"] for r in rooms}
    words = (f"{P._fmt(s.start)} {s.type} ({place.get(s.resource, s.resource)}): now "
             f"{', '.join(names.get(x, x) for x in people)}")
    request = {**sched["request"], "slots": list(sched["request"].get("slots", [])) + [slot], "rules": req["rules"]}
    result = {**sched["result"],
              "schedule": sorted(sched["result"].get("schedule", []) + P.rows_for(p, slot["id"], people),
                                 key=lambda x: (x["start"], x["slot"], x["person"])),
              "changes": [{"slot": slot["id"], "start": o["start"], "removed": [], "added": sorted(people),
                           "words": words}],
              "changed_assignments": 0, "rules_met": rep["rules_met"], "soft_score": rep["soft_score"]}
    sid = _db(store.save_schedule, bid, sched["from"], sched["to"], sched["rule_set_id"], "draft", request, result)
    jid = _db(publish.start, bid, sid, "repair")
    return {"appointment": saved, "scheduled": True, "schedule_id": str(sid), "job_id": str(jid) if jid else None,
            "words": o["words"], "changes": [words]}
