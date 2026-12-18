"""Appointments and absences in plain English against a real server, the real model and real Google
(APP_PLAN.md section 7, step C).

    python scripts/app_chat.py [BASE] [--cancel] [--week YYYY-MM-DD]

Everything is said in the thread (POST /app/v1/thread, the only chat) and confirmed by replying there: YES, a
number for another time, a number per appointment that needs a new time. Runs on the test clinic of
scripts/app_acceptance.py (its published schedule for next week, cleanings bookable
Mon-Fri 15:00-17:00: run scripts/app_place.py once first), as APP_TEST_SESSION from .env (never printed).
Customers are only the owner's own +test addresses, so every email lands in the owner's inbox. Every step happens
Monday-Thursday of one week (--week, its Monday; default next Monday: pick one with no holiday then), and every
request says its date in full ("Tuesday 22 December"):
  1. add:          "book Test Customer (+test10) for a cleaning on <Tuesday> in the afternoon" -> confirm
  2. same as last: "... again on <Wednesday> ..., same hygienist as last time"                -> confirm
  3. move:         "move Test Customer's cleaning on <Wednesday> to <Thursday> ..."            -> one update email
  4. absence:      three cleanings on Monday 15:00 on three chairs (+test11..13), then "<the hygienist of
                   +test11's> is sick on <Monday>": nobody can cover it, so it gets new times; slots of the fixed
                   hours nobody can take are listed too -> confirm (new times; those slots left open that day)
  5. a resource:   a cleaning on Wednesday 15:00 on Downtown 1 (+test14), then "Downtown 1 is closed on
                   <Wednesday> in the afternoon": its fixed hours then are left open, the appointment gets new times elsewhere ->
                   confirm; the customer is emailed exactly when the proposal said so
  6. (--cancel)    take the absences back (the slots left open come back) and cancel everything it booked
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import date, timedelta

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from scripts.app_acceptance import Api, env  # noqa: E402

T = lambda n: f"mpakaobed90+test{n}@gmail.com"  # noqa: E731


def wait(api: Api, job_id: str) -> dict:
    for _ in range(150):
        st, j = api("GET", f"/app/v1/schedule/publish/{job_id}")
        if j.get("status") in ("done", "error"):
            return j
        time.sleep(2)
    return {"status": "timeout"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base", nargs="?", default="https://api.cognex.dev")
    ap.add_argument("--cancel", action="store_true")
    ap.add_argument("--week", help="the Monday of the week to use (YYYY-MM-DD; default next Monday): steps run Mon-Thu,"
                    " so pick a week with no holiday on those days")
    a = ap.parse_args()
    token = env().get("APP_TEST_SESSION")
    if not token:
        print("set APP_TEST_SESSION in .env")
        return 2
    api = Api(a.base, token)
    results, booked, absences = [], [], []

    def ok(name, cond, detail=""):
        results.append(bool(cond))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)

    def post(text):
        st, out = api("POST", "/app/v1/thread", {"text": text})
        m = (out.get("messages") or [{}])[-1]
        print(f"\n> {text}\n  cognex: {m.get('text')}")
        return st, m, out.get("request") or {}

    def say(text):
        t0 = time.monotonic()
        st, m, out = post(text)
        print(f"  ({time.monotonic() - t0:.1f} s) {out.get('status')}")
        for q in out.get("questions", []):
            print(f"  asked: {q['question']} {q.get('options') or ''}")
        for w in out.get("why", []) or []:
            print(f"  why: {w}")
        return st, out

    def go(out, option=0, choices=None):
        """YES (or the option's number), then a number for each appointment that needs a new time."""
        st, m, done = post("YES" if option == 0 else str(option + 1))
        unc = {u["ref"]: u for u in out.get("uncovered") or [] if not u.get("shift")}
        for ref in [r for r in (choices or {}) if r in unc][:10]:
            if not m.get("open"):
                break
            c, n = choices[ref], len(unc[ref].get("options") or [])
            st, m, done = post(str(c + 1 if isinstance(c, int) else n + 1))
        ok_ = st == 200 and (m.get("text") or "").startswith("Done.")
        job = wait(api, done["job_id"]) if ok_ and done.get("job_id") else {}
        print(f"  confirmed: {'yes' if ok_ else 'NO'}; emails: {done.get('emails_words')}; notified: {job.get('notified')}")
        return (201 if ok_ else 409), done, job

    rooms = api("GET", "/app/v1/rooms")[1]["rooms"]
    if not any(r["name"] == "Downtown 1" for r in rooms):
        print("run scripts/app_acceptance.py first (the test clinic)")
        return 2
    monday = date.fromisoformat(a.week) if a.week else date.today() + timedelta(days=7 - date.today().weekday())
    if monday.weekday() != 0 or monday <= date.today():
        print("--week must be a Monday after today")
        return 2
    tue, wed, thu = (monday + timedelta(days=n) for n in (1, 2, 3))
    sick, shut = monday, wed          # the sick day (step 4); the closure (step 5): Wednesday is free after the move
    said = lambda d: f"{d:%A} {d.day} {d:%B}"  # noqa: E731  (every request names its date: no weekday guessing)

    # 1. add
    st, out = say(f"book Test Customer ({T(10)}) for a cleaning on {said(tue)} in the afternoon")
    ok("add: a proposal with who is emailed", st == 200 and out.get("status") == "ready" and out.get("kind") == "add"
       and "(invite)" in out.get("words", ""))
    if out.get("status") != "ready":
        return 1
    st, done, job = go(out)
    ok("... booked; the customer invited", st == 201 and any(n["action"] == "invite" for n in job.get("notified", [])))
    first = done.get("appointment", {})
    booked.append(first.get("id"))
    day = first.get("start", "")[:10]
    first_staff = next((x["staff"] for x in api("GET", f"/app/v1/appointments?from={day}&to={day}")[1]
                        .get("appointments", []) if x["id"] == first.get("id")), None)

    # 2. same as last time
    st, out = say(f"book Test Customer again on {said(wed)} in the afternoon, same hygienist as last time")
    pick = (out.get("options") or [{}])[0]
    ok(f"same as last time: {first_staff} again (or who is out, said)", st == 200 and out.get("status") == "ready"
       and (pick.get("staff") == first_staff or "is out" in (pick.get("note") or "")), pick.get("words", ""))
    if out.get("status") == "ready":
        st, done, job = go(out)
        booked.append(done.get("appointment", {}).get("id"))

    # 3. move
    st, out = say(f"move Test Customer's cleaning on {said(wed)} to {said(thu)} in the afternoon")
    ok("move: a proposal with one update to the customer", st == 200 and out.get("status") == "ready" and
       "(update: new time)" in out.get("words", ""))
    if out.get("status") == "ready":
        st, done, job = go(out)
        sends = [n for n in job.get("notified", []) if n["event"].startswith("appt:")]
        ok("... moved; the customer gets one update", st == 201 and [n["action"] for n in sends] == ["update"],
           f"{sends}")

    # 4. an absence nobody can cover
    chairs = rooms[:3]
    fri_ids = []
    for n, room in zip((11, 12, 13), chairs):
        st, out = api("POST", "/app/v1/appointments", {"type": "cleaning", "start": f"{sick}T15:00", "end": f"{sick}T15:45",
                                                       "room_id": room["id"], "customers": [{"email": T(n),
                                                                                             "name": f"Test {n}"}]})
        if st == 201:
            fri_ids.append(out["appointment"]["id"])
            booked.append(out["appointment"]["id"])
            wait(api, out["job_id"]) if out.get("job_id") else None
        else:
            print(f"  booking {sick} 15:00 on {room['name']}: HTTP {st} {out}")
    got = api("GET", f"/app/v1/appointments?from={sick}&to={sick}")[1]["appointments"]
    mine = next((x for x in got if fri_ids and x["id"] == fri_ids[0]), None)
    if mine and mine.get("staff"):
        who = mine["staff"][0]
        st, out = say(f"{who} is sick on {sick:%A} {sick.day} {sick:%B}")
        unc = out.get("uncovered") or []
        for u in unc:
            print(f"  can't be covered: {u['words']} ({u['why']})")
            for i, o in enumerate(u.get("options", [])):
                print(f"     option {i}: {o['words']}" + (f" ({o['note']})" if o.get("note") else ""))
        ok("absence: the appointment nobody can cover is listed with new times",
           st == 200 and out.get("status") == "ready" and any(u.get("appointment_id") == fri_ids[0] and u.get("options")
                                                              for u in unc), f"{len(unc)} can't be covered")
        if out.get("status") == "ready":
            st, done, job = go(out, choices={u["ref"]: (0 if u.get("options") else
                                                       "leave_open" if u.get("shift") else "cancel") for u in unc})
            sends = [n for n in job.get("notified", []) if n["event"] == f"appt:{fri_ids[0]}"]
            ok("... confirmed; that customer gets one update", st == 201 and [n["action"] for n in sends] == ["update"],
               f"{sends}")
            absences += [x["id"] for x in api("GET", "/app/v1/absences")[1].get("absences", []) if x["person"] == who]
    else:
        ok("absence: Monday 15:00 bookings staffed", False, f"{mine}")

    # 5. a resource is unavailable
    room = next(r for r in rooms if r["name"] == "Downtown 1")
    st, out = api("POST", "/app/v1/appointments", {"type": "cleaning", "start": f"{shut}T15:00",
                                                   "end": f"{shut}T15:45", "room_id": room["id"],
                                                   "customers": [{"email": T(14), "name": "Test 14"}]})
    mon_id = out.get("appointment", {}).get("id") if st == 201 else None
    if mon_id:
        booked.append(mon_id)
        wait(api, out["job_id"]) if out.get("job_id") else None
        st, out = say(f"Downtown 1 is closed on {shut:%A} {shut.day} {shut:%B} in the afternoon")
        unc = out.get("uncovered") or []
        for x in out.get("left_open") or []:
            print(f"  left open: {x}")
        for u in unc:
            print(f"  needs a new time: {u['words']} ({u['why']})")
            for i, o in enumerate(u.get("options", [])):
                print(f"     option {i}: {o['words']}" + (f" ({o['note']})" if o.get("note") else ""))
        mine = next((u for u in unc if u.get("appointment_id") == mon_id), None)
        ok("resource: its appointment gets new times, never on Downtown 1 while it is closed",
           st == 200 and out.get("status") == "ready" and mine and mine.get("options")
           and all(o["room"] != "Downtown 1" or not o["start"].startswith(str(shut)) for o in mine["options"]), f"{len(unc)} need new times")
        if out.get("status") == "ready":
            told = any(e["email"] == T(14) for e in (mine or {}).get("options", [{}])[0].get("emails", []))
            st, done, job = go(out, choices={u["ref"]: (0 if u.get("options") else "cancel") for u in unc})
            sends = [n for n in job.get("notified", []) if n["event"] == f"appt:{mon_id}"]
            ok(f"... confirmed; the customer {'gets one update' if told else 'is not emailed (same time and place)'}",
               st == 201 and [n["action"] for n in sends] == (["update"] if told else []), f"{sends}")
            absences += [x["id"] for x in api("GET", "/app/v1/absences")[1].get("absences", [])
                         if x.get("kind") == "resource" and x.get("name") == "Downtown 1"]
            st, out = api("POST", "/app/v1/appointments", {"type": "cleaning", "start": f"{shut}T16:00",
                                                           "end": f"{shut}T16:45", "room_id": room["id"],
                                                           "customers": [{"email": T(15), "name": "Test 15"}]})
            ok("... booking Downtown 1 that afternoon by hand is refused", st == 409 and out.get("error") == "unavailable",
               out.get("message", ""))
    else:
        ok("resource: Wednesday 15:00 booking on Downtown 1", False, f"HTTP {st} {out}")

    if a.cancel:
        for ab in absences:
            st, out = api("DELETE", f"/app/v1/absences/{ab}")
            job = wait(api, out["job_id"]) if out.get("job_id") else {}
            ok("absence taken back", st == 200 and job.get("status") == "done",
               f"{out.get('reopened')} slots back; emails: {out.get('emails_words')}")
        for aid in filter(None, booked):
            st, out = api("DELETE", f"/app/v1/appointments/{aid}")
            job = wait(api, out["job_id"]) if out.get("job_id") else {}
            ok("cancel", st == 200 and job.get("status") in ("done", None), f"notified: {job.get('notified')}")
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
