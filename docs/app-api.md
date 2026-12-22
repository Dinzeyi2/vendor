# Cognex Scheduling app: the endpoints for Lovable

Base URL: `https://api.cognex.dev`. Every path below starts with `/app/v1`. Bodies are JSON. After sign-in, send the
session token on every call:

```
Authorization: Bearer <token>
```

Errors are always `{"error": "<code>", "message": "<a sentence you can show>"}`. Common codes:
`not_signed_in` (401: sign in again), `invalid_input` (400), `not_found` (404), `busy` (409: the calendars are being
updated, try again in a moment), `ai_limit` (429: today's plain-English requests are used; everything still works by
hand), `translator_unavailable` (503: try again).

The examples are real responses (fake Google, the owner's own `+test` addresses); long lists are cut with `...`.

---

## 1. Sign-in ("Continue with Google")

**Start.** Make the button a plain link (the browser goes to Google and comes back):

```
GET /app/v1/auth/google/start?return_to=https://<your app>/welcome&tz=America/New_York&business_name=Smile%20Dental
```

- `return_to`: a page of your app (its origin must be in the server's `APP_FRONTEND_ORIGINS`).
- `tz`: the browser's time zone (`Intl.DateTimeFormat().resolvedOptions().timeZone`).
- `business_name` (optional, first sign-in only): 1-60 characters, no links. A bad one: 400 `bad_business_name`
  before Google is asked.

Google sends the user back to `return_to` with `?login_code=<one-time code>` (or `?error=...`). Turn the code into a
session right away:

```
POST /app/v1/auth/session
{"login_code": "cgX1tDQc-UqrKXlCpMmcpzrThj4gNOb49jerglo46sE"}

200 {"token": "cas_esHyH10UNDoA90Qz4RzLZTjlNWqZvtvLzDFSw13jGVk", "expires_at": "2027-01-12T14:37:44.899735+00:00"}
```

Keep the token (30 days idle, 90 days at most). `POST /app/v1/auth/logout` ends it.

**Who is signed in:**

```
GET /app/v1/me

200 {"user": {"id": "9db053f6-...", "email": "mpakaobed90@gmail.com", "name": "Ana Owner"},
     "business": {"id": "273bb9be-...", "name": "Smile Dental", "name_set": true, "time_zone": "America/New_York",
                  "country": null, "group_label": "", "created_at": "2026-12-13T14:37:44Z", "horizon_weeks": 8},
     "calendar": {"status": "ok", "email": "mpakaobed90@gmail.com"},
     "ai_today": {"used": 0, "limit": 100, "day": "2026-03-01"}}
```

`calendar.status`: `ok`, `not_granted` (calendar access unticked), `needs_reconnect`, `disconnected`: for anything but
`ok`, show "Reconnect Google" (the same start link). `name_set: false` means the owner hasn't named the business yet.

## 2. The business (name, time zone, how far ahead)

```
PATCH /app/v1/business
{"name": "Smile Dental Downtown"}

200 {"id": "273bb9be-...", "name": "Smile Dental Downtown", "name_set": true, "time_zone": "America/New_York",
     "country": null, "group_label": "", "horizon_weeks": 8, "republishing": false}
```

Fields (all optional): `name` (trimmed, 1-60 characters, no links), `time_zone`, `country` (2 letters, for public
holidays), `group_label` (what a customer is called, e.g. "patient"), `horizon_weeks` (0-26: published this many
weeks ahead; 0 = off). A rename renames the calendars and re-publishes quietly (`republishing: true`).

```
PATCH /app/v1/business  {"name": "Book at smiledental.com"}
400 {"error": "bad_business_name", "message": "the business name can't contain a link, web address or email"}
```

## 3. Staff, rooms, hours

```
POST /app/v1/staff  {"name": "Hana", "skills": ["hygienist"], "email": "mpakaobed90+test2@gmail.com"}
201 {"id": "0dcd0a19-...", "ref": "hana", "name": "Hana", "email": "mpakaobed90+test2@gmail.com",
     "skills": ["hygienist"], "active": true, "created_at": "..."}

POST /app/v1/rooms  {"name": "Chair 1", "type": "chair", "location": "Downtown"}
201 {"id": "1fa21031-...", "ref": "chair-1", "name": "Chair 1", "type": "chair", "location": "Downtown", "created_at": "..."}
```

Also `GET /app/v1/staff`, `PATCH /app/v1/staff/{id}`, `DELETE /app/v1/staff/{id}` (same for `/rooms`). Staff without
an email get a calendar but no emails. Changing a staff member's email or name updates their shift events at once
(`"republishing": true`; a removed or changed email comes off them; nobody is emailed).

Hours are fixed times (shifts that always run) or bookable windows (where customers are placed):

```
PUT /app/v1/hours
{"slots": [
  {"type": "exam", "room_id": "1fa21031-...", "days": ["MO","TU","WE","TH","FR"],
   "times": [{"start": "09:00", "end": "09:45"}]},
  {"type": "cleaning", "kind": "bookable", "room_ids": ["1fa21031-...", "db0c4137-..."],
   "days": ["MO","TU","WE","TH","FR"], "from": "13:00", "to": "17:00", "length_minutes": 45}]}

200 {"slots": [{"kind": "fixed", "type": "exam", ...}, {"kind": "bookable", "type": "cleaning", ...}]}
```

`GET /app/v1/hours` returns the same list.

## 4. Rules: describe -> (answer) -> confirm

```
POST /app/v1/rules/describe
{"text": "Every exam needs a dentist, every cleaning needs a hygienist, patients keep the same hygienist, and not too many Saturdays."}

200 {"proposal_id": "79130724-...", "status": "needs_answers",
     "confirm": "Is this right?\nAdd:\n1. Every exam needs 1 dentist\n2. Every cleaning needs 1 hygienist\n3. Prefer that each group keeps the same hygienist (weight 10)\n\nNote: \"Every cleaning needs 1 hygienist\" is not active yet: no cleanings booked.",
     "rules": [{"id": "r1", "words": "Every exam needs 1 dentist", "active": true},
               {"id": "r2", "words": "Every cleaning needs 1 hygienist", "active": false,
                "note": "not active yet: no cleanings booked"}, ...],
     "added": ["r1", "r2", "r3"], "removed": [],
     "questions": [{"id": "q1", "about": "not too many Saturdays", "question": "How many Saturdays a month at most?",
                    "options": ["1", "2", "3"]}],
     "not_rules": [], "unsupported": [], "already": [], "warnings": []}
```

Show `confirm` (or `rules[].words`) and the questions (buttons for `options`, else a text box). Answer:

```
POST /app/v1/rules/answer
{"proposal_id": "79130724-...", "answers": [{"question_id": "q1", "answer": "2"}]}

200 {"proposal_id": "79130724-...", "status": "ready",
     "confirm": "Is this right?\nAdd:\n1. Every exam needs 1 dentist\n...\n4. At most 2 Sats per month for each person", ...}
```

When `status` is `ready`, the owner confirms:

```
POST /app/v1/rules/confirm  {"proposal_id": "79130724-..."}
200 {"version": 1, "rules": [{"id": "r1", "words": "Every exam needs 1 dentist", "active": true,
                              "block": {"id": "r1", "rule": "requires", "count": 1, "skill": "dentist", "slot_type": "exam"}}, ...]}
```

`GET /app/v1/rules` returns the same; `DELETE /app/v1/rules/{id}` removes one. Each `rules/describe` and
`rules/answer` counts as one plain-English request.

## 5. The schedule: build, publish

```
POST /app/v1/schedule/build  {"from": "2026-03-02", "to": "2026-03-08"}
200 {"schedule_id": "6f4e9a93-...", "from": "2026-03-02", "to": "2026-03-08", "status": "optimal",
     "days": [{"date": "2026-03-02", "shifts": [{"staff_id": "42179a95-...", "name": "Dr. Lee", "start": "09:00",
               "end": "09:45", "appointments": [{"start": "09:00", "end": "09:45", "type": "exam", "room": "chair-1"}]}]}, ...],
     "unstaffed": [], "rules": [{"words": "Every exam needs 1 dentist", "met": true}, ...],
     "not_active": [{"words": "Every cleaning needs 1 hygienist", "why": "no cleanings booked"}]}

POST /app/v1/schedule/publish  {"schedule_id": "6f4e9a93-..."}
202 {"job_id": "7312f713-...", "status": "queued"}

GET /app/v1/schedule/publish/7312f713-...
200 {"status": "done", "mode": "publish", "counts": {"created": 10, "updated": 0, "deleted": 0, "unchanged": 0,
     "notified": 0, "calendars": 5, ...}, "notified": [], "error": null, ...}
```

A build that can't keep every rule returns `status: "conflict"` with `conflict` (the clashing rules in words) and
`suggestions`. `GET /app/v1/schedule?day=2026-03-03` shows the newest schedule covering a day (with its `status`). After the first
publish, the server keeps the business published 8 weeks ahead by itself (section 9).

## 6. Requests in plain English: the thread

The chat is one conversation, the thread (`POST /app/v1/thread {"text"}`, details under **The thread** below). Each
message gets Cognex's reply as a message (`text`, `buttons`, `sms`); when the message was a request, the response
also carries `request`: the request's full view (its `kind`, `status`, `words`, `options`, `questions`, `uncovered`,
who is emailed). The examples below show the messages sent and that `request`. The owner answers a question by
writing the answer or tapping a button, confirms with `YES` (or `2`/`3` for another time), and drops it with `NO`. A
confirm that can't be done any more replies "Nothing was done: <why>." (e.g. the hours or rules changed since the
preview: ask again).

