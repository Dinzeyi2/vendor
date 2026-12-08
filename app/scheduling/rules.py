"""The rule blocks: one small JSON object per rule, with a JSON schema for each.

A frontend renders a schema as fill-in-the-blanks; an LLM writing rule blocks can only produce valid ones.
`words()` says a rule back in plain English (for confirmation and for conflict explanations).
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List

DAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
DAY_NAMES = {"MO": "Mon", "TU": "Tue", "WE": "Wed", "TH": "Thu", "FR": "Fri", "SA": "Sat", "SU": "Sun"}
TIME = {"type": "string", "pattern": r"^(([01]\d|2[0-3]):[0-5]\d|24:00)$", "description": "HH:MM, 24-hour"}
DATE = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$", "description": "YYYY-MM-DD"}
ID = {"type": "string", "minLength": 1, "maxLength": 100}
IDS = {"type": "array", "items": ID, "minItems": 1, "maxItems": 300, "uniqueItems": True}
WEEKDAYS = {"type": "array", "items": {"enum": DAYS}, "minItems": 1, "uniqueItems": True,
            "description": "days of the week: MO TU WE TH FR SA SU"}
SLOT_FILTERS = {
    "slot_type": {**ID, "description": "only slots of this type (\"appointment\", \"shift\"...)"},
    "resource": {**ID, "description": "only slots on this resource"},
    "resource_type": {**ID, "description": "only slots on resources of this type (\"chair\"...)"},
    "location": {**ID, "description": "only slots at this location"},
    "days": WEEKDAYS,
}
SCOPE = {"enum": ["location", "slot"], "default": "location",
         "description": "location: the same location at an overlapping time; slot: the very same slot"}


def _rule(name: str, title: str, props: Dict[str, Any], required: List[str], example: Dict[str, Any],
          soft: bool = False) -> Dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": title,
        "type": "object",
        "additionalProperties": False,
        "required": ["rule", *required],
        "properties": {"rule": {"const": name},
                       "id": {**ID, "description": "your name for this rule (default r1, r2...)"},
                       "note": {"type": "string", "maxLength": 300}, **props},
        "x-soft": soft,
        "examples": [example],
    }


SCHEMAS: Dict[str, Dict[str, Any]] = {
    "available": _rule(
        "available", "[person] is only available [days], [from]-[to]",
        {"person": ID, "days": WEEKDAYS, "from": TIME, "to": TIME,
         "locations": {**IDS, "description": "only at these locations"},
         "dates": {"type": "array", "items": DATE, "minItems": 1, "description": "only on these dates"},
         "except_dates": {"type": "array", "items": DATE, "minItems": 1, "description": "never on these dates"}},
        ["person"], {"rule": "available", "person": "lee", "days": ["MO", "TU", "WE", "TH"]}),
    "requires": _rule(
        "requires", "[slots] need [count] people with [skill]",
        {"slot": {**ID, "description": "one slot by id"}, **{k: v for k, v in SLOT_FILTERS.items()},
         "count": {"type": "integer", "minimum": 0, "maximum": 50}, "skill": ID},
        ["count"], {"rule": "requires", "slot_type": "appointment", "count": 1, "skill": "dentist"}),
    "max_per_period": _rule(
        "max_per_period", "at most [count] [slots or days] per [period] for [person or everyone]",
        {"person": {**ID, "description": "one person (default: everyone, each on their own)"},
         "count": {"type": "integer", "minimum": 0, "maximum": 10000},
         "period": {"enum": ["day", "week", "month"]},
         "unit": {"enum": ["slots", "days"], "default": "slots",
                  "description": "slots: slots worked; days: days with any slot worked"},
         **{k: v for k, v in SLOT_FILTERS.items()}},
        ["count", "period"],
        {"rule": "max_per_period", "count": 2, "period": "month", "unit": "days", "days": ["SA"]}),
    "buffer_after": _rule(
        "buffer_after", "[minutes] free after every [slot type] on [resource]",
        {"minutes": {"type": "integer", "minimum": 1, "maximum": 1440}, **{k: v for k, v in SLOT_FILTERS.items()
                                                                         if k != "days"}},
        ["minutes"], {"rule": "buffer_after", "minutes": 15, "resource_type": "chair"}),
    "always_with": _rule(
        "always_with", "[person] is always scheduled with one of [people]",
        {"person": ID, "with": IDS, "scope": SCOPE},
        ["person", "with"], {"rule": "always_with", "person": "trainee", "with": ["patel", "kim"]}),
    "never_together": _rule(
        "never_together", "[people] are never scheduled together",
        {"people": {**IDS, "minItems": 2}, "scope": {**SCOPE, "enum": ["location", "slot", "time"],
                                                     "description": SCOPE["description"] +
                                                     "; time: an overlapping time anywhere"}},
        ["people"], {"rule": "never_together", "people": ["ann", "bob"]}),
    "min_rest": _rule(
        "min_rest", "at least [hours] between [slots or days] for [person or everyone]",
        {"person": {**ID, "description": "one person (default: everyone)"},
         "hours": {"type": "number", "exclusiveMinimum": 0, "maximum": 168},
         "between": {"enum": ["slots", "days"], "default": "slots",
                     "description": "slots: between any two slots (shifts); days: between one working day's "
                                    "last slot and a later day's first"},
         "slot_type": SLOT_FILTERS["slot_type"]},
        ["hours"], {"rule": "min_rest", "hours": 11, "between": "days"}),
    "prefer": _rule(
        "prefer", "prefer [person] gets/avoids [slots] or works only [slots]; or: each [group] keeps the same person",
        {"person": ID, "slots": IDS, **{k: v for k, v in SLOT_FILTERS.items()},
         "from": {**TIME, "description": "only slots that start at or after this time of day"},
         "to": {**TIME, "description": "only slots that end by this time of day"},
         "mode": {"enum": ["get", "avoid", "only"], "default": "get",
                  "description": "get: these slots; avoid: not these slots; only: none but these slots"},
         "group": {**ID, "description": "the slots of this group (a patient, a project) keep the same person"},
         "all_groups": {"type": "boolean", "description": "every group keeps the same person"},
         "same_person": {"const": True},
         "skill": {**ID, "description": "with groups: the same person among those with this skill"},
         "weight": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10}},
        [], {"rule": "prefer", "all_groups": True, "same_person": True, "skill": "hygienist", "weight": 10},
        soft=True),
}
SOFT = {name for name, s in SCHEMAS.items() if s["x-soft"]}

# Rules Cognex writes itself (never listed in GET /v1/schedule/rules): repair's "person_unavailable" change.
DATETIME = {"type": "string", "minLength": 10, "maxLength": 40, "description": "local ISO date-time"}
INTERNAL: Dict[str, Dict[str, Any]] = {
    "unavailable": _rule("unavailable", "[person] is away from [from] to [to]",
                         {"person": ID, "from": DATETIME, "to": DATETIME}, ["person", "from", "to"],
                         {"rule": "unavailable", "person": "lee", "from": "2026-03-03T00:00", "to": "2026-03-04T00:00"}),
}


def catalog() -> Dict[str, Any]:
    """GET /v1/schedule/rules: every rule block's schema and an example."""
    return {"rules": [{"rule": name, "title": s["title"], "soft": s["x-soft"], "schema": s,
                       "example": s["examples"][0]} for name, s in SCHEMAS.items()],
            "notes": ["Every rule except prefer is hard: a returned schedule always keeps it.",
                      "Slot filters (slot_type, resource, resource_type, location, days) narrow a rule; "
                      "several filters must all match."]}


