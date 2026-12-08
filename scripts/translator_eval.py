"""The translator's evaluation set (tests/translator_eval.json) against a server with the real model.

    python scripts/translator_eval.py [BASE] [--only ID] [--report FILE]

BASE defaults to STAGING_BASE from .env; the key is STAGING_API_KEY (else API_KEY) from .env, never printed.
Each case sends its text (plus its context, rules and answers) to POST /v1/schedule/translate and compares:
  - exact: the status, the added blocks and the removed ids are what the case expects. Blocks are compared
    without ids, order or default values (scope "location", unit "slots", mode "get", weight 10...); a case
    that must ask also needs a question about its words.
  - valid: every returned block passes the build checks against the case's context.
  - asked: every case that must ask did ask (and named no block it should not have).
Acceptance (PLAN.md 11.4): exact >= 90%, valid 100%, asked 100%.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.errors import OperationError  # noqa: E402
from app.scheduling import problem as P  # noqa: E402
from app.scheduling import rules as R  # noqa: E402
from app.scheduling import translate as T  # noqa: E402

EVAL = ROOT / "tests" / "translator_eval.json"
UNORDERED = ("with", "people", "locations", "slots", "dates", "except_dates")


def _dotenv() -> dict:
    out = {}
    p = ROOT / ".env"
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def normal(block: dict) -> str:
    """A block without its id and default values, with lists in a fixed order."""
    props = R.SCHEMAS.get(block.get("rule"), {}).get("properties", {})
    out = {}
    for k, v in block.items():
        if k in ("id", "note"):
            continue
        if k in props and "default" in props[k] and props[k]["default"] == v:
            continue
        if k == "days":
            v = sorted(v, key=R.DAYS.index)
        elif k in UNORDERED:
            v = sorted(v)
        out[k] = v
    return json.dumps(out, sort_keys=True)


def judge(case: dict, res: dict, context: dict) -> dict:
    exp = case["expect"]
    added = [r for r in res.get("rules", []) if r["id"] in res.get("added", [])]
    got = Counter(normal(b) for b in added)
    options = exp.get("add_one_of") or [exp.get("add", [])]
    blocks_ok = any(got == Counter(normal(b) for b in want) for want in options)
    removed_ok = sorted(res.get("removed", [])) == sorted(exp.get("remove", []))
    status_ok = res.get("status") == exp["status"]
    asked_ok = True
    if "asks_about" in exp:
        words = exp["asks_about"].lower()
        asked_ok = any(words in (q.get("about", "") + " " + q.get("question", "")).lower()
                       for q in res.get("questions", []))
    n = T.vocabulary(context)
    invalid = []
    for i, r in enumerate(res.get("rules", [])):
        try:
            P.check_rule(r, i, n)
        except OperationError as exc:
            invalid.append(str(exc))
    return {"exact": status_ok and blocks_ok and removed_ok and asked_ok, "status_ok": status_ok,
            "blocks_ok": blocks_ok, "removed_ok": removed_ok, "asked_ok": asked_ok, "invalid": invalid}


def post(base: str, key: str, body: dict) -> tuple:
    host = urllib.parse.urlparse(base).hostname
    for _ in range(10):                      # ride out local DNS blips
        try:
            socket.getaddrinfo(host, 443)
            break
        except OSError:
            time.sleep(3)
    req = urllib.request.Request(base + "/v1/schedule/translate", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-API-Key": key})
    t = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=120) as r:  # noqa: S310 - our own server
            return r.status, json.loads(r.read()), time.monotonic() - t
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null"), time.monotonic() - t


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base", nargs="?")
    ap.add_argument("--only", action="append", help="case id (repeatable)")
    ap.add_argument("--report", default=str(ROOT / ".staging-runs" / "translator_eval.json"))
    a = ap.parse_args()
    dot = _dotenv()
    base = (a.base or os.environ.get("COGNEX_BASE") or dot.get("STAGING_BASE") or "").rstrip("/")
    key = os.environ.get("API_KEY") or dot.get("STAGING_API_KEY") or dot.get("API_KEY")
    if not base or not key:
        print("set STAGING_BASE and API_KEY in .env")
        return 2
    data = json.loads(EVAL.read_text(encoding="utf-8"))
    cases = [c for c in data["cases"] if not a.only or c["id"] in a.only]
    rows = []
    for c in cases:
        ctx = data["contexts"][c["context"]]
        body = {"text": c["text"], "context": ctx, **{k: c[k] for k in ("rules", "answers") if k in c}}
        st, res, secs = post(base, key, body)
        if st != 200:
            row = {"id": c["id"], "category": c["category"], "http": st, "error": res, "seconds": round(secs, 1),
                   "exact": False, "invalid": [], "asked_ok": "asks_about" not in c["expect"]}
        else:
            row = {"id": c["id"], "category": c["category"], "http": st, "seconds": round(secs, 1),
                   **judge(c, res, ctx), "response": res}
        rows.append(row)
        mark = "PASS" if row["exact"] else "MISS"
        print(f"[{mark}] {c['id']:22s} {row['seconds']:5.1f}s  {c['text'][:70]}", flush=True)
        if not row["exact"]:
            if st != 200:
                print(f"         HTTP {st}: {res}")
            else:
                added = [r for r in res["rules"] if r["id"] in res["added"]]
                print(f"         got {res['status']}: add {[normal(b) for b in added]} remove {res['removed']}")
                for q in res["questions"]:
                    print(f"         asked: {q['question']}")
                print(f"         want {c['expect']}")
    n = len(rows)
    exact = sum(r["exact"] for r in rows)
    blocks = sum(len(r.get("response", {}).get("rules", [])) for r in rows)
    invalid = sum(len(r["invalid"]) for r in rows)
    must_ask = [r for r in rows if "asks_about" in next(c for c in cases if c["id"] == r["id"])["expect"]]
    asked = sum(r["asked_ok"] and r.get("status_ok", False) for r in must_ask)
    by_cat = Counter(r["category"] for r in rows)
    ok_cat = Counter(r["category"] for r in rows if r["exact"])
    secs = sorted(r["seconds"] for r in rows)
    summary = {"base": base, "cases": n, "exact": exact, "exact_percent": round(100 * exact / n, 1) if n else 0,
               "blocks_returned": blocks, "invalid_blocks": invalid, "must_ask": len(must_ask), "asked": asked,
               "by_category": {k: f"{ok_cat[k]}/{v}" for k, v in by_cat.items()},
               "median_seconds": secs[len(secs) // 2] if secs else None, "max_seconds": secs[-1] if secs else None}
    passed = n and exact / n >= 0.9 and invalid == 0 and asked == len(must_ask)
    print(f"\nexact {exact}/{n} ({summary['exact_percent']}%), invalid blocks {invalid} of {blocks}, "
          f"asked {asked}/{len(must_ask)}, median {summary['median_seconds']} s, max {summary['max_seconds']} s")
    print("by category: " + ", ".join(f"{k} {v}" for k, v in summary["by_category"].items()))
    print("ACCEPTANCE " + ("PASSED" if passed else "NOT MET") + " (exact >= 90%, valid 100%, asked 100%)")
    Path(a.report).parent.mkdir(parents=True, exist_ok=True)
    Path(a.report).write_text(json.dumps({"summary": summary, "cases": rows}, indent=1), encoding="utf-8")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
