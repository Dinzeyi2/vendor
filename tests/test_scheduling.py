"""Cognex Scheduling (app/scheduling): each rule block binds and can be the reason for a conflict; the
independent checker catches what the model must never return; the dental group builds."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app.errors import OperationError
from app.scheduling import check as checker
from app.scheduling import rules as R
from app.scheduling import samples
from app.scheduling.problem import parse
from app.scheduling.solve import build

MON = date(2026, 3, 2)   # a Monday


def at(day: int, hhmm: str) -> str:
    h, m = hhmm.split(":")
    return datetime(MON.year, MON.month, MON.day, int(h), int(m)).__add__(timedelta(days=day)).isoformat(timespec="minutes")


def slot(sid, day, start, end, **kw):
    return {"id": sid, "start": at(day, start), "end": at(day, end), **kw}


def person(pid, *skills, name=None):
    return {"id": pid, "skills": list(skills), **({"name": name} if name else {})}


def run(people, slots, rules, resources=None, **kw):
    out = build({"people": people, "slots": slots, "rules": rules, "resources": resources or [],
                 "deterministic": True, "time_limit_s": 10, **kw})
    return out


def who(out, sid):
    return sorted(r["person"] for r in out["schedule"] if r["slot"] == sid)


def conflict_ids(out):
    assert out["status"] == "conflict", out
    return set(out["conflicts"]["rules"])


# -- each rule binds, and can be the reason a schedule is impossible ---------------------------------------
def test_available():
    people = [person("a"), person("b")]
    fri = [slot("fri", 4, "09:00", "10:00")]
    rules = [{"rule": "available", "person": "a", "days": ["MO", "TU", "WE", "TH"]},
             {"rule": "prefer", "person": "a", "slots": ["fri"], "weight": 50}]
    assert who(run(people, fri, rules), "fri") == ["b"]                 # a wants it, but not on a Friday
    assert who(run(people, fri, rules[1:]), "fri") == ["a"]             # without the rule a gets it
    assert conflict_ids(run([person("a")], fri, rules[:1])) == {"r1"}
    hours = [{"rule": "available", "person": "a", "from": "08:00", "to": "09:30"}]   # 09:00-10:00 ends too late
    assert conflict_ids(run([person("a")], fri, hours)) == {"r1"}


def test_requires():
    people = [person("n1", "nurse"), person("n2", "nurse"), person("d", "doctor")]
    s = [slot("s", 0, "09:00", "10:00")]
    out = run(people, s, [{"rule": "requires", "slot": "s", "count": 2, "skill": "nurse"}])
    assert who(out, "s") == ["n1", "n2"]
    out = run(people, s, [{"rule": "requires", "slot": "s", "count": 1, "skill": "nurse"},
                          {"rule": "requires", "slot": "s", "count": 1, "skill": "doctor"}])
    assert "d" in who(out, "s") and len(who(out, "s")) == 2
    assert conflict_ids(run(people, s, [{"rule": "requires", "slot": "s", "count": 3, "skill": "nurse"}])) == {"r1"}


def test_a_conflict_says_why_in_facts_and_which_people_would_fix_it():
    one = [person("h", "hygienist", name="Hana"), person("d", "dentist", name="Dr. Lee")]
    s = [slot("c1", 1, "13:00", "13:45", type="cleaning")]
    out = run(one, s, [{"rule": "requires", "slot_type": "cleaning", "count": 2, "skill": "hygienist"}])
    assert out["conflicts"]["reasons"] == ["only Hana is a hygienist"]
    assert out["staffing"] == [{"add_people": {"skill": "hygienist", "count": 1}, "words": "Add a hygienist"}]
    assert [x["words"] for x in out["suggestions"]] == [
        'Change "Every cleaning needs 2 hygienists" to "Every cleaning needs 1 hygienist"',
        'Drop "Every cleaning needs 2 hygienists"']
    # enough people with the skill, but not at the busiest moment
    two = one + [person("m", "hygienist", name="Mia")]
    s3 = s + [slot("c2", 1, "13:00", "13:45", type="cleaning"), slot("c3", 1, "13:15", "14:00", type="cleaning")]
    out = run(two, s3, [{"rule": "requires", "slot_type": "cleaning", "count": 1, "skill": "hygienist"}])
    assert out["conflicts"]["reasons"] == ["Tue 3 Mar 13:00 has 3 cleanings at once, needing 3 hygienists; there "
                                           "are only 2"], out["conflicts"]
    assert out["staffing"][0]["words"] == "Add a hygienist"
    # another rule keeps the only one away: the fact, and one more person fixes it
    away = [{"rule": "requires", "slot_type": "cleaning", "count": 1, "skill": "hygienist"},
            {"rule": "available", "person": "h", "days": ["MO", "WE"]}]
    out = run(one, s, away)
    assert set(out["conflicts"]["rules"]) == {"r1", "r2"} and out["conflicts"]["reasons"] == ["only Hana is a hygienist"]
    assert out["staffing"] == [{"add_people": {"skill": "hygienist", "count": 1}, "words": "Add a hygienist"}]


def test_max_per_period_counts_days():
    sats = [slot(f"sat{w}", 5 + 7 * w, "09:00", "12:00") for w in range(3)]   # 3 Saturdays in March
    cap = {"rule": "max_per_period", "count": 2, "period": "month", "unit": "days", "days": ["SA"]}
    rules = [cap, {"rule": "prefer", "person": "a", "slot_type": None, "days": ["SA"], "weight": 10}]
    rules[1].pop("slot_type")
    out = run([person("a"), person("b")], sats, rules)
    assert sum(r["person"] == "a" for r in out["schedule"]) == 2           # a would take all 3
    assert conflict_ids(run([person("a")], sats, [cap])) == {"r1"}
    per_week = [slot(f"d{d}", d, "09:00", "10:00") for d in range(5)]
    out = run([person("a"), person("b")], per_week,
              [{"rule": "max_per_period", "person": "a", "count": 1, "period": "week"},
               {"rule": "prefer", "person": "a", "days": ["MO", "TU", "WE", "TH", "FR"], "weight": 10}])
    assert sum(r["person"] == "a" for r in out["schedule"]) == 1


def test_buffer_after():
    res = [{"id": "chair", "type": "chair", "location": "x"}]
    s = [slot("first", 0, "09:00", "09:30", resource="chair"),
         slot("soon", 0, "09:40", "10:00", resource="chair", required=False)]
    rules = [{"rule": "buffer_after", "minutes": 15, "resource_type": "chair"},
             {"rule": "prefer", "person": "a", "slots": ["soon"], "weight": 10}]
    out = run([person("a"), person("b")], s, rules, res)
    assert out["unstaffed"] == ["soon"]                                    # 09:40 is within 15 min of 09:30
    assert run([person("a"), person("b")], s, rules[1:], res)["unstaffed"] == []
    both = [slot("first", 0, "09:00", "09:30", resource="chair"), slot("next", 0, "09:30", "10:00", resource="chair")]
    assert conflict_ids(run([person("a"), person("b")], both, rules[:1], res)) == {"r1"}


def test_always_with_same_location_and_time():
    s = [slot("s1", 0, "09:00", "10:00", location="clinic"), slot("s2", 0, "09:00", "10:00", location="clinic")]
    people = [person("t"), person("p"), person("x")]
    rules = [{"rule": "always_with", "person": "t", "with": ["p"]},
             {"rule": "prefer", "person": "t", "slots": ["s1"], "weight": 10},
             {"rule": "prefer", "person": "x", "slots": ["s2"], "weight": 5}]
    out = run(people, s, rules)
    assert who(out, "s1") == ["t"] and who(out, "s2") == ["p"]           # x would be on s2 without the rule
    assert who(run(people, s, rules[1:]), "s2") == ["x"]
    one = [slot("s1", 1, "09:00", "10:00")]
    impossible = [{"rule": "always_with", "person": "t", "with": ["p"]},
                  {"rule": "available", "person": "p", "days": ["MO"]}]
    assert conflict_ids(run([person("t"), person("p")], one, impossible)) == {"r1", "r2"}


def test_always_with_same_slot():
    s = [slot("s1", 0, "09:00", "10:00", location="clinic"), slot("s2", 0, "09:00", "10:00", location="clinic")]
    rules = [{"rule": "requires", "slot": "s1", "count": 2}, {"rule": "requires", "slot": "s2", "count": 1},
             {"rule": "always_with", "person": "t", "with": ["p"], "scope": "slot"},
             {"rule": "prefer", "person": "t", "slots": ["s1"], "weight": 10}]
    out = run([person("t"), person("p"), person("x")], s, rules)
    assert who(out, "s1") == ["p", "t"]


def test_never_together():
    s = [slot("s1", 0, "09:00", "10:00", location="clinic"), slot("s2", 0, "09:30", "10:30", location="clinic")]
    rules = [{"rule": "never_together", "people": ["a", "b"]},
             {"rule": "prefer", "person": "a", "slots": ["s1"], "weight": 10},
             {"rule": "prefer", "person": "b", "slots": ["s2"], "weight": 10}]
    out = run([person("a"), person("b"), person("c")], s, rules)
    assert "c" in who(out, "s1") + who(out, "s2")
    assert conflict_ids(run([person("a"), person("b")], s, rules[:1])) == {"r1"}
    elsewhere = [slot("s1", 0, "09:00", "10:00", location="north"), slot("s2", 0, "09:00", "10:00", location="south")]
    out = run([person("a"), person("b")], elsewhere, rules[:1])          # other location: allowed by default
    assert out["status"] in ("optimal", "feasible")
    assert conflict_ids(run([person("a"), person("b")], elsewhere,
                            [{"rule": "never_together", "people": ["a", "b"], "scope": "time"}])) == {"r1"}


def test_min_rest():
    s = [slot("late", 0, "14:00", "22:00"), slot("early", 1, "06:00", "14:00")]
    rules = [{"rule": "min_rest", "hours": 11}, {"rule": "prefer", "person": "a", "days": ["MO", "TU"], "weight": 10}]
    out = run([person("a"), person("b")], s, rules)
    assert who(out, "late") != who(out, "early")
    assert who(run([person("a"), person("b")], s, rules[1:]), "early") == ["a"]
    assert conflict_ids(run([person("a")], s, rules[:1])) == {"r1"}
    same_day = [slot("m", 0, "09:00", "10:00"), slot("n", 0, "10:30", "11:00")]   # "days": same day is fine
    out = run([person("a")], same_day, [{"rule": "min_rest", "hours": 11, "between": "days"}])
    assert out["status"] in ("optimal", "feasible")


def test_prefer_same_person_per_group_and_avoid():
    people = [person("h1", "hygienist"), person("h2", "hygienist")]
    s = [slot("v1", 0, "09:00", "10:00", group="pat-1"), slot("v2", 7, "09:00", "10:00", group="pat-1"),
         slot("w1", 0, "09:00", "10:00", group="pat-2"), slot("w2", 7, "09:00", "10:00", group="pat-2")]
    rules = [{"rule": "prefer", "all_groups": True, "same_person": True, "skill": "hygienist", "weight": 10}]
    out = run(people, s, rules)
    assert who(out, "v1") == who(out, "v2") and who(out, "w1") == who(out, "w2")
    assert out["soft_score"] == {"score": 20, "max": 20, "percent": 100.0}
    out = run(people, s, [{"rule": "prefer", "person": "h1", "days": ["MO"], "mode": "avoid", "weight": 5}])
    # each Monday (days 0 and 7) has two slots at once and two people: h1 takes one per Monday, 2 of 4 kept
    assert sum(r["person"] == "h1" and r["start"].startswith("2026-03-02") for r in out["schedule"]) == 1
    soft = [r for r in out["rules_met"] if r.get("soft")][0]
    assert (soft["kept"], soft["of"]) == (2, 4) and out["soft_score"] == {"score": 10, "max": 20, "percent": 50.0}


# -- structure, validation, words ---------------------------------------------------------------------------
def test_nobody_is_in_two_places_and_a_resource_holds_one_slot():
    res = [{"id": "room", "location": "x"}]
    s = [slot("a", 0, "09:00", "10:00", resource="room"), slot("b", 0, "09:30", "10:30", resource="room")]
    out = run([person("p"), person("q")], s, [], res)
    assert out["status"] == "conflict" and out["conflicts"]["rules"] == []
    s = [slot("a", 0, "09:00", "10:00"), slot("b", 0, "09:30", "10:30")]
    assert conflict_ids(run([person("p")], s, [])) == set()


def test_invalid_requests_say_what_to_fix():
    base = {"people": [person("a", "nurse")], "slots": [slot("s", 0, "09:00", "10:00")]}
    cases = [
        ({"rules": [{"rule": "available", "person": "zed"}]}, "unknown person 'zed'; persons are: a"),
        ({"rules": [{"rule": "requires", "count": 1, "skill": "nurs"}]}, "unknown skill 'nurs'; skills are: nurse"),
        ({"rules": [{"rule": "teleport"}]}, "rule must be one of: available, requires"),
        ({"rules": [{"rule": "buffer_after", "minutes": "15"}]}, "minutes: '15' is not of type 'integer'"),
        ({"rules": [{"rule": "prefer", "weight": 3}]}, "give either person"),
        ({"slots": [slot("s", 0, "10:00", "09:00")]}, "ends before it starts"),
        ({"slots": [{"id": "s", "start": "monday 9am", "end": "x"}]}, "isn't an ISO date-time"),
    ]
    for extra, msg in cases:
        with pytest.raises(OperationError, match=msg.replace("(", r"\(").replace(")", r"\)").replace("'", "'")):
            parse({**base, **extra})


def test_every_rule_schema_is_valid_and_its_example_parses():
    from jsonschema import Draft202012Validator
    cat = R.catalog()
    assert [r["rule"] for r in cat["rules"]] == ["available", "requires", "max_per_period", "buffer_after",
                                                  "always_with", "never_together", "min_rest", "prefer"]
    for r in cat["rules"]:
        Draft202012Validator.check_schema(r["schema"])
        assert not list(Draft202012Validator(r["schema"]).iter_errors(r["example"])), r["rule"]
    people = [person(x, "dentist", "hygienist") for x in ("lee", "trainee", "patel", "kim", "ann", "bob")]
    s = [slot("s", 5, "09:00", "10:00", type="appointment", resource="c", group="g")]
    parse({"people": people, "slots": s, "resources": [{"id": "c", "type": "chair"}],
           "rules": [r["example"] for r in cat["rules"]]})


def test_rules_in_plain_words():
    p = parse({"people": [person("lee", name="Dr. Lee"), person("t", name="Trainee"), person("patel", name="Dr. Patel"),
                          person("kim", name="Dr. Kim")], "slots": [slot("s", 0, "09:00", "10:00", type="appointment")]})
    say = lambda r: R.words(r, p.name)  # noqa: E731
    assert say({"rule": "available", "person": "lee", "days": ["MO", "TU", "WE", "TH"]}) == "Dr. Lee works only Mon-Thu"
    assert say({"rule": "always_with", "person": "t", "with": ["patel", "kim"]}) == \
        "Trainee always works with Dr. Patel or Dr. Kim (at the same location and time)"
    assert say({"rule": "max_per_period", "count": 2, "period": "month", "unit": "days", "days": ["SA"]}) == \
        "At most 2 Sats per month for each person"
    assert say({"rule": "buffer_after", "minutes": 15, "slot_type": "appointment"}) == \
        "15 minutes free after every appointment"


# -- the checker is independent: it catches what the model must never return ------------------------------
def test_the_checker_finds_violations():
    p = parse({"people": [person("a"), person("b"), person("t")],
               "resources": [{"id": "c", "type": "chair", "location": "x"}],
               "slots": [slot("s1", 4, "09:00", "09:30", resource="c"), slot("s2", 4, "09:35", "10:00", resource="c")],
               "rules": [{"rule": "available", "person": "a", "days": ["MO"]},
                         {"rule": "buffer_after", "minutes": 15, "resource": "c"},
                         {"rule": "always_with", "person": "t", "with": ["b"]}]})
    report = checker.check(p, {"s1": ["a"], "s2": ["t"]})
    broken = {v["rule"] for v in report["violations"]}
    assert broken == {"r1", "r2", "r3"}, report["violations"]
    assert [r["met"] for r in report["rules_met"]] == [False, False, False]


# -- the acceptance case, one week (the full month runs on staging: scripts/schedule_acceptance.py) ----------
def test_the_dental_group_week_builds_and_keeps_every_rule():
    req = samples.dental_group(days=6)
    out = build({**req, "time_limit_s": 20})
    assert out["status"] in ("optimal", "feasible"), out
    assert all(r["met"] for r in out["rules_met"] if not r.get("soft")), out["rules_met"]
    rows = out["schedule"]
    assert not [r for r in rows if r["person"] == "lee" and r["start"].startswith(at(4, "00:00")[:10])]   # no Friday
    assert out["soft_score"]["percent"] > 0
    for d in range(5):   # Tia's training mornings: Dr. Patel or Dr. Kim is downtown at the same time
        assert any(r["person"] in ("patel", "kim") and r.get("location") == "downtown" and r["start"][:10] == at(d, "09:00")[:10]
                   and r["start"][11:] < "12:00" for r in rows), d


# -- milestone 2: the smallest conflicting set, in plain words, with tested suggestions ------------------------
def apply(req, change):
    rules = req["rules"]
    if "replace_rule" in change:
        rules = [change["replace_rule"] if r.get("id") == change["replace_rule"]["id"] else r for r in rules]
    if "remove_rule" in change:
        rules = [r for r in rules if r.get("id") != change["remove_rule"]]
    return {**req, "rules": rules}


def test_a_planted_clash_among_many_rules_is_found_exactly_and_each_suggestion_fixes_it():
    people = [person(x, "nurse") for x in ("a", "b", "c", "d")]
    days = [slot(f"d{d}", d, "09:00", "17:00", type="shift") for d in range(5)]
    rules = [{"id": "two-nurses", "rule": "requires", "slot_type": "shift", "count": 2, "skill": "nurse"},
             {"id": "a-mon-tue", "rule": "available", "person": "a", "days": ["MO", "TU"]},
             {"id": "b-not-fri", "rule": "available", "person": "b", "days": ["MO", "TU", "WE", "TH"]},
             {"id": "c-two-a-week", "rule": "max_per_period", "person": "c", "count": 2, "period": "week"},
             {"id": "d-two-a-week", "rule": "max_per_period", "person": "d", "count": 2, "period": "week"},
             {"id": "rest", "rule": "min_rest", "hours": 11},
             {"id": "pair", "rule": "never_together", "people": ["a", "b"], "scope": "slot"},
             {"id": "prefer-c", "rule": "prefer", "person": "c", "days": ["MO"], "weight": 3}]
    req = {"people": people, "slots": days, "rules": rules, "deterministic": True}
    # 10 nurse-days are needed. a and b may never share a shift, so together they give at most 5, and c and d
    # at most 2 each: 9. That is the whole reason; a's and b's days don't matter (the smallest set)
    out = build(req)
    assert out["status"] == "conflict", out
    ids = set(out["conflicts"]["rules"])
    assert ids == {"two-nurses", "c-two-a-week", "d-two-a-week", "pair"}, ids
    assert out["conflicts"]["minimal"] is True
    assert 2 <= len(out["suggestions"]) <= 3, out["suggestions"]
    for sug in out["suggestions"]:   # every suggestion, applied, gives a schedule
        fixed = build(apply(req, sug["change"]))
        assert fixed["status"] in ("optimal", "feasible"), (sug, fixed)
        assert sug["words"].startswith(("Change \"", "Drop \"")), sug


def test_a_small_clash_names_only_its_two_rules():
    s = [slot("sat", 5, "09:00", "12:00")]
    rules = [{"id": f"filler-{i}", "rule": "min_rest", "person": "b", "hours": 1 + i} for i in range(6)] + \
            [{"id": "a-weekdays", "rule": "available", "person": "a", "days": ["MO", "TU", "WE", "TH", "FR"]},
             {"id": "b-never-sat", "rule": "available", "person": "b", "days": ["MO", "SU"]},
             {"id": "c-cap", "rule": "max_per_period", "person": "c", "count": 0, "period": "week"},
             {"id": "noise", "rule": "buffer_after", "minutes": 10}]
    out = build({"people": [person("a"), person("b"), person("c")], "slots": s, "rules": rules, "deterministic": True})
    assert set(out["conflicts"]["rules"]) == {"a-weekdays", "b-never-sat", "c-cap"}, out["conflicts"]
    assert out["conflicts"]["words"] == ["a works only Mon-Fri", "b works only Mon, Sun", "At most 0 slots per week for c"]
    words = [x["words"] for x in out["suggestions"]]
    assert words == ['Change "a works only Mon-Fri" to "a works only Mon-Sat"',
                     'Change "b works only Mon, Sun" to "b works only Mon, Sat, Sun"',
                     'Change "At most 0 slots per week for c" to "At most 1 slot per week for c"'], words


def test_impossible_without_any_rule_names_the_data():
    res = [{"id": "chair-1", "location": "x"}]
    clash = [slot("a", 0, "09:00", "10:00", resource="chair-1"), slot("b", 0, "09:30", "10:30", resource="chair-1")]
    out = build({"people": [person("p"), person("q")], "slots": clash, "resources": res, "rules": []})
    assert out["conflicts"]["rules"] == [] and out["suggestions"] == []
    assert out["conflicts"]["words"] == ["chair-1 has two required slots at once: a (Mon 2 Mar 09:00) and b (Mon 2 Mar 09:30)"]
    crowd = [slot(f"s{i}", 0, "09:00", "10:00") for i in range(3)]
    out = build({"people": [person("p"), person("q")], "slots": crowd, "rules": []})
    assert out["conflicts"]["words"] == ["Mon 2 Mar 09:00 needs 3 people at once, and only 2 exist"]


def test_the_dental_month_with_full_saturdays_explains_itself():
    """All 5 chairs on Saturdays: 12 hygienist-Saturdays are needed, 3 hygienists at 2 each give 6."""
    req = samples.month(saturday_chairs=5)
    out = build(req)
    assert out["status"] == "conflict"
    assert set(out["conflicts"]["rules"]) == {"cleaning-hygienist", "two-saturdays"} and out["conflicts"]["minimal"]
    assert out["conflicts"]["words"] == ["Every cleaning needs 1 hygienist", "At most 2 Sats per month for each person"]
    first = out["suggestions"][0]
    assert first["words"] == ('Change "At most 2 Sats per month for each person" to '
                              '"At most 4 Sats per month for each person"'), out["suggestions"]
    assert build(apply(req, first["change"]))["status"] in ("optimal", "feasible")


def test_a_set_not_proven_smallest_in_time_says_so():
    from app.scheduling import explain
    p = parse(samples.month(saturday_chairs=5))
    ids, proven = explain.smallest_conflict(p, budget=0.0)
    assert ids and proven is False


# -- milestone 3: repair with as few changed assignments as possible -------------------------------------------
from app.scheduling.repair import repair  # noqa: E402


def test_someone_away_moves_only_their_slots():
    req = samples.dental_group(days=6)
    first = build({**req, "deterministic": True})
    tuesday = "2026-03-03"
    had = [r for r in first["schedule"] if r["person"] == "patel" and r["start"].startswith(tuesday)]
    assert had
    out = repair({**req, "current_schedule": first["schedule"], "deterministic": True,
                  "change": {"person_unavailable": {"person": "patel", "from": f"{tuesday}T00:00", "to": "2026-03-04T00:00"}}})
    assert out["status"] == "optimal" and out["fewest_changes_proven"], out
    assert not [r for r in out["schedule"] if r["person"] == "patel" and r["start"].startswith(tuesday)]
    assert all(c["start"].startswith(tuesday) for c in out["changes"]), out["changes"]
    assert out["changed_assignments"] == 2 * len(had)            # each of Patel's slots: one out, one in
    assert {c["slot"] for c in out["changes"]} == {r["slot"] for r in had}
    assert all(" instead of Dr. Patel" in c["words"] for c in out["changes"]), out["changes"]
    assert out["applied"] == ["Dr. Patel is away from 2026-03-03 00:00 to 2026-03-04 00:00"]
    assert all(r["met"] for r in out["rules_met"] if not r.get("soft"))


def test_the_fewest_changes_match_brute_force():
    """Every possible schedule of a small case, counted: repair's number of changes is the minimum."""
    import itertools
    people = [person("a", "x"), person("b", "x"), person("c", "y"), person("d", "x", "y")]
    slots = [slot("s1", 0, "09:00", "10:00"), slot("s2", 0, "09:30", "10:30"), slot("s3", 0, "11:00", "12:00"),
             slot("s4", 1, "09:00", "10:00")]
    rules = [{"id": "s1x", "rule": "requires", "slot": "s1", "count": 1, "skill": "x"},
             {"id": "s3y", "rule": "requires", "slot": "s3", "count": 1, "skill": "y"},
             {"id": "apart", "rule": "never_together", "people": ["a", "d"], "scope": "time"},
             {"id": "rest", "rule": "min_rest", "person": "c", "hours": 20}]
    current = [{"slot": "s1", "person": "a"}, {"slot": "s2", "person": "c"}, {"slot": "s3", "person": "d"},
               {"slot": "s4", "person": "c"}]
    change = {"person_unavailable": {"person": "d", "from": "2026-03-02T10:45", "to": "2026-03-02T12:00"}}
    req = {"people": people, "slots": slots, "rules": rules}
    out = repair({**req, "current_schedule": current, "change": change, "deterministic": True})
    from app.scheduling.repair import apply_changes
    p = parse(apply_changes({**req, "change": change})[0], internal=True)
    before = {(r["person"], r["slot"]) for r in current}
    best = None
    for pick in itertools.product([q["id"] for q in people], repeat=len(slots)):   # one person per slot
        assign = {s["id"]: [q] for s, q in zip(slots, pick)}
        if checker.check(p, assign)["violations"]:
            continue
        after = {(q, sid) for sid, qs in assign.items() for q in qs}
        n = len(before ^ after)
        best = n if best is None else min(best, n)
    assert out["changed_assignments"] == best, (out["changes"], best)


