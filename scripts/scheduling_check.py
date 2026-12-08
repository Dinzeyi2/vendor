"""The scheduling product on a Cognex server (default: STAGING_BASE from .env).

    python scripts/scheduling_check.py                 # import the repos (one at a time), set the collection
    COGNEX_BASE=https://... python scripts/scheduling_check.py   # the same on another server (production)
    python scripts/scheduling_check.py --list-only     # just show what the collection lists for the product key
    python scripts/scheduling_check.py --collection-only   # set the collection again, no imports

Steps, as the scheduling product's customer account (SCHEDULING_CUSTOMER, default "scheduling-product"):
  1. an API key for that customer (printed only as its prefix) and credits
  2. each repo imported with a plain-English goal, one at a time, waiting for Ready or a failure
  3. the `scheduling` collection (operator key): these repos in this order, less HELD_BACK, plus NATIVE
  4. GET /v1/operations?collection=scheduling with the product's key: the operations it lists
Secrets come from .env and are never printed. Writes a JSON report (--report).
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
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

REPOS = [
    ("google/or-tools", "solve a small constraint programming problem with the CP-SAT solver: integer variables "
                        "with bounds, linear constraints and an objective; return the status and the values"),
    ("dateutil/dateutil", "list the dates of a recurring event with rrule (frequency, start date, count or until, "
                          "weekdays) as ISO date-times"),
    ("vacanza/holidays", "public holidays for a country and year as a mapping of ISO date to holiday name"),
    ("scrapinghub/dateparser", "parse a date written in plain language, such as 'next Friday at 3pm' or "
                               "'in 2 weeks', into an ISO date-time"),
    ("rodrigo-arenas/pyworkforce", "agents needed per interval with Erlang C. Input: call volume (transactions per "
                                   "interval), average handling time, interval length, target answer time, target "
                                   "service level, shrinkage. Output: the positions needed and the service level "
                                   "achieved"),
    ("daffidwilde/matching", "Pair two groups from their ranked preference lists so nobody would rather swap "
                             "(stable marriage). Input: two dicts of name -> ranked list of names from the other "
                             "group. Output: the pairs as {name: name}."),
]
# icalendar was dropped: scheduling.build and scheduling.repair export .ics themselves ("ics": true).

# Imported, but kept out of the collection until its output is usable (reason shown when the collection is set).
HELD_BACK = {"daffidwilde/matching": "its pairs come back with object-text keys until the clean-dict-keys fix"}


NATIVE = ["scheduling.build", "scheduling.repair", "scheduling.free_slots", "scheduling.translate"]   # the scheduling module itself


def env() -> dict:
    out = {}
    p = ROOT / ".env"
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return {**out, **{k: v for k, v in os.environ.items() if k.startswith(("STAGING_", "COGNEX_", "SCHEDULING_"))}}


def http(method, url, headers=None, body=None, timeout=120):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list-only", action="store_true")
    ap.add_argument("--collection-only", action="store_true", help="set the collection without importing")
    ap.add_argument("--only", action="append", help="owner/repo to (re)import; default all")
    ap.add_argument("--retry", action="store_true", help="retry a failed import of the same commit")
    ap.add_argument("--report", default=str(ROOT / ".staging-runs" / "scheduling.json"))
    a = ap.parse_args()
    e = env()
    base = (e.get("COGNEX_BASE") or e.get("STAGING_BASE") or "").rstrip("/")
    if not base:
        print("set STAGING_BASE in .env (or COGNEX_BASE)")
        return 2
    customer = e.get("SCHEDULING_CUSTOMER", "scheduling-product")
    site = {"Authorization": f"Bearer {e['WEBSITE_BACKEND_SECRET']}", "X-Customer-Id": customer}
    op_hdr = {"X-API-Key": e["API_KEY"]}
    report = {"base": base, "customer": customer, "imports": {}}
    st, health = http("GET", f"{base}/health")
    print(f"{base}  commit {health.get('commit') if isinstance(health, dict) else health}")

    host = urllib.parse.urlparse(base).hostname or "server"
    key_file = ROOT / ".staging-runs" / f"{customer}@{host}.key"   # one per server; gitignored, never printed
    key = key_file.read_text().strip() if key_file.is_file() else None
    if key is None:
        st, body = http("POST", f"{base}/v1/account/keys", site, {"name": "scheduling product"})
        if st not in (200, 201):
            print(f"creating the key failed: HTTP {st} {body}")
            return 1
        key = body["secret"]
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(key)
        st, body = http("POST", f"{base}/v1/credits/grant", {"Authorization": f"Bearer {e['CREDITS_GRANT_SECRET']}"},
                        {"customer_id": customer, "credits": 500, "payment_id": "product-" + uuid.uuid4().hex,
                         "purchased_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
        print(f"key {key[:8]}… created; credits grant: HTTP {st}")
    pk = {"X-API-Key": key}

    if not a.list_only:
        for repo, goal in ([] if a.collection_only else REPOS):
            if a.only and repo not in a.only:
                continue
            st, body = http("POST", f"{base}/v1/account/imports", site,
                            {"url": f"https://github.com/{repo}", "goal": goal, "retry": a.retry})
            if st not in (200, 202):
                print(f"{repo}: submit failed HTTP {st} {body}")
                report["imports"][repo] = {"submit": st, "body": body}
                continue
            iid, t0 = body["id"], time.monotonic()
            while body.get("status") in ("queued", "running") and time.monotonic() - t0 < 3600:
                time.sleep(15)
                st, b2 = http("GET", f"{base}/v1/account/imports/{iid}", site)
                body = b2 if st == 200 else body
            f = body.get("failure") or {}
            print(f"{repo}: {body.get('status')}  {body.get('operation') or f.get('code')}  "
                  f"{body.get('function') or (f.get('reason') or '')[:300]}  ({round(time.monotonic() - t0)} s)")
            report["imports"][repo] = body

        items = [{"repo": r} for r, _ in REPOS if r not in HELD_BACK] + [{"operation": o} for o in NATIVE]
        for r, why in HELD_BACK.items():
            print(f"{r}: kept out of the collection ({why})")
        st, body = http("PUT", f"{base}/v1/admin/collections/scheduling", op_hdr,
                        {"title": "Scheduling", "items": items})
        print(f"collection scheduling: HTTP {st}")

    st, body = http("GET", f"{base}/v1/operations?collection=scheduling", pk)
    report["collection"] = body
    if st != 200:
        print(f"GET /v1/operations?collection=scheduling: HTTP {st} {body}")
    else:
        print(f"the scheduling catalog lists {body['count']}:")
        for o in body["operations"]:
            print(f"  {o['operation']}: {o.get('purpose', '')[:90]}")
    Path(a.report).parent.mkdir(parents=True, exist_ok=True)
    Path(a.report).write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    print(f"report: {a.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
