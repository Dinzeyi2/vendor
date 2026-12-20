"""The chat creates what a request needs (the owner never fills a form): a staff member added in plain English, and a
booking that names someone unknown ("with Jon") asks who Jon is, adds them (role, email or none) and goes on with
the booking in the same conversation. One preview, one Confirm; the new person joins the weeks already published, so
the booking can be theirs at once; if the booking then fails, nobody is added. The model is faked; the rest is the
real code. Fake Google Calendar; staff and customers use only the owner's +test addresses."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import place as P
from app.enduser import store
from app.main import app
import chat_calls as CC
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, cal, model_says, publish  # noqa: F401
from test_enduser_appts import wait_job
from test_enduser_chat import book, chat, confirm, says
from test_enduser_place import ANNA, BEN, HANA, clinic

client = TestClient(app)
JON = "mpakaobed90+test13@gmail.com"


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; the test week is next week


def answer(h, monkeypatch, out, raw, *pairs):
    """Answers questions by their text (the ids are per reply)."""
    by_text = {q["question"]: q["id"] for q in out["questions"]}
    model_says(monkeypatch, raw)
    r = CC.answer(h, out["proposal_id"], [
        {"question_id": by_text[q], "answer": a} for q, a in pairs])
    assert r.status_code == 200, r.text
    return r.json()


def staff_names(h):
    return [s["name"] for s in client.get("/app/v1/staff", headers=h).json()["staff"]]


def people_of_the_week(h):
    from app.enduser.api import _db  # noqa: F401
    bid = client.get("/app/v1/me", headers=h).json()["business"]["id"]
    import uuid
    s = store.latest_schedule(uuid.UUID(bid), datetime(2026, 3, 3).date(), True)
    return [p["id"] for p in s["request"]["people"]]


ROLE_Q, EMAIL_Q = "What does Jon do?", ("What is Jon's email address? Their shifts go to their own calendar; with no "
                                        "email they get no calendar invites.")


def test_a_staff_member_added_in_chat_asks_the_email_and_joins_the_published_weeks(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    raw = says(kind="setup", new_staff_name="Jon", new_staff_role="hygienist")
    out = chat(h, monkeypatch, "add Jon as a hygienist", raw)
    assert out["status"] == "needs_answers", out
    assert [(q["question"], q["options"]) for q in out["questions"]] == [(EMAIL_Q, ["No email"])]
    wrong = answer(h, monkeypatch, out, raw, (EMAIL_Q, "jon at the clinic"))        # not an address: asked again
    assert [q["question"] for q in wrong["questions"]] == [
        "That isn't an email address. What is Jon's email address? (Or \"No email\": then they get no calendar "
        "invites.)"]
    ready = answer(h, monkeypatch, wrong, raw, (wrong["questions"][0]["question"], "No email"))
    assert ready["status"] == "ready" and ready["kind"] == "setup", ready
    assert ready["setup"] == ["Add Jon to your staff: hygienist; no email: they get no calendar invites."]
    assert ready["words"] == "Add Jon to your staff: hygienist; no email: they get no calendar invites. Nobody is emailed."
    assert "Jon" not in staff_names(h)                                             # nothing until Confirm
    r = confirm(h, ready)
    assert r.status_code == 201, r.text
    assert r.json()["created"][0]["name"] == "Jon" and r.json()["words"].startswith("Add Jon to your staff")
    assert "Jon" in staff_names(h) and "jon" in people_of_the_week(h)             # available this week already
    assert confirm(h, ready).status_code == 404                                    # used up: not added twice
    assert staff_names(h).count("Jon") == 1
    # the same name again is refused, with what to do
    again = chat(h, monkeypatch, "add Jon as a hygienist", raw)
    assert again["status"] == "cant" and again["message"] == ("Jon is already on your staff. If this is someone "
                                                              "else, use their full name.")


def test_a_booking_with_someone_unknown_adds_them_and_books_with_them(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch, chairs=2)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", BEN, "Ben Test")       # Hana is busy at 13:00
    raw = says(type="cleaning", customer="new", customer_words="Anna Test", new_customer_name="Anna Test",
               new_customer_email=ANNA, from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon",
               staff_words="Jon")
    text = f"book Anna Test ({ANNA}) with Jon for a cleaning on Tuesday afternoon"
    out = chat(h, monkeypatch, text, raw)
    assert out["status"] == "needs_answers", out
    who = out["questions"][0]
    assert (who["question"], who["options"]) == ("I don't know Jon. Is Jon new staff, a customer, a room/car/machine, or someone you have under another name?",
                                                 ["New staff", "A customer", "A room, car or machine",
                                                  "Someone I have under another name"])
    out = answer(h, monkeypatch, out, raw, (who["question"], "New staff"))
    assert [(q["question"], q["options"]) for q in out["questions"]] == [(ROLE_Q, ["dentist", "hygienist"]),
                                                                         (EMAIL_Q, ["No email"])]
    ready = answer(h, monkeypatch, out, raw, (ROLE_Q, "hygienist"), (EMAIL_Q, JON))
    assert ready["status"] == "ready" and ready["kind"] == "add", ready
    assert ready["setup"] == [f"Add Jon to your staff: hygienist; email {JON}: their shifts go to their calendar."]
    assert ready["words"] == (f"Add Jon to your staff: hygienist; email {JON}: their shifts go to their calendar. "
                              "Book Anna Test for a cleaning: Cleaning with Jon, Tue 3 Mar 13:00-13:45, Chair 2 "
                              f"(Downtown) (as asked). Emails: Anna Test <{ANNA}> (invite); Jon <{JON}> (shift update).")
    assert "Jon" not in staff_names(h)
    r = confirm(h, ready)
    assert r.status_code == 201, r.text
    done = r.json()
    wait_job(h, done["job_id"])
    got = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-03", "to": "2026-03-03"}).json()
    anna = next(a for a in got["appointments"] if a["customers"][0]["email"] == ANNA)
    assert anna["start"] == "2026-03-03T13:00" and anna["staff"] == ["Jon"]
    assert any(c["summary"].startswith("Jon") for c in cal.cals.values())          # Jon's own calendar, with the shift


def test_a_new_person_is_not_added_when_the_booking_then_fails(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    raw = says(type="cleaning", customer="new", customer_words="Anna Test", new_customer_name="Anna Test",
               new_customer_email=ANNA, from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon",
               staff_words="Jon")
    out = chat(h, monkeypatch, f"book Anna Test ({ANNA}) with Jon for a cleaning on Tuesday afternoon", raw)
    out = answer(h, monkeypatch, out, raw, (out["questions"][0]["question"], "New staff"))
    ready = answer(h, monkeypatch, out, raw, (ROLE_Q, "a hygienist"), (EMAIL_Q, "no email"))
    assert ready["status"] == "ready" and ready["options"][0]["start"] == "2026-03-03T13:00", ready
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", BEN, "Ben Test")       # the time is taken meanwhile
    r = confirm(h, ready)
    assert r.status_code == 409, r.text
    assert "Jon" not in staff_names(h) and "jon" not in people_of_the_week(h)      # nothing half done


def test_an_unknown_name_can_be_someone_already_on_the_staff(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    raw = says(type="cleaning", customer="new", customer_words="Anna Test", new_customer_name="Anna Test",
               new_customer_email=ANNA, from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon",
               staff_words="Hanna")
    out = chat(h, monkeypatch, f"book Anna Test ({ANNA}) with Hanna on Tuesday afternoon", raw)
    ready = answer(h, monkeypatch, out, raw, (out["questions"][0]["question"], "Hana"))
    assert ready["status"] == "ready" and "setup" not in ready and "with Hana" in ready["words"], ready


def test_a_staff_member_added_by_the_form_joins_the_published_weeks_too(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    r = client.post("/app/v1/staff", headers=h, json={"name": "Jon", "skills": ["hygienist"]})
    assert r.status_code == 201 and "jon" in people_of_the_week(h)


def test_out_from_a_time_runs_to_closing_whatever_part_of_the_day_the_model_picked():
    from app.enduser import chat as C
    ctx = {"today": "2026-03-01", "staff": [], "customers": [], "appointments": [], "types": [],
           "resources": [{"id": "bay-2", "name": "Bay 2", "type": "bay"}]}
    raw = {"kind": "absence", "unavailable": "resource:bay-2", "unavailable_words": "Bay 2", "from_day": "2026-03-04",
           "to_day": "2026-03-04", "day_part": "afternoon", "earliest_time": "14:00", "latest_time": ""}
    out = C.check(ctx, raw, "Bay 2 is closed for cleaning Wednesday from 2pm", [])
    assert out["request"]["part"] == {"name": "14:00-24:00", "from": "14:00", "to": "24:00"}
    out = C.check(ctx, {**raw, "day_part": "morning", "earliest_time": "", "latest_time": "11:00"},
                  "Bay 2 is closed Wednesday until 11", [])
    assert out["request"]["part"] == {"name": "00:00-11:00", "from": "00:00", "to": "11:00"}


def test_a_move_to_a_time_with_no_day_keeps_the_appointments_day():
    from app.enduser import chat as C
    ctx = {"today": "2026-03-01", "staff": [], "resources": [], "types": [{"type": "cleaning", "bookable": True}],
           "customers": [{"id": "c1", "name": "Anna Berg", "email": "x@example.com"}],
           "appointments": [{"id": "a1", "customer": "c1", "type": "cleaning", "start": "2026-03-04T10:00",
                             "end": "2026-03-04T10:45"}]}
    raw = {"kind": "move", "customer": "c1", "customer_words": "Anna Berg", "appointment": "a1", "day_part": "any",
           "earliest_time": "16:00", "from_day": "", "to_day": ""}
    out = C.check(ctx, raw, "Push Anna Berg's cleaning on the 4th to 4pm or later", [])
    assert out["status"] == "ready" and (out["request"]["from_day"], out["request"]["to_day"]) == ("2026-03-04",) * 2
    asked = {"questions": [{"about": "when", "question": "Which day should the cleaning move to?", "options": []}]}
    out = C.check(ctx, {**raw, **asked}, "Push Anna Berg's cleaning on the 4th to 4pm or later", [])
    assert out["status"] == "ready", out                       # the model's own day question: settled, not asked
    out = C.check(ctx, {**raw, "earliest_time": ""}, "Move Anna Berg's cleaning", [])
    assert [q["question"] for q in out["questions"]] == ["Which day or days?"]      # no time either: asked


def test_a_possessive_name_is_the_name():
    from app.enduser import chat as C
    ctx = {"today": "2026-03-01", "staff": [], "resources": [], "types": [{"type": "whitening", "bookable": True}],
           "customers": [{"id": "c3", "name": "Ben Test", "email": "x@example.com"}],
           "appointments": [{"id": "a4", "customer": "c3", "type": "whitening", "start": "2026-03-04T10:00",
                             "end": "2026-03-04T10:45"}]}
    raw = {"kind": "move", "customer": "", "customer_words": "Ben's", "from_day": "2026-03-10", "to_day": "2026-03-10",
           "day_part": "any"}
    out = C.check(ctx, raw, "Move Ben's whitening to Tuesday 10 March", [])
    assert out["status"] == "ready" and out["request"]["customer"] == {"id": "c3"} and out["request"]["appointment"] == "a4"
