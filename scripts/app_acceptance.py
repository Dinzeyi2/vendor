"""The end-user app end to end against a real server and a real Google account (milestone 2).

    python scripts/app_acceptance.py [BASE] [--cleanup] [--only-cleanup]

BASE defaults to https://api.cognex.dev. The session is APP_TEST_SESSION from .env (get one from the test page:
<BASE>/app/v1/auth/google/start?return_to=<BASE>/app/v1/auth/done%3Fshow%3Dsession, with APP_TEST_SESSIONS=1 on
the server); it is never printed. Run on an empty business (it refuses if staff or rooms exist):
  1. a small dental clinic: 4 dentists, 3 hygienists, 3 chairs (Dr. Lee is off on Fridays) at 2 locations, weekday hours
  2. the rules in plain English -> translate -> the words to confirm -> confirm
  3. build next week -> publish to Google Calendar -> wait for the job
  4. read the calendars back from Google: they match the schedule and break no rule
  5. publish again: nothing changes
--cleanup then deletes the Google calendars it made, the staff, rooms and rules (--only-cleanup: just that).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEXT = ("Dr. Lee only works Monday to Thursday. Every exam needs a dentist and every cleaning needs a hygienist. "
        "Keep 15 minutes free after every appointment on each chair. Dr. Kim would rather not work Fridays.")
STAFF = [("Dr. Lee", ["dentist"]), ("Dr. Kim", ["dentist"]), ("Dr. Ortiz", ["dentist"]), ("Dr. Patel", ["dentist"]),
         ("Hana", ["hygienist"]), ("Ivy", ["hygienist"]), ("Jon", ["hygienist"])]   # 3 chairs: 3 hygienists
ROOMS = [("Downtown 1", "Downtown"), ("Downtown 2", "Downtown"), ("Northside 1", "Northside")]
WEEKDAYS = ["MO", "TU", "WE", "TH", "FR"]


def env() -> dict:
    out = {}
    p = ROOT / ".env"
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return {**out, **{k: v for k, v in os.environ.items() if k.startswith("APP_")}}


class Api:
    def __init__(self, base: str, token: str):
        self.base, self.token = base.rstrip("/"), token

    def __call__(self, method: str, path: str, body=None, timeout=180):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - our own server
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"null")
            except ValueError:
                return e.code, None


def cleanup(api: Api) -> None:
    st, out = api("DELETE", "/app/v1/calendars")
    print(f"deleted Google calendars: HTTP {st} {out}")
    for kind in ("staff", "rooms"):
        for item in api("GET", f"/app/v1/{kind}")[1].get(kind, []):
            api("DELETE", f"/app/v1/{kind}/{item['id']}")
    for r in api("GET", "/app/v1/rules")[1].get("rules", []):
        api("DELETE", f"/app/v1/rules/{r['id']}")
    api("PUT", "/app/v1/hours", {"slots": []})
    print("deleted the test staff, rooms, hours and rules")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base", nargs="?", default="https://api.cognex.dev")
    ap.add_argument("--cleanup", action="store_true")
    ap.add_argument("--only-cleanup", action="store_true")
    a = ap.parse_args()
    token = env().get("APP_TEST_SESSION")
    if not token:
        print("set APP_TEST_SESSION in .env (see this script's help)")
        return 2
    api = Api(a.base, token)
    results = []

    def ok(name, cond, detail=""):
        results.append(bool(cond))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)

    st, me = api("GET", "/app/v1/me")
    if st != 200:
        print(f"GET /app/v1/me: HTTP {st} {me}")
        return 1
    print(f"{a.base}: {me['business']['name']} ({me['business']['time_zone']}), calendar {me['calendar']['status']}")
    if a.only_cleanup:
        cleanup(api)
        return 0
    ok("Google Calendar is connected", me["calendar"]["status"] == "ok", me["calendar"]["status"])
    if api("GET", "/app/v1/staff")[1]["staff"] or api("GET", "/app/v1/rooms")[1]["rooms"]:
        print("this business already has staff or rooms; run with --only-cleanup first if they are test data")
        return 2
    api("PATCH", "/app/v1/business", {"country": "US", "group_label": "patient"})

    for name, skills in STAFF:
        api("POST", "/app/v1/staff", {"name": name, "skills": skills})
    rooms = [api("POST", "/app/v1/rooms", {"name": n, "type": "chair", "location": loc})[1] for n, loc in ROOMS]
    hours = [{"type": "exam", "room_id": r["id"], "days": WEEKDAYS,
              "times": [{"start": "09:00", "end": "09:45"}, {"start": "13:00", "end": "13:45"}]} for r in rooms]
    hours += [{"type": "cleaning", "room_id": r["id"], "days": WEEKDAYS,
               "times": [{"start": "10:00", "end": "10:45"}, {"start": "14:00", "end": "14:45"}]} for r in rooms]
    st, _ = api("PUT", "/app/v1/hours", {"slots": hours})
    ok("staff, chairs and hours set up", st == 200, f"{len(STAFF)} staff, {len(rooms)} chairs, 4 appointments a day each")

    st, p = api("POST", "/app/v1/rules/describe", {"text": TEXT}, timeout=90)
    ok("describe: the rules in plain English", st == 200 and p.get("status") == "ready",
       f"HTTP {st} {p.get('status') if isinstance(p, dict) else p}")
    print(f'    text: "{TEXT}"')
    if st == 200:
        print("    " + p["confirm"].replace("\n", "\n    "))
        for q in p.get("questions", []):
            print(f"    question: {q['question']}")
    if st != 200 or p.get("status") != "ready":
        return 1
    st, rules = api("POST", "/app/v1/rules/confirm", {"proposal_id": p["proposal_id"]})
    ok("confirm saves the rules", st == 200 and len(rules["rules"]) >= 4, f"version {rules.get('version')}")

    monday = date.today() + timedelta(days=7 - date.today().weekday())
    st, b = api("POST", "/app/v1/schedule/build", {"from": monday.isoformat(),
                                                   "to": (monday + timedelta(days=4)).isoformat()}, timeout=120)
    ok("build next week", st == 200 and b.get("status") in ("optimal", "feasible"),
       f"HTTP {st}, {b.get('status') if isinstance(b, dict) else b}, {len(b.get('days', []))} days")
    if st != 200 or b.get("status") not in ("optimal", "feasible"):
        print(json.dumps(b, indent=1)[:2000])
        return 1
    day0 = b["days"][0]
    print(f"    {day0['date']}: " + "; ".join(f"{s['name']} {s['start']}-{s['end']} ({len(s['appointments'])})"
                                         for s in day0["shifts"]))
    fri = next((d for d in b["days"] if date.fromisoformat(d["date"]).weekday() == 4), {"shifts": []})
    ok("Dr. Lee isn't scheduled on Friday", "Dr. Lee" not in {s["name"] for s in fri["shifts"]})

    t0 = time.monotonic()
    st, job = api("POST", "/app/v1/schedule/publish", {"schedule_id": b["schedule_id"]})
    while st == 202 or (isinstance(job, dict) and job.get("status") in ("queued", "running")):
        time.sleep(2)
        st, job = api("GET", f"/app/v1/schedule/publish/{job['id'] if 'id' in job else job['job_id']}")
    ok("publish to Google Calendar", job.get("status") == "done",
       f"{time.monotonic() - t0:.0f} s, {job.get('counts') or job.get('error')}")
    st, chk = api("GET", f"/app/v1/schedule/{b['schedule_id']}/check", timeout=180)
    ok("the calendars read back from Google match the schedule", st == 200 and chk.get("matches_schedule"),
       f"{chk}")
    ok("... and break no rule", st == 200 and chk.get("rules_broken") == [], f"{chk.get('rules_broken')}")
    st, job2 = api("POST", "/app/v1/schedule/publish", {"schedule_id": b["schedule_id"]})
    while isinstance(job2, dict) and job2.get("status") in ("queued", "running"):
        time.sleep(2)
        st, job2 = api("GET", f"/app/v1/schedule/publish/{job2.get('id') or job2['job_id']}")
    c2 = (job2 or {}).get("counts") or {}
    ok("publishing again changes nothing", job2.get("status") == "done" and c2.get("created") == 0
       and c2.get("updated") == 0 and c2.get("deleted") == 0, f"{c2}")

    if a.cleanup:
        cleanup(api)
    else:
        print("\nThe calendars are in your Google Calendar now (one per staff member and per chair). "
              "Run with --only-cleanup to remove everything this test made.")
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
