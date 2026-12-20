"""Anything a business has can be unavailable (APP_PLAN.md section 7, step C): one "unavailable" request for any
staff member or resource (room, chair, car, van, machine...), with the same rework, preview and emails as a staff
absence. The model is faked; the names, questions, rework, new times, emails, rebuilds and the horizon are the real
code. Fake Google Calendar; customers use only the owner's +test addresses."""
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import chat as C
from app.enduser import horizon as H
from app.enduser import place as P
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, cal, model_says, publish  # noqa: F401
from test_enduser_appts import sends, wait_job
from test_enduser_chat import book, chat, confirm, says, staff_of, two_hygienists
from test_enduser_place import ANNA, BEN
from test_enduser_horizon import wait_apply

client = TestClient(app)


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; the test week is next week


# -- reading who or what is unavailable (no database) -----------------------------------------------------------
CTX = {"today": "2026-03-01", "time_zone": "America/New_York", "types": [],
       "staff": [{"id": "hana", "name": "Hana", "skills": []}, {"id": "dr-lee", "name": "Dr. Lee", "skills": []},
                 {"id": "van", "name": "Van Nguyen", "skills": []}],
       "resources": [{"id": "room-1", "name": "Room 1", "type": "room"},
                     {"id": "room-2", "name": "Room 2", "type": "room"},
                     {"id": "van-1", "name": "Van 1", "type": "van"},
                     {"id": "van-2", "name": "Van 2", "type": "van"},
                     {"id": "x-ray", "name": "X-ray", "type": "machine"},
                     {"id": "car", "name": "Blue car", "type": "car"}],
       "customers": [], "appointments": []}


def read(words, text="", answers=(), **kw):
    raw = {"kind": "absence", "from_day": "2026-03-03", "to_day": "2026-03-03", "day_part": "any",
           "unavailable_words": words, **kw}
    return C.check(CTX, raw, text or f"{words} is unavailable on Tuesday", list(answers))


@pytest.mark.parametrize("words,field,ref", [
    ("Room 2", "resource", "room-2"), ("room 2", "resource", "room-2"), ("the X-ray machine", "resource", "x-ray"),
    ("the blue car", "resource", "car"), ("our car", "resource", "car"), ("Van 1", "resource", "van-1"),
    ("Hana", "staff", "hana"), ("Dr. Lee", "staff", "dr-lee")])
def test_any_staff_member_or_resource_can_be_named(words, field, ref):
    out = read(words)
    assert out["status"] == "ready" and out["request"].get(field) == ref, out
    assert ("staff" if field == "resource" else "resource") not in out["request"]


def test_a_name_that_fits_several_is_asked_and_the_answer_settles_it():
    out = read("the van", "the van is in the shop on Tuesday")
    assert out["status"] == "needs_answers"
    [q] = out["questions"]
    assert q["question"] == "Which van?", q
    assert q["options"] == ["Van Nguyen", "Van 1", "Van 2"], q                  # a person called Van too
    out = read("the van", "the van is in the shop on Tuesday", [{"question": q["question"], "answer": "Van 2"}])
    assert out["status"] == "ready" and out["request"]["resource"] == "van-2", out


def test_nothing_called_that_or_nothing_named_is_asked():
    out = read("the boat")
    assert out["status"] == "needs_answers" and out["questions"][0]["question"] == "I don't know Boat. Is Boat new staff, a customer, a room/car/machine, or someone you have under another name?", out
    out = read("the boat", "the boat is in the shop on Tuesday",
               [{"question": out["questions"][0]["question"], "answer": "that's Van 2"}])   # another name for it
    assert out["status"] == "ready" and out["request"]["resource"] == "van-2", out
    out = read("")
    assert out["questions"][0]["question"] == "Who or what is unavailable?", out


def test_the_model_s_pick_counts_only_when_the_text_names_nothing():
    assert read("", unavailable="resource:van-1")["request"]["resource"] == "van-1"
    assert read("Room 1", unavailable="resource:van-1")["request"]["resource"] == "room-1"   # the words win
    out = read("", text="It is broken on Tuesday")
    assert out["status"] == "needs_answers"
    assert read("Room 2", from_day="", to_day="", text="Room 2 is closed")["questions"][0]["question"] == \
        "Which days is Room 2 unavailable?"