def test_removing_the_only_slot_leaves_an_empty_schedule():
    req = samples.dental_group(days=1)
    one = {**req, "slots": req["slots"][:1], "slot_templates": [], "rules": []}
    first = build({**one, "deterministic": True})
    out = repair({**one, "current_schedule": first["schedule"], "change": {"remove_slot": one["slots"][0]["id"]}})
    assert out["status"] == "optimal" and out["schedule"] == [] and out["applied"] == [f"Removed slot {one['slots'][0]['id']}"]


def test_removing_a_slot_changes_nothing_else_and_adding_one_staffs_only_it():
    req = samples.dental_group(days=2)
    first = build({**req, "deterministic": True})
    gone = first["schedule"][0]["slot"]
    out = repair({**req, "current_schedule": first["schedule"], "change": {"remove_slot": gone}})
    assert out["changed_assignments"] == 0 and gone not in {r["slot"] for r in out["schedule"]}
    assert out["applied"] == [f"Removed slot {gone}"]
    extra = {"id": "extra-exam", "start": "2026-03-02T16:00", "end": "2026-03-02T16:45", "resource": "downtown-1",
             "type": "exam"}
    out = repair({**req, "current_schedule": first["schedule"], "change": {"add_slot": extra}})
    assert [c["slot"] for c in out["changes"]] == ["extra-exam"] and out["changed_assignments"] == 1, out["changes"]
    assert out["changes"][0]["words"].startswith("Mon 2 Mar 16:00 exam (downtown-1): now Dr.")


