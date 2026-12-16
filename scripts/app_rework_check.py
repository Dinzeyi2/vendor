"""Staff rework on real Google, on the test clinic (APP_TEST_SESSION from .env, the operator key API_KEY; never
printed). The staff member who declines is played by the owner's second Google account (--guest): for the test, one
staff member's email (--staff, default Jon) is set to it, and put back at the end. Customers are +test addresses.

  setup    staff rework automatic (staff only); --staff's email set to the guest; a +test23 cleaning booked on the
           week's Monday 16:00 (so that week is repaired and the staff member's shifts reach the guest); the
           calendars watched; the staff member's shifts that week listed
  (guest)  declines one of those shifts in Google Calendar
  check    what the app did: handed over at once (only staff changed), or a proposal (an appointment would need a
           new time); the absence recorded
  confirm  (only if it was a proposal) confirms it, each appointment taking its first new time
  undo     undoes the rework: the absence removed, nobody moved back
  end      the staff member's email put back, the rule off, the booking cancelled, the watch stopped
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from scripts.app_acceptance import Api, env  # noqa: E402
from scripts.app_chat import wait  # noqa: E402

GUEST = "businessplan064@gmail.com"
STATE = Path(__file__).resolve().parent.parent / ".runtimes" / "rework_check.json"
T = lambda n: f"mpakaobed90+test{n}@gmail.com"  # noqa: E731


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=("setup", "check", "confirm", "undo", "end"))
    ap.add_argument("base", nargs="?", default="https://api.cognex.dev")
    ap.add_argument("--week", default="2027-01-04")
    ap.add_argument("--staff", default="Jon")
    ap.add_argument("--guest", default=GUEST)
    a = ap.parse_args()
    dot = env()
    if not dot.get("APP_TEST_SESSION") or not dot.get("API_KEY"):
        print("set APP_TEST_SESSION and API_KEY in .env")
        return 2
    api, base = Api(a.base, dot["APP_TEST_SESSION"]), a.base.rstrip("/")
    mon = date.fromisoformat(a.week)
    results = []

    def ok(name, cond, detail=""):
        results.append(bool(cond))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f": {detail}" if detail else ""), flush=True)

    def operator(path, body=None):
        req = urllib.request.Request(f"{base}{path}", method="POST", data=json.dumps(body or {}).encode(),
                                     headers={"Content-Type": "application/json", "X-API-Key": dot["API_KEY"]})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return {"http_error": exc.code}

    def actions():
        return api("GET", "/app/v1/actions?limit=50")[1].get("actions", [])

    def rework_log():
        return [x for x in reversed(actions()) if x["rule"] == "rework"]

    person = next(s for s in api("GET", "/app/v1/staff")[1]["staff"] if s["name"] == a.staff)

    if a.phase == "setup":
        if not STATE.exists():
            STATE.write_text(json.dumps({"staff_id": person["id"], "email": person.get("email")}))
        st, out = api("PATCH", f"/app/v1/staff/{person['id']}", {"email": a.guest})
        print(f"  {a.staff}'s email set to the guest: HTTP {st}")
        st, s = api("PUT", "/app/v1/automations/rework", {"mode": "auto", "move_customers": False})
        print(f"  rule: {s.get('words')}")
        rooms = api("GET", "/app/v1/rooms")[1]["rooms"]
        room = next(r for r in rooms if r["name"] == "Downtown 2")
        st, out = api("POST", "/app/v1/appointments", {"type": "cleaning", "start": f"{mon}T16:00",
                                                       "end": f"{mon}T16:45", "room_id": room["id"],
                                                       "customers": [{"email": T(23), "name": "Test 23"}]})
        job = wait(api, out["job_id"]) if st == 201 and out.get("job_id") else {}
        print(f"  booked Test 23 {mon} 16:00 (Downtown 2): HTTP {st}; notified {job.get('notified')}")
        print("  watch:", operator("/v1/admin/app/automations/run"))
        print(f"\n{a.staff}'s shifts that week (the guest got these as calendar invites):")
        for d in range(4):
            day = mon + timedelta(days=d)
            got = api("GET", f"/app/v1/schedule?day={day}")[1]
            for dd in got.get("days", []):
                if dd["date"] != day.isoformat():
                    continue
                for sh in dd["shifts"]:
                    if sh["name"] == a.staff:
                        what = ", ".join(f"{x['type']} {x['start']} {x['room']}" for x in sh["appointments"])
                        print(f"  {day:%a %d %b} {sh['start']}-{sh['end']}: {what}")
        ok("setup", st == 201)
        print(f"\nNow, as {a.guest} in Google Calendar: open one of those shifts and set Going: No. Then run 'check'.")
    elif a.phase == "check":
        end = time.monotonic() + 120
        while time.monotonic() < end and not rework_log():
            time.sleep(5)
        if not rework_log():
            print("  (nothing yet after 120 s: running the automations by hand)")
            operator("/v1/admin/app/automations/run")
            time.sleep(5)
        log = rework_log()
        for x in log:
            print(f"  {x['kind']} [{x['status']}]: {x['words']}")
        ok("the decline was seen", any(x["kind"] == "staff_out" for x in log))
        done = any(x["kind"] == "rework" and x["status"] == "done" for x in log)
        asked = any(x["kind"] == "staff_out" and x["status"] == "proposed" for x in log)
        ok("handed over at once (only staff), or asked (an appointment would need a new time)", done or asked,
           "done" if done else "asked")
        away = [x for x in api("GET", "/app/v1/absences")[1]["absences"] if x["person"] == a.staff]
        if done:
            ok(f"... {a.staff} is out for that shift", away, away and f"{away[0]['from']} to {away[0]['to']}")
        if asked:
            items = [i for i in api("GET", "/app/v1/needs-you")[1]["items"] if i["kind"] == "automation_proposed"]
            for i in items:
                print(f"  needs you: {i['words']}")
                for u in i.get("uncovered", []):
                    print(f"     {u['ref']}: {u['words']}" + "".join(f"\n        option {n}: {o['words']}"
                                                                   for n, o in enumerate(u.get("options", []))))
            print("\nRun 'confirm' to take each appointment's first new time.")
    elif a.phase == "confirm":
        prop = next(x for x in actions() if x["rule"] == "rework" and x["status"] == "proposed")
        items = next(i for i in api("GET", "/app/v1/needs-you")[1]["items"] if i.get("action_id") == prop["id"])
        choices = {u["ref"]: 0 for u in items.get("uncovered", []) if not u.get("shift") and u.get("options")}
        st, out = api("POST", f"/app/v1/actions/{prop['id']}/confirm", {"choices": choices})
        print(f"  confirmed: HTTP {st}")
        for x in out.get("followed_by", []):
            print(f"  {x['kind']} [{x['status']}]: {x['words']}")
        ok("confirmed", st == 200)
    elif a.phase == "undo":
        rw = next(x for x in actions() if x["kind"] == "rework" and x["status"] == "done")
        st, p = api("GET", f"/app/v1/actions/{rw['id']}/undo")
        print(f"  undo preview: {p.get('words')}")
        st, out = api("POST", f"/app/v1/actions/{rw['id']}/undo")
        print(f"  undo: HTTP {st}; {(out.get('undo') or {}).get('words') or out}")
        time.sleep(5)
        ok("the absence is gone", not [x for x in api("GET", "/app/v1/absences")[1]["absences"]
                                       if x["person"] == a.staff])
    else:
        st, s = api("PUT", "/app/v1/automations/rework", {"mode": "off"})
        print(f"  rule: {s.get('words')}")
        for x in api("GET", "/app/v1/absences")[1]["absences"]:
            if x["person"] == a.staff:
                st, out = api("DELETE", f"/app/v1/absences/{x['id']}")
                print(f"  absence removed: HTTP {st}")
        got = api("GET", f"/app/v1/appointments?from={mon}&to={mon + timedelta(days=6)}")[1]["appointments"]
        for x in got:
            if any(c["email"] == T(23) for c in x["customers"]):
                st, out = api("DELETE", f"/app/v1/appointments/{x['id']}")
                job = wait(api, out["job_id"]) if out.get("job_id") else {}
                print(f"  cancelled Test 23 {x['start']}: HTTP {st}; notified {job.get('notified')}")
        before = json.loads(STATE.read_text()) if STATE.exists() else {"email": None}
        st, out = api("PATCH", f"/app/v1/staff/{person['id']}", {"email": before["email"]})
        print(f"  {a.staff}'s email put back: HTTP {st}")
        print("  watch stop:", operator("/v1/admin/app/watch/stop", {"email": api("GET", "/app/v1/me")[1]["user"]["email"]}))
        if st == 200:
            STATE.unlink(missing_ok=True)
        ok("cleaned up", st == 200)
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
