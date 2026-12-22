"""The end-user app, milestone 2: hours, rules (describe -> answer -> confirm), build, publish to Google
Calendar (a fake one), and the read-back check. Real Postgres and the real scheduling worker."""
import secrets
import time
import uuid
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from app.enduser import gcal
from app.main import app
from app.scheduling import translate as T
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)

client = TestClient(app)
WEEK = ("2026-03-02", "2026-03-08")


class FakeCalendar:
    """Google Calendar in memory: calendars, events, and what each call sent."""

    def __init__(self):
        self.cals, self.calls, self.rate_limit_next, self.sent = {}, [], 0, []

    def __call__(self, method, url, token, body=None, params=None):
        assert token == "ya29.x"
        path = unquote(url.split("/calendar/v3", 1)[1])
        self.calls.append((method, path, params))
        if self.rate_limit_next > 0 and method in ("POST", "PUT"):
            self.rate_limit_next -= 1
            return 403, {"error": {"errors": [{"reason": "rateLimitExceeded"}], "message": "Rate Limit Exceeded"}}
        parts = path.strip("/").split("/")
        if parts == ["calendars"] and method == "POST":
            cid = f"c{len(self.cals)}-{secrets.token_hex(3)}@group.calendar.google.com"
            self.cals[cid] = {"summary": body["summary"], "timeZone": body["timeZone"], "events": {},
                              "description": body.get("description", "")}
            return 200, {"id": cid}
        cid = parts[1]
        if cid not in self.cals:
            return 404, {"error": {"message": "Not Found"}}
        cal = self.cals[cid]
        if len(parts) == 2 and method == "DELETE":
            del self.cals[cid]
            return 204, {}
        if len(parts) == 2 and method == "GET":
            return 200, {"id": cid, "summary": cal["summary"], "description": cal.get("description", "")}
        if len(parts) == 2 and method == "PATCH":
            self.sent.append(("rename" if "summary" in body else "describe", cal["summary"], None, body))
            cal.update({k: body[k] for k in ("summary", "description") if k in body})
            return 200, {"id": cid, "summary": cal["summary"]}
        if len(parts) == 3:
            if method == "POST":
                eid = "e" + secrets.token_hex(5)
                cal["events"][eid] = body
                self.sent.append(("create", cal["summary"], params["sendUpdates"], body))
                return 200, {"id": eid}
            if method == "GET":
                return 200, {"items": [{"id": k, **v} for k, v in cal["events"].items()]}
        eid = parts[3]
        if eid not in cal["events"]:
            return 410, {"error": {"message": "Gone"}}
        if method == "PUT":
            cal["events"][eid] = body
            self.sent.append(("update", cal["summary"], params["sendUpdates"], body))
            return 200, {"id": eid}
        if method == "DELETE":
            self.sent.append(("delete", cal["summary"], params["sendUpdates"], cal["events"][eid]))
            del cal["events"][eid]
            return 204, {}
        raise AssertionError(f"unexpected call {method} {path}")

    def events(self):
        return [e for c in self.cals.values() for e in c["events"].values()]