def test_a_change_that_breaks_the_rules_is_explained_like_build():
    s = [slot("s", 0, "09:00", "10:00")]
    req = {"people": [person("a"), person("b")], "slots": s, "rules": [{"id": "b-off", "rule": "available", "person": "b", "days": ["TU"]}]}
    current = [{"slot": "s", "person": "a"}]
    out = repair({**req, "current_schedule": current,
                  "change": {"person_unavailable": {"person": "a", "from": "2026-03-02T08:00", "to": "2026-03-02T18:00"}}})
    assert out["status"] == "conflict" and set(out["conflicts"]["rules"]) == {"b-off", "change-1"}, out
    assert "a is away from 2026-03-02 08:00 to 2026-03-02 18:00" in out["conflicts"]["words"]
    fix = [x for x in out["suggestions"] if x["rule"] == "b-off"][0]
    assert fix["words"] == 'Change "b works only Tue" to "b works only Mon, Tue"'
    # a suggestion's change goes straight back into repair
    both = [{"person_unavailable": {"person": "a", "from": "2026-03-02T08:00", "to": "2026-03-02T18:00"}}, fix["change"]]
    out = repair({**req, "current_schedule": current, "change": both})
    assert out["status"] == "optimal" and [r["person"] for r in out["schedule"]] == ["b"], out


