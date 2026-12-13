"""Not a test: records real request/response pairs of the end-user app (fake Google, fake model) for
docs/app-api.md. Run: .venv/Scripts/python -m pytest -q tests/capture_app_examples.py -p no:cacheprovider
(writes .staging-runs/app_examples.json). Only the owner's +test addresses are used."""
import json
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from app.enduser import place as P
from app.main import app
from test_enduser import APP, FakeGoogle, auth, database_url, fake, start  # noqa: F401
from test_enduser_m2 import WEEK, FakeCalendar, blocks, cal, model_says, wait  # noqa: F401
from test_enduser_chat import says

client = TestClient(app)
OUT = Path(__file__).resolve().parent.parent / ".staging-runs" / "app_examples.json"
HANA, MIA, ANNA, BEN = (f"mpakaobed90+test{n}@gmail.com" for n in (2, 3, 10, 11))


def test_capture(fake, cal, monkeypatch):  # noqa: F811
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))
    log = []

    def call(method, path, body=None, h=None, params=None, note=""):
        r = client.request(method, path, headers=h, json=body, params=params, follow_redirects=False)
        try:
            out = r.json()
        except ValueError:
            out = {"_redirect": r.headers.get("location")}
        log.append({"method": method, "path": path, "params": params, "body": body, "status": r.status_code,
                    "response": out, "note": note})
        return out

    # sign-in
    fake.grant("sub-owner", "mpakaobed90@gmail.com")
    r = call("GET", "/app/v1/auth/google/start", params={"return_to": f"{APP}/welcome", "tz": "America/New_York",
                                                          "business_name": "Smile Dental"})
    loc = r["_redirect"]
    for _ in range(2):
        cb = client.get("/app/v1/auth/google/callback", params=fake.consent(loc), follow_redirects=False)
        loc = cb.headers["location"]
        if loc.startswith(APP):
            break
    log.append({"method": "GET", "path": "(Google, then back to return_to)", "status": 302,
                "response": {"_redirect": loc.split("login_code=")[0] + "login_code=<one-time code>"}})
    code = loc.split("login_code=")[1].split("&")[0]
    tok = call("POST", "/app/v1/auth/session", {"login_code": code})
    h = auth(tok["token"])
    call("GET", "/app/v1/me", h=h)
    call("PATCH", "/app/v1/business", {"name": "Smile Dental Downtown"}, h=h)
    call("PATCH", "/app/v1/business", {"name": "Book at smiledental.com"}, h=h, note="refused")
    # staff, rooms, hours
    call("POST", "/app/v1/staff", {"name": "Dr. Lee", "skills": ["dentist"]}, h=h)
    hana = call("POST", "/app/v1/staff", {"name": "Hana", "skills": ["hygienist"], "email": HANA}, h=h)
    call("POST", "/app/v1/staff", {"name": "Mia", "skills": ["hygienist"], "email": MIA}, h=h)
    c1 = call("POST", "/app/v1/rooms", {"name": "Chair 1", "type": "chair", "location": "Downtown"}, h=h)
    c2 = call("POST", "/app/v1/rooms", {"name": "Chair 2", "type": "chair", "location": "Downtown"}, h=h)
    call("PUT", "/app/v1/hours", {"slots": [
        {"type": "exam", "room_id": c1["id"], "days": ["MO", "TU", "WE", "TH", "FR"],
         "times": [{"start": "09:00", "end": "09:45"}]},
        {"type": "cleaning", "kind": "bookable", "room_ids": [c1["id"], c2["id"]], "days": ["MO", "TU", "WE", "TH", "FR"],
         "from": "13:00", "to": "17:00", "length_minutes": 45}]}, h=h)
    # rules: describe -> (answer) -> confirm
    model_says(monkeypatch, blocks(
        {"rule": "requires", "slot_type": "exam", "count": 1, "skill": "dentist", "quote": "Every exam needs a dentist"},
        {"rule": "requires", "slot_type": "cleaning", "count": 1, "skill": "hygienist",
         "quote": "every cleaning needs a hygienist"},
        {"rule": "prefer", "all_groups": True, "same_person": True, "skill": "hygienist", "weight": 10,
         "quote": "patients keep the same hygienist"},
        questions=[{"about": "not too many Saturdays", "question": "How many Saturdays a month at most?",
                    "options": ["1", "2", "3"]}]))
    p = call("POST", "/app/v1/rules/describe", {"text": "Every exam needs a dentist, every cleaning needs a hygienist, "
             "patients keep the same hygienist, and not too many Saturdays."}, h=h)
    model_says(monkeypatch, blocks(
        {"rule": "requires", "slot_type": "exam", "count": 1, "skill": "dentist", "quote": "Every exam needs a dentist"},
        {"rule": "requires", "slot_type": "cleaning", "count": 1, "skill": "hygienist",
         "quote": "every cleaning needs a hygienist"},
        {"rule": "prefer", "all_groups": True, "same_person": True, "skill": "hygienist", "weight": 10,
         "quote": "patients keep the same hygienist"},
        {"rule": "max_per_period", "count": 2, "period": "month", "unit": "days", "days": ["SA"],
         "quote": "not too many Saturdays"}))
    p = call("POST", "/app/v1/rules/answer", {"proposal_id": p["proposal_id"],
                                              "answers": [{"question_id": p["questions"][0]["id"], "answer": "2"}]}, h=h)
    call("POST", "/app/v1/rules/confirm", {"proposal_id": p["proposal_id"]}, h=h)
    call("GET", "/app/v1/rules", h=h)
    b = call("POST", "/app/v1/schedule/build", {"from": WEEK[0], "to": WEEK[1]}, h=h)
    j = call("POST", "/app/v1/schedule/publish", {"schedule_id": b["schedule_id"]}, h=h)
    wait(h, j["job_id"])
    call("GET", f"/app/v1/schedule/publish/{j['job_id']}", h=h)
    # chat: add, with options and who is emailed -> confirm
    model_says(monkeypatch, says(type="cleaning", customer="new", customer_words="Anna Test",
                                 new_customer_name="Anna Test", new_customer_email=ANNA,
                                 from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon"))
    a = call("POST", "/app/v1/chat", {"text": f"book Anna Test ({ANNA}) for a cleaning on Tuesday afternoon"}, h=h)
    done = call("POST", "/app/v1/chat/confirm", {"proposal_id": a["proposal_id"], "option": 0}, h=h)
    wait(h, done["job_id"])
    # chat: a question, then the answer
    raw = says(type="cleaning", customer="new", customer_words="Ben Test", new_customer_name="Ben Test",
               from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon")
    model_says(monkeypatch, raw)
    q = call("POST", "/app/v1/chat", {"text": "book Ben Test for a cleaning on Tuesday afternoon"}, h=h)
    model_says(monkeypatch, raw)
    q = call("POST", "/app/v1/chat/answer", {"proposal_id": q["proposal_id"], "answers": [
        {"question_id": q["questions"][0]["id"], "answer": BEN}]}, h=h)
    done = call("POST", "/app/v1/chat/confirm", {"proposal_id": q["proposal_id"], "option": 0}, h=h)
    wait(h, done["job_id"])
    # chat: an absence nobody can cover -> new times -> choices
    appts = call("GET", "/app/v1/appointments", params={"from": "2026-03-03", "to": "2026-03-03"}, h=h)["appointments"]
    who = appts[0]["staff"][0]
    model_says(monkeypatch, says(kind="absence", staff=who.lower(), staff_words=who, from_day="2026-03-03",
                                 to_day="2026-03-03"))
    out = call("POST", "/app/v1/chat", {"text": f"{who} is sick on Tuesday"}, h=h)
    if out.get("uncovered"):
        call("POST", "/app/v1/chat/confirm", {"proposal_id": out["proposal_id"]}, h=h, note="choices missing")
        done = call("POST", "/app/v1/chat/confirm", {"proposal_id": out["proposal_id"], "choices": {
            u["ref"]: (0 if u.get("options") else "leave_open" if u.get("shift") else "cancel")
            for u in out["uncovered"]}}, h=h)
    else:
        done = call("POST", "/app/v1/chat/confirm", {"proposal_id": out["proposal_id"]}, h=h)
    wait(h, done["job_id"])
    call("GET", "/app/v1/absences", h=h)
    call("GET", "/app/v1/needs-you", h=h)
    call("GET", "/app/v1/future", h=h)
    call("POST", "/app/v1/future/apply", h=h)
    model_says(monkeypatch, says(kind="rule"))
    call("POST", "/app/v1/chat", {"text": "Hana never works Fridays"}, h=h)
    ab = call("GET", "/app/v1/absences", h=h)["absences"]
    if ab:
        back = call("DELETE", f"/app/v1/absences/{ab[0]['id']}", h=h)
        if back.get("job_id"):
            wait(h, back["job_id"])
    call("GET", "/app/v1/appointments", params={"from": "2026-03-02", "to": "2026-03-08"}, h=h)
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(log, indent=1, default=str), encoding="utf-8")
