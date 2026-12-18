"""Cognex writes first in the thread (thread.sync): every needs-you item is posted once as a message with its
buttons, and a reply goes through the item's own action. A short reply answers only the newest Cognex message, and
only when nothing else arrived beside it since the owner last wrote; otherwise Cognex asks "Yes to which?". Fake
Google Calendar; customers use only the owner's +test addresses."""
import uuid

import pytest
from fastapi.testclient import TestClient

from app.enduser import horizon as H
from app.enduser import thread as TH
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_chat import says
from test_enduser_horizon import add_exam, bid_of, wait_apply
from test_enduser_m2 import model_says
from test_enduser_place import ANNA, clinic
from test_enduser_waitlist import BEN, CARA, DAN, appt, book, cal, clock, offers_sent, react, respond, setup, wait  # noqa: F401

client = TestClient(app)


@pytest.fixture(autouse=True)
def every_get_posts(monkeypatch):
    monkeypatch.setattr(TH, "SYNC_SECONDS", 0)


def send(h, monkeypatch, text, *model):
    model_says(monkeypatch, *model)                      # an empty queue: the model must not be asked
    r = client.post("/app/v1/thread", headers=h, json={"text": text})
    assert r.status_code == 200, r.text
    return r.json()["messages"][-1], r.json().get("request")


def thread(h):
    return client.get("/app/v1/thread", headers=h).json()["messages"]


def waiting(h):
    return [m["text"] for m in thread(h) if m["open"]]


def test_a_week_that_cant_be_scheduled_comes_with_its_tested_fixes(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch, chairs=2)
    bid = bid_of(h)
    add_exam(h, rooms[1]["id"], "09:00", "09:45")                      # two exams at 09:00, one dentist
    H.extend(bid, weeks_per_tick=2)
    week, old = thread(h)                                              # Cognex writes first: two items
    assert week["text"] == ("The week of Monday 9 Mar couldn't be scheduled: Every exam needs 1 dentist (Mon 9 Mar "
                            "09:00 has 2 exams at once, needing 2 dentists; there is only 1). Fixes:\n"
                            "1) add a dentist\n2) drop \"Every exam needs 1 dentist\""), week
    assert [b["reply"] for b in week["buttons"]] == ["1", "2", "NO"] and week["open"]
    assert old["text"].startswith("1 published week still follows your old hours. Bring it up to date?") and old["open"]
    assert len(thread(h)) == 2                                         # posted once
    # both arrived since the owner last wrote: "2" isn't applied to either silently
    m, _ = send(h, monkeypatch, "2")
    lines = m["text"].split("\n")
    assert lines[0] == '"2" to which?' and lines[1].startswith("1) 1 published week still follows") and \
        lines[2].startswith("2) The week of Monday 9 Mar couldn't") and m["open"], m
    ran = []
    monkeypatch.setattr(TH, "_schedule_weeks_now", lambda b: ran.append(b))
    m, req = send(h, monkeypatch, "2")                                 # the week: its fix 2, previewed like chat
    assert m["open"] and m["text"].startswith('Remove the rule "Every exam needs 1 dentist".'), m
    assert req["kind"] == "setup" and req["status"] == "ready"
    m, _ = send(h, monkeypatch, "yes")                                 # the newest, and nothing else came since
    assert m["text"].startswith('Done. Remove the rule "Every exam needs 1 dentist".') and \
        m["text"].endswith("The weeks still missing are scheduled now."), m
    assert ran == [bid] and [r["id"] for r in client.get("/app/v1/rules", headers=h).json()["rules"]] == ["r2"]
    wait_apply(h)                     # the confirm brought the published week up to date: that item ends by itself
    assert waiting(h) == []