One box for appointments and absences ("book Anna for a cleaning Tuesday afternoon, same hygienist as last time",
"move Ben's cleaning to Thursday", "cancel Carla's appointment", "Dr. Patel is sick tomorrow", "Room 2 is closed
Thursday", "Van 1 is in the shop Monday", "the X-ray machine is broken Tuesday morning"). An absence can be any staff
member or anything the business has added as a room (a room, chair, car, van, machine, bay...), for whole days or
part of a day.

```
POST /app/v1/thread  {"text": "book Anna Test (mpakaobed90+test10@gmail.com) for a cleaning on Tuesday afternoon"}

request: {"proposal_id": "c4b1c4fd-...", "kind": "add", "status": "ready",
     "words": "Book Anna Test for a cleaning: Cleaning with Hana, Tue 3 Mar 13:00-13:45, Chair 1 (Downtown). Emails: Anna Test <mpakaobed90+test10@gmail.com> (invite); Hana <mpakaobed90+test2@gmail.com> (shift update).",
     "options": [
       {"start": "2026-03-03T13:00", "end": "2026-03-03T13:45", "room_id": "1fa21031-...", "room": "Chair 1",
        "staff": ["Hana"], "words": "Cleaning with Hana, Tue 3 Mar 13:00-13:45, Chair 1 (Downtown)",
        "emails": [{"name": "Anna Test", "email": "mpakaobed90+test10@gmail.com", "what": "invite"},
                   {"name": "Hana", "email": "mpakaobed90+test2@gmail.com", "what": "shift update"}]},
       {"start": "2026-03-03T13:45", ..., "words": "Cleaning with Hana, Tue 3 Mar 13:45-14:30, Chair 1 (Downtown)", ...},
       {"start": "2026-03-03T14:30", ..., "words": "Cleaning with Hana, Tue 3 Mar 14:30-15:15, Chair 1 (Downtown)", ...}],
     "emails": [...the pick's...], "emails_words": "Emails: Anna Test <...> (invite); Hana <...> (shift update)."}
```

Cognex's message is `words` plus "Other times: 2) ...; 3) ...", with the buttons Yes, each other time and No (option 0
is the pick; each option has its own `note`, e.g. "Mia is out, booked with Hana", and its own `emails`). Confirm:

```
POST /app/v1/thread  {"text": "YES"}            (or "2" / "3": another time)

request: {"scheduled": true, "schedule_id": "6f5d840c-...", "job_id": "a16921e2-...",
     "changes": ["Tue 3 Mar 13:00 cleaning (Chair 1): now Hana"],
     "appointment": {"id": "95a19ec1-...", "type": "cleaning", "start": "2026-03-03T13:00", "end": "2026-03-03T13:45",
                     "room_id": "1fa21031-...", "customers": [{"name": "Anna Test", "email": "mpakaobed90+test10@gmail.com"}],
                     "status": "booked", "source": "chat", ...},
     "words": "Cleaning with Hana, Tue 3 Mar 13:00-13:45, Chair 1 (Downtown)",
     "emails": [...], "emails_words": "Emails: Anna Test <...> (invite); Hana <...> (shift update)."}
```

`job_id` is the calendar update (`GET /app/v1/schedule/publish/{job_id}`, `notified` lists who Google told).

**Questions** (`status: "needs_answers"`): asked, never guessed (a name two customers share, a new customer without
an email, which appointment, "next Wednesday" while Wednesday is still this week, an unknown staff name, no day,
who or what is unavailable when the words fit several ("Which van?" with the choices in `options`) or nothing):

```
POST /app/v1/thread  {"text": "book Ben Test for a cleaning on Tuesday afternoon"}
request: {"proposal_id": "22caec47-...", "kind": "add", "status": "needs_answers",
     "questions": [{"id": "q1", "about": "Ben Test",
                    "question": "What is Ben Test's email address? (The invite goes there.)", "options": []}]}

POST /app/v1/thread  {"text": "mpakaobed90+test11@gmail.com"}
request: {"proposal_id": "22caec47-...", "kind": "add", "status": "ready",
     "words": "Book Ben Test for a cleaning: Cleaning with Mia, Tue 3 Mar 13:00-13:45, Chair 2 (Downtown). Emails: Ben Test <...> (invite); Mia <...> (shift update).",
     "options": [...], ...}
```

**An absence nobody can fully cover**: each appointment that can't be covered gets new times (pick + 2), each slot
of the fixed hours that nobody can take can only be left open that day. The owner chooses one per item:

```
POST /app/v1/thread  {"text": "Mia is sick on Tuesday"}

request: {"proposal_id": "8d5d11b2-...", "kind": "absence", "status": "ready",
     "words": "Mia is out Tuesday 3 Mar. Can't be covered: Ben Test's cleaning on Tue 3 Mar 13:00 (no hygienist free); new time: Cleaning with Hana, Tue 3 Mar 13:45-14:30, Chair 1 (Downtown) (Mia is out, booked with Hana). Emails: Ben Test <...> (update: new time); Hana <...> (shift update); Mia <...> (shift update).",
     "changes": [],
     "uncovered": [{"ref": "u1", "appointment_id": "64b04bff-...", "words": "Ben Test's cleaning on Tue 3 Mar 13:00",
                    "why": "no hygienist free",
                    "options": [{"start": "2026-03-03T13:45", ..., "words": "Cleaning with Hana, Tue 3 Mar 13:45-14:30, Chair 1 (Downtown)",
                                 "note": "Mia is out, booked with Hana", "emails": [...]}, ...],
                    "cancel_emails": [{"name": "Ben Test", "email": "mpakaobed90+test11@gmail.com", "what": "cancellation"}]}],
     "emails": [...], "emails_words": "..."}
```

A slot of the fixed hours appears as `{"ref": "u2", "shift": true, "slot_id": "...", "words": "Fri 18 Dec
10:00-10:45 cleaning in Downtown 2 (from your hours)", "why": "no hygienist free", "options": []}`.

```
POST /app/v1/thread  {"text": "YES"}
cognex: "Ben Test's cleaning on Tue 3 Mar 13:00 can't stay as it is (no hygienist free). Choose:
1) Cleaning with Hana, Tue 3 Mar 13:45-14:30, Chair 1 (Downtown) 2) ... 3) ... 4) Cancel it"

POST /app/v1/thread  {"text": "1"}                (one such message per appointment; slots of your hours stay open)
cognex: "Done. Mia is out Tuesday 3 Mar. ..."
request: {"scheduled": true, "job_id": "6a5f490b-...",
     "changes": ["cleaning moved from Tue 3 Mar 13:00 to Tue 3 Mar 13:45 (Chair 1): Hana"],
     "words": "Mia is out Tuesday 3 Mar. ...", "emails": [...], "emails_words": "Emails: Ben Test <...> (update: new time); ..."}
```

**Something the business has is unavailable** (a room, chair, car, machine...): every slot on it in that time
is taken out. The staff on them are freed (they get a shift update), each slot of the fixed hours on it is left open
(`left_open`, no choice needed; it comes back when the absence is removed), and each appointment on it gets new
times (pick + 2, never on that resource then), one choice per appointment as above. A customer is emailed only when
what they see changes: their time, or the place (another chair at the same time and place sends nothing).

```
POST /app/v1/thread  {"text": "Chair 1 is broken on Tuesday"}

request: {"proposal_id": "5e0c2a7d-...", "kind": "absence", "status": "ready",
     "words": "Chair 1 is unavailable Tuesday 3 Mar. Left open: Tue 3 Mar 09:00-09:45 exam (was Dr. Lee). Needs a new time: Anna Test's cleaning on Tue 3 Mar 13:00 (Chair 1 is unavailable); new time: Cleaning with Hana, Tue 3 Mar 13:45-14:30, Chair 2 (Downtown). Emails: Anna Test <...> (update: new time); Hana <...> (shift update).",
     "left_open": ["Tue 3 Mar 09:00-09:45 exam (was Dr. Lee)"],
     "changes": [],
     "uncovered": [{"ref": "u1", "appointment_id": "0b6e3d0c-...", "words": "Anna Test's cleaning on Tue 3 Mar 13:00",
                    "why": "Chair 1 is unavailable", "options": [{"start": "2026-03-03T13:45", "room": "Chair 2", ...}, ...],
                    "cancel_emails": [...]}],
     "emails": [...], "emails_words": "..."}

POST /app/v1/thread  {"text": "YES"}, then {"text": "1"} (the first new time for Anna Test's cleaning)
request: {"scheduled": true, "job_id": "...", "changes": [...], "words": "Chair 1 is unavailable Tuesday 3 Mar.", "emails": [...], ...}
```

