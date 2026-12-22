"""Phase D: services and their hours in chat. A new service (how long, when, where, who: each said or asked), a
change to one (length, days, hours, rooms), one preview with what it does to bookings and to the published weeks,
one Confirm. Fixed hours that change are applied to the weeks starting after today: booked weeks repaired (shown
in the preview, staff told), the others rebuilt quietly. The model is faked; the rest is the real code. Fake Google
Calendar; customers use only the owner's +test addresses."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import chat as C
from app.enduser import place as P
from app.main import app
import chat_calls as CC
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, cal, model_says, publish  # noqa: F401
from test_enduser_appts import wait_job
from test_enduser_chat import book, chat, confirm, says, two_hygienists
from test_enduser_horizon import wait_apply
from test_enduser_place import ANNA, clinic

client = TestClient(app)


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; the test week is next week


def svc(op, **kw):
    return says(kind="setup", setup_op=op, **kw)


def answer(h, monkeypatch, out, model, **by_question):
    model_says(monkeypatch, model)
    qs = {q["question"]: q["id"] for q in out["questions"]}
    r = CC.answer(h, out["proposal_id"], [{"question_id": qs[q], "answer": a} for q, a in by_question.items()])
    assert r.status_code == 200, r.text
    return r.json()


def hours(h):
    return client.get("/app/v1/hours", headers=h).json()["slots"]


def day_starts(h, day):
    got = client.get("/app/v1/schedule", headers=h, params={"day": day}).json()
    return sorted({(a["start"], a["type"]) for d in got["days"] if d["date"] == day for sh in d["shifts"]
                   for a in sh["appointments"]})


def test_the_words_are_read_here():
    assert C.when("Mon-Fri 9-17") == (["MO", "TU", "WE", "TH", "FR"], "09:00", "17:00")
    assert C.when("weekdays 9am to 5pm") == (["MO", "TU", "WE", "TH", "FR"], "09:00", "17:00")
    assert C.when("Saturdays 9 to 1") == (["SA"], "09:00", "13:00")
    assert C.when("Mon, Wed 2pm-6pm") == (["MO", "WE"], "14:00", "18:00")
    assert C.when("tue to thu 1-5") == (["TU", "WE", "TH"], "13:00", "17:00")
    assert [C.minutes(x) for x in ("45", "1 hour", "an hour and a half", "1h30", "90 min", "half an hour")] == \
        [45, 60, 90, 90, 90, 30]
    rooms = [{"id": "chair-1", "name": "Chair 1", "type": "chair"}, {"id": "chair-2", "name": "Chair 2", "type": "chair"},
             {"id": "xray", "name": "X-ray room", "type": "room"}]
    assert C.rooms_said("Chair 1 and 2", rooms) == ["chair-1", "chair-2"]
    assert C.rooms_said("any chair", rooms) == ["chair-1", "chair-2"]
    assert C.rooms_said("Any of them", rooms) == ["chair-1", "chair-2", "xray"]
    assert C.rooms_said("Room 9", rooms) is None


def test_a_new_service_in_one_sentence(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    out = chat(h, monkeypatch, "we now offer whitening, 60 minutes, weekdays 9 to 12, in Chair 1 and 2, done by a "
               "hygienist", svc("add_service", service_name="whitening", service_minutes=60,
                                service_days=["MO", "TU", "WE", "TH", "FR"], service_from="09:00", service_to="12:00",
                                service_rooms_words="Chair 1 and 2", service_role="a hygienist"))
    assert out["status"] == "ready" and out["kind"] == "setup", out
    assert out["words"] == ("Add a new service: whitening, bookable Mon-Fri 09:00-12:00, 60 min, in Chair 1, Chair 2, "
                            "done by a hygienist. Nobody is emailed.")
    assert not any(x["type"] == "whitening" for x in hours(h))            # nothing until Confirm
    r = confirm(h, out)
    assert r.status_code == 201, r.text
    assert {"kind": "bookable", "type": "whitening", "room_ids": [rooms[0]["id"], rooms[1]["id"]],
            "days": ["MO", "TU", "WE", "TH", "FR"], "from": "09:00", "to": "12:00", "length_minutes": 60} in hours(h)
    rules = client.get("/app/v1/rules", headers=h).json()["rules"]
    assert any(r["words"] == "Every whitening needs 1 hygienist" for r in rules), rules
    # a rule about whitening changes nothing in a week with no whitening: the published week is still up to date
    assert all(w["up_to_date"] for w in client.get("/app/v1/future", headers=h).json()["weeks"])
    # and it can be booked at once
    p = client.post("/app/v1/appointments/place", headers=h, json={
        "type": "whitening", "window": {"from": "2026-03-03", "to": "2026-03-03"},
        "customers": [{"email": ANNA, "name": "Anna Test"}]}).json()
    assert p["status"] == "fits" and p["options"][0]["start"] == "2026-03-03T09:00", p
    assert str(p["options"][0]) and any(n in str(p["options"][0]) for n in ("Hana", "Mia")), p["options"][0]


def test_a_new_service_asks_what_it_needs(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    out = chat(h, monkeypatch, "add a new service: whitening", svc("add_service", service_name="whitening"))
    assert out["status"] == "needs_answers", out
    assert [(q["question"], q["options"]) for q in out["questions"]] == [
        ("How long is one whitening?", ["30 minutes", "45 minutes", "60 minutes"]),
        ("When can a whitening be booked? (days and hours, e.g. Mon-Fri 09:00-17:00)", ["Mon-Fri 13:00-17:00"]),
        ("Where is a whitening done?", ["Chair 1", "Chair 2", "Any of them"]),
        ("Who does a whitening?", ["dentist", "hygienist", "Anyone"])]
    told = svc("add_service", service_name="whitening", service_minutes=60, service_days=["TU", "WE", "TH"],
               service_from="14:00", service_to="18:00", service_rooms_words="Chair 2", service_role="Anyone",
               continues=True)                    # the answers, read by the model with the conversation
    out = answer(h, monkeypatch, out, told, **{
        "How long is one whitening?": "an hour",
        "When can a whitening be booked? (days and hours, e.g. Mon-Fri 09:00-17:00)": "Tue-Thu 2pm-6pm",
        "Where is a whitening done?": "Chair 2", "Who does a whitening?": "Anyone"})
    assert out["status"] == "ready", out
    assert out["words"] == ("Add a new service: whitening, bookable Tue-Thu 14:00-18:00, 60 min, in Chair 2, done by "
                            "anyone on your staff. Nobody is emailed.")
    assert confirm(h, out).status_code == 201
    assert len(client.get("/app/v1/rules", headers=h).json()["rules"]) == 3    # no rule added for "anyone"


def test_a_new_length_and_days_for_a_service(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    out = chat(h, monkeypatch, "cleanings are now 30 minutes", svc("edit_service", type="cleaning", service_minutes=30))
    assert out["words"] == ("Cleaning hours: Mon-Fri 13:00-17:00, 45 min, in Chair 1, Chair 2 -> Mon-Fri 13:00-17:00, "
                            "30 min, in Chair 1, Chair 2. Booked cleanings keep their length; new ones take 30 min. "
                            "Nobody is emailed."), out
    assert confirm(h, out).status_code == 201
    assert next(x for x in hours(h) if x["type"] == "cleaning")["length_minutes"] == 30
    out = chat(h, monkeypatch, "no more cleanings on Tuesdays",
               svc("edit_service", type="cleaning", service_days=["TU"], days_change="remove"))
    assert out["words"] == ("Cleaning hours: Mon-Fri 13:00-17:00, 30 min, in Chair 1, Chair 2 -> Mon, Wed, Thu, Fri "
                            "13:00-17:00, 30 min, in Chair 1, Chair 2. Already booked outside the new hours (they stay "
                            "as booked): Anna Test's Tue 3 Mar 13:00 cleaning. Nobody is emailed."), out
    assert confirm(h, out).status_code == 201
    out = chat(h, monkeypatch, "we also take cleanings on Saturdays",
               svc("edit_service", type="cleanings", service_days=["SA"], days_change="add"))
    assert "-> Mon, Wed, Thu, Fri, Sat 13:00-17:00" in out["words"], out
    # what can't be done
    none = chat(h, monkeypatch, "no cleanings any day",
                svc("edit_service", type="cleaning", service_days=list(C.DAY_IDS), days_change="remove"))
    assert none["status"] == "cant" and none["message"] == ('That would leave cleaning with no days. To stop offering it, '
                                                           'say "we no longer offer cleaning".'), none
    same = chat(h, monkeypatch, "cleanings are 30 minutes", svc("edit_service", type="cleaning", service_minutes=30))
    assert same["status"] == "cant" and same["message"] == "Nothing to change: cleaning already has that."
    where = chat(h, monkeypatch, "cleanings only in Room 9",
                 svc("edit_service", type="cleaning", service_rooms_words="Room 9"))
    assert where["status"] == "needs_answers" and where["questions"][0]["question"] == "Where is a cleaning done?"


def test_new_fixed_hours_reach_the_published_week_quietly(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    assert day_starts(h, "2026-03-03") == [("09:00", "exam")]
    out = chat(h, monkeypatch, "exams now run 10:00-10:45",
               svc("edit_service", type="exam", service_from="10:00", service_to="10:45"))
    assert out["status"] == "ready", out
    assert out["words"] == ("Exam hours: Mon-Fri 09:00-09:45 in Chair 1 (fixed: every week) -> Mon-Fri 10:00-10:45 in "
                            "Chair 1 (fixed: every week). From the week of Mon 2 Mar (the week already running keeps "
                            "its hours): 1 week without bookings rebuilt quietly; nobody's booked work changes. "
                            "Nobody is emailed."), out
    cal.sent.clear()
    r = confirm(h, out)
    assert r.status_code == 201, r.text
    wait_apply(h)
    assert day_starts(h, "2026-03-03") == [("10:00", "exam")]
    assert all(w["up_to_date"] for w in client.get("/app/v1/future", headers=h).json()["weeks"])
    assert all(send == "none" for _, _, send, _ in cal.sent)                  # quiet: nobody emailed


def test_new_fixed_hours_in_a_booked_week_are_previewed_and_kept(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    a = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    out = chat(h, monkeypatch, "exams now run 10:00-10:45",
               svc("edit_service", type="exam", service_from="10:00", service_to="10:45"))
    assert out["status"] == "ready", out
    assert "From the week of Mon 2 Mar (the week already running keeps its hours): changes: " in out["words"], out
    assert "Mon 2 Mar 10:00" in out["words"] and "Dr. Lee" in out["words"], out
    r = confirm(h, out)
    assert r.status_code == 201, r.text
    for j in r.json()["job_ids"]:
        wait_job(h, j)
    assert day_starts(h, "2026-03-03") == [("10:00", "exam"), ("13:00", "cleaning")]
    got = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-03", "to": "2026-03-03"}).json()
    assert [x["start"] for x in got["appointments"] if x["id"] == a["id"]] == ["2026-03-03T13:00"]   # kept
    assert all(w["up_to_date"] for w in client.get("/app/v1/future", headers=h).json()["weeks"])


def test_hours_changed_meanwhile_are_not_overwritten(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    out = chat(h, monkeypatch, "cleanings are now 30 minutes", svc("edit_service", type="cleaning", service_minutes=30))
    now = hours(h)
    next(x for x in now if x["type"] == "cleaning")["to"] = "16:00"
    assert client.put("/app/v1/hours", headers=h, json={"slots": now}).status_code == 200
    r = confirm(h, out)
    assert r.status_code == 409 and r.json()["error"] == "changed", r.text
    assert next(x for x in hours(h) if x["type"] == "cleaning")["length_minutes"] == 45