def test_published_weeks_on_old_hours_are_brought_up_to_date_by_yes(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    H.extend(bid_of(h), weeks_per_tick=2)
    add_exam(h, rooms[0]["id"])                                         # the hours change
    [m] = thread(h)
    assert m["text"].startswith("2 published weeks still follow your old hours. Bring them up to date?"), m
    m, _ = send(h, monkeypatch, "no")
    assert m["text"] == "OK, they stay as they are for now." and waiting(h) == []
    assert len(thread(h)) == 3                                          # answered: not posted again while it lasts
    client.delete("/app/v1/thread", headers=h)                          # forgotten: posted again, then YES
    [m] = thread(h)
    m, _ = send(h, monkeypatch, "Yes")
    assert m["text"].startswith("Started: weeks with bookings are repaired"), m
    wait_apply(h)
    assert all(w["up_to_date"] for w in client.get("/app/v1/future", headers=h).json()["weeks"] if w["starts_after_today"])


def test_offers_are_asked_in_the_thread_and_yes_never_goes_to_an_older_one(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, mode="ask", batch=1)
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    cara = book(h, rooms, "2026-03-04T13:00", CARA, "Cara Test")
    wait(h, email=BEN, name="Ben Test")
    react(bid)
    respond(cal, ANNA, "declined", offer=False)
    respond(cal, CARA, "declined", offer=False)
    react(bid)
    first, second = thread(h)
    assert first["text"] == ("Anna Test declined Tue 3 Mar 13:00-13:45 cleaning. Free it (Anna Test isn't emailed) "
                             "and offer it to Ben Test?") and first["open"], first
    assert [(b["label"], b["reply"]) for b in second["buttons"]] == [("Yes", "YES"), ("No", "NO")]
    assert second["text"].startswith("Cara Test declined Wed 4 Mar 13:00-13:45 cleaning.")
    m, _ = send(h, monkeypatch, "yes")
    lines = m["text"].split("\n")
    assert lines[0] == "Yes to which?" and lines[1].startswith("1) Cara Test declined Wed 4 Mar") and \
        lines[2].startswith("2) Anna Test declined Tue 3 Mar") and len(lines) == 3, m
    assert appt(bid, anna["id"])["status"] == appt(bid, cara["id"])["status"] == "booked"     # nothing done yet
    m, _ = send(h, monkeypatch, "2")
    assert m["text"].startswith("Done. Freed Tue 3 Mar 13:00-13:45 cleaning (Anna Test declined; not emailed). "
                                "Offered Tue 3 Mar 13:00-13:45 cleaning to Ben Test"), m
    assert appt(bid, anna["id"])["status"] == "declined" and len(offers_sent(cal, BEN)) == 1
    assert appt(bid, cara["id"])["status"] == "booked"
    m, _ = send(h, monkeypatch, "no")                                  # Cara's is older than "Done.": asked which
    assert m["text"].startswith("No to which?\n1) Cara Test declined"), m
    m, _ = send(h, monkeypatch, "1")
    assert m["text"] == "OK, nothing changed." and appt(bid, cara["id"])["status"] == "booked"
    assert waiting(h) == [] and [a["status"] for a in client.get("/app/v1/actions", headers=h).json()["actions"]
                                 if a["kind"] == "declined"] == ["dismissed", "done"]


def test_yes_goes_to_the_request_just_made_unless_an_item_arrived_beside_it(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, mode="ask", batch=1)
    book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    book(h, rooms, "2026-03-05T13:00", DAN, "Dan Test")
    wait(h, email=BEN, name="Ben Test")
    react(bid)
    respond(cal, ANNA, "declined", offer=False)
    react(bid)
    assert waiting(h)[0].startswith("Anna Test declined")
    m, req = send(h, monkeypatch, f"book Cara Test ({CARA}) for a cleaning on Wednesday afternoon",
                  says(type="cleaning", customer="new", customer_words="Cara Test", new_customer_name="Cara Test",
                       new_customer_email=CARA, from_day="2026-03-04", to_day="2026-03-04", day_part="afternoon"))
    assert req["status"] == "ready" and m["open"], m
    m, _ = send(h, monkeypatch, "yes")                                 # the request: Anna's item is older
    assert m["text"].startswith("Done."), m
    assert len(waiting(h)) == 1                                        # Anna's item still waits
    m, req = send(h, monkeypatch, "book Cara Test for a cleaning on Friday afternoon",
                  says(type="cleaning", customer="c2", customer_words="Cara Test", from_day="2026-03-06",
                       to_day="2026-03-06", day_part="afternoon"))
    assert req["status"] == "ready", m
    respond(cal, DAN, "declined", offer=False)                         # Dan's arrives beside the request
    react(bid)
    thread(h)
    m, _ = send(h, monkeypatch, "YES")
    lines = m["text"].split("\n")
    assert lines[0] == "Yes to which?" and lines[1].startswith("1) Dan Test declined") and \
        lines[2].startswith("2) Book Cara Test for a cleaning") and lines[3].startswith("3) Anna Test declined"), m
    m, _ = send(h, monkeypatch, "2")
    assert m["text"].startswith("Done."), m
    got = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-06", "to": "2026-03-06"}).json()
    assert [a["customers"][0]["name"] for a in got["appointments"] if a["status"] == "booked"] == ["Cara Test"]


def test_an_item_handled_elsewhere_stops_waiting_in_the_thread(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, mode="ask", batch=1)
    book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    wait(h, email=BEN, name="Ben Test")
    react(bid)
    respond(cal, ANNA, "declined", offer=False)
    react(bid)
    [m] = thread(h)
    assert m["open"]
    [item] = [i for i in client.get("/app/v1/needs-you", headers=h).json()["items"] if i["kind"] == "automation_proposed"]
    assert client.post(f"/app/v1/actions/{item['action_id']}/dismiss", headers=h).status_code == 200
    [m] = thread(h)
    assert not m["open"]                                               # closed, not posted again
    m, _ = send(h, monkeypatch, "yes", says(kind="other"))            # nothing waits: read as a message
    assert not m["open"]
    assert uuid.UUID(m["id"])


def test_a_staff_rework_asks_each_appointments_new_time_by_number(fake, cal, monkeypatch):  # noqa: F811
    from test_enduser_place import HANA
    from test_enduser_rework import setup as rework, shift_answer
    h, bid, rooms = rework(fake, cal, monkeypatch, two=False)          # Hana is the only hygienist
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    react(bid)
    shift_answer(cal, HANA, "2026-03-03", "declined")
    react(bid)
    [m] = thread(h)
    assert m["text"].startswith("Hana declined their Tue 3 Mar 13:00-13:45 shift in their calendar.") and m["open"], m
    m, _ = send(h, monkeypatch, "YES")
    assert m["open"] and m["text"].startswith("Anna Test's cleaning on Tue 3 Mar 13:00 can't stay as it is"), m
    assert "\n1) " in m["text"] and m["buttons"][-1]["label"] == "Cancel it"
    m, _ = send(h, monkeypatch, "1")
    assert m["text"].startswith("Done."), m
    react(bid)
    assert appt(bid, anna["id"])["start"] > "2026-03-03T13:00"          # moved to its first new time
    assert any(x["kind"] == "staff_out" and x["status"] == "done"
               for x in client.get("/app/v1/actions", headers=h).json()["actions"]) and waiting(h) == []
