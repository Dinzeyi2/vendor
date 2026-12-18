"""The owner's own edits in Google Calendar: a move of a customer's event that fits the rules is adopted (no second
email); one that breaks a rule is held in needs-you (keep it there, unstaffed until something changes, then "Staff
it"; or put it back); deleting a customer's event cancels the booking (no second email; the waiting list may offer
it); deleting a staff shift means that person is out (staff rework); moving a shift is held (put back). Our own
writes never count. Fake Google Calendar; customers and staff use only +test addresses."""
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
from test_enduser_place import ANNA, BEN, HANA, MIA, SAME, clinic
from test_enduser_watch import WatchedCalendar
from test_enduser_waitlist import book, idle, log, react, wait

client = TestClient(app)
CARA = "mpakaobed90+test12@gmail.com"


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


def setup(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch, hygienists=(("Hana", HANA), ("Mia", MIA)), chairs=2,
                             extra_rules=(SAME,))
    bid = uuid.UUID(client.get("/app/v1/me", headers=h).json()["business"]["id"])
    client.put("/app/v1/automations/rework", headers=h, json={"mode": "auto"})   # watching on
    return h, bid, rooms


def event_of(cal, email, day=None):
    for cid, c in cal.cals.items():
        for eid, e in c["events"].items():
            if any(a["email"] == email for a in e.get("attendees") or []) and (
                    day is None or e["start"]["dateTime"].startswith(day)):
                return cid, eid, e
    raise AssertionError(f"no event for {email}")


def owner_moves(cal, email, start, end, day=None):
    """The owner drags the event in Google Calendar (Google records the change after our last write)."""
    cid, eid, e = event_of(cal, email, day)
    e["start"] = {**e["start"], "dateTime": start + ":00"}
    e["end"] = {**e["end"], "dateTime": end + ":00"}
    cal.stamp(cid, eid, later=60)
    cal.changed(cid, eid)


def owner_deletes(cal, email, day=None):
    cid, eid, _ = event_of(cal, email, day)
    del cal.cals[cid]["events"][eid]
    cal.changed(cid, eid)


def sent_to(cal, email):
    return [(what, send) for what, _, send, b in cal.sent if any(a["email"] == email for a in b.get("attendees") or [])]


def needs(h, kind):
    return [i for i in client.get("/app/v1/needs-you", headers=h).json()["items"] if i["kind"] == kind]


