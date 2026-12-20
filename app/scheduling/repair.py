"""POST /v1/schedule/repair: a schedule that was fine, one change (someone is away, someone's skills changed, a
slot added or removed, a rule added, removed or replaced), and the fixed schedule with as few changed assignments
as possible.

Two CP-SAT solves on one model (every hard rule on):
1. minimize the changed assignments: a person taken off a slot they had, or put on one they didn't
   (the current schedule is the search hint);
2. with the changes at that minimum, the best preference score.
The result is re-checked like every schedule (check.py); a change that makes the rules impossible gets the
same explanation as build (the smallest clashing set and tested suggestions).
"""
from __future__ import annotations

import copy
import time
from collections import defaultdict
from typing import Any, Dict, List, Set, Tuple

from ortools.sat.python import cp_model

from app.errors import OperationError
from app.scheduling import calendar
from app.scheduling import check as checker
from app.scheduling import explain
from app.scheduling.problem import Problem, Slot, parse
from app.scheduling.solve import Model, _solver, options, schedule_rows

CHANGES = ("person_unavailable", "person_changed", "add_slot", "remove_slot", "add_rule", "remove_rule",
           "replace_rule")
MAX_CHANGES = 20
MINIMIZE_SHARE = 0.6   # of the time limit: finding the fewest changes; the rest improves the preferences


def _when(s: Slot) -> str:
    return f"{s.start:%a} {s.start.day} {s.start:%b %H:%M}"


def apply_changes(inputs: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str], Set[str]]:
    """The request after the change(s): (request, what was applied in words, removed slot ids)."""
    if not isinstance(inputs, dict):
        raise OperationError("inputs must be an object")
    raw = inputs.get("change")
    changes = raw if isinstance(raw, list) else [raw] if isinstance(raw, dict) else None
    if not changes or len(changes) > MAX_CHANGES or not all(isinstance(c, dict) and len(c) == 1 for c in changes):
        raise OperationError(f"input 'change' must be one change object (or a list of up to {MAX_CHANGES}), each "
                             f"with one key: {', '.join(CHANGES)}")
    req = {k: copy.deepcopy(inputs.get(k)) for k in ("people", "resources", "rules")}
    from app.scheduling.problem import with_templates
    req["slots"] = copy.deepcopy(with_templates(inputs, allow_empty=True))   # templates become slots, so changes can name them
    req["rules"] = [dict(r) if isinstance(r, dict) else r for r in (req["rules"] or [])]
    for i, r in enumerate(req["rules"]):
        if isinstance(r, dict) and not r.get("id"):
            r["id"] = f"r{i + 1}"   # the ids parse() would give, so changes can name them
    applied: List[str] = []
    removed: Set[str] = set()
    for n, change in enumerate(changes, 1):
        (kind, value), = change.items()
        where = f"change {n} ({kind})"
        if kind == "person_unavailable":
            if not isinstance(value, dict) or not all(isinstance(value.get(k), str) for k in ("person", "from", "to")):
                raise OperationError(f"{where} must be {{person, from, to}} (from/to are local ISO date-times)")
            req["rules"].append({"id": f"change-{n}", "rule": "unavailable", "person": value["person"],
                                 "from": value["from"], "to": value["to"]})
        elif kind == "person_changed":
            # someone's skills (or name) changed: the work that no longer fits moves, nothing else
            if not isinstance(value, dict) or not isinstance(value.get("person"), str) or                     not set(value) - {"person"} or set(value) - {"person", "skills", "name"}:
                raise OperationError(f"{where} must be {{person, skills?, name?}} (the person's new skills or name)")
            if "skills" in value and (not isinstance(value["skills"], list) or
                                      not all(isinstance(s, str) and s.strip() for s in value["skills"])):
                raise OperationError(f"{where}: skills must be a list of skill names")
            if "name" in value and (not isinstance(value["name"], str) or not value["name"].strip()):
                raise OperationError(f"{where}: name must be a name")
            people = [p for p in req["people"] or [] if isinstance(p, dict)]
            if value["person"] not in {p.get("id") for p in people}:
                raise OperationError(f"{where}: unknown person {value['person']!r}")
            req["people"] = [{**p, **{k: v for k, v in value.items() if k != "person"}}
                             if isinstance(p, dict) and p.get("id") == value["person"] else p
                             for p in req["people"]]
            was = next(p for p in people if p.get("id") == value["person"])
            who = was.get("name") or value["person"]
            if "skills" in value:
                applied.append(f"{who}'s skills are now {', '.join(value['skills']) or 'none'}")
            if "name" in value:
                applied.append(f"{who} is now called {value['name']}")
        elif kind == "add_slot":
            if not isinstance(value, dict):
                raise OperationError(f"{where} must be a slot object")
            req["slots"].append(value)
            applied.append(f"Added slot {value.get('id')}")
        elif kind == "remove_slot":
            ids = {s.get("id") for s in req["slots"] if isinstance(s, dict)}
            if value not in ids:
                raise OperationError(f"{where}: unknown slot {value!r}")
            req["slots"] = [s for s in req["slots"] if s.get("id") != value]
            removed.add(value)
            kept = []
            for r in req["rules"]:   # rules about that one slot go with it
                if r.get("slot") == value:
                    continue
                if r.get("slots") and value in r["slots"]:
                    r = {**r, "slots": [x for x in r["slots"] if x != value]}
                    if not r["slots"]:
                        continue
                kept.append(r)
            req["rules"] = kept
            applied.append(f"Removed slot {value}")
        elif kind in ("add_rule", "replace_rule"):
            if not isinstance(value, dict):
                raise OperationError(f"{where} must be a rule block")
            ids = [r.get("id") for r in req["rules"]]
            if kind == "replace_rule":
                if value.get("id") not in ids:
                    raise OperationError(f"{where}: no rule with id {value.get('id')!r}; rule ids are: {', '.join(map(str, ids))}")
                req["rules"] = [value if r.get("id") == value["id"] else r for r in req["rules"]]
            else:
                if value.get("id") in ids:
                    raise OperationError(f"{where}: a rule with id {value['id']!r} exists; use replace_rule")
                req["rules"].append({**value, "id": value.get("id") or f"change-{n}"})
        elif kind == "remove_rule":
            ids = [r.get("id") for r in req["rules"]]
            if value not in ids:
                raise OperationError(f"{where}: no rule with id {value!r}; rule ids are: {', '.join(map(str, ids))}")
            req["rules"] = [r for r in req["rules"] if r.get("id") != value]
        else:
            raise OperationError(f"change {n}: unknown change {kind!r}; changes are: {', '.join(CHANGES)}")
    return req, applied, removed


