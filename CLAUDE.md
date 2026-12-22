# Cognex API

FastAPI service that runs open-source algorithms behind one endpoint, `POST /v1/execute`, with
customer API keys and prepaid credits. Deployed on Railway from `main` of github.com/Dinzeyi2/vendor
(https://vendor-production-41cd558f.up.railway.app); a push to `main` redeploys (8-13 min; watch
`/health` for the commit).

## Staging first

Changes go to a branch, then to the `staging` branch (a Railway environment deploys it; its URL is
`STAGING_BASE` in `.env`). `scripts/staging_check.py` runs the acceptance and regression imports one at
a time, the built-ins (`scripts/smoke_test.py`) and the scheduling acceptance (`scripts/schedule_acceptance.py`)
against staging, and compares the imports with `tests/baselines/`. Merge into `main`
only when it says CLEAN; `--save-baseline` then records the run as the new baseline. A baseline entry may carry `known_issue` (an accepted result still to fix, e.g. matching until the clean-dict-keys fix): it is compared like any other and listed on every run under "known issues".

## Scheduling product (the current direction)

**Cognex Scheduling:** an API for building the exact scheduler a business needs, the way pages are built in
Notion. It replaces people acting as "human constraint solvers" in spreadsheets. Calendly-style tools are too
rigid; enterprise tools cost $50k+. It is sold through the API to builders: Lovable, Replit and Claude users,
and agencies.

Three layers:
1. **Rule blocks:** each rule is a small JSON object with blanks (`{"rule": "buffer_after", "resource":
   "chair", "minutes": 15}`), and each has a JSON schema. A frontend renders it as fill-in-the-blanks, and an
   LLM can only output valid blocks.
2. **Solver:** CP-SAT (OR-Tools) takes people, resources, slots and rule blocks and returns a schedule in
   which every hard rule holds.
3. **LLM translator (later, once the solver passes):** turns plain English into rule blocks, shown back in
   plain words to confirm, with a question when something is unclear. It never builds the schedule.

The first 8 rule blocks:
1. `available`: a person only on given days/hours
2. `requires`: a slot or resource needs N people with a skill
3. `max_per_period`: at most N shifts per day/week/month (a person or all)
4. `buffer_after`: minutes of buffer after every booking of a type on a resource
5. `always_with`: a person always scheduled with one of a set of people
6. `never_together`: A and B never in the same slot
7. `min_rest`: at least H hours between shifts (a person or all)
8. `prefer` (soft, weighted): a person gets/avoids slots

**The module is native Cognex code, not an imported repo:**
- `POST /v1/schedule/build {people, resources, slots, rules}` -> `{schedule, rules_met, soft_score}`
- `POST /v1/schedule/repair {current_schedule, change}` -> the fixed schedule with as few changes as
  possible, plus the list of changes
- Conflicts: when the hard rules can't all hold, return the smallest conflicting set of rules in plain
  words, plus 2-3 suggested changes (CP-SAT assumptions)
- `POST /v1/schedule/free_slots {bookings, resources, slot_length, window}` -> open slots. It must be fast
  (live booking) and replaces intervaltree.
- It uses dateutil rrule (recurring), holidays (closed days) and icalendar (.ics export) inside. CPU only,
  10 s solve limit by default.

**The `scheduling` collection** holds or-tools, dateutil, holidays, icalendar, dateparser, matching and
pyworkforce. Dropped: PyVRP (OR-Tools routing replaces it later), intervaltree (free_slots replaces it),
statsforecast (revisit after launch). Cognex never bends to fit one repo: general fixes only, else drop or
replace the repo.

**Acceptance test (must pass on staging), the dental group:**
- 2 clinics: Downtown (3 chairs) and Northside (2)
- 4 dentists, 3 hygienists, 1 trainee
- a 15-minute buffer after each appointment
- Dr. Lee works Mon-Thu only
- the trainee is always with Dr. Patel or Dr. Kim
- at most 2 Saturdays per month per person
- prefer that patients keep the same hygienist

