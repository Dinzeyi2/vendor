"""A scheduling request (people, resources, slots, rules) checked and turned into a Problem.

Every mistake is reported as an OperationError (-> 400 invalid_input) that names the field and, for an
unknown id, the ids that exist, so a builder (or an LLM) can fix the request.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from jsonschema import Draft202012Validator

from app.errors import OperationError
from app.scheduling import rules as R

MAX_PEOPLE, MAX_SLOTS, MAX_RULES, MAX_PAIRS = 300, 5000, 300, 500_000
DEFAULT_LIMIT_S, MAX_LIMIT_S = 10.0, 60.0
VALIDATORS = {name: Draft202012Validator(schema) for name, schema in {**R.SCHEMAS, **R.INTERNAL}.items()}


@dataclass(frozen=True)
class Person:
    id: str
    name: str
    skills: frozenset


@dataclass(frozen=True)
class Resource:
    id: str
    type: Optional[str]
    location: Optional[str]


@dataclass(frozen=True)
class Slot:
    index: int
    id: str
    start: datetime
    end: datetime
    s: int                 # minutes since the problem's first day (comparisons and sorting)
    e: int
    resource: Optional[str]
    location: Optional[str]
    type: Optional[str]
    group: Optional[str]
    required: bool

    @property
    def weekday(self) -> str:
        return R.DAYS[self.start.weekday()]

    @property
    def day(self) -> date:
        return self.start.date()

    def overlaps(self, other: "Slot") -> bool:
        return self.s < other.e and other.s < self.e


@dataclass
class Problem:
    people: List[Person]
    resources: Dict[str, Resource]
    slots: List[Slot]
    rules: List[Dict[str, Any]]     # validated, each with an "id"
    person: Dict[str, Person] = field(default_factory=dict)
    slot: Dict[str, Slot] = field(default_factory=dict)
    group_label: str = ""           # what a slot group is ("patient"), for the plain words

    def name(self, pid: str) -> str:
        p = self.person.get(pid)
        return p.name if p else pid

    def hard_rules(self) -> List[Dict[str, Any]]:
        return [r for r in self.rules if r["rule"] not in R.SOFT]

    def soft_rules(self) -> List[Dict[str, Any]]:
        return [r for r in self.rules if r["rule"] in R.SOFT]

    def words(self, r: Dict[str, Any]) -> str:
        return R.words(r, self.name, self.group_label)


# -- which slots and people a rule is about (shared by the model and the checker) ------------------------
def rule_slots(p: Problem, r: Dict[str, Any]) -> List[Slot]:
    """The slots a rule's filters select (all slots when it has none); several filters must all match."""
    out = []
    ids = set(r["slots"]) if r.get("slots") else None
    for s in p.slots:
        if r.get("slot") and s.id != r["slot"]:
            continue
        if ids is not None and s.id not in ids:
            continue
        if r.get("slot_type") and s.type != r["slot_type"]:
            continue
        if r.get("resource") and s.resource != r["resource"]:
            continue
        if r.get("resource_type") and (s.resource is None or p.resources[s.resource].type != r["resource_type"]):
            continue
        if r.get("location") and s.location != r["location"]:
            continue
        if r.get("days") and s.weekday not in r["days"]:
            continue
        if r.get("rule") == "prefer" and (r.get("from") or r.get("to")) and not within_hours(r, s):
            continue
        out.append(s)
    return out