# -- plain words ----------------------------------------------------------------------------------------
def _days(days: List[str]) -> str:
    idx = sorted(DAYS.index(d) for d in days)
    if len(idx) > 2 and idx == list(range(idx[0], idx[-1] + 1)):
        return f"{DAY_NAMES[DAYS[idx[0]]]}-{DAY_NAMES[DAYS[idx[-1]]]}"
    return ", ".join(DAY_NAMES[DAYS[i]] for i in idx)


def _slots(r: Dict[str, Any]) -> str:
    parts = []
    if r.get("slot"):
        parts.append(f"slot {r['slot']}")
    if r.get("slot_type"):
        parts.append(f"every {r['slot_type']}")
    if r.get("resource"):
        parts.append(f"on {r['resource']}")
    if r.get("resource_type"):
        parts.append(f"on every {r['resource_type']}")
    if r.get("location"):
        parts.append(f"at {r['location']}")
    if r.get("days"):
        parts.append(f"on {_days(r['days'])}")
    return " ".join(parts)


def _hours(r: Dict[str, Any]) -> str:
    """A time-of-day window in words: 09:00-12:00, before 12:00, from 17:00."""
    a, b = r.get("from"), r.get("to")
    if a and b and a != "00:00":
        return f"{a}-{b}" if b != "24:00" else f"from {a}"
    if b:
        return f"before {b}" if b != "24:00" else ""
    return f"from {a}" if a and a != "00:00" else ""