While it lasts, placing never offers that resource then, and booking on it by hand is refused:
`409 {"error": "unavailable", "message": "Chair 1 is unavailable 2026-03-03 00:00 to 2026-03-04 00:00"}`.

Other `status` values: `nothing_fits` (with `why`: e.g. "Saturday 19 Dec is outside cleaning hours (Mon-Fri
15:00-17:00)", "no 45-minute gap on Tuesday 3 Mar 15:00-17:00: Chair 1 is taken 15:00-15:45, 16:00-16:45"),
`not_found` ("Carla Test has no upcoming appointment to cancel."), `cant` (with `words` or `message`) and
`not_understood` (with `message`). A standing rule ("Hana never works Fridays") is a request like any other: see
**Rules** below. Each message the model reads counts as one plain-English request; `YES`, `NO` and numbers don't.

### Adding to the business in chat (no forms)

The chat adds what a request needs. "Add Jon as a hygienist" is a request of its own (`kind: "setup"`); a booking
that names someone unknown ("with Jon") asks who that is and, for a new staff member, adds them and books in the
same conversation. The email is always asked when it wasn't given; "No email" is allowed and the owner is told
what it means. One preview, one Confirm: nothing is added before it, and if the booking then fails, nobody is
added. A new staff member can be given work at once (they join the weeks already published).

```
POST /app/v1/thread  {"text": "book Anna Test (mpakaobed90+test10@gmail.com) with Jon for a cleaning on Tuesday afternoon"}
request: {"proposal_id": "...", "kind": "add", "status": "needs_answers",
     "questions": [{"id": "q1", "about": "Jon", "question": "Who is Jon? Nobody on your staff has that name.",
                    "options": ["Add Jon as a new staff member", "Dr. Lee", "Hana"]}]}

POST /app/v1/thread  {"text": "Add Jon as a new staff member"}       (or the button with that label)
request: {..., "status": "needs_answers",
     "questions": [{"id": "q1", "about": "Jon", "question": "What does Jon do?", "options": ["dentist", "hygienist"]},
                   {"id": "q2", "about": "Jon", "question": "What is Jon's email address? Their shifts go to their own calendar; with no email they get no calendar invites.",
                    "options": ["No email"]}]}

POST /app/v1/thread  {"text": "hygienist"}        (the questions come one at a time)
POST /app/v1/thread  {"text": "mpakaobed90+test13@gmail.com"}
request: {..., "kind": "add", "status": "ready",
     "setup": ["Add Jon to your staff: hygienist; email mpakaobed90+test13@gmail.com: their shifts go to their calendar."],
     "words": "Add Jon to your staff: hygienist; email mpakaobed90+test13@gmail.com: their shifts go to their calendar. Book Anna Test for a cleaning: Cleaning with Jon, Tue 3 Mar 13:00-13:45, Chair 2 (Downtown) (as asked). Emails: Anna Test <mpakaobed90+test10@gmail.com> (invite); Jon <mpakaobed90+test13@gmail.com> (shift update).",
     "options": [...], ...}

POST /app/v1/thread  {"text": "YES"}
request: {..., "created": [{"kind": "staff", "id": "...", "name": "Jon", "ref": "jon"}],
     "words": "Add Jon to your staff: hygienist; email mpakaobed90+test13@gmail.com: their shifts go to their calendar. Cleaning with Jon, Tue 3 Mar 13:00-13:45, Chair 2 (Downtown)", ...}
```

Show `setup` above the options when present (what the business gains). Questions whose `options` are empty, or
the email question, take typed text too. Other replies: "That isn't an email address. What is Jon's email
address? (Or "No email": then they get no calendar invites.)" (asked again), and `status: "cant"` with `message`
"Jon is already on your staff. If this is someone else, use their full name." On its own:

```
POST /app/v1/thread  {"text": "add Jon as a hygienist"}          (then the email question, answered "No email")
request: {"kind": "setup", "status": "ready", "setup": ["Add Jon to your staff: hygienist; no email: they get no calendar invites."],
     "words": "Add Jon to your staff: hygienist; no email: they get no calendar invites. Nobody is emailed.", "emails": [], ...}
POST /app/v1/thread  {"text": "YES"}
request: {"scheduled": false, "created": [{"kind": "staff", "name": "Jon", ...}], "words": "Add Jon to your staff: ...", "emails": [], ...}
```

A role no rule mentions yet is said so ("trainer (new role: no rule mentions it yet)"). On YES, "Nothing was done" when
the staff changed since the preview.

