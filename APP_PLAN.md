# APP PLAN: the end-user scheduling app (backend)

Status: **approved** (with one Google sign-in for the account and the calendar). Milestones 1-2 live on production (tested on a real Google account). Section 7 (customer appointments) approved; step 1 (Base + A) in progress. The frontend is built separately in Lovable; this plan covers only
the backend it calls. The import engine stays frozen. The Cognex scheduling module (build, repair, free_slots,
translate) is used as it is.

## 0. What the app does

A business owner who is not technical:

1. clicks **Continue with Google**: one Google consent screen creates the account and connects the calendar
   (Outlook later);
3. adds their staff and rooms, and describes the business in plain English;
4. confirms the rules, said back in plain words;
5. gets a schedule written into Google Calendar: **one calendar per staff member and one per room**, and an
   each staff member's calendar has **one event per shift**, with that shift's appointments listed inside it.
   Staff are added to their shift events as guests, but Google sends **no email on each change**
   (`sendUpdates: none`); a daily summary email can come later;
6. changes things by typing ("James is sick today"). That calls repair, and the calendars update;
7. shares a **public booking page**, which uses free_slots;
8. edits an event by hand in Google if they want. Google notifies us, we check the change against the rules,
   and we warn or offer a repair.

**Where it runs:** in the same FastAPI service, in a new package `app/enduser/`, with paths under `/app/v1/...`
and its own Postgres tables. This lets it call the scheduling code directly: no HTTP hop, no API key and no
credits per call. One deploy, and the same staging-first checks.

## 1. Users and businesses: one Google sign-in

**Sign-up and login are "Continue with Google" only.** One Google consent screen both creates the account and
connects the calendar. There is no separate "Connect Google" step.

**How: our backend runs the whole Google sign-in and issues its own session.** The Lovable app doesn't use
Supabase Auth for this. That is the simplest way to get one consent screen:
- Supabase's Google login can ask for extra scopes, but the Google refresh token then reaches the browser, and
  the OAuth client and its Google verification would sit inside Lovable's Supabase project.
- This way, the Google client, its verification, the refresh token and the session are all ours, and the
  refresh token never leaves the backend.

### 1.1 The flow

1. The Lovable "Continue with Google" button is a plain link:
   `https://api.cognex.dev/app/v1/auth/google/start?return_to=<the app's page>&tz=<browser time zone>`
2. The backend checks `return_to` against the allowed frontend origins (`APP_FRONTEND_ORIGINS`). It stores a
   one-time `state` (10 minutes) with a PKCE verifier, `return_to` and `tz`, then redirects to Google with:
   - `scope=openid email profile https://www.googleapis.com/auth/calendar.app.created`
   - `access_type=offline`, `include_granted_scopes=true`, and `prompt=select_account` for returning users
   - PKCE (`code_challenge`, S256)
   - `redirect_uri=https://api.cognex.dev/app/v1/auth/google/callback`
3. The user picks their Google account and approves, all on one screen.
4. Google redirects to our **callback**. The backend:
   - checks `state` (one use, not expired);
   - exchanges the code for tokens (server to server, with the client secret and the PKCE verifier);
   - reads the user from the ID token: `sub`, `email`, `name`. The token comes straight from Google's token
     endpoint over TLS; `iss`, `aud` and `exp` are checked;
   - creates the user and, on first sign-in, their business: one per user, with the time zone from `tz`;
   - **encrypts the refresh token** (AES-GCM with `APP_TOKEN_KEY`, with a key version for rotation) and stores it
     for the business, together with the scopes Google actually granted.
5. **No refresh token** (a returning user whose earlier grant is gone): the backend sends the user through Google
   once more with `prompt=consent`. Returning users with a working connection see only the account picker.
6. The backend redirects to `return_to?login_code=<one-time code>` (2 minutes, single use). The Lovable page
   calls `POST /app/v1/auth/session {login_code}` and gets the **session token**.
   - A one-time code keeps the session token out of URLs and browser history.
7. Every later call sends `Authorization: Bearer <session token>`.
   - The session token is opaque and random. Only its SHA-256 hash is stored.
   - It lasts 30 days from last use, at most 90 days.
   - It is revocable: logout, or deleting the account.
   - The user and their business come from the session. The browser never names them.
8. **Calendar unticked.** Google lets users untick a scope on the consent screen. If the calendar scope wasn't
   granted, the account still works, `GET /app/v1/me` says `calendar: "not_granted"`, and the app shows "Allow
   calendar access", which is the same link again.

