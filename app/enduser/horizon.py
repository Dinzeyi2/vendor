"""The rolling horizon (APP_PLAN.md section 7, after step C): every business stays published `horizon_weeks` ahead
(default 8), so customers can be placed weeks ahead.

- The job (`Loop`, hourly, one server at a time through a Postgres advisory lock) finds the days of the horizon that
  no published schedule (or a draft the owner made in the last week) covers, builds them week by week (Monday to
  Sunday, up to WEEKS_PER_TICK weeks per business per tick, so a first fill is spread out) and publishes them
  quietly (nobody is emailed). It never rebuilds a published week. A week that can't be built is not saved: its
  reasons are recorded (app_week_status) and shown in the owner's "needs you" list; the next tick tries again.
  Only businesses that are connected to Google and have published at least once are kept up.
- Phase 2, "apply to future weeks" (`apply_future`): published weeks starting after today that follow old rules or
  old hours are brought up to date: a week with no appointments and no absences is rebuilt and published quietly;
  a week with them is repaired (the fewest changed assignments) and published as a repair (the staff whose shifts
  change are told, as in every repair). A week that can't be brought up to date keeps its schedule and is reported.
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app import db
from app.enduser import absences as AB
from app.enduser import publish, schedule as S, store
from app.errors import OperationError

log = logging.getLogger("cognex.enduser.horizon")

WEEKS_PER_TICK = 2
TICK_SECONDS = 3600
DRAFT_DAYS = 7            # a draft newer than this covers its days (the owner is working on it)
MAX_CHANGES = 20          # repair's limit per call


def _d(x: Any) -> date:
    return x if isinstance(x, date) and not isinstance(x, datetime) else date.fromisoformat(str(x)[:10])


def _today(business: Dict[str, Any]) -> date:
    from app.enduser import place as P
    return P.now_local(business["time_zone"]).date()


def _setup(bid: uuid.UUID):
    return (store.business(bid), store.list_items("staff", bid), store.list_items("rooms", bid), store.hours(bid))


# -- which days are missing ------------------------------------------------------------------------------------
def gaps(bid: uuid.UUID, today: date, weeks: int) -> List[Tuple[date, date]]:
    """The uncovered days of [today, today + weeks), as ranges inside Monday-Sunday weeks, earliest first."""
    if weeks <= 0:
        return []
    end = today + timedelta(days=7 * weeks - 1)
    end += timedelta(days=6 - end.weekday())                   # whole weeks: to the Sunday
    fresh = datetime.now().astimezone() - timedelta(days=DRAFT_DAYS)
    covered = set()
    for s in store.schedules_between(bid, today, end):
        if s["status"] == "draft" and s["created_at"] < fresh:
            continue
        d = max(_d(s["from"]), today)
        while d <= min(_d(s["to"]), end):
            covered.add(d)
            d += timedelta(days=1)
    out: List[Tuple[date, date]] = []
    d = today
    while d <= end:
        if d in covered:
            d += timedelta(days=1)
            continue
        first = d
        while d + timedelta(days=1) <= end and d + timedelta(days=1) not in covered and (d + timedelta(days=1)).weekday() != 0:
            d += timedelta(days=1)
        out.append((first, d))
        d += timedelta(days=1)
    return out


# -- building one range ------------------------------------------------------------------------------------------
def build_range(bid: uuid.UUID, first: date, last: date, setup=None, out: Optional[Dict[str, Any]] = None
                ) -> Tuple[str, Optional[uuid.UUID], List[str]]:
    """Builds [first, last] like the owner's build (absences kept): ("built", schedule id, []) or ("conflict",
    None, reasons). Days with no fixed hours and no appointments get an empty schedule (so customers can be placed).
    `out` gets the conflict's fixes (`fixes`), each tested by the solver."""
    from app.enduser.appointments_api import _repair
    from app.enduser.schedule_api import _build
    business, staff, rooms, hours = setup or _setup(bid)
    rs = store.rule_set(bid)
    appts = store.appointments(bid, first, last)
    try:
        inputs = S.request(business, staff, rooms, hours, rs["rules"] if rs else [], first, last, appts)
    except OperationError as exc:
        if not S.people(staff):
            return "conflict", None, [str(exc)]
        inputs = {"people": S.people(staff), "resources": S.resources(rooms), "slots": [], "rules": []}
        result = {"status": "optimal", "schedule": [], "rules_met": [], "soft_score": None}
        sid = store.save_schedule(bid, first, last, rs["id"] if rs else None, "draft", inputs, result)
        return "built", sid, []
    from app.scheduling.problem import with_templates
    try:
        empty = not with_templates(inputs, allow_empty=True)
    except OperationError:                            # "the slot templates make no slots"
        empty = True
    if empty:                                         # no fixed hours on these days and nothing booked: empty
        inputs = {**{k: v for k, v in inputs.items() if k != "slot_templates"}, "slots": []}
        result = {"status": "optimal", "schedule": [], "rules_met": [], "soft_score": None}
        sid = store.save_schedule(bid, first, last, rs["id"] if rs else None, "draft", inputs, result)
        return "built", sid, []
    try:
        inputs, result = AB.apply_to_build(bid, {**inputs, "_first": first, "_last": last}, _build, _repair)
    except Exception as exc:  # noqa: BLE001 - AppError from the worker: reported, tried again next tick
        return "error", None, [getattr(exc, "message", None) or str(exc)[:300]]
    if result.get("status") == "conflict":
        c = result.get("conflicts") or {}
        if out is not None:
            out["fixes"] = fixes(bid, result, rs["rules"] if rs else [])
        said, facts = S.say(bid, c.get("words", [])), S.say(bid, c.get("reasons") or [])
        if said and facts:                            # the rules, then the facts behind them
            return "conflict", None, ["; ".join(said) + " (" + "; ".join(facts) + ")"]
        return "conflict", None, said or ["the rules can't all hold"]
    sid = store.save_schedule(bid, first, last, rs["id"] if rs else None, "draft", inputs, result)
    return "built", sid, []


