"""The model's plan in the tests (plan.py): a fake written with the request's fields (kind, customer_words,
staff_words, setup_op...) becomes the complete plan the real model returns, picking ids by name from the business
the model is shown, as the model does. Only the model is faked; everything after it is the real code."""
import re
from typing import Any, Dict, List

DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


def _section(msg: str, title: str) -> List[str]:
    m = re.search(r"## " + re.escape(title) + r"[^\n]*\n(.*?)(?:\n\n|$)", msg, re.S)
    return [x[2:] for x in (m.group(1).splitlines() if m else []) if x.startswith("- ")]


def _items(msg: str, title: str) -> List[Dict[str, str]]:
    out = []
    for line in _section(msg, title):
        if ":" not in line:
            continue
        i, rest = line.split(":", 1)
        out.append({"id": i.strip(), "name": re.split(r" \(| <|, ", rest.strip())[0].strip()})
    return out


def _tok(s: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (s or "").lower()) if t not in ("dr", "the", "a", "an", "mr", "mrs", "ms")]


def _find(words: str, items: List[Dict[str, str]]) -> List[Dict[str, str]]:
    w = set(_tok(words))
    if not w:
        return []
    exact = [x for x in items if set(_tok(x["name"])) == w or x["id"] == words]
    return exact or [x for x in items if w <= set(_tok(x["name"]))]


def _rooms(said: str, rooms: List[Dict[str, str]]) -> List[str]:
    """The rooms the words name, as the model gives them: ids, or the words for one the business doesn't have."""
    from app.enduser import chat as C
    if not said or "any" in said.lower():
        return []
    got = C.rooms_said(said, rooms)
    return list(got) if got else [said]