def test_the_schema_lists_every_staff_member_and_resource():
    enum = C.schema(CTX)["properties"]["unavailable"]["enum"]
    assert "staff:hana" in enum and "resource:x-ray" in enum and "resource:van-2" in enum and "" in enum


# -- the rework ----------------------------------------------------------------------------------------------------
def closed_chair(h, monkeypatch, chair="Chair 1", ref="chair-1", part="any", day="2026-03-03"):
    return chat(h, monkeypatch, f"{chair} is broken on {datetime.fromisoformat(day):%A}",
                says(kind="absence", unavailable=f"resource:{ref}", unavailable_words=chair, from_day=day,
                     to_day=day, day_part=part))


def exams(h, day):
    days = {d["date"]: d for d in client.get("/app/v1/schedule", headers=h, params={"day": day}).json()["days"]}
    return [x["start"] for sh in days.get(day, {}).get("shifts", []) for x in sh["appointments"] if x["type"] == "exam"]


def test_a_resource_unavailable_frees_its_staff_leaves_its_hours_open_and_moves_its_appointments(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)        # exams 09:00 on Chair 1; cleanings on both
    anna = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test", room=0)
    ben = book(h, rooms, "2026-03-03T15:00", "2026-03-03T15:45", BEN, "Ben Test", room=1)
    had = staff_of(h, "2026-03-03", anna["id"])["staff"]
    cal.sent.clear()
    out = closed_chair(h, monkeypatch)
    assert out["status"] == "ready" and out["kind"] == "absence", out
    assert out["left_open"] == ["Tue 3 Mar 09:00-09:45 exam (was Dr. Lee)"], out
    [u] = out["uncovered"]
    assert u["words"] == "Anna Test's cleaning on Tue 3 Mar 13:00" and u["why"] == "Chair 1 is unavailable", u
    assert len(u["options"]) == 3 and all(o["room"] == "Chair 2" for o in u["options"]), u["options"]
    assert u["options"][0]["start"] == "2026-03-03T13:00" and u["options"][0]["staff"] == had   # same time, other chair
    assert all(not (o["start"] < "2026-03-03T15:45" and "2026-03-03T15:00" < o["end"]) for o in u["options"])  # Ben
    assert out["words"].startswith("Chair 1 is unavailable Tuesday 3 Mar. Left open: Tue 3 Mar 09:00-09:45 exam (was "
                                   "Dr. Lee). Needs a new time: Anna Test's cleaning on Tue 3 Mar 13:00 (Chair 1 is "
                                   "unavailable); new time: Cleaning with "), out["words"]
    emails = {e["name"]: e["what"] for e in out["emails"]}
    assert emails == {had[0]: "shift update"}, emails       # Anna: same time and place, nothing she sees changes
    assert all(e["what"] == "update: new time" for o in u["options"][1:] for e in o["emails"]
               if e["name"] == "Anna Test") and any(e["name"] == "Anna Test" for e in u["options"][1]["emails"])
    assert out["words"].endswith(" (shift update)."), out["words"]
    r = confirm(h, out, choices={"u1": 0})                              # the hours left open need no choice
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    moved = staff_of(h, "2026-03-03", anna["id"])
    assert moved["start"] == "2026-03-03T13:00" and moved["room_id"] == rooms[1]["id"] and moved["staff"] == had
    assert staff_of(h, "2026-03-03", ben["id"])["start"] == "2026-03-03T15:00"
    assert sends(cal, "Appointments") == []                             # as the proposal said: Anna isn't emailed
    assert exams(h, "2026-03-03") == [] and exams(h, "2026-03-04") == ["09:00"]               # only that day
    [ab] = client.get("/app/v1/absences", headers=h).json()["absences"]
    assert (ab["kind"], ab["name"], ab["left_open"]) == ("resource", "Chair 1", ["Tue 3 Mar 09:00 exam"]), ab
    assert ab["words"] == "Chair 1 is unavailable Tue 3 Mar 00:00 to Wed 4 Mar 00:00"

    # it stays: placing, booking by hand and a rebuild never use Chair 1 that day
    got = client.post("/app/v1/appointments/place", headers=h, json={
        "type": "cleaning", "window": {"from": "2026-03-03", "to": "2026-03-03"},
        "customers": [{"email": BEN}], "room_ids": [rooms[0]["id"]]}).json()
    assert got["status"] == "nothing_fits" and any("Chair 1 is unavailable" in w for w in got["why"]), got
    got = client.post("/app/v1/appointments/place", headers=h, json={
        "type": "cleaning", "window": {"from": "2026-03-03", "to": "2026-03-03"}, "customers": [{"email": BEN}]}).json()
    assert got["status"] == "fits" and all(o["room"] == "Chair 2" for o in got["options"]), got
    by_hand = client.post("/app/v1/appointments", headers=h, json={
        "type": "cleaning", "start": "2026-03-03T16:00", "end": "2026-03-03T16:45", "room_id": rooms[0]["id"],
        "customers": [{"email": BEN, "name": "Ben Test"}]})
    assert by_hand.status_code == 409 and by_hand.json()["error"] == "unavailable", by_hand.text
    wed = client.post("/app/v1/appointments", headers=h, json={              # Wednesday: Chair 1 as usual
        "type": "cleaning", "start": "2026-03-04T16:00", "end": "2026-03-04T16:45", "room_id": rooms[0]["id"],
        "customers": [{"email": BEN, "name": "Ben Test"}]})
    assert wed.status_code == 201, wed.text
    wait_job(h, wed.json()["job_id"])
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    assert b["status"] in ("optimal", "feasible"), b
    assert publish(h, b["schedule_id"])["status"] == "done"
    assert exams(h, "2026-03-03") == [] and exams(h, "2026-03-04") == ["09:00"]
    assert staff_of(h, "2026-03-03", anna["id"])["room_id"] == rooms[1]["id"]
    week = next(w for w in client.get("/app/v1/future", headers=h).json()["weeks"] if w["from"] == "2026-03-02")
    assert week["up_to_date"] and week["follows_old"] == [], week           # the closure isn't "old hours"
    items = client.get("/app/v1/needs-you", headers=h).json()["items"]
    assert [i["words"] for i in items if i["kind"] == "left_open"] == [
        "Tue 3 Mar 09:00 exam is left open (Chair 1 is unavailable)."], items

    # usable again: the exam comes back, staffed; nobody is moved back
    back = client.delete(f"/app/v1/absences/{ab['id']}", headers=h)
    assert back.status_code == 200 and back.json()["reopened"] == 1, back.text
    wait_job(h, back.json()["job_id"])
    assert exams(h, "2026-03-03") == ["09:00"]
    assert staff_of(h, "2026-03-03", anna["id"])["room_id"] == rooms[1]["id"]
    assert client.get("/app/v1/absences", headers=h).json()["absences"] == []


