"""Placing appointments against a real server and real Google (APP_PLAN.md section 7, step B).

    python scripts/app_place.py [BASE] [--cancel]

Runs on the test clinic of scripts/app_acceptance.py (its published schedule for next week), as APP_TEST_SESSION
from .env (never printed). The only customer is the owner's own +test address, so every invite lands in the owner's
inbox and nobody else is ever emailed:
  1. bookable hours: cleanings Mon-Fri 15:00-17:00 on every chair, 45 minutes (added once, next to the fixed hours)
  2. nothing fits on Saturday: the answer says why
  3. place a cleaning next Tuesday: the earliest time that fits + 2 alternatives; nobody else's work changes
  4. confirm the pick: the customer is invited, only the new appointment's hygienist's shift changes
  5. the same customer again on Wednesday, asking for that hygienist: the same person, or the reason why not
  6. (--cancel) cancel both
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import date, timedelta

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from scripts.app_acceptance import Api, env  # noqa: E402

CUSTOMER = {"email": "mpakaobed90+test10@gmail.com", "name": "Test Customer"}
WINDOW = {"type": "cleaning", "kind": "bookable", "days": ["MO", "TU", "WE", "TH", "FR"], "from": "15:00",
          "to": "17:00", "length_minutes": 45}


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
    assert CUSTOMER["email"].startswith("mpakaobed90+test"), "customers must be the owner's own +test addresses"
    token = env().get("APP_TEST_SESSION")
    if not token:
        print("set APP_TEST_SESSION in .env")
        return 2
    api = Api(a.base, token)
    results = []

    def ok(name, cond, detail=""):
        results.append(bool(cond))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)

    rooms = api("GET", "/app/v1/rooms")[1]["rooms"]
    if not any(r["name"] == "Downtown 1" for r in rooms):
        print("run scripts/app_acceptance.py first (the test clinic)")
        return 2
    staff = {s["ref"]: s for s in api("GET", "/app/v1/staff")[1]["staff"]}
    hours = api("GET", "/app/v1/hours")[1]["slots"]
    if not any(h.get("kind") == "bookable" for h in hours):
        st, out = api("PUT", "/app/v1/hours", {"slots": hours + [{**WINDOW, "room_ids": [r["id"] for r in rooms]}]})
        ok("bookable hours added: cleanings Mon-Fri 15:00-17:00, 45 min", st == 200, f"HTTP {st}")
    monday = date.today() + timedelta(days=7 - date.today().weekday())
    tue, wed, sat = monday + timedelta(days=1), monday + timedelta(days=2), monday + timedelta(days=5)

    st, out = api("POST", "/app/v1/appointments/place", {"type": "cleaning", "window": {"from": str(sat), "to": str(sat)},
                                                         "customers": [CUSTOMER]})
    ok("Saturday: nothing fits, with the reason", st == 200 and out.get("status") == "nothing_fits", f"{out.get('why')}")

    t0 = time.monotonic()
    st, out = api("POST", "/app/v1/appointments/place", {"type": "cleaning", "window": {"from": str(tue), "to": str(tue)},
                                                         "customers": [CUSTOMER]})
    took = time.monotonic() - t0
    ok("place a cleaning next Tuesday", st == 200 and out.get("status") == "fits" and len(out.get("options", [])) == 3,
       f"HTTP {st} in {took:.1f} s, {out.get('tried')} times checked")
    for i, o in enumerate(out.get("options", [])):
        print(f"    {'pick' if i == 0 else 'alt '}: {o['words']}" + (f"  ({o['note']})" if o.get("note") else ""))
    if st != 200 or out.get("status") != "fits":
        return 1
    pick = out["options"][0]
    st, booked = api("POST", f"/app/v1/appointments/place/{out['proposal_id']}/confirm", {"option": 0})
    ok("confirm the pick", st == 201, f"HTTP {st} {booked.get('changes')}")
    if st != 201:
        return 1
    job = wait(api, booked["job_id"])
    c = job.get("counts", {})
    ok("... only the new appointment was staffed", len(booked.get("changes", [])) == 1, f"{booked.get('changes')}")
    ok("... published as a repair", job.get("status") == "done" and job.get("mode") == "repair", f"{c}")
    print(f"    notified: {job.get('notified')}")
    ok("... the customer was invited", any(n["action"] == "invite" for n in job.get("notified", [])))
    first_id = booked["appointment"]["id"]

    who = next((s for s in staff.values() if s["name"] == pick["staff"][0]), None)
    st, out = api("POST", "/app/v1/appointments/place", {
        "type": "cleaning", "window": {"from": str(wed), "to": str(wed)}, "customers": [CUSTOMER],
        **({"preferred_staff_id": who["id"]} if who else {})})
    o = (out.get("options") or [{}])[0]
    ok(f"the same customer on Wednesday, asking for {pick['staff'][0]}", st == 200 and o.get("staff") == pick["staff"],
       f"{o.get('words')} ({o.get('note')})" if o else f"{out}")
    second_id = None
    if st == 200 and out.get("status") == "fits":
        st, booked2 = api("POST", f"/app/v1/appointments/place/{out['proposal_id']}/confirm", {"option": 0})
        ok("confirm it", st == 201, f"HTTP {st} {booked2.get('changes')}")
        if st == 201:
            job = wait(api, booked2["job_id"])
            ok("... published", job.get("status") == "done", f"{job.get('counts')}")
            print(f"    notified: {job.get('notified')}")
            second_id = booked2["appointment"]["id"]

    if a.cancel:
        for aid in filter(None, (first_id, second_id)):
            st, out = api("DELETE", f"/app/v1/appointments/{aid}")
            job = wait(api, out["job_id"]) if out.get("job_id") else {}
            ok("cancel", st == 200 and job.get("status") == "done", f"notified: {job.get('notified')}")
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
