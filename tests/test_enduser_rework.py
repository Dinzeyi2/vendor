"""Staff rework: a staff member who declines a shift in their calendar is out for it (the same absence as "Hana is
sick" in chat, for that shift's hours). Off: only logged. Ask first: a proposal in needs-you. Automatic: done at
once when only staff change; an appointment that would need a new time is left to the owner unless
move_customers. Undo removes the absence. Fake Google Calendar; staff and customers use only +test addresses."""
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import automations as AU
from app.enduser import gcal, store
from app.enduser import place as P
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, model_says, publish  # noqa: F401
from test_enduser_place import ANNA, HANA, MIA, SAME, clinic
from test_enduser_watch import WatchedCalendar
from test_enduser_waitlist import book, idle, log, react

client = TestClient(app)


@pytest.fixture
def cal(monkeypatch, fake):  # noqa: F811
    c = WatchedCalendar()
    monkeypatch.setattr(gcal, "_request", c)
    monkeypatch.setattr(gcal.time, "sleep", lambda s: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    return c


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; the test week is next
    monkeypatch.setattr(AU, "_soon", lambda fn: fn())


def setup(fake, cal, monkeypatch, mode="auto", move_customers=False, two=True):  # noqa: F811
    if two:
        h, staff, rooms = clinic(fake, cal, monkeypatch, hygienists=(("Hana", HANA), ("Mia", MIA)), chairs=2,
                                 extra_rules=(SAME,))
    else:
        h, staff, rooms = clinic(fake, cal, monkeypatch)
    bid = uuid.UUID(client.get("/app/v1/me", headers=h).json()["business"]["id"])
    r = client.put("/app/v1/automations/rework", headers=h, json={"mode": mode, "move_customers": move_customers})
    assert r.status_code == 200 and r.json()["mode"] == mode, r.text
    return h, bid, rooms


def shift_answer(cal, email, day, response):
    """The staff member answers their shift event on `day` in their calendar."""
    for cid, c in cal.cals.items():
        for eid, e in c["events"].items():
            if (e.get("start") or {}).get("dateTime", "").startswith(day) and any(
                    a["email"] == email for a in e.get("attendees") or []):
                for a in e["attendees"]:
                    if a["email"] == email:
                        a["responseStatus"] = response
                cal.changed(cid, eid)
                return e
    raise AssertionError(f"no shift for {email} on {day}")


def who_has(h, day, appt_id):
    got = client.get("/app/v1/appointments", headers=h, params={"from": day, "to": day}).json()["appointments"]
    return next(a for a in got if a["id"] == appt_id)["staff"]


def absences(h):
    return client.get("/app/v1/absences", headers=h).json()["absences"]


def test_automatic_when_others_can_cover_and_undo(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    hyg = who_has(h, "2026-03-03", anna["id"])[0]
    email, other = (HANA, "Mia") if hyg == "Hana" else (MIA, "Hana")
    react(bid)                                                     # first look: nothing acted on
    cal.sent.clear()
    shift_answer(cal, email, "2026-03-03", "declined")
    react(bid)
    assert who_has(h, "2026-03-03", anna["id"]) == [other]         # handed over, the same time and place
    assert [(a["person"], a["from"], a["to"]) for a in absences(h)] == [(hyg, "2026-03-03T13:00", "2026-03-03T13:45")]
    kinds = [x[:2] for x in log(h)]
    assert kinds == [("staff_out", "done"), ("rework", "done")]
    assert log(h)[0][2] == f"{hyg} declined their Tue 3 Mar 13:00-13:45 shift in their calendar."
    assert f"{hyg} is out Tuesday 3 Mar (13:00-13:45)." in log(h)[1][2] and "(shift update)" in log(h)[1][2]
    assert f"Changes: Tue 3 Mar 13:00 cleaning (Chair " in log(h)[1][2] and f"{other} instead of {hyg}" in log(h)[1][2]
    assert not [1 for what, _, send, b in cal.sent if send == "all" and any(
        a["email"] == ANNA for a in b.get("attendees") or [])]     # the customer isn't emailed: nothing she sees changed
    hist = client.get("/app/v1/chat/history", headers=h).json()["conversations"][0]
    assert hist["source"] == "calendar" and hist["confirmed_at"]   # in the history, with where it came from
    # undo: they count as working again; nobody is moved back
    rw = next(a for a in client.get("/app/v1/actions", headers=h).json()["actions"] if a["kind"] == "rework")
    assert rw["undo"] is True
    p = client.get(f"/app/v1/actions/{rw['id']}/undo", headers=h).json()
    assert p["words"].startswith(f"{hyg} counts as working again then: the absence is removed")
    assert client.post(f"/app/v1/actions/{rw['id']}/undo", headers=h).status_code == 200
    idle(bid)
    assert absences(h) == [] and who_has(h, "2026-03-03", anna["id"]) == [other]
    assert client.post(f"/app/v1/actions/{rw['id']}/undo", headers=h).status_code == 409


def test_an_appointment_needing_a_new_time_is_left_to_the_owner(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, two=False)       # Hana is the only hygienist
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    react(bid)
    shift_answer(cal, HANA, "2026-03-03", "declined")
    react(bid)
    assert who_has(h, "2026-03-03", anna["id"]) == ["Hana"] and absences(h) == []      # nothing done yet
    items = [i for i in client.get("/app/v1/needs-you", headers=h).json()["items"] if i["kind"] == "automation_proposed"]
    assert len(items) == 1 and items[0]["words"].startswith("Hana declined their Tue 3 Mar 13:00-13:45 shift in their "
                                                             "calendar. Hana is out Tuesday 3 Mar (13:00-13:45).")
    assert items[0]["words"].endswith("An appointment would need a new time: you choose it.")
    u = items[0]["uncovered"][0]
    assert u["ref"] and u["options"] and "_appointment" not in u
    r = client.post(f"/app/v1/actions/{items[0]['action_id']}/confirm", headers=h, json={})
    assert r.status_code == 400 and r.json()["error"] == "choose"
    r = client.post(f"/app/v1/actions/{items[0]['action_id']}/confirm", headers=h, json={"choices": {u["ref"]: 0}})
    assert r.status_code == 200, r.text
    idle(bid)
    moved = store.appointment(bid, uuid.UUID(anna["id"]))
    assert moved["start"] == u["options"][0]["start"] and absences(h)[0]["person"] == "Hana"
    assert "(update: new time)" in log(h)[-1][2]


def test_move_customers_takes_the_first_new_time_and_off_only_logs(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, two=False, move_customers=True)
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    react(bid)
    shift_answer(cal, HANA, "2026-03-03", "declined")
    react(bid)
    idle(bid)
    assert store.appointment(bid, uuid.UUID(anna["id"]))["start"] != "2026-03-03T13:00"
    assert [x[:2] for x in log(h)] == [("staff_out", "done"), ("rework", "done")]
    words = client.get("/app/v1/automations", headers=h).json()["automations"][1]["words"]
    assert words.endswith("an appointment that would need a new time gets the first one (its customer is told).")
    # off: a decline is only written down
    client.put("/app/v1/automations/rework", headers=h, json={"mode": "off"})
    b = book(h, rooms, "2026-03-04T13:00", ANNA, "Anna Test")
    shift_answer(cal, HANA, "2026-03-04", "declined")
    react(bid)
    assert log(h)[-1] == ("staff_out", "done", "Hana declined their Wed 4 Mar 13:00-13:45 shift in their calendar. "
                                                "Staff rework is off: nothing changed. Tell me in chat if they're out.")
    assert store.appointment(bid, uuid.UUID(b["id"]))["start"] == "2026-03-04T13:00"


def test_ask_first_with_only_staff_changes_confirms_without_choices(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, mode="ask")
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    hyg = who_has(h, "2026-03-03", anna["id"])[0]
    react(bid)
    shift_answer(cal, HANA if hyg == "Hana" else MIA, "2026-03-03", "declined")
    react(bid)
    prop = next(a for a in client.get("/app/v1/actions", headers=h).json()["actions"] if a["status"] == "proposed")
    assert who_has(h, "2026-03-03", anna["id"]) == [hyg]
    assert client.post(f"/app/v1/actions/{prop['id']}/confirm", headers=h).status_code == 200
    idle(bid)
    assert who_has(h, "2026-03-03", anna["id"]) != [hyg]
    # only the person whose shift it is counts: someone else answering changes nothing
    n = len(log(h))
    b = book(h, rooms, "2026-03-05T13:00", ANNA, "Anna Test")
    e = next(e for c in cal.cals.values() for e in c["events"].values()
             if (e.get("start") or {}).get("dateTime", "").startswith("2026-03-05") and e.get("attendees")
             and e["attendees"][0]["email"] in (HANA, MIA))
    e["attendees"].append({"email": ANNA, "responseStatus": "declined"})
    react(bid)
    assert len(log(h)) == n and store.appointment(bid, uuid.UUID(b["id"]))["status"] == "booked"


def settled(cond, seconds=15):
    """The quiet re-publish runs in the background: wait for it to show."""
    import time
    end = time.monotonic() + seconds
    while not cond():
        assert time.monotonic() < end, "not re-published in time"
        time.sleep(0.05)


def test_a_staff_email_change_reaches_their_shifts_at_once(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, mode="off", two=False)
    book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    hana = next(s for s in client.get("/app/v1/staff", headers=h).json()["staff"] if s["name"] == "Hana")

    def guests_of_her_shifts():
        return sorted({a["email"] for c in cal.cals.values() for e in c["events"].values()
                       if e.get("summary", "").startswith(("Cleaning", "Shift")) and "Anna" not in e.get("summary", "")
                       for a in e.get("attendees") or []})
    assert HANA in guests_of_her_shifts()
    cal.sent.clear()
    r = client.patch(f"/app/v1/staff/{hana['id']}", headers=h, json={"email": None})
    assert r.status_code == 200 and r.json()["republishing"] is True and r.json()["email"] is None
    settled(lambda: HANA not in guests_of_her_shifts())           # off her shifts now, not at the next publish
    assert cal.sent and {send for what, _, send, _ in cal.sent} == {"none"}    # nobody is emailed
    r = client.patch(f"/app/v1/staff/{hana['id']}", headers=h, json={"email": MIA})
    settled(lambda: MIA in guests_of_her_shifts() and HANA not in guests_of_her_shifts())
    r = client.patch(f"/app/v1/staff/{hana['id']}", headers=h, json={"skills": ["hygienist"]})
    assert "republishing" not in r.json()                          # nothing the calendars show changed
