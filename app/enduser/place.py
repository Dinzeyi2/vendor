"""Placing an appointment (APP_PLAN.md section 7, step B): the earliest time in a bookable window that keeps every
rule and changes nobody else's work, plus up to two alternatives, or "nothing fits" with what blocks it.

With the published schedule fixed, the only freedom is who staffs the new appointment, so each candidate time is
decided exactly, without the solver:
  1. candidates: the type's bookable hours inside the requested window, on its rooms, where `free_slots` finds
     the room free (room clashes, opening hours, holidays), earliest first, never in the past;
  2. for each, every staffing the slot needs (its `requires` counts and skills, from the people free then) is
     run through the independent checker that every schedule already passes, with the whole schedule plus the
     new slot. A staffing with no violation keeps every rule with every existing assignment unchanged; among
     those the best preference score wins (so "each patient keeps the same hygienist", and the preferred
     person, count);
  3. the first time that fits is the pick, unless the preferred person (asked for, or the returning customer's
     last one when a same-person rule applies) fits later in the window: then that is the pick and the earlier
     time an alternative. Alternatives never overlap the pick.
When nothing fits, the reasons say which rule or resource blocked the times tried.
"""
from __future__ import annotations

import itertools
import time
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app.enduser import schedule as S
from app.scheduling import check as checker
from app.scheduling import free_slots as F
from app.scheduling import rules as R
from app.errors import OperationError
from app.scheduling.problem import parse, rule_slots, with_templates

STEP_MINUTES = 15
BUDGET_SECONDS = 8.0
MAX_STAFFINGS = 400          # staffings checked per candidate (people free at that time, choose the needed count)
OPTIONS = 3
NEW = "a-new"                # the new slot's id while placing (the appointment's own id once booked)
PREFER_WEIGHT = 10


MAX_DAY_REASONS = 5


def _day(d: date) -> str:
    return d.strftime("%A %d %b").replace(" 0", " ")


def _taken(taken: List[Dict[str, Any]], ref: str, a: datetime, b: datetime) -> str:
    """When a room is taken between a and b, merged: "15:00-16:30, 16:45-17:00"."""
    spans = sorted((max(a, datetime.fromisoformat(x["start"])), min(b, datetime.fromisoformat(x["end"])))
                   for x in taken if x["resource"] == ref)
    merged: List[List[datetime]] = []
    for s0, s1 in spans:
        if s1 <= s0:
            continue
        if merged and s0 <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], s1)
        else:
            merged.append([s0, s1])
    if not merged:
        return "in short pieces only"
    return ", ".join(f"{x.strftime('%H:%M')}-{y.strftime('%H:%M')}" for x, y in merged)


def away(rules: List[Dict[str, Any]], start: datetime, end: datetime) -> set:
    """The people an absence (an `unavailable` rule with from/to) keeps out of [start, end)."""
    out = set()
    for r in rules:
        if r.get("rule") == "unavailable" and r.get("from") and r.get("to"):
            if datetime.fromisoformat(r["from"]) < end and start < datetime.fromisoformat(r["to"]):
                out.add(r["person"])
    return out


def _part_words(part: Dict[str, str]) -> str:
    return part["name"] if part["name"] in ("morning", "afternoon", "evening") else f"hours {part['from']}-{part['to']}"


def now_local(tz: str) -> datetime:
    return datetime.now(ZoneInfo(tz)).replace(tzinfo=None, second=0, microsecond=0)


def _fmt(d: datetime) -> str:
    return f"{d:%a} {d.day} {d:%b %H:%M}"