def test_a_persons_new_skills_move_only_the_work_that_no_longer_fits():
    people = [{"id": "hana", "name": "Hana", "skills": ["hygienist"]}, {"id": "mia", "name": "Mia", "skills": ["hygienist"]},
              {"id": "lee", "name": "Dr. Lee", "skills": ["dentist"]}]
    slots = [{"id": "c1", "start": "2026-03-02T09:00", "end": "2026-03-02T09:45", "type": "cleaning", "resource": "chair-1"},
             {"id": "c2", "start": "2026-03-02T10:00", "end": "2026-03-02T10:45", "type": "cleaning", "resource": "chair-1"},
             {"id": "e1", "start": "2026-03-02T09:00", "end": "2026-03-02T09:45", "type": "exam", "resource": "chair-2"}]
    rules = [{"id": "hyg", "rule": "requires", "slot_type": "cleaning", "skill": "hygienist", "count": 1},
             {"id": "den", "rule": "requires", "slot_type": "exam", "skill": "dentist", "count": 1}]
    current = [{"slot": "c1", "person": "hana"}, {"slot": "c2", "person": "mia"}, {"slot": "e1", "person": "lee"}]
    req = {"people": people, "resources": [{"id": "chair-1"}, {"id": "chair-2"}], "slots": slots, "rules": rules,
           "current_schedule": current, "deterministic": True}
    out = repair({**req, "change": {"person_changed": {"person": "hana", "skills": ["dentist"]}}})
    assert out["status"] == "optimal" and out["fewest_changes_proven"], out
    assert out["applied"] == ["Hana's skills are now dentist"]
    assert [c["words"] for c in out["changes"]] == ["Mon 2 Mar 09:00 cleaning (chair-1): Mia instead of Hana"]
    assert out["changed_assignments"] == 2                       # Hana off c1, Mia on: nothing else moves
    # a new skill on top of the old ones moves nothing; a name change neither
    out = repair({**req, "change": {"person_changed": {"person": "hana", "skills": ["hygienist", "dentist"], "name": "Hanna"}}})
    assert out["changes"] == [] and out["applied"] == ["Hana's skills are now hygienist, dentist", "Hana is now called Hanna"]
    # when nobody else can take the work: explained like any change that breaks the rules
    busy = current + [{"slot": "c3", "person": "hana"}]
    out = repair({**req, "slots": slots + [{**slots[1], "id": "c3", "resource": "chair-2"}], "current_schedule": busy,
                  "change": {"person_changed": {"person": "hana", "skills": ["dentist"]}}})
    assert out["status"] == "conflict" and "Every cleaning needs 1 hygienist" in out["conflicts"]["words"], out