def test_part_of_a_day_and_the_hours_left_open_come_back_through_the_horizon(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test", room=0)
    out = closed_chair(h, monkeypatch, part="morning")                 # 09:00 exam yes, 13:00 cleaning no
    assert out["status"] == "ready" and out["uncovered"] == [], out
    assert out["left_open"] == ["Tue 3 Mar 09:00-09:45 exam (was Dr. Lee)"]
    assert out["emails"] == [] and out["words"].endswith("Nobody is emailed."), out   # Dr. Lee has no email
    r = confirm(h, out)
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    assert exams(h, "2026-03-03") == [] and staff_of(h, "2026-03-03", anna["id"])["room_id"] == rooms[0]["id"]
    # new hours on Chair 1 that morning: they stay out (the closure isn't "old hours"), also after "apply"
    hours = client.get("/app/v1/hours", headers=h).json()["slots"]
    hours.append({"type": "exam", "room_id": rooms[0]["id"], "days": ["TU"], "times": [{"start": "10:00", "end": "10:45"}]})
    assert client.put("/app/v1/hours", headers=h, json={"slots": hours}).status_code == 200
    week = next(w for w in client.get("/app/v1/future", headers=h).json()["weeks"] if w["from"] == "2026-03-02")
    assert week["up_to_date"], week
    assert client.post("/app/v1/future/apply", headers=h).status_code == 202
    wait_apply(h)
    assert exams(h, "2026-03-03") == [] and staff_of(h, "2026-03-03", anna["id"])["start"] == "2026-03-03T13:00"
    # a rebuild of the week has the new 10:00 exam on Wednesday only (Tuesday morning Chair 1 is unavailable)
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    assert b["status"] in ("optimal", "feasible"), b
    assert publish(h, b["schedule_id"])["status"] == "done"
    assert exams(h, "2026-03-03") == []


def test_a_resource_with_nothing_on_it_changes_nothing(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    cal.sent.clear()
    out = closed_chair(h, monkeypatch, chair="Chair 2", ref="chair-2")
    assert out["status"] == "ready" and out["uncovered"] == [] and out["left_open"] == [], out
    assert out["words"] == ("Chair 2 is unavailable Tuesday 3 Mar. Nothing is booked or scheduled on Chair 2 then; "
                            "nothing else changes. Nobody is emailed."), out["words"]
    r = confirm(h, out)
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    [ab] = client.get("/app/v1/absences", headers=h).json()["absences"]
    back = client.delete(f"/app/v1/absences/{ab['id']}", headers=h)
    assert back.status_code == 200 and back.json()["scheduled"] is False and back.json()["reopened"] == 0
    assert sends(cal, "Appointments") == []


def test_an_appointment_with_no_other_time_can_be_cancelled(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-06T16:00", "2026-03-06T16:45", ANNA, "Anna Test", room=0)   # Friday
    full = [("13:00", "13:45"), ("13:45", "14:30"), ("14:30", "15:15"), ("15:15", "16:00"), ("16:00", "16:45")]
    for i, (s0, s1) in enumerate(full):                                 # Chair 2 is full that afternoon
        book(h, rooms, f"2026-03-06T{s0}", f"2026-03-06T{s1}", f"mpakaobed90+test{20 + i}@gmail.com", f"Test {i}",
             room=1)
    cal.sent.clear()
    out = closed_chair(h, monkeypatch, day="2026-03-06")
    [u] = out["uncovered"]
    assert u["options"] == [] and u["why_no_time"], u
    assert "it can only be cancelled" in out["words"], out["words"]
    assert confirm(h, out, choices={"u1": 0}).status_code == 400
    r = confirm(h, out, choices={"u1": "cancel"})
    assert r.status_code == 201, r.text
    assert {e["name"]: e["what"] for e in r.json()["emails"]}["Anna Test"] == "cancellation"
    wait_job(h, r.json()["job_id"])
    assert sends(cal, "Appointments") == [("delete", "Appointments · Smile Dental", "all")]
    left = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-06", "to": "2026-03-06"}).json()
    assert anna["id"] not in {a["id"] for a in left["appointments"]}


def test_a_new_time_because_of_a_resource_emails_the_customer_once(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test", room=0)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", BEN, "Ben Test", room=1)     # Chair 2 taken at 13:00
    cal.sent.clear()
    out = closed_chair(h, monkeypatch)
    [u] = out["uncovered"]
    pick = u["options"][0]
    assert pick["room"] == "Chair 2" and pick["start"] == "2026-03-03T13:45", u
    assert {e["name"]: e["what"] for e in out["emails"]}["Anna Test"] == "update: new time", out["emails"]
    r = confirm(h, out, choices={"u1": 0})
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    assert staff_of(h, "2026-03-03", anna["id"])["start"] == "2026-03-03T13:45"
    assert sends(cal, "Appointments") == [("update", "Appointments · Smile Dental", "all")]   # one email


def test_loose_words_ask_and_the_model_s_own_questions_never_repeat_ours():
    out = read("one of the rooms", "One of the rooms is out of order on Tuesday",
               questions=[{"question": "Which room is out of order?", "options": ["resource:room-1"]}])
    assert out["status"] == "needs_answers"
    assert [(q["question"], q["options"]) for q in out["questions"]] == [("Which room?", ["Room 1", "Room 2"])], \
        out["questions"]                                                  # ours only, once
    out = read("Room 2", "One of the rooms is out of order on Tuesday",  # the answer, read by the model next time
               answers=[{"question": "Which room?", "answer": "Room 2"}])
    assert out["status"] == "ready" and out["request"]["resource"] == "room-2", out
    out = read("the x-ray thing", "the x-ray thing is broken on Tuesday", questions=[])
    assert out["status"] == "needs_answers", out                        # one loose match: asked, not guessed
    # with nothing of ours to ask, the model's question is shown, with names instead of ids
    out = read("Van 1", "Van 1 is in the shop Tuesday, or maybe Van 2",
               questions=[{"question": "Van 1 or Van 2?", "options": ["resource:van-1", "resource:van-2"]}])
    assert [(q["question"], q["options"]) for q in out["questions"]] == [("Van 1 or Van 2?", ["Van 1", "Van 2"])]
