"""Why a schedule is impossible: the smallest set of hard rules that clash, in plain words, plus 2-3
changes that each make the whole problem solvable (every suggestion is tested before it is offered).

1. CP-SAT with every hard rule as an assumption: its core is a set of rules that can't all hold.
2. Shrunk by deletion: a rule whose removal leaves the rest still impossible is not part of the reason.
   Each test reuses the model with fewer assumptions; the loop has its own time budget (a set that isn't
   proven smallest in time says minimal: false).
3. Suggestions: for each rule in the set, its relaxations in order (one more day, one more per period, a
   shorter buffer, another partner...), then dropping it; the first that make the problem solvable win.
4. Impossible without any rule: the data itself (a moment needing more people than exist, a resource
   with overlapping required slots) is named.
5. Why, in facts (`conflicts.reasons`): a "needs N <skill>" rule in the set says how many people have that skill
   ("only Hana is a hygienist"), or the moment needing more of them than there are. And `staffing`: adding
   people with that skill, tested like the suggestions ("Add a hygienist"); kept apart from `suggestions`, whose
   changes are rule changes a repair accepts as is.
"""
from __future__ import annotations

import dataclasses
import time
from collections import defaultdict
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ortools.sat.python import cp_model

from app.scheduling import rules as R
from app.scheduling.problem import Person, Problem, Slot, rule_slots

MINIMIZE_S, SUGGEST_S, PROBE_S = 3.0, 6.0, 2.0
MAX_SUGGESTIONS = 3


def _when(s: Slot) -> str:
    return f"{s.start:%a} {s.start.day} {s.start:%b %H:%M}"


def _solve(model, assumptions: List[Any], limit: float) -> Tuple[int, List[int]]:
    model.m.ClearAssumptions()
    model.m.AddAssumptions(assumptions)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(limit, 0.05)
    solver.parameters.num_workers = 1   # cores (sufficient assumptions) come from one search worker
    solver.parameters.random_seed = 0
    status = solver.Solve(model.m)
    core = list(solver.SufficientAssumptionsForInfeasibility()) if status == cp_model.INFEASIBLE else []
    return status, core


def feasible(p: Problem, limit: float) -> Optional[bool]:
    """Can every hard rule of p hold? None when the time limit says nothing."""
    from app.scheduling.solve import Model
    model = Model(p)
    for lit in model.lit.values():
        model.m.Add(lit == 1)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(limit, 0.05)
    solver.parameters.num_workers = 8
    solver.parameters.random_seed = 0
    status = solver.Solve(model.m)
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return True
    return False if status == cp_model.INFEASIBLE else None


def smallest_conflict(p: Problem, budget: float = MINIMIZE_S) -> Tuple[Optional[List[str]], bool]:
    """(rule ids that clash, proven smallest?). None: the solver couldn't say within the budget."""
    from app.scheduling.solve import Model
    deadline = time.monotonic() + budget
    model = Model(p)
    ids = list(model.lit)
    by_index = {model.lit[i].Index(): i for i in ids}
    status, core = _solve(model, [model.lit[i] for i in ids], max(budget, 1.0))
    if status != cp_model.INFEASIBLE:
        return None, False
    keep = [by_index[c] for c in core if c in by_index]
    keep.sort(key=ids.index)
    proven = True
    i = 0
    while i < len(keep):   # deletion: is the rest still impossible without keep[i]?
        left = deadline - time.monotonic()
        if left <= 0:
            proven = False
            break
        trial = keep[:i] + keep[i + 1:]
        status, core = _solve(model, [model.lit[x] for x in trial], min(left, PROBE_S))
        if status == cp_model.INFEASIBLE:
            smaller = {by_index[c] for c in core if c in by_index}
            keep = [x for x in trial if x in smaller] if smaller else trial   # the new core may be smaller still
        else:
            if status != cp_model.OPTIMAL and status != cp_model.FEASIBLE:
                proven = False   # unknown in time: keep it, but don't claim the set is the smallest
            i += 1
    return keep, proven