def test_bad_changes_say_what_to_fix():
    from app.scheduling.repair import precheck
    req = {"people": [person("a")], "slots": [slot("s", 0, "09:00", "10:00"), slot("t", 1, "09:00", "10:00")], "rules": [],
           "current_schedule": [{"slot": "s", "person": "a"}]}
    cases = [({"change": {"teleport": 1}}, "unknown change 'teleport'"),
             ({"change": {"remove_rule": "r9"}}, "no rule with id 'r9'"),
             ({"change": {"remove_slot": "zz"}}, "unknown slot 'zz'"),
             ({"change": {"person_unavailable": {"person": "zed", "from": "2026-03-02T08:00", "to": "2026-03-02T09:00"}}},
              "unknown person 'zed'"),
             ({"change": {"person_unavailable": {"person": "a", "from": "2026-03-02T10:00", "to": "2026-03-02T09:00"}}},
              "'to' must be after 'from'"),
             ({"change": {"remove_slot": "s"}, "current_schedule": [{"slot": "q", "person": "a"}]}, "unknown slot 'q'"),
             ({"change": {"add_rule": {"rule": "teleport"}}}, "rule must be one of"),
             ({"change": {"person_changed": {"person": "zed", "skills": ["x"]}}}, "unknown person 'zed'"),
             ({"change": {"person_changed": {"person": "a"}}}, "must be {person, skills\?, name\?}"),
             ({"change": {"person_changed": {"person": "a", "skills": "x"}}}, "skills must be a list"),
             ({}, "input 'change' must be one change object")]
    for extra, msg in cases:
        with pytest.raises(OperationError, match=msg):
            body = {**req, **extra}
            if "change" not in extra:
                body.pop("change", None)
            precheck(body)


