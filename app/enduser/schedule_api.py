"""Milestone 2 endpoints: hours, rules (describe -> answer -> confirm), build, publish to Google Calendar, check.

Registered on the same router as api.py (imported at its end)."""
import uuid
from typing import Any, Dict, List, Optional

from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field

from app.enduser import publish, schedule as S, store
from app.enduser.api import AppError, _db, _id, ai_call, router, signed_in
from app.errors import OperationError


def _bid(who: Dict[str, Any]) -> uuid.UUID:
    return who["business_id"]


def _setup(bid: uuid.UUID):
    business = _db(store.business, bid)
    return business, _db(store.list_items, "staff", bid), _db(store.list_items, "rooms", bid), _db(store.hours, bid)


# -- hours -------------------------------------------------------------------------------------------------
class HoursIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slots: List[Dict[str, Any]] = Field(max_length=S.MAX_HOURS_ENTRIES)


@router.get("/hours")
def get_hours(who: Dict[str, Any] = Depends(signed_in)):
    """The recurring times: [{type, room_id, days, times: [{start, end}]}]."""
    return {"slots": _db(store.hours, _bid(who))}


@router.put("/hours")
def put_hours(body: HoursIn, who: Dict[str, Any] = Depends(signed_in)):
    rooms = {r["id"] for r in _db(store.list_items, "rooms", _bid(who))}
    try:
        slots = S.check_hours(body.slots, rooms)
    except OperationError as exc:
        raise AppError(400, "invalid_input", str(exc)) from None
    _db(store.set_hours, _bid(who), slots)
    return {"slots": slots}


# -- rules ---------------------------------------------------------------------------------------------
def _translate(inputs: Dict[str, Any]) -> Dict[str, Any]:
    from app.scheduling import translate as T
    if not T.enabled():
        raise AppError(503, "translator_not_configured", "the rules translator isn't set up on this server")
    try:
        return T.translate(inputs)
    except OperationError as exc:
        raise AppError(400, "invalid_input", str(exc)) from None
    except T.TranslatorUnavailable as exc:
        raise AppError(503, "translator_unavailable", str(exc)) from None


def _inactive(bid: uuid.UUID, rules: List[Dict[str, Any]]) -> Dict[str, str]:
    """{rule id: "not active yet: no cleanings booked"} for rules that constrain nothing right now."""
    from datetime import date, timedelta
    _, _, rooms, hours = _setup(bid)
    upcoming = _db(store.appointments, bid, date.today() - timedelta(days=1), None)
    every = _db(store.appointments, bid, None, None, False)
    _, off = S.split_rules(rules, S.status_request(hours, rooms, upcoming), S.known_names(hours, rooms, every))
    return {r["id"]: f"not active yet: {why}" for r, why in off}


def _proposal_view(pid: uuid.UUID, result: Dict[str, Any], bid: Optional[uuid.UUID] = None) -> Dict[str, Any]:
    notes = _inactive(bid, result["rules"]) if bid else {}
    confirm = result["confirm"]
    added_notes = [f"\"{w['words']}\" is {notes[w['id']]}" for w in result["words"]
                   if w["id"] in notes and w["id"] in result["added"]]
    if confirm and added_notes:
        confirm += "\n\nNote: " + "; ".join(added_notes) + "."
    return {"proposal_id": str(pid), "status": result["status"], "confirm": confirm,
            "rules": [{**w, "active": w["id"] not in notes, **({"note": notes[w["id"]]} if w["id"] in notes else {})}
                      for w in result["words"]],
            "added": result["added"], "removed": result["removed"],
            "questions": result["questions"], "not_rules": result["not_rules"],
            "unsupported": result["unsupported"], "warnings": result["warnings"]}


def _rules_now(bid: uuid.UUID) -> List[Dict[str, Any]]:
    rs = _db(store.rule_set, bid)
    return rs["rules"] if rs else []


class DescribeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000)


@router.post("/rules/describe")
def describe_rules(body: DescribeIn, who: Dict[str, Any] = Depends(signed_in)):
    """Plain English -> the rules in words, or questions. Nothing is saved until /rules/confirm."""
    business, staff, rooms, hours = _setup(_bid(who))
    try:
        context = S.translate_context(business, staff, rooms, hours)
    except OperationError as exc:
        raise AppError(400, "invalid_input", str(exc)) from None
    req = {"text": body.text, "context": context,
           "rules": _rules_now(_bid(who)), "answers": []}
    ai_call(_bid(who))
    result = _translate({k: v for k, v in req.items() if v or k == "text"} | {"context": req["context"]})
    pid = _db(store.new_proposal, _bid(who), "rules", req, result)
    return _proposal_view(pid, result, _bid(who))


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_id: str = Field(max_length=20)
    answer: str = Field(min_length=1, max_length=1000)


class AnswersIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal_id: str
    answers: List[Answer] = Field(min_length=1, max_length=20)


@router.post("/rules/answer")
def answer_rules(body: AnswersIn, who: Dict[str, Any] = Depends(signed_in)):
    """Answers to the proposal's questions; returns the updated proposal (same id)."""
    p = _db(store.proposal, _bid(who), _id(body.proposal_id), "rules")
    if p is None:
        raise AppError(404, "not_found", "this proposal has expired; describe the rules again")
    asked = {q["id"]: q for q in p["result"]["questions"]}
    unknown = [a.question_id for a in body.answers if a.question_id not in asked]
    if unknown:
        raise AppError(400, "invalid_input", f"no question {unknown[0]} in this proposal")
    req = dict(p["request"])
    req["answers"] = req.get("answers", []) + [{"question": asked[a.question_id]["question"],
                                                 "about": asked[a.question_id]["about"], "answer": a.answer}
                                                for a in body.answers]
    ai_call(_bid(who))
    result = _translate({k: v for k, v in req.items() if v or k in ("text", "context")})
    _db(store.update_proposal, p["id"], req, result)
    return _proposal_view(p["id"], result, _bid(who))


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal_id: str


@router.post("/rules/confirm")
def confirm_rules(body: ConfirmIn, who: Dict[str, Any] = Depends(signed_in)):
    """Saves the proposal's rules as the business's rules (a new version)."""
    p = _db(store.proposal, _bid(who), _id(body.proposal_id), "rules")
    if p is None:
        raise AppError(404, "not_found", "this proposal has expired or was already confirmed")
    if p["result"]["status"] == "needs_answers":
        raise AppError(409, "needs_answers", "answer the questions first")
    if not _db(store.use_proposal, _bid(who), p["id"]):
        raise AppError(409, "already_confirmed", "this proposal was already confirmed")
    rs = _db(store.save_rule_set, _bid(who), p["result"]["rules"], p["request"]["text"])
    return _rules_view(rs, who)


def _rules_view(rs: Optional[Dict[str, Any]], who: Dict[str, Any]) -> Dict[str, Any]:
    from app.scheduling import rules as R
    if not rs:
        return {"version": 0, "rules": []}
    business, staff, _, hours = _setup(_bid(who))
    names = {s["ref"]: s["name"] for s in staff}
    notes = _inactive(_bid(who), rs["rules"])
    return {"version": rs["version"], "rules": [
        {"id": r["id"], "words": R.words(r, lambda x: names.get(x, x), S.group_word(business, hours)),
         "active": r["id"] not in notes, **({"note": notes[r["id"]]} if r["id"] in notes else {}),
         "block": r} for r in rs["rules"]]}


@router.get("/rules")
def get_rules(who: Dict[str, Any] = Depends(signed_in)):
    return _rules_view(_db(store.rule_set, _bid(who)), who)


@router.delete("/rules/{rule_id}")
def delete_rule(rule_id: str, who: Dict[str, Any] = Depends(signed_in)):
    rules = _rules_now(_bid(who))
    if not any(r["id"] == rule_id for r in rules):
        raise AppError(404, "not_found", "no such rule")
    rs = _db(store.save_rule_set, _bid(who), [r for r in rules if r["id"] != rule_id], None)
    return _rules_view(rs, who)


# -- build, publish, check ----------------------------------------------------------------------------
class BuildIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_: str = Field(alias="from")
    to: str


def _build(inputs: Dict[str, Any]) -> Dict[str, Any]:
    from app.registry import WORKERS
    from app.workers import WorkerFailure
    try:
        return WORKERS["scheduling"].call("cognex_scheduling.build", inputs, S.BUILD_SECONDS + 40)
    except WorkerFailure as exc:
        if exc.error_type == "invalid_input":
            raise AppError(400, "invalid_input", str(exc).split("; last stderr:")[0]) from None
        raise AppError(503, "build_failed", "the schedule couldn't be built just now; try again") from None


