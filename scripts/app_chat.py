"""Appointments and absences in plain English against a real server, the real model and real Google
(APP_PLAN.md section 7, step C).

    python scripts/app_chat.py [BASE] [--cancel]

Runs on the test clinic of scripts/app_acceptance.py (its published schedule for next week, cleanings bookable
Mon-Fri 15:00-17:00: run scripts/app_place.py once first), as APP_TEST_SESSION from .env (never printed).
Customers are only the owner's own +test addresses, so every email lands in the owner's inbox:
  1. add:          "book Test Customer (+test10) for a cleaning next Tuesday afternoon"      -> confirm the pick
  2. same as last: "... again next Wednesday, same hygienist as last time"                   -> confirm
  3. move:         "move Test Customer's Wednesday cleaning to Thursday afternoon"            -> one update email
  4. absence:      three cleanings next Friday 15:00 on three chairs (+test11..13), then "<the hygienist of
                   +test11's> is sick next Friday": nobody can cover it, so it gets new times; slots of the fixed
                   hours nobody can take are listed too -> confirm (new times; those slots left open that day)
  5. (--cancel)    take the absence back (the slots left open come back) and cancel everything it booked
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

    def say(text):
        t0 = time.monotonic()
        st, out = api("POST", "/app/v1/chat", {"text": text})
        print(f"\n> {text}\n  ({time.monotonic() - t0:.1f} s) {out.get('status')}: {out.get('words') or out.get('message')}")
        for q in out.get("questions", []):
            print(f"  asked: {q['question']} {q.get('options') or ''}")
        for w in out.get("why", []) or []:
            print(f"  why: {w}")
        for i, o in enumerate(out.get("options", [])[1:], 1):
            print(f"  alt {i}: {o['words']}" + (f" ({o['note']})" if o.get("note") else ""))
        return st, out

    def go(out, **body):
        st, done = api("POST", "/app/v1/chat/confirm", {"proposal_id": out["proposal_id"], **body})
        job = wait(api, done["job_id"]) if st == 201 and done.get("job_id") else {}
        print(f"  confirmed: HTTP {st}; emails: {done.get('emails_words')}; notified: {job.get('notified')}")
        return st, done, job

    rooms = api("GET", "/app/v1/rooms")[1]["rooms"]
    if not any(r["name"] == "Downtown 1" for r in rooms):
        print("run scripts/app_acceptance.py first (the test clinic)")
        return 2
    monday = date.today() + timedelta(days=7 - date.today().weekday())
    fri = monday + timedelta(days=4)

    # 1. add
    st, out = say(f"book Test Customer ({T(10)}) for a cleaning next Tuesday afternoon")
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
    st, out = say("book Test Customer again next Wednesday afternoon, same hygienist as last time")
    pick = (out.get("options") or [{}])[0]
    ok(f"same as last time: {first_staff} again (or who is out, said)", st == 200 and out.get("status") == "ready"
       and (pick.get("staff") == first_staff or "is out" in (pick.get("note") or "")), pick.get("words", ""))
    if out.get("status") == "ready":
        st, done, job = go(out)
        booked.append(done.get("appointment", {}).get("id"))

    # 3. move
    st, out = say("move Test Customer's Wednesday cleaning to Thursday afternoon")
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
        st, out = api("POST", "/app/v1/appointments", {"type": "cleaning", "start": f"{fri}T15:00", "end": f"{fri}T15:45",
                                                       "room_id": room["id"], "customers": [{"email": T(n),
                                                                                             "name": f"Test {n}"}]})
        if st == 201:
            fri_ids.append(out["appointment"]["id"])
            booked.append(out["appointment"]["id"])
            wait(api, out["job_id"]) if out.get("job_id") else None
        else:
            print(f"  booking Friday 15:00 on {room['name']}: HTTP {st} {out}")
    got = api("GET", f"/app/v1/appointments?from={fri}&to={fri}")[1]["appointments"]
    mine = next((x for x in got if fri_ids and x["id"] == fri_ids[0]), None)
    if mine and mine.get("staff"):
        who = mine["staff"][0]
        st, out = say(f"{who} is sick next Friday")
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
        ok("absence: Friday 15:00 bookings staffed", False, f"{mine}")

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