def test_a_move_that_fits_is_adopted_without_a_second_email(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    react(bid)
    cal.sent.clear()
    owner_moves(cal, ANNA, "2026-03-03T15:00", "2026-03-03T15:45")
    react(bid)
    idle(bid)
    a = store.appointment(bid, uuid.UUID(anna["id"]))
    assert (a["start"], a["end"], a["optional"]) == ("2026-03-03T15:00", "2026-03-03T15:45", False)
    assert sent_to(cal, ANNA) == []                                # nothing written to her yet
    assert log(h)[-2][:2] == ("hand_move", "done")
    assert log(h)[-2][2].startswith("You moved Anna Test's cleaning from Tue 3 Mar 13:00-13:45 to Tue 3 Mar "
                                    "15:00-15:45 in Google Calendar: done (it fits the rules).")
    assert "(Chair 1): now" in log(h)[-2][2] and "chair-1" not in log(h)[-2][2]   # the room's name, not its ref
    tell = needs(h, "automation_proposed")[0]                      # Cognex can't see whether Google told her: asks
    assert tell["buttons"] == {"confirm": "Send", "dismiss": "They know"}
    assert tell["words"].startswith("Tell Anna Test about the change? You moved their cleaning to Tue 3 Mar "
                                    "15:00-15:45 in Google Calendar")
    assert client.post(f"/app/v1/actions/{tell['action_id']}/confirm", headers=h).status_code == 200
    assert sent_to(cal, ANNA) == [("update", "all")]               # the updated invitation, once
    assert log(h)[-1] == ("told", "done", f"Told Anna Test. Emails: Anna Test <{ANNA}> (update: new time).")
    assert needs(h, "automation_proposed") == []
    # our own changes never count as the owner's: moving it in the app, then reading the calendars
    n = len(log(h))
    r = client.patch(f"/app/v1/appointments/{anna['id']}", headers=h, json={"start": "2026-03-03T14:00",
                                                                           "end": "2026-03-03T14:45"})
    assert r.status_code == 200, r.text
    idle(bid)
    react(bid)
    assert len(log(h)) == n


def test_a_move_that_breaks_a_rule_is_held_then_kept_or_put_back(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    ben = book(h, rooms, "2026-03-03T15:00", BEN, "Ben Test")       # Chair 1 is taken at 15:00
    react(bid)
    owner_moves(cal, ANNA, "2026-03-03T15:00", "2026-03-03T15:45")
    react(bid)
    assert store.appointment(bid, uuid.UUID(anna["id"]))["start"] == "2026-03-03T13:00"     # held, not changed
    item = needs(h, "automation_proposed")[0]
    assert item["choices"] == ["keep", "put_back"]
    assert item["words"].startswith("You moved Anna Test's cleaning from Tue 3 Mar 13:00-13:45 to Tue 3 Mar "
                                    "15:00-15:45 in Google Calendar, but this doesn't fit the rules")
    assert item["words"].endswith("Keep it there (it stays unstaffed until you change something), or put it back?")
    assert "Chair 1 would have two bookings at once: " in item["words"]          # names, never ids
    assert "Ben Test's cleaning (Tue 3 Mar 15:00)" in item["words"] and "Anna Test's cleaning" in item["words"]
    assert " a-" not in item["words"] and "chair-1" not in item["words"]
    r = client.post(f"/app/v1/actions/{item['action_id']}/confirm", headers=h, json={})
    assert r.status_code == 400 and r.json()["error"] == "choose"
    cal.sent.clear()
    r = client.post(f"/app/v1/actions/{item['action_id']}/confirm", headers=h, json={"choice": "keep"})
    assert r.status_code == 200, r.text
    idle(bid)
    a = store.appointment(bid, uuid.UUID(anna["id"]))
    assert (a["start"], a["optional"]) == ("2026-03-03T15:00", True)
    assert sent_to(cal, ANNA) == []                                # her event already shows it: not written again
    tell = needs(h, "automation_proposed")[0]
    assert tell["words"].startswith("Tell Anna Test about the change?")
    assert client.post(f"/app/v1/actions/{tell['action_id']}/dismiss", headers=h).status_code == 200   # they know
    assert sent_to(cal, ANNA) == []
    kept = needs(h, "kept_unstaffed")
    assert [k["appointment_id"] for k in kept] == [anna["id"]]
    assert kept[0]["words"] == ("Anna Test's Tue 3 Mar 15:00 cleaning is where you put it, but nobody is staffed on "
                                "it: it can be once a rule, your hours or your staff change (tell me what to change).")
    r = client.post(f"/app/v1/appointments/{anna['id']}/staff", headers=h)
    assert r.status_code == 409 and r.json()["error"] == "does_not_fit"            # Chair 1 is still Ben's
    assert "Chair 1 would have two bookings at once" in r.json()["message"] and " a-" not in r.json()["message"]
    assert client.delete(f"/app/v1/appointments/{ben['id']}", headers=h).status_code == 200
    idle(bid)
    r = client.post(f"/app/v1/appointments/{anna['id']}/staff", headers=h)
    assert r.status_code == 200, r.text
    idle(bid)
    assert store.appointment(bid, uuid.UUID(anna["id"]))["optional"] is False and needs(h, "kept_unstaffed") == []
    # put back: another held move, the event written back to Cognex's time and the customer told
    cara = book(h, rooms, "2026-03-04T13:00", CARA, "Cara Test")
    book(h, rooms, "2026-03-04T15:00", BEN, "Ben Test")
    react(bid)
    owner_moves(cal, CARA, "2026-03-04T15:00", "2026-03-04T15:45")
    react(bid)
    item = needs(h, "automation_proposed")[0]
    cal.sent.clear()
    r = client.post(f"/app/v1/actions/{item['action_id']}/confirm", headers=h, json={"choice": "put_back"})
    assert r.status_code == 200, r.text
    idle(bid)
    _, _, e = event_of(cal, CARA)
    assert e["start"]["dateTime"] == "2026-03-04T13:00:00" and ("update", "all") in sent_to(cal, CARA)
    assert store.appointment(bid, uuid.UUID(cara["id"]))["start"] == "2026-03-04T13:00"
    put = client.get("/app/v1/actions", headers=h).json()["actions"][0]
    assert put["kind"] == "put_back" and put["emails"] == [{"email": CARA, "name": "Cara Test",
                                                            "what": "update: new time"}]
    assert put["words"] == f"Put Cara Test's cleaning back to Wed 4 Mar 13:00-13:45. Emails: Cara Test <{CARA}> (update: new time)."
    n = len(log(h))
    react(bid)                                                     # the put-back is our own write: nothing more
    assert len(log(h)) == n


def test_deleting_a_customers_event_cancels_quietly_and_the_waiting_list_gets_it(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch)
    client.put("/app/v1/automations/waitlist", headers=h, json={"mode": "auto"})
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    wait(h, email=BEN, name="Ben Test")
    react(bid)
    cal.sent.clear()
    owner_deletes(cal, ANNA)
    react(bid)
    idle(bid)
    assert store.appointment(bid, uuid.UUID(anna["id"]))["status"] == "removed"
    assert [x for x in sent_to(cal, ANNA) if x[1] == "all"] == []    # no second email from us
    assert [x[0] for x in log(h)] == ["hand_cancel", "tell", "cancelled", "offer"]
    assert log(h)[0][2] == "You deleted Anna Test's Tue 3 Mar 13:00-13:45 cleaning in Google Calendar: cancelled."
    assert "Offered Tue 3 Mar 13:00-13:45 cleaning to Ben Test" in log(h)[3][2]
    tell = needs(h, "automation_proposed")[0]
    assert tell["words"].startswith("Tell Anna Test their cleaning on Tue 3 Mar 13:00-13:45 is cancelled?")
    cal.sent.clear()
    assert client.post(f"/app/v1/actions/{tell['action_id']}/confirm", headers=h).status_code == 200
    assert [x for x in sent_to(cal, ANNA) if x[1] == "all"] == [("delete", "all")]    # the cancellation, once
    assert client.post(f"/app/v1/actions/{tell['action_id']}/confirm", headers=h).status_code == 404


def test_deleting_a_shift_means_out_and_moving_one_is_held(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    hyg = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-03", "to": "2026-03-03"}
                     ).json()["appointments"][0]["staff"][0]
    email = HANA if hyg == "Hana" else MIA
    react(bid)
    owner_deletes(cal, email, "2026-03-03")
    react(bid)
    idle(bid)
    got = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-03", "to": "2026-03-03"}).json()
    assert got["appointments"][0]["staff"] != [hyg]                # handed over (staff rework, automatic)
    assert log(h)[0][2] == f"You deleted {hyg}'s Tue 3 Mar 13:00-13:45 shift in Google Calendar."
    assert log(h)[1][0] == "rework"
    # moving a shift: held; put back quietly
    book(h, rooms, "2026-03-05T13:00", BEN, "Ben Test")
    who = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-05", "to": "2026-03-05"}
                     ).json()["appointments"][0]["staff"][0]
    em = HANA if who == "Hana" else MIA
    react(bid)
    owner_moves(cal, em, "2026-03-05T16:00", "2026-03-05T16:45", day="2026-03-05")
    react(bid)
    item = needs(h, "automation_proposed")[0]
    assert item["words"].startswith(f"You moved {who}'s Thu 5 Mar 13:00-13:45 shift to Thu 5 Mar 16:00-16:45 in "
                                    "Google Calendar. Shifts follow the schedule")
    cal.sent.clear()
    assert client.post(f"/app/v1/actions/{item['action_id']}/confirm", headers=h).status_code == 200
    idle(bid)
    _, _, e = event_of(cal, em, "2026-03-05")
    assert e["start"]["dateTime"] == "2026-03-05T13:00:00" and ("update", "none") in sent_to(cal, em)
    assert anna["id"]
