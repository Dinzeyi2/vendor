"""POST /v1/schedule/free_slots: the open slots for live booking. Plain Python, no solver: per resource, the
bookings (each followed by its buffer) are sorted and merged, and the gaps inside the opening hours are cut
into slots on a time grid. O(bookings log bookings + slots returned).

    {"resources": ["chair-1", "chair-2"], "bookings": [{"resource": "chair-1", "start": ..., "end": ...}],
     "slot_length": 45, "window": {"start": "2026-03-02T00:00", "end": "2026-03-07T00:00"},
     "step": 15, "buffer_after": 15, "open_hours": [{"days": ["MO", "TU"], "from": "09:00", "to": "17:00"}],
     "closed_on_holidays": "US", "closed_dates": ["2026-03-04"], "limit": 1000}
    -> {"free": [{"resource", "start", "end"}], "count", "truncated", "closed"}

A slot starting at t is free on a resource when it lies inside the opening hours of its day (not a closed
day), and [t, t + slot_length + buffer_after) doesn't overlap any booking's [start, end + buffer_after):
so the buffer is kept after the new slot as well as after every booking. Start times are on a grid of
`step` minutes from midnight (default: slot_length).
"""
from __future__ import annotations

import bisect
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Tuple

from app.errors import OperationError
from app.scheduling import calendar
from app.scheduling import rules as R

MAX_BOOKINGS, MAX_RESOURCES, MAX_DAYS = 100_000, 1000, 366
DEFAULT_LIMIT, MAX_LIMIT = 1000, 10_000


def _when(v: Any, where: str) -> datetime:
    if not isinstance(v, str):
        raise OperationError(f"{where} must be an ISO date-time like 2026-03-02T09:00")
    try:
        return datetime.fromisoformat(v).replace(tzinfo=None)
    except ValueError:
        raise OperationError(f"{where} '{v}' isn't an ISO date-time like 2026-03-02T09:00") from None


def _abs_minutes(v: Any, where: str, days: Dict[str, int]) -> int:
    """Minutes since 0001-01-01 for a local date-time. "YYYY-MM-DDTHH:MM" (what booking systems send) is
    read directly, with each date converted once; anything else goes through fromisoformat."""
    if isinstance(v, str) and len(v) == 16 and v[10] in "T " and v[13] == ":":
        d = days.get(v[:10])
        if d is None:
            try:
                d = days[v[:10]] = date.fromisoformat(v[:10]).toordinal()
            except ValueError:
                raise OperationError(f"{where} '{v}' isn't an ISO date-time like 2026-03-02T09:00") from None
        h, m = v[11:13], v[14:16]
        if h.isdigit() and m.isdigit() and int(h) < 24 and int(m) < 60:
            return d * 1440 + int(h) * 60 + int(m)
    t = _when(v, where)
    return t.toordinal() * 1440 + t.hour * 60 + t.minute


def _int(inputs: Dict[str, Any], key: str, default: Any, lo: int, hi: int) -> int:
    v = inputs.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise OperationError(f"input '{key}' must be a whole number of minutes from {lo} to {hi}"
                             if key != "limit" else f"input 'limit' must be from {lo} to {hi}")
    return v


def _hhmm(v: Any, where: str) -> int:
    if not isinstance(v, str) or not (calendar.HHMM.match(v) or v == "24:00"):
        raise OperationError(f"{where} must be a time like 09:00 (or 24:00)")
    h, m = v.split(":")
    return int(h) * 60 + int(m)


