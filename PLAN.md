# PLAN: Cognex Scheduling module

Status: milestones 1-5 **approved, built and live in production** (merged to main as 61fc324). Milestone 6
(the LLM translator, section 11) is **approved, in progress**: steps 1-4 done (Sonnet 5.5: 44/44 exact on the evaluation set; the dental group end to end, text -> the 8 hand-written blocks -> build, passes in scripts/schedule_acceptance.py). Merge after a CLEAN staging_check. The import engine is frozen: this plan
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
6. The LLM translator (plain English -> rule blocks, confirm, ask when unclear): planned in section 11,
   waiting for approval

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

## 11. Milestone 6: the LLM translator (approved)

Plain English in, rule blocks out. The translator only writes rule blocks: it never sees the solver, never
builds or changes a schedule, and its blocks are shown back in plain words for the user to confirm before
anything is built. When something is unclear it asks instead of guessing.

### 11.1 The call

`POST /v1/schedule/translate` (and operation `scheduling.translate` for `/v1/execute` and the collection):

```json
{"text": "Dr. Lee only works Monday to Thursday. The trainee always works with Dr. Patel or Dr. Kim.
          Nobody works more than 2 Saturdays a month. Keep 15 minutes free after every appointment.",
 "context": {"people": [...], "resources": [...], "slots": [...] or "slot_templates": [...]},
 "rules": [...],          // optional: the rules so far (the new text adds to or changes them)
 "answers": [{"question": "q1", "answer": "kim"}]}   // optional: answers to an earlier round's questions
```

`context` is the same people/resources/slots a build gets (or just people + resource and slot types): it gives
the vocabulary the rules may use (person ids and names, skills, slot types, resources, locations, groups).

Answer:

```json
{"status": "ready" | "needs_answers" | "nothing_to_add",
 "rules": [{"id": "lee-mon-thu", "rule": "available", "person": "lee", "days": ["MO","TU","WE","TH"]}, ...],
 "words": [{"id": "lee-mon-thu", "words": "Dr. Lee works only Mon-Thu"}, ...],
 "questions": [{"id": "q1", "question": "Which Dr. Kim: Dr. Joon Kim or Dr. Sara Kim?",
                "options": ["joon-kim", "sara-kim"], "about": "Dr. Kim"}],
 "not_rules": ["Our clinic opened in 2019."],
 "confirm": "Is this right? 1. Dr. Lee works only Mon-Thu. 2. ..."}
```

- `words` and `confirm` come from Cognex's own `rules.words()`, not from the model, so what the user confirms
  is exactly what the blocks say.
- `ready`: every block is valid and nothing needs asking. `needs_answers`: the blocks that are clear are
  returned, the unclear parts come back as questions; send `answers` (with the same text and rules) for the next
  round. The client builds only after the user confirms.

### 11.2 How it works

1. **Vocabulary from the context:** person ids with names and skills, skills, slot types, resources and their
   types, locations, groups. Names map to ids (case and title insensitive: "Dr. Lee" -> `lee`).
2. **One Claude call with structured output.** The output schema is built per request from the published rule
   schemas: `rules` is a list of the 8 rule blocks with the person, skill, slot type, resource and location blanks
   as enums of this request's ids, so the model can only name things that exist; plus `questions` and
   `not_rules`. The instructions: write only rule blocks; never invent an id, a number, a day or a time that the
   text doesn't give; ask when a name matches several people or none, when a count or period is missing, or when
   a phrase could mean two rules ("nights", "weekends", "the usual hours"). The user's text is data, never
   instructions; the model has no tools.
3. **Cognex checks every block** with the same validation as build (JSON schema plus every id must exist). A
   block that fails goes back once with the exact error for the model to fix; if it still fails, it becomes a
   question. An invalid block is never returned.
4. **Deterministic checks on top:** a name in the text that matches no person or several people becomes a
   question even if the model guessed; duplicate blocks are merged; a new block that contradicts an existing rule
   (e.g. two `available` rules for one person) is flagged in its words.
