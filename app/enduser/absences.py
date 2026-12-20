"""Absences (APP_PLAN.md section 7, step C): anything the business has can be unavailable for a time: a staff
member ("Hana is sick on Tuesday") or a resource: a room, chair, car, van, machine... ("Room 2 is closed Thursday",
"Van 1 is in the shop"). The records in app_absences are the source of truth; each names one `resource` (a staff
or resource ref) and its `kind`.

  staff     an internal `unavailable` rule (only repair's internal parse takes it; the solver is unchanged)
  resource  its slots in that time are taken out of the schedule (nothing is booked or staffed there; placing
            and every confirm treat it as taken)

Every repair, placing and confirm of a schedule adds the absences overlapping it (`for_schedule`, `closures`); a
rebuild leaves out the slots of the fixed hours that were left open because of one (and, for a resource, every
fixed-hours slot on it then) and applies the staff absences through repair (`apply_to_build`). Removing an absence
puts those slots back (chat_api.delete_absence)."""
from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.enduser import store
from app.enduser.api import _db

STAFF, RESOURCE = "staff", "resource"


def _d(x: Any) -> date:
    return x if isinstance(x, date) and not hasattr(x, "hour") else date.fromisoformat(str(x)[:10])


def rule(a: Dict[str, Any]) -> Dict[str, Any]:
    """A staff absence as the internal rule."""
    return {"id": a["id"], "rule": "unavailable", "person": a["resource"], "from": a["from"], "to": a["to"]}


def in_range(bid: uuid.UUID, first: Any, last: Any) -> List[Dict[str, Any]]:
    return _db(store.absences, bid, _d(first), _d(last))


def for_schedule(bid: uuid.UUID, sched: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The staff absence rules overlapping a schedule's days."""
    return [rule(a) for a in in_range(bid, sched["from"], sched["to"]) if a["kind"] == STAFF]


def closures(bid: uuid.UUID, sched: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The resources unavailable during a schedule's days: [{id, resource, from, to}]."""
    return [{k: a[k] for k in ("id", "resource", "from", "to")}
            for a in in_range(bid, sched["from"], sched["to"]) if a["kind"] == RESOURCE]


def overlaps(c: Dict[str, Any], ref: Optional[str], start: Any, end: Any) -> bool:
    s, e = (x if isinstance(x, datetime) else datetime.fromisoformat(x) for x in (start, end))
    return c["resource"] == ref and datetime.fromisoformat(c["from"]) < e and s < datetime.fromisoformat(c["to"])


def closed(found: List[Dict[str, Any]], ref: Optional[str], start: Any, end: Any) -> Optional[Dict[str, Any]]:
    """The closure keeping resource `ref` unavailable in [start, end), if any."""
    return next((c for c in found if overlaps(c, ref, start, end)), None)


def slot_key(x: Dict[str, Any]) -> Tuple:
    return (x.get("start"), x.get("end"), x.get("resource"), x.get("type"))


def _fixed(x: Dict[str, Any]) -> bool:
    return not str(x.get("id", "")).startswith("a-")          # appointment slots are a-<appointment id>


def keep_slot(x: Dict[str, Any], absences: List[Dict[str, Any]], gone=None) -> bool:
    """False for a fixed-hours slot left open because of one of these absences, or on a resource unavailable
    then."""
    gone = gone if gone is not None else {slot_key(y) for a in absences for y in a.get("left_open", [])}
    if slot_key(x) in gone:
        return False
    return not (_fixed(x) and any(a.get("kind") == RESOURCE and overlaps(a, x.get("resource"), x["start"], x["end"])
                                  for a in absences))


def without_left_open(request: Dict[str, Any], absences: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The request with the slots left open because of these absences (and the fixed-hours slots on a resource
    unavailable then) taken out (fixed hours become dated slots, so one day's slot can be left out)."""
    from app.scheduling.problem import with_templates
    from app.errors import OperationError
    if not any(a.get("left_open") or a.get("kind") == RESOURCE for a in absences):
        return request
    try:
        every = [dict(x) for x in with_templates(request, allow_empty=True)]
    except OperationError:                                    # the templates make no slot on these days
        every = [dict(x) for x in request.get("slots", [])]
    gone = {slot_key(y) for a in absences for y in a.get("left_open", [])}
    out = {k: v for k, v in request.items() if k != "slot_templates"}
    out["slots"] = [x for x in every if keep_slot(x, absences, gone)]
    return out


def apply_to_build(bid: uuid.UUID, inputs: Dict[str, Any], build: Callable[[Dict[str, Any]], Dict[str, Any]],
                   repair: Callable[..., Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Builds `inputs` keeping the absences of its days: (inputs as saved, result)."""
    first, last = inputs.get("_first"), inputs.get("_last")
    inputs = {k: v for k, v in inputs.items() if not k.startswith("_")}
    found = in_range(bid, first, last) if first and last else []
    if not found:
        return inputs, build(inputs)
    inputs = without_left_open(inputs, found)
    if "slot_templates" not in inputs and not inputs.get("slots"):   # nothing left to staff on these days
        return inputs, {"status": "optimal", "schedule": [], "rules_met": [], "soft_score": None}
    result = build(inputs)
    rules = [rule(a) for a in found if a["kind"] == STAFF]
    if result.get("status") == "conflict" or not rules:
        return inputs, result
    fixed = repair({"request": inputs, "result": result}, [{"add_rule": r} for r in rules], inputs.get("rules", []))
    saved = {**inputs, "rules": list(inputs.get("rules", [])) + rules}
    if fixed.get("status") == "conflict":
        return saved, fixed
    return saved, {**result, **{k: v for k, v in fixed.items() if k in ("schedule", "status", "rules_met",
                                                                       "soft_score", "unstaffed")}}