def current_assignments(p: Problem, rows: Any, removed: Set[str]) -> Set[Tuple[str, int]]:
    """The current schedule as (person, slot index) pairs; rows of removed slots are dropped."""
    if not isinstance(rows, list):
        raise OperationError("input 'current_schedule' must be the schedule list from build (rows with slot and person)")
    out = set()
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("slot"), str) or not isinstance(row.get("person"), str):
            raise OperationError(f"current_schedule[{i}] must have slot and person")
        if row["slot"] in removed:
            continue
        if row["slot"] not in p.slot:
            raise OperationError(f"current_schedule[{i}]: unknown slot {row['slot']!r}")
        if row["person"] not in p.person:
            raise OperationError(f"current_schedule[{i}]: unknown person {row['person']!r}")
        out.add((row["person"], p.slot[row["slot"]].index))
    return out


def precheck(inputs: Dict[str, Any]) -> None:
    """The manifest precheck: the change applies and everything it names exists (before any credit)."""
    req, _, removed = apply_changes(inputs)
    p = parse(req, internal=True)
    current_assignments(p, inputs.get("current_schedule"), removed)
    options(inputs)
    if not isinstance(inputs.get("ics", False), bool):
        raise OperationError("input 'ics' must be true or false")


def _changes(p: Problem, before: Set[Tuple[str, int]], after: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    had: Dict[int, Set[str]] = defaultdict(set)
    for pid, si in before:
        had[si].add(pid)
    out = []
    for s in p.slots:
        now = set(after.get(s.id, []))
        gone, new = sorted(had[s.index] - now), sorted(now - had[s.index])
        if not gone and not new:
            continue
        where = s.resource or s.location
        what = f"{_when(s)} {s.type or 'slot'}" + (f" ({where})" if where else "")
        if gone and new:
            text = f"{what}: {', '.join(map(p.name, new))} instead of {', '.join(map(p.name, gone))}"
        elif new:
            text = f"{what}: now {', '.join(map(p.name, new))}"
        else:
            text = f"{what}: no longer {', '.join(map(p.name, gone))}"
        out.append({"slot": s.id, "start": s.start.isoformat(timespec="minutes"), "removed": gone, "added": new,
                    "words": text})
    return out


def repair(inputs: Dict[str, Any]) -> Dict[str, Any]:
    started = time.monotonic()
    req, applied, removed = apply_changes(inputs)
    if not req.get("slots"):          # every slot removed (the week's only booking cancelled): nothing left to staff
        return {"status": "optimal", "applied": applied, "schedule": [], "changes": [], "changed_assignments": 0,
                "fewest_changes_proven": True, "rules_met": [], "soft_score": 0, "unstaffed": [],
                "solve_ms": round((time.monotonic() - started) * 1000),
                "size": {"people": len(req.get("people") or []), "slots": 0, "rules": len(req.get("rules") or [])}}
    p = parse(req, internal=True)
    applied += [p.words(r) for r in p.rules if r["rule"] == "unavailable"]
    before = current_assignments(p, inputs.get("current_schedule"), removed)
    limit, deterministic = options(inputs)
    model = Model(p)
    for lit in model.lit.values():
        model.m.Add(lit == 1)
    moved = sum(1 - model.x[k] for k in before) + sum(v for k, v in model.x.items() if k not in before)
    for k, v in model.x.items():
        model.m.AddHint(v, k in before)
    model.m.Minimize(moved)
    solver = _solver(limit * MINIMIZE_SHARE, deterministic)
    status = solver.Solve(model.m)
    size = {"people": len(p.people), "slots": len(p.slots), "rules": len(p.rules)}
    if status == cp_model.INFEASIBLE:
        out = explain.explain(p)
        return {**out, "applied": applied, "solve_ms": round((time.monotonic() - started) * 1000), "size": size}
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {"status": "timeout", "applied": applied, "size": size,
                "message": f"No repaired schedule was found within {limit:g} s; raise time_limit_s (up to 60).",
                "solve_ms": round((time.monotonic() - started) * 1000)}
    fewest = round(solver.ObjectiveValue())
    proven = status == cp_model.OPTIMAL
    values = {k: solver.Value(v) for k, v in model.x.items()}
    if model.soft:   # the preferences, without giving up the fewest changes
        model.m.ClearObjective()
        model.m.ClearHints()
        model.m.Add(moved <= fewest)
        for k, v in model.x.items():
            model.m.AddHint(v, values[k])
        model.m.Maximize(sum(w * lit for w, lit, _ in model.soft))
        left = max(limit - (time.monotonic() - started), 0.5)
        second = _solver(left, deterministic)
        st2 = second.Solve(model.m)
        if st2 in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            values = {k: second.Value(v) for k, v in model.x.items()}
    assign: Dict[str, List[str]] = defaultdict(list)
    for (pid, si), v in values.items():
        if v:
            assign[p.slots[si].id].append(pid)
    report = checker.check(p, assign)
    if report["violations"]:
        raise RuntimeError("the repaired schedule failed the independent check: "
                           + "; ".join(v["words"] for v in report["violations"][:3]))
    changes = _changes(p, before, assign)
    return {"status": "optimal" if proven else "feasible", "applied": applied,
            "schedule": schedule_rows(p, assign), "changes": changes,
            **({"ics": calendar.ics(p, assign)} if inputs.get("ics") else {}),
            "changed_assignments": sum(len(c["removed"]) + len(c["added"]) for c in changes),
            "fewest_changes_proven": proven,
            "rules_met": [r for r in report["rules_met"] if r["rule"] != "unavailable"],
            "soft_score": report["soft_score"],
            "unstaffed": [s.id for s in p.slots if not s.required and not assign.get(s.id)],
            "solve_ms": round((time.monotonic() - started) * 1000), "size": size}
