"""The waiting list acting on what happens: a customer declines (seen through the calendar watch) or the owner
cancels, the slot is freed (the decliner isn't emailed) and offered to the first fitting people on the waiting list;
first yes books it through the normal booking path, the others are told it's gone; no or no reply moves on; someone
moving up frees their old slot, offered again up to 3 offers in a chain. Modes off / ask / auto, the log, undo, and
the watches kept up. Fake Google Calendar (guests answer in it); customers use only +test addresses."""
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import db
from app.enduser import automations as AU
from app.enduser import gcal, store
from app.enduser import place as P
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, model_says, publish  # noqa: F401
from test_enduser_place import ANNA, clinic
from test_enduser_watch import WatchedCalendar

client = TestClient(app)
BEN, CARA, DAN = (f"mpakaobed90+test{n}@gmail.com" for n in (11, 12, 13))
NOW = [datetime(2026, 3, 1, 8, 0)]                       # Sunday 1 March; the test week is next week


@pytest.fixture
def cal(monkeypatch, fake):  # noqa: F811
    c = WatchedCalendar()
    monkeypatch.setattr(gcal, "_request", c)
    monkeypatch.setattr(gcal.time, "sleep", lambda s: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    return c


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    NOW[0] = datetime(2026, 3, 1, 8, 0)
    monkeypatch.setattr(P, "now_local", lambda tz: NOW[0])
    monkeypatch.setattr(AU, "_soon", lambda fn: fn())     # background work runs at once in tests


def setup(fake, cal, monkeypatch, mode="auto", batch=1, reply=120):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    bid = uuid.UUID(client.get("/app/v1/me", headers=h).json()["business"]["id"])
    r = client.put("/app/v1/automations/waitlist", headers=h, json={"mode": mode, "batch": batch,
                                                                    "reply_minutes": reply})
    assert r.status_code == 200 and r.json()["mode"] == mode, r.text
    return h, bid, rooms


def book(h, rooms, start, email, name):
    from test_enduser_appts import wait_job
    end = (datetime.fromisoformat(start) + timedelta(minutes=45)).isoformat(timespec="minutes")
    r = client.post("/app/v1/appointments", headers=h, json={"type": "cleaning", "start": start, "end": end,
                                                             "room_id": rooms[0]["id"],
                                                             "customers": [{"email": email, "name": name}]})
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    return r.json()["appointment"]


def wait(h, **entry):
    r = client.post("/app/v1/waitlist", headers=h, json={"type": "cleaning", **entry})
    assert r.status_code == 201, r.text
    return r.json()


def idle(bid):
    import time
    for _ in range(200):
        if not store.publishing(bid):
            return
        time.sleep(0.05)


def react(bid):
    out = AU.react(bid)
    idle(bid)
    return out


def respond(cal, email, response, offer):
    """The guest answers in their calendar: their offer ("Offer: ...") or their booking."""
    for cid, c in cal.cals.items():
        for eid, e in c["events"].items():
            if e.get("summary", "").startswith("Offer:") == offer and any(
                    a["email"] == email for a in e.get("attendees") or []):
                for a in e["attendees"]:
                    if a["email"] == email:
                        a["responseStatus"] = response
                cal.changed(cid, eid)
                return eid
    raise AssertionError(f"no {'offer' if offer else 'booking'} for {email}")


def offers_sent(cal, email=None):
    return [(send, b["summary"]) for what, _, send, b in cal.sent if what == "create"
            and b.get("summary", "").startswith("Offer:") and (email is None or (b.get("attendees") or [{}])[0].get("email") == email)]


def removed(cal, email):
    """How each event of this person was removed: [(summary, sendUpdates)]."""
    return [(b.get("summary"), send) for what, _, send, b in cal.sent if what == "delete"
            and any(a["email"] == email for a in b.get("attendees") or [])]


def log(h):
    return [(a["kind"], a["status"], a["words"]) for a in reversed(client.get("/app/v1/actions", headers=h).json()["actions"])]


def appt(bid, aid):
    return store.appointment(bid, uuid.UUID(aid))


def test_a_decline_frees_the_slot_quietly_and_the_first_yes_gets_it(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, batch=2)
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    wait(h, email=BEN, name="Ben Test")
    wait(h, email=CARA, name="Cara Test", days=["TU"], from_time="12:00", to_time="17:00")
    wait(h, email=DAN, name="Dan Test", days=["WE"])               # Wednesdays only: doesn't fit
    react(bid)                                                     # first look: the answers as they are, no action
    assert log(h) == []
    cal.sent.clear()
    respond(cal, ANNA, "declined", offer=False)
    react(bid)
    assert appt(bid, anna["id"])["status"] == "declined"
    assert removed(cal, ANNA) == [("Cleaning at Smile Dental", "none")]           # she declined: not emailed
    assert offers_sent(cal) == [("all", "Offer: cleaning at Smile Dental, Tue 3 Mar 13:00-13:45")] * 2
    assert [a[:2] for a in log(h)] == [("declined", "done"), ("free_slot", "done"), ("offer", "done")]
    assert log(h)[2][2] == ("Offered Tue 3 Mar 13:00-13:45 cleaning to Ben Test, Cara Test (reply by Sun 1 Mar "
                            f"10:00). Emails: Ben Test <{BEN}> (offer); Cara Test <{CARA}> (offer).")
    # Cara says yes first: booked through the normal path; Ben is told it's gone
    cal.sent.clear()
    respond(cal, CARA, "accepted", offer=True)
    react(bid)
    mine = [a for a in store.appointments(bid) if a["customers"][0]["email"] == CARA]
    assert [(a["start"], a["status"], a["source"]) for a in mine] == [("2026-03-03T13:00", "booked", "waitlist")]
    assert removed(cal, BEN) == [("Offer: cleaning at Smile Dental, Tue 3 Mar 13:00-13:45", "all")]
    assert ("Offer: cleaning at Smile Dental, Tue 3 Mar 13:00-13:45", "none") in removed(cal, CARA)
    assert [(b["summary"], send) for what, _, send, b in cal.sent if what == "create"
            and (b.get("attendees") or [{}])[0].get("email") == CARA] == [("Cleaning at Smile Dental", "all")]   # her booking's invite
    book_action = log(h)[-1]
    assert book_action[:2] == ("book", "done") and book_action[2] == (
        f"Cara Test said yes: booked Tue 3 Mar 13:00-13:45 cleaning. Emails: Cara Test <{CARA}> (invite); "
        f"Ben Test <{BEN}> (cancellation: taken).")
    w = {x["email"]: x["status"] for x in client.get("/app/v1/waitlist", headers=h).json()["waitlist"]}
    assert w == {BEN: "waiting", DAN: "waiting"}                   # Cara is booked: off the list
    # our own writes (the booking, the removed offers) never trigger anything
    before = len(log(h))
    react(bid)
    assert len(log(h)) == before
    # undo: the booking first (the slot was taken), then the freed slot
    acts = client.get("/app/v1/actions", headers=h).json()["actions"]
    free_id = next(a["id"] for a in acts if a["kind"] == "free_slot")
    book_id = next(a["id"] for a in acts if a["kind"] == "book")
    r = client.post(f"/app/v1/actions/{free_id}/undo", headers=h)
    assert r.status_code == 409 and "Cara Test took Tue 3 Mar 13:00; undo that booking first" in r.json()["message"]
    p = client.get(f"/app/v1/actions/{book_id}/undo", headers=h).json()
    assert p["can"] and p["words"] == ("Cancels Cara Test's Tue 3 Mar 13:00 booking; Cara Test goes back on the "
                                       f"waiting list; the slot isn't offered again. Emails: Cara Test <{CARA}> "
                                       "(cancellation).")
    assert client.post(f"/app/v1/actions/{book_id}/undo", headers=h).status_code == 200
    idle(bid)
    assert appt(bid, mine[0]["id"])["status"] == "cancelled"
    r = client.post(f"/app/v1/actions/{book_id}/undo", headers=h)
    assert r.status_code == 409                                    # once
    cal.sent.clear()
    r = client.post(f"/app/v1/actions/{free_id}/undo", headers=h)
    assert r.status_code == 200, r.text
    idle(bid)
    assert appt(bid, anna["id"])["status"] == "booked"
    assert [send for what, _, send, b in cal.sent if what == "create" and (b.get("attendees") or [{}])[0].get("email") == ANNA] == \
        ["none"]                                                   # her booking is back; she isn't emailed again
    assert log(h)[-1][:2] == ("undo", "done")


def test_ask_first_then_no_reply_moves_on_and_a_no_too(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, mode="ask", batch=1)
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    wait(h, email=BEN, name="Ben Test")
    wait(h, email=CARA, name="Cara Test")
    react(bid)
    respond(cal, ANNA, "declined", offer=False)
    react(bid)
    assert appt(bid, anna["id"])["status"] == "booked"             # nothing done yet: asked
    items = [i for i in client.get("/app/v1/needs-you", headers=h).json()["items"] if i["kind"] == "automation_proposed"]
    assert [i["words"] for i in items] == ["Anna Test declined Tue 3 Mar 13:00-13:45 cleaning. Free it (Anna Test "
                                           "isn't emailed) and offer it to Ben Test?"]
    r = client.post(f"/app/v1/actions/{items[0]['action_id']}/confirm", headers=h)
    assert r.status_code == 200, r.text
    idle(bid)
    assert appt(bid, anna["id"])["status"] == "declined" and len(offers_sent(cal, BEN)) == 1
    assert client.post(f"/app/v1/actions/{items[0]['action_id']}/confirm", headers=h).status_code == 404
    # Ben doesn't answer by 10:00: his offer is cancelled, Cara gets one
    NOW[0] = datetime(2026, 3, 1, 10, 1)
    react(bid)
    assert removed(cal, BEN)[-1] == ("Offer: cleaning at Smile Dental, Tue 3 Mar 13:00-13:45", "all")
    assert len(offers_sent(cal, CARA)) == 1
    assert "No reply from Ben Test by the limit" in log(h)[-2][2] and log(h)[-1][2].startswith("Offered Tue 3 Mar "
                                                                                              "13:00-13:45 cleaning to Cara Test (reply by Sun 1 Mar 12:01)")
    # Cara says no: nobody else fits; the slot stays open
    respond(cal, CARA, "declined", offer=True)
    react(bid)
    assert [w[2] for w in log(h)[-2:]] == ["Cara Test said no to Tue 3 Mar 13:00-13:45 cleaning.",
                                           "Nobody else on the waiting list fits Tue 3 Mar 13:00-13:45 cleaning; "
                                           "it stays open."]
    assert {x["email"]: x["status"] for x in client.get("/app/v1/waitlist", headers=h).json()["waitlist"]} == \
        {BEN: "waiting", CARA: "waiting"}
    # another decline, dismissed: nothing happens
    other = book(h, rooms, "2026-03-04T13:00", ANNA, "Anna Test")
    respond(cal, ANNA, "declined", offer=False)
    react(bid)
    prop = client.get("/app/v1/actions", headers=h).json()["actions"][0]
    assert prop["status"] == "proposed"
    assert client.post(f"/app/v1/actions/{prop['id']}/dismiss", headers=h).json()["action"]["status"] == "dismissed"
    assert appt(bid, other["id"])["status"] == "booked"


def test_moving_up_frees_the_old_slot_offered_again_up_to_three(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, batch=1)
    book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    ben = book(h, rooms, "2026-03-05T13:00", BEN, "Ben Test")
    cara = book(h, rooms, "2026-03-06T13:00", CARA, "Cara Test")
    dan = book(h, rooms, "2026-03-06T14:00", DAN, "Dan Test")
    wait(h, email=BEN, name="Ben Test", move_from=ben["id"])
    wait(h, email=CARA, name="Cara Test", move_from=cara["id"])
    wait(h, email=DAN, name="Dan Test", move_from=dan["id"])
    r = client.post("/app/v1/waitlist", headers=h, json={"type": "cleaning", "email": ANNA, "move_from": ben["id"]})
    assert r.status_code == 400                                    # not her booking
    react(bid)
    respond(cal, ANNA, "declined", offer=False)
    react(bid)
    assert len(offers_sent(cal, BEN)) == 1 and offers_sent(cal, CARA) == []   # Cara's Friday is later: only Ben fits
    cal.sent.clear()
    respond(cal, BEN, "accepted", offer=True)                      # 1: Ben Thu -> Tue; Thursday offered
    react(bid)
    assert appt(bid, ben["id"])["start"] == "2026-03-03T13:00"     # the same booking, moved (one update)
    assert [send for what, _, send, b in cal.sent if what == "update" and (b.get("attendees") or [{}])[0].get("email") == BEN] == ["all"]
    assert offers_sent(cal, CARA) == [("all", "Offer: cleaning at Smile Dental, Thu 5 Mar 13:00-13:45")]
    respond(cal, CARA, "accepted", offer=True)                     # 2: Cara Fri -> Thu; Friday 13:00 offered
    react(bid)
    assert appt(bid, cara["id"])["start"] == "2026-03-05T13:00"
    assert offers_sent(cal, DAN) == [("all", "Offer: cleaning at Smile Dental, Fri 6 Mar 13:00-13:45")]
    respond(cal, DAN, "accepted", offer=True)                      # 3: Dan Fri 14:00 -> 13:00; the chain stops
    react(bid)
    assert appt(bid, dan["id"])["start"] == "2026-03-06T13:00"
    assert log(h)[-1][2] == "Fri 6 Mar 14:00-14:45 cleaning is free again; not offered (a chain stops after 3 offers)."
    # undoing Ben's move-up would clash: Cara took the Thursday it freed
    first = next(a for a in client.get("/app/v1/actions", headers=h).json()["actions"]
                 if a["kind"] == "book" and BEN in a["words"])
    r = client.post(f"/app/v1/actions/{first['id']}/undo", headers=h)
    assert r.status_code == 409 and "Cara Test took Thu 5 Mar 13:00" in r.json()["message"]


def test_an_owner_cancel_is_offered_and_off_does_nothing(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, mode="off")
    a = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    wait(h, email=BEN, name="Ben Test")
    assert client.delete(f"/app/v1/appointments/{a['id']}", headers=h).status_code == 200
    idle(bid)
    assert offers_sent(cal) == [] and log(h) == []
    client.put("/app/v1/automations/waitlist", headers=h, json={"mode": "auto"})
    b = book(h, rooms, "2026-03-04T13:00", ANNA, "Anna Test")
    assert client.delete(f"/app/v1/appointments/{b['id']}", headers=h).status_code == 200
    idle(bid)
    assert offers_sent(cal, BEN) == [("all", "Offer: cleaning at Smile Dental, Wed 4 Mar 13:00-13:45")]
    assert [x[:2] for x in log(h)] == [("cancelled", "done"), ("offer", "done")]
    assert removed(cal, ANNA)[-1][1] == "all"                      # the owner cancelled: she is told, as always


def test_ask_first_with_nobody_fitting_asks_nothing(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, mode="ask")
    a = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    wait(h, email=BEN, name="Ben Test", days=["FR"])               # only Fridays: doesn't fit
    assert client.delete(f"/app/v1/appointments/{a['id']}", headers=h).status_code == 200
    idle(bid)
    assert log(h) == [("cancelled", "done", "You cancelled Tue 3 Mar 13:00-13:45 cleaning. Nobody on the waiting "
                                            "list fits it.")]
    items = client.get("/app/v1/needs-you", headers=h).json()["items"]
    assert [i for i in items if i["kind"] == "automation_proposed"] == [] and offers_sent(cal) == []
    # a customer's decline still asks (freeing it is the owner's call), in a sentence that reads
    b = book(h, rooms, "2026-03-04T13:00", CARA, "Cara Test")
    react(bid)
    respond(cal, CARA, "declined", offer=False)
    react(bid)
    assert log(h)[-1] == ("declined", "proposed", "Cara Test declined Wed 4 Mar 13:00-13:45 cleaning. Free it (Cara "
                                                  "Test isn't emailed)? Nobody on the waiting list fits it now.")
    assert appt(bid, b["id"])["status"] == "booked"


def test_short_notice_replies_in_30_minutes_and_too_soon_isnt_offered(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch)
    a = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    b = book(h, rooms, "2026-03-03T14:00", ANNA, "Anna Test")
    wait(h, email=BEN, name="Ben Test")
    react(bid)
    NOW[0] = datetime(2026, 3, 3, 11, 0)                           # two hours before
    client.delete(f"/app/v1/appointments/{a['id']}", headers=h)
    idle(bid)
    assert "(reply by Tue 3 Mar 11:30)" in log(h)[-1][2]
    NOW[0] = datetime(2026, 3, 3, 13, 50)                          # ten minutes before 14:00: not offered
    before = log(h)
    client.delete(f"/app/v1/appointments/{b['id']}", headers=h)
    idle(bid)
    assert log(h) == before and len(offers_sent(cal, BEN)) == 1


def test_watches_follow_new_calendars_and_are_renewed(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch)
    react(bid)
    first = len(cal.watches)
    assert first == len(cal.cals)                                  # staff and rooms (no Appointments calendar yet)
    book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")          # the Appointments calendar appears
    react(bid)
    assert len(cal.watches) == first + 1 == len(cal.cals)
    react(bid)
    assert len(cal.watches) == first + 1                           # nothing to do
    with db.pool().connection() as conn:                           # one is about to expire: replaced
        conn.execute("UPDATE app_watch_channels SET expires_at = now() + interval '2 hours' WHERE id = "
                     "(SELECT id FROM app_watch_channels WHERE business_id = %s AND stopped_at IS NULL LIMIT 1)",
                     (bid,))
    react(bid)
    assert len(cal.watches) == first + 2 and len(cal.stopped) == 1
    # a notification that something changed reads it at once
    kicked = []
    monkeypatch.setattr(AU, "kick", lambda b: kicked.append(b))
    w = cal.watches[-1]
    assert client.post("/app/v1/google/push", headers={"X-Goog-Channel-ID": w["id"], "X-Goog-Channel-Token": w["token"],
                                                      "X-Goog-Resource-State": "exists"}).status_code == 204
    assert kicked == [bid]


def test_the_rule_and_the_list_are_checked(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch, mode="off")
    got = client.get("/app/v1/automations", headers=h).json()["automations"][0]
    assert got["words"] == "Waiting list: off. A declined or cancelled booking is left as it is."
    r = client.put("/app/v1/automations/waitlist", headers=h, json={"mode": "ask", "batch": 2, "reply_minutes": 60})
    assert r.json()["words"] == ("Waiting list: when a customer declines or you cancel a booking, I ask you first, "
                                 "then offer the slot to the first 2 people on the waiting list who fit it (1 hour to "
                                 "reply, 30 minutes when it's less than 3 hours away). First yes gets it.")
    for bad in ({"batch": 4}, {"reply_minutes": 5}, {"mode": "sometimes"}):
        assert client.put("/app/v1/automations/waitlist", headers=h, json=bad).status_code == 400
    for bad in ({"email": "nope"}, {"email": BEN, "from_time": "9am"}, {"email": BEN, "from_time": "15:00",
                                                                       "to_time": "14:00"},
                {"email": BEN, "first_day": "soon"}):
        assert client.post("/app/v1/waitlist", headers=h, json={"type": "cleaning", **bad}).status_code == 400, bad
    r = client.post("/app/v1/waitlist", headers=h, json={"type": "massage", "email": BEN})   # not a type it offers
    assert r.status_code == 400 and r.json() == {"error": "invalid_input",
                                                 "message": "'massage' isn't one of your types: cleaning, exam"}
    assert client.get("/app/v1/waitlist", headers=h).json()["waitlist"] == []
    e = wait(h, email=BEN, name="Ben Test")
    assert client.delete(f"/app/v1/waitlist/{e['id']}", headers=h).status_code == 200
    assert client.get("/app/v1/waitlist", headers=h).json()["waitlist"] == []


class Crash(BaseException):
    """The server stopping mid-way (a deploy, a crash): not an ordinary error, nothing catches it."""


def tokens(bid):
    with db.pool().connection() as conn:
        return dict(conn.execute("SELECT calendar_id, sync_token FROM app_calendar_sync WHERE business_id = %s",
                                 (bid,)).fetchall())


def test_a_restart_between_reading_and_handling_loses_nothing_and_does_nothing_twice(fake, cal, monkeypatch):  # noqa: F811
    from app.enduser import watch
    h, bid, rooms = setup(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    cara = book(h, rooms, "2026-03-04T13:00", CARA, "Cara Test")
    wait(h, email=BEN, name="Ben Test")
    react(bid)
    before = tokens(bid)
    # 1. it stops after reading Anna's decline, before acting: nothing is lost
    respond(cal, ANNA, "declined", offer=False)
    real = AU._on_appt_decline

    def stop(*a, **kw):
        raise Crash()
    monkeypatch.setattr(AU, "_on_appt_decline", stop)
    with pytest.raises(Crash):
        AU.react(bid)
    assert appt(bid, anna["id"])["status"] == "booked" and log(h) == []
    assert tokens(bid) == before                                   # the change wasn't marked as read
    monkeypatch.setattr(AU, "_on_appt_decline", real)              # the server is back
    react(bid)
    assert appt(bid, anna["id"])["status"] == "declined"
    assert [x[:2] for x in log(h)] == [("declined", "done"), ("free_slot", "done"), ("offer", "done")]
    assert len(offers_sent(cal, BEN)) == 1
    # 2. it stops after acting on Cara's decline, before recording it: read again, nothing done twice
    respond(cal, CARA, "declined", offer=False)
    real_save = watch.save_answers
    calls = []

    def stop_once(b, e):
        if any(g.get("email") == CARA for g in e.get("attendees") or []) and not calls:
            calls.append(e["id"])
            raise Crash()
        return real_save(b, e)
    monkeypatch.setattr(watch, "save_answers", stop_once)
    with pytest.raises(Crash):
        AU.react(bid)
    idle(bid)
    assert appt(bid, cara["id"])["status"] == "declined"
    n = len(log(h))
    react(bid)                                                     # the same change, read again
    assert len(log(h)) == n                                        # no second "declined", no second offer
    assert [x[0] for x in log(h)].count("declined") == 2           # Anna's and Cara's, once each
    # 3. an ordinary error in one event keeps its calendar's changes for next time
    monkeypatch.setattr(watch, "save_answers", real_save)
    react(bid)
    assert tokens(bid) != before


def test_the_log_offers_undo_only_when_it_would_do_something(fake, cal, monkeypatch):  # noqa: F811
    h, bid, rooms = setup(fake, cal, monkeypatch)
    book(h, rooms, "2026-03-03T13:00", ANNA, "Anna Test")
    wait(h, email=BEN, name="Ben Test")
    react(bid)
    respond(cal, ANNA, "declined", offer=False)
    react(bid)
    offer = next(a for a in client.get("/app/v1/actions", headers=h).json()["actions"] if a["kind"] == "offer")
    assert offer["undo"] is True                                   # open: undo withdraws it
    respond(cal, BEN, "declined", offer=True)                      # Ben says no; nobody else: the offer ends
    react(bid)
    acts = {a["id"]: a for a in client.get("/app/v1/actions", headers=h).json()["actions"]}
    assert acts[offer["id"]]["undo"] is False
    r = client.post(f"/app/v1/actions/{offer['id']}/undo", headers=h)
    assert r.status_code == 409 and r.json()["message"] == "Can't undo: that offer has already ended."
    free = next(a for a in acts.values() if a["kind"] == "free_slot")
    assert free["undo"] is True                                    # the booking can still come back
