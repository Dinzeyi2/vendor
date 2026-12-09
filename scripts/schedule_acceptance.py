"""The scheduling acceptance test against a Cognex server (default: STAGING_BASE from .env).

    python scripts/schedule_acceptance.py [BASE] [--report FILE]

As the customer SCHEDULE_CUSTOMER (default "schedule-acceptance"; one key per server, kept in .staging-runs/,
never printed), with credits (a grant of 100 to that test customer when its balance is under 10). Works on
staging and on production; the credit checks run only where billing is on:
  1. GET /v1/schedule/rules: the 8 rule blocks
  2. POST /v1/schedule/build: the dental group for a whole month (app/scheduling/samples.py). The response
     must be a schedule, and this script re-checks it locally against every hard rule (app/scheduling/check.py)
     plus the acceptance points one by one; it costs 2 credits
  3. the month with all 5 chairs on Saturdays: a conflict naming exactly the clashing rules, with suggestions
     (the first, applied, gives a schedule)
  4. repair: Dr. Patel away for a day; only Dr. Patel's slots that day change (re-checked locally)
  5. free slots around the month's bookings (none overlaps a booking or its buffer; fast), US holidays closed
  6. recurring slot templates (Thanksgiving left out) and one .ics calendar per person
  7. the dental group end to end: its rules in plain English -> translate (the hand-written blocks, said back
     in words) -> build -> the same checks as step 2 (skipped where the translator isn't configured)
  8. a request with an unknown person: 400 with the reason, and free
Prints PASS/FAIL per check; exit code 1 on any FAIL.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.scheduling import check as checker  # noqa: E402
from app.scheduling import samples  # noqa: E402
from app.scheduling.problem import parse  # noqa: E402


def env() -> dict:
    out = {}
    p = ROOT / ".env"
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return {**out, **{k: v for k, v in os.environ.items() if k.startswith(("STAGING_", "COGNEX_", "SCHEDULE_"))}}


def http(method, url, headers=None, body=None, timeout=180):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
            return r.status, json.loads(r.read() or b"null"), time.monotonic() - t0
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null"), time.monotonic() - t0
        except ValueError:
            return e.code, None, time.monotonic() - t0


def dental_checks(ok, req: dict, out: dict, pre: str = "") -> None:
    """The acceptance points on a built dental month, re-checked locally (shared by build and translate)."""
    p = parse(req)
    assign = defaultdict(list)
    for row in out["schedule"]:
        assign[row["slot"]].append(row["person"])
    local = checker.check(p, assign)
    ok(pre + "independent re-check: no hard rule broken", not local["violations"],
       "; ".join(v["words"] for v in local["violations"][:3]))
    rows = out["schedule"]
    from datetime import datetime
    wd = lambda r: datetime.fromisoformat(r["start"]).weekday()  # noqa: E731
    ok(pre + "Dr. Lee works Mon-Thu only", all(wd(r) < 4 for r in rows if r["person"] == "lee"))
    tia = [r for r in rows if r["person"] == "tia"]
    with_ok = all(any(o["person"] in ("patel", "kim") and o.get("location") == r.get("location")
                      and o["start"] < r["end"] and r["start"] < o["end"] for o in rows) for r in tia)
    ok(pre + "the trainee is always with Dr. Patel or Dr. Kim", tia and with_ok, f"{len(tia)} training slots")
    sats = defaultdict(set)
    for r in rows:
        if wd(r) == 5:
            sats[r["person"]].add(r["start"][:10])
    ok(pre + "at most 2 Saturdays per person in the month", all(len(v) <= 2 for v in sats.values()),
       ", ".join(f"{k} {len(v)}" for k, v in sorted(sats.items())))
    chairs = defaultdict(list)
    for r in rows:
        if r.get("resource"):
            chairs[r["resource"]].append((r["start"], r["end"]))
    gaps = [(datetime.fromisoformat(b[0]) - datetime.fromisoformat(a[1])).total_seconds() / 60
            for v in chairs.values() for a, b in zip(sorted(set(v)), sorted(set(v))[1:])
            if a[0][:10] == b[0][:10]]
    ok(pre + "15-minute buffer after each appointment", gaps and min(gaps) >= 15,
       f"smallest gap {min(gaps):g} min" if gaps else "no gaps")
    soft = [r for r in out["rules_met"] if r.get("soft")]
    ok(pre + "patients keep the same hygienist (soft, reported)", soft and soft[0]["of"] > 0,
       f"{soft[0]['kept']} of {soft[0]['of']} patients; soft score {out['soft_score']['percent']}%" if soft else "")
    ok(pre + "every hard rule is reported met", all(r["met"] for r in out["rules_met"] if not r.get("soft")))


DENTAL_TEXT = ("Every exam needs a dentist, every cleaning needs a hygienist, and every training session needs the "
               "trainee. Keep 15 minutes free after every appointment on each chair. Dr. Lee only works Monday to "
               "Thursday. The trainee always works with Dr. Patel or Dr. Kim. Nobody works more than 2 Saturdays a "
               "month. Patients should keep the same hygienist when possible.")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("base", nargs="?")
    ap.add_argument("--report", default=str(ROOT / ".staging-runs" / "schedule-acceptance.json"))
    a = ap.parse_args()
    e = env()
    base = (a.base or e.get("COGNEX_BASE") or e.get("STAGING_BASE") or "").rstrip("/")
    customer = e.get("SCHEDULE_CUSTOMER", "schedule-acceptance")
    site = {"Authorization": f"Bearer {e['WEBSITE_BACKEND_SECRET']}", "X-Customer-Id": customer}
    results, report = [], {"base": base}

    def ok(name, cond, detail=""):
        results.append((name, bool(cond)))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))

    st, health, _ = http("GET", f"{base}/health")
    print(f"{base}  commit {health.get('commit') if isinstance(health, dict) else health}")
    host = urllib.parse.urlparse(base).hostname or "server"
    key_file = ROOT / ".staging-runs" / f"{customer}@{host}.key"   # one key per server (gitignored, never printed)
    key = key_file.read_text().strip() if key_file.is_file() else None
    if key is None:
        st, body, _ = http("POST", f"{base}/v1/account/keys", site, {"name": "schedule acceptance"})
        if st not in (200, 201):
            print(f"creating the key failed: HTTP {st} {body}")
            return 1
        key = body["secret"]
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(key)
    st, bal, _ = http("GET", f"{base}/v1/account/credits", site)
    if st == 200 and bal["balance"] < 10:
        http("POST", f"{base}/v1/credits/grant", {"Authorization": f"Bearer {e['CREDITS_GRANT_SECRET']}"},
             {"customer_id": customer, "credits": 100, "payment_id": "acceptance-" + uuid.uuid4().hex,
              "purchased_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    pk = {"X-API-Key": key}
    credits = http("GET", f"{base}/v1/account/credits", site)[1]
    before, billing_on = credits["balance"], credits.get("billing_mode") != "off"

    st, rules, _ = http("GET", f"{base}/v1/schedule/rules")
    ok("GET /v1/schedule/rules lists the 8 rule blocks", st == 200 and len(rules.get("rules", [])) == 8, f"HTTP {st}")

    req = samples.month(2026, 3)
    st, out, secs = http("POST", f"{base}/v1/schedule/build", pk, req)
    report["build"] = out
    ok("the dental month builds", st == 200 and out.get("status") in ("optimal", "feasible"),
       f"HTTP {st}, status {out.get('status') if isinstance(out, dict) else out}, {secs:.1f} s, "
       f"{len(req['slots'])} slots")
    if st == 200 and out.get("schedule"):
        dental_checks(ok, req, out)
    after = http("GET", f"{base}/v1/account/credits", site)[1]["balance"]
    if billing_on:
        ok("a build costs 2 credits", before - after == 2, f"{before} -> {after}")
    else:   # BILLING_MODE is the owner's setting on Railway: nothing is charged anywhere
        print(f"[SKIP] a build costs 2 credits: billing is off on this server ({before} -> {after})")

    # repair: Dr. Patel is away on the first Tuesday; only that day changes, as little as possible
    if report.get("build", {}).get("schedule"):
        day = "2026-03-03"
        away = {"person_unavailable": {"person": "patel", "from": f"{day}T00:00", "to": "2026-03-04T00:00"}}
        had = [r for r in report["build"]["schedule"] if r["person"] == "patel" and r["start"].startswith(day)]
        st, rep, secs = http("POST", f"{base}/v1/schedule/repair", pk,
                             {**req, "current_schedule": report["build"]["schedule"], "change": away})
        report["repair"] = rep
        good = st == 200 and rep.get("status") in ("optimal", "feasible")
        ok("repair: Dr. Patel away on Tue 3 Mar", good, f"HTTP {st}, {rep.get('status') if isinstance(rep, dict) else rep}, "
           f"{secs:.1f} s, {rep.get('changed_assignments') if isinstance(rep, dict) else '?'} changed assignments")
        if good:
            from app.scheduling.repair import apply_changes
            p2 = parse(apply_changes({**req, "change": away})[0], internal=True)
            a2 = defaultdict(list)
            for row in rep["schedule"]:
                a2[row["slot"]].append(row["person"])
            local = checker.check(p2, a2)
            ok("... independent re-check: no hard rule broken", not local["violations"],
               "; ".join(v["words"] for v in local["violations"][:3]))
            ok("... Dr. Patel isn't scheduled that day",
               not [r for r in rep["schedule"] if r["person"] == "patel" and r["start"].startswith(day)])
            # Other people's slots may change too when a rule needs it (the trainee must work beside Dr. Patel
            # or Dr. Kim, so Dr. Kim may have to move to the trainee's clinic). What repair promises: only that
            # day, and the fewest changes, proven
            ok("... only that day changes, with the fewest changes (proven)",
               all(c["start"].startswith(day) for c in rep["changes"]) and rep.get("fewest_changes_proven") is True
               and rep["changed_assignments"] >= 2 * len(had),
               f"{len(had)} of Dr. Patel's slots, {rep['changed_assignments']} changed assignments; "
               + " | ".join(c["words"] for c in rep["changes"][:5]))

    # free slots for live booking: every appointment of the built month is a booking
    if report.get("build", {}).get("schedule"):
        seen, booked = set(), []
        for r in report["build"]["schedule"]:
            if r.get("resource") and r["slot"] not in seen:
                seen.add(r["slot"])
                booked.append({"resource": r["resource"], "start": r["start"], "end": r["end"]})
        chairs = [x["id"] for x in req["resources"]]
        fs = {"resources": chairs, "bookings": booked, "slot_length": 45, "step": 15, "buffer_after": 15,
              "window": {"start": "2026-03-01T00:00", "end": "2026-04-01T00:00"},
              "open_hours": [{"days": ["MO", "TU", "WE", "TH", "FR"], "from": "08:00", "to": "17:00"}],
              "closed_on_holidays": "US", "limit": 10000}
        st, free, secs = http("POST", f"{base}/v1/schedule/free_slots", pk, fs)
        good = st == 200 and isinstance(free, dict) and free.get("count", 0) > 0
        ok("free slots around the month's bookings", good,
           f"HTTP {st}, {free.get('count') if isinstance(free, dict) else free} open slots, search "
           f"{free.get('search_ms') if isinstance(free, dict) else '?'} ms on the server, {secs:.2f} s round trip")
        if good:
            from datetime import datetime as _dt, timedelta as _td
            by_res = defaultdict(list)
            for b in booked:
                by_res[b["resource"]].append((_dt.fromisoformat(b["start"]), _dt.fromisoformat(b["end"]) + _td(minutes=15)))
            clashes = [f for f in free["free"]
                       if any(s < _dt.fromisoformat(f["end"]) + _td(minutes=15) and _dt.fromisoformat(f["start"]) < e
                              for s, e in by_res[f["resource"]])]
            ok("... none overlaps a booking or its 15-minute buffer", not clashes, f"{len(clashes)} clashes")
            ok("... the search is fast enough for live booking", free["search_ms"] < 50, f"{free['search_ms']} ms")
        st, july, _ = http("POST", f"{base}/v1/schedule/free_slots", pk,
                           {"resources": ["chair"], "slot_length": 60, "window": {"start": "2026-07-01T00:00",
                                                                                   "end": "2026-07-08T00:00"},
                            "open_hours": [{"days": ["MO", "TU", "WE", "TH", "FR"], "from": "09:00", "to": "12:00"}],
                            "closed_on_holidays": "US"})
        days = sorted({f["start"][:10] for f in (july or {}).get("free", [])})
        ok("public holidays are closed (US, July 2026)",
           st == 200 and {"date": "2026-07-03", "why": "Independence Day (observed)"} in july.get("closed", [])
           and "2026-07-03" not in days, f"closed {july.get('closed') if isinstance(july, dict) else july}; open days {days}")

    # recurring slot templates around Thanksgiving, and one .ics calendar per person
    tpl = {"people": [{"id": "lee", "name": "Dr. Lee", "skills": ["dentist"]},
                      {"id": "kim", "name": "Dr. Kim", "skills": ["dentist"]}],
           "resources": [{"id": "chair-1", "type": "chair", "location": "downtown"}],
           "slot_templates": [{"id": "exam", "repeat": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "from": "2026-11-23",
                               "until": "2026-11-27", "start": "09:00", "end": "09:45", "resource": "chair-1",
                               "type": "exam"}],
           "closed_on_holidays": "US",
           "rules": [{"rule": "requires", "slot_type": "exam", "count": 1, "skill": "dentist"},
                     {"rule": "available", "person": "lee", "days": ["MO", "TU", "WE"]}],
           "ics": True}
    st, out, _ = http("POST", f"{base}/v1/schedule/build", pk, tpl)
    dates = sorted(r["start"][:10] for r in (out or {}).get("schedule", []))
    ok("slot templates repeat and skip Thanksgiving", st == 200 and dates == ["2026-11-23", "2026-11-24", "2026-11-25",
                                                                                "2026-11-27"], f"{dates}")
    cal = (out or {}).get("ics") or {}
    events = {pid: text.count("BEGIN:VEVENT") for pid, text in cal.items()}
    rows = defaultdict(int)
    for r in (out or {}).get("schedule", []):
        rows[r["person"]] += 1
    ok("one .ics calendar per person with their slots", cal and events == dict(rows)
       and all("SUMMARY:Exam (chair-1)" in t for t in cal.values()), f"{events}")

    # all 5 chairs on Saturdays: impossible. The answer must name exactly the clashing rules, in words, with
    # suggestions; the first one, applied, must give a schedule
    full = samples.month(2026, 3, saturday_chairs=5)
    st, out, secs = http("POST", f"{base}/v1/schedule/build", pk, full)
    report["conflict"] = out
    c = (out or {}).get("conflicts") or {}
    ok("full Saturdays: a conflict naming exactly the clashing rules",
       st == 200 and out.get("status") == "conflict" and set(c.get("rules", [])) == {"cleaning-hygienist", "two-saturdays"}
       and c.get("minimal") is True, f"{secs:.1f} s: " + "; ".join(c.get("words", [])))
    sugs = (out or {}).get("suggestions") or []
    ok("... with 2-3 suggested changes", 1 <= len(sugs) <= 3, " | ".join(x["words"] for x in sugs))
    if sugs:
        ch = sugs[0]["change"]
        rules = [ch["replace_rule"] if r["id"] == ch.get("replace_rule", {}).get("id") else r
                 for r in full["rules"] if r["id"] != ch.get("remove_rule")]
        st, fixed, secs = http("POST", f"{base}/v1/schedule/build", pk, {**full, "rules": rules})
        ok("... and the first suggestion, applied, gives a schedule",
           st == 200 and fixed.get("status") in ("optimal", "feasible"), f"{fixed.get('status')}, {secs:.1f} s")

    # the dental group end to end: its rules in plain English -> translate -> confirm -> build. The blocks must
    # be the hand-written ones, and the schedule built from them must pass the same checks as above
    month = samples.month(2026, 3)
    context = {"people": month["people"], "resources": month["resources"], "slots": month["slots"],
               "group_label": "patient"}
    before_tr = http("GET", f"{base}/v1/account/credits", site)[1]["balance"]
    st, tr, secs = http("POST", f"{base}/v1/schedule/translate", pk, {"text": DENTAL_TEXT, "context": context})
    report["translate"] = tr
    if st == 503:
        print(f"[SKIP] translate: {(tr or {}).get('error')} on this server")
    else:
        good = st == 200 and tr.get("status") == "ready"
        ok("translate: the dental rules in plain English", good,
           f"HTTP {st}, {tr.get('status') if isinstance(tr, dict) else tr}, {secs:.1f} s, "
           f"{len((tr or {}).get('added', []))} blocks")
        if good:
            from scripts.translator_eval import normal
            got = sorted(normal(r) for r in tr["rules"])
            want = sorted(normal(r) for r in month["rules"])
            ok("... the blocks are the hand-written acceptance rules", got == want,
               "" if got == want else f"missing {sorted(set(want) - set(got))}; extra {sorted(set(got) - set(want))}")
            print("    confirm: " + tr["confirm"].replace("\n", "\n             "))
            ok("... the confirmation says each rule in words, with patients",
               tr["confirm"].startswith("Is this right?") and len(tr["words"]) == 8
               and "each patient keeps the same hygienist" in tr["confirm"])
            st, built, secs = http("POST", f"{base}/v1/schedule/build", pk, {**month, "rules": tr["rules"]})
            report["translated_build"] = built
            ok("... confirmed, the translated rules build", st == 200 and built.get("status") in ("optimal", "feasible"),
               f"HTTP {st}, {built.get('status') if isinstance(built, dict) else built}, {secs:.1f} s")
            if st == 200 and built.get("schedule"):
                dental_checks(ok, {**month, "rules": tr["rules"]}, built, "... ")
        after_tr = http("GET", f"{base}/v1/account/credits", site)[1]["balance"]
        if billing_on:
            ok("... translate costs 1 credit and the build 2", before_tr - after_tr == 3, f"{before_tr} -> {after_tr}")

    after = http("GET", f"{base}/v1/account/credits", site)[1]["balance"]
    bad = {**samples.dental_group(days=1), "rules": [{"rule": "available", "person": "dr-who"}]}
    st, body, _ = http("POST", f"{base}/v1/schedule/build", pk, bad)
    ok("an unknown person: 400 with the reason", st == 400 and "unknown person 'dr-who'" in (body or {}).get("message", ""),
       f"HTTP {st} {(body or {}).get('message', '')[:120]}")
    ok("... and it is free", http("GET", f"{base}/v1/account/credits", site)[1]["balance"] == after)

    report["results"] = [{"check": n, "pass": p} for n, p in results]
    Path(a.report).parent.mkdir(parents=True, exist_ok=True)
    Path(a.report).write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    failed = [n for n, p in results if not p]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; FAILED: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
