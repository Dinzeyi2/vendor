"""Everything else in chat, nothing on another screen: resources (add, rename, kind, place), a customer's new email
or name (who is emailed, previewed), and removals with what they change previewed (someone leaving: their work
goes to others; a resource: out of the hours and rules, refused while booked; a service: its hours and rules gone,
bookings kept). The model is faked; the rest is the real code. Fake Google Calendar; staff and customers use only
the owner's +test addresses."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import place as P
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, cal, model_says  # noqa: F401
from test_enduser_appts import wait_job
from test_enduser_chat import book, chat, says, staff_of, two_hygienists
from test_enduser_place import ANNA, BEN, clinic

client = TestClient(app)
NEW = "mpakaobed90+test20@gmail.com"


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; the test week is next week


def setup_says(**kw):
    return says(kind="setup", **kw)


def yes(h, out, status=201):
    r = client.post("/app/v1/chat/confirm", headers=h, json={"proposal_id": out["proposal_id"]})
    assert r.status_code == status, r.text
    for j in r.json().get("job_ids") or []:
        wait_job(h, j)
    return r.json()


def rooms_of(h):
    return {r["name"]: r for r in client.get("/app/v1/rooms", headers=h).json()["rooms"]}


def idle(h):
    import time
    from app.enduser import store
    import uuid
    bid = uuid.UUID(client.get("/app/v1/me", headers=h).json()["business"]["id"])
    for _ in range(200):
        if not store.publishing(bid):
            return
        time.sleep(0.05)


def test_a_resource_is_added_and_renamed_in_chat(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    out = chat(h, monkeypatch, "add chair 2 at Downtown",
               setup_says(setup_op="add_resource", new_resource_name="chair 2", new_resource_location="Downtown"))
    assert out["status"] == "ready" and out["words"] == (
        'Add Chair 2 (chair, Downtown). No service uses Chair 2 yet (say e.g. "cleanings also in Chair 2"). '
        'Nobody is emailed.'), out
    yes(h, out)
    assert rooms_of(h)["Chair 2"]["type"] == "chair" and rooms_of(h)["Chair 2"]["location"] == "Downtown"
    out = chat(h, monkeypatch, "add Chair 2", setup_says(setup_op="add_resource", new_resource_name="Chair 2"))
    assert out["status"] == "cant" and out["message"].startswith("You already have Chair 2."), out
    out = chat(h, monkeypatch, "rename Chair 1 to Front Chair",
               setup_says(setup_op="edit_resource", resource_words="Chair 1", new_resource_name="Front Chair"))
    assert out["words"] == "Rename Chair 1 to Front Chair: its calendar follows. Nobody is emailed.", out
    yes(h, out)
    idle(h)
    assert "Front Chair" in rooms_of(h) and "Chair 1" not in rooms_of(h)
    names = [c["summary"] for c in cal.cals.values()]
    assert any(n.startswith("Front Chair") for n in names) and not any(n.startswith("Chair 1") for n in names), names
    out = chat(h, monkeypatch, "rename the chair to Back Chair",
               setup_says(setup_op="edit_resource", resource_words="the chair", new_resource_name="Back Chair"))
    assert out["status"] == "needs_answers" and out["questions"][0]["question"] == "Which chair?" and \
        sorted(out["questions"][0]["options"]) == ["Chair 2", "Front Chair"], out


def test_a_customers_new_email_moves_their_invitations_and_says_so(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    a = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    cal.sent.clear()
    out = chat(h, monkeypatch, f"Anna Test's new email is {NEW}",
               setup_says(setup_op="edit_customer", customer="c1", customer_words="Anna Test", new_customer_email=NEW))
    assert out["status"] == "ready", out
    assert out["words"].startswith(f"Change Anna Test's email from {ANNA} to {NEW}. Their upcoming booking (Anna "
                                   f"Test's Tue 3 Mar 13:00 cleaning) goes to {NEW} as an invitation; {ANNA} gets a "
                                   f"cancellation."), out
    assert [(e["email"], e["what"]) for e in out["emails"]] == [(NEW, "invite"), (ANNA, "cancellation")]
    yes(h, out)
    idle(h)
    got = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-03", "to": "2026-03-03"}).json()
    assert [c["email"] for x in got["appointments"] if x["id"] == a["id"] for c in x["customers"]] == [NEW]
    updates = [(send, [g["email"] for g in b.get("attendees") or []]) for what, _, send, b in cal.sent
               if what == "update" and b.get("summary", "").startswith("Cleaning at")]
    assert updates == [("all", [NEW])], cal.sent
    out = chat(h, monkeypatch, "Anna Test is now Anna Smith",
               setup_says(setup_op="edit_customer", customer="c1", customer_words="Anna Test",
                          new_customer_name="Anna Smith"))
    assert out["words"] == "Rename the customer Anna Test to Anna Smith (in all their bookings). Nobody is emailed.", out
    yes(h, out)
    got = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-03", "to": "2026-03-03"}).json()
    assert got["appointments"][0]["customers"] == [{"email": NEW, "name": "Anna Smith"}]


def test_someone_leaving_hands_their_work_to_others_or_says_why_not(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    who = staff_of(h, "2026-03-03", anna["id"])["staff"][0]
    other = "Mia" if who == "Hana" else "Hana"
    out = chat(h, monkeypatch, f"{who} has left the practice",
               setup_says(setup_op="remove_staff", staff_words=who))
    assert out["status"] == "ready", out
    assert out["words"].startswith(f"{who} leaves your staff: no more shifts for them (their past work stays on "
                                   f"record). Their work from now on: "), out
    assert other in out["words"]
    yes(h, out)
    assert staff_of(h, "2026-03-03", anna["id"])["staff"] == [other]
    assert [s["active"] for s in client.get("/app/v1/staff", headers=h).json()["staff"] if s["name"] == who] == [False]
    # the last hygienist can't leave while a cleaning needs one: why, in facts, with the tested fixes
    out = chat(h, monkeypatch, f"{other} has left", setup_says(setup_op="remove_staff", staff_words=other))
    two = " and ".join(sorted([who, other]))
    assert out["status"] == "cant" and out["words"] == (
        f"Every cleaning needs 1 hygienist can't hold without {other} the week of Mon 2 Mar: no hygienist is free "
        f"then ({two} are out). Fixes: add a hygienist, or drop it."), out
    # and the one who left stays out of that week: a new booking can't go to them
    out = chat(h, monkeypatch, f"book Ben Test ({BEN}) for a cleaning on Wednesday afternoon",
               says(type="cleaning", customer="new", customer_words="Ben Test", new_customer_name="Ben Test",
                    new_customer_email=BEN, from_day="2026-03-04", to_day="2026-03-04", day_part="afternoon"))
    assert out["status"] == "ready" and f"with {other}" in out["words"] and f"with {who}" not in out["words"], out


def test_a_resource_with_bookings_isnt_removed_and_one_without_leaves_the_hours(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch, chairs=2)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test", room=0)
    out = chat(h, monkeypatch, "we sold Chair 1", setup_says(setup_op="remove_resource", resource_words="Chair 1"))
    assert out["status"] == "cant" and out["words"] == (
        "Chair 1 can't be removed yet: it has upcoming bookings (Anna Test's Tue 3 Mar 13:00 cleaning). Move them "
        "first (e.g. \"move Anna Test's cleaning to another day\"), then ask again."), out
    out = chat(h, monkeypatch, "we sold Chair 2", setup_says(setup_op="remove_resource", resource_words="Chair 2"))
    assert out["status"] == "ready" and out["words"] == "Remove Chair 2. It is no longer used for cleaning. Nobody is emailed.", out
    yes(h, out)
    assert "Chair 2" not in rooms_of(h)
    hours = client.get("/app/v1/hours", headers=h).json()["slots"]
    assert [x["room_ids"] for x in hours if x.get("kind") == "bookable"] == [[rooms[0]["id"]]]


def test_a_service_no_longer_offered_keeps_its_bookings_and_drops_its_rules(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    out = chat(h, monkeypatch, "we no longer offer cleanings", setup_says(setup_op="remove_service", type="cleaning"))
    assert out["status"] == "ready", out
    assert out["words"].startswith("Stop offering cleaning: it can't be booked any more. Remove the rule \"Every "
                                   "cleaning needs 1 hygienist\". Already booked (they stay as booked): Anna Test's "
                                   "Tue 3 Mar 13:00 cleaning."), out
    yes(h, out)
    assert {x["type"] for x in client.get("/app/v1/hours", headers=h).json()["slots"]} == {"exam"}
    assert [r["words"] for r in client.get("/app/v1/rules", headers=h).json()["rules"]] == ["Every exam needs 1 dentist"]
    got = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-03", "to": "2026-03-03"}).json()
    assert [x["status"] for x in got["appointments"]] == ["booked"]
