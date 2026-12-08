"""The acceptance case as a request: a dental group (used by tests/test_scheduling.py and
scripts/schedule_acceptance.py, so both check the same data).

- 2 clinics: Downtown (3 chairs) and Northside (2 chairs)
- 4 dentists, 3 hygienists, 1 trainee
- a 15-minute buffer after each appointment
- Dr. Lee works Mon-Thu only
- the trainee is always with Dr. Patel or Dr. Kim (same clinic, same time)
- at most 2 Saturdays per month per person
- prefer that patients keep the same hygienist

Weekdays: every chair has 4 appointments (09:00, 10:00, 13:00, 14:00, 45 min each), alternating exams
(a dentist) and cleanings (a hygienist), so each hour needs 3 dentists and 2 hygienists or 2 and 3.
Saturdays: Downtown chairs 1-2 only, mornings only. The trainee shadows Downtown on weekday mornings.
Cleanings belong to patients (slot groups), each seen several times in the period.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List

TIMES = [("09:00", "09:45"), ("10:00", "10:45"), ("13:00", "13:45"), ("14:00", "14:45")]


def dental_group(first: date = date(2026, 3, 2), days: int = 6, patients: int = 23,
                 saturday_chairs: int = 2) -> Dict[str, Any]:
    people = [
        {"id": "lee", "name": "Dr. Lee", "skills": ["dentist"]},
        {"id": "patel", "name": "Dr. Patel", "skills": ["dentist"]},
        {"id": "kim", "name": "Dr. Kim", "skills": ["dentist"]},
        {"id": "ortiz", "name": "Dr. Ortiz", "skills": ["dentist"]},
        {"id": "hana", "name": "Hana", "skills": ["hygienist"]},
        {"id": "ivy", "name": "Ivy", "skills": ["hygienist"]},
        {"id": "jon", "name": "Jon", "skills": ["hygienist"]},
        {"id": "tia", "name": "Tia (trainee)", "skills": ["trainee"]},
    ]
    resources = [{"id": f"downtown-{i}", "type": "chair", "location": "downtown"} for i in (1, 2, 3)] + \
                [{"id": f"northside-{i}", "type": "chair", "location": "northside"} for i in (1, 2)]
    slots: List[Dict[str, Any]] = []
    n = 0
    for d in range(days):
        day = first + timedelta(days=d)
        wd = day.weekday()
        if wd == 6:
            continue   # closed on Sundays
        chairs = resources[:saturday_chairs] if wd == 5 else resources
        times = TIMES[:2] if wd == 5 else TIMES
        for c, chair in enumerate(chairs):
            for k, (start, end) in enumerate(times):
                kind = "exam" if (c + k) % 2 == 0 else "cleaning"
                n += 1
                s = {"id": f"{chair['id']}-{day.isoformat()}-{start.replace(':', '')}",
                     "start": f"{day.isoformat()}T{start}", "end": f"{day.isoformat()}T{end}",
                     "resource": chair["id"], "type": kind}
                if kind == "cleaning":
                    s["group"] = f"patient-{n % patients + 1}"
                slots.append(s)
        if wd < 5:
            slots.append({"id": f"training-{day.isoformat()}", "start": f"{day.isoformat()}T09:00",
                          "end": f"{day.isoformat()}T12:00", "location": "downtown", "type": "training"})
    rules = [
        {"id": "exam-dentist", "rule": "requires", "slot_type": "exam", "count": 1, "skill": "dentist"},
        {"id": "cleaning-hygienist", "rule": "requires", "slot_type": "cleaning", "count": 1, "skill": "hygienist"},
        {"id": "training-trainee", "rule": "requires", "slot_type": "training", "count": 1, "skill": "trainee"},
        {"id": "chair-buffer", "rule": "buffer_after", "minutes": 15, "resource_type": "chair"},
        {"id": "lee-mon-thu", "rule": "available", "person": "lee", "days": ["MO", "TU", "WE", "TH"]},
        {"id": "trainee-with", "rule": "always_with", "person": "tia", "with": ["patel", "kim"]},
        {"id": "two-saturdays", "rule": "max_per_period", "count": 2, "period": "month", "unit": "days",
         "days": ["SA"]},
        {"id": "same-hygienist", "rule": "prefer", "all_groups": True, "same_person": True, "skill": "hygienist",
         "weight": 10},
    ]
    return {"people": people, "resources": resources, "slots": slots, "rules": rules}


def month(year: int = 2026, mon: int = 3, **kw) -> Dict[str, Any]:
    """The whole calendar month."""
    first = date(year, mon, 1)
    nxt = date(year + (mon == 12), mon % 12 + 1, 1)
    return dental_group(first, (nxt - first).days, **kw)
