"""The check every change passes on staging before it is merged into main (production deploys main).

    python scripts/staging_check.py [--save-baseline]

Runs against the staging server, one import at a time:
  1. the acceptance repos      tests/import_acceptance.json
  2. the regression repos      tests/import_regression.json
  3. the built-in operations   scripts/smoke_test.py
  4. the scheduling acceptance scripts/schedule_acceptance.py (the dental group: build, repair, conflict,
     free slots, templates, .ics)
and compares each import with the saved baseline (tests/baselines/*.json): a repo that was Ready and
isn't any more, or is Ready with a different operation, is worse. Exit code 0 only when nothing is worse
and the expectations and built-ins pass. --save-baseline then stores this run's reports as the baseline.

Staging comes from .env: STAGING_BASE (its URL) and, if staging has its own secrets, STAGING_API_KEY,
STAGING_WEBSITE_BACKEND_SECRET, STAGING_CREDITS_GRANT_SECRET (else the production values are used).
Secrets are passed to the child scripts through the environment and never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINES = ROOT / "tests" / "baselines"
SUITES = [("acceptance", ROOT / "tests" / "import_acceptance.json", 7200),
          ("regression", ROOT / "tests" / "import_regression.json", 10800)]
KEYS = ("API_KEY", "WEBSITE_BACKEND_SECRET", "CREDITS_GRANT_SECRET")


def _dotenv() -> dict:
    env = {}
    path = ROOT / ".env"
    if path.is_file():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--save-baseline", action="store_true", help="store this run's reports as the baseline if clean")
    ap.add_argument("--out", default=str(ROOT / ".staging-runs"), help="where this run's reports go")
    ap.add_argument("--only", choices=[s[0] for s in SUITES], help="run one suite only")
    args = ap.parse_args()

    dot = _dotenv()
    base = (os.environ.get("STAGING_BASE") or dot.get("STAGING_BASE") or "").rstrip("/")
    if not base:
        print("STAGING_BASE is not set: add the staging URL to .env (! notepad .env)")
        return 2
    if "vendor-production" in base:
        print("STAGING_BASE points at production; it must be the staging server")
        return 2
    child = {**os.environ, "COGNEX_BASE": base}
    for k in KEYS:
        value = os.environ.get("STAGING_" + k) or dot.get("STAGING_" + k) or dot.get(k)
        if value:
            child[k] = value
    with urllib.request.urlopen(base + "/health", timeout=30) as resp:   # noqa: S310 - our own server
        commit = json.loads(resp.read()).get("commit")
    out = Path(args.out) / time.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    print(f"staging {base} commit {commit} | reports in {out}\n", flush=True)

    ok = True
    for name, expect, wait in SUITES:
        if args.only and name != args.only:
            continue
        report = out / f"{name}.json"
        cmd = [sys.executable, str(ROOT / "scripts" / "import_repos.py"), "--expect", str(expect), "--one-at-a-time",
               "--wait", str(wait), "--report", str(report)]
        if (BASELINES / f"{name}.json").is_file():
            cmd += ["--compare", str(BASELINES / f"{name}.json")]
        print(f"== {name} ==", flush=True)
        code = subprocess.run(cmd, env=child, cwd=ROOT).returncode
        print(f"== {name}: {'clean' if code == 0 else 'WORSE or failed expectations'}\n", flush=True)
        ok = ok and code == 0
    if not args.only:
        print("== built-in operations ==", flush=True)
        code = subprocess.run([sys.executable, str(ROOT / "scripts" / "smoke_test.py"), base], env=child,
                              cwd=ROOT).returncode
        print(f"== built-ins: {'clean' if code == 0 else 'FAILED'}\n", flush=True)
        ok = ok and code == 0
        print("== scheduling acceptance ==", flush=True)
        code = subprocess.run([sys.executable, str(ROOT / "scripts" / "schedule_acceptance.py"), base,
                               "--report", str(out / "scheduling.json")], env=child, cwd=ROOT).returncode
        print(f"== scheduling: {'clean' if code == 0 else 'FAILED'}\n", flush=True)
        ok = ok and code == 0

    print(f"staging check on {commit}: " + ("CLEAN, safe to merge into main" if ok else "NOT clean, don't merge"))
    if ok and args.save_baseline:
        BASELINES.mkdir(parents=True, exist_ok=True)
        for name, _, _ in SUITES:
            if (out / f"{name}.json").is_file():
                shutil.copyfile(out / f"{name}.json", BASELINES / f"{name}.json")
        print(f"saved as the baseline in {BASELINES}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