Code: `app/scheduling/` (`rules.py` rule schemas and plain words, `problem.py` request validation (also the
manifest `precheck`, so a bad request is free), `solve.py` the CP-SAT model, `explain.py` conflicts (the smallest clashing set by deletion over CP-SAT
assumptions, and 2-3 suggestions each tested to make the problem solvable; `conflicts.reasons`: the facts behind a "needs N <skill>" clash, "only Hana is a hygienist"; `staffing`: people with that skill to add, tested the same way), `check.py` the independent
checker every schedule passes before it is returned, `repair.py` repair (fewest changed assignments
first, then the preferences; a person away becomes an internal `unavailable` rule), `calendar.py` slot
templates (RRULE, dateutil), closed days (public holidays, closed dates) and .ics export, `free_slots.py` open
slots for live booking (plain Python, ~25 ms for 10,000 bookings), `samples.py` the dental group, `translate.py` the plain-English translator (milestone 6: Claude writes rule blocks against a per-request schema whose names are enums of the request's ids; every block is re-checked with `problem.check_rule`, retried once, else asked as a question; ambiguous or unknown names are asked deterministically; plain words come from `rules.words`; model `COGNEX_TRANSLATE_MODEL`, default Sonnet 5.5)). Built-in operations `scheduling.build` and `scheduling.repair` (2 credits each, worker `scheduling`)
and `scheduling.free_slots` (1 credit, inline in the API process) with REST paths `POST /v1/schedule/build`,
`POST /v1/schedule/repair`, `POST /v1/schedule/free_slots`, `GET /v1/schedule/rules` (in `app/main.py`, onto the same execute path). `scripts/schedule_acceptance.py
[BASE]` runs the dental month on staging and re-checks it locally. Manifests may set `credits` (0-10) and a
`precheck` (`module:function`, run before credits are held), and `also_built_on` (other projects they run,
credited on the open-source page and pinned like `built_on`).
The plan and its status are in `PLAN.md`.

## End-user app (APP_PLAN.md)

The backend of the Lovable scheduling app for non-technical business owners: `app/enduser/` (paths `/app/v1/...`,
tables `app_*`, migration 13). Sign-in is "Continue with Google" only: our backend runs the whole OAuth flow
(`google.py`, PKCE, scopes `openid email profile calendar.app.created`), creates the user and their one business,
stores the refresh token encrypted (`crypto.py`, AES-GCM with `APP_TOKEN_KEY`, the business id as associated data),
and returns the browser to the app with a one-time login code that `POST /app/v1/auth/session` turns into an
opaque session token (only its hash stored; 30 days idle, 90 max). The user and business always come from the
session. `connection.access_token()` refreshes Google access tokens (memory only) and marks `needs_reconnect` on
`invalid_grant`. Errors are `{"error", "message"}`; CORS only for `APP_FRONTEND_ORIGINS` on `/app/`. Settings:
`GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`, `APP_TOKEN_KEY`, `APP_FRONTEND_ORIGINS` (else 503
`app_not_configured`). Tests: `tests/test_enduser.py` (fake Google, real Postgres). Milestone 2 (`schedule.py`, `publish.py`, `gcal.py`, `schedule_api.py`): hours -> slot templates, rules via translate (proposals, confirmed rule versions), build in the scheduling worker, publish as a background job (one calendar per staff member and room, one event per shift with its appointments, one per room appointment, `sendUpdates: none`, idempotent by `cognex_key` + content hash, calendars deleted by hand recreated), and the read-back check. Staff and rooms carry a readable `ref` used in rule blocks. Tests: `tests/test_enduser_m2.py` (fake Google Calendar); real Google: `scripts/app_acceptance.py` with `APP_TEST_SESSION`. Customer appointments (APP_PLAN.md section 7, `appointments_api.py`): dated appointments with customer emails become slots (group = the customer); hours are `fixed` or `bookable`; a booking, move or cancel in a published schedule goes through repair and a publish in `repair` mode. Notifications (`publish.send_for`): the customer's own event (on the "Appointments · <business>" calendar, customers as the only guests, no staff) invites once on booking and notifies on every later change or cancel; staff shift events notify only in repairs; everything else and every unchanged event: none. Each build or repair leaves out rules about a type or location the business has but with no slot there yet (`schedule.split_rules`), and the rules screen, the describe proposal and the build show them as "not active yet: no cleanings booked"; a rule naming a type or location the business doesn't have (a typo) is still sent and refused with the reason. Tests use only the owner's `mpakaobed90+testN@gmail.com` addresses (`tests/test_enduser_appts.py`; real Google: `scripts/app_appointments.py`). Placing (step B, `place.py`, `POST /app/v1/appointments/place` then `.../place/{id}/confirm`): the earliest time in the type's bookable hours, on a free room (`free_slots`), where some staffing of the new slot passes the independent checker with every existing assignment unchanged, plus two non-overlapping alternatives; a preferred person (asked for, or a returning customer's last one under a same-person rule) wins their earliest time; else "nothing_fits" with the specific reason per day (outside the type's hours, closed for a holiday, hours already over, or each room's taken times when no gap is long enough) and the blocking rules (`tests/test_enduser_place.py`; real Google: `scripts/app_place.py`). Reading a message (the owner's rule, "like Lovable's chat"; `plan.py`): the model reads the WHOLE conversation (the
thread's last 16 messages of 24 h, Breachs's without emails) and the plan still waiting, and returns ONE complete plan:
everything new it mentions (`new_staff` with roles and email or no_email, `new_resources`, `new_services` with
length, days, hours, rooms and roles, a new customer), `changes` to what exists (op, target id, fields as JSON), the
`rules` said (one per line), and what to do (kind, ids or the name of something new in the plan, dates copied from the
dated list, `missing` for its own question, `cant`); `continues` says whether it updates the open request. The code
reads no words: `plan.request` checks the plan (every id real, every email one the owner typed, every date in the
list, every new thing complete) and asks only what is truly missing, grouped ("What do Tom, Lisa and Sarah do?"); the
model's own question replaces a generic one. The plan becomes the request below (same shapes), so the preview, the
solver and checker and YES are unchanged; edits of what exists go through `chat._setup` by id. A request can bring a
new service and its rooms with it (the whitening message: a new chair, a new service, a new hygienist and a booking
with her in one YES): new resources join the running weeks (`store.join_schedules(..., "resources")`), the
service's hours and "done by" rules are saved before the request (`chat_api._save_service`, undone if it fails) and
the booked week follows that rules version. Operator reading `POST /v1/admin/app/chat-interpret` returns the plan. Tests
`tests/test_enduser_plan.py` (the model faked with plans; `tests/plan_fake.py` turns a request's fields into the
plan); eval: the `pl-*` cases (the owner's real conversations). Plain-English requests (step C, `chat.py` reads the text: the model fills one object whose names are enums of the business's types, staff, resources, known customers and upcoming appointments and whose dates come from a dated list (no date arithmetic); customer/staff names, who or what is unavailable (any staff member or resource, by name or type: "the van" with two vans asks "Which van?"), which appointment, a new customer's email and a missing time are checked deterministically and asked; `chat_api.py` works out the change; the only chat endpoint is the thread, below, and the old `/app/v1/chat` routes are gone; tests call the steps directly through `tests/chat_calls.py`): add and move use B (a move keeps the appointment id, so the customer gets one update), cancel and absence hold the repaired schedule and the confirm saves exactly that (409 `changed` otherwise); an absence is one request for anything the business has ("Hana is sick", "Room 2 is closed Thursday", "Van 1 is in the shop"): a record in `app_absences` (migrations 17 and 21, `absences.py`: the source of truth; one `resource` ref plus its `kind`). A staff absence is an internal `unavailable` rule in every repair, placing and confirm, and in a rebuild through a repair after the build; a resource absence takes that resource's slots in that time out (the staff on them freed, its fixed hours left open, its appointments given new times; placing, `book`/`move` (409 `unavailable`) and every confirm treat it as taken; rebuilds and the horizon leave its fixed hours out). The slots of the fixed hours left open because of an absence are stored on the record, left out of rebuilds and put back when it is removed (`GET/DELETE /app/v1/absences`). An appointment nobody can cover (or on the unavailable resource) is listed with B's new times, one choice per appointment (`choices`: 0-2 or "cancel"); every proposal lists who is emailed (invite, update, cancellation, shift update) from the very schedule saved, a customer only when their time or place changes. The model reads customers by name only (an email only when the owner's own words contain it: `chat.user_message`). Requests (`app_proposals`) are never deleted by themselves: confirmable for a day, kept until the owner deletes the thread (`DELETE /app/v1/thread` deletes its messages and every chat request) or the account. Tests `tests/test_enduser_chat.py`, `tests/test_enduser_unavailable.py`; eval: the appointments cases (contexts `clinic_appts`, `mobile_appts`) of `tests/translator_eval.json` (`scripts/translator_eval.py --category appointments`, through the operator endpoint `POST /v1/admin/app/chat-interpret`); real Google: `scripts/app_chat.py`. Rolling horizon (`horizon.py`, migration 19): an hourly job (`horizon.Loop`, started at boot unless `APP_HORIZON=off`, one server at a time by advisory lock; operator trigger `POST /v1/admin/app/horizon/run`) keeps every connected business that has published once (only those in `APP_HORIZON_BUSINESSES`, comma-separated ids, when set) published `horizon_weeks` ahead (default 8, `PATCH /app/v1/business`): missing Monday-Sunday weeks are built (absences kept) and published quietly, 2 weeks per business per tick, never rebuilding a published week; a week that can't be built is recorded (`app_week_status`) with why. `GET /app/v1/future` shows the published weeks and whether they follow the current rules and hours; `POST /app/v1/future/apply` brings those starting after today up to date (no bookings: rebuilt quietly; bookings or absences: repaired, staff told); `GET /app/v1/needs-you` lists what needs the owner (reconnect Google, a failed update, weeks not scheduled, outdated weeks, slots left open). Tests `tests/test_enduser_horizon.py`. Watching our calendars (`watch.py`, migration 22, the start of the automations): a Google push channel per calendar we created (`POST /app/v1/google/push`, accepted only with that channel's own token, stored as a hash) and a sync token per calendar (what changed since, deleted events and guests' answers too); operator only for now (`POST /v1/admin/app/watch/start|stop|sync|status {email}`). Tests `tests/test_enduser_watch.py`; real Google: `scripts/app_watch_check.py start|check|end`. Automations (`automations.py`, `automations_api.py`, migration 23): the waiting-list rule (`GET /app/v1/automations`, `PUT /app/v1/automations/waitlist {mode off|ask|auto, batch 1-3, reply_minutes}`, `/app/v1/waitlist`, a type the business has, else 400 with its types): a customer's decline (a guest answer that changed since the last one handled, `watch.new_answers`, so our own writes never trigger anything; answers and each calendar's sync token are saved only after acting, so a restart in between re-reads the change, and every step checks its state, so acting twice is harmless; the operator's sync view is read only) frees the slot without emailing them (appointment status `declined`, publish removes their event quietly), and an owner cancel (route or chat) frees it too; the slot is offered to the first `batch` fitting people (an "Offer:" invite on the Appointments calendar, reply limit, 30 min under 3 h); first Yes books through `appointments_api.book_internal`/`move_internal` (repair, checker), the others' offers are cancelled; No or no reply: the next people; a move-up frees the old slot, offered again up to 3 offers in a chain. ask mode: a proposal in needs-you (`/app/v1/actions/{id}/confirm|dismiss`; an owner cancel nobody fits is only logged); every step is in `/app/v1/actions` with its emails and an undo (`GET` preview, `POST` do; 409 `cant_undo` when it would clash). The minute loop (`automations.Loop`, unless `APP_AUTOMATIONS=off`; operator `POST /v1/admin/app/automations/run`) keeps watches up (new calendars added, renewed a day before 7 days), reads changes a notification may have missed, and moves offers past their limit on; a push notification reacts at once. Tests `tests/test_enduser_waitlist.py`; real Google: `scripts/app_waitlist_check.py`. Staff rework (rule `rework`, migration 24, `PUT /app/v1/automations/rework {mode, move_customers}`): a staff member's decline of their own shift event is the same absence as "Hana is sick" for the shift's hours (`chat_api.propose_absence`, stored as a chat proposal with `source: calendar`, confirmed through `chat_api.confirm_proposal`); auto acts when only staff change (left-open hours allowed), an appointment needing a new time is a proposal unless `move_customers` (first new time); undo = `chat_api.remove_absence`. Tests `tests/test_enduser_rework.py`; real Google: `scripts/app_rework_check.py`. A repair (chat, absences) checks the rules against the schedule as it will be after the change (`chat_api._repair`), so a rule about a type with no slot at that moment is left out, as a build does. A staff member's email or name change re-publishes quietly from today (`api._republish_now`, once the calendars are free), so a removed email comes off their shift events at once. The owner's own edits in Google Calendar (migration 25; rule `edits` in the log): an event of ours that Google says changed after our last write (`automations._edited_after_us`; never while we are writing: `_Later` retries) is read: a customer's booking moved and fitting is adopted (`move_internal`, its link set first so nobody is emailed twice: `_expect`), breaking a rule is held (`hand_move`: keep = the booking there with `optional` (an optional slot, `kept_unstaffed` in needs-you, `POST /appointments/{id}/staff`), or put back = the link cleared and republished); deleted = cancelled as `removed` (no email; the waiting list may offer it); a staff shift deleted = `_staff_out`; moved = held (`hand_shift`, put back quietly). After each adopted or kept move and each delete of a customer's booking, needs-you asks "Tell <customer> about the change?" (`tell`; Cognex can't see whether the owner let Google email them): Send = `update_event` with sendUpdates all, or for a delete the event restored and deleted with all (else re-made and deleted). Placing counts every booked appointment's room as taken. The chat adds what a request needs (no forms; phase A
of the approved plan): `kind: "setup"` ("add Jon as a hygienist") and, in a booking or move naming an unknown staff
member, "Who is Jon?" -> "Add Jon as a new staff member" -> role and email (always asked; "No email" allowed)
(`chat._staff_details`); the proposal carries the pending changes (`setup` words, `_setup` with the ref each will
get, `store.next_ref`) and is worked out as if they existed (`chat_api._pending`, `_published`: the published weeks
plus the new people); confirm creates them first (`_apply_setup`, 409 `changed` if anything differs) and undoes
that if the request fails. A new staff member (chat or form) joins every schedule still running
(`store.join_schedules`; repair accepts a person with no assignments), so they can be given work at once. Tests
`tests/test_enduser_chat_setup.py`. Phase B: changing a staff member in chat (`setup_op: "edit_staff"`,
`chat._edit_staff`: email, no email, name, role replace/add/remove); a new role is previewed week by week with the
repair's `person_changed` change (`chat_api._role_change`: only work from now on, the fewest changes; a conflict
is `cant` with why) and confirm saves exactly those weeks (`_confirm_setup`, 409 `changed` if the person or a week
changed); a new name or email reaches their shift events at once (`api._republish_now`). Tests
`tests/test_enduser_chat_staff.py`; repair: `tests/test_scheduling.py`. Phase D: services and their hours in chat
(`setup_op` `add_service` / `edit_service`, `chat.service`: the name decides, a known type is a change; a new
service's length, days and hours, rooms and who does it are the owner's words or asked; `chat.when`, `minutes`,
`rooms_said` read the answers; the context carries the hours with rooms by ref, `chat_api.hours_refs`/`hours_ids`).
The op is `{"op": "hours", hours_was, hours, roles, words}`: confirm stores exactly those hours (409 `changed` if
they differ from `hours_was`) and a `requires` rule per role. `chat_api._propose_hours`: bookings outside new
bookable hours are listed (they stay); changed fixed hours are previewed on the published weeks starting after
today (booked weeks: `horizon.repair_plan`, the repair not saved, saved exactly on confirm; the others rebuilt
quietly after confirm by `_apply_later`). A new rules version makes a week outdated only when a rule that applies
that week changed (`horizon._active`). Tests `tests/test_enduser_chat_services.py`. Phase F: rules in chat (`kind: "rule"` is read by
the rules translator in `chat_api._rule_request`, its questions asked in the chat; "cleanings are now done by
dentists" is `edit_service` with `service_role`, a `service_roles` op that `chat_api._service_roles` turns into the
rules replacing the service's own "needs a <role>" rules). Both become a `rules` op `{rules_was, rules, words, text}`,
previewed like changed fixed hours (`_propose_hours` takes the hours op and/or the rules op; `horizon.repair_plan`
takes the rules to aim for) and saved on confirm as a new rules version (409 `changed` if the rules differ from
`rules_was`); the repaired weeks get that version's id. A change a booked week can't take is refused with the repair's reasons and tested fixes (`chat_api._cant_week`). Tests `tests/test_enduser_chat_rules.py`. The thread (`thread.py`, migration 26 `app_thread`): the chat as
one conversation (`POST/GET/DELETE /app/v1/thread`); YES / NO / numbers answer the open Cognex message without the
model; any other message goes through `chat_api._run` with the conversation so far (`history`: the last 10 messages
of 24 h, Cognex's without emails, each with what it was `about` by stable refs, mapped to the request's ids) and the
model's `continues` decides whether it continues the open request (its text plus this message as an answer) or is
a new one; a pronoun is accepted only for what the thread talked about (`ctx["recent"]`, `chat.PRONOUNS`). A message the model
can't read (an outage) gets "Something went wrong on our side, try again." and is kept (`data.failed`, left out of
the history): when the next message continues the open request, the unread replies are applied first, in order, each
to the question asked at that point (a retry once, the request said again no answer: `thread._earlier`, `chat.fill`);
a detail of something new (`chat._fact`: what Tom does, his email, a new service's length...) already answered in the
thread is never asked again, even in a request started over; a choice within a request ("Which van?") is asked each time. Tests
`tests/test_enduser_thread.py`; eval: the `th-*` cases (history, recent, open). Cognex writes first (`thread.sync`, on GET and
from the minute loop for owners using the thread): every needs-you item is posted once (`item_key`; freed when the
item ends, so it can come back) with buttons wired to the item's own action (`_item_reply`: actions confirm/dismiss,
future apply, staff it, a week's tested fixes from `horizon.fixes`, stored on `app_week_status.fixes`, migration 27,
previewed through `chat_api._propose`). Items wait side by side (`store._SIDE`); a short reply answers only the newest
Cognex message when nothing else arrived beside it since the owner last wrote, else "Yes to which? 1) ...". Tests
`tests/test_enduser_thread_items.py`. Nothing points to another screen: resources (`add_resource`, `edit_resource`),
a customer's email or name (`edit_customer`: every booking, the waiting list and the slot group follow; the new
address gets invitations, the old one cancellations, previewed) and removals (`remove_staff`: their work repaired
away with `person_unavailable`, an absence record until the published weeks end, inactive; `remove_resource`:
refused while booked; `remove_service`) are setup ops (`chat._add_resource` ..., `chat_api.propose_more`,
`confirm_more`); a removal brings the hours and rules ops without it (`chat_api._removal_ops`, `_without`). One message with several changes: rules said along with a request ("Tom is sick tomorrow. Rules to
respect: ...", the model's `also_rules`) are read by the rules translator (`chat_api._with_rules`; its questions
asked with the request's) and become a rules op of the request: an absence or cancel is worked out with them
(`_NEW_RULES`: `_rules` uses them) and one YES saves them as a new rules version with the repaired week following
it (409 `changed` if the rules changed meanwhile); setup previews them with its own changes; with a booking or a move
they are not kept and the proposal says so. A rule about who may staff a slot type replaces that type's requires
rule (each requires rule adds a person). The rules translator groups bookings by customer (`schedule.group_word`).
Absence previews name each booking ("Amy Test's lesson") and list what stays unchanged on those days
(`_unchanged`). Tests `tests/test_enduser_chat_several.py`. Names Cognex doesn't know (`chat.Names`): every person,
place or thing a booking, move, cancel, absence or rule names that the business doesn't have (the slot's words, and
the model's `unknown_names`, also from rules said with the request) is asked as the likely action, a yes/no question
with YES/NO buttons (`yes_no`; YES/NO answer it without the model): "Tom, Lisa and Mia aren't on your staff yet. Add
them as new staff?" (a booking's customer: "... isn't one of your customers yet. Add them as a new customer?"; a
name saying a kind, "Car 3": "... isn't in your list yet. Add it as a new car?"; `Names._guess`). NO asks "Who are
they then?"; words always work ("Tom and Lisa are new instructors, no emails. Mia is Maria", `Names._for_each`);
only the names still unsettled are asked again. Several new staff: their details in one question each, "What do
Tom, Lisa and Sarah do?" and "What are the email addresses of ...?" (`Names._finish`; "none", per-name clauses,
an address with their name in it is theirs); one: the usual two questions; a resource: its kind or place. New staff and resources become setup ops created on YES; another name is that one (`aliases`:
the rules translator reads the rules with it, `chat.with_aliases`); the rules are read with the new people
(`chat_api._adds`). A customer for a move or cancel: nothing of theirs to change. The answer is a fact (`_fact`):
the thread reuses it. Edit/remove of a staff member or resource and a new service's "done by X" keep their own
questions (with the choices). Tests `tests/test_enduser_unknown_names.py`; eval: the `un-*` cases.
Act, don't converse (the owner's rule): a thread question is ONE plain question (`thread.simple`): never a numbered
or lettered list; two or three short choices are said inline ("What does Tom do: dentist or hygienist?"), longer
lists are left out (answered in words; a typed number still works). A proposal shows only what will be done (no
"Other times" list) with YES/NO; YES does exactly that: an appointment nobody can cover goes to the new time the
preview showed (cancelled when none fits), with no choosing step (`thread._confirm`, also a staff rework). A week
that can't be built asks "Add a dentist?" (its first tested fix; the others said after "Or:"), an edit in Google
Calendar that breaks a rule asks "Keep it there?" (NO puts it back). The model prompts ask for one short question
only when the request can't be done, and the rules translator asks "Remove Amit from Wednesdays?" instead of
listing choices when a new rule clashes with an existing one. One thing at a time: Cognex's own items (needs-you)
are not posted while any Cognex message waits for a reply (`thread.sync`), so they never interrupt the owner's
request; they come one by one once it is answered (each reply triggers the next). A short reply (YES/NO/number)
answers the owner's open request first, else the newest item; "Yes to which?" remains only for an old thread with
several items already waiting side by side.
Short previews (the owner's rule): a ready proposal is shown as its `summary` (`chat_api.summary`, 2-4 plain lines
under 300 characters) then "YES?", with Yes / No / Details; "details" (`thread.DETAILS`) re-asks it with the full
words (addresses included). New staff grouped by role ("Add Tom (dentist), Lisa, Sarah and Mia (hygienists)"),
several rules as a count ("Add 4 rules"), an absence as who covers ("Maria covers Tom's 3 lessons") and what YES
does with the rest, a rule that can't be kept as one line with its plain reason (`_why`; the rules translator is
asked for one short plain phrase). Shortened in steps when too long (rules counted first). Nothing the owner sees
carries internal terms (`chat_api.plain`: no rule ids, weights, slot types, blocks). Rules said with an absence or
cancel apply to every published week on YES (`_apply_later` after the request's own week; the preview says so).
"Done." repeats the summary. Rules that can't apply are one line with the reasons merged (`chat_api.cant_line`: "Can't apply 2 rules: there
are no advanced lessons or cars here", no quotes, never cut with "..."); rules the owner already has (the rules
translator's `already`) are "Your other rules are already in place." While YES brings the other weeks up to the new
rules they are never listed as following the old ones (`horizon_api._applying`). The product name the owner sees is
Breachs (`app/enduser/brand.py`: chat prompts, needs-you, errors, calendar descriptions, refreshed on the next
publish; `brand.say` is the safety net on every message written to the owner); the API fields (`role: "cognex"`)
and the developer API keep their names.
`explain.reasons`/`staffing` count only people not away (`explain._out`). Tests `tests/test_enduser_chat_more.py`.
Every Cognex thread message carries `sms` (`thread.sms`: at most 320 characters, emails as a count, no addresses,
the choices numbered, "Reply YES, 2/3 or NO"). Tests `tests/test_enduser_thread_sms.py`. Texting (`sms.py`, migration 28, Twilio): the owner links one mobile
(`PUT /app/v1/phone` texts a 6-digit code, `POST /app/v1/phone/verify`; only its HMAC is kept; one business per
phone); `POST /app/v1/sms/inbound` reads only requests whose `X-Twilio-Signature` checks out (the URL is
`TWILIO_WEBHOOK_URL` or GOOGLE_REDIRECT_URI's origin + the path), answers at once with empty TwiML and reads the text
in the background (`drain`: one at a time per business, by MessageSid so a repeat is ignored; the minute loop picks up
what a restart left, `recover`) as a thread message (`data.via = "sms"`, through `thread.handle`). `flush` texts the
Breachs messages after `texted_seq` that answer a text or are needs-you items (after `thread.sync_quietly`), in the
`sms` short form, GSM punctuation only (`gsm`). Carrier keywords before anything: STOP and synonyms, CANCEL included
(`opted_out`: nothing texted, texts not read), START, HELP (`APP_SMS_HELP`; no reply when Twilio's Advanced Opt-Out
already answered, `OptOutType`); YES is never an opt-in word. An unknown number is told once (`app_sms_strangers`,
hashed). Daily texts per business (`sms_daily_limit`, `APP_SMS_DAILY_LIMIT`, default 50): the last says the limit is
reached. Settings `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM` or `TWILIO_MESSAGING_SERVICE_SID`. Tests
`tests/test_enduser_sms.py` (fake Twilio; the signature checked against Twilio's own validator). Solver words the owner sees (a conflict, a change, a held edit, a week that can't be built) go through `schedule.say`: a booking's slot id becomes "Test 26's cleaning", a slot of the hours "the cleaning from your hours", a staff or room ref its name (the raw `/v1/schedule` API keeps ids). Tests `tests/test_enduser_edits.py`; real Google: `scripts/app_edits_check.py`. Plain-English requests (rules describe/answer, thread messages the model reads) are limited per business per day (the business's date): `api.ai_call` counts each one atomically before the model is asked (`app_ai_usage`, migration 20); default 100 (`APP_AI_DAILY_LIMIT`, or the business's `ai_daily_limit`); over it: 429 `ai_limit`; `GET /app/v1/me` shows `ai_today`. The business name is set at sign-up (`business_name` on `/auth/google/start`) or by `PATCH /app/v1/business` (`name_set`); it is trimmed and must be 1-60 characters with no link, web address or email (`api.business_name`, 400 `bad_business_name`, also at sign-up before Google is asked); a rename renames our calendars and quietly re-publishes (an update notifies only when its guest-visible content changed, `guest_hash`; migration 16).

## Adding a GitHub repo

When the user says **"Add this GitHub repo to Cognex: <URL>"**, follow
`.claude/skills/add-github-repo/SKILL.md`. Capabilities are added only through manifests in
`app/capabilities/` plus adapters in `app/ops/`, never by editing the router or registry.

## Customer GitHub imports (self-service)

Signed-in customers paste a public GitHub URL. Cognex then fetches the repo, checks its license
and analyzes it, installs dependencies (wheels only), and discovers the algorithm and tests it
in the sandbox. Finally it verifies the operation with a real `/v1/execute` call, and the import
is Ready, private to that customer.

- `app/imports/` holds the pipeline:
  - `jobs.py`: queue, worker, stages, failure codes
  - `plan.py`: detection → build plan; the repo-configuration format (`CONFIG_SCHEMA`) is the same plan
  - `runtimes.py`: one section per runtime (python, node, native, frontend): fetch, offline build,
    discover, call. Plus the build cache (key = commit + plan + lockfile + toolchain).
    container and conda are detected but have no runtime yet (`runtime_not_available`).
  - `configs.py`: saved repo configurations (`/v1/admin/repo-configs/{owner}/{repo}`)
  - `github.py`, `licensing.py`, `packaging.py`, `installer.py`: trusted steps that never run repo code
  - `sandbox.py` + `sandbox_boot.py` + `runner.py` + `node_runner.mjs`: isolated execution
  - `private.py`: per-customer capabilities
  - `services.py`: HTTP services (Python ASGI/WSGI apps, Node servers). They run in the sandbox's
    "serve" seccomp mode, which can listen on TCP but never connect out. Endpoints come from
    `/openapi.json` or from route declarations; each call starts the service.
  - `profiles.py`: worker profiles, `standard` or `large`. One is chosen from measured repo and
    dependency size, heavy ML dependencies, or a build that ran out of time or memory. Never per repo.
- **Ready = a documented use case or an explicit choice.** Discovery replays the README (then
  docstring) examples in order; the first statement that calls the package and returns a result
  becomes the operation (a `workflow`: the statements it depends on are replayed with it, its literal
  values become inputs, files it opens become file inputs). It must replay with the documented
  result, and `/v1/execute` must return that result in verification. Otherwise the import fails with
  `choose_operation` + `candidates`; the user picks with `entry_point` (customer resubmit, or
  `POST /v1/admin/imports/{id}/entry-point`, saved as the repo configuration). Same for services
  with several endpoints and command-line tools without a documented example.
  When the README has no usable example, discovery also reads `examples/`, `docs/`, `demos/` and
  notebooks (`repodocs.examples`, collected as text by the trusted side). A service with several
  endpoints uses the one its README/docs show being called (or the only one taking a body); otherwise
  `choose_operation` lists the operations with their summaries (functions: with signatures).
  Examples run block by block, each with its own time budget (`EXAMPLE_SECONDS`), with fixed random
  seeds, and discovery stops at the first block that yields a checked use case. `if __name__ ==
  "__main__":` bodies count as examples. Data a README builds and passes into the call (directly or
  through a fit -> predict chain) becomes an input; large data samples are cut to `SAMPLE_ITEMS`.
  An entry point that names nothing callable (e.g. the package name) is ignored (`entry_point_ignored`).
- When no documented use case works (or the import has a plain-English `goal`), `synth.py` asks
  Claude (`COGNEX_SYNTH_MODEL`, only with `ANTHROPIC_API_KEY`) for examples: each must run in the sandbox,
  pass its own check (asserts about `result`) and replay like a README example. Failing that, a
  generated wrapper module (JSON-in/JSON-out functions) is kept only if every docstring example passes;
  the import shows `auto_wrapped` + `wrapper_code`. Each import records its `path` (readme_example,
  docs_example, synthesized_example, auto_wrapper, class_support, chosen_function). Candidates are ranked
  with reasons; plot/print/test/setup helpers are never offered. Class methods whose constructor needs
  arguments work (constructor arguments are overridable inputs); package-class parameters are built from
  JSON (`obj:` converter); library objects in results become their public fields.
- A crash inside the sandbox (`internal_error`) reports its traceback in `failure.details.traceback`.
- An `AttributeError` in generated code is reported with the object's public names, and a call with wrong
  arguments with that function's real signature (`runner._exc_text`), so
  the next round can use the installed version's real API instead of a guessed one.
- Generated examples get two rounds (the second sees what failed), then up to two wrappers. Every one is
  in the import report with its code and exact outcome (`failure.details.generated`, or
  `generated_attempts` when Ready). Checks can use `math`, `statistics` and `np` without importing them.
- A README example counts only if a fresh process (as a real call runs) gives its documented result, and
  examples returning data win over ones returning a library object (shown as its fields).
- **Useful operations only:** a value passed to a parameter with a default (alpha=0.85) is an optional
  setting; data loaded by a setup call (`G.add_edges_from([...])`) is an optional data input. An operation
  needs at least one data input, and run with changed data it must not return the very same result
  (`_insensitive`, at least two variations that ran). A repo stating an unsupported requirement gets
  no generated code unless the import has a goal.
  In a generated example, the values that build or fill the object the call runs on are optional inputs with the
  example's values as defaults (`runner._builds_receiver`): `queue = ErlangC(transactions=100, aht=3, asa=20 / 60)`
  for `queue.required_positions(...)`, `counts = [...]` fed in by `f.fit(counts)`. Constant arithmetic counts as a value there.
- **Pinned operations:** a repo that was Ready keeps its operation on re-import (`jobs._discover_pinned`,
  the first Ready import with no entry point and the same goal, made under `READY_RULES` or before
  generated examples). A different pick is shown as `suggested_operation`; if the pinned one no longer
  returns its saved result, the new one is used and `operation_changed` says why.
  A README/docs fallback kept because nothing generated met the import's goal is marked `goal_unmet`
  (`jobs.goal_unmet`): it is never pinned, and resubmitting with `retry` runs the import again.
- **Pre-check** (`precheck.py`, right after detection, before any build; a few seconds): a repo that needs
  a GPU (README says so, or CUDA builds such as torch+cu121, cupy-cuda, flash-attn), only conda/pixi or
  only Docker, a model download whose smallest variant is over 100 MB, or has no pip-installable package
  fails at once with a one-line reason (`details.precheck`). Unknown sizes never reject.
- Unsupported requirements are reported, not guessed around: when an import fails and the repo
  states a GPU requirement, folder-in/folder-out commands, or API keys (`repodocs.requirements`),
  the failure is `unsupported_requirement` quoting the repo's own words.
- Bulk adding and the regression suite: `scripts/import_repos.py URL... | --file F | --choose
  owner/repo=name | --expect tests/import_regression.json` (READY / CHOOSE / UNSUPPORTED / FAILED,
  each Ready operation re-checked through `/v1/execute`).
- File inputs: `{"base64", "filename"}` or an https URL (fetched by the trusted side, public hosts
  only). Picture-shaped array outputs come back as a PNG plus shape and range.
- Python packages: built from the repo; a project that publishes a compiled wheel on PyPI (same
  declared name) uses that wheel instead. If the build fails: the released wheel, else the source
  tree. A dependency with no wheel: its sdist is built in the sandbox, else an old pin from the repo
  is relaxed to the newest version that has a wheel. `package_source` says which was used.
- A repo Cognex would build from C/C++ (or that needs conda/Docker) and that publishes its own Python
  package uses that package's wheel instead, never a C++ build (google/or-tools -> `ortools`). The name
  comes from the repo itself (`runtimes.declared_pypi_names`: README `pip install X` and PyPI links, then
  pyproject/setup.cfg/setup.py), and counts only if PyPI links back to the repo, or the repo declares it and
  it is the repo's own name or package folder (`own_pypi_project`).
- Git submodules are source code for a build: the commit is fetched without them, and they are fetched only
  when the project will be built (`runtimes.prebuilt_release`: no compiled wheel of the project's own release for
  the workers). A build that falls back to the source after all fetches them then (`submodules_skipped`).
- A rebuild of an existing import (its build cache was wiped, e.g. by a redeploy) reproduces what the import
  recorded, whatever the import code does today: its submodules unless it skipped them, and a released wheel
  only if its `package_source` was one (`private._build_for` passes `rebuild_source`).
- No packaging at the repository's root (C++/Java/Python repos such as spotify/voyager): the repo's own
  PyPI release first (`runtimes.own_pypi_project`: only a project whose PyPI links point at this exact
  GitHub repo), else its package folder (`plan.PYTHON_SUBDIRS`: python/, py/, bindings/python/...).
- Explicit choices can name functions (top level or submodules) or class methods (`Class.method`;
  the instance is built with the README's constructor arguments). Modules the code (or a service)
  imports but the repo never declared are installed and recorded in the pins.
- Model weights (`weights.py`, trusted, reads the repo as text): Hugging Face ids and weight-file
  links on known model hosts are downloaded at build time into the build's HF/torch caches (and the
  folder the code opens them from); calls run offline with those caches, from the repo folder.
- Every import records an `output_schema` (inferred from the verified response) next to its input schema.
- **A new repo is a configuration change; new backend code is only for a new runtime type.**
  When detection can't settle something, the failure lists `missing` fields and gives a
  `config_template`. Save the filled-in template with PUT, and that repo's failed imports re-run.
- Long-running operations (`long_running` in the manifest or operation config, or a task with
  `"async": true`) return `status: "queued"` + `job_id`; results come from `GET /v1/jobs/{id}`
  (`app/async_jobs.py`).
- The endpoints live in `app/imports_api.py`.
- **Memory cap:** every sandbox run is watched from outside (`sandbox._wait`): when its processes hold more
  resident memory than the run's limit, it is stopped with "used N MB, more than the M MB it is allowed".
  Discovery over the standard profile's limit is retried once on the large profile. Imports run one at
  a time (one `ImportWorker` per server process); `MPLBACKEND=Agg` is set for every run.
- **Untrusted code runs only in the sandbox:** a random unprivileged uid, an empty environment,
  seccomp blocking network sockets, and resource limits. Strict mode needs Linux and root, which
  Railway provides. Check it with `GET /v1/admin/imports/sandbox-selftest` (operator key).
- `COGNEX_SANDBOX=insecure-dev` is for tests with this repo's own fixtures only. Never use it
  to run third-party code on a developer machine.
- Imports are never added to the global registry or catalog. Keep it that way: they're looked up
  per caller in `app/imports/private.py`.
- **Published imports:** the operator adds a repo with `POST /v1/admin/imports` (operator key,
  owner `cognex-operator`) plus `"publish": {"name": "category.action", "summary": ...}`, or later
  with `POST /v1/admin/imports/{id}/publish`. Once Ready it is callable by every API key through
  `/v1/execute`, listed in `/v1/operations`, and attributed on `/v1/open-source`
  (`private.published()`). Only operator-owned imports can be published; customer imports stay
  private. Published names follow the public naming rule (no library/GitHub names).
  `.../unpublish` removes it. Pass `when_to_use` (and a `summary`) when publishing: both appear in
  discovery.

## Discovery (`GET /v1/operations`)

Built by `app/discovery.py` from the manifests (built-in, published, and the caller's private
imports). Each entry has: purpose, when_to_use, required_inputs, optional_settings, and a working
request_example/response_example. It also has catalog_version, which is the ETag. Every built-in
manifest needs `when_to_use` and the real `example.output`; `verify_capabilities.py` checks both.
`scripts/discovery_test.py [BASE]` runs every published example exactly as written.

## Layout

- `app/capabilities/*.json`: one manifest per operation. It holds:
  - public name and old-name aliases
  - summary, intents and clarifying question
  - input schema, data bindings and example
  - runtime and timeouts
  - license and pinned dependency
- `app/manifests.py`: the manifest format (`MANIFEST_SCHEMA`) and loader.
- `app/registry.py` builds the operations and worker processes from the manifests.
- `app/catalog.py` holds the public names and aliases.
- `app/router.py`: plain-English routing (`request` + `data` → one registered operation, or a
  question). It's deterministic, makes no model calls, and contains no operation names.
- `app/capability_checks.py` + `scripts/verify_capabilities.py`: the checks every manifest must
  pass; `--live` also runs the examples against a server.
- `app/main.py`: endpoints. A task is either `operation` + `inputs` or `request` + `data`.
  Tasks are routed and validated before credits are reserved.
- `app/ops/*_ops.py`: adapters (`OPERATIONS = {internal_name: fn}`).
- `app/catalog_collections.py`: catalog collections, one product's subset of the catalog
  (`GET /v1/operations?collection=scheduling`). Items are `{"operation": NAME}` or `{"repo": "owner/repo"}`
  (the caller's newest Ready import of it, or its published import). Set with the operator key:
  `PUT /v1/admin/collections/{name}`. It only narrows that listing: nothing is deleted or blocked.
  `scripts/scheduling_check.py` imports the scheduling product's repos on staging and sets its collection
  (those repos plus the native `scheduling.build`, `scheduling.repair` and `scheduling.free_slots`).
- `app/ratelimit.py`: per-customer-key limit on `/v1/execute` (`RATE_LIMIT_PER_MINUTE`, default 120;
  in memory, one API process). Over it: 429 `rate_limited` + `Retry-After`, nothing runs or is charged.
- `.github/workflows/uptime.yml`: every 5 min checks https://api.cognex.dev/health (and one real call if
  the `COGNEX_MONITOR_KEY` repo secret is set); a failed run emails the owner.
- `app/worker_main.py`, `app/workers.py`: the worker subprocess protocol (JSON lines on a private fd).
- `app/billing.py`, `app/billing_api.py`, `app/accounts.py`, `app/account_api.py`, `app/migrations.py`:
  credits, keys, usage and versioned Postgres migrations.
- Docs and licensing:
  - `docs/cognex-api-guide.md` (published in Lovable) and `docs/open-source-acknowledgements.md`
    (generated by `scripts/build_open_source_page.py`)
  - `licenses/` and `THIRD_PARTY_NOTICES.md`
- `vendor/`: the user's reference copies of the original repos. Never modify it.

## Rules

- Never print, log or commit secrets. `.env` is gitignored; the user edits it with `! notepad .env`.
  Scripts read keys from `.env` without printing them.
- Never trust a customer ID from a browser: website-backend auth uses `WEBSITE_BACKEND_SECRET`
  + `X-Customer-Id`. Credit grants use their own `CREDITS_GRANT_SECRET`.
- Public names, catalog, guide and examples never mention library or GitHub project names (one exception: the privacy sentence of `scheduling.translate` names its model provider, "Your text and the names you send are processed by Claude, an AI model by Anthropic."); old
  names stay working as aliases. Attribution lives only on the open-source page.
- Commit and push only when the user explicitly asks; branch off `main` only if asked.
- Production `BILLING_MODE` is the user's decision; don't change Railway variables.

## Tests

- `.venv/Scripts/python -m pytest -q tests`: the Postgres tests use pgserver in `.runtimes/pgdata`.
- `scripts/smoke_test.py [BASE]` (`API_KEY`): every operation, both names, and failure isolation.
- `scripts/guide_test.py [BASE]` (`COGNEX_API_KEY`): runs every example in the guide exactly as written.
- `scripts/verify_capabilities.py [--live BASE]`: the manifest checks.
