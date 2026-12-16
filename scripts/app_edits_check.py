"""The owner's own edits in Google Calendar, on real Google, on the test clinic (APP_TEST_SESSION from .env, the
operator key API_KEY; never printed). The owner edits our events in their own Google Calendar; customers are +test
addresses (when Google asks whether to email guests about an edit, choose "Don't send").

  setup    staff rework automatic (the calendars watched); cleanings booked at 15:00 on Downtown 1: +test24 Tue,
           +test25 Wed (and +test26 Wed 16:00), +test27 Thu, in the week of --week (its Monday)
  (owner)  in Google Calendar, calendar "Appointments · <business>": drag Tue 15:00 to 16:00; drag Wed 15:00 to
           16:00 (onto the other booking); delete Thu 15:00. Calendar "Jon · <business>": delete Mon 10:00
  check    Tue adopted (it fits); Wed held (it breaks a rule); Thu cancelled (no other email); Jon out Mon 10:00
  keep     keeps the Wed move where it was put (unstaffed, listed in needs-you); "Staff it" refused while it can't be
  tell     each "Tell <customer> about the change?" in needs-you: Send for Tue (+test24: the updated invitation) and
           Thu (+test27: the cancellation), "They know" for Wed; both emails land in the owner's own inbox
  end      cancels the test bookings, removes Jon's absence, the rule off, the watch stopped
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from scripts.app_acceptance import Api, env  # noqa: E402
from scripts.app_chat import wait  # noqa: E402

T = lambda n: f"mpakaobed90+test{n}@gmail.com"  # noqa: E731


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=("setup", "check", "keep", "tell", "end"))
    ap.add_argument("base", nargs="?", default="https://api.cognex.dev")
    ap.add_argument("--week", default="2027-01-04")
    a = ap.parse_args()
    dot = env()
    if not dot.get("APP_TEST_SESSION") or not dot.get("API_KEY"):
        print("set APP_TEST_SESSION and API_KEY in .env")
        return 2
    api, base = Api(a.base, dot["APP_TEST_SESSION"]), a.base.rstrip("/")
    mon = date.fromisoformat(a.week)
    tue, wed, thu = (mon + timedelta(days=n) for n in (1, 2, 3))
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

    def mine(n, day):
        got = api("GET", f"/app/v1/appointments?from={day}&to={day}")[1].get("appointments", [])
        return [x for x in got if any(c["email"] == T(n) for c in x["customers"])]

    def log():
        return [x for x in reversed(api("GET", "/app/v1/actions?limit=50")[1].get("actions", []))
                if x["rule"] in ("edits", "rework")]

    if a.phase == "setup":
        st, s = api("PUT", "/app/v1/automations/rework", {"mode": "auto", "move_customers": False})
        print(f"  rule: {s.get('words')}")
        room = next(r for r in api("GET", "/app/v1/rooms")[1]["rooms"] if r["name"] == "Downtown 1")
        for n, day, at in ((24, tue, "15:00"), (25, wed, "15:00"), (26, wed, "16:00"), (27, thu, "15:00")):
            if mine(n, day):
                continue
            end = f"{int(at[:2]):02d}:45"
            st, out = api("POST", "/app/v1/appointments", {"type": "cleaning", "start": f"{day}T{at}",
                                                           "end": f"{day}T{end}", "room_id": room["id"],
                                                           "customers": [{"email": T(n), "name": f"Test {n}"}]})
            job = wait(api, out["job_id"]) if st == 201 and out.get("job_id") else {}
            print(f"  booked Test {n} {day} {at}: HTTP {st}; notified {job.get('notified')}")
        print("  watch:", operator("/v1/admin/app/automations/run"))
        name = api("GET", "/app/v1/me")[1]["business"]["name"]
        ok("setup", all(mine(n, d) for n, d in ((24, tue), (25, wed), (26, wed), (27, thu))))
        print(f"""
Now, in Google Calendar (your own account), calendar "Appointments · {name}" (when Google asks to email the guest,
choose "Don't send"):
  1. {tue:%a %d %b}: drag the 15:00 cleaning to 16:00
  2. {wed:%a %d %b}: drag the 15:00 cleaning to 16:00 (onto the other one)
  3. {thu:%a %d %b}: delete the 15:00 cleaning