def parse(inputs: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(inputs, dict):
        raise OperationError("inputs must be an object with resources, slot_length and window")
    raw = inputs.get("resources")
    if not isinstance(raw, list) or not raw or len(raw) > MAX_RESOURCES:
        raise OperationError(f"input 'resources' must be a list of 1 to {MAX_RESOURCES} resource ids (or objects with id)")
    resources = []
    for i, r in enumerate(raw):
        rid = r.get("id") if isinstance(r, dict) else r
        if not isinstance(rid, str) or not rid:
            raise OperationError(f"resources[{i}] must be an id or an object with id")
        resources.append(rid)
    if len(set(resources)) != len(resources):
        raise OperationError("resources: an id appears twice")
    window = inputs.get("window")
    if not isinstance(window, dict):
        raise OperationError("input 'window' must be {start, end} (ISO date-times)")
    w0, w1 = _when(window.get("start"), "window.start"), _when(window.get("end"), "window.end")
    if w1 <= w0:
        raise OperationError("window.end must be after window.start")
    if (w1 - w0).days > MAX_DAYS:
        raise OperationError(f"the window is longer than {MAX_DAYS} days")
    length = _int(inputs, "slot_length", None, 1, 1440)
    step = _int(inputs, "step", length, 1, 1440)
    buffer = _int(inputs, "buffer_after", 0, 0, 1440)
    limit = _int(inputs, "limit", DEFAULT_LIMIT, 1, MAX_LIMIT)
    hours = inputs.get("open_hours")
    if hours is None:
        hours = [{"from": "00:00", "to": "24:00"}]
    if not isinstance(hours, list) or not hours:
        raise OperationError("input 'open_hours' must be a list of {days, from, to}")
    opening = []
    for i, h in enumerate(hours):
        if not isinstance(h, dict) or set(h) - {"days", "from", "to"}:
            raise OperationError(f"open_hours[{i}] must be {{days, from, to}}")
        days = h.get("days") or R.DAYS
        if not isinstance(days, list) or not all(d in R.DAYS for d in days):
            raise OperationError(f"open_hours[{i}].days must use MO TU WE TH FR SA SU")
        a, b = _hhmm(h.get("from", "00:00"), f"open_hours[{i}].from"), _hhmm(h.get("to", "24:00"), f"open_hours[{i}].to")
        if b <= a:
            raise OperationError(f"open_hours[{i}]: 'to' must be after 'from'")
        opening.append(({R.DAYS.index(d) for d in days}, a, b))
    bookings = inputs.get("bookings") or []
    if not isinstance(bookings, list) or len(bookings) > MAX_BOOKINGS:
        raise OperationError(f"input 'bookings' must be a list of at most {MAX_BOOKINGS} {{resource, start, end}}")
    busy: Dict[str, List[Tuple[int, int]]] = {r: [] for r in resources}   # minutes since 0001-01-01
    days: Dict[str, int] = {}
    for i, b in enumerate(bookings):
        mine = busy.get(b.get("resource")) if isinstance(b, dict) else None
        if mine is None:
            if not isinstance(b, dict) or not isinstance(b.get("resource"), str):
                raise OperationError(f"bookings[{i}] must be {{resource, start, end}}")
            raise OperationError(f"bookings[{i}]: unknown resource '{b['resource']}'; resources are: "
                                 + ", ".join(sorted(busy)[:20]))
        s = _abs_minutes(b.get("start"), f"bookings[{i}].start", days)
        e = _abs_minutes(b.get("end"), f"bookings[{i}].end", days)
        if e <= s:
            raise OperationError(f"bookings[{i}] ends before it starts")
        mine.append((s, e))
    years = range(w0.year, w1.year + 1)
    closed = calendar.closed_days(inputs, years)
    return {"resources": resources, "w0": w0, "w1": w1, "length": length, "step": step, "buffer": buffer,
            "limit": limit, "opening": opening, "busy": busy, "closed": closed}


def precheck(inputs: Dict[str, Any]) -> None:
    parse(inputs)


def free_slots(inputs: Dict[str, Any]) -> Dict[str, Any]:
    started = time.monotonic()
    q = parse(inputs)
    origin = datetime(q["w0"].year, q["w0"].month, q["w0"].day)
    base0 = origin.toordinal() * 1440
    mins = lambda t: int((t - origin).total_seconds() // 60)  # noqa: E731
    w0, w1 = mins(q["w0"]), mins(q["w1"])
    length, step, buf, limit = q["length"], q["step"], q["buffer"], q["limit"]
    # the open intervals of the window, in minutes from the first day's midnight
    open_iv: List[Tuple[int, int]] = []
    day, last = origin.date(), q["w1"].date()
    while day <= last:
        if day not in q["closed"]:
            base = mins(datetime(day.year, day.month, day.day))
            for days, a, b in q["opening"]:
                if day.weekday() in days:
                    lo, hi = max(base + a, w0), min(base + b, w1)
                    if hi > lo:
                        open_iv.append((lo, hi))
        day += timedelta(days=1)
    open_iv.sort()
    merged_open: List[List[int]] = []
    for lo, hi in open_iv:
        if merged_open and lo <= merged_open[-1][1]:
            merged_open[-1][1] = max(merged_open[-1][1], hi)
        else:
            merged_open.append([lo, hi])
    found: List[Tuple[int, int, str]] = []
    truncated = False
    for ri, res in enumerate(q["resources"]):
        iv = sorted((s - base0, e - base0 + buf) for s, e in q["busy"][res])
        merged: List[List[int]] = []
        for s, e in iv:
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        starts = [m[0] for m in merged]
        ends = [m[1] for m in merged]
        n = len(merged)
        mine = 0
        for os_, oe in merged_open:
            j = bisect.bisect_right(ends, os_)   # the first busy interval still running after opening
            lo = os_
            while lo < oe:
                nxt = starts[j] if j < n else None
                hi_t = oe - length if nxt is None else min(oe - length, nxt - length - buf)
                t = lo + (-lo % step)   # on the grid: multiples of step from the first day's midnight
                while t <= hi_t:
                    found.append((t, ri, res))
                    mine += 1
                    if mine > limit:
                        break
                    t += step
                if mine > limit or nxt is None or nxt >= oe:
                    break
                lo = max(lo, ends[j])
                j += 1
            if mine > limit:
                truncated = True
                break
    found.sort()
    if len(found) > limit:
        truncated, found = True, found[:limit]
    at = lambda m: (origin + timedelta(minutes=m)).isoformat(timespec="minutes")  # noqa: E731
    in_window = {d: why for d, why in q["closed"].items() if q["w0"].date() <= d <= q["w1"].date()}
    return {"free": [{"resource": res, "start": at(t), "end": at(t + length)} for t, _, res in found],
            "count": len(found), "truncated": truncated,
            "closed": [{"date": d.isoformat(), "why": why} for d, why in sorted(in_window.items())],
            "search_ms": round((time.monotonic() - started) * 1000, 1)}