**Changing a staff member** (`kind: "setup"`): a new email, no email, a new name, or a role ("is now a
dentist", "also does exams", "no longer a trainee"). Real previews:

```
"Hana's new email is mpakaobed90+test14@gmail.com"   -> "Change Hana's email to mpakaobed90+test14@gmail.com: their shifts go to that calendar from now; mpakaobed90+test2@gmail.com stops getting them. Nobody is emailed."
"Hana has no email any more" -> "Remove Hana's email: they get no calendar invites from now. Nobody is emailed."
"rename Hana to Hanna"       -> "Rename Hana to Hanna: their calendar and shift titles follow. Nobody is emailed."
"Mia is now a dentist"       -> "Mia's role: hygienist -> dentist. Changes: Tue 3 Mar 13:00 cleaning (Chair 1): Hana instead of Mia. Emails: Hana <mpakaobed90+test2@gmail.com> (shift update); Mia <mpakaobed90+test3@gmail.com> (shift update)."
"Hana also does exams"       -> "Hana's role: hygienist -> hygienist, exams (exams: a new role, no rule mentions it yet). Nobody's work changes. Nobody is emailed."

POST /app/v1/thread  {"text": "YES"}
request: {"scheduled": true, "job_ids": ["..."], "changes": ["Tue 3 Mar 13:00 cleaning (Chair 1): Hana instead of Mia"],
     "emails": [...], "emails_words": "Emails: Hana <mpakaobed90+test2@gmail.com> (shift update); Mia <mpakaobed90+test3@gmail.com> (shift update)."}
```

A new role moves only the work that no longer fits, from now on (work already started stays), with the fewest
changes. When nobody else can take that work, nothing changes and the reply says why: `status: "cant"`, "Mia's
role can't change yet: Every cleaning needs 1 hygienist. Change who does that work first (or a rule), then ask
again." Nothing to change: `cant`, "Nothing to change: Hanna already has that." The ref stays the same on a rename,
so rules keep naming them.

**Services and their hours** (`kind: "setup"`): a new service ("we now offer whitening, 60 minutes, weekdays 9 to
12, in Chair 1 and 2, done by a hygienist"), or a change to one: its length, days, hours or rooms ("cleanings are
now 30 minutes", "we also take cleanings on Saturdays", "no more cleanings on Tuesdays", "exams now run
10:00-10:45", "whitening in either chair now"). A name the business has is a change; a new name is a new service.
What a new service is missing is asked, each question with options (typed text works too):

```
POST /app/v1/thread  {"text": "add a new service: whitening"}
request: {"kind": "setup", "status": "needs_answers", "questions": [
      {"id": "q1", "about": "whitening", "question": "How long is one whitening?", "options": ["30 minutes", "45 minutes", "60 minutes"]},
      {"id": "q2", "about": "whitening", "question": "When can a whitening be booked? (days and hours, e.g. Mon-Fri 09:00-17:00)", "options": ["Mon-Fri 13:00-17:00"]},
      {"id": "q3", "about": "whitening", "question": "Where is a whitening done?", "options": ["Chair 1", "Chair 2", "Any of them"]},
      {"id": "q4", "about": "whitening", "question": "Who does a whitening?", "options": ["dentist", "hygienist", "Anyone"]}]}

POST /app/v1/thread  {"text": "an hour"}          (one question at a time, each with its options as buttons)
POST /app/v1/thread  {"text": "Tue-Thu 2pm-6pm"}
POST /app/v1/thread  {"text": "Chair 2"}
POST /app/v1/thread  {"text": "Anyone"}
request: {"kind": "setup", "status": "ready",
     "setup": ["Add a new service: whitening, bookable Tue-Thu 14:00-18:00, 60 min, in Chair 2, done by anyone on your staff."],
     "words": "Add a new service: whitening, bookable Tue-Thu 14:00-18:00, 60 min, in Chair 2, done by anyone on your staff. Nobody is emailed.", "emails": []}
```

"Done by a hygienist" adds the rule "Every whitening needs 1 hygienist" on Confirm (a role nobody has yet is said:
"Nobody on your staff is a nurse yet: a whitening can't be booked until someone is."). The new service can be
booked at once. Real previews of changes:

```
"cleanings are now 30 minutes"   -> "Cleaning hours: Mon-Fri 13:00-17:00, 45 min, in Chair 1, Chair 2 -> Mon-Fri 13:00-17:00, 30 min, in Chair 1, Chair 2. Booked cleanings keep their length; new ones take 30 min. Nobody is emailed."
"no more cleanings on Tuesdays"  -> "Cleaning hours: Mon-Fri 13:00-17:00, 30 min, in Chair 1, Chair 2 -> Mon, Wed, Thu, Fri 13:00-17:00, 30 min, in Chair 1, Chair 2. Already booked outside the new hours (they stay as booked): Anna Test's Tue 3 Mar 13:00 cleaning. Nobody is emailed."
"exams now run 10:00-10:45" (fixed hours, a week with bookings)
                                 -> "Exam hours: Mon-Fri 09:00-09:45 in Chair 1 (fixed: every week) -> Mon-Fri 10:00-10:45 in Chair 1 (fixed: every week). From the week of Mon 2 Mar (the week already running keeps its hours): changes: Mon 2 Mar 10:00 exam (Chair 1): now Dr. Lee; ... Nobody is emailed."
"exams now run 10:00-10:45" (a week with no bookings)
                                 -> "... From the week of Mon 2 Mar (the week already running keeps its hours): 1 week without bookings rebuilt quietly; nobody's booked work changes. Nobody is emailed."
```

Bookable hours (where customers are placed) change only future placing: bookings already made stay where they
are, and those now outside the hours are listed. Fixed hours (slots that run every week) are applied on Confirm to
the published weeks starting after today, as "Apply to future weeks" does: weeks with bookings are repaired
exactly as previewed (the staff whose shifts change are emailed, listed in `emails`), weeks without bookings are
rebuilt quietly in the background (`GET /app/v1/future` shows `applying` until done). A week that can't take the
new hours: `cant`, "Exam's new hours can't work the week of Mon 9 Mar: <the facts>. It clashes with: <the rules>.
Fixes: <each tested by the solver>." (as for rules below) Other `cant` replies: "Nothing to change: cleaning already has that.", "That would leave cleaning
with no days: removing a service or its hours altogether isn't possible in chat yet." Rooms the words don't name
clearly are asked ("Where is a cleaning done?"); with several hours for one service and a change of when or where,
"Which cleaning hours?" lists them plus "All of them". On YES, "Nothing was done" when the hours (or the rules) changed
since the preview.

**Rules** (`kind: "setup"`, a `rules` change): a standing rule, a change to one, or dropping one, in plain words
("Hana doesn't work Tuesdays", "Dr. Lee now works Fridays too", "nobody works more than 2 Saturdays a month",
"drop the Saturday limit"). The rules translator (the same one as `POST /app/v1/rules/describe`) writes the rules
against the current ones; its questions are asked in the thread and answered there as usual. Who does a
service is said the same way as its hours: "cleanings are now done by dentists" replaces the service's own "needs a
<role>" rules ("anyone can do cleanings": they are removed). The preview lists the rules added and removed in the
rules screen's words, then what that does to the published weeks starting after today, exactly as for fixed hours
above (weeks with bookings repaired as previewed, staff told; the others rebuilt quietly; the week already running
keeps its rules). One chat request counts once toward the daily limit, translator included. Real previews:

```
"cleanings are now done by dentists" (Anna's Tue 3 Mar 13:00 cleaning is booked with Mia)
  -> "Remove the rule "Every cleaning needs 1 hygienist". Add the rule "Every cleaning needs 1 dentist". From the week of Mon 2 Mar (the week already running keeps its rules): changes: Tue 3 Mar 13:00 cleaning (Chair 1): Dr. Lee instead of Mia. Emails: Mia <...> (shift update)."
"Mia doesn't work Tuesdays"
  -> "Add the rule "Mia works only Mon, Wed, Thu, Fri, Sat, Sun". From the week of Mon 2 Mar (...): changes: Tue 3 Mar 13:00 cleaning (Chair 1): Hana instead of Mia. Emails: Hana <...> (shift update); Mia <...> (shift update)."
"limit Saturdays" -> question "How many Saturdays a month at most?" ["1", "2"]; answered "2"
  -> "Add the rule "At most 2 Sats per month for each person". From the week of Mon 2 Mar (...): 1 week without bookings rebuilt quietly; nobody's booked work changes. Nobody is emailed."
"anyone can do cleanings"
  -> "Remove the rule "Every cleaning needs 1 dentist". From the week of Mon 2 Mar (...): nobody's booked work changes. Nobody is emailed."
```

The customer is never emailed for a rule change: their time and place stay. A rule a booked week can't hold is
`cant`, with the real reason and fixes the solver has tested (the repair's `conflicts.reasons`, `staffing` and
`suggestions`; a suggestion to drop the very rule being added is left out, and one that puts back a rule
as it is now is worded "keep <rule> as it is (don't add this change)"):

```
"every cleaning needs two hygienists" (one hygienist; a cleaning booked)
  -> "Every cleaning needs 2 hygienists can't work the week of Mon 2 Mar: only Hana is a hygienist. Fixes: add a hygienist, or keep "Every cleaning needs 1 hygienist" as it is (don't add this change)."
"Hana doesn't work Tuesdays" (she is the only hygienist; a Tuesday cleaning booked)
  -> ""Hana works only Mon, Wed, Thu, Fri" and "Every cleaning needs 1 hygienist" can't all hold in the week of Mon 2 Mar: only Hana is a hygienist. Fixes: add a hygienist, change "Hana works only Mon, Wed, Thu, Fri" to "Hana works only Mon-Fri", or drop "Every cleaning needs 1 hygienist"."
"Hana doesn't work Tuesdays" (she already "works only Mon-Fri")
  -> "... Fixes: add a hygienist, keep "Hana works only Mon-Fri" as it is (don't add this change), or drop "Every cleaning needs 1 hygienist"."
"cleanings are now done by nurses" (nobody is a nurse)
  -> "Nobody on your staff is a nurse yet: add one first (e.g. "add Jo as a nurse"), then ask again."
```

Other `cant` replies: "Nothing to change: your rules already say that.", "Nothing to change: cleaning is already
done by a dentist.", and what the rule blocks can't express ("Nothing to change: Cognex can't keep this as a rule
(...)"). On YES, "Nothing was done" when the rules changed
since the preview.

### Resources, customers and removals in chat

Everything on the setup screens works in chat too, previewed the same way (one preview, then YES; "Nothing was done"
when the item changed since the preview):

| said | preview (real replies from the tests) |
|---|---|
| "add chair 2 at Downtown" | "Add Chair 2 (chair, Downtown). No service uses Chair 2 yet (say e.g. "cleanings also in Chair 2"). Nobody is emailed." The kind comes from the words or the name; the place is asked when the business has several. |
| "rename Chair 1 to Front Chair" | "Rename Chair 1 to Front Chair: its calendar follows. Nobody is emailed." (a new kind or place too; a place change is refused while a rule names places, with those rules) |
| "Anna Test's new email is ...+test20@..." | "Change Anna Test's email from ...+test10@... to ...+test20@.... Their upcoming booking (Anna Test's Tue 3 Mar 13:00 cleaning) goes to ...+test20@... as an invitation; ...+test10@... gets a cancellation." Every booking of theirs, their waiting-list entries and "same hygienist" follow. A new name emails nobody. |
| "Mia has left" | "Mia leaves your staff: no more shifts for them (their past work stays on record). Their work from now on: Tue 3 Mar 13:00 cleaning (Chair 1): Hana instead of Mia. Emails: Hana ... (shift update); Mia ... (shift update)." Rules naming them are dropped (a list they are in keeps the others); they stay out of the weeks already published. |
| the last hygienist leaving | "Every cleaning needs 1 hygienist can't hold without Hana the week of Mon 2 Mar: no hygienist is free then (Hana and Mia are out). Fixes: add a hygienist, or drop it." |
| "we sold Chair 2" | "Remove Chair 2. It is no longer used for cleaning. Nobody is emailed." Its fixed hours end and rules naming it are dropped, previewed like changed hours. With upcoming bookings: "Chair 1 can't be removed yet: it has upcoming bookings (Anna Test's Tue 3 Mar 13:00 cleaning). Move them first (e.g. "move Anna Test's cleaning to another day"), then ask again." |
| "we no longer offer cleanings" | "Stop offering cleaning: it can't be booked any more. Remove the rule "Every cleaning needs 1 hygienist". Already booked (they stay as booked): Anna Test's Tue 3 Mar 13:00 cleaning. ..." |

A customer isn't removed in chat (their bookings and history stay theirs).

### The thread (one conversation)

The chat as one conversation, read the way a text thread is read. It is the only chat: everything above works
through it, with the same checks, previews and confirms.

```
POST /app/v1/thread  {"text": "book Anna Test for a cleaning on Tuesday afternoon"}
200 {"messages": [{"id": "...", "seq": 41, "role": "owner", "text": "book Anna Test ...", "buttons": [], "open": false, ...},
                  {"id": "...", "seq": 42, "role": "cognex", "open": true, "proposal_id": "...",
                   "text": "Book Anna Test for a cleaning: Cleaning with Hana, Tue 3 Mar 13:00-13:45, Chair 1 (Downtown). Emails: ...
Other times: 2) ...; 3) ...",
                   "buttons": [{"label": "Yes", "reply": "YES"}, {"label": "Cleaning with Hana, Tue 3 Mar 13:45-14:30, ...", "reply": "2"}, ..., {"label": "No", "reply": "NO"}]}],
     "request": {...the request's view, as in the examples above...}}
GET    /app/v1/thread?limit=50[&before=<seq>]   -> {"messages": [... oldest first], "next_before": <seq> | null}
DELETE /app/v1/thread                           -> {"deleted": N, "requests": M}   (the messages, and the requests behind them)
```

A button sends its `reply` as the next message. Every Cognex message also has `sms`: the same message as a text
message (SMS comes later), at most 320 characters: who is emailed as a count ("2 emailed"), no addresses, a time
without its end, the choices numbered and the replies named; the replies work exactly as typed. Real ones from the
tests:

```
"Book Ben Test for a cleaning: Cleaning with Hana, Tue 3 Mar 13:00, Chair 1. 2 emailed.
2) Cleaning with Hana, Tue 3 Mar 13:45, Chair 1
3) Cleaning with Hana, Tue 3 Mar 14:30, Chair 1
Reply YES, 2/3 or NO"
"Anna Test declined Tue 3 Mar 13:00 cleaning. Free it (Anna Test isn't emailed) and offer it to Ben Test?
Reply YES or NO"
"Yes to which?
1) Cara Test declined Wed 4 Mar
2) Anna Test declined Tue 3 Mar
Reply 1-2"
```

What the owner writes is one of:

- **A short reply to the open message** (the one with `open: true`), read without the model and not counted toward
  the daily limit: `YES` (also ok, sure, confirm...) does what it proposes, `NO` drops it ("OK, nothing changed."),
  `2`/`3` takes that other time, a number answers a question with that option. An absence whose appointments need
  a new time asks for each one: "Anna Test's cleaning on Tue 3 Mar 13:00 can't stay as it is (no hygienist free).
  Choose: 1) ... 2) ... 3) ... 4) Cancel it".
