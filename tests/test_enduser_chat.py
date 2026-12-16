"""Appointments and absences in plain English (APP_PLAN.md section 7, step C): add, move, cancel and staff
absences through POST /app/v1/chat -> confirm. The model is faked (its structured answer is given); the names,
questions, placing, repairs, "can't be covered" with new times, and who gets emailed are the real code.
Fake Google Calendar; staff and customers use only the owner's +test addresses."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import place as P
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, cal, model_says, publish  # noqa: F401
from test_enduser_appts import sends, wait_job
from test_enduser_place import ANNA, BEN, HANA, MIA, SAME, clinic

client = TestClient(app)
ZOE = "mpakaobed90+test12@gmail.com"


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; the test week is next week


def says(**kw):
    out = {"kind": "add", "type": "", "customer": "", "customer_words": "", "new_customer_name": "",
           "new_customer_email": "", "appointment": "", "from_day": "", "to_day": "", "day_part": "any",
           "earliest_time": "", "latest_time": "", "staff": "", "staff_words": "", "same_as_last": False,
           "questions": []}
    out.update(kw)
    return out


def chat(h, monkeypatch, text, *answers):
    model_says(monkeypatch, *answers)
    r = client.post("/app/v1/chat", headers=h, json={"text": text})
    assert r.status_code == 200, r.text
    return r.json()


def confirm(h, out, **body):
    return client.post("/app/v1/chat/confirm", headers=h, json={"proposal_id": out["proposal_id"], **body})


def two_hygienists(fake, cal, monkeypatch):  # noqa: F811
    return clinic(fake, cal, monkeypatch, hygienists=(("Hana", HANA), ("Mia", MIA)), chairs=2, extra_rules=(SAME,))


def book(h, rooms, start, end, email, name, room=0):
    r = client.post("/app/v1/appointments", headers=h, json={
        "type": "cleaning", "start": start, "end": end, "room_id": rooms[room]["id"],
        "customers": [{"email": email, "name": name}]})
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    return r.json()["appointment"]


def staff_of(h, day, appt_id):
    got = client.get("/app/v1/appointments", headers=h, params={"from": day, "to": day}).json()["appointments"]
    return next(a for a in got if a["id"] == appt_id)


def test_add_books_the_earliest_fit_and_says_who_is_emailed(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    out = chat(h, monkeypatch, f"book Anna Test ({ANNA}) for a cleaning on Tuesday afternoon",
               says(type="cleaning", customer="new", customer_words="Anna Test", new_customer_name="Anna Test",
                    new_customer_email=ANNA, from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon"))
    assert out["status"] == "ready" and out["kind"] == "add", out
    assert out["words"] == ("Book Anna Test for a cleaning: Cleaning with Hana, Tue 3 Mar 13:00-13:45, Chair 1 "
                            f"(Downtown). Emails: Anna Test <{ANNA}> (invite); Hana <{HANA}> (shift update).")
    assert [o["start"] for o in out["options"]] == ["2026-03-03T13:00", "2026-03-03T13:45", "2026-03-03T14:30"]
    assert all("staff_refs" not in o for o in out["options"])
    r = confirm(h, out, option=1)
    assert r.status_code == 201, r.text
    done = r.json()
    assert done["appointment"]["start"] == "2026-03-03T13:45" and done["appointment"]["source"] == "chat"
    wait_job(h, done["job_id"])
    assert sends(cal, "Appointments") == [("create", "Appointments · Smile Dental", "all")]
    assert confirm(h, out).status_code == 404                                   # used up


def test_a_new_customer_without_an_email_is_asked_for_it(fake, cal, monkeypatch):  # noqa: F811
    h, _, _ = clinic(fake, cal, monkeypatch)
    raw = says(type="cleaning", customer="new", customer_words="Zoe", new_customer_name="Zoe",
               from_day="2026-03-04", to_day="2026-03-04")
    out = chat(h, monkeypatch, "book Zoe for a cleaning on Wednesday", raw)
    assert out["status"] == "needs_answers"
    q = out["questions"][0]
    assert q["question"] == "What is Zoe's email address? (The invite goes there.)", q
    model_says(monkeypatch, raw)
    r = client.post("/app/v1/chat/answer", headers=h, json={"proposal_id": out["proposal_id"],
                                                             "answers": [{"question_id": q["id"], "answer": ZOE}]})
    assert r.status_code == 200, r.text
    ready = r.json()
    assert ready["status"] == "ready" and f"Zoe <{ZOE}> (invite)" in ready["words"], ready


def test_a_name_two_customers_share_is_asked_whatever_the_model_guessed(fake, cal, monkeypatch):  # noqa: F811
    h, _, rooms = clinic(fake, cal, monkeypatch)
    book(h, rooms, "2026-03-02T13:00", "2026-03-02T13:45", ANNA, "Anna Test")
    book(h, rooms, "2026-03-02T14:00", "2026-03-02T14:45", BEN, "Anna Berg")
    raw = says(type="cleaning", customer="c2", customer_words="Anna", from_day="2026-03-05", to_day="2026-03-05")
    out = chat(h, monkeypatch, "book Anna for a cleaning on Thursday", raw)
    assert out["status"] == "needs_answers"
    q = out["questions"][0]
    assert q["question"] == "Which Anna?" and q["options"] == [f"Anna Berg <{BEN}>", f"Anna Test <{ANNA}>"], q
    model_says(monkeypatch, raw)
    r = client.post("/app/v1/chat/answer", headers=h, json={"proposal_id": out["proposal_id"],
                                                             "answers": [{"question_id": q["id"], "answer": "Anna Test"}]})
    assert r.json()["status"] == "ready" and r.json()["words"].startswith("Book Anna Test for a cleaning"), r.json()


def test_same_as_last_time_when_that_person_is_out(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    first = chat(h, monkeypatch, "book Anna with Mia on Monday",
                 says(type="cleaning", customer="new", customer_words="Anna Test", new_customer_name="Anna Test",
                      new_customer_email=ANNA, from_day="2026-03-02", to_day="2026-03-02", staff="mia", staff_words="Mia"))
    assert first["options"][0]["staff"] == ["Mia"]
    wait_job(h, confirm(h, first).json()["job_id"])
    away = chat(h, monkeypatch, "Mia is off on Wednesday",
                says(kind="absence", staff="mia", staff_words="Mia", from_day="2026-03-04", to_day="2026-03-04"))
    assert away["status"] == "ready" and away["words"].startswith("Mia is out Wednesday 4 Mar. Mia has no work then"), away
    assert away["emails"] == [] and away["words"].endswith("Nobody is emailed.")
    r = confirm(h, away)
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    again = chat(h, monkeypatch, "book Anna again on Wednesday, same hygienist as last time",
                 says(type="cleaning", customer="c1", customer_words="Anna", from_day="2026-03-04", to_day="2026-03-04",
                      same_as_last=True))
    assert again["options"][0]["staff"] == ["Hana"]
    assert "(Mia is out, booked with Hana)" in again["words"], again["words"]


def test_move_gives_the_customer_one_update(fake, cal, monkeypatch):  # noqa: F811
    h, _, rooms = clinic(fake, cal, monkeypatch)
    a = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    cal.sent.clear()
    out = chat(h, monkeypatch, "move Anna's cleaning to Thursday afternoon",
               says(kind="move", type="cleaning", customer="c1", customer_words="Anna", from_day="2026-03-05",
                    to_day="2026-03-05", day_part="afternoon"))
    assert out["status"] == "ready", out
    assert out["words"] == ("Move Anna Test's cleaning on Tue 3 Mar 13:00 to Cleaning with Hana, Thu 5 Mar "
                            "13:00-13:45, Chair 1 (Downtown) (Hana has it now). Emails: Anna Test "
                            f"<{ANNA}> (update: new time); Hana <{HANA}> (shift update).")
    r = confirm(h, out)
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    assert r.json()["appointment"]["id"] == a["id"] and r.json()["appointment"]["start"] == "2026-03-05T13:00"
    assert sends(cal, "Appointments") == [("update", "Appointments · Smile Dental", "all")]   # one email


def test_cancel_says_who_is_told(fake, cal, monkeypatch):  # noqa: F811
    h, _, rooms = clinic(fake, cal, monkeypatch)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    cal.sent.clear()
    out = chat(h, monkeypatch, "cancel Anna's appointment",
               says(kind="cancel", customer="c1", customer_words="Anna"))
    assert out["words"] == (f"Cancel Anna Test's cleaning on Tue 3 Mar 13:00 with Hana. Emails: Anna Test <{ANNA}> "
                            f"(cancellation); Hana <{HANA}> (shift update).")
    r = confirm(h, out)
    assert r.status_code == 201, r.text
    job = wait_job(h, r.json()["job_id"])
    assert r.json()["appointment"]["status"] == "cancelled"
    told = sorted((n["event"].split(":")[0], n["action"], n["recipients"]) for n in job["notified"])
    assert told == [("appt", "cancel", 1), ("staff", "cancel", 1)], job["notified"]   # Anna, and Hana's shift
    assert sends(cal, "Appointments") == [("delete", "Appointments · Smile Dental", "all")]


def test_an_absence_others_can_cover(fake, cal, monkeypatch):  # noqa: F811
    h, _, rooms = two_hygienists(fake, cal, monkeypatch)
    a = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    who = staff_of(h, "2026-03-03", a["id"])["staff"][0]
    other = "Mia" if who == "Hana" else "Hana"
    cal.sent.clear()
    out = chat(h, monkeypatch, f"{who} is sick on Tuesday",
               says(kind="absence", staff=who.lower(), staff_words=who, from_day="2026-03-03", to_day="2026-03-03"))
    assert out["status"] == "ready" and out["uncovered"] == [], out
    assert out["changes"] == [f"Tue 3 Mar 13:00 cleaning (Chair 1): {other} instead of {who}"]
    assert {e["name"]: e["what"] for e in out["emails"]} == {"Hana": "shift update", "Mia": "shift update"}
    r = confirm(h, out)
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    assert staff_of(h, "2026-03-03", a["id"])["staff"] == [other]
    assert sends(cal, "Appointments") == []                                    # the customer isn't told
    # the absence is listed, and taken back when they are back (nobody is moved back automatically)
    [ab] = client.get("/app/v1/absences", headers=h).json()["absences"]
    assert ab["person"] == who and ab["from"] == "2026-03-03T00:00" and ab["to"] == "2026-03-04T00:00", ab
    back = client.delete(f"/app/v1/absences/{ab['id']}", headers=h)
    assert back.status_code == 200, back.text
    wait_job(h, back.json()["job_id"])
    assert client.get("/app/v1/absences", headers=h).json()["absences"] == []
    assert client.delete(f"/app/v1/absences/{ab['id']}", headers=h).status_code == 404


def test_an_appointment_nobody_can_cover_gets_new_times_and_one_update(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test", room=0)
    ben = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", BEN, "Ben Test", room=1)
    absent = staff_of(h, "2026-03-03", anna["id"])["staff"][0]
    other = staff_of(h, "2026-03-03", ben["id"])["staff"][0]
    assert {absent, other} == {"Hana", "Mia"}
    cal.sent.clear()
    out = chat(h, monkeypatch, f"{absent} is sick on Tuesday",
               says(kind="absence", staff=absent.lower(), staff_words=absent, from_day="2026-03-03", to_day="2026-03-03"))
    assert out["status"] == "ready", out
    [u] = out["uncovered"]
    assert u["words"] == "Anna Test's cleaning on Tue 3 Mar 13:00" and u["why"] == "no hygienist free", u
    assert [o["start"] for o in u["options"]] == ["2026-03-03T13:45", "2026-03-03T14:30", "2026-03-03T15:15"], u
    assert u["options"][0]["staff"] == [other]
    assert u["options"][0]["note"] == f"{absent} is out, booked with {other}"   # she saw Anna last: same-person rule
    assert "Can't be covered: Anna Test's cleaning on Tue 3 Mar 13:00 (no hygienist free); new time: " \
           f"Cleaning with {other}, Tue 3 Mar 13:45-14:30" in out["words"], out["words"]
    assert {e["name"]: e["what"] for e in out["emails"]} == {"Anna Test": "update: new time", "Hana": "shift update",
                                                             "Mia": "shift update"}
    nope = confirm(h, out)
    assert nope.status_code == 400 and nope.json()["error"] == "choose" and "u1" in nope.json()["message"]
    r = confirm(h, out, choices={"u1": 0})
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    moved = staff_of(h, "2026-03-03", anna["id"])
    assert moved["start"] == "2026-03-03T13:45" and moved["staff"] == [other]
    assert sends(cal, "Appointments") == [("update", "Appointments · Smile Dental", "all")]   # Anna: one email
    # the absence stays: placing on Tuesday never uses the absent person, and says why
    sid = next(s["id"] for s in staff.values() if s["name"] == absent)
    later = client.post("/app/v1/appointments/place", headers=h, json={
        "type": "cleaning", "window": {"from": "2026-03-03", "to": "2026-03-03"},
        "customers": [{"email": ZOE}], "preferred_staff_id": sid}).json()
    assert later["status"] == "fits" and all(o["staff"] == [other] for o in later["options"]), later
    assert later["options"][0]["note"].startswith(f"{absent} is out, booked with {other}")


def test_cancelling_an_appointment_nobody_can_cover(fake, cal, monkeypatch):  # noqa: F811
    h, _, rooms = two_hygienists(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test", room=0)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", BEN, "Ben Test", room=1)
    absent = staff_of(h, "2026-03-03", anna["id"])["staff"][0]
    cal.sent.clear()
    out = chat(h, monkeypatch, f"{absent} is out Tuesday",
               says(kind="absence", staff=absent.lower(), staff_words=absent, from_day="2026-03-03", to_day="2026-03-03"))
    bad = confirm(h, out, choices={"u1": 5})
    assert bad.status_code == 400
    r = confirm(h, out, choices={"u1": "cancel"})
    assert r.status_code == 201, r.text
    assert {e["name"]: e["what"] for e in r.json()["emails"]}["Anna Test"] == "cancellation"
    wait_job(h, r.json()["job_id"])
    assert sends(cal, "Appointments") == [("delete", "Appointments · Smile Dental", "all")]


def test_a_rule_is_sent_to_the_rules_screen(fake, cal, monkeypatch):  # noqa: F811
    h, _, _ = clinic(fake, cal, monkeypatch)
    out = chat(h, monkeypatch, "Hana never works Fridays", says(kind="rule"))
    assert out["status"] == "rule" and "rules screen" in out["message"]
    assert confirm(h, out).status_code == 409


def test_a_slot_of_the_hours_nobody_can_cover_is_listed_and_left_open_only_that_day(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)          # Dr. Lee is the only dentist; exams 09:00 Mon-Fri
    out = chat(h, monkeypatch, "Dr. Lee is out on Tuesday",
               says(kind="absence", staff="dr-lee", staff_words="Dr. Lee", from_day="2026-03-03", to_day="2026-03-03"))
    assert out["status"] == "ready", out
    [u] = out["uncovered"]
    assert u["shift"] is True and u["options"] == []
    assert u["words"] == "Tue 3 Mar 09:00-09:45 exam in Chair 1 (from your hours)" and u["why"] == "no dentist free", u
    assert "Can't be covered: Tue 3 Mar 09:00-09:45 exam in Chair 1 (from your hours) (no dentist free): confirming " \
           "leaves it open that day." in out["words"], out["words"]
    assert confirm(h, out).status_code == 400                                  # the owner has to say so
    assert confirm(h, out, choices={"u1": 0}).status_code == 400              # there is no new time for it
    r = confirm(h, out, choices={"u1": "leave_open"})
    assert r.status_code == 201, r.text
    job = wait_job(h, r.json()["job_id"])
    assert job["counts"]["deleted"] >= 1 and job["notified"] == []           # Dr. Lee has no email: nobody told
    days = {d["date"]: d for d in client.get("/app/v1/schedule", headers=h,
                                             params={"day": "2026-03-03"}).json()["days"]}
    exams = lambda day: [x for sh in days.get(day, {}).get("shifts", []) for x in sh["appointments"]   # noqa: E731
                         if x["type"] == "exam"]
    assert exams("2026-03-03") == [] and len(exams("2026-03-04")) == 1        # only that day
    # the record keeps it: a re-publish and a rebuild of the week both leave that exam out, with Dr. Lee away
    [ab] = client.get("/app/v1/absences", headers=h).json()["absences"]
    assert ab["person"] == "Dr. Lee" and ab["left_open"] == ["Tue 3 Mar 09:00 exam"], ab
    sid = client.get("/app/v1/schedule", headers=h, params={"day": "2026-03-03"}).json()["schedule_id"]
    assert publish(h, sid)["status"] == "done"
    days = {d["date"]: d for d in client.get("/app/v1/schedule", headers=h,
                                             params={"day": "2026-03-03"}).json()["days"]}
    assert exams("2026-03-03") == []
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    assert b["status"] in ("optimal", "feasible"), b
    assert "2026-03-03" not in {d["date"] for d in b["days"]}                # nothing for Dr. Lee on Tuesday
    assert publish(h, b["schedule_id"])["status"] == "done"
    days = {d["date"]: d for d in client.get("/app/v1/schedule", headers=h,
                                             params={"day": "2026-03-03"}).json()["days"]}
    assert exams("2026-03-03") == [] and len(exams("2026-03-04")) == 1
    assert [a["id"] for a in client.get("/app/v1/absences", headers=h).json()["absences"]] == [ab["id"]]
    # Dr. Lee is back: the exam left open comes back, staffed
    back = client.delete(f"/app/v1/absences/{ab['id']}", headers=h)
    assert back.status_code == 200 and back.json()["reopened"] == 1, back.text
    wait_job(h, back.json()["job_id"])
    days = {d["date"]: d for d in client.get("/app/v1/schedule", headers=h,
                                             params={"day": "2026-03-03"}).json()["days"]}
    assert [x["start"] for x in exams("2026-03-03")] == ["09:00"]


def test_the_day_a_request_names_is_computed_not_left_to_the_model():
    from datetime import date
    from app.enduser.chat import said_day
    sun = date(2026, 12, 13)                                   # a Sunday (the real run's "next Wednesday" miss)
    cases = {"book her Wednesday afternoon": "2026-12-16", "this Wednesday": "2026-12-16",
             "on Friday": "2026-12-18", "this Sunday": "2026-12-13", "next Sunday": "2026-12-20",
             "Dr. Patel is sick tomorrow": "2026-12-14", "today at 4": "2026-12-13", "Thurs morning": "2026-12-17",
             "Tuesday or Wednesday": None, "move his Wednesday cleaning to Thursday": None, "on the 18th": None,
             "next week": None, "in two weeks": None, "on December 18": None, "sometime soon": None,
             "every month": None, "Jon is sick on Friday 25 December": None, "Friday 25 Dec": None,
             "Friday the 25th of December": None, "on Friday 25/12": None, "Monday 21 Dec. afternoon": None,
             "Tuesday at 4 with Marco": "2026-12-15", "Friday at 10 maybe": "2026-12-18"}
    for text, want in cases.items():
        got, other = said_day(text, sun)
        assert (got.isoformat() if got else None) == want and other is None, (text, got, other)
    # "next <weekday>" while that weekday is still this week (Sunday to Saturday) has two readings: asked
    assert said_day("next Wednesday", sun) == (date(2026, 12, 16), date(2026, 12, 23))
    thu = date(2026, 12, 10)
    assert said_day("next Friday", thu) == (date(2026, 12, 11), date(2026, 12, 18))
    assert said_day("next Tuesday", thu) == (date(2026, 12, 15), None)      # Tuesday 15 is next week: clear
    assert said_day("next Thursday", thu) == (date(2026, 12, 17), None)


def test_next_weekday_still_this_week_is_asked_and_the_answer_settles_it(fake, cal, monkeypatch):  # noqa: F811
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday 1 March
    h, _, _ = clinic(fake, cal, monkeypatch)
    raw = says(type="cleaning", customer="new", customer_words="Anna Test", new_customer_name="Anna Test",
               new_customer_email=ANNA, from_day="2026-03-11", to_day="2026-03-11")
    out = chat(h, monkeypatch, "book Anna Test for a cleaning next Wednesday", raw)
    assert out["status"] == "needs_answers"
    [q] = out["questions"]
    assert q["question"] == "Wed 4 Mar or Wed 11 Mar?" and q["options"] == ["Wed 4 Mar", "Wed 11 Mar"], q
    model_says(monkeypatch, raw)
    r = client.post("/app/v1/chat/answer", headers=h, json={"proposal_id": out["proposal_id"],
                                                             "answers": [{"question_id": q["id"], "answer": "Wed 4 Mar"}]})
    assert r.json()["status"] == "ready" and "Wed 4 Mar" in r.json()["words"], r.json()


def test_plain_english_requests_have_a_daily_limit(fake, cal, monkeypatch):  # noqa: F811
    h, _, _ = clinic(fake, cal, monkeypatch)            # the clinic's rules were described once already today
    monkeypatch.setenv("APP_AI_DAILY_LIMIT", "2")
    assert client.get("/app/v1/me", headers=h).json()["ai_today"] == {"used": 1, "limit": 2, "day": "2026-03-01"}
    out = chat(h, monkeypatch, "Hana never works Fridays", says(kind="rule"))
    assert out["status"] == "rule"
    model_says(monkeypatch)                              # the model must not be asked again
    r = client.post("/app/v1/chat", headers=h, json={"text": "book Anna on Tuesday"})
    assert r.status_code == 429 and r.json()["error"] == "ai_limit" and "today's 2" in r.json()["message"], r.text
    r = client.post("/app/v1/rules/describe", headers=h, json={"text": "Hana works Mondays only."})
    assert r.status_code == 429
    items = client.get("/app/v1/needs-you", headers=h).json()["items"]
    assert any(i["kind"] == "ai_limit" for i in items), items
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 2, 8, 0))     # the next day
    assert client.get("/app/v1/me", headers=h).json()["ai_today"]["used"] == 0


def test_the_chat_history_is_kept_until_the_owner_deletes_it(fake, cal, monkeypatch):  # noqa: F811
    import uuid
    from app import db
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    first = chat(h, monkeypatch, "book Ben Test for a cleaning on Tuesday afternoon",
                 says(type="cleaning", customer="new", customer_words="Ben Test", new_customer_name="Ben Test",
                      from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon"))
    assert first["status"] == "needs_answers"
    q = first["questions"][0]
    model_says(monkeypatch, says(type="cleaning", customer="new", customer_words="Ben Test", new_customer_name="Ben Test",
                                 new_customer_email=BEN, from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon"))
    r = client.post("/app/v1/chat/answer", headers=h, json={"proposal_id": first["proposal_id"],
                                                            "answers": [{"question_id": q["id"], "answer": BEN}]})
    assert r.json()["status"] == "ready", r.text
    assert confirm(h, r.json()).status_code == 201
    second = chat(h, monkeypatch, f"book Anna Test ({ANNA}) for a cleaning on Wednesday afternoon",
                  says(type="cleaning", customer="new", customer_words="Anna Test", new_customer_name="Anna Test",
                       new_customer_email=ANNA, from_day="2026-03-04", to_day="2026-03-04", day_part="afternoon"))
    got = client.get("/app/v1/chat/history", headers=h).json()
    convs = got["conversations"]
    assert [c["text"] for c in convs] == [f"book Anna Test ({ANNA}) for a cleaning on Wednesday afternoon",
                                          "book Ben Test for a cleaning on Tuesday afternoon"]       # newest first
    newest, oldest = convs
    assert newest["id"] == second["proposal_id"] and newest["open"] and newest["confirmed_at"] is None
    assert newest["reply"]["status"] == "ready" and newest["reply"]["words"] == second["words"]
    assert oldest["answers"] == [{"question": q["question"], "answer": BEN}]
    assert oldest["confirmed_at"] and not oldest["open"]
    assert oldest["reply"]["words"].startswith("Book Ben Test for a cleaning: Cleaning with Hana, Tue 3 Mar")
    assert got["next_before"] is None
    page = client.get("/app/v1/chat/history", headers=h, params={"limit": 1}).json()
    assert [c["id"] for c in page["conversations"]] == [newest["id"]]
    page2 = client.get("/app/v1/chat/history", headers=h, params={"limit": 1, "before": page["next_before"]}).json()
    assert [c["id"] for c in page2["conversations"]] == [oldest["id"]]
    # nothing is deleted by itself: a request expired long ago is still there after a new one
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_proposals SET expires_at = now() - interval '400 days', created_at = created_at - "
                     "interval '401 days' WHERE id = %s", (uuid.UUID(oldest["id"]),))
    chat(h, monkeypatch, "book Anna Test again", says(kind="add", type="cleaning", customer_words="Anna Test"))
    ids = [c["id"] for c in client.get("/app/v1/chat/history", headers=h).json()["conversations"]]
    assert len(ids) == 3 and ids[-1] == oldest["id"]
    # another business sees and deletes nothing of it
    other = auth(sign_in(fake)[0])
    assert client.get("/app/v1/chat/history", headers=other).json()["conversations"] == []
    assert client.delete(f"/app/v1/chat/history/{newest['id']}", headers=other).status_code == 404
    assert client.delete("/app/v1/chat/history", headers=other).json() == {"deleted": 0}
    # delete one (it can't be confirmed any more), then all
    assert client.delete(f"/app/v1/chat/history/{newest['id']}", headers=h).json() == {"deleted": 1}
    assert confirm(h, second).status_code == 404
    assert client.delete(f"/app/v1/chat/history/{newest['id']}", headers=h).status_code == 404
    assert client.delete("/app/v1/chat/history", headers=h).json() == {"deleted": 2}
    assert client.get("/app/v1/chat/history", headers=h).json()["conversations"] == []
    assert client.get("/app/v1/chat/history", headers=h, params={"before": "yesterday"}).status_code == 400


def test_the_model_gets_customer_names_and_an_email_only_when_the_owner_wrote_it():
    from app.enduser.chat import user_message
    ctx = {"today": "2026-12-10", "types": [], "staff": [], "resources": [],
           "customers": [{"id": "c1", "name": "Lena Test", "email": "mpakaobed90+test15@gmail.com"},
                         {"id": "c2", "name": "", "email": "mpakaobed90+test16@gmail.com"}],
           "appointments": [{"id": "a1", "customer": "c2", "type": "wash", "start": "2026-12-14T09:00",
                             "end": "2026-12-14T10:00"}]}
    plain = user_message(ctx, "book Lena for a wash", [])
    assert "@" not in plain and "- c1: Lena Test\n- c2: (no name)" in plain and "- a1: c2, wash" in plain
    named = user_message(ctx, "move the wash", [{"question": "Who?", "answer": "mpakaobed90+TEST16@gmail.com"}])
    assert "- c2: (no name) <mpakaobed90+test16@gmail.com>" in named and "Lena Test\n" in named
    assert "test15" not in named and "- a1: mpakaobed90+test16@gmail.com, wash" in named


def test_someone_out_with_the_only_appointment_of_a_type_gets_new_times(fake, cal, monkeypatch):  # noqa: F811
    # Hana is the only hygienist and has the week's only cleaning: while her work is put back one slot at a time,
    # "every cleaning needs a hygienist" has no cleaning to apply to (it was refused as an unknown slot type)
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    out = chat(h, monkeypatch, "Hana is sick on Tuesday",
               says(kind="absence", staff="hana", staff_words="Hana", from_day="2026-03-03", to_day="2026-03-03"))
    assert out["status"] == "ready", out
    mine = [u for u in out["uncovered"] if u.get("appointment_id") == anna["id"]]
    assert len(mine) == 1 and mine[0]["options"], out["uncovered"]