def fixes(bid: uuid.UUID, result: Dict[str, Any], rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A conflict's fixes as the owner reads them, each tested by the solver: people to add ({"words": "add a
    hygienist", "add": {"skill", "count"}}) and changes to the business's own rules ({"words": "change ... to ...",
    "change": {"replace_rule": rule} or {"remove_rule": id}}); changes to internal rules (an absence) are left out."""
    ids = {r.get("id") for r in rules}
    out = [{"words": x["words"][:1].lower() + x["words"][1:], "add": x["add_people"]}
           for x in result.get("staffing") or [] if x.get("add_people")]
    for x in result.get("suggestions") or []:
        ch = x.get("change") or {}
        rid = ch.get("remove_rule") or (ch.get("replace_rule") or {}).get("id")
        if rid in ids:
            w = S.say(bid, [x["words"]])[0]
            out.append({"words": w[:1].lower() + w[1:], "change": ch})
    return out


def publish_now(bid: uuid.UUID, sid: uuid.UUID, mode: str = "publish") -> Dict[str, Any]:
    """Publishes in this thread (the job and "apply to future weeks" go one week at a time)."""
    jid = store.new_publish_job(bid, sid, mode)
    if jid is None:
        return {"status": "busy"}
    publish.run(bid, sid, jid, None, mode)
    return store.job(bid, jid) or {"status": "error"}


def extend(bid: uuid.UUID, weeks_per_tick: int = WEEKS_PER_TICK) -> List[Dict[str, Any]]:
    """Fills up to `weeks_per_tick` missing weeks of this business's horizon."""
    setup = _setup(bid)
    business = setup[0]
    done = []
    for first, last in gaps(bid, _today(business), business["horizon_weeks"])[:weeks_per_tick]:
        got: Dict[str, Any] = {}
        status, sid, words = build_range(bid, first, last, setup, got)
        if status == "built":
            job = publish_now(bid, sid)
            if job.get("status") != "done":
                status, words = "error", [job.get("error") or "the calendars were busy; tried again later"]
        store.set_week_status(bid, first, last, status, words, got.get("fixes", []))
        done.append({"from": first.isoformat(), "to": last.isoformat(), "status": status, "words": words})
        if status == "error" and "busy" in " ".join(words):
            break
    return done