### 1.2 Settings (Railway variables)

- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`: the OAuth client, type "Web application"
- `GOOGLE_REDIRECT_URI`: `https://api.cognex.dev/app/v1/auth/google/callback` (staging: its own URL)
- `APP_TOKEN_KEY`: 32 random bytes in base64, to encrypt refresh tokens
- `APP_FRONTEND_ORIGINS`: the Lovable app's origins (preview and production), comma-separated; used for
  `return_to` and CORS

Without these, every `/app/v1` endpoint answers `503 app_not_configured`.

## 2. Google connection

### 2.1 Tokens after sign-in

- Access tokens are fetched from the refresh token when needed and kept in memory only, never stored.
- **Disconnect calendar** (`DELETE /app/v1/google`) revokes the token at Google and deletes it. The calendars
  we created stay in the owner's Google account. Signing in again reconnects.
- **When the token stops working** (`invalid_grant`: access revoked, 6 months unused, or a Testing app's 7-day
  limit), the connection is marked `needs_reconnect`. The app shows "Reconnect Google", which is the sign-in link
  again.
- Google keeps at most 100 refresh tokens per account per client, and creating one beyond that silently voids
  the oldest. Because sign-in reuses the stored token (`prompt=select_account`), we only mint a new one when we
  have none.

### 2.2 Scopes (the narrowest that work)

| Scope | Why |
|---|---|
| `openid`, `email` | To show which Google account is connected |
| `https://www.googleapis.com/auth/calendar.app.created` | "Make secondary Google calendars, and see, create, change, and delete events on them": the staff and room calendars, their events and invites, and push notifications on them |

That one calendar scope covers milestones 1-5, because we only ever touch calendars **we created**. We never read
the owner's personal calendar.

**Optional later (not in this verification):**
- A free/busy scope (`calendar.events.freebusy`), so the booking page can avoid the owner's personal
  appointments. It would be added with incremental consent when a business switches it on.
- Google Workspace room resources (real meeting-room calendars). These need the Admin SDK and are out of scope;
  rooms are secondary calendars.

Google's scope pages don't print each scope's category. The Cloud Console shows it ("sensitive" or
"restricted") when you add the scope to the consent screen. Calendar write scopes are generally **sensitive**,
not restricted. **Please confirm what the console shows for `calendar.app.created`** when you add it.

### 2.3 Google app verification: what to do now

Sensitive scopes need Google's **OAuth app verification** before the general public can use the app. From
Google's help pages:

1. **Google Cloud project:**
   - Enable the Google Calendar API.
   - Set up the OAuth consent screen, type **External**: app name, logo, support email, homepage, privacy
     policy, terms, authorized domains, developer contact.
   - Add the scopes in 2.2.
   - Create an OAuth client of type "Web application" with our redirect URI.
2. **Brand verification:**
   - **Homepage:** on a domain you own; it must describe the app and can't be only a login page; it must link
     to the privacy policy.
   - **Privacy policy:** on the same domain. It must say how the app accesses, uses, stores and shares Google
     user data, and it must be the same link as on the consent screen.
   - **Domain ownership:** verify every authorized domain in **Google Search Console**, with an account that is
     an owner or editor of the Cloud project.
   - **Branding:** sign-in buttons follow Google's branding guidelines.
3. **Sensitive-scope review:**
   - **Publish the app** ("Publish App"); apps in Testing can't be verified.
   - Click **Prepare for Verification**.
   - Write a **scope justification**: why `calendar.app.created` is needed and why nothing narrower works.
   - Record a **demo video**. It shows the whole OAuth flow including the full consent screen (in English) with
     exactly these scopes, and the feature that uses each scope.
   - Submit.
4. **No security assessment (CASA):** Google requires it for restricted scopes only.
5. **Limited Use:** Google data is used only for the user-facing features. No ads, no selling, no human
   reading except for support or security, and **no model training**.
6. **Timeline:** Google's pages give no duration. From experience (not official), brand verification takes a
   few business days, and a sensitive-scope review usually takes about 2-6 weeks with some back and forth by
   email. Start now: the app can be built and tested in Testing mode meanwhile.
7. **While in Testing:**
   - Only the test users you add can connect.
   - Their **refresh tokens expire after 7 days** (Google's rule for Testing apps with scopes beyond name and
     email), so testers reconnect weekly.
   - Google shows an "unverified app" warning.
