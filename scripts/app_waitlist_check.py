"""The waiting list on real Google, on the test clinic (APP_TEST_SESSION from .env, the operator key API_KEY; never
printed). The guest who answers is the owner's second Google account (--guest): a +test alias of the owner can't
answer as a separate guest. Everyone else is a +test address (they never answer). One week (--week, its Monday):

  setup    the waiting-list rule automatic, 2 people at once; bookings: the guest Tue 15:00 and Thu 15:00, +test20
           Wed 15:00 (all Downtown 1); the waiting list: +test18, +test19 (Tuesdays), the guest (Wednesdays, giving
           up their Thursday booking), +test21 (Wednesdays), +test22 (Thursdays); the calendars watched
  (guest)  declines the Tuesday booking in Gmail
  a        the Tuesday booking freed without emailing the guest; offered to +test18 and +test19
  b        the rule set to ask first; the owner cancels +test20's Wednesday; the proposal confirmed: offered to the
           guest and +test21
  (guest)  says Yes to the Wednesday offer in Gmail
  check-b  the guest's Thursday booking moved to Wednesday (one update); +test21 told it's gone; Thursday offered to
           +test22 (a chain)
  undo     undoes the guest's move-up: Thursday's offer withdrawn, the guest moved back to Thursday
  end      withdraws what's still offered, cancels the bookings, empties the list, the rule off, the watch stopped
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

GUEST = "businessplan064@gmail.com"
T = lambda n: f"mpakaobed90+test{n}@gmail.com"  # noqa: E731


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=("setup", "a", "b", "check-b", "undo", "end"))
    ap.add_argument("base", nargs="?", default="https://api.cognex.dev")
    ap.add_argument("--week", default="2027-01-04")
    ap.add_argument("--guest", default=GUEST)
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

    def run_now():
        req = urllib.request.Request(f"{base}/v1/admin/app/automations/run", method="POST", data=b"{}",
                                     headers={"Content-Type": "application/json", "X-API-Key": dot["API_KEY"]})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return {"http_error": exc.code}

    def actions():
        return api("GET", "/app/v1/actions?limit=100")[1].get("actions", [])

    def show(since=None):
        acts = list(reversed(actions()))
        if since:
            acts = [x for x in acts if x["id"] not in since]
        for x in acts:
            print(f"  {x['kind']} [{x['status']}]: {x['words']}")
        return acts

    def until(pred, what, seconds=120):
        """Waits for the push notification to do its work (then once more by hand, in case it was missed)."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(5)
        print(f"  (no change after {seconds} s: running the automations by hand) {what}")
        run_now()
        time.sleep(5)
        return pred()

    def booked(email, day):
        got = api("GET", f"/app/v1/appointments?from={day}&to={day}")[1].get("appointments", [])
        return [x for x in got if any(c["email"].lower() == email.lower() for c in x.get("customers", []))]

    def book(email, name, day):
        rooms = api("GET", "/app/v1/rooms")[1]["rooms"]
        room = next(r for r in rooms if r["name"] == "Downtown 1")
        st, out = api("POST", "/app/v1/appointments", {"type": "cleaning", "start": f"{day}T15:00",
                                                       "end": f"{day}T15:45", "room_id": room["id"],
                                                       "customers": [{"email": email, "name": name}]})
        job = wait(api, out["job_id"]) if st == 201 and out.get("job_id") else {}
        print(f"  booked {name} {day} 15:00: HTTP {st}; notified {job.get('notified')}" + ("" if st == 201 else f" {out}"))
        return out.get("appointment")

    if a.phase == "setup":
        st, s = api("PUT", "/app/v1/automations/waitlist", {"mode": "auto", "batch": 2, "reply_minutes": 120})
        print(f"rule: {s.get('words')}")
        b1 = booked(a.guest, tue) or [book(a.guest, "Guest Test", tue)]
        b3 = booked(a.guest, thu) or [book(a.guest, "Guest Test", thu)]
        if not booked(T(20), wed):
            book(T(20), "Test 20", wed)
        have = {(w["email"].lower(), tuple(w["days"] or [])) for w in api("GET", "/app/v1/waitlist")[1]["waitlist"]}
        for email, name, days, extra in ((T(18), "Test 18", ["TU"], {}), (T(19), "Test 19", ["TU"], {}),
                                         (a.guest, "Guest Test", ["WE"], {"move_from": b3[0]["id"]}),
                                         (T(21), "Test 21", ["WE"], {}), (T(22), "Test 22", ["TH"], {})):
            if (email.lower(), tuple(days)) not in have:
                st, out = api("POST", "/app/v1/waitlist", {"email": email, "name": name, "type": "cleaning",
                                                           "days": days, **extra})
                print(f"  waiting: {name} {days}{' (giving up ' + str(thu) + ')' if extra else ''}: HTTP {st}")
        print("watch:", {k: v for k, v in run_now().items()})
        ok("setup", b1 and b1[0] and b3 and b3[0])
        print(f"\nNow, as {a.guest} in Gmail: open the invite for the cleaning on {tue:%a %d %b} 15:00 and answer No. "
              f"Then run 'a'.")
    elif a.phase == "a":
        ok("the Tuesday booking is freed (declined)", until(lambda: not booked(a.guest, tue), "decline"))
        acts = show()
        free = next((x for x in acts if x["kind"] == "free_slot"), None)
        offer = next((x for x in acts if x["kind"] == "offer" and T(18) in x["words"]), None)
        ok("... the guest isn't emailed", free and "not emailed" in free["words"] and
           not any(e["email"].lower() == a.guest.lower() for x in acts for e in x["emails"]), free and free["words"])
        ok("... offered to the first 2 who fit (+test18, +test19)", offer and T(19) in offer["words"])
    elif a.phase == "b":
        api("PUT", "/app/v1/automations/waitlist", {"mode": "ask"})
        mine = booked(T(20), wed)
        st, out = api("DELETE", f"/app/v1/appointments/{mine[0]['id']}")
        job = wait(api, out["job_id"]) if out.get("job_id") else {}
        print(f"  owner cancels Test 20 {wed} 15:00: HTTP {st}; notified {job.get('notified')}")
        items = [i for i in api("GET", "/app/v1/needs-you")[1]["items"] if i["kind"] == "automation_proposed"]
        for i in items:
            print(f"  needs you: {i['words']}")
        ok("ask first: a proposal in needs-you", items and "Guest Test" in items[-1]["words"])
        st, out = api("POST", f"/app/v1/actions/{items[-1]['action_id']}/confirm")
        print(f"  confirmed: HTTP {st}")
        for x in out.get("followed_by", []):
            print(f"  {x['kind']} [{x['status']}]: {x['words']}")
        ok("... offered to the guest and +test21", st == 200 and any("Guest Test" in x["words"] and T(21) in x["words"]
                                                                    for x in out.get("followed_by", [])))
        print(f"\nNow, as {a.guest} in Gmail: open the OFFER for {wed:%a %d %b} 15:00 and answer Yes. Then run 'check-b'.")
    elif a.phase == "check-b":
        ok("the guest moved up to Wednesday", until(lambda: bool(booked(a.guest, wed)), "accept"))
        acts = show()
        bk = next((x for x in acts if x["kind"] == "book" and x["status"] == "done"), None)
        ok("... one update to the guest; +test21 told it's gone", bk and "(update: new time)" in bk["words"] and
           f"{T(21)}> (cancellation: taken)" in bk["words"], bk and bk["words"])
        ok("... Thursday no longer theirs", not booked(a.guest, thu))
        chain = next((x for x in acts if x["kind"] == "offer" and T(22) in x["words"]), None)
        ok("... their Thursday offered to +test22 (a chain)", chain, chain and chain["words"])
    elif a.phase == "undo":
        bk = next(x for x in actions() if x["kind"] == "book" and x["status"] == "done")
        st, p = api("GET", f"/app/v1/actions/{bk['id']}/undo")
        print(f"  undo preview: {p.get('words')}")
        st, out = api("POST", f"/app/v1/actions/{bk['id']}/undo")
        print(f"  undo: HTTP {st}; {(out.get('undo') or {}).get('words') or out}")
        time.sleep(10)
        ok("the guest is back on Thursday", bool(booked(a.guest, thu)) and not booked(a.guest, wed))
    else:
        for x in actions():                       # withdraw offers still open (each one's undo)
            if x["kind"] == "offer" and x["status"] == "done" and x["undo"]:
                st, out = api("POST", f"/app/v1/actions/{x['id']}/undo")
                if st == 200:
                    print(f"  {out['undo']['words']}")
        for day in (mon, tue, wed, thu):
            for email in (a.guest, T(20)):
                for x in booked(email, day):
                    st, out = api("DELETE", f"/app/v1/appointments/{x['id']}")
                    job = wait(api, out["job_id"]) if out.get("job_id") else {}
                    print(f"  cancelled {email} {x['start']}: HTTP {st}; notified {job.get('notified')}")
        for w in api("GET", "/app/v1/waitlist")[1]["waitlist"]:
            api("DELETE", f"/app/v1/waitlist/{w['id']}")
        st, s = api("PUT", "/app/v1/automations/waitlist", {"mode": "off"})
        print(f"  rule: {s.get('words')}")
        req = urllib.request.Request(f"{base}/v1/admin/app/watch/stop", method="POST",
                                     data=json.dumps({"email": api("GET", "/app/v1/me")[1]["user"]["email"]}).encode(),
                                     headers={"Content-Type": "application/json", "X-API-Key": dot["API_KEY"]})
        with urllib.request.urlopen(req, timeout=120) as r:
            print("  watch stop:", r.read().decode())
        ok("cleaned up", not api("GET", "/app/v1/waitlist")[1]["waitlist"])
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