def within_hours(r: Dict[str, Any], s: Slot) -> bool:
    """The slot starts at or after the rule's `from` and ends by its `to` (time of day)."""
    day0 = datetime(s.start.year, s.start.month, s.start.day)
    start = int((s.start - day0).total_seconds() // 60)
    end = int((s.end - day0).total_seconds() // 60)
    return not (r.get("from") and start < _minutes(r["from"])) and not (r.get("to") and end > _minutes(r["to"]))


def rule_people(p: Problem, r: Dict[str, Any]) -> List[str]:
    return [r["person"]] if r.get("person") else [x.id for x in p.people]


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def allows(r: Dict[str, Any], s: Slot) -> bool:
    """An `available` rule allows this slot: on one of its days, inside its hours, at one of its locations,
    on one of its dates and not on an excluded date."""
    if r.get("days") and s.weekday not in r["days"]:
        return False
    if not within_hours(r, s):
        return False
    if r.get("locations") and s.location not in r["locations"]:
        return False
    if r.get("dates") and s.day.isoformat() not in r["dates"]:
        return False
    if r.get("except_dates") and s.day.isoformat() in r["except_dates"]:
        return False
    return True


def away(r: Dict[str, Any], s: Slot) -> bool:
    """An `unavailable` rule covers this slot (they overlap in time)."""
    return s.start < datetime.fromisoformat(r["to"]) and datetime.fromisoformat(r["from"]) < s.end


def period_key(s: Slot, period: str) -> Tuple:
    if period == "day":
        return (s.day,)
    if period == "week":
        y, w, _ = s.day.isocalendar()
        return (y, w)
    return (s.day.year, s.day.month)


def group_slots(p: Problem, r: Dict[str, Any]) -> Dict[str, List[Slot]]:
    """prefer same_person: the groups it covers and their slots (a group of one slot is always kept)."""
    out: Dict[str, List[Slot]] = {}
    for s in rule_slots(p, r):
        if s.group is not None and (r.get("all_groups") or s.group == r.get("group")):
            out.setdefault(s.group, []).append(s)
    return {g: ss for g, ss in out.items() if len(ss) > 1}


# -- parsing ------------------------------------------------------------------------------------------------
def _list(inputs: Dict[str, Any], key: str, limit: int, required: bool = True) -> List[Dict[str, Any]]:
    v = inputs.get(key)
    if v is None and not required:
        return []
    if not isinstance(v, list) or (required and not v):
        raise OperationError(f"input '{key}' must be a non-empty list of objects")
    if len(v) > limit:
        raise OperationError(f"input '{key}' has {len(v)} items; the limit is {limit}")
    for i, item in enumerate(v):
        if not isinstance(item, dict):
            raise OperationError(f"{key}[{i}] must be an object")
    return v


def _id(item: Dict[str, Any], where: str) -> str:
    v = item.get("id")
    if not isinstance(v, str) or not v or len(v) > 100:
        raise OperationError(f"{where}.id must be a non-empty string (at most 100 characters)")
    return v


def _opt_str(item: Dict[str, Any], key: str, where: str) -> Optional[str]:
    v = item.get(key)
    if v is not None and (not isinstance(v, str) or not v):
        raise OperationError(f"{where}.{key} must be a non-empty string")
    return v


def _when(v: Any, where: str) -> datetime:
    if not isinstance(v, str):
        raise OperationError(f"{where} must be an ISO date-time like 2026-03-02T09:00")
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        raise OperationError(f"{where} '{v}' isn't an ISO date-time like 2026-03-02T09:00") from None
    return t.replace(tzinfo=None)   # local wall-clock time: days and hours in rules are read from it


def _unknown(kind: str, value: str, known: Iterable[str], where: str) -> OperationError:
    names = sorted(known)
    shown = ", ".join(names[:20]) + (" ..." if len(names) > 20 else "")
    return OperationError(f"{where}: unknown {kind} '{value}'; {kind}s are: {shown}")


def precheck(inputs: Dict[str, Any]) -> None:
    """The manifest precheck: the whole request is checked in the API process before any credit is taken
    (raises OperationError with the reason)."""
    parse(inputs)
    options(inputs)


def options(inputs: Dict[str, Any]) -> Tuple[float, bool]:
    """time_limit_s (default 10, at most 60) and deterministic (one search thread)."""
    limit = inputs.get("time_limit_s", DEFAULT_LIMIT_S)
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not 0 < limit <= MAX_LIMIT_S:
        raise OperationError(f"input 'time_limit_s' must be a number of seconds, more than 0 and at most {MAX_LIMIT_S:g}")
    deterministic = inputs.get("deterministic", False)
    if not isinstance(deterministic, bool):
        raise OperationError("input 'deterministic' must be true or false")
    if not isinstance(inputs.get("ics", False), bool):
        raise OperationError("input 'ics' must be true or false")
    return float(limit), deterministic



def with_templates(inputs: Dict[str, Any], allow_empty: bool = False) -> List[Dict[str, Any]]:
    """The listed slots plus those the slot templates make (closed days left out). `allow_empty`: a stored week
    with no slot left (its only booking cancelled) is no slots, not an error."""
    from app.scheduling import calendar
    listed = _list(inputs, "slots", MAX_SLOTS, required=not inputs.get("slot_templates") and not allow_empty)
    if not inputs.get("slot_templates"):
        return listed
    made = calendar.expand(inputs["slot_templates"], calendar.closed_days(inputs, calendar.template_years(inputs)))
    out = listed + made
    if not out:
        raise OperationError("the slot templates make no slots (every occurrence is on a closed day?)")
    if len(out) > MAX_SLOTS:
        raise OperationError(f"{len(out)} slots (with the templates); the limit is {MAX_SLOTS}")
    return out


def group_label(inputs: Dict[str, Any]) -> str:
    v = inputs.get("group_label", "")
    if not isinstance(v, str) or len(v) > 40:
        raise OperationError('input \'group_label\' must be a short word for a slot group, such as "patient"')
    return v.strip()


def parse_people(inputs: Dict[str, Any]) -> List[Person]:
    people: List[Person] = []
    for i, item in enumerate(_list(inputs, "people", MAX_PEOPLE)):
        pid = _id(item, f"people[{i}]")
        skills = item.get("skills") or []
        if not isinstance(skills, list) or not all(isinstance(x, str) and x for x in skills):
            raise OperationError(f"people[{i}].skills must be a list of strings")
        name = _opt_str(item, "name", f"people[{i}]") or pid
        people.append(Person(pid, name, frozenset(skills)))
    if len({x.id for x in people}) != len(people):
        raise OperationError("people: two people have the same id")
    return people


def parse_resources(inputs: Dict[str, Any]) -> Dict[str, Resource]:
    resources: Dict[str, Resource] = {}
    for i, item in enumerate(_list(inputs, "resources", 1000, required=False)):
        rid = _id(item, f"resources[{i}]")
        if rid in resources:
            raise OperationError(f"resources: two resources have the id '{rid}'")
        resources[rid] = Resource(rid, _opt_str(item, "type", f"resources[{i}]"),
                                  _opt_str(item, "location", f"resources[{i}]"))
    return resources


def parse(inputs: Dict[str, Any], internal: bool = False) -> Problem:
    if not isinstance(inputs, dict):
        raise OperationError("inputs must be an object with people, slots and rules")
    people = parse_people(inputs)
    resources = parse_resources(inputs)
    raw_slots = with_templates(inputs)
    starts = [_when(item.get("start"), f"slots[{i}].start") for i, item in enumerate(raw_slots)]
    origin = min(starts)
    origin = datetime(origin.year, origin.month, origin.day)
    slots: List[Slot] = []
    for i, item in enumerate(raw_slots):
        where = f"slots[{i}]"
        sid = _id(item, where)
        start, end = starts[i], _when(item.get("end"), f"{where}.end")
        if end <= start:
            raise OperationError(f"{where} ({sid}) ends before it starts")
        res = _opt_str(item, "resource", where)
        if res is not None and res not in resources:
            raise _unknown("resource", res, resources, f"{where} ({sid})")
        loc = _opt_str(item, "location", where)
        if res is not None and resources[res].location:
            if loc is not None and loc != resources[res].location:
                raise OperationError(f"{where} ({sid}) says location '{loc}' but its resource '{res}' is at "
                                     f"'{resources[res].location}'")
            loc = resources[res].location
        required = item.get("required", True)
        if not isinstance(required, bool):
            raise OperationError(f"{where}.required must be true or false")
        slots.append(Slot(i, sid, start, end, int((start - origin).total_seconds() // 60),
                          int((end - origin).total_seconds() // 60), res, loc, _opt_str(item, "type", where),
                          _opt_str(item, "group", where), required))
    if len({s.id for s in slots}) != len(slots):
        raise OperationError("slots: two slots have the same id")
    if len(people) * len(slots) > MAX_PAIRS:
        raise OperationError(f"{len(people)} people x {len(slots)} slots is more than {MAX_PAIRS} combinations; "
                             f"split the schedule (by location or week)")
    p = Problem(people, resources, slots, [], {x.id: x for x in people}, {s.id: s for s in slots},
                group_label=group_label(inputs))
    names = Names.of(p)
    p.rules = [check_rule(r, i, names, internal) for i, r in enumerate(_list(inputs, "rules", MAX_RULES, required=False))]
    if len({r["id"] for r in p.rules}) != len(p.rules):
        raise OperationError("rules: two rules have the same id")
    return p


@dataclass(frozen=True)
class Names:
    """What a rule may name: the ids and values a request defines (from a Problem, or from the translator's
    context when there are no slots yet)."""
    person: Dict[str, Person]
    slots: frozenset
    resources: Dict[str, Resource]
    resource_types: frozenset
    locations: frozenset
    slot_types: frozenset
    skills: frozenset
    groups: frozenset

    @classmethod
    def of(cls, p: Problem) -> "Names":
        return cls(p.person, frozenset(p.slot), p.resources,
                   frozenset(x.type for x in p.resources.values() if x.type),
                   frozenset(s.location for s in p.slots if s.location),
                   frozenset(s.type for s in p.slots if s.type),
                   frozenset(k for x in p.people for k in x.skills),
                   frozenset(s.group for s in p.slots if s.group))


def check_rule(r: Dict[str, Any], i: int, n: Names, internal: bool = False) -> Dict[str, Any]:
    """One rule block checked against its schema and the request's names; returns it with an id."""
    where = f"rules[{i}]"
    kind = r.get("rule")
    if kind not in R.SCHEMAS and not (internal and kind in R.INTERNAL):
        raise OperationError(f"{where}.rule must be one of: {', '.join(R.SCHEMAS)} (got {kind!r})")
    errors = sorted(VALIDATORS[kind].iter_errors(r), key=lambda e: list(e.absolute_path))
    if errors:
        e = errors[0]
        at = ".".join(str(x) for x in e.absolute_path)
        raise OperationError(f"{where} ({kind}){('.' + at) if at else ''}: {e.message}")
    r = {**r, "id": r.get("id") or f"r{i + 1}"}
    where = f"{where} ({r['id']}, {kind})"
    for key in ("person",):
        if r.get(key) and r[key] not in n.person:
            raise _unknown("person", r[key], n.person, where)
    for key in ("with", "people"):
        for pid in r.get(key) or []:
            if pid not in n.person:
                raise _unknown("person", pid, n.person, where)
    for sid in ([r["slot"]] if r.get("slot") else []) + list(r.get("slots") or []):
        if sid not in n.slots:
            raise _unknown("slot", sid, n.slots, where)
    if r.get("resource") and r["resource"] not in n.resources:
        raise _unknown("resource", r["resource"], n.resources, where)
    if r.get("resource_type") and r["resource_type"] not in n.resource_types:
        raise _unknown("resource type", r["resource_type"], n.resource_types, where)
    if r.get("location") and r["location"] not in n.locations:
        raise _unknown("location", r["location"], n.locations, where)
    for loc in r.get("locations") or [] if kind == "available" else []:
        if loc not in n.locations:
            raise _unknown("location", loc, n.locations, where)
    if r.get("slot_type") and r["slot_type"] not in n.slot_types:
        raise _unknown("slot type", r["slot_type"], n.slot_types, where)
    if r.get("skill") and r["skill"] not in n.skills:
        raise _unknown("skill", r["skill"], n.skills, where)
    if kind == "always_with" and r["person"] in r["with"]:
        raise OperationError(f"{where}: a person can't be their own partner")
    if kind == "prefer":
        group_form = bool(r.get("same_person"))
        if group_form == bool(r.get("person")):
            raise OperationError(f"{where}: give either person (with the slots to get or avoid), or "
                                 f"same_person: true with group or all_groups")
        if group_form and bool(r.get("group")) == bool(r.get("all_groups")):
            raise OperationError(f"{where}: give either group or all_groups: true")
        if r.get("group") and r["group"] not in n.groups:
            raise _unknown("group", r["group"], n.groups, where)
    if kind == "unavailable":
        start, end = _when(r["from"], f"{where}.from"), _when(r["to"], f"{where}.to")
        if end <= start:
            raise OperationError(f"{where}: 'to' must be after 'from'")
        r = {**r, "from": start.isoformat(timespec="minutes"), "to": end.isoformat(timespec="minutes")}
    if kind == "prefer" and (r.get("from") or r.get("to")) and r.get("same_person"):
        raise OperationError(f"{where}: from/to are for a person's preference, not for same_person")
    if kind in ("available", "prefer") and r.get("from") and r.get("to") and r["from"] >= r["to"]:
        raise OperationError(f"{where}: 'from' must be before 'to'")
    return r