@router.post("/schedule/build")
def build_schedule(body: BuildIn, who: Dict[str, Any] = Depends(signed_in)):
    """Builds a draft for the dates (nothing is written to Google until /schedule/publish)."""
    bid = _bid(who)
    business, staff, rooms, hours = _setup(bid)
    rs = _db(store.rule_set, bid)
    try:
        first, last = S.window(body.from_, body.to)
        inputs = S.request(business, staff, rooms, hours, rs["rules"] if rs else [], first, last,
                           _db(store.appointments, bid, first, last))
    except OperationError as exc:
        raise AppError(400, "invalid_input", str(exc)) from None
    from app.enduser import absences as AB
    from app.enduser.appointments_api import _repair
    inputs, result = AB.apply_to_build(bid, {**inputs, "_first": first, "_last": last}, _build, _repair)
    _, off = S.split_rules(rs["rules"] if rs else [], inputs,
                           S.known_names(hours, rooms, _db(store.appointments, bid, None, None, False)))
    status = "conflict" if result.get("status") == "conflict" else "draft"
    sid = _db(store.save_schedule, bid, first, last, rs["id"] if rs else None, status, inputs, result)
    from app.scheduling import rules as R
    names = {s["ref"]: s["name"] for s in staff}
    return {"schedule_id": str(sid), "from": first.isoformat(), "to": last.isoformat(),
            **S.summary(result, staff, rooms, bid),
            "not_active": [{"words": R.words(r, lambda x: names.get(x, x), business.get("group_label") or ""),
                            "why": why} for r, why in off]}


@router.get("/schedule")
def get_schedule(day: Optional[str] = None, who: Dict[str, Any] = Depends(signed_in)):
    """The newest schedule (covering `day`, a date, if given), with its status and shifts."""
    from datetime import date
    try:
        d = date.fromisoformat(day) if day else None
    except ValueError:
        raise AppError(400, "invalid_input", "day must be a date like 2026-03-02") from None
    sched = _db(store.latest_schedule, _bid(who), d)
    if sched is None:
        raise AppError(404, "not_found", "no schedule yet")
    _, staff, rooms, _ = _setup(_bid(who))
    return {"schedule_id": str(sched["id"]), "from": sched["from"].isoformat(), "to": sched["to"].isoformat(),
            "published_at": sched["published_at"], **S.summary(sched["result"], staff, rooms, _bid(who)),
            "state": sched["status"]}


class PublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schedule_id: str


@router.post("/schedule/publish", status_code=202)
def publish_schedule(body: PublishIn, who: Dict[str, Any] = Depends(signed_in)):
    """Writes the schedule into Google Calendar in the background; poll /schedule/publish/{job_id}."""
    bid = _bid(who)
    sched = _db(store.schedule, bid, _id(body.schedule_id))
    if sched is None:
        raise AppError(404, "not_found", "no such schedule")
    if sched["status"] == "conflict":
        raise AppError(409, "conflict", "this schedule has a conflict; change the rules and build again")
    c = _db(store.connection, bid)
    if not c or c["status"] != "ok":
        raise AppError(409, "calendar_not_connected", "connect Google Calendar first (sign in with Google again)")
    jid = _db(publish.start, bid, sched["id"])
    if jid is None:
        raise AppError(409, "busy", "a publish is already running; wait for it to finish")
    return {"job_id": str(jid), "status": "queued"}


@router.get("/schedule/publish/{job_id}")
def publish_status(job_id: str, who: Dict[str, Any] = Depends(signed_in)):
    j = _db(store.job, _bid(who), _id(job_id))
    if j is None:
        raise AppError(404, "not_found", "no such publish job")
    return j


@router.get("/schedule/{schedule_id}/check")
def check_schedule(schedule_id: str, who: Dict[str, Any] = Depends(signed_in)):
    """Reads the staff calendars back from Google and checks them against the schedule and every rule."""
    from app.enduser import connection, gcal
    sched = _db(store.schedule, _bid(who), _id(schedule_id))
    if sched is None:
        raise AppError(404, "not_found", "no such schedule")
    try:
        return publish.check(_bid(who), sched["id"])
    except connection.NeedsReconnect:
        raise AppError(409, "calendar_not_connected", "sign in with Google again to reconnect the calendar") from None
    except gcal.CalendarError as exc:
        raise AppError(502, "google_error", str(exc)) from None


@router.delete("/calendars")
def delete_calendars(who: Dict[str, Any] = Depends(signed_in)):
    """Removes every calendar Cognex created for this business from Google (and their events)."""
    from app.enduser import connection
    try:
        n = publish.remove_calendars(_bid(who))
    except connection.NeedsReconnect:
        raise AppError(409, "calendar_not_connected", "sign in with Google again to reconnect the calendar") from None
    return {"deleted_calendars": n}
