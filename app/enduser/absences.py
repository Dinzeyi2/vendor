"""Staff absences (APP_PLAN.md section 7, step C): the records in app_absences are the source of truth.

An absence is an internal `unavailable` rule (only repair's internal parse takes it; the solver is unchanged). Every
repair, placing and confirm of a schedule adds the absences overlapping it (`for_schedule`); a rebuild leaves out the
slots of the fixed hours that were left open because of one and then applies the absences through repair
(`apply_to_build`). Removing an absence puts those slots back (chat_api.delete_absence)."""
from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Callable, Dict, List, Tuple

from app.enduser import store
from app.enduser.api import _db


def _d(x: Any) -> date:
    return x if isinstance(x, date) and not hasattr(x, "hour") else date.fromisoformat(str(x)[:10])


def rule(a: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": a["id"], "rule": "unavailable", "person": a["person"], "from": a["from"], "to": a["to"]}


def in_range(bid: uuid.UUID, first: Any, last: Any) -> List[Dict[str, Any]]:
    return _db(store.absences, bid, _d(first), _d(last))


def for_schedule(bid: uuid.UUID, sched: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The absence rules overlapping a schedule's days."""
    return [rule(a) for a in in_range(bid, sched["from"], sched["to"])]


def slot_key(x: Dict[str, Any]) -> Tuple:
    return (x.get("start"), x.get("end"), x.get("resource"), x.get("type"))


def without_left_open(request: Dict[str, Any], absences: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The request with the slots left open because of these absences taken out (fixed hours become dated slots
    when there are any, so one day's slot can be left out)."""
    from app.scheduling.problem import with_templates
    gone = {slot_key(x) for a in absences for x in a.get("left_open", [])}
    if not gone:
        return request
    out = {k: v for k, v in request.items() if k != "slot_templates"}
    out["slots"] = [dict(x) for x in with_templates(request) if slot_key(x) not in gone]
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
    result = build(inputs)
    if result.get("status") == "conflict":
        return inputs, result
    rules = [rule(a) for a in found]
    fixed = repair({"request": inputs, "result": result}, [{"add_rule": r} for r in rules], inputs.get("rules", []))
    saved = {**inputs, "rules": list(inputs.get("rules", [])) + rules}
    if fixed.get("status") == "conflict":
        return saved, fixed
    return saved, {**result, **{k: v for k, v in fixed.items() if k in ("schedule", "status", "rules_met",
                                                                       "soft_score", "unstaffed")}}