@pytest.fixture
def cal(monkeypatch, fake):  # noqa: F811
    c = FakeCalendar()
    monkeypatch.setattr(gcal, "_request", c)
    monkeypatch.setattr(gcal.time, "sleep", lambda s: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    return c


def model_says(monkeypatch, *answers):
    """The model's answers in order: rule blocks (the rules translator) or a request's fields, which become the
    complete plan the chat model returns (tests/plan_fake.py)."""
    from plan_fake import Says
    queue = [Says(dict(x)) if isinstance(x, dict) and "kind" in x and "add" not in x and "new_staff" not in x else x
             for x in answers]                       # a full plan (new_staff ...) is the model's answer as is
    monkeypatch.setattr(T, "ask_claude", lambda *a: (lambda x: x(*a) if callable(x) else x)(queue.pop(0)))


def blocks(*items, questions=()):
    return {"add": list(items), "questions": list(questions), "not_rules": [], "unsupported": []}


def setup_clinic(fake, cal):  # noqa: F811
    token, _ = sign_in(fake)
    h = auth(token)
    client.patch("/app/v1/business", headers=h, json={"name": "Smile Dental", "time_zone": "America/New_York",
                                                      "country": "US"})
    staff = {}
    for name, skills, email in (("Dr. Lee", ["dentist"], "mpakaobed90+test1@gmail.com"), ("Dr. Kim", ["dentist"], None),
                                ("Hana", ["hygienist"], "mpakaobed90+test2@gmail.com")):
        r = client.post("/app/v1/staff", headers=h, json={"name": name, "skills": skills, "email": email})
        staff[r.json()["ref"]] = r.json()
    room = client.post("/app/v1/rooms", headers=h, json={"name": "Chair 1", "type": "chair",
                                                         "location": "Downtown"}).json()
    r = client.put("/app/v1/hours", headers=h, json={"slots": [
        {"type": "exam", "room_id": room["id"], "days": ["MO", "TU", "WE", "TH", "FR"],
         "times": [{"start": "09:00", "end": "09:45"}, {"start": "10:00", "end": "10:45"}]},
        {"type": "cleaning", "room_id": room["id"], "days": ["MO", "TU", "WE", "TH", "FR"],
         "times": [{"start": "13:00", "end": "13:45"}]}]})
    assert r.status_code == 200, r.text
    return h, staff, room


RULES = ({"rule": "available", "person": "lee", "days": ["MO", "TU", "WE", "TH"],
          "quote": "Dr. Lee only works Monday to Thursday"},
         {"rule": "requires", "slot_type": "exam", "count": 1, "skill": "dentist", "quote": "Every exam needs a dentist"},
         {"rule": "requires", "slot_type": "cleaning", "count": 1, "skill": "hygienist",
          "quote": "every cleaning needs a hygienist"})
TEXT = "Dr. Lee only works Monday to Thursday. Every exam needs a dentist, and every cleaning needs a hygienist."


def confirm_rules(h, monkeypatch):
    model_says(monkeypatch, blocks(*RULES))
    p = client.post("/app/v1/rules/describe", headers=h, json={"text": TEXT})
    assert p.status_code == 200, p.text
    assert p.json()["status"] == "ready" and p.json()["confirm"].startswith("Is this right?")
    r = client.post("/app/v1/rules/confirm", headers=h, json={"proposal_id": p.json()["proposal_id"]})
    assert r.status_code == 200, r.text
    return r.json()


def wait(h, job_id):
    for _ in range(200):
        j = client.get(f"/app/v1/schedule/publish/{job_id}", headers=h).json()
        if j["status"] in ("done", "error"):
            return j
        time.sleep(0.05)
    raise AssertionError("publish didn't finish")


def publish(h, sid):
    r = client.post("/app/v1/schedule/publish", headers=h, json={"schedule_id": sid})
    assert r.status_code == 202, r.text
    return wait(h, r.json()["job_id"])


# -- tests ------------------------------------------------------------------------------------------------
def test_readable_ids_and_hours(fake, cal):  # noqa: F811
    h, staff, room = setup_clinic(fake, cal)
    assert set(staff) == {"lee", "kim", "hana"} and room["ref"] == "chair-1"
    again = client.post("/app/v1/staff", headers=h, json={"name": "Dr Lee"}).json()
    assert again["ref"] == "lee-2"
    renamed = client.patch(f"/app/v1/staff/{staff['lee']['id']}", headers=h, json={"name": "Dr. Lee-Smith"}).json()
    assert renamed["ref"] == "lee"                                   # the id stays: rules keep working
    bad = client.put("/app/v1/hours", headers=h, json={"slots": [{"type": "exam", "room_id": str(uuid.uuid4()),
                                                                 "days": ["MO"], "times": [{"start": "09:00",
                                                                                            "end": "09:45"}]}]})
    assert bad.status_code == 400 and "not one of your rooms" in bad.json()["message"]
    assert client.get("/app/v1/hours", headers=h).json()["slots"][0]["times"][0] == {"start": "09:00", "end": "09:45"}


def test_describe_confirm_build_publish_and_check(fake, cal, monkeypatch):  # noqa: F811
    h, staff, room = setup_clinic(fake, cal)
    rules = confirm_rules(h, monkeypatch)
    assert rules["version"] == 1 and [r["words"] for r in rules["rules"]][0] == "Dr. Lee works only Mon-Thu"
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]})
    assert b.status_code == 200, b.text
    out = b.json()
    assert out["status"] == "optimal" and len(out["days"]) == 5
    friday = next(d for d in out["days"] if d["date"] == "2026-03-06")
    assert "Dr. Lee" not in {s["name"] for s in friday["shifts"]}       # the rule holds
    job = publish(h, out["schedule_id"])
    assert job["status"] == "done", job
    c = job["counts"]
    assert c["calendars"] == 4 and len(cal.cals) == 4 and c["created"] > 0 and c["updated"] == 0
    names = sorted(v["summary"] for v in cal.cals.values())
    assert names == ["Chair 1 · Smile Dental", "Dr. Kim · Smile Dental", "Dr. Lee · Smile Dental",
                     "Hana · Smile Dental"]
    room_events = [e for e in cal.events() if e["extendedProperties"]["private"].get("cognex_slot")]
    assert len(room_events) == 15                                        # 3 appointments x 5 days
    invited = [e for e in cal.events() if "attendees" in e]
    assert invited and all(e["start"]["timeZone"] == "America/New_York" for e in invited)
    assert {e["attendees"][0]["email"] for e in invited} <= {"mpakaobed90+test1@gmail.com", "mpakaobed90+test2@gmail.com"}   # Kim: no email
    assert {send for _, _, send, _ in cal.sent} == {"none"}           # a publish never notifies anyone
    # one event per shift, appointments listed inside
    hana = [e for e in cal.events() if e.get("attendees", [{}])[0].get("email") == "mpakaobed90+test2@gmail.com"]
    assert len(hana) == 5 and "13:00-13:45 Cleaning · Chair 1 (Downtown)" in hana[0]["description"]
    # publishing the same schedule again changes nothing
    again = publish(h, out["schedule_id"])
    assert again["counts"]["created"] == 0 and again["counts"]["unchanged"] == c["created"]
    chk = client.get(f"/app/v1/schedule/{out['schedule_id']}/check", headers=h).json()
    assert chk["matches_schedule"] is True and chk["rules_broken"] == [] and chk["slots"] == 15
    assert client.get("/app/v1/schedule", headers=h).json()["state"] == "published"