# -- milestone 4: free slots, recurring slot templates, holidays, .ics ---------------------------------------
from app.scheduling.free_slots import free_slots  # noqa: E402


def _brute_free(req):
    """Every grid start, checked one by one (the definition in free_slots.py)."""
    w0, w1 = datetime.fromisoformat(req["window"]["start"]), datetime.fromisoformat(req["window"]["end"])
    origin = datetime(w0.year, w0.month, w0.day)
    length, step, buf = req["slot_length"], req.get("step", req["slot_length"]), req.get("buffer_after", 0)
    hours = req.get("open_hours") or [{"from": "00:00", "to": "24:00"}]
    out = []
    t = origin
    while t < w1:
        end = t + timedelta(minutes=length)
        if t >= w0 and end <= w1:
            day0 = datetime(t.year, t.month, t.day)
            in_hours = any(R.DAYS[t.weekday()] in (h.get("days") or R.DAYS)
                           and day0 + timedelta(minutes=int(h["from"][:2]) * 60 + int(h["from"][3:])) <= t
                           and end <= day0 + timedelta(minutes=int(h["to"][:2]) * 60 + int(h["to"][3:]))
                           for h in hours)
            if in_hours and t.date().isoformat() not in req.get("closed_dates", []):
                for res in req["resources"]:
                    clash = any(datetime.fromisoformat(b["start"]) < end + timedelta(minutes=buf)
                                and t < datetime.fromisoformat(b["end"]) + timedelta(minutes=buf)
                                for b in req["bookings"] if b["resource"] == res)
                    if not clash:
                        out.append({"resource": res, "start": t.isoformat(timespec="minutes"),
                                    "end": end.isoformat(timespec="minutes")})
        t += timedelta(minutes=step)
    return sorted(out, key=lambda x: (x["start"], req["resources"].index(x["resource"])))