def words(r: Dict[str, Any], name: Callable[[str], str] = lambda x: x, group_label: str = "") -> str:
    """The rule in plain English; `name` turns ids into display names; `group_label` names a slot group
    ("patient": "each patient keeps the same hygienist")."""
    k = r["rule"]
    if k == "available":
        bits = []
        if r.get("days"):
            bits.append(_days(r["days"]))
        if _hours(r):
            bits.append(_hours(r))
        if r.get("locations"):
            bits.append("at " + " or ".join(r["locations"]))
        if r.get("dates"):
            bits.append("on " + ", ".join(r["dates"][:5]) + (" ..." if len(r["dates"]) > 5 else ""))
        text = f"{name(r['person'])} works only " + (" ".join(bits) if bits else "when listed")
        if r.get("except_dates"):
            text += ", never on " + ", ".join(r["except_dates"][:5])
        return text
    if k == "requires":
        who = f"{r['count']} {r['skill']}" + ("" if r["count"] == 1 else "s") if r.get("skill") else \
            f"{r['count']} " + ("person" if r["count"] == 1 else "people")
        return f"{(_slots(r) or 'every slot').capitalize()} needs {who}"
    if k == "max_per_period":
        unit = ("day" if r.get("unit") == "days" else "slot") + ("" if r["count"] == 1 else "s")
        what = _slots({k2: v for k2, v in r.items() if k2 != "days"})
        if r.get("days") and unit == "days":
            unit = " or ".join(DAY_NAMES[d] + "s" for d in r["days"]) if len(r["days"]) < 3 else \
                f"days ({_days(r['days'])})"
        elif r.get("days"):
            what = (what + f" on {_days(r['days'])}").strip()
        who = name(r["person"]) if r.get("person") else "each person"
        return f"At most {r['count']} {unit}{(' of ' + what) if what else ''} per {r['period']} for {who}"
    if k == "buffer_after":
        where = _slots({k2: v for k2, v in r.items() if k2 != "slot_type"})
        return f"{r['minutes']} minutes free after every {r.get('slot_type') or 'booking'}{(' ' + where) if where else ''}"
    if k == "always_with":
        others = " or ".join(name(p) for p in r["with"])
        where = "in the same slot" if r.get("scope") == "slot" else "at the same location and time"
        return f"{name(r['person'])} always works with {others} ({where})"
    if k == "never_together":
        where = {"slot": "in the same slot", "time": "at the same time"}.get(r.get("scope") or "",
                                                                           "at the same location and time")
        return f"{' and '.join(name(p) for p in r['people'])} never work together ({where})"
    if k == "min_rest":
        who = name(r["person"]) if r.get("person") else "everyone"
        between = "working days" if r.get("between") == "days" else (r.get("slot_type") or "slot") + "s"
        return f"At least {r['hours']:g} hours between {between} for {who}"
    if k == "unavailable":
        return f"{name(r['person'])} is away from {r['from'].replace('T', ' ')} to {r['to'].replace('T', ' ')}"
    if k == "prefer":
        if r.get("same_person"):
            whom = f"the same {r['skill']}" if r.get("skill") else "the same person"
            label = group_label or "group"
            groups = f"{label} {r['group']}" if r.get("group") else f"each {label}"
            return f"Prefer that {groups} keeps {whom} (weight {r.get('weight', 10)})"
        verb = {"avoid": "avoids", "only": "works only"}.get(r.get("mode") or "", "gets")
        what = ("slots " + ", ".join(r["slots"][:5])) if r.get("slots") else (_slots(r) or "slots")
        if _hours(r):
            what = what + " " + _hours(r)
        return f"Prefer that {name(r['person'])} {verb} {what} (weight {r.get('weight', 10)})"
    return k