def test_a_rebuild_updates_only_what_changed_and_survives_hand_deletes(fake, cal, monkeypatch):  # noqa: F811
    h, staff, room = setup_clinic(fake, cal)
    confirm_rules(h, monkeypatch)
    first = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    n0 = publish(h, first["schedule_id"])["counts"]["created"]
    rule_id = next(r["id"] for r in client.get("/app/v1/rules", headers=h).json()["rules"]
                   if r["block"]["rule"] == "available")
    assert client.delete(f"/app/v1/rules/{rule_id}", headers=h).json()["version"] == 2
    # Dr. Kim is deleted by hand in Google: publishing recreates the calendar
    kim_cal = next(k for k, v in cal.cals.items() if v["summary"].startswith("Dr. Kim"))
    del cal.cals[kim_cal]
    cal.rate_limit_next = 3                                             # and Google rate-limits a few calls
    second = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    job = publish(h, second["schedule_id"])
    assert job["status"] == "done", job
    assert any(v["summary"].startswith("Dr. Kim") for v in cal.cals.values())
    assert job["counts"]["unchanged"] > 0 and job["counts"]["created"] + job["counts"]["updated"] < n0 + 15
    chk = client.get(f"/app/v1/schedule/{second['schedule_id']}/check", headers=h).json()
    assert chk["matches_schedule"] is True and chk["rules_broken"] == []
    assert client.get("/app/v1/schedule", headers=h).json()["schedule_id"] == second["schedule_id"]
    assert client.delete("/app/v1/calendars", headers=h).json() == {"deleted_calendars": 4}
    assert cal.cals == {}