def test_free_slots_match_brute_force_on_random_cases():
    import random
    rnd = random.Random(7)
    for case in range(40):
        resources = [f"r{i}" for i in range(rnd.randint(1, 3))]
        bookings = []
        for _ in range(rnd.randint(0, 12)):
            d, h, m = rnd.randint(0, 2), rnd.randint(7, 18), rnd.choice([0, 10, 15, 30, 45])
            start = datetime(2026, 3, 2 + d, h, m)
            end = start + timedelta(minutes=rnd.choice([15, 30, 45, 60, 90]))
            bookings.append({"resource": rnd.choice(resources), "start": start.isoformat(timespec="minutes"),
                             "end": end.isoformat(timespec="minutes")})
        req = {"resources": resources, "bookings": bookings, "slot_length": rnd.choice([15, 30, 45, 60]),
               "step": rnd.choice([5, 15, 30]), "buffer_after": rnd.choice([0, 10, 15]),
               "window": {"start": "2026-03-02T08:00", "end": "2026-03-05T12:00"},
               "open_hours": [{"days": ["MO", "TU", "WE", "TH"], "from": "09:00", "to": "17:00"},
                              {"days": ["TH"], "from": "18:00", "to": "20:00"}],
               "closed_dates": rnd.choice([[], ["2026-03-03"]]), "limit": 10000}
        assert free_slots(req)["free"] == _brute_free(req), case


def test_free_slots_keep_the_buffer_on_both_sides_and_respect_hours_and_holidays():
    req = {"resources": ["chair"], "slot_length": 30, "step": 15, "buffer_after": 15,
           "bookings": [{"resource": "chair", "start": "2026-03-02T10:00", "end": "2026-03-02T10:30"}],
           "window": {"start": "2026-03-02T09:00", "end": "2026-03-02T12:00"},
           "open_hours": [{"from": "09:00", "to": "12:00"}]}
    starts = [x["start"][11:] for x in free_slots(req)["free"]]
    # 09:15 ends 09:45, plus its 15-minute buffer = 10:00: fine; 09:30 is not; after the booking: 10:45 on
    assert starts == ["09:00", "09:15", "10:45", "11:00", "11:15", "11:30"], starts
    xmas = {"resources": ["chair"], "slot_length": 60, "window": {"start": "2026-12-24T00:00", "end": "2026-12-27T00:00"},
            "open_hours": [{"from": "09:00", "to": "11:00"}], "closed_on_holidays": "US"}
    out = free_slots(xmas)
    assert {x["start"][:10] for x in out["free"]} == {"2026-12-24", "2026-12-26"}
    assert out["closed"] == [{"date": "2026-12-25", "why": "Christmas Day"}]
    out = free_slots({**xmas, "closed_on_holidays": None, "limit": 3})
    assert out["count"] == 3 and out["truncated"] is True


def test_free_slots_are_fast_for_live_booking():
    """10,000 bookings on 20 chairs over a month: the first 1,000 open slots in about 25 ms on a developer
    laptop at full clock. A laptop's power saving can double that mid-run, so this guards the algorithm
    (a quadratic search takes seconds) with a 150 ms ceiling; the 50 ms target itself is checked on the
    server by scripts/schedule_acceptance.py (the search time the server measures)."""
    import random
    import time as _t
    rnd = random.Random(1)
    bookings = []
    for i in range(10_000):
        start = datetime(2026, 3, 1) + timedelta(days=rnd.randint(0, 30), minutes=rnd.randint(8 * 4, 17 * 4) * 15)
        bookings.append({"resource": f"chair-{i % 20}", "start": start.isoformat(timespec="minutes"),
                         "end": (start + timedelta(minutes=30)).isoformat(timespec="minutes")})
    req = {"resources": [f"chair-{i}" for i in range(20)], "bookings": bookings, "slot_length": 30, "step": 15,
           "buffer_after": 10, "window": {"start": "2026-03-01T00:00", "end": "2026-04-01T00:00"},
           "open_hours": [{"days": ["MO", "TU", "WE", "TH", "FR"], "from": "08:00", "to": "18:00"}]}
    free_slots(req)   # warm-up (imports)
    times = []
    for _ in range(5):   # the best of 5: a busy test machine shouldn't decide it
        t0 = _t.perf_counter()
        out = free_slots(req)
        times.append((_t.perf_counter() - t0) * 1000)
    assert out["count"] == 1000 and min(times) < 150, times


def test_bad_free_slot_requests_say_what_to_fix():
    from app.scheduling.free_slots import precheck
    base = {"resources": ["a"], "slot_length": 30, "window": {"start": "2026-03-02T09:00", "end": "2026-03-02T17:00"}}
    cases = [({"bookings": [{"resource": "b", "start": "2026-03-02T09:00", "end": "2026-03-02T10:00"}]},
              "unknown resource 'b'; resources are: a"),
             ({"window": {"start": "2026-03-02T09:00", "end": "2026-03-02T08:00"}}, "window.end must be after"),
             ({"slot_length": 0}, "slot_length' must be a whole number"),
             ({"closed_on_holidays": "XX"}, "no public holidays are known for country 'XX'"),
             ({"open_hours": [{"days": ["MON"], "from": "09:00", "to": "17:00"}]}, "must use MO TU")]
    for extra, msg in cases:
        with pytest.raises(OperationError, match=msg):
            precheck({**base, **extra})


