"""Add GitHub repos to Cognex in bulk, and check the result of each one.

    python scripts/import_repos.py https://github.com/owner/repo ...        # as the operator (Cognex's own)
    python scripts/import_repos.py --file repos.txt                          # one URL per line, # comments ok
    python scripts/import_repos.py --choose owner/repo=function ...          # your choice for a repo that asked
    python scripts/import_repos.py --expect tests/import_regression.json     # regression run (fresh test customer)

For every repo it waits for the import, then calls each Ready operation through POST /v1/execute and
checks that it returns the documented result. Every repo ends up in one of four groups:

    READY        works now: the operation name, its inputs, and the verified example call
    CHOOSE       no documented example Cognex could check: pick one of the listed operations
                 (rerun with --choose owner/repo=<name>)
    UNSUPPORTED  needs something Cognex's workers don't have (GPU, folders of files, API keys,
                 conda/Docker); the repository's own words are quoted. Leave these out.
    FAILED       anything else, with the exact reason

Secrets come from .env (API_KEY, WEBSITE_BACKEND_SECRET, CREDITS_GRANT_SECRET) and are never printed.
COGNEX_BASE overrides the server (default: production).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = "https://vendor-production-41cd558f.up.railway.app"
MAX_ACTIVE = 3   # imports in progress per owner (the server's limit)


def _env() -> dict:
    env = {}
    path = ROOT / ".env"
    if path.is_file():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    import os
    env.update({k: v for k, v in os.environ.items() if k in ("API_KEY", "WEBSITE_BACKEND_SECRET",
                                                             "CREDITS_GRANT_SECRET", "COGNEX_BASE")})
    return env


ENV = _env()
BASE = ENV.get("COGNEX_BASE", BASE).rstrip("/")


def http(method: str, path: str, body=None, headers=None, timeout: float = 300):
    req = urllib.request.Request(BASE + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    for attempt in range(8):   # a dropped connection on our side shouldn't end the run
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw.decode("utf-8", "replace")[:300]}
        except OSError:
            if attempt == 7:
                raise
            time.sleep(10)


class Operator:
    """Cognex's own imports (owner cognex-operator): what you'd publish for every customer."""

    def __init__(self):
        self.h = {"X-API-Key": ENV["API_KEY"]}
        self.key = ENV["API_KEY"]

    def submit(self, url, entry=None, goal=None):
        return http("POST", "/v1/admin/imports", {"url": url, "retry": True, **({"entry_point": entry} if entry else {}),
                                                  **({"goal": goal} if goal else {})}, self.h)

    def get(self, import_id):
        return http("GET", f"/v1/admin/imports/{import_id}", headers=self.h)[1]

    def credits(self):
        return None


class TestCustomer:
    """A fresh test customer: every repo is imported from scratch (regression runs)."""

    def __init__(self, credits: int):
        self.c = f"importtest-batch-{uuid.uuid4().hex[:8]}"
        self.site = {"Authorization": f"Bearer {ENV['WEBSITE_BACKEND_SECRET']}", "X-Customer-Id": self.c}
        st, k = http("POST", "/v1/account/keys", {"name": "batch import"}, self.site)
        assert st == 201, (st, k)
        self.key = k["secret"]
        st, g = http("POST", "/v1/credits/grant", {"customer_id": self.c, "credits": credits,
                                                   "payment_id": f"{self.c}-test", "type": "welcome"},
                     {"Authorization": f"Bearer {ENV['CREDITS_GRANT_SECRET']}"})
        assert st == 201, (st, g)

    def submit(self, url, entry=None, goal=None):
        return http("POST", "/v1/account/imports", {"url": url, **({"entry_point": entry} if entry else {}),
                                                    **({"goal": goal} if goal else {})}, self.site)

    def get(self, import_id):
        return http("GET", f"/v1/account/imports/{import_id}", headers=self.site)[1]

    def credits(self):
        return http("GET", "/v1/account/credits", headers=self.site)[1].get("balance")


def repo_of(url: str) -> str:
    return url.rstrip("/").split("github.com/")[-1].removesuffix(".git")


def verify(owner, imp) -> dict:
    """Call the Ready operation with its documented example; it must return the documented result."""
    task = imp["example_request"]["body"]["tasks"][0]
    expected = ((imp.get("example_response") or {}).get("results") or [{}])[0].get("output")
    before = owner.credits()
    st, res = http("POST", "/v1/execute", {"tasks": [{"id": "1", "operation": task["operation"],
                                                     "inputs": task["inputs"]}]}, {"X-API-Key": owner.key}, timeout=900)
    r = (res.get("results") or [{}])[0]
    out = {"status": r.get("status"), "matches": r.get("output") == expected, "error": r.get("error")}
    if before is not None:
        out["credits"] = f"{before} -> {owner.credits()}"
    return out


def short(value, n=110) -> str:
    if isinstance(value, dict) and "image_png_base64" in value:
        value = {"image": f"PNG {value.get('shape') or value.get('size')}"}
    s = json.dumps(value, ensure_ascii=False)
    return s if len(s) <= n else s[: n - 1] + "…"


def classify(imp: dict) -> str:
    if imp.get("status") == "ready":
        return "READY" if imp.get("_verified", {}).get("matches") else "FAILED"
    code = (imp.get("failure") or {}).get("code")
    if code in ("choose_operation", "multiple_entry_points"):
        return "CHOOSE"
    if code in ("unsupported_requirement", "runtime_not_available", "repo_too_large", "insufficient_resources"):
        return "UNSUPPORTED"
    return "FAILED"


def describe(repo: str, imp: dict) -> list:
    group, f = classify(imp), imp.get("failure") or {}
    lines = []
    if group == "READY":
        task = imp["example_request"]["body"]["tasks"][0]
        out = (((imp.get("example_response") or {}).get("results") or [{}])[0]).get("output")
        lines.append(f"  operation {imp['operation']}  ({imp.get('function')})   path: {imp.get('path') or '-'}"
                     + ("  [auto-wrapped]" if imp.get("auto_wrapped") else ""))
        lines.append(f"  inputs    {short(task['inputs'])}")
        lines.append(f"  returns   {short(out)}   [verified through /v1/execute"
                     + (f", credits {imp['_verified']['credits']}" if imp["_verified"].get("credits") else "") + "]")
    elif group == "CHOOSE":
        d = f.get("details") or {}
        ops = d.get("operations") or [{"name": n} for n in d.get("candidates") or []]
        lines.append("  no documented example Cognex could check; pick one:")
        for o in ops[:8]:
            lines.append(f"    - {o.get('signature') or o['name']}" + (f"  — {o['summary']}" if o.get("summary") else ""))
        if ops:
            lines.append(f"  then: python scripts/import_repos.py --choose \"{repo}={ops[0]['name']}\"   (with your pick)")
    elif group == "UNSUPPORTED":
        reqs = (f.get("details") or {}).get("requirements") or []
        if reqs:
            for r in reqs:
                lines.append(f"  needs: {r['why']}")
                lines.append(f"         the repository says: “{r['evidence'][:160]}”")
        else:
            lines.append(f"  {f.get('code')}: {f.get('reason', '')[:300]}")
    else:
        if imp.get("status") == "ready":
            v = imp.get("_verified") or {}
            lines.append(f"  Ready, but /v1/execute returned {v.get('status')} {v.get('error') or ''} instead of the "
                         f"documented result")
        else:
            lines.append(f"  {f.get('code')}: {f.get('reason', imp.get('raw', ''))[:400]}")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("urls", nargs="*", help="GitHub repository URLs")
    ap.add_argument("--file", help="a file with one GitHub URL per line")
    ap.add_argument("--choose", action="append", default=[], metavar="OWNER/REPO=NAME",
                    help="the operation to use for a repo that asked you to choose")
    ap.add_argument("--goal", action="append", default=[], metavar="OWNER/REPO=TEXT",
                    help="plain English: what the operation should do (steers discovery; no entry point needed)")
    ap.add_argument("--expect", help="regression expectations (JSON); runs under a fresh test customer")
    ap.add_argument("--test-customer", action="store_true", help="import under a fresh test customer, not the operator")
    ap.add_argument("--report", help="write the full results as JSON here")
    ap.add_argument("--wait", type=int, default=5400, help="seconds to wait for all imports (default 5400)")
    ap.add_argument("--one-at-a-time", action="store_true", help="submit the next repo only when the last finished")
    ap.add_argument("--compare", help="an earlier --report: list every repo that is worse now (no longer Ready, "
                                      "or Ready with a different operation)")
    args = ap.parse_args()
    active = 1 if args.one_at_a_time else MAX_ACTIVE

    expect = json.loads(Path(args.expect).read_text()) if args.expect else None
    urls = list(args.urls)
    if args.file:
        urls += [l.split("#")[0].strip() for l in Path(args.file).read_text().splitlines() if l.split("#")[0].strip()]
    if expect:
        urls += [f"https://github.com/{r['repo']}" for r in expect["repos"]]
    urls = list(dict.fromkeys(u if u.startswith("http") else f"https://github.com/{u}" for u in urls))
    if not urls:
        ap.error("give at least one GitHub URL (or --file / --expect)")
    choices = dict(c.split("=", 1) for c in args.choose)
    goals = dict(g.split("=", 1) for g in args.goal)
    for r in (expect or {}).get("repos", []):   # regression entries can submit an entry point, as a website would
        if r.get("entry_point"):
            choices.setdefault(r["repo"], r["entry_point"])
        if r.get("goal"):
            goals.setdefault(r["repo"], r["goal"])

    health = http("GET", "/health")[1]
    owner = TestCustomer(credits=len(urls) + 5) if (expect or args.test_customer) else Operator()
    print(f"server {BASE} commit {health.get('commit')} | importing {len(urls)} repo(s) as "
          f"{'a fresh test customer' if isinstance(owner, TestCustomer) else 'the operator'}\n", flush=True)

    ids, results, queue = {}, {}, list(urls)
    t0 = time.time()
    while len(results) < len(urls) and time.time() - t0 < args.wait:
        while queue and len([u for u in ids if u not in results]) < active:   # Cognex runs 3 per owner
            url = queue[0]
            st, imp = owner.submit(url, choices.get(repo_of(url)), goals.get(repo_of(url)))
            if st == 429 or imp.get("error") == "too_many_active_imports":
                break                                                     # wait for one to finish
            queue.pop(0)
            if st >= 400:
                results[url] = {"status": "rejected", "failure": {"code": imp.get("error"), "reason": imp.get(
                    "message") or json.dumps(imp)[:300]}}
                print(f"[{time.time() - t0:5.0f}s] {'FAILED':11s} {repo_of(url)} (rejected)", flush=True)
            else:
                ids[url] = imp["id"]
        for url, iid in list(ids.items()):
            if url in results:
                continue
            imp = owner.get(iid)
            if imp.get("status") in ("ready", "failed"):
                if imp["status"] == "ready":
                    imp["_verified"] = verify(owner, imp)
                results[url] = imp
                print(f"[{time.time() - t0:5.0f}s] {classify(imp):11s} {repo_of(url)}", flush=True)
        time.sleep(10)
    for url in urls:
        results.setdefault(url, {"status": "timeout", "failure": {"code": "timeout", "reason": "still importing"}})

    groups = {"READY": [], "CHOOSE": [], "UNSUPPORTED": [], "FAILED": []}
    for url in urls:
        groups[classify(results[url])].append(url)
    print()
    for group, members in groups.items():
        if not members:
            continue
        print(f"== {group} ({len(members)}) " + "=" * 60)
        for url in members:
            print(f"{repo_of(url)}")
            for line in describe(repo_of(url), results[url]):
                print(line)
        print()
    print(f"ready {len(groups['READY'])}, choose {len(groups['CHOOSE'])}, unsupported {len(groups['UNSUPPORTED'])}, "
          f"failed {len(groups['FAILED'])} of {len(urls)}")
    if args.report:
        Path(args.report).write_text(json.dumps({repo_of(u): results[u] for u in urls}, indent=1, default=str),
                                     encoding="utf-8")

    worse = compare(args.compare, {repo_of(u): results[u] for u in urls}) if args.compare else []
    if args.compare:
        print("\ncompared with " + args.compare + ": " + ("nothing is worse" if not worse else
                                                           "WORSE:\n  " + "\n  ".join(worse)))
        known = known_issues(args.compare, {repo_of(u): results[u] for u in urls})
        if known:
            print("known issues (accepted, not counted as worse):\n  " + "\n  ".join(known))
    if expect:   # regression: what worked must keep working; other changes are listed
        regressions, changes = [], []
        for r in expect["repos"]:
            got = classify(results[f"https://github.com/{r['repo']}"])
            if r["expect"] == "READY" and got != "READY":
                regressions.append(f"{r['repo']}: expected READY, got {got}")
            elif got != r["expect"]:
                changes.append(f"{r['repo']}: {r['expect']} -> {got}")
        print("\nregression check: " + ("OK, everything that worked still works" if not regressions else
                                         "REGRESSIONS:\n  " + "\n  ".join(regressions)))
        if changes:
            print("changed (not regressions):\n  " + "\n  ".join(changes))
        return 1 if regressions or worse else 0
    return 1 if worse else 0


def known_issues(path: str, now: dict) -> list:
    """Baseline entries marked `known_issue` (accepted, still to fix): each with what it gives now, so the issue
    stays visible on every run until the fix lands and the baseline is saved again."""
    before = json.loads(Path(path).read_text(encoding="utf-8"))
    return [f"{repo}: {old['known_issue']} (baseline {old.get('function')}; now "
            f"{(now.get(repo) or {}).get('function') or classify(now[repo]) if repo in now else 'not run'})"
            for repo, old in before.items() if old.get("known_issue")]


def compare(path: str, now: dict) -> list:
    """Repos worse than in an earlier report: Ready before and not now, or Ready with another operation.
    A baseline entry marked `known_issue` is compared like any other (it is the accepted result)."""
    before = json.loads(Path(path).read_text(encoding="utf-8"))
    out = []
    for repo, old in before.items():
        new = now.get(repo)
        if new is None or old.get("status") != "ready":
            continue
        if new.get("status") != "ready":
            out.append(f"{repo}: was Ready ({old.get('function')}), now {classify(new)}: "
                       f"{((new.get('failure') or {}).get('reason') or '')[:160]}")
        elif (old.get("function") or "").split("(")[0] != (new.get("function") or "").split("(")[0]:
            out.append(f"{repo}: operation changed from {old.get('function')} to {new.get('function')}")
    return out


if __name__ == "__main__":
    sys.exit(main())