8. **Contact details:** keep the project's contacts current. All review emails go to the project owners and
   editors.

Decided: homepage `https://cognex.dev`, privacy policy `https://cognex.dev/privacy`, OAuth callback on
`https://api.cognex.dev`. Authorized domain: `cognex.dev` (verify it in Search Console). You are confirming the
sensitivity of `calendar.app.created` in the Cloud console.

For staging, add the staging callback (`https://<staging host>/app/v1/auth/google/callback`) as a second
authorized redirect URI on the same client, and add yourself as a test user.

## 3. Storage (Postgres, versioned migrations as today)

| Table | Holds |
|---|---|
| `app_users` | id, Google `sub`, email, name, created_at, last_login_at |
| `app_sessions` | the session token's hash, user, created, last used, expires, revoked |
| `app_login_codes`, `app_oauth_states` | one-time codes and OAuth states (minutes long) |
| `businesses` | id, owner (one business per user for now), name, time zone, country (holidays), `group_label` (e.g. "patient"), opening hours, created_at |
| `staff` | id, business id, name, email (for invites), skills, active |
| `rooms` | id, business id, name, type (chair, room), location |
| `slot_templates` | the recurring shifts or appointments (same format as scheduling slot templates) |
| `rule_sets` | versions of the business's rules: the rule blocks, the plain-English text they came from, words, confirmed_at, confirmed_by |
| `proposals` | something waiting for "confirm": a translate result, a repair result, or a booking-page change. Holds kind, payload, words and expires_at |
| `schedules` | versions: business, period (from, to), rule set version, status (draft, published), the assignments, soft score |
| `google_connections` | business id, Google account email, **encrypted refresh token**, key version, granted scopes, status (`ok`/`not_granted`/`needs_reconnect`/`disconnected`) |
| `calendars` | one row per staff member and per room: business id, `staff_id` or `room_id`, Google calendar id |
| `event_links` | **our schedule ↔ their calendar**: schedule version, the shift (staff calendars: one event per shift, its appointments listed inside) or the slot (room calendars), Google calendar id, Google event id, etag, last written content hash |
| `watch_channels` | Google push channels: channel id, resource id, calendar id, secret token, expiration, sync token |
| `booking_pages` | slug, business id, services (name, length, which rooms or staff), open hours, buffer, how far ahead, on/off |
| `bookings` | public bookings: page, service, start, end, room, staff, customer name, email, phone, Google event id, status |
| `activity` | an audit log of what was asked, translated, confirmed, written and repaired (shown as "History" in the app) |

Notes:
- Writing to Google is idempotent. Each event carries our ids in `extendedProperties.private`
  (business, schedule, slot), and `event_links` stores the event's etag and content hash. A re-run updates
  instead of duplicating, and skips events that haven't changed.
- No Google event content is stored beyond what we wrote ourselves plus etags and ids.

## 4. Endpoints for Lovable

Every endpoint needs `Authorization: Bearer <session token>`, except sign-in and the public booking ones
(marked public). Answers are JSON. Errors are `{"error": code, "message": text}`.

**Sign-in**
- `GET  /app/v1/auth/google/start?return_to=&tz=` (public): the "Continue with Google" link; redirects to Google
- `GET  /app/v1/auth/google/callback` (public): Google redirects here (not called by Lovable); it redirects to
  `return_to?login_code=...` or `return_to?error=...`
- `POST /app/v1/auth/session` (public) {login_code}: returns {token, expires_at}
- `POST /app/v1/auth/logout`: ends this session

**Account and business**
- `GET    /app/v1/me`: the user, their business, and the calendar connection (`ok`, `not_granted`,
  `needs_reconnect`, `disconnected`)
- `PATCH  /app/v1/business`: change the name, time zone, country or group label
- `DELETE /app/v1/google`: disconnect the calendar (signing in again reconnects)
- `DELETE /app/v1/account`: delete the account and everything stored for it (the Google token is revoked)

**Staff and rooms**
- `GET/POST /app/v1/staff`, `PATCH/DELETE /app/v1/staff/{id}`: name, email, skills
- `GET/POST /app/v1/rooms`, `PATCH/DELETE /app/v1/rooms/{id}`: name, type, location
- `GET/PUT  /app/v1/hours`: the recurring shifts or appointment times (slot templates, in simple form)