def base(sched: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
    """A published schedule's slots (templates made into slots) and who works each."""
    req = sched["request"]                    # no slot left (the week's only booking cancelled): nothing to staff
    slots = [dict(x) for x in with_templates(req, allow_empty=True)]
    assign: Dict[str, List[str]] = {}
    for r in sched["result"].get("schedule", []):
        assign.setdefault(r["slot"], []).append(r["person"])
    return slots, assign


def request_with(sched_request: Dict[str, Any], slots: List[Dict[str, Any]], new: Dict[str, Any],
                 rules: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"people": sched_request["people"], "resources": sched_request.get("resources", []),
            "slots": slots + [new], "rules": rules,
            **({"group_label": sched_request["group_label"]} if sched_request.get("group_label") else {})}


def rows_for(p, slot_id: str, people: List[str]) -> List[Dict[str, Any]]:
    """Schedule rows for one slot, in the build's row format."""
    s = p.slot[slot_id]
    return [{"slot": s.id, "person": pid, "start": s.start.isoformat(timespec="minutes"),
             "end": s.end.isoformat(timespec="minutes"),
             **{k: v for k, v in (("resource", s.resource), ("location", s.location), ("type", s.type),
                                  ("group", s.group)) if v is not None}} for pid in sorted(people)]


def staffings(p, slot_id: str, busy: set) -> Tuple[List[Tuple[str, ...]], Optional[str]]:
    """Every staffing the slot needs from the people free at its time: (staffings, why none) ."""
    s = p.slot[slot_id]
    needs = [r for r in p.rules if r["rule"] == "requires" and s in rule_slots(p, r)]
    count = sum(r["count"] for r in needs) if needs else 1
    free = [q.id for q in p.people if q.id not in busy]
    for r in needs:
        if r.get("skill"):
            have = [pid for pid in free if r["skill"] in p.person[pid].skills]
            if len(have) < r["count"]:
                return [], f"no {r['skill']} free" if r["count"] == 1 else f"fewer than {r['count']} {r['skill']}s free"
    if len(free) < count:
        return [], "nobody free" if count == 1 else f"fewer than {count} people free"
    out = []
    for combo in itertools.combinations(free, count):
        if all(sum(r["skill"] in p.person[pid].skills for pid in combo) >= r["count"] for r in needs if r.get("skill")):
            out.append(combo)
            if len(out) >= MAX_STAFFINGS:
                break
    return out, None if out else "nobody free with the skills it needs"


def busy_people(slots: List[Dict[str, Any]], assign: Dict[str, List[str]], start: datetime, end: datetime) -> set:
    out = set()
    for x in slots:
        if assign.get(x["id"]) and datetime.fromisoformat(x["start"]) < end and start < datetime.fromisoformat(x["end"]):
            out.update(assign[x["id"]])
    return out


def place(*, business: Dict[str, Any], rooms: List[Dict[str, Any]], hours: List[Dict[str, Any]],
          rules_for: Callable[[Dict[str, Any]], List[Dict[str, Any]]], known: Dict[str, set],
          schedule_for: Callable[[date], Optional[Dict[str, Any]]],
          kind: str, length: Optional[int], w0: datetime, w1: datetime, room_ids: Optional[List[str]],
          group: Optional[str], preferred: Optional[str], preferred_why: str = "",
          names: Optional[Dict[str, str]] = None, budget: float = BUDGET_SECONDS,
          now: Optional[datetime] = None, part: Optional[Dict[str, str]] = None,
          closed_for: Optional[Callable[[Dict[str, Any]], List[Dict[str, Any]]]] = None) -> Dict[str, Any]:
    """{"options": [...], "why": [...], "tried": n}. `schedule_for(day)` is the published schedule covering a day,
    `rules_for(schedule)` the rules it was built with (the same rules a repair of it uses, absences included).
    `part` ({name, from, to}, e.g. the afternoon 12:00-17:00) narrows every day of the window to those hours.
    `closed_for(schedule)`: the resources unavailable then ([{resource, from, to}], absences.closures): taken."""
    started = time.monotonic()
    names = names or {}
    who = lambda ref: names.get(ref, ref)  # noqa: E731
    windows = [h for h in hours if h.get("kind") == "bookable" and h["type"] == kind]
    by_id = {r["id"]: r for r in rooms}
    ref_of = {r["id"]: r["ref"] for r in rooms}
    room_of_ref = {r["ref"]: r for r in rooms}
    now = now or now_local(business["time_zone"])
    w0 = max(w0, now)
    fits: List[Dict[str, Any]] = []
    tried = 0
    scheds: Dict[Any, Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, List[str]]]] = {}
    no_schedule = set()
    not_rooms = set()

    # 1. candidates: (start, end, room ref), earliest first
    cands: List[Tuple[datetime, datetime, str]] = []
    day_why: Dict[date, List[Tuple[bool, str]]] = {}     # day -> (inside the hours?, why nothing is free)
    cand_days = set()
    for h in windows:
        n = length or h["length_minutes"]
        hours_w = f"{kind} hours ({R._days(h['days'])} {h['from']}-{h['to']})"
        refs = [ref_of[i] for i in h["room_ids"] if i in ref_of and (not room_ids or i in room_ids)]
        if not refs:
            asked = ", ".join(by_id[i]["name"] for i in room_ids or [] if i in by_id) or "the rooms asked for"
            usual = ", ".join(by_id[i]["name"] for i in h["room_ids"] if i in by_id)
            not_rooms.add(f"{asked}: no {kind} hours there ({kind}s are in {usual})")
            continue
        day, last = w0.date(), (w1 - timedelta(minutes=1)).date()
        while day <= last:
            say = _day(day)
            open0 = datetime.combine(day, datetime.strptime(h["from"], "%H:%M").time())
            open1 = datetime.combine(day, datetime.strptime(h["to"], "%H:%M").time())
            if part:
                p0 = datetime.combine(day, datetime.strptime(part["from"], "%H:%M").time())
                p1 = (datetime.combine(day + timedelta(days=1), datetime.min.time()) if part["to"] == "24:00"
                      else datetime.combine(day, datetime.strptime(part["to"], "%H:%M").time()))
                if min(open1, p1) - max(open0, p0) < timedelta(minutes=n):
                    day_why.setdefault(day, []).append(
                        (True, f"{say}: {hours_w} leave no {n} minutes in the {_part_words(part)}"))
                    day += timedelta(days=1)
                    continue
                open0, open1 = max(open0, p0), min(open1, p1)
            if R.DAYS[day.weekday()] not in h["days"]:
                day_why.setdefault(day, []).append((False, f"{say} is outside {hours_w}"))
                day += timedelta(days=1)
                continue
            if min(w1, open1) - max(w0, open0) < timedelta(minutes=n):
                day_why.setdefault(day, []).append(
                    (True, f"{kind} hours on {say} ({h['from']}-{h['to']}) are over" if w0 > open0 else
                     f"{say}: the window leaves less than {n} minutes of {hours_w}"))
                day += timedelta(days=1)
                continue
            got = schedule_for(day)
            if got is None:
                no_schedule.add(day)
                day += timedelta(days=1)
                continue
            if got["id"] not in scheds:
                scheds[got["id"]] = (got, *base(got))
            _, slots, assign = scheds[got["id"]]
            d0, d1 = max(w0, datetime.combine(day, datetime.min.time())), min(w1, datetime.combine(day + timedelta(days=1), datetime.min.time()))
            taken = [{"resource": x["resource"], "start": x["start"], "end": x["end"]} for x in slots   # a booking
                     if x.get("resource") in refs and (assign.get(x["id"]) or x.get("required", True)  # holds its room,
                                                       or str(x["id"]).startswith("a-"))]                # staffed or not
            shut = [{"resource": c["resource"], "start": c["from"], "end": c["to"]}
                    for c in (closed_for(got) if closed_for else []) if c["resource"] in refs]
            out = F.free_slots({"resources": refs, "bookings": taken + shut, "slot_length": n, "step": STEP_MINUTES,
                                 "window": {"start": d0.isoformat(), "end": d1.isoformat()},
                                 "open_hours": [{"days": h["days"], "from": open0.strftime("%H:%M"),
                                                 "to": "24:00" if open1.date() > day else open1.strftime("%H:%M")}],
                                 **({"closed_on_holidays": business["country"]} if business.get("country") else {}),
                                 "limit": 5000})
            closed, free = out.get("closed") or [], out["free"]
            before = len(cands)
            for f in free:
                s = datetime.fromisoformat(f["start"])
                if s >= w0 and s.minute % STEP_MINUTES == 0:
                    cands.append((s, s + timedelta(minutes=n), f["resource"], got["id"]))
            if len(cands) > before:
                cand_days.add(day)
            elif closed:
                day_why.setdefault(day, []).append((True, f"{say} is closed ({closed[0]['why']})"))
            else:
                a, b = max(w0, open0), min(w1, open1)
                def room_w(r):
                    if any(datetime.fromisoformat(c["start"]) <= a and b <= datetime.fromisoformat(c["end"])
                           for c in shut if c["resource"] == r):
                        return f"{room_of_ref[r]['name']} is unavailable"
                    return f"{room_of_ref[r]['name']} is taken {_taken(taken + shut, r, a, b)}"
                rooms_w = "; ".join(room_w(r) for r in refs)
                day_why.setdefault(day, []).append(
                    (True, f"no {n}-minute gap on {say} {a.strftime('%H:%M')}-{b.strftime('%H:%M')}: {rooms_w}"))
            day += timedelta(days=1)
    cands.sort(key=lambda c: (c[0], c[2]))

    def honored(fit) -> bool:
        return preferred is not None and preferred in fit["people"]

    def enough() -> bool:
        if len(fits) < OPTIONS:
            return False
        return preferred is None or any(honored(f) for f in fits)

    # 2. each candidate: every staffing through the checker, existing assignments fixed
    blocked: Counter = Counter()
    seen = set()

    class _Unusable(Exception):
        pass

    def try_at(start, end, ref, sid):
        nonlocal tried
        seen.add((start, ref))
        sched, slots, assign = scheds[sid]
        new = {"id": NEW, "start": start.isoformat(timespec="minutes"), "end": end.isoformat(timespec="minutes"),
               "type": kind, "resource": ref, **({"group": group} if group else {})}
        req = request_with(sched["request"], slots, new, [])
        send, _ = S.split_rules(rules_for(sched), req, known)
        req["rules"] = [dict(r) for r in send]
        if preferred:
            req["rules"].append({"id": "place-prefer", "rule": "prefer", "person": preferred, "slots": [NEW],
                                 "weight": PREFER_WEIGHT})
        try:
            p = parse(req, internal=True)   # absences are internal unavailable rules
        except OperationError as exc:   # e.g. a rule naming a type nobody has: the same for every time
            raise _Unusable(str(exc))
        tried += 1
        combos, none = staffings(p, NEW, busy_people(slots, assign, start, end) | away(rules_for(sched), start, end))
        if none:
            blocked["staff:" + none] += 1
            return None
        best, fewest = None, None
        for combo in combos:
            rep = checker.check(p, {**assign, NEW: list(combo)})
            bad = {v["rule"] for v in rep["violations"]}
            if not bad:
                score = rep["soft_score"]["score"]
                key = (score, preferred in combo if preferred else False)
                if best is None or key > best[0]:
                    best = (key, combo, rep)
            elif best is None and (fewest is None or len(bad) < len(fewest)):
                fewest = bad
        if best is None:
            for rid in fewest or {"structure"}:
                blocked[rid] += 1
            return None
        (_, combo, rep) = best
        room = room_of_ref[ref]
        if len(fits) >= OPTIONS and preferred not in combo:   # past 3: only a time with the preferred person counts
            return None
        return {"start": start, "end": end, "room_id": room["id"], "room": room["name"],
                "location": room.get("location"), "people": list(combo), "schedule_id": str(sid),
                "soft_score": rep["soft_score"]}

    # first times that don't overlap the ones found (spread out); then, if the window is too short for that,
    # other free start times
    try:
        for spread in (True, False):
            for start, end, ref, sid in cands:
                if enough() or time.monotonic() - started > budget:
                    break
                if (start, ref) in seen:
                    continue
                if spread and any(f["start"] < end and start < f["end"] for f in fits):
                    continue
                if not spread and any(f["start"] == start for f in fits):
                    continue
                fit = try_at(start, end, ref, sid)
                if fit:
                    fits.append(fit)
            if enough():
                break
    except _Unusable as exc:
        return {"status": "nothing_fits", "options": [], "why": [f"a rule can't be used: {exc}"], "tried": tried}

    # 3. the pick and the alternatives
    options: List[Dict[str, Any]] = []
    if fits:
        first = next((f for f in fits if honored(f)), fits[0])
        rest = [f for f in fits if f is not first and f["start"] != first["start"]]
        apart = [f for f in rest if not (f["start"] < first["end"] and first["start"] < f["end"])]
        picked = [first] + sorted((apart + sorted((f for f in rest if f not in apart), key=lambda f: f["start"]))
                                  [:OPTIONS - 1], key=lambda f: f["start"])
        for i, f in enumerate(picked):
            staff = ", ".join(who(x) for x in f["people"])
            place_ = f["room"] + (f" ({f['location']})" if f.get("location") else "")
            words = f"{kind.capitalize()} with {staff}, {_fmt(f['start'])}-{f['end'].strftime('%H:%M')}, {place_}"
            note = None
            if preferred and preferred in f["people"] and preferred_why:
                note = preferred_why
            elif preferred and i == 0:
                out_ = any(preferred in away(rules_for(sc), w0, w1) for sc, _, _ in scheds.values())
                note = f"{who(preferred)} is {'out' if out_ else 'not free then'}, booked with {staff}"
            options.append({"start": f["start"].isoformat(timespec="minutes"),
                            "end": f["end"].isoformat(timespec="minutes"), "room_id": f["room_id"], "room": f["room"],
                            "staff": [who(x) for x in f["people"]], "staff_refs": f["people"],
                            "schedule_id": f["schedule_id"], "words": words, **({"note": note} if note else {})})
        return {"status": "fits", "options": options, "tried": tried}

    reasons: List[str] = []
    if not windows:
        reasons.append(f"{kind} has no bookable hours")
    reasons.extend(sorted(not_rooms))
    days_w = []
    for d in sorted(day_why):
        if d in cand_days:
            continue
        inside = [w for ok, w in day_why[d] if ok]
        days_w.extend(inside or [w for _, w in day_why[d]])   # another window of the day explains it better
    reasons.extend(days_w[:MAX_DAY_REASONS])
    if len(days_w) > MAX_DAY_REASONS:
        reasons.append(f"and {len(days_w) - MAX_DAY_REASONS} more days like these")
    rule_words = {r["id"]: r for _, (sc, _, _) in scheds.items() for r in rules_for(sc)}
    for rid, n in blocked.most_common(3):
        if rid.startswith("staff:"):
            reasons.append(f"{rid[6:]} at {n} of the {tried} free times")
        elif rid == "structure":
            reasons.append(f"the staffing doesn't add up at {n} of the {tried} free times")
        elif rid == "place-prefer":
            continue
        else:
            r = rule_words.get(rid)
            text = R.words(r, who, business.get("group_label") or "") if r else rid
            reasons.append(f"\"{text}\" blocks {n} of the {tried} free times")
    if no_schedule:
        days = sorted(no_schedule)
        span = days[0].isoformat() + (f" to {days[-1].isoformat()}" if len(days) > 1 else "")
        reasons.append(f"no published schedule yet for {span}: build and publish those days first")
    if time.monotonic() - started > budget and cands:
        reasons.append(f"stopped after {tried} times ({budget:g} s); try a narrower window")
    return {"status": "nothing_fits", "options": [], "why": reasons or ["nothing fits in that window"], "tried": tried}
