"""Texting on real Twilio, with the owner's own phone, as APP_TEST_SESSION from .env (never printed).

    python scripts/app_sms_check.py link +1XXXXXXXXXX [BASE]   texts a 6-digit code to that phone
    python scripts/app_sms_check.py verify 123456 [BASE]       links the phone with the code it got
    python scripts/app_sms_check.py status [BASE]              the linked phone, texts today, and the thread's
                                                               last messages (what came and went by text)
    python scripts/app_sms_check.py end [BASE]                 unlinks the phone

BASE defaults to STAGING_BASE from .env. Between verify and status the owner texts the Breachs number.
"""
from __future__ import annotations

import sys

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from scripts.app_acceptance import Api, env  # noqa: E402


def main() -> int:
    args = sys.argv[1:]
    if not args or args[0] not in ("link", "verify", "status", "end"):
        print(__doc__)
        return 2
    phase, rest = args[0], args[1:]
    value = rest.pop(0) if phase in ("link", "verify") and rest else None
    if phase in ("link", "verify") and not value:
        print(__doc__)
        return 2
    dot = env()
    base = (rest[0] if rest else dot.get("STAGING_BASE", "")).rstrip("/")
    if not dot.get("APP_TEST_SESSION") or not base:
        print("set APP_TEST_SESSION and STAGING_BASE in .env")
        return 2
    api = Api(base, dot["APP_TEST_SESSION"])
    print("signed in as", api("GET", "/app/v1/me")[1]["user"]["email"], "on", base)
    if phase == "link":
        print(*api("PUT", "/app/v1/phone", {"phone": value}))
    elif phase == "verify":
        print(*api("POST", "/app/v1/phone/verify", {"code": value}))
    elif phase == "end":
        print(*api("DELETE", "/app/v1/phone"))
    else:
        print(*api("GET", "/app/v1/phone"))
        msgs = api("GET", "/app/v1/thread")[1].get("messages", [])[-12:]
        for m in msgs:
            via = " (text)" if (m.get("data") or {}).get("via") == "sms" else ""
            print(f"\n[{m.get('role')}{via}] {m.get('text')}")
            if m.get("role") != "owner" and m.get("sms"):
                print(f"  as a text: {m['sms']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