- **A continuation** of the open request: its question answered in words, or a change ("actually make it 4pm",
  "no, Friday", "with Jon instead"). The same request is worked out again; nobody is emailed until YES.
- **A new request**, read with the conversation so far (the last 10 messages of the last 24 hours, and what each
  reply was about): "move her to Thursday" after Anna's booking moves Anna's appointment; "actually make it 4pm"
  right after "Done." moves that booking (the customer gets one update); "book her again, same time next week".
  "her", "it", "that one" point only at what the thread talked about; otherwise: "Who do you mean?".

Real thread from the tests: "book Anna Test for a cleaning on Tuesday afternoon" -> "Book Anna Test for a cleaning:
Cleaning with Hana, Tue 3 Mar 13:00-13:45 ..."; "actually make it 4pm" -> "... Tue 3 Mar 16:00-16:45 ..."; "YES" ->
"Done. Cleaning with Hana, Tue 3 Mar 16:00-16:45, Chair 1 (Downtown) Emails: ..."; "move her to Thursday" -> "Move
Anna Test's cleaning on Tue 3 Mar 16:00 to Cleaning with Hana, Thu 5 Mar 13:00-13:45 ..."; "2" -> "Done. ... Thu 5 Mar
13:45-14:30 ...". The model sees a customer's email only when the owner wrote it (Cognex's own messages are shown
to it with addresses removed).

**Cognex writes first.** Every item of `GET /needs-you` is posted into the thread once, as a Cognex message with its
buttons (on `GET /thread`, at most every 30 s, and from the minute loop for owners who use the thread; a push
notification posts at once). A reply goes through the item's own action, so the screens and the thread always agree;
an item handled elsewhere (or no longer true) stops waiting here, and one that comes back later is posted again.

| item | message | replies |
|---|---|---|
| a customer declined / you cancelled (waiting list, ask first) | "Anna Test declined Tue 3 Mar 13:00-13:45 cleaning. Free it (Anna Test isn't emailed) and offer it to Ben Test?" | YES = `/actions/{id}/confirm` ("Done. Freed ... Offered ... to Ben Test (reply by ...)"), NO = dismiss |
| a staff member declined a shift (rework, ask first) | "Hana declined their Tue 3 Mar 13:00-13:45 shift ..." | YES, then each appointment needing a new time: 1-3 or Cancel it, NO |
| an edit in Google Calendar that breaks a rule | "... 1) Keep it there 2) Put it back" | 1, 2, NO |
| tell the customer about your edit? | "Tell Anna Test their cleaning ... ?" | Send (YES), They know (NO) |
| a week that couldn't be scheduled | "The week of Monday 9 Mar couldn't be scheduled: Every exam needs 1 dentist (Mon 9 Mar 09:00 has 2 exams at once, needing 2 dentists; there is only 1). Fixes: 1) add a dentist 2) drop "Every exam needs 1 dentist"" | a number: a rule fix is previewed like a rule asked for in chat (YES saves it, then the missing weeks are scheduled at once); "add a dentist" asks who |
| published weeks following old rules or hours | "2 published weeks still follow your old hours. Bring them up to date? ..." | YES = `/future/apply`, NO |
| a booking kept where you put it, unstaffed | "... Try to staff it now?" | YES = `/appointments/{id}/staff`, NO |
| reconnect Google | the words, with a `{"label": "Reconnect Google", "link": "/app/v1/auth/google/start"}` button | - |
| a failed update, today's limit used, slots left open | the words | - |

Several items can wait at once (`open: true`); the owner's own request waits beside them. **A short reply answers
only the newest Cognex message, and only when nothing else arrived beside it since the owner last wrote.** Otherwise
it is never applied to an older message; Cognex asks: "Yes to which? 1) Cara Test declined Wed 4 Mar ... 2) Anna Test
declined Tue 3 Mar ...", and the number decides. A calendar update in progress keeps the item waiting ("reply YES
again in a moment").

### Keeping and deleting the conversation

The thread (its messages, and the requests behind them: text, questions and answers, the latest reply) is kept
until the owner deletes it (`DELETE /app/v1/thread`) or their account; nothing is deleted by itself. A request can be
confirmed for a day after it was made. `DELETE /app/v1/thread` deletes every message and every request behind them,
so none can be confirmed any more; what needs the owner is posted again on the next `GET /thread`.

What the model reads: the business's types, staff, resources, known customers by name (a customer's email only
when the owner's own words contain it), upcoming appointments, and the text. Nothing else is sent anywhere.

### Texting Breachs (the same thread by SMS)

The owner can also text Breachs. It is the same conversation: a text is a message in the thread (shown with
`"via": "sms"`), read exactly like one typed in the app, and Breachs's reply is texted back in its short form (the
`sms` field). What Breachs writes first (needs-you items) is texted too. Replies to messages typed in the app stay in
the app.

A settings screen links the owner's mobile:

```
GET    /app/v1/phone                 -> {"phone": "+14155550100" | null, "verified": bool, "opted_out": bool,
                                         "code_pending": bool, "breachs_number": "+1...", "texts_today": {"sent", "limit", "day"}}
PUT    /app/v1/phone {"phone": "+1 415 555 0100"}   -> the same, plus "code_sent": true, "expires_in": 600
POST   /app/v1/phone/verify {"code": "123456"}      -> the same, "verified": true
DELETE /app/v1/phone                 -> {"unlinked": true}
```

1. The owner types their mobile (with its country code; a US/Canada business may leave out +1). Breachs texts it a
   6-digit code (valid 10 minutes, 5 tries, 5 codes a day, one every 30 seconds).
2. The owner types the code; the phone is linked and gets a "this phone is linked" text. Show `breachs_number`: the
   number to text.

Errors: `bad_phone` (400, write it with its country code), `phone_taken` (409, linked to another account),
`phone_opted_out` (409, that phone texted STOP: text START to `breachs_number` first), `too_many_codes` / `wait` /
`too_many_tries` (429), `bad_code` / `code_expired` / `no_code` (400), `sms_limit` (429), `sms_failed` (502),
`sms_not_configured` (503: texting is not set up on this server; hide the screen).

By text: YES / NO / a number answer like the buttons; DETAILS gives the full preview. STOP (or CANCEL, END, QUIT,
UNSUBSCRIBE) stops every text until START; HELP says who we are. `opted_out` shows it: say "You texted STOP. Text
START to <breachs_number> to turn texts back on." Texts per day are limited (`texts_today`); the last one says so, and
the conversation keeps working in the app.