def tick() -> Dict[str, Any]:
    """One pass over every business the horizon keeps up (only one server at a time)."""
    out: Dict[str, Any] = {}
    with db.pool().connection() as conn:
        if not conn.execute("SELECT pg_try_advisory_lock(727301)").fetchone()[0]:
            return {"skipped": "another server is running the horizon"}
        try:
            for bid in allowed(store.horizon_businesses()):
                try:
                    out[str(bid)] = extend(bid)
                except Exception:  # noqa: BLE001 - one business never stops the others
                    log.exception("horizon failed for %s", bid)
                    out[str(bid)] = "error"
        finally:
            conn.execute("SELECT pg_advisory_unlock(727301)")
    return out


def allowed(bids: List[uuid.UUID]) -> List[uuid.UUID]:
    """APP_HORIZON_BUSINESSES (comma-separated business ids) limits the job to those businesses; empty = all."""
    import os
    only = {x.strip().lower() for x in os.environ.get("APP_HORIZON_BUSINESSES", "").split(",") if x.strip()}
    return [b for b in bids if not only or str(b).lower() in only]


class Loop(threading.Thread):
    def __init__(self) -> None:
        super().__init__(daemon=True, name="horizon")
        self.stop = threading.Event()

    def run(self) -> None:
        while not self.stop.wait(60 if not getattr(self, "_ran", False) else TICK_SECONDS):
            self._ran = True
            try:
                tick()
            except Exception:  # noqa: BLE001 - the database may be down; next tick tries again
                log.exception("horizon tick failed")


# -- phase 2: bring future weeks up to date ----------------------------------------------------------------------
def _key(x: Dict[str, Any]) -> Tuple:
    return AB.slot_key(x)


def _slots(request: Dict[str, Any]) -> List[Dict[str, Any]]:
    """with_templates, but [] when the templates make no slot on these days (e.g. a Sunday with no hours)."""
    from app.scheduling.problem import with_templates
    try:
        return [dict(x) for x in with_templates(request, allow_empty=True)]
    except OperationError:
        return [dict(x) for x in request.get("slots", [])]


def _fixed_now(bid: uuid.UUID, sched: Dict[str, Any], setup) -> List[Dict[str, Any]]:
    """The fixed-hours slots the current hours give this schedule's days (absences' left-open slots, and those
    on a resource unavailable then, out)."""
    from app.scheduling.problem import with_templates
    business, staff, rooms, hours = setup
    first, last = _d(sched["from"]), _d(sched["to"])
    try:
        req = S.request(business, staff, rooms, hours, [], first, last, [{"id": "x", "type": "x", "start":
                        f"{first}T00:00", "end": f"{first}T00:01", "customers": []}])
    except OperationError:
        return []
    found = store.absences(bid, first, last)
    return [x for x in _slots({k: v for k, v in req.items() if k != "slots"}) if AB.keep_slot(x, found)]


def _fixed_in(sched: Dict[str, Any]) -> List[Dict[str, Any]]:
    from app.scheduling.problem import with_templates
    return [x for x in _slots(sched["request"]) if not str(x.get("id", "")).startswith("a-")]


def _active(bid: uuid.UUID, rules: List[Dict[str, Any]], sched: Dict[str, Any], setup) -> List[str]:
    """The rules that constrain this week (a rule about a type or place with nothing there that week doesn't)."""
    business, staff, rooms, hours = setup
    known = S.known_names(hours, rooms, store.appointments(bid, None, None, False))
    send, _ = S.split_rules([r for r in rules if not str(r.get("id", "")).startswith(S.ABSENCE)],
                            sched["request"], known)
    return sorted(json.dumps(r, sort_keys=True) for r in send)


def outdated(bid: uuid.UUID, sched: Dict[str, Any], setup, rs: Optional[Dict[str, Any]]) -> List[str]:
    """Why a published schedule no longer follows the business's rules or hours ([] = it does). A new rules version
    counts only when it changes a rule that applies that week (e.g. "every whitening needs a hygienist" changes
    nothing in a week with no whitening)."""
    why = []
    if (rs["id"] if rs else None) != sched.get("rule_set_id"):
        old = store.rule_set_by_id(bid, sched.get("rule_set_id"))
        if _active(bid, rs["rules"] if rs else [], sched, setup) != _active(bid, old["rules"] if old else [], sched,
                                                                             setup):
            why.append("rules")
    if {_key(x) for x in _fixed_now(bid, sched, setup)} != {_key(x) for x in _fixed_in(sched)}:
        why.append("hours")
    return why