# -- relaxations ---------------------------------------------------------------------------------------------
def relaxations(p: Problem, r: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    """Ways to loosen one rule, mildest first (each a full replacement rule with the same id)."""
    k = r["rule"]
    if k == "available":
        if r.get("days"):   # the days that have slots first (most slots first): those are the ones that help
            count = {d: sum(s.weekday == d for s in p.slots) for d in R.DAYS}
            order = sorted((d for d in R.DAYS if d not in r["days"] and count[d]), key=lambda d: -count[d])
            for d in order[:3]:
                yield {**r, "days": [x for x in R.DAYS if x in r["days"] or x == d]}
        if r.get("except_dates"):
            yield {k2: v for k2, v in r.items() if k2 != "except_dates"}
        if r.get("from") or r.get("to"):
            yield {k2: v for k2, v in r.items() if k2 not in ("from", "to")}
        if r.get("locations"):
            yield {k2: v for k2, v in r.items() if k2 != "locations"}
    elif k == "requires" and r["count"] > 1:   # never "needs 0": dropping the rule says that honestly
        yield {**r, "count": r["count"] - 1}
    elif k == "max_per_period":
        yield {**r, "count": r["count"] + 1}
        yield {**r, "count": r["count"] + 2}
    elif k == "buffer_after":
        for m in (r["minutes"] - 5, r["minutes"] - 10):
            if m >= 1:
                yield {**r, "minutes": m}
    elif k == "always_with":
        partners = set(r["with"])
        skills = {s for q in r["with"] for s in p.person[q].skills}
        for q in p.people:   # someone like the current partners first
            if q.id != r["person"] and q.id not in partners and q.skills & skills:
                yield {**r, "with": [*r["with"], q.id]}
        if (r.get("scope") or "location") == "slot":
            yield {**r, "scope": "location"}
    elif k == "never_together":
        scope = r.get("scope") or "location"
        if scope == "time":
            yield {**r, "scope": "location"}
        if scope in ("time", "location"):
            yield {**r, "scope": "slot"}
    elif k == "min_rest":
        for h in (r["hours"] - 1, r["hours"] - 2):
            if h > 0:
                yield {**r, "hours": h}
        if r.get("between") != "days":
            yield {**r, "between": "days"}


def suggestions(p: Problem, ids: List[str], budget: float = SUGGEST_S) -> List[Dict[str, Any]]:
    """Up to MAX_SUGGESTIONS changes, each tested: with it, every hard rule can hold."""
    deadline = time.monotonic() + budget
    by_id = {r["id"]: r for r in p.rules}
    out: List[Dict[str, Any]] = []
    tried = 0
    candidates: List[Tuple[Dict[str, Any], str]] = []
    for rid in ids:   # one mildest change per rule first, then the others, then dropping a rule
        options = list(relaxations(p, by_id[rid]))
        if options:
            candidates.append((options[0], rid))
    for rid in ids:
        candidates += [(o, rid) for o in list(relaxations(p, by_id[rid]))[1:]]
    candidates += [({}, rid) for rid in ids]
    seen_rule = set()
    for new, rid in candidates:
        if len(out) >= MAX_SUGGESTIONS or time.monotonic() >= deadline:
            break
        if rid in seen_rule and new:
            continue   # one suggestion per rule is enough
        rules = [new if x["id"] == rid else x for x in p.rules if new or x["id"] != rid]
        tried += 1
        if feasible(dataclasses.replace(p, rules=rules), min(PROBE_S, deadline - time.monotonic())):
            old = p.words(by_id[rid])
            if new:
                out.append({"change": {"replace_rule": new}, "rule": rid,
                            "words": f"Change \"{old}\" to \"{p.words(new)}\""})
            else:
                out.append({"change": {"remove_rule": rid}, "rule": rid, "words": f"Drop \"{old}\""})
            seen_rule.add(rid)
    return out


# -- why, in facts, and the people who would fix it ------------------------------------------------------------
def _a(word: str) -> str:
    return ("an " if word[:1].lower() in "aeiou" else "a ") + word


def _many(n: int, word: str) -> str:
    return _a(word) if n == 1 else f"{n} {word}s"


def _out(p: Problem, r: Dict[str, Any]) -> List[str]:
    """Who has the skill a "needs N <skill>" rule asks for but is away (an `unavailable` rule) for every one of its
    slots."""
    from app.scheduling.problem import away
    slots = rule_slots(p, r)
    gone = []
    for q in p.people:
        if r["skill"] not in q.skills or not slots:
            continue
        mine = [u for u in p.rules if u["rule"] == "unavailable" and u.get("person") == q.id]
        if mine and all(any(away(u, s) for u in mine) for s in slots):
            gone.append(q.name)
    return gone


def _short(p: Problem, r: Dict[str, Any]) -> Tuple[List[str], int, int]:
    """A "needs N <skill>" rule: (who has the skill and isn't away then, how many its slots need at the busiest
    moment, how many of those slots run then)."""
    from app.scheduling.solve import cliques
    gone = set(_out(p, r))
    skilled = [q.name for q in p.people if r["skill"] in q.skills and q.name not in gone]
    busiest = max((len(k) for k in cliques(rule_slots(p, r))), default=1)
    return skilled, max(busiest, 1) * r["count"], busiest


def reasons(p: Problem, ids: List[str]) -> List[str]:
    """Facts behind the clash that the rule words alone don't say."""
    from app.scheduling.solve import cliques
    by_id = {r["id"]: r for r in p.rules}
    out: List[str] = []
    for rid in ids:
        r = by_id[rid]
        if r["rule"] != "requires" or not r.get("skill"):
            continue
        skilled, need, busiest = _short(p, r)
        skill = r["skill"]
        gone = _out(p, r)
        if not skilled and gone:
            out.append(f"no {skill} is free then ({' and '.join(gone) if len(gone) < 3 else ', '.join(gone)} "
                       f"{'is' if len(gone) == 1 else 'are'} out)")
        elif not skilled:
            out.append(f"nobody is {_a(skill)}")
        elif len(skilled) < r["count"] or (len(skilled) <= need and busiest <= 1):   # no one to spare
            out.append(f"only {' and '.join(skilled) if len(skilled) < 3 else ', '.join(skilled)} "
                       f"{'is ' + _a(skill) if len(skilled) == 1 else 'are ' + skill + 's'}")
        elif len(skilled) <= need:
            k = max(cliques(rule_slots(p, r)), key=len)
            first = min(k, key=lambda x: x.s)
            what = f"{r['slot_type']}s" if r.get("slot_type") else "slots"
            out.append(f"{_when(first)} has {len(k)} {what} at once, needing {len(k) * r['count']} {skill}s; there "
                       f"{'is' if len(skilled) == 1 else 'are'} only {len(skilled)}")
    return list(dict.fromkeys(out))


def staffing(p: Problem, ids: List[str], budget: float = PROBE_S * 2) -> List[Dict[str, Any]]:
    """People with a needed skill who would make every hard rule hold (each tested), e.g. "Add a hygienist"."""
    deadline = time.monotonic() + budget
    by_id = {r["id"]: r for r in p.rules}
    out: List[Dict[str, Any]] = []
    for rid in ids:
        r = by_id[rid]
        if r["rule"] != "requires" or not r.get("skill") or time.monotonic() >= deadline:
            continue
        skilled, need, _ = _short(p, r)
        if len(skilled) > need or any(x["add_people"]["skill"] == r["skill"] for x in out):
            continue                     # people to spare: more of them wouldn't be why it works
        more = max(need - len(skilled), 1)
        extra = [Person(f"_new{i}", f"new {r['skill']} {i + 1}", frozenset([r["skill"]])) for i in range(more)]
        people = list(p.people) + extra
        trial = dataclasses.replace(p, people=people, person={q.id: q for q in people})
        if feasible(trial, min(PROBE_S, deadline - time.monotonic())):
            out.append({"add_people": {"skill": r["skill"], "count": more},
                        "words": f"Add {_many(more, r['skill'])}"})
    return out


# -- impossible without any rule: the data --------------------------------------------------------------------
def data_reasons(p: Problem) -> List[str]:
    """What makes the slots themselves impossible (every hard rule switched off)."""
    from app.scheduling.solve import cliques
    out: List[str] = []
    per_resource: Dict[str, List[Slot]] = defaultdict(list)
    for s in p.slots:
        if s.required and s.resource is not None:
            per_resource[s.resource].append(s)
    for res, ss in per_resource.items():
        ss.sort(key=lambda s: s.s)
        for a, b in zip(ss, ss[1:]):
            if b.s < a.e:
                out.append(f"{res} has two required slots at once: {a.id} ({_when(a)}) and {b.id} ({_when(b)})")
                break
    covered = {s.index for r in p.rules if r["rule"] == "requires" for s in rule_slots(p, r)}
    needy = [s for s in p.slots if s.required and s.index not in covered]   # 1 person each, whatever the rules
    for k in cliques(needy):
        if len(k) > len(p.people):
            first = min(k, key=lambda s: s.s)
            out.append(f"{_when(first)} needs {len(k)} people at once, and only {len(p.people)} exist")
            break
    return out[:3] or ["The slots can't all be staffed even without any rule."]


def explain(p: Problem) -> Dict[str, Any]:
    ids, proven = smallest_conflict(p)
    if ids is None:
        return {"status": "timeout", "message": "The rules can't all hold, and the clashing rules weren't found "
                                                "within the time limit."}
    if not ids:
        return {"status": "conflict", "conflicts": {"rules": [], "words": data_reasons(p), "minimal": True},
                "suggestions": []}
    by_id = {r["id"]: r for r in p.rules}
    return {"status": "conflict",
            "conflicts": {"rules": ids, "words": [p.words(by_id[i]) for i in ids], "minimal": proven,
                          "reasons": reasons(p, ids)},
            "suggestions": suggestions(p, ids), "staffing": staffing(p, ids)}