## 7. Absences

Staff away and resources unavailable, from today on (`kind`: `staff` or `resource`; `name` is what the owner
calls it; `person` is the same name, kept for older screens):

```
GET /app/v1/absences
200 {"absences": [{"id": "absence-mia-20260303T0000", "kind": "staff", "name": "Mia", "person": "Mia",
                   "from": "2026-03-03T00:00", "to": "2026-03-04T00:00",
                   "words": "Mia is out Tue 3 Mar 00:00 to Wed 4 Mar 00:00", "left_open": []},
                  {"id": "absence-res-chair-1-20260303T0000", "kind": "resource", "name": "Chair 1", "person": "Chair 1",
                   "from": "2026-03-03T00:00", "to": "2026-03-04T00:00",
                   "words": "Chair 1 is unavailable Tue 3 Mar 00:00 to Wed 4 Mar 00:00", "left_open": ["Tue 3 Mar 09:00 exam"]}]}

DELETE /app/v1/absences/absence-mia-20260303T0000          (they are back, or it is usable again)
200 {"scheduled": true, "job_id": "dd374b12-...", "changes": [], "removed": "absence-mia-20260303T0000",
     "reopened": 0, "emails": [], "emails_words": "Nobody is emailed."}
```

`left_open` lists the slots of the hours left open because of the absence (e.g. `["Fri 18 Dec 10:00 cleaning"]`);
removing the absence brings them back (`reopened`), staffed. Nobody is moved back automatically.

## 8. Needs you

The owner's to-do list. Show it on the home screen (empty list: nothing to do). Each item has a `kind`, `words` to
show, and what to do about it.

```
GET /app/v1/needs-you
200 {"items": [
  {"kind": "reconnect_google", "words": "Reconnect Google: Cognex can't write your calendars until you sign in with Google again.",
   "action": {"method": "GET", "path": "/app/v1/auth/google/start"}},
  {"kind": "week_not_scheduled", "from": "2026-03-09", "to": "2026-03-15",
   "words": "The week of Monday 9 Mar couldn't be scheduled: Every exam needs 1 dentist; ...",
   "action": "change a rule or your hours; it is tried again every hour"},
  {"kind": "future_weeks_outdated", "weeks": [{"from": "2026-03-02", "to": "2026-03-08"}, ...],
   "words": "2 published weeks still follow your old hours.", "action": {"method": "POST", "path": "/app/v1/future/apply"}},
  {"kind": "left_open", "absence_id": "absence-jon-20261218T0000",
   "words": "Fri 18 Dec 10:00 cleaning is left open (Jon is out)."},
  {"kind": "publish_failed", "words": "The last calendar update failed: ...", "job_id": "..."},
  {"kind": "ai_limit", "words": "Today's 100 plain-English requests are used; they come back tomorrow. Replies like YES, NO or 1-3 still work."},
  ... and the automation items below]}
```

Automation items (section 11) are `automation_proposed`: one action waiting for the owner, with
`action.confirm` / `action.dismiss`. What the buttons say depends on the item:

| The item has | Buttons (from `buttons` when given, else suggested) | Confirm sends |
|---|---|---|
| nothing extra (waiting list, ask mode) | "Yes" / "No" | `POST .../confirm` (no body) |
| `buttons: {"confirm": "Send", "dismiss": "They know"}` (tell the customer) | use those labels | `POST .../confirm` (no body) |
| `choices: ["keep", "put_back"]` (an edit in Google Calendar that breaks a rule) | "Keep it there" / "Put it back" | `{"choice": "keep"}` or `{"choice": "put_back"}` |
| `uncovered: [...]` (staff rework: a booking needs a new time) | one picker per booking, then "Confirm" | `{"choices": {"u1": 0}}` (0-2 or `"cancel"`) |

```
{"kind": "automation_proposed", "action_id": "b651bcdb-...",
 "words": "Anna Test declined Tue 3 Mar 13:00-13:45 cleaning. Free it (Anna Test isn't emailed) and offer it to Ben Test, Cara Test?",
 "action": {"confirm": {"method": "POST", "path": "/app/v1/actions/b651bcdb-.../confirm"},
            "dismiss": {"method": "POST", "path": "/app/v1/actions/b651bcdb-.../dismiss"}}}

{"kind": "automation_proposed", "action_id": "dc0810b6-...",
 "words": "Tell Cara Test their cleaning on Wed 4 Mar 13:00-13:45 is cancelled? You deleted it in Google Calendar; Google asked you whether to email them, and Cognex can't see what you chose. Send: they get the cancellation.",
 "action": {"confirm": {...}, "dismiss": {...}}, "buttons": {"confirm": "Send", "dismiss": "They know"}}

{"kind": "automation_proposed", "action_id": "a0ccc071-...",
 "words": "You moved Anna Test's cleaning from Tue 3 Mar 13:00-13:45 to Tue 3 Mar 15:00-15:45 in Google Calendar, but this doesn't fit the rules: Chair 1 would have two bookings at once: Ben Test's cleaning (Tue 3 Mar 15:00) and Anna Test's cleaning (Tue 3 Mar 15:00). Keep it there (it stays unstaffed until you change something), or put it back?",
 "action": {"confirm": {...}, "dismiss": {...}}, "choices": ["keep", "put_back"]}

{"kind": "automation_proposed", "action_id": "265bd853-...",
 "words": "Hana declined their Tue 3 Mar 13:00-13:45 shift in their calendar. Hana is out Tuesday 3 Mar (13:00-13:45). Can't be covered: Anna Test's cleaning on Tue 3 Mar 13:00 (no hygienist free); new time: Cleaning with Hana, Tue 3 Mar 13:45-14:30, Chair 1 (Downtown). Emails: Anna Test <mpakaobed90+test10@gmail.com> (update: new time); Hana <mpakaobed90+test2@gmail.com> (shift update). An appointment would need a new time: you choose it.",
 "action": {"confirm": {...}, "dismiss": {...}},
 "uncovered": [{"ref": "u1", "why": "no hygienist free", "words": "Anna Test's cleaning on Tue 3 Mar 13:00",
                "options": [{"start": "2026-03-03T13:45", "end": "2026-03-03T14:30", "room": "Chair 1", "staff": ["Hana"],
                             "words": "Cleaning with Hana, Tue 3 Mar 13:45-14:30, Chair 1 (Downtown)",
                             "emails": [{"name": "Anna Test", "what": "update: new time", "email": "mpakaobed90+test10@gmail.com"},
                                        {"name": "Hana", "what": "shift update", "email": "mpakaobed90+test2@gmail.com"}], ...},
                            {"start": "2026-03-03T14:30", "end": "2026-03-03T15:15", ...}]}]}
```

A booking kept where the owner put it, with nobody on it yet, has its own item with a one-tap "Staff it":

```
{"kind": "kept_unstaffed", "appointment_id": "60da380b-...",
 "words": "Anna Test's Tue 3 Mar 15:00 cleaning is where you put it, but nobody is staffed on it: it can be once a rule, your hours or your staff change (tell me what to change).",
 "action": {"method": "POST", "path": "/app/v1/appointments/60da380b-.../staff"}}
```

## 9. Weeks ahead (rolling horizon) and applying changes to future weeks

The server keeps the business published `horizon_weeks` ahead (default 8), quietly, after its first publish.

```
GET /app/v1/future
200 {"horizon_weeks": 8, "applying": false,
     "weeks": [{"schedule_id": "d1e41ac3-...", "from": "2026-03-02", "to": "2026-03-08", "starts_after_today": true,
                "up_to_date": true, "follows_old": [], "bookings": true}, ...],
     "tried": [{"from": "2026-03-09", "to": "2026-03-15", "status": "built", "words": [], "updated_at": "..."}, ...]}

POST /app/v1/future/apply          (after a change of rules or hours: "Apply to future weeks")
202 {"started": true}
```

Poll `GET /app/v1/future` until `applying` is false; `tried` says what happened to each week (`built`, or
`conflict` with `words`). Weeks without bookings are rebuilt quietly; weeks with bookings are repaired with the
fewest changes (the staff whose shifts change are emailed).

## 10. Appointments by hand (optional screens)

- `GET /app/v1/appointments?from=2026-03-02&to=2026-03-08`: booked appointments with their `staff`.
- `POST /app/v1/appointments/place {"type": "cleaning", "window": {"from": "2026-03-03", "to": "2026-03-03"},
  "customers": [{"email": "...", "name": "..."}], "preferred_staff_id": "..."}` -> `{proposal_id, status: "fits",
  options: [...]}` or `{status: "nothing_fits", why: [...]}`; then `POST /app/v1/appointments/place/{proposal_id}/confirm
  {"option": 0}`.
- `POST /app/v1/appointments` (a given time), `PATCH /app/v1/appointments/{id}` (move), `DELETE
  /app/v1/appointments/{id}` (cancel).
