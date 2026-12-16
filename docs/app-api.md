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
     "not_rules": [], "unsupported": [], "warnings": []}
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

## 6. Requests in plain English: chat -> (answer) -> confirm

One box for appointments and absences ("book Anna for a cleaning Tuesday afternoon, same hygienist as last time",
"move Ben's cleaning to Thursday", "cancel Carla's appointment", "Dr. Patel is sick tomorrow", "Room 2 is closed
Thursday", "Van 1 is in the shop Monday", "the X-ray machine is broken Tuesday morning"). An absence can be any staff
member or anything the business has added as a room (a room, chair, car, van, machine, bay...), for whole days or
part of a day.

```
POST /app/v1/chat
{"text": "book Anna Test (mpakaobed90+test10@gmail.com) for a cleaning on Tuesday afternoon"}

200 {"proposal_id": "c4b1c4fd-...", "kind": "add", "status": "ready",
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

Show `words`, then the options as choices (option 0 is the pick; each option has its own `note`, e.g.
"Mia is out, booked with Hana", and its own `emails`). Confirm with the option chosen:

```
POST /app/v1/chat/confirm  {"proposal_id": "c4b1c4fd-...", "option": 0}

201 {"scheduled": true, "schedule_id": "6f5d840c-...", "job_id": "a16921e2-...",
     "changes": ["Tue 3 Mar 13:00 cleaning (chair-1): now Hana"],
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
POST /app/v1/chat  {"text": "book Ben Test for a cleaning on Tuesday afternoon"}
200 {"proposal_id": "22caec47-...", "kind": "add", "status": "needs_answers",
     "questions": [{"id": "q1", "about": "Ben Test",
                    "question": "What is Ben Test's email address? (The invite goes there.)", "options": []}]}

POST /app/v1/chat/answer
{"proposal_id": "22caec47-...", "answers": [{"question_id": "q1", "answer": "mpakaobed90+test11@gmail.com"}]}
200 {"proposal_id": "22caec47-...", "kind": "add", "status": "ready",
     "words": "Book Ben Test for a cleaning: Cleaning with Mia, Tue 3 Mar 13:00-13:45, Chair 2 (Downtown). Emails: Ben Test <...> (invite); Mia <...> (shift update).",
     "options": [...], ...}
```

**An absence nobody can fully cover**: each appointment that can't be covered gets new times (pick + 2), each slot
of the fixed hours that nobody can take can only be left open that day. The owner chooses one per item:

```
POST /app/v1/chat  {"text": "Mia is sick on Tuesday"}

200 {"proposal_id": "8d5d11b2-...", "kind": "absence", "status": "ready",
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
POST /app/v1/chat/confirm  {"proposal_id": "8d5d11b2-..."}
400 {"error": "choose", "message": "for each slot that can't be covered, choose a new time (0-2) or \"cancel\" (an appointment), or \"leave_open\" (a slot of your hours): u1 (Ben Test's cleaning on Tue 3 Mar 13:00)"}

POST /app/v1/chat/confirm  {"proposal_id": "8d5d11b2-...", "choices": {"u1": 0}}
201 {"scheduled": true, "job_id": "6a5f490b-...",
     "changes": ["cleaning moved from Tue 3 Mar 13:00 to Tue 3 Mar 13:45 (chair-1): Hana"],
     "words": "Mia is out Tuesday 3 Mar. ...", "emails": [...], "emails_words": "Emails: Ben Test <...> (update: new time); ..."}
```

**Something the business has is unavailable** (a room, chair, car, machine...): every slot on it in that time
is taken out. The staff on them are freed (they get a shift update), each slot of the fixed hours on it is left open
(`left_open`, no choice needed; it comes back when the absence is removed), and each appointment on it gets new
times (pick + 2, never on that resource then), one choice per appointment as above. A customer is emailed only when
what they see changes: their time, or the place (another chair at the same time and place sends nothing).

```
POST /app/v1/chat  {"text": "Chair 1 is broken on Tuesday"}

200 {"proposal_id": "5e0c2a7d-...", "kind": "absence", "status": "ready",
     "words": "Chair 1 is unavailable Tuesday 3 Mar. Left open: Tue 3 Mar 09:00-09:45 exam (was Dr. Lee). Needs a new time: Anna Test's cleaning on Tue 3 Mar 13:00 (Chair 1 is unavailable); new time: Cleaning with Hana, Tue 3 Mar 13:45-14:30, Chair 2 (Downtown). Emails: Anna Test <...> (update: new time); Hana <...> (shift update).",
     "left_open": ["Tue 3 Mar 09:00-09:45 exam (was Dr. Lee)"],
     "changes": [],
     "uncovered": [{"ref": "u1", "appointment_id": "0b6e3d0c-...", "words": "Anna Test's cleaning on Tue 3 Mar 13:00",
                    "why": "Chair 1 is unavailable", "options": [{"start": "2026-03-03T13:45", "room": "Chair 2", ...}, ...],
                    "cancel_emails": [...]}],
     "emails": [...], "emails_words": "..."}

POST /app/v1/chat/confirm  {"proposal_id": "5e0c2a7d-...", "choices": {"u1": 0}}
201 {"scheduled": true, "job_id": "...", "changes": [...], "words": "Chair 1 is unavailable Tuesday 3 Mar.", "emails": [...], ...}
```

While it lasts, placing never offers that resource then, and booking on it by hand is refused:
`409 {"error": "unavailable", "message": "Chair 1 is unavailable 2026-03-03 00:00 to 2026-03-04 00:00"}`.

Other `status` values: `nothing_fits` (with `why`: e.g. "Saturday 19 Dec is outside cleaning hours (Mon-Fri
15:00-17:00)", "no 45-minute gap on Tuesday 3 Mar 15:00-17:00: Chair 1 is taken 15:00-15:45, 16:00-16:45"),
`not_found` ("Carla Test has no upcoming appointment to cancel."), `cant` (with `words`), `rule`:

```
POST /app/v1/chat  {"text": "Hana never works Fridays"}
200 {"proposal_id": "33dedd72-...", "kind": "rule", "status": "rule", "questions": [],
     "message": "This sounds like a rule for every week, not one appointment: add it on the rules screen."}
```

and `not_understood` (with `message`). Each `chat` and `chat/answer` counts as one plain-English request.

### Chat history

Every request is kept (text, questions and answers, the latest reply) until the owner deletes it or their account.
A request can be confirmed for a day after it was made (`open`).

```
GET /app/v1/chat/history?limit=30            (newest first; next page: &before=<next_before>)
200 {"conversations": [
  {"id": "...", "created_at": "2026-03-01T13:00:02+00:00", "text": "book Ben Test for a cleaning on Tuesday afternoon",
   "answers": [{"question": "What is Ben Test's email address? ...", "answer": "..."}],
   "reply": {"status": "ready", "kind": "add", "words": "Book Ben Test for a cleaning: Cleaning with Hana, Tue 3 Mar 13:00-13:45, ..."},
   "confirmed_at": "2026-03-01T13:00:09+00:00", "open": false}, ...],
 "next_before": null}

DELETE /app/v1/chat/history/{id}   -> {"deleted": 1}      (it can't be confirmed any more)
DELETE /app/v1/chat/history        -> {"deleted": 12}
```

What the model reads: the business's types, staff, resources, known customers by name (a customer's email only
when the owner's own words contain it), upcoming appointments, and the text. Nothing else is sent anywhere.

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

The owner's to-do list. Show it on the home screen (empty list: nothing to do).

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
  {"kind": "left_open", "absence_id": "absence-res-chair-1-20260303T0000",
   "words": "Tue 3 Mar 09:00 exam is left open (Chair 1 is unavailable)."},
  {"kind": "publish_failed", "words": "The last calendar update failed: ...", "job_id": "..."},
  {"kind": "automation_proposed", "action_id": "...",
   "words": "Anna Test declined Tue 3 Mar 13:00-13:45 cleaning. Free it (Anna Test isn't emailed) and offer it to Ben Test?",
   "action": {"confirm": {"method": "POST", "path": "/app/v1/actions/.../confirm"},
              "dismiss": {"method": "POST", "path": "/app/v1/actions/.../dismiss"}}},
  {"kind": "ai_limit", "words": "Today's 100 plain-English requests are used; they come back tomorrow. Everything can still be changed by hand."}]}
```

(The items above are each kind's real wording, gathered from different runs.)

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

## 11. The waiting list (acting on declines and cancels)

When a customer declines their invite in their calendar, or the owner cancels a booking, the slot is offered to
the waiting list: an invite ("Offer: ...") to the first 1-3 people who fit it, in the order they joined. The first
"Yes" gets it (booked like any booking: the rules are checked, the fewest changes); the others are told it's gone.
"No", or no reply in time, goes to the next people. A customer who declined isn't emailed when their booking is
freed (they know). Someone giving up a later booking (`move_from`) is moved, and their old time is offered on, up to
3 offers in a chain.

```
GET /app/v1/automations
200 {"automations": [{"rule": "waitlist", "mode": "off", "batch": 1, "reply_minutes": 120,
                      "words": "Waiting list: off. A declined or cancelled booking is left as it is."}]}

PUT /app/v1/automations/waitlist {"mode": "ask", "batch": 2, "reply_minutes": 60}
200 {"rule": "waitlist", "mode": "ask", "batch": 2, "reply_minutes": 60,
     "words": "Waiting list: when a customer declines or you cancel a booking, I ask you first, then offer the slot to the first 2 people on the waiting list who fit it (1 hour to reply, 30 minutes when it's less than 3 hours away). First yes gets it."}
```

`mode`: `off`, `ask` (each time, a proposal in needs-you: confirm or dismiss; what follows goes on by itself) or
`auto`. `batch` 1-3, `reply_minutes` 15-1440 (30 minutes when the slot is under 3 hours away; never past its start).

```
POST /app/v1/waitlist {"email": "...", "name": "Cara Test", "type": "cleaning", "days": ["TU"],
                       "from_time": "12:00", "to_time": "17:00", "first_day": "2027-01-04", "last_day": null,
                       "move_from": null}
201 {"id": "...", "status": "waiting", ...}
GET /app/v1/waitlist                 -> {"waitlist": [...]}   (waiting or offered, in order)
DELETE /app/v1/waitlist/{id}
```

Everything it does is in the log, newest first, each step with who was emailed and whether it can be undone:

```
GET /app/v1/actions
200 {"actions": [
  {"id": "...", "kind": "book", "status": "done", "undo": true,
   "words": "Cara Test said yes: booked Tue 3 Mar 13:00-13:45 cleaning. Emails: Cara Test <...> (invite); Ben Test <...> (cancellation: taken).",
   "emails": [...], "parent_id": "..."},
  {"kind": "offer", "status": "done", "undo": true,
   "words": "Offered Tue 3 Mar 13:00-13:45 cleaning to Ben Test, Cara Test (reply by Sun 1 Mar 10:00). Emails: Ben Test <...> (offer); Cara Test <...> (offer)."},
  {"kind": "free_slot", "status": "done", "undo": true, "words": "Freed Tue 3 Mar 13:00-13:45 cleaning (Anna Test declined; not emailed)."},
  {"kind": "declined", "status": "done", "undo": false, "words": "Anna Test declined Tue 3 Mar 13:00-13:45 cleaning."}]}

POST /app/v1/actions/{id}/confirm     (a proposal, ask mode)   409 changed: what it was about changed since
POST /app/v1/actions/{id}/dismiss
GET  /app/v1/actions/{id}/undo        -> {"can": true, "words": "Cancels Cara Test's Tue 3 Mar 13:00 booking; Cara Test goes back on the waiting list; the slot isn't offered again. Emails: Cara Test <...> (cancellation).", "emails": [...]}
POST /app/v1/actions/{id}/undo        409 cant_undo: "Can't undo: Cara Test took Tue 3 Mar 13:00; undo that booking first."
```

Show the undo preview's `words` before the owner presses Undo: emails that were sent can't be unsent, so undoing
sends the correction.

### Staff rework (someone declines a shift)

A staff member who declines one of their shifts in their own calendar is out for it: the same absence as "Hana is
sick" in chat, for that shift's hours. Their work goes to others with the fewest changes; slots of the hours nobody
can take are left open (needs-you lists them).

```
PUT /app/v1/automations/rework {"mode": "auto", "move_customers": false}
200 {"rule": "rework", "mode": "auto", "move_customers": false,
     "words": "Staff rework: when a staff member declines a shift in their calendar, I hand their work to others right away (the staff whose shifts change are told); an appointment that would need a new time is left to you."}
```

`auto` acts at once when only staff change. An appointment that would need a new time becomes a proposal in
needs-you (`automation_proposed` with `uncovered`, each with up to 3 `options`, as in chat), unless `move_customers`
is true (then it takes the first new time, and its customer is told). Confirm a proposal with the owner's choices:

```
POST /app/v1/actions/{id}/confirm {"choices": {"u1": 0}}       (0-2: a new time, or "cancel")
```

### Edits the owner makes in Google Calendar

The owner can move or delete our events in their own Google Calendar; the app reads it (only edits made after its
own last write count):

- a customer's booking moved to a time that fits the rules: adopted (staff re-assigned, the fewest changes; the
  customer isn't emailed again: Google asked the owner whether to tell them). Log: `hand_move`.
- moved to a time that breaks a rule: held in needs-you (`automation_proposed`, `choices: ["keep", "put_back"]`):

```
POST /app/v1/actions/{id}/confirm {"choice": "keep"}       (the booking stays where it was put, unstaffed)
POST /app/v1/actions/{id}/confirm {"choice": "put_back"}   (the event goes back to Cognex's time; the customer is told)
```

  A kept booking is listed in needs-you (`kept_unstaffed`) until it can be staffed: `POST
  /app/v1/appointments/{id}/staff` (409 `does_not_fit` with why while it still can't be).
- a customer's booking deleted: cancelled, no other email (`hand_cancel`); the waiting-list rule may offer the slot.
- a staff shift deleted: that person is out for it (the staff rework rule decides, as for a declined shift).
- a staff shift moved: held (`hand_shift`); confirm puts it back (nobody is emailed).

After every move or delete of a customer's booking that Cognex adopts (or keeps), needs-you asks "Tell <customer>
about the change?" (`automation_proposed`, kind of action `tell`, `buttons: {"confirm": "Send", "dismiss": "They
know"}`): Google asked the owner whether to email the customer, and nothing tells Cognex what they chose. Send:
Google emails them the updated invitation (a move) or the cancellation (a delete). Never a customer left with a wrong
time silently.

The log has `staff_out` (the decline) and `rework` (what changed, who was emailed); undoing a `rework` removes the
absence (as `DELETE /app/v1/absences/{id}` does: nobody is moved back). The request also shows in the chat history
with `"source": "calendar"`.

## Limits

- Plain-English requests (rules describe/answer, chat/answer): 100 per business per day (its own date). `GET /me`
  -> `ai_today`. Over: 429 `ai_limit`.
- Placing searches at most 31 days at once.