and in calendar "Jon · {name}":
  4. {mon:%a %d %b}: delete the 10:00 shift
Then run 'check'.""")
    elif a.phase == "check":
        end = time.monotonic() + 120
        while time.monotonic() < end and len([x for x in log() if x["kind"] in ("hand_move", "hand_cancel",
                                                                               "staff_out")]) < 4:
            time.sleep(5)
        operator("/v1/admin/app/automations/run")
        time.sleep(5)
        acts = log()
        for x in acts:
            print(f"  {x['kind']} [{x['status']}]: {x['words']}")
        t24 = mine(24, tue)
        ok("Tue: the move fits, so it's adopted", t24 and t24[0]["start"].endswith("16:00"), t24 and t24[0]["start"])
        held = [x for x in acts if x["kind"] == "hand_move" and x["status"] == "proposed"]
        ok("Wed: the move breaks a rule, so it's held", held and mine(25, wed)[0]["start"].endswith("15:00"),
           held and held[0]["words"])
        ok("Thu: deleted, so cancelled (no other email)", not mine(27, thu) and any(x["kind"] == "hand_cancel"
                                                                                  for x in acts))
        away = [x for x in api("GET", "/app/v1/absences")[1]["absences"] if x["person"] == "Jon"]
        ok("Mon: Jon's deleted shift, so Jon is out then", away and any(x["kind"] == "staff_out" for x in acts),
           away and f"{away[0]['from']} to {away[0]['to']}")
    elif a.phase == "keep":
        held = next(x for x in api("GET", "/app/v1/actions?limit=50")[1]["actions"]
                    if x["kind"] == "hand_move" and x["status"] == "proposed")
        st, out = api("POST", f"/app/v1/actions/{held['id']}/confirm", {"choice": "keep"})
        print(f"  keep: HTTP {st}")
        time.sleep(10)
        t25 = mine(25, wed)
        ok("kept where it was put", st == 200 and t25 and t25[0]["start"].endswith("16:00"), t25 and t25[0]["start"])
        kept = [i for i in api("GET", "/app/v1/needs-you")[1]["items"] if i["kind"] == "kept_unstaffed"]
        for i in kept:
            print(f"  needs you: {i['words']}")
        ok("... listed in needs-you as unstaffed", kept)
        st, out = api("POST", f"/app/v1/appointments/{t25[0]['id']}/staff")
        ok("... 'Staff it' refused while it still can't be", st == 409, out.get("message"))
    elif a.phase == "tell":
        items = [i for i in api("GET", "/app/v1/needs-you")[1]["items"] if i.get("buttons", {}).get("confirm") == "Send"]
        for i in items:
            print(f"  needs you: {i['words']}")
            send = "Test 25" not in i["words"]
            st, out = api("POST", f"/app/v1/actions/{i['action_id']}/{'confirm' if send else 'dismiss'}")
            print(f"     {'Send' if send else 'They know'}: HTTP {st}; " + "; ".join(
                x["words"] for x in out.get("followed_by", [])))
        ok("asked about each moved or deleted booking (Tue, Wed, Thu)", len(items) == 3, f"{len(items)} asked")
        print()
        print(f"In your inbox: an updated invitation for Test 24 ({tue:%a %d %b} 16:00) and a cancellation for Test 27.")
    else:
        st, s = api("PUT", "/app/v1/automations/rework", {"mode": "off"})
        print(f"  rule: {s.get('words')}")
        for x in api("GET", "/app/v1/absences")[1]["absences"]:
            if x["person"] == "Jon":
                st, out = api("DELETE", f"/app/v1/absences/{x['id']}")
                print(f"  Jon's absence removed: HTTP {st}")
        for n, day in ((24, tue), (25, wed), (26, wed), (27, thu)):
            for x in mine(n, day):
                st, out = api("DELETE", f"/app/v1/appointments/{x['id']}")
                job = wait(api, out["job_id"]) if out.get("job_id") else {}
                print(f"  cancelled Test {n} {x['start']}: HTTP {st}; notified {job.get('notified')}")
        print("  watch stop:", operator("/v1/admin/app/watch/stop", {"email": api("GET", "/app/v1/me")[1]["user"]["email"]}))
        ok("cleaned up", not any(mine(n, d) for n, d in ((24, tue), (25, wed), (26, wed), (27, thu))))
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