def plan_from(kw: Dict[str, Any], msg: str) -> Dict[str, Any]:
    staff, rooms = _items(msg, "Staff"), _items(msg, "Resources")
    customers = _items(msg, "Known customers")
    p: Dict[str, Any] = {"continues": bool(kw.get("continues")), "kind": kw.get("kind", "add"), "new_staff": [],
                         "new_resources": [], "new_services": [], "changes": [], "rules": kw.get("also_rules", ""),
                         "customer": kw.get("customer", ""), "new_customer_name": kw.get("new_customer_name", ""),
                         "new_customer_email": kw.get("new_customer_email", ""), "appointment": kw.get("appointment", ""),
                         "type": kw.get("type", ""), "staff": kw.get("staff", ""),
                         "same_as_last": bool(kw.get("same_as_last")), "away": kw.get("unavailable", ""),
                         "from_day": kw.get("from_day", ""), "to_day": kw.get("to_day", ""),
                         "day_part": kw.get("day_part", "any"), "earliest_time": kw.get("earliest_time", ""),
                         "latest_time": kw.get("latest_time", ""), "missing": list(kw.get("questions") or []),
                         "cant": ""}
    people = {x["name"].lower(): x for x in kw.get("people") or []}

    def new_staff(name: str, role: str = "", email: str = "", no_email: bool = False) -> str:
        x = people.get(name.lower(), {})
        role = role or x.get("role", "")
        if not any(s["name"].lower() == name.lower() for s in p["new_staff"]):
            p["new_staff"].append({"name": name, "roles": [r.strip() for r in re.split(r",| and ", role) if r.strip()],
                                   "email": email or x.get("email", ""), "no_email": no_email or bool(x.get("no_email"))})
        return name

    if kw.get("customer_words") and not p["customer"]:
        hit = _find(kw["customer_words"], customers)
        if len(hit) == 1:
            p["customer"] = hit[0]["id"]
        elif not hit and p["kind"] == "add":
            p["customer"] = "new"
            p["new_customer_name"] = p["new_customer_name"] or kw["customer_words"]
        elif not hit:
            p["new_customer_name"] = kw["customer_words"]
    if kw.get("staff_words") and not p["staff"] and not kw.get("setup_op"):
        hit = _find(kw["staff_words"], staff)
        p["staff"] = hit[0]["id"] if len(hit) == 1 else new_staff(kw["staff_words"].strip())
    if kw.get("unavailable_words") and not p["away"]:
        hit = _find(kw["unavailable_words"], staff)
        rhit = _find(kw["unavailable_words"], rooms)
        p["away"] = f"staff:{hit[0]['id']}" if len(hit) == 1 else f"resource:{rhit[0]['id']}" if len(rhit) == 1 \
            else new_staff(kw["unavailable_words"].strip())
    if p["kind"] == "absence" and not p["away"] and p["staff"]:       # who is away, by id
        p["away"], p["staff"] = (p["staff"] if ":" in p["staff"] else f"staff:{p['staff']}"), ""
    if p["kind"] == "absence" and not p["away"] and kw.get("resource"):
        p["away"] = f"resource:{kw['resource']}"
    if p["kind"] == "rule" and not p["rules"]:                         # the rules as the owner said them
        said = [x for x in re.findall(r"^Owner: (.*)$", msg, re.M)]
        p["rules"] = said[-1] if said else ""
    for n in kw.get("unknown_names") or []:
        if not _find(n, staff) and not _find(n, customers):
            new_staff(n)
    op = kw.get("setup_op") or ""
    if op == "add_staff" or (p["kind"] == "setup" and not op and kw.get("new_staff_name")):
        new_staff(kw.get("new_staff_name", ""), kw.get("new_staff_role", ""), kw.get("new_staff_email", ""),
                  bool(kw.get("no_email")))
    elif op == "add_resource":
        p["new_resources"].append({"name": kw.get("new_resource_name", ""), "type": kw.get("new_resource_type", ""),
                                   "location": kw.get("new_resource_location", "")})
    elif op == "add_service":
        said = kw.get("service_rooms_words", "")
        where = _rooms(said, rooms)
        p["new_services"].append({"name": kw.get("service_name", ""), "minutes": int(kw.get("service_minutes") or 0),
                                  "days": [d for d in kw.get("service_days") or [] if d in DAYS],
                                  "from": kw.get("service_from", ""), "to": kw.get("service_to", ""),
                                  "rooms": where, "any_room": "any" in said.lower(),
                                  "roles": [r.strip() for r in re.split(r",| and ", kw.get("service_role", "")) if r.strip()
                                            and r.strip().lower() not in ("anyone", "anybody")],
                                  "anyone": kw.get("service_role", "").lower() in ("anyone", "anybody")})
    elif op:
        target = kw.get("staff") or kw.get("resource") or kw.get("type") or kw.get("customer") or ""
        words = kw.get("staff_words") or kw.get("resource_words") or kw.get("service_name") or kw.get("customer_words") or ""
        if not target and words:
            pool = staff if "staff" in op else rooms if "resource" in op else customers
            hit = _find(words, pool)
            target = hit[0]["id"] if len(hit) == 1 else words
        p["changes"].append({"op": op, "target": target, "name": kw.get("new_staff_name") or kw.get("new_resource_name")
                             or kw.get("new_customer_name") or "", "email": kw.get("new_staff_email") or
                             kw.get("new_customer_email") or "", "remove_email": bool(kw.get("remove_email")),
                             "roles": [r for r in [kw.get("new_staff_role") or kw.get("service_role") or ""] if r],
                             "role_change": kw.get("role_change", ""), "resource_type": kw.get("new_resource_type", ""),
                             "location": kw.get("new_resource_location", ""), "minutes": int(kw.get("service_minutes") or 0),
                             "days": kw.get("service_days") or [], "days_change": kw.get("days_change", ""),
                             "from": kw.get("service_from", ""), "to": kw.get("service_to", ""),
                             "rooms": _rooms(kw.get("service_rooms_words", ""), rooms)})
    return p


class Says:
    """A fake model answer: the plan for whatever business the model is shown."""
    def __init__(self, kw: Dict[str, Any]):
        self.kw = kw

    def __call__(self, system, messages, schema, timeout):
        if "rules into rule blocks" in system:       # the rules translator: not a plan
            raise AssertionError("a plan was given where the rules translator was asked")
        return plan_from(self.kw, messages[-1]["content"])

    def __getitem__(self, k):                        # tests that read the fake's fields
        return self.kw[k]

    def get(self, k, d=None):
        return self.kw.get(k, d)

    def keys(self):
        return self.kw.keys()


def check(ctx, raw, text, answers=()):
    """The plan checker on a fake written with the request's fields (what plan.request makes of the model's plan)."""
    from app.enduser import plan as PL
    conversation = [f"Owner: {text}"] + [f"Owner: {a['answer']}" for a in answers]
    p = plan_from(dict(raw), PL.user_message(ctx, conversation, None))
    return PL.request(ctx, p, "\n".join(conversation))
