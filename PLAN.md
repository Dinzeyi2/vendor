# PLAN: Cognex Scheduling module (milestone 1)

Status: **approved** (answers in section 10). Milestones 1-5 built (see section 9): guide, collection, smoke test and staging_check include scheduling. The import engine is frozen: this plan
covers only the scheduling module.

Goal: native Cognex endpoints that build, repair and explain schedules from rule blocks on CP-SAT, plus a fast
free-slot search. Done when the dental-group acceptance test passes on staging.

## 1. Data model (what a request contains)

All times are ISO 8601 local date-times plus one `timezone` per request (default `UTC`). Durations are minutes.

| Object | Fields |
|---|---|
| `people` | `id`, `name?`, `skills: [..]`, `location?` (home clinic, a default only) |
| `resources` | `id`, `type` ("chair", "room"...), `location` |
| `slots` | `id`, `start`, `end`, `resource?` or `location?`, `type?` ("appointment", "shift"...), `group?` ("patient-17": slots that belong together), `required` (default true) |
| `slot_templates` (optional) | `{rrule, start_time, end_time, resource/location, type, closed_on_holidays: "US"}`: expanded with dateutil rrule into `slots`; holiday dates (holidays) are removed |
| `rules` | rule blocks (section 2) |

An **assignment** places one person on one slot. The solver decides a yes/no for every (person, slot) pair that
isn't excluded up front (wrong location, or a skill no rule could use). "The same slot" in a rule means
**overlapping in time**, so two slots on different chairs at the same hour count.

Limits (a request over them gets a 400 naming the limit): 300 people, 5,000 slots, 300 rules, 500,000
(person, slot) pairs after filtering.

## 2. The 8 rule blocks

Every block has a JSON schema (draft 2020-12, `additionalProperties: false`), an `id` (given or generated:
`r1`, `r2`...) and `"hard": true` (`prefer` is always soft). `GET /v1/schedule/rules` returns all the schemas
and one example per rule, for fill-in-the-blanks forms and for the LLM translator later.

| Rule | Blanks | CP-SAT encoding |
|---|---|---|
| `available` | `person`, `days` (MO..SU), `from`/`to` hours, optional `dates`/`except_dates` | no assignment of that person outside the window (variables fixed to 0) |
| `requires` | `slot` or `slot_type` or `resource`, `count`, `skill?` | Σ assigned people with the skill = `count` (`at_least`/`exactly`, default exactly) |
| `max_per_period` | `person` or `all`, `count`, `period` (day/week/month), `slot_type?`, `days?` (e.g. only SA) | Σ per person per calendar period ≤ count. "Shifts" = the slot's `type`; "per Saturday" = a count of the days worked |
| `buffer_after` | `minutes`, `resource` or `resource_type`, `slot_type?` | slots on the same resource that overlap once `minutes` is added after the first can't both be used |
| `always_with` | `person`, `with: [people]`, `scope` ("location" default: the same clinic at an overlapping time; or "slot": the same appointment) | assigned(p, s) ⇒ Σ assigned(q, overlapping slots in scope) ≥ 1 |
| `never_together` | `people: [A, B]` | at most one of them in any overlapping pair of slots |
| `min_rest` | `person` or `all`, `hours` | two slots of a person closer than `hours` (end to start) can't both be assigned |
| `prefer` (soft) | `person`, `slots` / `slot_type` / `days`, `mode` (get/avoid), `weight` 1-100; or `group` (or `all_groups`), `same_person: true`, `skill?`, `weight` | objective term: + weight per preferred assignment (− for avoid); for groups, + weight for each group whose slots (with that skill) all go to one person |

A slot's use: a slot with `required: true` must get its `requires` count. Without a `requires` rule a slot
needs 1 person. With `required: false` the slot is used only if staffed, and an unstaffed slot frees its
resource for `buffer_after`.

## 3. Endpoints

All under the same API-key auth, per-key rate limit and credits as `/v1/execute`; validation happens before
credits are reserved. Each is also a catalog operation for `/v1/execute` and the `scheduling` collection
(names `scheduling.build`, `scheduling.repair`, `scheduling.free_slots`). The public naming rule applies: no
library names.

**`POST /v1/schedule/build`** `{people, resources, slots | slot_templates, rules, time_limit_s?: 10 (max 60)}`
- feasible: `{status: "optimal" | "feasible", schedule: [{slot, person, start, end, resource}],
  rules_met: [{id, rule, met: true, words}], soft_score: {score, max, per_rule: [...]}, solve_ms}`.
  `feasible` means time ran out before proving it the best; every hard rule still holds.
- infeasible: `{status: "conflict", conflicts: {rules: [ids], words: ["Dr. Lee works Mon-Thu only", ...]},
  suggestions: [{change, words, fixes: true}] (2-3)}`
- out of time without any schedule: `{status: "timeout"}` with what was tried and the limit.
- An `ics: true` flag adds an `.ics` export (icalendar) per person.

**`POST /v1/schedule/repair`** `{people, resources, slots, rules, current_schedule, change}`
- `change`: `{"person_unavailable": {person, from, to}}`, `{"add_slot": slot}`, `{"remove_slot": id}`,
  `{"add_rule": rule}`, `{"remove_rule": id}`.
- Objective: fewest changed assignments first, then the soft score (lexicographic: solve for the minimum
  changes, fix it as a bound, then maximize soft).
- Returns `{schedule, changes: [{slot, removed, added, words}], changed_count}`, or a conflict as above.

