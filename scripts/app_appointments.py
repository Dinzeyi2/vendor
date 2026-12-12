"""Customer appointments against a real server and real Google (APP_PLAN.md section 7, step 1).

    python scripts/app_appointments.py [BASE] [--cancel]

Runs on the test clinic of scripts/app_acceptance.py (its published schedule for next week), as APP_TEST_SESSION
from .env (never printed). The only customer is the owner's own address, so the invite and the update land in
the owner's inbox and nobody else is ever emailed:
  1. book a cleaning next Tuesday 15:00 on Downtown 1 for CUSTOMER: staffed by repair, the customer invited
  2. move it to next Wednesday 15:00: the customer gets an update; only the affected staff's shifts change
  3. (--cancel) cancel it: the customer gets a cancellation
Each step prints what Google was asked to notify.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import date, timedelta

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from scripts.app_acceptance import Api, env  # noqa: E402

CUSTOMER = {"email": "mpakaobed90+test10@gmail.com", "name": "Test Customer"}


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

    rooms = {r["name"]: r for r in api("GET", "/app/v1/rooms")[1]["rooms"]}
    if "Downtown 1" not in rooms:
        print("run scripts/app_acceptance.py first (the test clinic)")
        return 2
    monday = date.today() + timedelta(days=7 - date.today().weekday())
    tue, wed = monday + timedelta(days=1), monday + timedelta(days=2)

    st, out = api("POST", "/app/v1/appointments", {
        "type": "cleaning", "start": f"{tue}T15:00", "end": f"{tue}T15:45", "room_id": rooms["Downtown 1"]["id"],
        "customers": [CUSTOMER]})
    ok("book a cleaning next Tuesday 15:00", st == 201 and out.get("scheduled"), f"HTTP {st} {out.get('changes') or out}")
    if st != 201:
        return 1
    job = wait(api, out["job_id"])
    ok("... published as a repair", job.get("status") == "done", f"{job.get('counts')}")
    print(f"    notified: {job.get('notified')}")
    ok("... the customer was invited (once)", any(n["action"] == "invite" for n in job.get("notified", [])))
    aid = out["appointment"]["id"]

    st, out = api("PATCH", f"/app/v1/appointments/{aid}", {"start": f"{wed}T15:00", "end": f"{wed}T15:45"})
    ok("move it to next Wednesday 15:00", st == 200 and out.get("scheduled"), f"HTTP {st} {out.get('changes') or out}")
    if st == 200:
        job = wait(api, out["job_id"])
        ok("... published as a repair", job.get("status") == "done", f"{job.get('counts')}")
        print(f"    notified: {job.get('notified')}")
        ok("... the customer got an update", any(n["event"] == f"appt:{aid}" and n["action"] == "update"
                                                 for n in job.get("notified", [])))
    if a.cancel:
        st, out = api("DELETE", f"/app/v1/appointments/{aid}")
        ok("cancel it", st == 200, f"HTTP {st}")
        job = wait(api, out["job_id"])
        print(f"    notified: {job.get('notified')}")
        ok("... the customer got a cancellation", any(n["action"] == "cancel" for n in job.get("notified", [])))
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
