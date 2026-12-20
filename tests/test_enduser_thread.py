"""The chat as one conversation (thread.py): every message is read with the conversation so far ("move her to
Thursday", "actually make it 4pm"), YES / NO / 1-3 are read without the model, and everything goes through the
chat's own checks, previews and confirms. The model is faked; the rest is the real code. Fake Google Calendar;
customers use only the owner's +test addresses."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import place as P
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, cal, model_says  # noqa: F401
from test_enduser_appts import wait_job
from test_enduser_chat import book, says, staff_of, two_hygienists
from test_enduser_place import ANNA, BEN, clinic

client = TestClient(app)


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; the test week is next week


def send(h, monkeypatch, text, *model):
    model_says(monkeypatch, *model)                      # an empty queue: the model must not be asked
    r = client.post("/app/v1/thread", headers=h, json={"text": text})
    assert r.status_code == 200, r.text
    out = r.json()
    for j in [((out.get("request") or {}).get("job_id"))]:
        if j:
            wait_job(h, j)
    return out["messages"][-1], out.get("request")


def appts(h, day):
    got = client.get("/app/v1/appointments", headers=h, params={"from": day, "to": day}).json()["appointments"]
    return {(a["customers"][0]["name"], a["start"]) for a in got if a["status"] == "booked"}


def test_a_correction_before_yes_and_her_afterwards(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    book(h, rooms, "2026-03-02T13:00", "2026-03-02T13:45", ANNA, "Anna Test")     # Anna is a customer (c1)
    first = says(type="cleaning", customer="c1", customer_words="Anna Test", from_day="2026-03-03",
                 to_day="2026-03-03", day_part="afternoon")
    m, req = send(h, monkeypatch, "book Anna Test for a cleaning on Tuesday afternoon", first)
    assert m["open"] and req["status"] == "ready" and "Tue 3 Mar 13:00" in m["text"], m
    # "actually make it 4pm": the same request, worked out again (the model reads the conversation)
    later = {**first, "earliest_time": "16:00", "continues": True}
    m2, req2 = send(h, monkeypatch, "actually make it 4pm", later)   # a change to a ready proposal: one reading
    assert req2["proposal_id"] == req["proposal_id"] and "Tue 3 Mar 16:00" in m2["text"], m2
    m3, done = send(h, monkeypatch, "YES")                                         # no model call
    assert m3["text"].startswith("Done.") and not m3["open"], m3
    assert ("Anna Test", "2026-03-03T16:00") in appts(h, "2026-03-03")
    # "move her to Thursday": her = Anna, the customer just talked about; "it" = the appointment just booked
    ctx_appt = "a2"                                                                # Mon 13:00 is a1, Tue 16:00 a2
    m4, req4 = send(h, monkeypatch, "move her to Thursday",
                    says(kind="move", customer="c1", customer_words="her", appointment=ctx_appt,
                         from_day="2026-03-05", to_day="2026-03-05"))
    assert req4["status"] == "ready" and req4["kind"] == "move" and "Thu 5 Mar" in m4["text"], m4
    m5, _ = send(h, monkeypatch, "2")                                              # the second time offered
    assert m5["text"].startswith("Done."), m5


def test_a_pronoun_with_nobody_talked_about_is_asked(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    book(h, rooms, "2026-03-02T13:00", "2026-03-02T13:45", ANNA, "Anna Test")
    m, req = send(h, monkeypatch, "move her to Thursday",
                  says(kind="move", customer="c1", customer_words="her", from_day="2026-03-05", to_day="2026-03-05"))
    assert req["status"] == "needs_answers" and m["text"] == "Who do you mean?", m


def test_a_question_is_answered_in_the_thread_and_no_drops_it(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    ask = says(type="cleaning", customer="new", customer_words="Ben Test", new_customer_name="Ben Test",
               from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon")
    m, req = send(h, monkeypatch, "book Ben Test for a cleaning on Tuesday afternoon", ask)
    assert m["text"].startswith("I don't know Ben Test. Is Ben Test new staff, a customer, a room/car/machine, or someone you have under another name?" ), m
    assert m["buttons"] == []                                                   # a plain question, no list
    m, req = send(h, monkeypatch, "a customer", {**ask, "continues": True}, ask)   # a customer: their email
    assert m["text"] == "What is Ben Test's email address? (The invite goes there.)" and m["open"], m
    m2, req2 = send(h, monkeypatch, BEN, {**ask, "continues": True},   # an answer: read with the thread, then
                    {**ask, "new_customer_email": BEN})                    # as a whole
    assert req2["proposal_id"] == req["proposal_id"] and req2["status"] == "ready", m2
    m3, _ = send(h, monkeypatch, "no")
    assert m3["text"] == "OK, nothing changed." and appts(h, "2026-03-03") == set()
    m4, _ = send(h, monkeypatch, "yes", says(kind="other"))   # nothing open any more: read as a new message
    assert not m4["open"], m4


def test_actually_after_it_is_booked_moves_that_appointment(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    first = says(type="cleaning", customer="new", customer_words="Anna Test", new_customer_name="Anna Test",
                 new_customer_email=ANNA, from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon")
    send(h, monkeypatch, f"book Anna Test ({ANNA}) for a cleaning on Tuesday afternoon", first)
    m, _ = send(h, monkeypatch, "yes")
    assert m["text"].startswith("Done."), m
    m2, req2 = send(h, monkeypatch, "actually make it 4pm",
                    says(kind="move", appointment="a1", earliest_time="16:00"))
    assert req2["kind"] == "move" and req2["status"] == "ready" and "Tue 3 Mar 16:00" in m2["text"], m2
    send(h, monkeypatch, "yes")
    assert appts(h, "2026-03-03") == {("Anna Test", "2026-03-03T16:00")}


def test_yes_does_what_the_absence_said_without_asking_again(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test", room=0)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", BEN, "Ben Test", room=1)
    absent = staff_of(h, "2026-03-03", anna["id"])["staff"][0]
    m, req = send(h, monkeypatch, f"{absent} is sick on Tuesday",
                  says(kind="absence", staff=absent.lower(), staff_words=absent, from_day="2026-03-03",
                       to_day="2026-03-03"))
    assert req["status"] == "ready", m
    assert "new time: Cleaning with" in m["text"] and "\n" not in m["text"], m     # the new time it will take
    m3, done = send(h, monkeypatch, "yes")                                         # done: nothing asked again
    assert m3["text"].startswith("Done.") and not m3["open"], m3
    if done and done.get("job_id"):
        wait_job(h, done["job_id"])
    assert staff_of(h, "2026-03-03", anna["id"])["start"] == "2026-03-03T13:45"


def test_the_thread_lists_and_forgets(fake, cal, monkeypatch):  # noqa: F811
    import uuid
    from app import db
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    send(h, monkeypatch, "hello", says(kind="other"))
    got = client.get("/app/v1/thread", headers=h).json()
    assert [m["role"] for m in got["messages"]] == ["owner", "cognex"] and got["next_before"] is None
    assert got["messages"][0]["text"] == "hello"
    m, req = send(h, monkeypatch, f"book Ben Test ({BEN}) for a cleaning on Tuesday afternoon",
                  says(type="cleaning", customer="new", customer_words="Ben Test", new_customer_name="Ben Test",
                       new_customer_email=BEN, from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon"))
    assert m["open"] and req["status"] == "ready", m
    # nothing is deleted by itself: a message long gone by is still there, and its request with it
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_proposals SET expires_at = now() - interval '400 days' WHERE id = %s",
                     (uuid.UUID(req["proposal_id"]),))
        conn.execute("UPDATE app_thread SET created_at = created_at - interval '401 days'")
    assert len(client.get("/app/v1/thread", headers=h).json()["messages"]) == 4
    # another business sees and deletes nothing of it
    other = auth(sign_in(fake)[0])
    assert client.get("/app/v1/thread", headers=other).json()["messages"] == []
    assert client.delete("/app/v1/thread", headers=other).json() == {"deleted": 0, "requests": 0}
    # deleted: the messages and the requests behind them (two: "hello" and the booking)
    assert client.delete("/app/v1/thread", headers=h).json() == {"deleted": 4, "requests": 2}
    assert client.get("/app/v1/thread", headers=h).json()["messages"] == []
    with db.pool().connection() as conn:
        assert conn.execute("SELECT count(*) FROM app_proposals WHERE id = %s",
                            (uuid.UUID(req["proposal_id"]),)).fetchone()[0] == 0
    # the old chat endpoints are gone: the thread is the only chat
    for path in ("/app/v1/chat", "/app/v1/chat/answer", "/app/v1/chat/confirm"):
        assert client.post(path, headers=h, json={}).status_code in (404, 405), path
    assert client.get("/app/v1/chat/history", headers=h).status_code in (404, 405)


def test_an_answer_never_turns_the_request_into_another_one(fake, cal, monkeypatch):  # noqa: F811
    """"Who is Zara?" -> "Add Zara as a new staff member": the request is read again as a whole, as the same kind
    (the model's schema allows only that kind), so the booking stays and Zara is added for it."""
    from app.scheduling import translate as T
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    raw = says(type="cleaning", customer="new", customer_words="Ben Test", new_customer_name="Ben Test",
               new_customer_email=BEN, staff_words="Zara", from_day="2026-03-03", to_day="2026-03-03",
               day_part="afternoon")
    m, req = send(h, monkeypatch, f"book Ben Test ({BEN}) with Zara for a cleaning on Tuesday afternoon", raw)
    assert m["text"].startswith("I don't know Zara. Is Zara new staff, a customer, a room/car/machine, or someone you have under another name?" ), m
    kinds = []

    def model(system, messages, schema, timeout):    # the answers' reading: only "add" is allowed
        kinds.append(schema["properties"]["kind"]["enum"])
        return raw
    monkeypatch.setattr(T, "ask_claude", model)
    for reply in ("1", "2", "1"):                    # by number still: new staff, hygienist, no email
        m = client.post("/app/v1/thread", headers=h, json={"text": reply}).json()["messages"][-1]
    assert kinds and all(k == ["add"] for k in kinds), kinds
    assert m["text"].startswith("Add Zara to your staff: hygienist") and \
        "Book Ben Test for a cleaning: Cleaning with Zara" in m["text"], m


def test_a_model_error_never_kills_the_thread(fake, cal, monkeypatch):  # noqa: F811
    """The model refuses the conversation (a 400 because of something in it): the message is read again without
    it; when even that fails, Cognex says sorry and the next message works. Each message counts once."""
    from app.scheduling import translate as T
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    send(h, monkeypatch, "hello", says(kind="other"))
    used = client.get("/app/v1/me", headers=h).json()["ai_today"]["used"]
    seen = []

    def model(system, messages, schema, timeout):    # rejects any request that carries the conversation
        with_history = "Owner: hello" in messages[0]["content"]
        seen.append(with_history)
        return None if with_history else says(type="cleaning", customer="new", customer_words="Ben Test",
                                              new_customer_name="Ben Test", new_customer_email=BEN,
                                              from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon")
    monkeypatch.setattr(T, "ask_claude", model)
    r = client.post("/app/v1/thread", headers=h, json={"text": f"book Ben Test ({BEN}) for a cleaning on Tuesday "
                                                               "afternoon"})
    assert r.status_code == 200 and r.json()["request"]["status"] == "ready", r.text
    assert seen == [True, False]
    # the model fails every time: sorry, the thread lives on
    monkeypatch.setattr(T, "ask_claude", lambda *a: None)
    r = client.post("/app/v1/thread", headers=h, json={"text": "and another one on Wednesday"})
    assert r.status_code == 200 and r.json()["messages"][-1]["text"] == "Something went wrong on our side, try again."
    m, _ = send(h, monkeypatch, "hello again", says(kind="other"))
    assert not m["open"] and m["text"] != "Something went wrong on our side, try again.", m
    me = client.get("/app/v1/me", headers=h).json()
    assert me["ai_today"]["used"] == used + 3, me    # the booking, the failed one, hello again: once each


def test_after_a_model_error_the_request_resumes_with_what_was_said(fake, cal, monkeypatch):  # noqa: F811
    """The credit outage: answers the model never read are applied when the request resumes, in order, a retry
    counted once and the request said again taken as no answer; and a detail question the thread already answered
    ("What does Tom do?") is never asked again, even in a request started over."""
    from app.scheduling import translate as T
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    tom = says(kind="setup", new_staff_name="Tom")
    m, _ = send(h, monkeypatch, "Tom is new in my staff", tom)
    assert m["text"].startswith("What does Tom do"), m
    monkeypatch.setattr(T, "ask_claude", lambda *a: None)            # the outage
    for text in ("dentist", "dentist", "Tom is new in my staff"):
        r = client.post("/app/v1/thread", headers=h, json={"text": text})
        assert r.json()["messages"][-1]["text"] == "Something went wrong on our side, try again.", r.text
    seen = []

    def model(system, messages, schema, timeout):
        seen.append(messages[0]["content"])
        return {**tom, "continues": True}
    monkeypatch.setattr(T, "ask_claude", model)
    r = client.post("/app/v1/thread", headers=h, json={"text": "Tom is new in my staff"})
    m = r.json()["messages"][-1]
    assert m["text"].startswith("What is Tom's email address?"), m               # dentist, once; not asked again
    assert "Something went wrong" not in seen[0] and "Owner: dentist" in seen[0]     # the conversation as read
    r = client.post("/app/v1/thread", headers=h, json={"text": "mpakaobed90+test5@gmail.com"})
    out = r.json()
    assert out["request"]["status"] == "ready", out
    assert "dentist" in out["messages"][-1]["text"] and "mpakaobed90+test5@gmail.com" in out["messages"][-1]["text"]
    # started over (a new request, not a continuation): what Tom does is known from the conversation
    model_says(monkeypatch, {**tom, "continues": False})
    m = client.post("/app/v1/thread", headers=h, json={"text": "add Tom to my staff"}).json()["messages"][-1]
    assert m["text"].startswith("Add Tom to your staff: dentist; email mpakaobed90+test5@gmail.com"), m
    # a choice within a request is never reused: only details of something new
    from app.enduser import chat as C
    assert C._fact("Tom", "What does Tom do?", [])["_fact"] and "_fact" not in C._q("van", "Which van?", [])