- `POST /app/v1/appointments/{id}/staff`: "Staff it" for a booking kept where the owner put it (section 11).
- An owner cancel (here or in chat) is offered to the waiting list when that rule is on (section 11).

## 11. Automations: what Cognex does by itself

Cognex watches the calendars it created. Three things can happen without the owner opening the app:

- **Waiting list:** a customer declines their invite, or the owner cancels a booking. The slot is offered to people
  on the waiting list.
- **Staff rework:** a staff member declines one of their shifts. Their work is handed to others.
- **Edits in Google Calendar:** the owner moves or deletes one of our events by hand. Cognex reads the change and
  follows it, or asks.

The waiting list and staff rework each have a mode: `off`, `ask` (each time, an item in needs-you to confirm or
dismiss) or `auto`. The owner's own edits are always read (they have no mode). Whatever happens is in one log
(`/actions`), with who was emailed and an undo where it makes sense.

### On/off/ask-first

```
GET /app/v1/automations
200 {"automations": [
  {"rule": "waitlist", "mode": "off", "batch": 1, "reply_minutes": 120,
   "words": "Waiting list: off. A declined or cancelled booking is left as it is."},
  {"rule": "rework", "mode": "off", "move_customers": false,
   "words": "Staff rework: off. Nothing changes when a staff member declines a shift in their calendar; tell me in chat if someone is out."}]}

PUT /app/v1/automations/waitlist {"mode": "ask", "batch": 2, "reply_minutes": 60}
200 {"rule": "waitlist", "mode": "ask", "batch": 2, "reply_minutes": 60,
     "words": "Waiting list: when a customer declines or you cancel a booking, I ask you first, then offer the slot to the first 2 people on the waiting list who fit it (1 hour to reply, 30 minutes when it's less than 3 hours away). First yes gets it."}

PUT /app/v1/automations/rework {"mode": "auto", "move_customers": false}
200 {"rule": "rework", "mode": "auto", "move_customers": false,
     "words": "Staff rework: when a staff member declines a shift in their calendar, I hand their work to others right away (the staff whose shifts change are told); an appointment that would need a new time is left to you."}
```

Every field is optional in a PUT (only what is sent changes). Show `words` under the switch: it says exactly what
the rule will do.

- Waiting list: `batch` 1-3 (how many people are offered a slot at once; the first Yes gets it), `reply_minutes`
  15-1440 (30 minutes when the slot is under 3 hours away; never past its start).
- Rework: `move_customers` false (default: a booking that would need a new time is asked in needs-you) or true (it
  takes the first new time, and the customer is told).

### The waiting list

```
POST /app/v1/waitlist {"type": "cleaning", "email": "mpakaobed90+test11@gmail.com", "name": "Ben Test",
                       "days": ["TU"], "from_time": "12:00", "to_time": "17:00"}
201 {"id": "9cb219fd-...", "email": "mpakaobed90+test11@gmail.com", "name": "Ben Test", "type": "cleaning",
     "days": ["TU"], "from_time": "12:00", "to_time": "17:00", "first_day": null, "last_day": null,
     "move_from": null, "status": "waiting", "booked": null, "created_at": "2026-12-16T09:18:48.525213+00:00"}

GET /app/v1/waitlist                                    (waiting or offered, in the order they joined)
200 {"waitlist": [{"id": "9cb219fd-...", "name": "Ben Test", "type": "cleaning", "days": ["TU"], "status": "waiting", ...},
                  {"id": "ccfdeb74-...", "name": "Cara Test", "type": "cleaning", "days": null, "from_time": null,
                   "status": "waiting", ...}]}

DELETE /app/v1/waitlist/ccfdeb74-...
200 {"removed": "ccfdeb74-..."}                         (404 not_found: no such entry waiting)

POST /app/v1/waitlist {"type": "massage", "email": "mpakaobed90+test12@gmail.com", "name": "Cara Test"}
400 {"error": "invalid_input", "message": "'massage' isn't one of your types: cleaning, exam"}
```