**Rules (describe, then confirm)**
- `POST /app/v1/rules/describe` {text}: translate. Returns a proposal: {proposal_id, status, words, questions}
- `POST /app/v1/rules/answer` {proposal_id, answers}: answers the questions and returns the updated proposal
- `POST /app/v1/rules/confirm` {proposal_id}: saves the rules as the new rule set
- `GET  /app/v1/rules`: the current rules, in words (and blocks)
- `DELETE /app/v1/rules/{id}`: drop one rule

**Schedule**
- `POST /app/v1/schedule/build` {from, to}: builds a draft. Returns the schedule in words, or the conflict with
  suggestions
- `POST /app/v1/schedule/publish` {schedule_id}: writes it to Google Calendar (creating calendars, events and
  invites as needed)
- `GET  /app/v1/schedule` ?from&to: the current schedule (for a week or month view)

**Changes by chat**
- `POST /app/v1/thread` {text}: "James is sick today", "add a cleaning Friday at 3". The reply is a proposal: the
  changes in words, or a question; "YES" applies the repair and updates the calendars (the first `/app/v1/chat`,
  `/chat/answer`, `/chat/confirm` routes were removed on 2026-12-18 once the app used the thread)

**Booking page**
- `GET/PUT /app/v1/booking-page`: settings (slug, services, hours, buffer, on/off)
- `GET  /app/v1/bookings`: the bookings made
- `GET  /public/v1/book/{slug}` (public): the business name and services
- `GET  /public/v1/book/{slug}/slots?service=&date=` (public): open times
- `POST /public/v1/book/{slug}` (public) {service, start, name, email, phone}: books, adds the event and invites
  the customer

**Hand edits**
- `POST /app/v1/google/push`: Google's push notifications (not called by Lovable)
- `GET  /app/v1/alerts`: changes made by hand in Google that break a rule, with "keep / undo / repair" options
- `POST /app/v1/alerts/{id}/resolve` {action}

## 5. Milestones (one commit each, staging first, then staging_check and merge)

**M1. Accounts + connect Google**
- "Continue with Google": the OAuth flow with PKCE, users and their business, encrypted refresh tokens,
  login codes and sessions, logout, disconnect, account deletion, CORS
- Staff and rooms CRUD
- Tests with a fake Google: the state is single use; `return_to` must be allowed; a missing refresh token sends
  the user through consent; an unticked calendar scope shows `not_granted`; a session can't see another
  business; an expired or revoked session is refused; the encryption round trip; `invalid_grant` marks
  `needs_reconnect`
- Staging: sign in with a real test Google account (you click through the consent once), then `GET /me` shows
  the calendar connected

**M2. Describe → confirm → write to calendar**
- Hours (slot templates), rules describe/answer/confirm (using translate), build, publish
- Publish creates one secondary calendar per staff member and per room, writes the events with invites, and
  records `event_links`. Re-publishing changes only what changed.
- Staging acceptance: the dental group, end to end, into a test Google account. Then re-read the calendars and
  re-check them against the rules.

**M2 as built**
- Staff and rooms get a readable id from their name when created (`lee`, `chair-1`). Rule blocks use it,
  and renaming someone keeps it.
- Hours: `PUT /app/v1/hours {"slots": [{"type", "room_id", "days", "times": [{"start", "end"}]}]}`. These become
  weekly slot templates for the dates being built; public holidays come from the business's country.
- Rules: `describe` stores a proposal; `answer` sends answers by question id; `confirm` saves a new rule
  version. The model sees the staff, rooms, slot types and locations.
- Build: runs in the scheduling worker (20 s). It answers with the days and shifts in words, or the
  conflict with suggestions.
- Publish (a background job, `GET /app/v1/schedule/publish/{job_id}`):
  - one calendar per active staff member and per room;
  - staff: one event per shift (assignments less than 60 minutes apart), with the appointments listed inside;
  - rooms: one event per appointment;
  - staff with an email are guests, with `sendUpdates: none`;
  - events are updated in place by key, unchanged ones are skipped (content hash), and calendars deleted
    by hand are recreated;
  - rate limits are retried with backoff.
- Check: `GET /app/v1/schedule/{id}/check` reads the staff calendars back from Google, rebuilds who works
  which slot from the events, and runs the independent checker. `DELETE /app/v1/calendars` removes our
  calendars from Google.
- Testing before the Lovable app: with `APP_TEST_SESSIONS=1` on the server, the test page
  (`/app/v1/auth/done?show=session`) shows your own session once, for `APP_TEST_SESSION` in `.env`.
  `scripts/app_acceptance.py` runs the whole flow against real Google.

