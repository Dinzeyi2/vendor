"""The CP-SAT model behind POST /v1/schedule/build.

Variables: x[person, slot] (the person works that slot) and used[slot] (the slot happens; always for a
required slot). Always on, whatever the rules: nobody is in two overlapping slots, a resource holds one
slot at a time, and a slot that happens gets its staff (the sum of its `requires` counts, else 1 person).
Each hard rule has its own literal, so the same model answers "which rules clash" with assumptions.
`prefer` rules are the objective. Every schedule returned is re-checked by check.py.
"""
from __future__ import annotations

import bisect
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from ortools.sat.python import cp_model

from app.errors import OperationError
from app.scheduling import check as checker
from app.scheduling.problem import (Problem, Slot, allows, group_slots, parse, period_key, rule_people,
                                    rule_slots)

DEFAULT_LIMIT_S, MAX_LIMIT_S = 10.0, 60.0
WORKERS = 8


def cliques(slots: List[Slot]) -> List[List[Slot]]:
    """Sets of slots that are all running at one moment: every overlapping pair shares one of them."""
    out: List[List[Slot]] = []
    active: List[Slot] = []
    ordered = sorted(slots, key=lambda s: (s.s, s.e))
    for i, s in enumerate(ordered):
        active = [a for a in active if a.e > s.s]
        active.append(s)
        nxt = ordered[i + 1].s if i + 1 < len(ordered) else None
        if len(active) > 1 and nxt != s.s:   # the last slot starting at this moment: the set is complete
            out.append(list(active))
    return out


def by_location(slots: List[Slot]) -> Dict[Optional[str], List[Slot]]:
    out: Dict[Optional[str], List[Slot]] = defaultdict(list)
    for s in slots:
        out[s.location].append(s)
    return out


def needs_skill(p: Problem, skill: Optional[str]) -> Dict[int, bool]:
    """For a same-person preference with a skill: the slots that call for that skill (a requires rule with
    it covers them). Without any such rule, every slot does."""
    if not skill:
        return {s.index: True for s in p.slots}
    marked = {s.index: False for s in p.slots}
    found = False
    for r in p.rules:
        if r["rule"] == "requires" and r.get("skill") == skill and r["count"] > 0:
            found = True
            for s in rule_slots(p, r):
                marked[s.index] = True
    return marked if found else {s.index: True for s in p.slots}


