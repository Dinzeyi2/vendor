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
    request["rules"], _ = S.split_rules(rs["rules"] if rs else sched["request"].get("rules", []), request, known)
    result = _repair(sched, changes, request["rules"])
    if result.get("status") == "conflict":
        c = result.get("conflicts") or {}
        raise AppError(409, "does_not_fit", "this doesn't fit the rules: " + "; ".join(c.get("words", [])))
    out = save()
    sid = _db(store.save_schedule, bid, sched["from"], sched["to"], sched["rule_set_id"], "draft", request, result)
    jid = _db(publish.start, bid, sid, "repair")
    return {"appointment": out, "scheduled": True, "schedule_id": str(sid), "job_id": str(jid) if jid else None,
            "changes": [c["words"] for c in result.get("changes", [])]}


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
    bid = who["business_id"]
    rooms = _rooms(bid)
    a = _check({**body.model_dump(), "id": str(uuid.uuid4()), "status": "booked", "source": "manual"}, rooms)
    slot = S.appointment_slots([a], list(rooms.values()))[0]
    req = _published_request(bid, a["start"])
    slots = (_slots_now(req) if req else []) + [slot]
    return _apply(bid, a["start"], [{"add_slot": slot}], slots, lambda: _db(store.save_appointment, bid, a))


@router.patch("/appointments/{appointment_id}")
def move(appointment_id: str, body: AppointmentPatch, who: Dict[str, Any] = Depends(signed_in)):
    """Moves an appointment (new time or room) or changes its customers. The customer is notified; so are the
    staff whose shifts change. A new day must be in the same published schedule (or in none)."""
    bid = who["business_id"]
    old = _db(store.appointment, bid, _id(appointment_id))
    if old is None or old["status"] != "booked":
        raise AppError(404, "not_found", "no such booked appointment")
    rooms = _rooms(bid)
    a = _check({**old, **body.model_dump(exclude_unset=True)}, rooms)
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
    if old is None or old["status"] != "booked":
        raise AppError(404, "not_found", "no such booked appointment")
    gone = {**old, "status": "cancelled"}
    req = _published_request(bid, old["start"])
    sid = S.slot_id(old["id"])
    if req is None or not any(s["id"] == sid for s in req.get("slots", [])):
        return {"appointment": _db(store.save_appointment, bid, gone), "scheduled": False}
    slots = [s for s in _slots_now(req) if s["id"] != sid]
    return _apply(bid, old["start"], [{"remove_slot": sid}], slots, lambda: _db(store.save_appointment, bid, gone))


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
