"""Calendar helpers: recurring slot templates (rrule), closed days (public holidays and listed dates), and
.ics export (one calendar per person).

A slot template is one repeating slot:
    {"id": "exam-dt1", "repeat": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "from": "2026-03-01", "until": "2026-03-31",
     "start": "09:00", "end": "09:45", "resource": "downtown-1", "type": "exam"}
`repeat` is an iCalendar RRULE (without DTSTART); `until` is inclusive, or give `count`. Each occurrence
becomes a slot "<id>-<YYYY-MM-DD>T<HHMM>". Occurrences on a closed day (closed_on_holidays, closed_dates)
are left out; slots listed explicitly are kept as given.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from app.errors import OperationError

MAX_OCCURRENCES = 5000
TEMPLATE_KEYS = {"id", "repeat", "from", "until", "count", "start", "end", "resource", "location", "type", "group",
                 "required"}
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _date(v: Any, where: str) -> date:
    if not isinstance(v, str):
        raise OperationError(f"{where} must be a date like 2026-03-01")
    try:
        return date.fromisoformat(v[:10])
    except ValueError:
        raise OperationError(f"{where} '{v}' isn't a date like 2026-03-01") from None


def holiday_dates(spec: Any, years: Iterable[int], where: str = "closed_on_holidays") -> Dict[date, str]:
    """Public holidays: spec is a country code ("US") or {"country": "US", "subdiv": "CA"}."""
    import holidays
    if isinstance(spec, str):
        spec = {"country": spec}
    if not isinstance(spec, dict) or not isinstance(spec.get("country"), str):
        raise OperationError(f"{where} must be a country code like \"US\", or {{\"country\": \"US\", \"subdiv\": \"CA\"}}")
    try:
        found = holidays.country_holidays(spec["country"].upper(), subdiv=spec.get("subdiv"), years=sorted(set(years)))
    except NotImplementedError:
        raise OperationError(f"{where}: no public holidays are known for country '{spec['country']}'; use a "
                             f"two-letter code such as US, GB, FR, DE, CA, AU") from None
    except Exception as exc:  # noqa: BLE001 - an unknown subdivision
        raise OperationError(f"{where}: {str(exc)[:200]}") from None
    return {d: str(n) for d, n in sorted(found.items())}


def closed_days(inputs: Dict[str, Any], years: Iterable[int]) -> Dict[date, str]:
    """{date: why} for closed_dates and closed_on_holidays."""
    out: Dict[date, str] = {}
    if inputs.get("closed_on_holidays") is not None:
        out.update(holiday_dates(inputs["closed_on_holidays"], years))
    listed = inputs.get("closed_dates") or []
    if not isinstance(listed, list):
        raise OperationError("closed_dates must be a list of dates like 2026-12-24")
    for i, v in enumerate(listed):
        out[_date(v, f"closed_dates[{i}]")] = "closed"
    return out


def _minutes(v: Any, where: str) -> Tuple[int, int]:
    if not isinstance(v, str) or not HHMM.match(v):
        raise OperationError(f"{where} must be a time like 09:00")
    h, m = v.split(":")
    return int(h), int(m)


def _template_years(t: Dict[str, Any], i: int) -> Set[int]:
    start = _date(t.get("from"), f"slot_templates[{i}].from")
    end = _date(t["until"], f"slot_templates[{i}].until") if t.get("until") else start + timedelta(days=366)
    return set(range(start.year, end.year + 1))


def template_years(inputs: Dict[str, Any]) -> Set[int]:
    years: Set[int] = set()
    for i, t in enumerate(inputs.get("slot_templates") or []):
        if isinstance(t, dict):
            years |= _template_years(t, i)
    return years


def expand(templates: Any, closed: Dict[date, str]) -> List[Dict[str, Any]]:
    """Slot templates -> slot objects (closed days left out)."""
    from dateutil.rrule import rrulestr
    if templates is None:
        return []
    if not isinstance(templates, list):
        raise OperationError("slot_templates must be a list of templates")
    out: List[Dict[str, Any]] = []
    for i, t in enumerate(templates):
        where = f"slot_templates[{i}]"
        if not isinstance(t, dict):
            raise OperationError(f"{where} must be an object")
        extra = set(t) - TEMPLATE_KEYS
        if extra:
            raise OperationError(f"{where}: unknown field(s) {sorted(extra)}; a template has {sorted(TEMPLATE_KEYS)}")
        tid = t.get("id")
        if not isinstance(tid, str) or not tid:
            raise OperationError(f"{where}.id must be a non-empty string")
        rule = t.get("repeat")
        if not isinstance(rule, str) or not rule.upper().startswith("FREQ=") or "DTSTART" in rule.upper():
            raise OperationError(f"{where}.repeat must be an RRULE such as FREQ=WEEKLY;BYDAY=MO,WE (no DTSTART)")
        first = _date(t.get("from"), f"{where}.from")
        sh, sm = _minutes(t.get("start"), f"{where}.start")
        eh, em = _minutes(t.get("end"), f"{where}.end")
        length = (eh * 60 + em) - (sh * 60 + sm)
        if length <= 0:
            length += 24 * 60   # ends the next day (a night shift)
        text = rule
        if "UNTIL=" not in rule.upper() and "COUNT=" not in rule.upper():
            if t.get("count") is not None:
                if not isinstance(t["count"], int) or not 1 <= t["count"] <= MAX_OCCURRENCES:
                    raise OperationError(f"{where}.count must be 1 to {MAX_OCCURRENCES}")
                text += f";COUNT={t['count']}"
            elif t.get("until"):
                last = _date(t["until"], f"{where}.until")
                text += f";UNTIL={last:%Y%m%d}T235959"
            else:
                raise OperationError(f"{where}: give until (a date) or count")
        try:
            rr = rrulestr(f"RRULE:{text}", dtstart=datetime(first.year, first.month, first.day, sh, sm))
        except (ValueError, TypeError) as exc:
            raise OperationError(f"{where}.repeat: {str(exc)[:200]}") from None
        n = 0
        for start in rr:
            n += 1
            if n > MAX_OCCURRENCES:
                raise OperationError(f"{where} makes more than {MAX_OCCURRENCES} slots; shorten its range")
            if start.date() in closed:
                continue
            slot = {"id": f"{tid}-{start:%Y-%m-%dT%H%M}", "start": start.isoformat(timespec="minutes"),
                    "end": (start + timedelta(minutes=length)).isoformat(timespec="minutes")}
            for k in ("resource", "location", "type", "group", "required"):
                if t.get(k) is not None:
                    slot[k] = t[k]
            out.append(slot)
    return out


def ics(p, assign: Dict[str, List[str]], calendar_name: str = "Cognex schedule") -> Dict[str, str]:
    """One .ics calendar per person with their slots (floating local times, as the slots were given)."""
    from icalendar import Calendar, Event
    stamp = datetime.now(timezone.utc).replace(microsecond=0)
    by_person: Dict[str, List[Any]] = {}
    for s in p.slots:
        for pid in assign.get(s.id, []):
            by_person.setdefault(pid, []).append(s)
    out = {}
    for pid, slots in sorted(by_person.items()):
        cal = Calendar()
        cal.add("prodid", "-//Cognex//Scheduling//EN")
        cal.add("version", "2.0")
        cal.add("x-wr-calname", f"{calendar_name}: {p.name(pid)}")
        for s in sorted(slots, key=lambda s: s.s):
            ev = Event()
            where = s.resource or s.location
            ev.add("summary", (s.type or "Shift").capitalize() + (f" ({where})" if where else ""))
            ev.add("dtstart", s.start)
            ev.add("dtend", s.end)
            ev.add("dtstamp", stamp)
            ev.add("uid", f"{s.id}.{pid}@cognex")
            if s.location:
                ev.add("location", s.location)
            cal.add_component(ev)
        out[pid] = cal.to_ical().decode("utf-8")
    return out