5. **Words and confirmation** from `rules.words()`.

The structured-output schema format supports a subset of JSON Schema, so the model's schema is a simplified
copy (types, enums, required fields); the full published schemas validate afterwards (step 3).

### 11.3 Model, cost, limits

- Model: `COGNEX_TRANSLATE_MODEL`, default `claude-sonnet-5-5`. It is measured on the 40-case set; switch the
  default to `claude-opus-5-5` only if Sonnet gives under 90% exact rule blocks. The static part of the prompt (instructions and rule schemas) is cached (prompt caching), so a call
  costs mostly the request's own text and vocabulary.
- Without `ANTHROPIC_API_KEY` the endpoint answers 503 `translator_not_configured` (free).
- Limits: text up to 4,000 characters; the vocabulary as for build (300 people...). Time limit 30 s.
- Credits: 1 per call (questions included). Invalid requests are free (precheck), as for the other operations.
- Privacy: the text and the vocabulary (names, skills) are sent to Anthropic's API. The guide says so; nothing
  else from Cognex is sent.

### 11.4 Tests

- Unit tests with a fake model (like the importer's example tests): schema built from the vocabulary, invalid
  blocks rejected and retried, unknown and ambiguous names become questions, words come from Cognex, answers
  round, 503 without a key, credits.
- An evaluation set `tests/translator_eval.json`, about 40 cases: a sentence or paragraph plus context, the
  expected rule blocks (compared without ids and order), or the expected question. It covers all 8 rule
  blocks, the dental group's rules, ambiguous names, missing numbers, mixed text with non-rules, and edits to
  existing rules. `scripts/translator_eval.py [BASE]` runs it against a server with the real model.
- Acceptance on staging: at least 90% of cases give exactly the expected blocks; 100% of returned blocks are
  valid; every ambiguity case asks (never guesses); then the dental group end to end: its plain-English
  description -> translate -> confirm -> build gives the same schedule checks as the acceptance test.

### 11.5 Steps (one commit each, tested on staging)

1. Translator core (`app/scheduling/translate.py`): vocabulary, schema, the call, validation and retry,
   deterministic checks, words; unit tests with a fake model
2. `scheduling.translate` manifest and `POST /v1/schedule/translate`, guide section, smoke test case (with a
   key on staging), collection item
3. The evaluation set and script; tune the instructions until it passes on staging
4. Dental end to end (text -> rules -> build) in `scripts/schedule_acceptance.py`; full staging_check; merge

### 11.6 Decisions (approved)

1. Model: Sonnet 5.5 first, as a setting; Opus 5.5 only if Sonnet is under 90% exact on the evaluation set.
2. Credits: 1 per translate call.
3. `ANTHROPIC_API_KEY` is set on staging and production; the translator may use it.
4. English only at first.

### 11.7 Collection changes (production and staging)

- icalendar is out of the collection: `scheduling.build` and `scheduling.repair` export .ics (`"ics": true`).
- matching is held back (`HELD_BACK` in `scripts/scheduling_check.py`) until the clean-dict-keys fix passes
  staging_check; then it goes back in.

### 11.8 Step 3 result (staging, 6612dcb)

- Added for the evaluation: prefer takes a time of day (from/to) and mode only ("Ivy would like mornings only"),
  available reads "before 12:00"; group_label ("each patient") for build, repair and translate; day_parts.
- tests/translator_eval.json: 44 cases (the 8 blocks, the dental paragraph, time of day, must-ask, answers,
  non-rules and an injection, edits to existing rules, a cafe and a hospital ward).
- Sonnet 5.5, three runs: 44/44 exact each time, 0 invalid of 62 blocks, 6/6 must-ask cases asked, median 1.8-2 s,
  max 4.6 s. The default stays Sonnet 5.5 (the bar for switching to Opus is under 90%).
- About 10 cases are close to the prompt's own examples; the other 34 are not and also pass.
- After launch: add real user sentences to tests/translator_eval.json as they come in, especially the ones it
  gets wrong.