def test_slot_templates_repeat_and_skip_closed_days():
    templates = [{"id": "exam", "repeat": "FREQ=WEEKLY;BYDAY=MO,WE,FR", "from": "2026-11-23", "until": "2026-12-04",
                  "start": "09:00", "end": "09:45", "type": "exam"},
                 {"id": "night", "repeat": "FREQ=DAILY", "from": "2026-11-30", "count": 2, "start": "22:00",
                  "end": "06:00"}]
    p = parse({"people": [person("a"), person("b")], "slot_templates": templates, "closed_on_holidays": "US",
               "closed_dates": ["2026-12-02"]})
    ids = [s.id for s in p.slots]
    # Thanksgiving (Thu 26 Nov) is not a template day; Wed 2 Dec is closed; Fri 27 Nov is not a US holiday
    assert ids == ["exam-2026-11-23T0900", "exam-2026-11-25T0900", "exam-2026-11-27T0900", "exam-2026-11-30T0900",
                   "exam-2026-12-04T0900", "night-2026-11-30T2200", "night-2026-12-01T2200"], ids
    assert p.slot["night-2026-11-30T2200"].end.isoformat() == "2026-12-01T06:00:00"   # ends the next morning
    out = build({"people": [person("a"), person("b")], "rules": [], "deterministic": True,
                 "slot_templates": [{"id": "x", "repeat": "FREQ=DAILY", "from": "2026-12-24", "until": "2026-12-26",
                                     "start": "09:00", "end": "10:00"}], "closed_on_holidays": {"country": "US"}})
    assert [r["slot"] for r in out["schedule"]] == ["x-2026-12-24T0900", "x-2026-12-26T0900"]
    for bad, msg in [({"repeat": "WEEKLY"}, "must be an RRULE"), ({"until": None}, "give until"),
                     ({"start": "9am"}, "must be a time like 09:00"), ({"colour": "red"}, "unknown field")]:
        t = {k: v for k, v in {**templates[0], **bad}.items() if v is not None}
        with pytest.raises(OperationError, match=msg):
            parse({"people": [person("a")], "slot_templates": [t]})


def test_ics_export_has_each_persons_slots():
    from icalendar import Calendar
    req = samples.dental_group(days=1)
    out = build({**req, "ics": True, "deterministic": True})
    cal = out["ics"]
    assert set(cal) == {r["person"] for r in out["schedule"]}
    for pid, text in cal.items():
        events = list(Calendar.from_ical(text).walk("VEVENT"))
        mine = [r for r in out["schedule"] if r["person"] == pid]
        assert len(events) == len(mine)
        assert sorted(e.decoded("dtstart").isoformat(timespec="minutes") for e in events) == sorted(r["start"] for r in mine)
        assert all(str(e.get("summary")).split(" (")[0] in ("Exam", "Cleaning", "Training") for e in events)
    assert "ics" not in build({**req, "deterministic": True})



# -- time of day in preferences, group labels (milestone 6 step 3) ------------------------------------
def _day(rules, **extra):
    """Two people, a morning and an afternoon slot, each needing one person."""
    return {"people": [{"id": "ivy", "name": "Ivy"}, {"id": "jon", "name": "Jon"}],
            "slots": [{"id": "am", "start": "2026-03-02T09:00", "end": "2026-03-02T10:00"},
                      {"id": "pm", "start": "2026-03-02T14:00", "end": "2026-03-02T15:00"}],
            "rules": [{"rule": "requires", "count": 1}, {"rule": "max_per_period", "count": 1, "period": "day"},
                      *rules], **extra}


def _who(out):
    return {r["slot"]: r["person"] for r in out["schedule"]}


@pytest.mark.parametrize("pref, want", [
    ({"rule": "prefer", "person": "ivy", "to": "12:00", "mode": "only"}, {"am": "ivy", "pm": "jon"}),
    ({"rule": "prefer", "person": "ivy", "from": "12:00"}, {"am": "jon", "pm": "ivy"}),
    ({"rule": "prefer", "person": "ivy", "to": "12:00", "mode": "avoid"}, {"am": "jon", "pm": "ivy"}),
])
def test_a_preference_can_name_a_time_of_day(pref, want):
    out = build(_day([pref]))
    assert out["status"] == "optimal" and _who(out) == want
    assert out["soft_score"]["percent"] == 100.0


def test_a_hard_time_of_day_limit_holds_and_reads_well():
    out = build(_day([{"rule": "available", "person": "ivy", "to": "12:00"}]))
    assert _who(out) == {"am": "ivy", "pm": "jon"}
    assert R.words({"rule": "available", "person": "ivy", "to": "12:00"}) == "ivy works only before 12:00"
    assert R.words({"rule": "available", "person": "ivy", "from": "17:00"}) == "ivy works only from 17:00"
    assert R.words({"rule": "available", "person": "ivy", "from": "09:00", "to": "17:00"}) == \
        "ivy works only 09:00-17:00"
    assert R.words({"rule": "prefer", "person": "ivy", "to": "12:00", "mode": "only"}) == \
        "Prefer that ivy works only slots before 12:00 (weight 10)"


def test_time_of_day_is_only_for_a_persons_preference():
    with pytest.raises(OperationError, match="from/to are for a person's preference"):
        parse(_day([{"rule": "prefer", "all_groups": True, "same_person": True, "to": "12:00"}]))
    with pytest.raises(OperationError, match="'from' must be before 'to'"):
        parse(_day([{"rule": "prefer", "person": "ivy", "from": "14:00", "to": "12:00"}]))


def test_a_group_label_names_the_groups_in_the_words():
    d = samples.dental_group()
    out = build({**d, "group_label": "patient", "time_limit_s": 5})
    words = [r["words"] for r in out["rules_met"] if r["rule"] == "prefer"]
    assert words and words[0].startswith("Prefer that each patient keeps the same hygienist")
    with pytest.raises(OperationError, match="group_label"):
        parse({**d, "group_label": 3})