class Model:
    def __init__(self, p: Problem):
        self.p = p
        self.m = cp_model.CpModel()
        self.x: Dict[Tuple[str, int], cp_model.IntVar] = {
            (q.id, s.index): self.m.NewBoolVar(f"x_{q.id}_{s.id}") for q in p.people for s in p.slots}
        self.used = {s.index: self.m.NewBoolVar(f"used_{s.id}") for s in p.slots}
        self.lit = {r["id"]: self.m.NewBoolVar(f"rule_{r['id']}") for r in p.hard_rules()}
        self.soft: List[Tuple[int, Any, str]] = []   # (weight, literal kept, rule id)
        self._structure()
        for r in p.rules:
            getattr(self, "_" + r["rule"])(r)

    # -- always on ---------------------------------------------------------------------------------------
    def _structure(self) -> None:
        p, m = self.p, self.m
        for s in p.slots:
            if s.required:
                m.Add(self.used[s.index] == 1)
        for k in cliques(p.slots):   # nobody in two overlapping slots
            for q in p.people:
                m.AddAtMostOne(self.x[q.id, s.index] for s in k)
        per_resource: Dict[str, List[Slot]] = defaultdict(list)
        for s in p.slots:
            if s.resource is not None:
                per_resource[s.resource].append(s)
        for slots in per_resource.values():   # one slot at a time on a resource
            for k in cliques(slots):
                m.AddAtMostOne(self.used[s.index] for s in k)
        reqs: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for r in p.rules:
            if r["rule"] == "requires":
                for s in rule_slots(p, r):
                    reqs[s.index].append(r)
        for s in p.slots:   # a slot that happens gets its staff; one that doesn't has nobody
            staff = sum(self.x[q.id, s.index] for q in p.people)
            if not reqs[s.index]:
                m.Add(staff == self.used[s.index])
                continue
            total = []
            for r in reqs[s.index]:
                on = self.lit[r["id"]]
                if not s.required:   # on and the slot happens
                    w = m.NewBoolVar("")
                    m.AddBoolAnd([on, self.used[s.index]]).OnlyEnforceIf(w)
                    m.AddBoolOr([on.Not(), self.used[s.index].Not()]).OnlyEnforceIf(w.Not())
                    on = w
                total.append(r["count"] * on)
                if r.get("skill"):
                    m.Add(sum(self.x[q.id, s.index] for q in p.people if r["skill"] in q.skills)
                          >= r["count"] * on)
            m.Add(staff == sum(total))
            if not s.required:   # an optional slot happens only with somebody in it
                m.Add(staff >= 1).OnlyEnforceIf(self.used[s.index])

    # -- hard rules -----------------------------------------------------------------------------------
    def _available(self, r: Dict[str, Any]) -> None:
        if getattr(self, "_available_done", None) is None:   # one person's availability rules are a union
            self._available_done = set()
        if r["person"] in self._available_done:
            return
        self._available_done.add(r["person"])
        own = [x for x in self.p.rules if x["rule"] == "available" and x["person"] == r["person"]]
        for s in self.p.slots:
            if not any(allows(x, s) for x in own):
                self.m.AddBoolOr([self.x[r["person"], s.index].Not()] + [self.lit[x["id"]].Not() for x in own])

    def _requires(self, r: Dict[str, Any]) -> None:
        pass   # in _structure: the staff a slot gets

    def _max_per_period(self, r: Dict[str, Any]) -> None:
        on = self.lit[r["id"]]
        slots = rule_slots(self.p, r)
        groups: Dict[Tuple, List[Slot]] = defaultdict(list)
        for s in slots:
            groups[period_key(s, r["period"])].append(s)
        for pid in rule_people(self.p, r):
            for ss in groups.values():
                if r.get("unit") == "days":
                    days: Dict[Any, List[Slot]] = defaultdict(list)
                    for s in ss:
                        days[s.day].append(s)
                    if len(days) <= r["count"]:
                        continue
                    worked = []
                    for d, ds in days.items():
                        w = self.m.NewBoolVar("")
                        self.m.AddMaxEquality(w, [self.x[pid, s.index] for s in ds])
                        worked.append(w)
                    self.m.Add(sum(worked) <= r["count"]).OnlyEnforceIf(on)
                elif len(ss) > r["count"]:
                    self.m.Add(sum(self.x[pid, s.index] for s in ss) <= r["count"]).OnlyEnforceIf(on)

    def _buffer_after(self, r: Dict[str, Any]) -> None:
        on, gap = self.lit[r["id"]], r["minutes"]
        first = {s.index for s in rule_slots(self.p, r)}
        per_resource: Dict[str, List[Slot]] = defaultdict(list)
        for s in self.p.slots:
            if s.resource is not None:
                per_resource[s.resource].append(s)
        for slots in per_resource.values():
            slots.sort(key=lambda s: s.s)
            for i, a in enumerate(slots):
                if a.index not in first:
                    continue
                for b in slots[i + 1:]:
                    if b.s >= a.e + gap:
                        break
                    self.m.AddBoolOr([self.used[a.index].Not(), self.used[b.index].Not()]).OnlyEnforceIf(on)
                # (a slot starting with a, or before it and still running, overlaps it: _structure forbids that)

    def _partners(self, scope: str) -> Dict[int, List[Slot]]:
        """Each slot -> the slots that count as "together" with it: itself (scope slot), or every slot at
        the same location overlapping it (scope location)."""
        out: Dict[int, List[Slot]] = {s.index: [s] for s in self.p.slots}
        if scope == "slot":
            return out
        for slots in by_location(self.p.slots).values():
            slots = sorted(slots, key=lambda s: s.s)
            starts = [s.s for s in slots]
            for s in slots:
                hi = bisect.bisect_left(starts, s.e)
                out[s.index] = [t for t in slots[:hi] if t.e > s.s]
        return out

    def _always_with(self, r: Dict[str, Any]) -> None:
        on, pid = self.lit[r["id"]], r["person"]
        partners = self._partners(r.get("scope") or "location")
        for s in self.p.slots:
            self.m.AddBoolOr([self.x[q, t.index] for q in r["with"] for t in partners[s.index]]) \
                .OnlyEnforceIf([self.x[pid, s.index], on])

    def _never_together(self, r: Dict[str, Any]) -> None:
        on, people = self.lit[r["id"]], r["people"]
        scope = r.get("scope") or "location"
        if scope == "slot":
            sets = [[s] for s in self.p.slots]
        elif scope == "time":
            sets = cliques(self.p.slots) + [[s] for s in self.p.slots]
        else:
            sets = [k for slots in by_location(self.p.slots).values() for k in cliques(slots)] + \
                [[s] for s in self.p.slots]
        for k in sets:   # at most one of these people at that moment (each is in at most one slot anyway)
            self.m.Add(sum(self.x[q, s.index] for q in people for s in k) <= 1).OnlyEnforceIf(on)

    def _min_rest(self, r: Dict[str, Any]) -> None:
        on, gap = self.lit[r["id"]], int(round(r["hours"] * 60))
        slots = sorted(rule_slots(self.p, {"slot_type": r.get("slot_type")}), key=lambda s: s.s)
        starts = [s.s for s in slots]
        pairs = []
        for a in slots:
            lo, hi = bisect.bisect_left(starts, a.e), bisect.bisect_left(starts, a.e + gap)
            pairs += [(a, b) for b in slots[lo:hi] if r.get("between") != "days" or b.day != a.day]
        for pid in rule_people(self.p, r):
            for a, b in pairs:
                self.m.AddBoolOr([self.x[pid, a.index].Not(), self.x[pid, b.index].Not()]).OnlyEnforceIf(on)

    # -- soft -------------------------------------------------------------------------------------------
    def _prefer(self, r: Dict[str, Any]) -> None:
        w = int(r.get("weight", 10))
        if not r.get("same_person"):
            for s in rule_slots(self.p, r):
                lit = self.x[r["person"], s.index]
                self.soft.append((w, lit.Not() if r.get("mode") == "avoid" else lit, r["id"]))
            return
        need = needs_skill(self.p, r.get("skill"))
        who = [q.id for q in self.p.people if not r.get("skill") or r["skill"] in q.skills]
        for g, slots in group_slots(self.p, r).items():
            slots = [s for s in slots if need[s.index]]
            if len(slots) < 2:
                continue
            ys = []
            for q in who:
                y = self.m.NewBoolVar("")
                for s in slots:
                    self.m.AddImplication(y, self.x[q, s.index])
                ys.append(y)
            kept = self.m.NewBoolVar(f"kept_{r['id']}_{g}")
            self.m.AddBoolOr(ys).OnlyEnforceIf(kept)
            self.soft.append((w, kept, r["id"]))