**M3. Repair by chat**
- A small extension of the translator: besides rule blocks, it can write one-off **changes** (person away for a
  time range, add or remove a slot), using the business's time zone and today's date
- Confirm calls repair, and only the changed events are updated in Google (staff get updated or cancelled
  invites)
- Staging: "Dr. Patel is sick today", then confirm; the calendars change for that day only

**M4. Booking page**
- Public endpoints backed by free_slots over the published schedule plus existing bookings
- A booking creates the event and invites the customer
- A per-IP rate limit and a CAPTCHA token check (Cloudflare Turnstile or similar, set in Lovable) against
  spam bookings
- Staging: two people booking the same slot at once, and only one gets it

**M5. Hand edits**
- `events.watch` on our calendars (channels renewed before they expire); the push endpoint checks the channel
  token, then runs an incremental sync with the sync token
- Each changed event is compared with `event_links`; a hand edit is applied to a copy of the schedule and
  checked with the independent checker
- Fine: accept it silently. Breaks a rule: raise an alert with "keep anyway / undo / repair"
- Staging: move an event by hand, and the alert appears within a minute

**Later:** Outlook (Microsoft Graph, behind the same calendar interface), staff logins (staff see their own
schedule and swap shifts), billing for the app.

## 6. Decisions

1. Sign-in: "Continue with Google" only, with one consent screen for the account and the calendar (section 1).
2. One business per user at first (the business id stays in the schema).
3. Payment: decided after milestone 2.
4. Staff calendars: one event per shift, with its appointments listed inside; `sendUpdates: none` (no email on
   each change). A daily summary email can come later.
5. Domain: `cognex.dev` (homepage), `cognex.dev/privacy`, callback on `api.cognex.dev`.

## 7. Customer appointments (approved; step 1 in progress)

**Scope:** app logic only. The solver, the rule blocks and the checker don't change. The public booking page is
not needed for this.

### 7.0 What exists today (checked in the code)

1. **Staff and customer appointments in one model: yes.** An appointment is a slot: fixed start and end, one room
   (`resource`), a `type` and a `group`.
   - **Skills:** per type through `requires` (e.g. "every cleaning needs 1 hygienist"), or for one appointment
     through `requires` with `slot: <id>`. Two skills means two `requires` rules.
   - **Buffers:** `buffer_after` works per room, room type, location or appointment type, not per individual
     appointment (give it its own type to get its own buffer).
   - **Staff working hours:** `available` rules. There is no separate staff-shift object.
   - **Continuity:** the customer can be the slot's `group`, so "patients keep the same hygienist" works across a
     customer's appointments.
   - **Limit:** one room per appointment.
2. **Repair's `add_slot` staffs a slot at a given time only.** Repair never moves a slot in time; it only
   changes who works (fewest changed assignments). Moving an appointment is `remove_slot` + `add_slot` at the new
   time.
3. **`free_slots` doesn't know about staff or rules.** It looks at rooms, existing bookings, the buffer, opening
   hours and closed days only.

### 7.1 Appointments in the app (the base for A-D)

- **New table `app_appointments`:** id, business, type, start, end, room, customers (`[{email, name}]`, at most
  5), status (`booked`/`cancelled`), the staff assigned, source (`placed`, `chat`, `hand_edit`), created/updated.
  It holds dated customer appointments, unlike the weekly `hours`.
