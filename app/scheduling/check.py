"""An independent check of a schedule against every hard rule, with plain loops and no CP-SAT.

It shares only the rule *selectors* with the model (which slots and people a rule is about, in problem.py),
never its constraints. A schedule with any violation is never returned; `rules_met` and `soft_score` in the
response come from here.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List

from app.scheduling.problem import (Problem, Slot, allows, away, group_slots, period_key, rule_people,
                                    rule_slots)


def _needs_skill(p: Problem, skill: str) -> set:
    """Slot ids that a requires rule with this skill covers (all slots when no rule names the skill)."""
    covered = {s.id for r in p.rules if r["rule"] == "requires" and r.get("skill") == skill and r["count"] > 0
               for s in rule_slots(p, r)}
    return covered or {s.id for s in p.slots}


def check(p: Problem, assign: Dict[str, List[str]]) -> Dict[str, Any]:
    slot = p.slot
    used = {sid for sid, who in assign.items() if who}
    worked: Dict[str, List[Slot]] = defaultdict(list)   # person -> slots
    for sid, who in assign.items():
        for pid in who:
            worked[pid].append(slot[sid])
    violations: List[Dict[str, Any]] = []

    def bad(rule_id: str, text: str) -> None:
        violations.append({"rule": rule_id, "words": text})

    # structure
    for pid, ss in worked.items():
        if pid not in p.person:
            bad("structure", f"unknown person {pid}")
        ss = sorted(ss, key=lambda s: s.s)
        for a, b in zip(ss, ss[1:]):
            if b.s < a.e:
                bad("structure", f"{p.name(pid)} is in overlapping slots {a.id} and {b.id}")
    per_resource: Dict[str, List[Slot]] = defaultdict(list)
    for sid in used:
        if slot[sid].resource is not None:
            per_resource[slot[sid].resource].append(slot[sid])
    for res, ss in per_resource.items():
        ss = sorted(ss, key=lambda s: s.s)
        for i, a in enumerate(ss):
            for b in ss[i + 1:]:
                if b.s < a.e:
                    bad("structure", f"{res} holds overlapping slots {a.id} and {b.id}")
    expected: Dict[str, int] = {}
    for r in p.rules:
        if r["rule"] == "requires":
            for s in rule_slots(p, r):
                expected[s.id] = expected.get(s.id, 0) + r["count"]
    for s in p.slots:
        n = len(assign.get(s.id, []))
        if s.required and n == 0 and expected.get(s.id, 1) > 0:
            bad("structure", f"required slot {s.id} has nobody")
        if n and n != expected.get(s.id, 1):
            bad("structure", f"slot {s.id} has {n} people, not {expected.get(s.id, 1)}")

    # hard rules
    met: Dict[str, bool] = {}
    for r in p.hard_rules():
        rid, kind = r["id"], r["rule"]
        before = len(violations)
        if kind == "available":
            own = [x for x in p.rules if x["rule"] == "available" and x["person"] == r["person"]]
            for s in worked.get(r["person"], []):
                if not any(allows(x, s) for x in own):
                    bad(rid, f"{p.name(r['person'])} works {s.id} outside their availability")
        elif kind == "unavailable":
            for s in worked.get(r["person"], []):
                if away(r, s):
                    bad(rid, f"{p.name(r['person'])} works {s.id} while away")
        elif kind == "requires":
            for s in rule_slots(p, r):
                if s.id not in used:
                    continue
                have = [q for q in assign[s.id] if not r.get("skill") or r["skill"] in p.person[q].skills]
                if len(have) < r["count"]:
                    bad(rid, f"slot {s.id} has {len(have)} of the {r['count']} needed")
        elif kind == "max_per_period":
            chosen = {s.id for s in rule_slots(p, r)}
            for pid in rule_people(p, r):
                counts: Dict[Any, set] = defaultdict(set)
                for s in worked.get(pid, []):
                    if s.id in chosen:
                        counts[period_key(s, r["period"])].add(s.day if r.get("unit") == "days" else s.id)
                for key, items in counts.items():
                    if len(items) > r["count"]:
                        bad(rid, f"{p.name(pid)} has {len(items)} in one {r['period']} (at most {r['count']})")
        elif kind == "buffer_after":
            first = {s.id for s in rule_slots(p, r)}
            for res, ss in per_resource.items():
                for a in ss:
                    if a.id not in first:
                        continue
                    for b in ss:
                        if b.id != a.id and a.s <= b.s < a.e + r["minutes"]:
                            bad(rid, f"{b.id} starts less than {r['minutes']} min after {a.id} on {res}")
        elif kind == "always_with":
            slot_scope = r.get("scope") == "slot"
            for s in worked.get(r["person"], []):
                ok = any(t.id == s.id if slot_scope else (t.location == s.location and t.s < s.e and s.s < t.e)
                         for q in r["with"] for t in worked.get(q, []))
                if not ok:
                    bad(rid, f"{p.name(r['person'])} works {s.id} without " + " or ".join(r["with"]))
        elif kind == "never_together":
            scope = r.get("scope") or "location"
            people = r["people"]
            for i, a_id in enumerate(people):
                for b_id in people[i + 1:]:
                    for a in worked.get(a_id, []):
                        for b in worked.get(b_id, []):
                            same = a.id == b.id if scope == "slot" else (
                                a.s < b.e and b.s < a.e and (scope == "time" or a.location == b.location))
                            if same:
                                bad(rid, f"{p.name(a_id)} ({a.id}) and {p.name(b_id)} ({b.id}) work together")
        elif kind == "min_rest":
            gap = r["hours"] * 60
            for pid in rule_people(p, r):
                ss = [s for s in worked.get(pid, []) if not r.get("slot_type") or s.type == r["slot_type"]]
                for a in ss:
                    for b in ss:
                        if a.e <= b.s < a.e + gap and (r.get("between") != "days" or a.day != b.day):
                            bad(rid, f"{p.name(pid)} has under {r['hours']:g} h between {a.id} and {b.id}")
        met[rid] = len(violations) == before

    rules_met = [{"id": r["id"], "rule": r["rule"], "met": met[r["id"]], "words": p.words(r)}
                 for r in p.hard_rules()]

    # soft rules
    score = top = 0
    for r in p.soft_rules():
        w = int(r.get("weight", 10))
        kept = units = 0
        if r.get("same_person"):
            need = _needs_skill(p, r["skill"]) if r.get("skill") else {s.id for s in p.slots}
            for g, ss in group_slots(p, r).items():
                ss = [s for s in ss if s.id in need]
                if len(ss) < 2:
                    continue
                units += 1
                sets = [set(q for q in assign.get(s.id, []) if not r.get("skill") or r["skill"] in p.person[q].skills)
                        for s in ss]
                if set.intersection(*sets):
                    kept += 1
        elif r.get("mode") == "only":
            inside = {s.id for s in rule_slots(p, r)}
            for s in p.slots:
                if s.id not in inside:
                    units += 1
                    kept += r["person"] not in assign.get(s.id, [])
        else:
            for s in rule_slots(p, r):
                units += 1
                on = r["person"] in assign.get(s.id, [])
                kept += on if r.get("mode") != "avoid" else not on
        score += w * kept
        top += w * units
        rules_met.append({"id": r["id"], "rule": r["rule"], "soft": True, "kept": kept, "of": units,
                          "words": p.words(r)})
    return {"violations": violations, "rules_met": rules_met,
            "soft_score": {"score": score, "max": top, "percent": round(100 * score / top, 1) if top else 100.0}}