def future(bid: uuid.UUID) -> List[Dict[str, Any]]:
    """The published weeks from today on: up to date or not, and what happened when they were last tried."""
    setup = _setup(bid)
    business = setup[0]
    today = _today(business)
    rs = store.rule_set(bid)
    out = []
    for sid in store.published_schedules(bid, today):
        sched = store.schedule(bid, sid)
        why = outdated(bid, sched, setup, rs)
        out.append({"schedule_id": str(sid), "from": str(sched["from"]), "to": str(sched["to"]),
                    "starts_after_today": _d(sched["from"]) > today, "up_to_date": not why, "follows_old": why,
                    "bookings": any(str(x.get("id", "")).startswith("a-") for x in sched["request"].get("slots", []))})
    return out


def _rule_changes(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    o = {r["id"]: r for r in old if not str(r.get("id", "")).startswith(S.ABSENCE)}
    n = {r["id"]: r for r in new if not str(r.get("id", "")).startswith(S.ABSENCE)}
    return ([{"remove_rule": i} for i in o if i not in n] + [{"add_rule": n[i]} for i in n if i not in o] +
            [{"replace_rule": n[i]} for i in n if i in o and o[i] != n[i]])


def repair_to_current(bid: uuid.UUID, sched: Dict[str, Any], setup) -> Tuple[str, Optional[uuid.UUID], List[str]]:
    """A booked week: the current rules and hours applied by repair (fewest changed assignments)."""
    rs = store.rule_set(bid)
    status, req, result, words = repair_plan(bid, sched, setup)
    if status != "built" or req is None:
        return status, None, words
    sid = store.save_schedule(bid, sched["from"], sched["to"], rs["id"] if rs else None, "draft", req, result)
    return "built", sid, []


def repair_plan(bid: uuid.UUID, sched: Dict[str, Any], setup, rules: Optional[List[Dict[str, Any]]] = None):
    """The repair that brings a booked week to `rules` (default: the current rules) and `setup`'s hours, not saved:
    (status, request, result, words); ("built", None, None, []) when nothing changes; a conflict's result is the
    repair's (the clashing rules, the reasons and the tested fixes). Used by "apply to future weeks" and, with the
    hours or rules as they would be, by a chat preview."""
    from app.enduser.appointments_api import _repair
    business, staff, rooms, hours = setup
    if rules is None:
        rs = store.rule_set(bid)
        rules = rs["rules"] if rs else []
    expanded = {k: v for k, v in sched["request"].items() if k != "slot_templates"}
    new = [s for s in staff if str(s.get("id", "")).startswith("new:")]   # a chat request's staff to be added
    if new:
        have_p = {p["id"] for p in expanded.get("people", [])}
        expanded["people"] = list(expanded.get("people", [])) + [p for p in S.people(new) if p["id"] not in have_p]
    from app.scheduling.problem import with_templates
    expanded["slots"] = _slots(sched["request"])
    want = _fixed_now(bid, sched, setup)
    have = {_key(x): x for x in _fixed_in(sched)}
    wanted = {_key(x): x for x in want}
    ids = {x["id"] for x in expanded["slots"]}
    adds = []
    for i, (k, x) in enumerate(sorted(wanted.items(), key=lambda kv: str(kv[0]))):
        if k not in have:
            x = {**x, "id": f"f{i}-{x['start'][:10]}"}
            while x["id"] in ids:
                x["id"] += "x"
            ids.add(x["id"])
            adds.append({"add_slot": x})
    changes = [{"remove_slot": x["id"]} for k, x in have.items() if k not in wanted] + adds
    known = S.known_names(hours, rooms, store.appointments(bid, None, None, False))
    absent = AB.for_schedule(bid, sched)
    new_rules, _ = S.split_rules(rules, {**expanded, "slots": expanded["slots"] +
                                 [c["add_slot"] for c in adds]}, known)
    old_rules = [r for r in expanded.get("rules", []) if not str(r.get("id", "")).startswith(S.ABSENCE)]
    changes = _rule_changes(old_rules, new_rules) + changes
    if not changes:
        return "built", None, None, []
    req, rows = {**expanded, "rules": old_rules + absent}, sched["result"].get("schedule", [])
    result: Dict[str, Any] = {}
    changed: List[Dict[str, Any]] = []
    for n in range(0, len(changes), MAX_CHANGES):
        chunk = changes[n:n + MAX_CHANGES]
        try:
            result = _repair({"request": req, "result": {"schedule": rows}}, chunk, req["rules"])
        except Exception as exc:  # noqa: BLE001
            return "error", None, None, [getattr(exc, "message", None) or str(exc)[:300]]
        if result.get("status") == "conflict":
            c = result.get("conflicts") or {}
            return "conflict", None, result, S.say(bid, c.get("words", [])) or ["the rules can't all hold"]
        rows = result.get("schedule", [])
        changed += result.get("changes", [])
        for c in chunk:                                   # the request as the repair left it, for the next chunk
            (kind, v), = c.items()
            if kind == "remove_slot":
                req = {**req, "slots": [x for x in req["slots"] if x["id"] != v]}
            elif kind == "add_slot":
                req = {**req, "slots": req["slots"] + [v]}
            elif kind == "remove_rule":
                req = {**req, "rules": [r for r in req["rules"] if r.get("id") != v]}
            elif kind == "add_rule":
                req = {**req, "rules": req["rules"] + [v]}
            elif kind == "replace_rule":
                req = {**req, "rules": [v if r.get("id") == v["id"] else r for r in req["rules"]]}
    return "built", req, {**sched["result"], **{k: v for k, v in result.items() if k != "applied"},
                          "changes": changed}, []


def apply_future(bid: uuid.UUID) -> List[Dict[str, Any]]:
    """Brings every published week that starts after today up to the current rules and hours (see the module)."""
    setup = _setup(bid)
    business = setup[0]
    today = _today(business)
    rs = store.rule_set(bid)
    done = []
    for sid in store.published_schedules(bid, today + timedelta(days=1)):
        sched = store.schedule(bid, sid)
        if _d(sched["from"]) <= today or not outdated(bid, sched, setup, rs):
            continue
        first, last = _d(sched["from"]), _d(sched["to"])
        booked = any(str(x.get("id", "")).startswith("a-") for x in sched["request"].get("slots", [])) or \
            bool(store.absences(bid, first, last))
        if booked:
            status, new, words = repair_to_current(bid, sched, setup)
            mode = "repair"
        else:
            status, new, words = build_range(bid, first, last, setup)
            mode = "publish"
        if status == "built" and new is not None:
            job = publish_now(bid, new, mode)
            if job.get("status") != "done":
                status, words = "error", [job.get("error") or "the calendars were busy; try again"]
        store.set_week_status(bid, first, last, status, words)
        done.append({"from": first.isoformat(), "to": last.isoformat(), "how": "repaired" if booked else "rebuilt",
                     "status": status, "words": words})
    return done


# -- what needs the owner ----------------------------------------------------------------------------------------
def needs_you(bid: uuid.UUID) -> List[Dict[str, Any]]:
    from app.enduser import place as P
    business = store.business(bid)
    today = _today(business)
    items: List[Dict[str, Any]] = []
    conn = store.connection(bid)
    if conn is None or conn["status"] != "ok":
        items.append({"kind": "reconnect_google", "words": "Reconnect Google: Breachs can't write your calendars "
                      "until you sign in with Google again.", "action": {"method": "GET", "path": "/app/v1/auth/google/start"}})
    failed = store.last_publish_error(bid)
    if failed:
        items.append({"kind": "publish_failed", "words": f"The last calendar update failed: {failed['error']}",
                      "job_id": failed["id"]})
    for w in store.week_statuses(bid, today):
        if w["status"] in ("conflict", "error"):
            f = date.fromisoformat(w["from"])
            items.append({"kind": "week_not_scheduled", "from": w["from"], "to": w["to"],
                          "words": f"The week of {P._day(f)} couldn't be scheduled: " + "; ".join(w["words"]),
                          "fixes": w.get("fixes") or [],
                          "action": "change a rule or your hours; it is tried again every hour"})
    from app.enduser import horizon_api as HA
    # while "apply to future weeks" runs (a YES that said "the new rules also apply to your other weeks" started
    # it), those weeks are being brought up to date: not "still follow your old rules"; any it can't update are
    # listed once it ends
    old = [] if bid in HA._applying else \
        [w for w in future(bid) if w["starts_after_today"] and not w["up_to_date"]]
    if old:
        what = sorted({x for w in old for x in w["follows_old"]})
        items.append({"kind": "future_weeks_outdated", "weeks": [{"from": w["from"], "to": w["to"]} for w in old],
                      "words": f"{len(old)} published week{'s' if len(old) > 1 else ''} still follow{'' if len(old) > 1 else 's'} "
                               f"your old {' and '.join(what)}.",
                      "action": {"method": "POST", "path": "/app/v1/future/apply"}})
    from app.enduser.api import ai_today
    ai = ai_today(bid)
    if ai["used"] >= ai["limit"]:
        items.append({"kind": "ai_limit", "words": f"Today's {ai['limit']} plain-English requests are used; they "
                      "come back tomorrow. Replies like YES, NO or 1-3 still work."})
    from app.enduser import automations
    for a in automations.actions(bid, 20, "proposed"):
        item = {"kind": "automation_proposed", "action_id": a["id"], "words": a["words"],
                "action": {"confirm": {"method": "POST", "path": f"/app/v1/actions/{a['id']}/confirm"},
                           "dismiss": {"method": "POST", "path": f"/app/v1/actions/{a['id']}/dismiss"}}}
        if a["kind"] == "hand_move":                    # an edit in Google Calendar that breaks a rule
            item["choices"] = ["keep", "put_back"]
        if a["kind"] == "tell":                         # after the owner's own edit: tell the customer?
            item["buttons"] = {"confirm": "Send", "dismiss": "They know"}
        if a["data"].get("proposal_id"):                # a staff rework: what needs a choice, as in chat
            p = store.proposal(bid, uuid.UUID(a["data"]["proposal_id"]), "chat")
            if p is None:
                continue                                # over a day old: no longer confirmable
            item["uncovered"] = [{k: v for k, v in u.items() if not k.startswith("_") and k != "staff_refs"} | (
                {"options": [{k: v for k, v in o.items() if k not in ("staff_refs",)} for o in u.get("options", [])]}
                if u.get("options") is not None else {}) for u in p["result"]["proposal"].get("uncovered", [])]
        items.append(item)
    for a in store.appointments(bid, today, None):   # kept where the owner put it: staffed only if it can be
        if not a.get("optional"):
            continue
        sched = store.latest_schedule(bid, date.fromisoformat(a["start"][:10]), True)
        if sched and any(r["slot"] == S.slot_id(a["id"]) for r in sched["result"].get("schedule", [])):
            continue
        who = (a["customers"] or [{}])[0]
        items.append({"kind": "kept_unstaffed", "appointment_id": a["id"],
                      "words": f"{who.get('name') or who.get('email', 'A')}'s {P._fmt(datetime.fromisoformat(a['start']))} "
                               f"{a['type']} is where you put it, but nobody is staffed on it: it can be once a rule, "
                               f"your hours or your staff change (tell me what to change).",
                      "action": {"method": "POST", "path": f"/app/v1/appointments/{a['id']}/staff"}})
    names = {x["ref"]: x["name"] for kind in ("staff", "rooms") for x in store.list_items(kind, bid)}
    for a in store.absences(bid, today, None):
        who = names.get(a["resource"], a["resource"])
        for x in a.get("left_open", []):
            items.append({"kind": "left_open", "absence_id": a["id"],
                          "words": f"{P._fmt(datetime.fromisoformat(x['start']))} {x.get('type') or 'slot'} is left "
                                   f"open ({who} is {'out' if a['kind'] == AB.STAFF else 'unavailable'})."})
    from app.enduser import brand
    return [{**i, "words": brand.say(i.get("words"))} for i in items]
