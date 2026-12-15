"""Watching our Google calendars on real Google (push notifications + incremental sync), on the test clinic.

    python scripts/app_watch_check.py start|check|end [BASE] [--day YYYY-MM-DD] [--guest EMAIL]

As APP_TEST_SESSION from .env (never printed), with the operator key API_KEY from .env (never printed):
  start   books a cleaning for "Watch Test" <--guest> on --day (default Tuesday 5 January
          2027) at 15:00 on Downtown 1 (Google sends the invite), then starts a push channel on every calendar
          of the business: what Google grants (or refuses) per calendar is printed
  (you)   signed in to Gmail as the guest, open the invite and answer "No"
  check   the notifications received per channel, and what changed since: PASS when our copy of the event shows
          the guest's "declined"
  end     stops the channels and cancels the booking
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from scripts.app_acceptance import Api, env  # noqa: E402
from scripts.app_chat import wait  # noqa: E402

# the guest must be a different Google account from the owner's (an alias of the owner, +testN, is the organizer
# itself): the owner's second account, approved by the owner for this test
GUEST = "businessplan064@gmail.com"


def operator(base: str, key: str, action: str, email: str) -> dict:
    req = urllib.request.Request(f"{base}/v1/admin/app/watch/{action}", method="POST",
                                 data=json.dumps({"email": email}).encode(),
                                 headers={"Content-Type": "application/json", "X-API-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return {"http_error": exc.code, "body": exc.read().decode(errors="replace")[:500]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=("start", "check", "end"))
    ap.add_argument("base", nargs="?", default="https://api.cognex.dev")
    ap.add_argument("--day", default="2027-01-05")
    ap.add_argument("--guest", default=GUEST)
    a = ap.parse_args()
    dot = env()
    if not dot.get("APP_TEST_SESSION") or not dot.get("API_KEY"):
        print("set APP_TEST_SESSION and API_KEY in .env")
        return 2
    api, base = Api(a.base, dot["APP_TEST_SESSION"]), a.base.rstrip("/")
    email = api("GET", "/app/v1/me")[1]["user"]["email"]
    op = lambda action: operator(base, dot["API_KEY"], action, email)  # noqa: E731

    def mine():
        got = api("GET", f"/app/v1/appointments?from={a.day}&to={a.day}")[1].get("appointments", [])
        return [x for x in got if any(c.get("email") == a.guest for c in x.get("customers", []))]

    if a.phase == "start":
        if not mine():
            rooms = api("GET", "/app/v1/rooms")[1]["rooms"]
            room = next(r for r in rooms if r["name"] == "Downtown 1")
            st, out = api("POST", "/app/v1/appointments", {
                "type": "cleaning", "start": f"{a.day}T15:00", "end": f"{a.day}T15:45", "room_id": room["id"],
                "customers": [{"email": a.guest, "name": "Watch Test"}]})
            print(f"booked {a.day} 15:00 on Downtown 1 for {a.guest}: HTTP {st}", "" if st == 201 else out)
            if st != 201:
                return 1
            job = wait(api, out["job_id"]) if out.get("job_id") else {}
            print(f"  published: {job.get('status')}; notified: {job.get('notified')}")
        t0 = time.monotonic()
        out = op("start")
        print(f"watch start ({time.monotonic() - t0:.1f} s): address {out.get('address')}")
        for c in out.get("channels", []):
            print(f"  watching {c['calendar']}: channel until {c['expires_at']}")
        for e in out.get("errors", []):
            print(f"  REFUSED {e['calendar']}: {e['error']}")
        if "http_error" in out:
            print(f"  {out}")
        print(f"\nNow, in Gmail: open the invite to {a.guest} ({a.day} 15:00) and answer No. Then run 'check'.")
        return 0 if out.get("channels") else 1

    if a.phase == "check":
        st = op("status")
        for c in st.get("channels", []):
            print(f"  {c['calendar']}: {c['received']} notification(s), last {c['last_state']} at {c['last_at']}")
        out = op("sync")
        for c in out.get("changed", []):
            print(f"  changed: {c['calendar']} {c['summary']!r} {c['start']} status={c['status']} ours={c['ours']} "
                  f"guests={c['attendees']} (updated {c['updated']})")
        print(f"  restarted: {out.get('restarted')}; not watched: {out.get('not_watched')}")
        declined = any(g["email"] == a.guest and g["response"] == "declined"
                       for c in out.get("changed", []) for g in c["attendees"])
        pushed = any(c["received"] > 1 for c in st.get("channels", []))   # more than Google's first 'sync'
        print(f"[{'PASS' if pushed else 'FAIL'}] a push notification arrived after the change")
        print(f"[{'PASS' if declined else 'FAIL'}] our copy of the event shows {a.guest} declined")
        return 0 if declined and pushed else 1

    print("watch stop:", op("stop"))
    for x in mine():
        st, out = api("DELETE", f"/app/v1/appointments/{x['id']}")
        job = wait(api, out["job_id"]) if out.get("job_id") else {}
        print(f"cancelled {x['start']}: HTTP {st}; notified: {job.get('notified')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