- **Hours** get a kind per entry:
  - `fixed` (today's behaviour: slots that always run and are always staffed);
  - `bookable` (a window when appointments of that type may be placed, e.g. cleanings Mon-Fri 09:00-17:00 on
    the chairs, 45 minutes).

  Only booked appointments become slots in a bookable window.
- **Build** sends both: the fixed slots from hours, plus the booked appointments as slots, with `group` = the
  appointment's customer.

### A. Customer guests and targeted notifications (size: M, about 2 days)

- **Appointment events.** Each appointment gets one event:
  - on its room's calendar, or on an "Appointments" calendar for businesses without rooms;
  - guests: the customers, plus the assigned staff who have an email;
  - title "Cleaning with Hana"; location: the room and place.

  Staff shift events stay as they are (no customers on them).
- **Who is notified** (`sendUpdates`):

  | Moment | Notified |
  |---|---|
  | First publish of a booked appointment | `all`: an invite to the customer (and its staff) |
  | Re-publish, rebuild | `none` for everything, as today |
  | Repair (chat, place/move/cancel, hand-edit repair) | `all` only on events whose guest-visible content changed; everything else `none` |
  | Cancellation | the event is cancelled with `all` |
  | Unchanged event | never touched, so never notified (content hash, as today) |

  - **Guest-visible content:** time, place, the guest list and the title. Description and internal ids are
    excluded, so an internal change never emails anyone.
  - **"Only that customer and affected staff":** `sendUpdates: all` on one event notifies that event's guests
    and nobody else, i.e. its customers, its new staff, and staff just removed (they get a cancellation).
  - **Affected staff's own shift events** (in their staff calendars) are updated with `sendUpdates: all` in a
    repair, so they see the change too. Untouched staff get nothing.
- **Tracking:** each publish job records which events notified whom (`app_notifications`: event, recipients'
  count, reason). The app can show "Ms. Jones was told about the new time".
- **Tests:** fake calendar asserting `sendUpdates` per event (all/none) across publish, rebuild, repair, cancel;
  nothing is sent for unchanged events.

### B. Place an appointment (size: M, about 2-3 days)

`POST /app/v1/appointments/place {type, duration?, window: {from, to}, preferred_staff?, customers}` returns a
proposal: {start, end, room, staff, words: "Cleaning with Hana, Tue 16 Dec 10:00-10:45, Chair 2"}, or "nothing
fits", with why.

**How, with the existing model unchanged:**
1. **Candidates (fast, no solver):** the bookable windows of that type within the requested window, on the
   rooms that type uses, filtered by `free_slots` against the current schedule's bookings. This drops room
   clashes, buffers, opening hours and holidays.
2. **Order:** the preferred staff member's likely times first (their `available` rules prefiltered in the
   app); then earliest; at most 3 starts per day to spread the options.
3. **Check each candidate with repair** (the real model), as `add_slot` at that time, plus a soft `prefer` for
   the preferred person, with the current schedule as the base. A candidate is accepted when repair is
   optimal and **changes no existing assignment** (only the new slot is staffed). That is "keeps every rule,
   changes nothing else", proven by the solver and re-checked by the checker.
4. **Time budget:** about 10 s per request. Day-scoped problems are under 1 s each, so 5-15 candidates are
   tried. The first that fits wins; a second and third are returned as alternatives if found within the budget.
5. **Confirm:** the appointment is booked, the schedule is updated (the repair result becomes the new
   published schedule), and A's publish runs (invite to the customer).