def _solver(limit: float, deterministic: bool) -> cp_model.CpSolver:
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = limit
    solver.parameters.num_workers = 1 if deterministic else WORKERS
    solver.parameters.random_seed = 0
    return solver


def conflict(p: Problem, limit: float) -> Dict[str, Any]:
    """The hard rules that can't all hold together (CP-SAT assumptions; milestone 2 makes the set minimal
    and adds suggested changes)."""
    model = Model(p)
    lits = list(model.lit.items())
    model.m.AddAssumptions([lit for _, lit in lits])
    solver = _solver(max(limit, 1.0), deterministic=True)
    status = solver.Solve(model.m)
    if status != cp_model.INFEASIBLE:
        return {"status": "timeout", "message": "The rules couldn't all be met within the time limit, and the "
                                                "conflicting rules weren't found in time."}
    core = set(solver.SufficientAssumptionsForInfeasibility())
    ids = [rid for rid, lit in lits if lit.Index() in core]
    if not ids:
        return {"status": "conflict", "conflicts": {
            "rules": [], "words": ["The slots can't be staffed even without any rule: some moment needs more "
                                   "people than exist, or a resource has overlapping slots."]}}
    by_id = {r["id"]: r for r in p.rules}
    return {"status": "conflict", "conflicts": {"rules": ids, "words": [p.words(by_id[i]) for i in ids]}}


def build(inputs: Dict[str, Any]) -> Dict[str, Any]:
    started = time.monotonic()
    p = parse(inputs)
    limit = inputs.get("time_limit_s", DEFAULT_LIMIT_S)
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not 0 < limit <= MAX_LIMIT_S:
        raise OperationError(f"input 'time_limit_s' must be a number of seconds, more than 0 and at most {MAX_LIMIT_S:g}")
    deterministic = inputs.get("deterministic", False)
    if not isinstance(deterministic, bool):
        raise OperationError("input 'deterministic' must be true or false")
    model = Model(p)
    for lit in model.lit.values():
        model.m.Add(lit == 1)
    if model.soft:
        model.m.Maximize(sum(w * lit for w, lit, _ in model.soft))
    solver = _solver(float(limit), deterministic)
    status = solver.Solve(model.m)
    if status == cp_model.INFEASIBLE:
        out = conflict(p, float(limit))
    elif status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        assign: Dict[str, List[str]] = defaultdict(list)
        for (pid, si), v in model.x.items():
            if solver.Value(v):
                assign[p.slots[si].id].append(pid)
        report = checker.check(p, assign)
        if report["violations"]:   # never return a schedule that breaks a hard rule
            raise RuntimeError("the solver's schedule failed the independent check: "
                               + "; ".join(v["words"] for v in report["violations"][:3]))
        out = {"status": "optimal" if status == cp_model.OPTIMAL else "feasible",
               "schedule": schedule_rows(p, assign), "rules_met": report["rules_met"],
               "soft_score": report["soft_score"],
               "unstaffed": [s.id for s in p.slots if not s.required and not assign.get(s.id)]}
    else:
        out = {"status": "timeout", "message": f"No schedule was found within {float(limit):g} s; raise "
                                               f"time_limit_s (up to {MAX_LIMIT_S:g}) or split the problem."}
    out["solve_ms"] = round((time.monotonic() - started) * 1000)
    out["size"] = {"people": len(p.people), "slots": len(p.slots), "rules": len(p.rules)}
    return out


def schedule_rows(p: Problem, assign: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    rows = []
    for s in p.slots:
        for pid in sorted(assign.get(s.id, [])):
            rows.append({"slot": s.id, "person": pid, "start": s.start.isoformat(timespec="minutes"),
                         "end": s.end.isoformat(timespec="minutes"),
                         **{k: v for k, v in (("resource", s.resource), ("location", s.location),
                                              ("type", s.type), ("group", s.group)) if v is not None}})
    rows.sort(key=lambda x: (x["start"], x["slot"], x["person"]))
    return rows