def test_questions_must_be_answered_before_confirming(fake, cal, monkeypatch):  # noqa: F811
    h, staff, room = setup_clinic(fake, cal)
    q = {"about": "too many Saturdays", "question": "At most how many Saturdays a month?", "options": ["1", "2"]}
    model_says(monkeypatch, blocks(questions=[q]),
               blocks({"rule": "max_per_period", "count": 2, "period": "month", "unit": "days", "days": ["SA"],
                       "quote": "Nobody should work too many Saturdays"}))
    p = client.post("/app/v1/rules/describe", headers=h, json={"text": "Nobody should work too many Saturdays."}).json()
    assert p["status"] == "needs_answers" and p["questions"][0]["id"] == "q1"
    r = client.post("/app/v1/rules/confirm", headers=h, json={"proposal_id": p["proposal_id"]})
    assert r.status_code == 409 and r.json()["error"] == "needs_answers"
    a = client.post("/app/v1/rules/answer", headers=h, json={"proposal_id": p["proposal_id"],
                                                             "answers": [{"question_id": "q1", "answer": "2"}]}).json()
    assert a["status"] == "ready" and a["proposal_id"] == p["proposal_id"]
    r = client.post("/app/v1/rules/confirm", headers=h, json={"proposal_id": p["proposal_id"]})
    assert r.status_code == 200 and r.json()["rules"][0]["words"] == "At most 2 Sats per month for each person"
    again = client.post("/app/v1/rules/confirm", headers=h, json={"proposal_id": p["proposal_id"]})
    assert again.status_code == 404


def test_a_conflict_is_explained_and_cant_be_published(fake, cal, monkeypatch):  # noqa: F811
    h, staff, room = setup_clinic(fake, cal)
    model_says(monkeypatch, blocks({"rule": "requires", "slot_type": "exam", "count": 3, "skill": "dentist",
                                    "quote": "Every exam needs 3 dentists"}))
    p = client.post("/app/v1/rules/describe", headers=h, json={"text": "Every exam needs 3 dentists."}).json()
    client.post("/app/v1/rules/confirm", headers=h, json={"proposal_id": p["proposal_id"]})
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    assert b["status"] == "conflict" and b["conflict"] == ["Every exam needs 3 dentists"]
    assert b["suggestions"] and all("words" in s for s in b["suggestions"])
    r = client.post("/app/v1/schedule/publish", headers=h, json={"schedule_id": b["schedule_id"]})
    assert r.status_code == 409 and r.json()["error"] == "conflict"


def test_build_needs_staff_and_hours_and_a_short_window(fake, cal):  # noqa: F811
    token, _ = sign_in(fake)
    h = auth(token)
    r = client.post("/app/v1/schedule/build", headers=h, json={"from": "2026-03-02", "to": "2026-03-08"})
    assert r.status_code == 400 and r.json()["message"] == "add your staff first"
    client.post("/app/v1/staff", headers=h, json={"name": "Ana"})
    r = client.post("/app/v1/schedule/build", headers=h, json={"from": "2026-03-02", "to": "2026-03-08"})
    assert "set your hours first" in r.json()["message"]
    r = client.post("/app/v1/schedule/build", headers=h, json={"from": "2026-03-02", "to": "2026-06-30"})
    assert r.status_code == 400


def test_our_calendars_and_messages_carry_the_product_name(fake, cal, monkeypatch):  # noqa: F811
    """New calendars say "Written by Breachs"; one we wrote under the old name is updated on the next publish (its
    name untouched), a description the owner wrote is left alone; a message written to the owner says Breachs."""
    from app.enduser import brand, store
    h, staff, room = setup_clinic(fake, cal)
    confirm_rules(h, monkeypatch)
    first = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    assert publish(h, first["schedule_id"])["status"] == "done"
    assert {v["description"] for v in cal.cals.values()} == {"Written by Breachs"}
    old, mine = list(cal.cals)[:2]
    cal.cals[old]["description"] = "Written by Cognex Scheduling"
    cal.cals[mine]["description"] = "Front desk calendar"
    names = {k: v["summary"] for k, v in cal.cals.items()}
    assert publish(h, first["schedule_id"])["status"] == "done"
    assert cal.cals[old]["description"] == brand.CALENDAR_DESCRIPTION
    assert cal.cals[mine]["description"] == "Front desk calendar"
    assert {k: v["summary"] for k, v in cal.cals.items()} == names
    import uuid
    bid = uuid.UUID(client.get("/app/v1/me", headers=h).json()["business"]["id"])
    m = store.add_message(bid, "cognex", "Reconnect Google: Cognex can't write your calendars.",
                          buttons=[{"label": "Ask Cognex", "reply": "x"}])
    got = client.get("/app/v1/thread", headers=h).json()["messages"]
    said = next(x for x in got if x["id"] == str(m["id"]))
    assert said["text"] == "Reconnect Google: Breachs can't write your calendars." and \
        said["buttons"][0]["label"] == "Ask Breachs", said