**`POST /v1/schedule/free_slots`** `{bookings, resources, slot_length, window, step?, buffer_after?,
closed_on_holidays?}` -> `{free: [{resource, start, end}]}`
- Plain Python, no CP-SAT: per resource, sort the bookings (with buffers) and sweep the gaps, then cut each gap
  into `slot_length` pieces at `step` (default `slot_length`). O(n log n).
- Target: under 50 ms for 10,000 bookings (a test measures it).

**`GET /v1/schedule/rules`**: the rule schemas (no credits).

## 4. Conflicts (the smallest conflicting set)

1. Every hard rule gets a literal `b_r`; each of its constraints is `OnlyEnforceIf(b_r)`. The structural
   constraints (one person per slot at a time, capacity) are always on.
2. Solve with all `b_r` as assumptions. If infeasible, `SufficientAssumptionsForInfeasibility()` gives a core.
3. Shrink the core to a minimal one by deletion: drop one rule, re-solve (short limit); if still infeasible,
   keep it dropped. Capped at 3 s total. Without proof of minimality the answer says "a small set".
4. Suggestions: for each rule in the core, try its relaxations in order (count ± 1, widen the window by a day
   or an hour, buffer − 5 min, turn it soft); keep the first 2-3 that make the whole problem feasible,
   worded like "Allow 3 Saturdays per month instead of 2".
5. A conflict that needs no rule (e.g. more required slots at one time than people) is reported as the data
   itself: "Monday 9:00 needs 6 people, only 5 exist".

## 5. Guarantees and checks

- An **independent checker** (plain Python, no CP-SAT) re-checks every returned schedule against every hard
  rule. A violation is a 500 `internal_error`, never a silent wrong answer. `rules_met` comes from the checker,
  not from the model.
- Determinism: fixed seed; 8 search workers by default (CP-SAT isn't bit-for-bit deterministic with several
  workers). `deterministic: true` uses 1 worker for reproducible results.
- CPU only; the 10 s default limit (max 60) is passed to CP-SAT. Requests run in a worker process like every
  other operation (memory cap, timeout).

## 6. Code layout

- `app/scheduling/` (native):
  - `rules.py`: schemas, validation, plain-words rendering
  - `model.py`: request -> CP-SAT model
  - `solve.py`: build, repair, conflicts
  - `check.py`: the independent checker
  - `free_slots.py`, `calendar.py` (rrule/holiday expansion, .ics)
- `app/ops/scheduling_ops.py` + three manifests in `app/capabilities/`, so `/v1/execute`, discovery and
  billing work as for any built-in. A thin `app/schedule_api.py` maps `/v1/schedule/*` onto them.
- Dependencies pinned in `requirements.txt`: `ortools`, `python-dateutil`, `holidays`, `icalendar` (wheels
  only), with license notices in `licenses/` and `THIRD_PARTY_NOTICES.md`.

## 7. Tests

- Unit tests per rule: a tiny case where the rule binds (the schedule changes because of it), checked by
  `check.py`, and a case where it makes the problem infeasible (the conflict names exactly that rule).
- Conflicts: a planted contradiction of 2 rules among 10 gives exactly those 2; suggestions make it feasible.
- Repair: removing one person from a 50-slot schedule changes only that person's slots plus the minimum others.
- free_slots: correctness against brute force on random cases; 10,000 bookings in under 50 ms.
- `scripts/schedule_acceptance.py [BASE]`: the dental group on staging, with every hard rule checked on the
  response, a conflict variant and a repair variant.

## 8. Acceptance test: the dental group

- 2 clinics: Downtown (3 chairs) and Northside (2)
- 4 dentists, 3 hygienists, 1 trainee
- a 15-minute buffer after each appointment
- Dr. Lee works Mon-Thu only
- the trainee is always with Dr. Patel or Dr. Kim
- at most 2 Saturdays per month per person
- prefer that patients keep the same hygienist (`prefer {all_groups, same_person: true, skill: hygienist}`)

Shape: one month of appointments (30-60 min, Mon-Sat 8:00-17:00) given as slots, each needing 1 dentist
or 1 hygienist; patients are slot groups.

## 9. Milestones (each on the `scheduling` branch, tested on staging)

1. Rule schemas, model, `build`, the checker, and unit tests for all 8 rules; `scheduling.build` as a built-in
   operation with `POST /v1/schedule/build` and `GET /v1/schedule/rules` (so staging can test it); the dental
   group's build on staging
2. Conflicts and suggestions
3. `repair`
4. `free_slots` (plus `slot_templates`, holidays and `.ics`)
5. The remaining endpoints and manifests, docs; the full dental acceptance test (build, conflict, repair) on
   staging; the `scheduling` collection
6. Later: the LLM translator (plain English -> rule blocks, confirm, ask when unclear)

Future (not scheduled): conflict suggestions that change resources or staffing, not only rules, e.g. "close 1
chair on Saturdays" or "add 1 hygienist on Saturdays". Each would be tested like the rule suggestions (re-solve
with the change, offer it only if the problem becomes solvable).

## 10. Decisions (answered)

1. The acceptance test ends with "prefer patients keep the same hygienist": slots get an optional `group`,
   and `prefer {group | all_groups, same_person: true}` is a soft rule.
2. `always_with` defaults to the same clinic at an overlapping time; `scope: "slot"` means the same appointment.
3. The three operations go in the public catalog and in the `scheduling` collection.
4. Credits: build and repair 2, free_slots 1, rules 0.
5. Appointment times are given as input (slots); booking uses `free_slots`.