A single-solve version (one model choosing among all candidates) would need a solver extension ("exactly one
of these optional slots"). It's not part of this plan, because the solver stays unchanged. The candidate loop is
the honest equivalent within a time budget.

**B as built:**
- `POST /app/v1/appointments/place {type, window: {from, to}, duration_minutes?, room_ids?, preferred_staff_id?,
  customers}` returns `{proposal_id, status: "fits", options: [{start, end, room_id, room, staff, words, note?}]}`
  (the pick and up to two alternatives that don't overlap it), or `{status: "nothing_fits", why: [...]}`.
  `POST /app/v1/appointments/place/{proposal_id}/confirm {option: 0-2}` books exactly that option (201), or 409
  `taken` if the schedule changed so it no longer fits.
- **Checked with the checker, not a repair per candidate.** With every existing assignment fixed, the only
  freedom is who staffs the new slot, so each candidate time is decided exactly: every staffing it needs (its
  `requires` counts and skills, from the people free then) goes through the independent checker with the whole
  published schedule plus the new slot. It's exact, about 1-4 ms per check even on a month, so the whole window
  is searched (8 s budget), and a failure names the rule that blocks it (“Hana works on Mon” blocks 8 of the 8
  free times). The rules are the ones the published schedule was built with (the same ones a repair uses).
- **Same person:** `preferred_staff_id`, or for a returning customer when a same-person rule applies, the person
  who saw them last. The pick is that person's earliest fitting time; an earlier time with someone else is
  offered as an alternative. Without a preference, the earliest fitting time wins.
- **Business name:** set at sign-up (`/auth/google/start?business_name=`) or later (`PATCH /app/v1/business
  {name}`); `name_set` tells the app whether the owner named it. The name is trimmed and must be 1-60 characters with no link, web address or email (400 `bad_business_name` with the reason). A rename renames our calendars and re-publishes
  the schedules from today on: titles change, and nobody is emailed (an update notifies only when the event's
  guest-visible content changed: time, place, guests, appointment type).

### C. Appointments in plain English (size: M, about 2 days)

- **The translator learns a second output:** appointment requests (`add`, `move`, `cancel`) besides rule blocks.
  - It gets today's date and the business's time zone, the appointment types, the staff, and the customer's
    upcoming appointments (for move/cancel).
  - It writes a structured request: type, a time window ("next Tuesday morning" becomes a dated window), the
    preferred staff member, the customer, and which appointment (an enum of the request's own appointment ids,
    as with rule blocks).
- **Unclear things are asked, not guessed:** which customer, which appointment, an unclear time.
- **Execution:**
  - `add`: B
  - `move`: B for the new time, then remove the old slot, as one proposal
  - `cancel`: `remove_slot`
- **Same flow as the rules:** `POST /app/v1/chat {text}` returns a proposal in words ("Move Ms. Jones's cleaning
  from Tue 10:00 to Wed 14:00 with Hana. Ms. Jones will be notified."), then `POST /app/v1/chat/confirm`.
- **Staff absence** ("Dr. Patel is sick tomorrow") goes through the same endpoint as `person_unavailable` +
  repair: this was M3, and is now part of C.
- **Evaluation:** about 30 more cases in `tests/translator_eval.json` (add, move, cancel, relative dates,
  ambiguous customers, absences), with the same 90% bar.

**C as built** (its `/app/v1/chat` routes were removed on 2026-12-18: the thread is the only chat):
- `POST /app/v1/chat {text}` -> `{proposal_id, status, kind, words, options, emails, changes, uncovered, questions,
  why}`; `POST /app/v1/chat/answer {proposal_id, answers: [{question_id, answer}]}`; `POST /app/v1/chat/confirm
  {proposal_id, option, choices}`. Status: `ready`, `needs_answers`, `nothing_fits` (B's reasons), `not_found`,
  `cant`, `rule` (sent to the rules screen), `not_understood`.
- Reading (`app/enduser/chat.py`): one structured call; names are enums of the business's own ids, dates come from
  a dated list of the next 90 days, day parts morning < 12:00, afternoon 12:00-17:00, evening from 17:00 (cut to
  the type's hours). Asked, whatever the model guessed: a customer name two customers share or nobody has, a new
  customer without an email, which appointment (unless its type, weekday or date is in the words), an unknown or
  shared staff name, a missing day, the type when several are bookable.
- add: B (the pick + 2 alternatives); "same as last time" = the customer's last person for that type; if they are
  out, someone else and the proposal says so ("Mia is out, booked with Hana"). move: B with the appointment taken
  out, the same appointment id at the new time (one update email); only within its published week for now.
  cancel: repair, held in the proposal.
- Absence: repair with the person away; if that fails, their appointments are taken out and put back one at a
  time; those that can't go back are "can't be covered" with B's new times from their own day on (the next one is
  placed around the previous pick); the owner picks one per appointment or cancels it; the customer gets one
  update (or a cancellation). The absence is a record (`app_absences`, migration 17): every repair, placing and
  confirm applies it (an internal `unavailable` rule), and a rebuild of its days applies it through a repair after
  the build; `GET /app/v1/absences`, `DELETE /app/v1/absences/{id}` (they are back: repaired, nobody moved back
  automatically).
- A slot of the fixed hours nobody else can take (e.g. three hygienists needed at 10:00 and one is out) is listed
  as "can't be covered" too, with no new time: confirming (`"leave_open"`) leaves it out that day only (fixed hours
  become dated slots in that schedule). Those slots are stored on the absence record (`left_open`), so a
  re-publish or a rebuild keeps them out, and they come back, staffed, when the absence is removed.
- Every proposal lists who is emailed: the customers (invite, update: new time, cancellation) and the staff whose
  shifts change (shift update), from the schedule the confirm saves.
- Eval: 38 cases (`clinic_appts` in `tests/translator_eval.json`): add 15 (8 bookings + 7 relative dates), move 4,
  cancel 2, absence 7 (3 where nobody can cover), must ask 8, an answer settling a question 1, rule 1, other 1.
  `scripts/translator_eval.py --category appointments` against staging (operator endpoint
  `/v1/admin/app/chat-interpret`, read only). Bar: exact >= 90%, valid 100%, asked 100%.

**The rolling horizon (after C, approved option A + phase 2):**
- Every business that is connected to Google and has published once stays published `horizon_weeks` ahead (default
  8; `PATCH /app/v1/business {"horizon_weeks": 0-26}`, 0 = off). An hourly job builds the missing Monday-Sunday
  weeks (absences kept, slots left open stay out) and publishes them quietly, at most 2 weeks per business per hour,
  so a first fill is spread over a few hours; it never rebuilds a published week and skips days a recent draft
  covers. A week that can't be built isn't published: its reasons go to the "needs you" list and it is tried again.
- Phase 2: after a change of rules or hours, `GET /app/v1/future` shows which published weeks follow the old ones;
  `POST /app/v1/future/apply` brings the weeks starting after today up to date (no bookings: rebuilt quietly; with
  bookings or absences: repaired with the fewest changes, the staff whose shifts change are told). A week that
  can't be brought up to date keeps its schedule and is reported.
- `GET /app/v1/needs-you`: reconnect Google, a failed calendar update, weeks that couldn't be scheduled, published
  weeks following old rules or hours, slots left open because someone is out.

**Daily limit on plain-English requests:** 100 per business per day (its own date) by default: rules
describe/answer and chat/answer each count one, checked before the model is asked. Over it: 429 `ai_limit`
("You've used today's 100 plain-English requests..."); everything can still be changed by hand. `GET /app/v1/me`
-> `ai_today: {used, limit, day}`; the needs-you list says so. `APP_AI_DAILY_LIMIT` changes the default, a
business's `ai_daily_limit` (database) overrides it.

### D. Hand edits in Google Calendar (size: L, about 3-4 days)

- **Watching:** `events.watch` on every calendar we created. The channels are renewed before they expire, and
  each has its own secret token.
- **The push endpoint** `POST /app/v1/google/push`:
  - checks the channel token;
  - runs an incremental sync with the stored sync token;
  - gets the changed events of our calendars only.
- **Interpreting each change** against `event_links`, ignoring our own writes (same etag or content hash):
  - an appointment moved or deleted;
  - a shift moved or deleted;
  - a guest added or removed;
  - an event we don't know (left alone).
- **Re-check:** the change is applied to a copy of the schedule, and the independent checker runs.
  - **Fine** (no rule broken): it's accepted. The schedule follows Google, and the customer was already told by
    Google if the owner chose that.
  - **Breaks a rule:** an alert with the broken rules in words and three options: keep anyway / undo (rewrite
    our version) / repair (B or repair around the edit; notifications per A).
- **Endpoints:** `GET /app/v1/alerts`, `POST /app/v1/alerts/{id}/resolve`.
- **Note:** Google pushes only to a public HTTPS address (`api.cognex.dev`). Domain ownership in Search Console
  (already needed for verification) may be required for the push address.

### Order and sizes

1. **7.1 + A** (appointments, customer guests, targeted notifications): M, about 2-3 days
2. **B** (place an appointment): M, about 2-3 days
3. **C** (appointments and absences in plain English; replaces M3): M, about 2 days
4. **D** (hand edits; was M5): L, about 3-4 days

Each step: unit tests with the fake Google Calendar, a CLEAN `staging_check`, merge, then a real run on your
account (staff and customers with no email or your own `+test` addresses only).

### Decisions (approved)

1. **Invites:** a newly booked appointment invites its customers (`sendUpdates: all` when the event is first
   created; never again if it is only rewritten, e.g. after a calendar was deleted by hand).
2. **Staff stay out of the customer's event.**
   - Customer events are on their own calendar, "Appointments · <business>": one event per appointment, the
     customers as the only guests, the title "Cleaning at <business>", and the time and place.
   - Staff see appointments only in their own shift events, with the customer's name.
   - So a staff swap never notifies a customer. A customer event changes only when that appointment's time,
     place or customers change, or it is cancelled, and then it is updated with `sendUpdates: all`.
3. **Affected staff are notified through their shift events, only in repairs** (`sendUpdates: all` on shift
   events a repair creates, changes or removes). Builds and re-publishes stay `none`.
4. **Hours have a kind:** `fixed` (default, today's behaviour) or `bookable` (`{type, kind: "bookable",
   room_ids, days, from, to, length_minutes}`, used by B). Existing hours stay `fixed`.
5. **Tests:** customers and staff use only the owner's own `+test` addresses (mpakaobed90+testN@gmail.com), in
   unit tests too.

**Later (not now):** appointments that need more than one resource (a room and a machine).
