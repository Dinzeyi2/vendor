"""Routes for the automations (automations.py): the rules' settings, the waiting list, the log with its proposals
(confirm, dismiss) and undo. Registered on the same router as api.py (imported at its end)."""
from __future__ import annotations

import re
from datetime import date, time as dtime
from typing import Any, Dict, List, Literal, Optional, Union

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from app.enduser import automations as AU
from app.enduser import store
from app.enduser.api import AppError, _db, _id, router, signed_in
from app.enduser.appointments_api import EMAIL

HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class AutomationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Optional[Literal["off", "ask", "auto"]] = None
    batch: Optional[int] = Field(None, ge=1, le=3)
    reply_minutes: Optional[int] = Field(None, ge=15, le=1440)


@router.get("/automations")
def get_automations(who: Dict[str, Any] = Depends(signed_in)):
    """The rules that act on what happens, each with its mode (off, ask first, automatic)."""
    return {"automations": [_db(AU.settings, who["business_id"]), _db(AU.rework_settings, who["business_id"])]}


class ReworkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Optional[Literal["off", "ask", "auto"]] = None
    move_customers: Optional[bool] = None


@router.put("/automations/rework")
def put_rework_rule(body: ReworkIn, who: Dict[str, Any] = Depends(signed_in)):
    """Staff rework: a staff member who declines a shift in their calendar is out for it. Automatic changes only
    staff unless move_customers (then an appointment that needs a new time gets the first one)."""
    return _db(AU.set_rework, who["business_id"], body.mode, body.move_customers)


@router.put("/automations/waitlist")
def put_waitlist_rule(body: AutomationIn, who: Dict[str, Any] = Depends(signed_in)):
    """The waiting-list rule: mode, how many people are offered a slot at once (1-3), minutes to reply."""
    return _db(AU.set_settings, who["business_id"], body.mode, body.batch, body.reply_minutes)


class WaitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(..., max_length=200)
    name: Optional[str] = Field(None, max_length=100)
    type: str = Field(..., min_length=1, max_length=60)
    days: Optional[List[Literal["MO", "TU", "WE", "TH", "FR", "SA", "SU"]]] = Field(None, max_length=7)
    from_time: Optional[str] = None
    to_time: Optional[str] = None
    first_day: Optional[str] = None
    last_day: Optional[str] = None
    move_from: Optional[str] = None


@router.get("/waitlist")
def get_waitlist(who: Dict[str, Any] = Depends(signed_in)):
    """Who is waiting (in the order they joined), with what they want."""
    return {"waitlist": _db(AU.waitlist, who["business_id"])}


@router.post("/waitlist", status_code=201)
def add_to_waitlist(body: WaitIn, who: Dict[str, Any] = Depends(signed_in)):
    """Adds someone to the waiting list: a type, optionally days, times and dates, and optionally a booking of
    theirs they'd give up for an earlier time (move_from)."""
    bid = who["business_id"]
    e = body.model_dump()
    e["email"], e["type"] = e["email"].strip(), e["type"].strip().lower()
    types = sorted({h["type"] for h in _db(store.hours, bid)} | {a["type"] for a in _db(store.appointments, bid)})
    if e["type"] not in types:
        raise AppError(400, "invalid_input", f"'{e['type']}' isn't one of your types" + (
            f": {', '.join(types)}" if types else " (set your hours first)"))
    if not EMAIL.match(e["email"]):
        raise AppError(400, "invalid_input", f"'{e['email']}' isn't an email address")
    for k in ("from_time", "to_time"):
        if e[k] is not None and not HHMM.match(e[k]):
            raise AppError(400, "invalid_input", f"{k} must be a time like 09:00")
    if e["from_time"] and e["to_time"] and dtime.fromisoformat(e["to_time"]) <= dtime.fromisoformat(e["from_time"]):
        raise AppError(400, "invalid_input", "to_time must be after from_time")
    for k in ("first_day", "last_day"):
        if e[k] is not None:
            try:
                date.fromisoformat(e[k])
            except ValueError:
                raise AppError(400, "invalid_input", f"{k} must be a date like 2027-01-05") from None
    if e["move_from"]:
        a = _db(store.appointment, bid, _id(e["move_from"]))
        if a is None or a["status"] != "booked" or e["email"].lower() not in {c["email"].lower()
                                                                              for c in a["customers"]}:
            raise AppError(400, "invalid_input", "move_from must be a booked appointment of this customer")
        e["move_from"] = a["id"]
    return _db(AU.add_waiting, bid, e)


@router.delete("/waitlist/{entry_id}")
def remove_from_waitlist(entry_id: str, who: Dict[str, Any] = Depends(signed_in)):
    if not _db(AU.remove_waiting, who["business_id"], _id(entry_id)):
        raise AppError(404, "not_found", "no such entry waiting")
    return {"removed": entry_id}


@router.get("/actions")
def get_actions(limit: int = Query(50, ge=1, le=200), who: Dict[str, Any] = Depends(signed_in)):
    """What the automations did or propose, newest first: words, who was emailed, and whether it can be undone."""
    return {"actions": _db(AU.actions, who["business_id"], limit)}


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    choices: Dict[str, Union[int, str]] = Field(default_factory=dict)
    choice: Optional[Literal["keep", "put_back"]] = None


@router.post("/actions/{action_id}/confirm")
def confirm_action(action_id: str, body: Optional[ConfirmIn] = None, who: Dict[str, Any] = Depends(signed_in)):
    """Does what a proposal (ask-first mode) says; 409 changed when what it was about changed since. A staff
    rework: `choices` for each appointment that needs a new time ({"u1": 0-2 or "cancel"}, as in chat confirm);
    slots of the hours nobody can take are left open. An edit you made in Google Calendar that breaks a rule:
    `choice` "keep" (the booking stays where you put it, unstaffed until you change something) or "put_back"."""
    return AU.confirm(who["business_id"], _id(action_id), choices=(body.choices if body else {}),
                      choice=(body.choice if body else None))


@router.post("/actions/{action_id}/dismiss")
def dismiss_action(action_id: str, who: Dict[str, Any] = Depends(signed_in)):
    return _db(AU.dismiss, who["business_id"], _id(action_id))


@router.get("/actions/{action_id}/undo")
def preview_undo(action_id: str, who: Dict[str, Any] = Depends(signed_in)):
    """What undoing this step would do, and who would be emailed (nothing changes)."""
    return _db(AU.undo_preview, who["business_id"], _id(action_id))


@router.post("/actions/{action_id}/undo")
def undo_action(action_id: str, who: Dict[str, Any] = Depends(signed_in)):
    """Undoes a step through the same paths as a change by hand; 409 cant_undo with why when it would clash."""
    return AU.undo(who["business_id"], _id(action_id))