Only `type` and `email` are required; `type` must be one the business offers (from its hours or bookings). `days` (`MO`..`SU`), `from_time`/`to_time` (`HH:MM`) and
`first_day`/`last_day` (dates) narrow what fits; left out, any time fits. `move_from` is a booking of theirs they'd
give up for an earlier time: if they get the offer, they are moved, and their old time is offered on (at most 3
offers in a chain). Errors are 400 `invalid_input` with the reason ("to_time must be after from_time", "move_from
must be a booked appointment of this customer"). Offer the type as a picker of the business's types.

What happens: the customer who declined isn't emailed (they know) and their booking is freed; the first `batch`
people who fit get an "Offer: ..." invite in their calendar; the first Yes is booked like any booking (rules
checked, the fewest changes) and the others are told it's gone; No, or no reply in time, moves on to the next
people.

### The log, confirm, dismiss, undo

```
GET /app/v1/actions?limit=50                            (newest first; limit 1-200)
200 {"actions": [
  {"id": "e8e9d5fe-...", "rule": "waitlist", "kind": "book", "status": "done", "undo": true,
   "words": "Cara Test said yes: booked Tue 3 Mar 13:00-13:45 cleaning. Emails: Cara Test <mpakaobed90+test12@gmail.com> (invite); Ben Test <mpakaobed90+test11@gmail.com> (cancellation: taken).",
   "emails": [{"name": "Cara Test", "what": "invite", "email": "mpakaobed90+test12@gmail.com"},
              {"name": "Ben Test", "what": "cancellation: taken", "email": "mpakaobed90+test11@gmail.com"}],
   "data": {...}, "parent_id": "b8f36cc0-...", "undo_of": null, "created_at": "2026-12-16T09:18:48.911325+00:00"},
  {"id": "b8f36cc0-...", "rule": "waitlist", "kind": "offer", "status": "done", "undo": true,
   "words": "Offered Tue 3 Mar 13:00-13:45 cleaning to Ben Test, Cara Test (reply by Sun 1 Mar 09:00). Emails: Ben Test <mpakaobed90+test11@gmail.com> (offer); Cara Test <mpakaobed90+test12@gmail.com> (offer).", ...},
  {"kind": "free_slot", "status": "done", "undo": true,
   "words": "Freed Tue 3 Mar 13:00-13:45 cleaning (Anna Test declined; not emailed).", ...},
  {"kind": "declined", "status": "done", "undo": false,
   "words": "Anna Test declined Tue 3 Mar 13:00-13:45 cleaning. Free it (Anna Test isn't emailed) and offer it to Ben Test, Cara Test?", ...}]}
```

Show `words` for each entry; `undo: true` shows an Undo button. `status` is `proposed` (waiting in needs-you),
`done`, `dismissed`, `undone`, `failed` or `stale` (what it was about changed). `rule` is `waitlist`, `rework` or
`edits`. Steps that followed from one another are linked by `parent_id`.

**Confirm** an item in needs-you (the steps it led to come back in `followed_by`):

```
POST /app/v1/actions/b651bcdb-.../confirm
200 {"action": {"id": "b651bcdb-...", "kind": "declined", "status": "done", ...},
     "followed_by": [
       {"kind": "free_slot", "status": "done", "undo": true,
        "words": "Freed Tue 3 Mar 13:00-13:45 cleaning (Anna Test declined; not emailed).", ...},
       {"kind": "offer", "status": "done", "undo": true,
        "words": "Offered Tue 3 Mar 13:00-13:45 cleaning to Ben Test, Cara Test (reply by Sun 1 Mar 09:00). Emails: Ben Test <mpakaobed90+test11@gmail.com> (offer); Cara Test <mpakaobed90+test12@gmail.com> (offer).", ...}]}

POST /app/v1/actions/b651bcdb-.../confirm               (again)
404 {"error": "not_found", "message": "no such proposal waiting for you"}
```

Other errors: 409 `changed` (what it was about changed since; nothing was done), 400 `choose` (a choice is
missing, see below).

**Dismiss** ("No", "They know"): nothing is done, nobody is emailed.

```
POST /app/v1/actions/9dedde4d-.../dismiss
200 {"action": {"id": "9dedde4d-...", "rule": "waitlist", "kind": "cancelled", "status": "dismissed",
                "words": "You cancelled Wed 4 Mar 13:00-13:45 cleaning: offer it to Ben Test?", ...}}
```

When the owner cancels and nobody on the waiting list fits, there is nothing to ask: the log notes it (`status`
`done`, no buttons) and needs-you stays empty.

```
{"id": "7e0d2f88-...", "rule": "waitlist", "kind": "cancelled", "status": "done", "undo": false, "emails": [],
 "words": "You cancelled Tue 3 Mar 13:00-13:45 cleaning. Nobody on the waiting list fits it.", ...}
```

A customer's decline with nobody fitting is still asked (freeing their booking is the owner's call): "Cara Test
declined Wed 4 Mar 13:00-13:45 cleaning. Free it (Cara Test isn't emailed)? Nobody on the waiting list fits it
now."

**Undo**: show the preview first. Emails already sent can't be unsent, so undoing sends the correction, and the
preview says to whom.

```
GET /app/v1/actions/e8e9d5fe-.../undo
200 {"can": true, "why": null,
     "words": "Cancels Cara Test's Tue 3 Mar 13:00 booking; Cara Test goes back on the waiting list; the slot isn't offered again. Emails: Cara Test <mpakaobed90+test12@gmail.com> (cancellation).",
     "emails": [{"email": "mpakaobed90+test12@gmail.com", "name": "Cara Test", "what": "cancellation"}]}

POST /app/v1/actions/e8e9d5fe-.../undo
200 {"undone": {"id": "e8e9d5fe-...", "kind": "book", "status": "undone", ...},
     "undo": {"id": "8523f633-...", "kind": "undo", "status": "done", "undo_of": "e8e9d5fe-...",
              "words": "Undone: Cancels Cara Test's Tue 3 Mar 13:00 booking; Cara Test goes back on the waiting list; the slot isn't offered again. Emails: Cara Test <mpakaobed90+test12@gmail.com> (cancellation).", ...}}

GET /app/v1/actions/b8f36cc0-.../undo                   (the offer, while the booking it led to stands)
200 {"can": false, "why": "Cara Test took Tue 3 Mar 13:00; undo that booking first",
     "words": "Can't undo: Cara Test took Tue 3 Mar 13:00; undo that booking first.", "emails": []}
POST /app/v1/actions/b8f36cc0-.../undo
409 {"error": "cant_undo", "message": "Can't undo: Cara Test took Tue 3 Mar 13:00; undo that booking first."}
```

What can be undone: `free_slot`, `offer`, `book` (waiting list) and `rework`. Undoing a `rework` removes the
absence (as `DELETE /app/v1/absences/{id}` does; nobody is moved back):

```
GET /app/v1/actions/aac44ac0-.../undo
200 {"can": true, "why": null, "emails": [],
     "words": "Hana counts as working again then: the absence is removed, the slots left open come back and are staffed, and nobody is moved back (the fewest changes). The staff whose shifts change are told."}
```

### Staff rework (someone declines a shift)

A staff member who declines one of their shifts in their own calendar is out for it: the same absence as "Hana is
sick" in chat, for that shift's hours. In `auto`, when only staff change, it is done at once; slots of the hours
nobody can take are left open (needs-you lists them). A booking that would need a new time becomes an item in
needs-you with `uncovered` (section 8), unless `move_customers` is true. Confirm it with one choice per booking:

```
POST /app/v1/actions/265bd853-.../confirm {"choices": {"u1": 0}}        (0-2: a new time, or "cancel")
200 {"action": {"kind": "staff_out", "status": "done", ...},
     "followed_by": [{"kind": "rework", "status": "done", "undo": true,
       "words": "Hana is out Tuesday 3 Mar (13:00-13:45). Can't be covered: Anna Test's cleaning on Tue 3 Mar 13:00 (no hygienist free); new time: Cleaning with Hana, Tue 3 Mar 13:45-14:30, Chair 1 (Downtown). Anna Test's cleaning on Tue 3 Mar 13:00: moved to Cleaning with Hana, Tue 3 Mar 13:45-14:30, Chair 1 (Downtown). Emails: Anna Test <mpakaobed90+test10@gmail.com> (update: new time); Hana <mpakaobed90+test2@gmail.com> (shift update).", ...}]}
```

Without a choice: 400 `choose`. It is also posted in the thread, where YES and the numbers work the same way (section 6).

### Edits the owner makes in Google Calendar

Only edits made after Cognex's own last write count; Cognex's own changes never trigger anything.

| The owner, in Google Calendar | Cognex | Log `kind` |
|---|---|---|
| moves a customer's booking to a time that fits the rules | follows it (staff re-assigned, the fewest changes), then asks "Tell ...?" | `hand_move` (done) |
| moves it to a time that breaks a rule | holds it: needs-you, `choices: ["keep", "put_back"]` | `hand_move` (proposed) |
| deletes a customer's booking | cancels it (no other email; the waiting list may offer the slot), then asks "Tell ...?" | `hand_cancel` |
| deletes a staff shift | that person is out for it (as a declined shift, staff rework) | `staff_out`, `rework` |
| moves a staff shift | holds it: confirm puts it back (nobody is emailed) | `hand_shift` |

Real wording from the production test: "You moved Test 24's cleaning from Tue 5 Jan 15:00-15:45 to Tue 5 Jan
16:00-16:45 in Google Calendar: done (it fits the rules). Changes: Tue 5 Jan 16:00 cleaning (Downtown 1): now Jon."
and "You deleted Jon's Mon 4 Jan 10:00-10:45 shift in Google Calendar."

**Keep / Put back** (a held move):

```
POST /app/v1/actions/a0ccc071-.../confirm {}
400 {"error": "choose", "message": "choose \"keep\" (leave it where you put it) or \"put_back\""}

POST /app/v1/actions/a0ccc071-.../confirm {"choice": "keep"}
200 {"action": {"kind": "hand_move", "status": "done", ...},
     "followed_by": [{"kind": "keep", "status": "done",
       "words": "Kept Anna Test's cleaning at Tue 3 Mar 15:00-15:45, where you put it. It has nobody until you change something; then use 'Staff it'.", ...}]}

POST /app/v1/actions/917b56fd-.../confirm {"choice": "put_back"}
200 {"action": {"kind": "hand_move", "status": "done", ...},
     "followed_by": [{"kind": "put_back", "status": "done",
       "words": "Put Cara Test's cleaning back to Thu 5 Mar 13:00-13:45. Emails: Cara Test <mpakaobed90+test12@gmail.com> (update: new time).",
       "emails": [{"name": "Cara Test", "what": "update: new time", "email": "mpakaobed90+test12@gmail.com"}], ...}]}
```

Keep leaves the booking at the owner's time with nobody on it, listed as `kept_unstaffed` (section 8), and is
followed by a "Tell ...?" item too. Put back writes the event back to Cognex's time, and the customer gets the
updated invitation.

**Staff it** (a kept booking, once something changed):

```
POST /app/v1/appointments/60da380b-.../staff
409 {"error": "does_not_fit", "message": "this doesn't fit the rules: Chair 1 would have two bookings at once: Ben Test's cleaning (Tue 3 Mar 15:00) and Anna Test's cleaning (Tue 3 Mar 15:00)"}

(Ben Test's booking cancelled, then again)
POST /app/v1/appointments/60da380b-.../staff
200 {"appointment": {"id": "60da380b-...", "type": "cleaning", "start": "2026-03-03T15:00", "end": "2026-03-03T15:45",
                     "customers": [{"name": "Anna Test", "email": "mpakaobed90+test10@gmail.com"}],
                     "status": "booked", "optional": false, ...},
     "scheduled": true, "schedule_id": "be5df9d5-...", "job_id": "7428b13f-...",
     "changes": ["Tue 3 Mar 15:00 cleaning (Chair 1): now Mia"]}
```

404 `not_found` when the booking isn't a kept, unstaffed one.

**Send / They know** (tell the customer). After every move or delete of a customer's booking that Cognex follows
or keeps, needs-you asks "Tell <customer> about the change?" (`buttons: {"confirm": "Send", "dismiss": "They
know"}`). Google asked the owner whether to email the customer, and nothing tells Cognex what they chose, so a
customer is never left with a wrong time silently.

```
POST /app/v1/actions/c1700755-.../confirm               (Send, a move)
200 {"action": {"kind": "tell", "status": "done", "data": {"what": "update", ...}, ...},
     "followed_by": [{"kind": "told", "status": "done",
       "words": "Told Anna Test. Emails: Anna Test <mpakaobed90+test10@gmail.com> (update: new time).",
       "emails": [{"name": "Anna Test", "what": "update: new time", "email": "mpakaobed90+test10@gmail.com"}], ...}]}

POST /app/v1/actions/dc0810b6-.../confirm               (Send, a delete)
200 {"action": {"kind": "tell", "status": "done", "data": {"what": "cancel", ...}, ...},
     "followed_by": [{"kind": "told", "status": "done",
       "words": "Told Cara Test. Emails: Cara Test <mpakaobed90+test12@gmail.com> (cancellation).", ...}]}

POST /app/v1/actions/b6ad1280-.../dismiss               (They know)
200 {"action": {"kind": "tell", "status": "dismissed", ...}}
```

Send: Google emails the customer the updated invitation (a move) or the cancellation (a delete); both were checked
arriving in a real inbox. 409 `changed` when the booking changed since (nothing is sent).

## Limits

- Plain-English requests (rules describe/answer, thread messages the model reads): 100 per business per day (its own date). `GET /me`
  -> `ai_today`. Over: 429 `ai_limit`.
- Placing searches at most 31 days at once.
