"""One message, several changes: rules said along with a request ("Tom is sick tomorrow. Rules to respect: ...")
are read by the rules translator and kept with it. An absence is worked out with them, the preview shows the rules,
who covers what (each booking by its customer) and what stays unchanged, nothing changes before YES, and one YES
saves the rules and the repaired week (which then follows them). The model is faked; the rest is the real code.
Fake Google Calendar; staff and customers use only the owner's +test addresses."""
import uuid
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import place as P
from app.enduser import store
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, blocks, cal, model_says  # noqa: F401
from test_enduser_appts import wait_job
from test_enduser_chat import book, says, staff_of, two_hygienists
from test_enduser_place import ANNA, BEN

client = TestClient(app)


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; the test week is next week


LEE = "At most 5 slots per week for Dr. Lee"


def say(h, text):
    r = client.post("/app/v1/thread", headers=h, json={"text": text})
    assert r.status_code == 200, r.text
    out = r.json()
    if (out.get("request") or {}).get("job_id"):
        wait_job(h, out["request"]["job_id"])
    return out["messages"][-1], out.get("request")


def rules(h):
    return [r["words"] for r in client.get("/app/v1/rules", headers=h).json()["rules"]]


def bid_of(h):
    return uuid.UUID(client.get("/app/v1/me", headers=h).json()["business"]["id"])


def sick_with_rules(fake, cal, monkeypatch, rule_blocks, text_rules):
    h, _, rooms = two_hygienists(fake, cal, monkeypatch)
    a = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    b = book(h, rooms, "2026-03-03T14:00", "2026-03-03T14:45", BEN, "Ben Test")
    who = staff_of(h, "2026-03-03", a["id"])["staff"][0]
    other = "Mia" if who == "Hana" else "Hana"
    model_says(monkeypatch,
               says(kind="absence", unavailable=f"staff:{who.lower()}", unavailable_words=who, from_day="2026-03-03",
                    to_day="2026-03-03", also_rules=text_rules),
               blocks(*rule_blocks))
    m, req = say(h, f"{who} is sick on Tuesday. Rules to respect: {text_rules}")
    return h, rooms, a, b, who, other, m, req


def test_a_sickness_and_rules_in_one_message_are_one_preview_and_one_yes(fake, cal, monkeypatch):  # noqa: F811
    lee = {"rule": "max_per_period", "person": "lee", "count": 5, "period": "week",
           "quote": "Dr. Lee works at most 5 shifts a week"}
    h, rooms, a, b, who, other, m, req = sick_with_rules(fake, cal, monkeypatch, [lee],
                                                         "Dr. Lee works at most 5 shifts a week.")
    assert req["status"] == "ready" and req["kind"] == "absence", req
    assert m["text"].startswith(f'Add the rule "{LEE}". {who} is out Tuesday 3 Mar. {other} covers {who}\'s'), m
    assert m["text"].endswith(" emailed. YES?") and len(m["text"]) <= 320, m          # short; the rest: "details"
    assert req["words"].startswith(f'Add the rule "{LEE}". '
                                   f"{who} is out Tuesday 3 Mar. Changes: Tue 3 Mar 13:00 Anna Test's cleaning (Chair 1): "
                                   f"{other} instead of {who}"), req
    unchanged = [x for x in (staff_of(h, "2026-03-03", b["id"])["staff"],) if who not in x]
    d, _ = say(h, "details")                         # the full words, asked again
    assert d["text"] == req["words"] + " YES?" and d["open"], d
    if unchanged:                                    # Ben's cleaning stays with the other hygienist
        assert f"Unchanged: Ben Test's cleaning 14:00 (Chair 1) with {other}." in d["text"], d
    assert LEE not in rules(h)                                           # nothing before YES
    m, _ = say(h, "yes")
    assert m["text"].startswith(f'Done. Add the rule "{LEE}".'), m
    assert LEE in rules(h)
    assert staff_of(h, "2026-03-03", a["id"])["staff"] == [other]
    bid = bid_of(h)
    week = store.latest_schedule(bid, date(2026, 3, 3), True)
    assert str(week["rule_set_id"]) == str(store.rule_set(bid)["id"])   # the repaired week follows the new rules


def test_rules_already_kept_are_said_and_the_sickness_goes_ahead(fake, cal, monkeypatch):  # noqa: F811
    h, rooms, a, b, who, other, m, req = sick_with_rules(fake, cal, monkeypatch, [], "Every cleaning needs a hygienist.")
    assert req["status"] == "ready" and req["kind"] == "absence", req
    assert f"{who} is out Tuesday 3 Mar." in m["text"] and "The rules in your message are already in place." in m["text"], m


def test_rules_changed_before_yes_change_nothing(fake, cal, monkeypatch):  # noqa: F811
    lee = {"rule": "max_per_period", "person": "lee", "count": 5, "period": "week",
           "quote": "Dr. Lee works at most 5 shifts a week"}
    h, rooms, a, b, who, other, m, req = sick_with_rules(fake, cal, monkeypatch, [lee],
                                                         "Dr. Lee works at most 5 shifts a week.")
    bid = bid_of(h)
    have = store.rule_set(bid)
    store.save_rule_set(bid, have["rules"][:1], "changed meanwhile")
    m, _ = say(h, "yes")
    assert "your rules changed since this was proposed" in m["text"], m
    assert staff_of(h, "2026-03-03", a["id"])["staff"] == [who]          # nothing was done
    assert LEE not in rules(h)


def test_rules_with_a_booking_are_not_dropped_without_a_word(fake, cal, monkeypatch):  # noqa: F811
    h, _, rooms = two_hygienists(fake, cal, monkeypatch)
    model_says(monkeypatch, says(type="cleaning", customer="new", customer_words="Ben Test",
                                 new_customer_name="Ben Test", new_customer_email=BEN, from_day="2026-03-03",
                                 to_day="2026-03-03", day_part="afternoon", also_rules="Hana never works Fridays."))
    m, req = say(h, f"book Ben Test ({BEN}) for a cleaning on Tuesday afternoon. And Hana never works Fridays.")
    assert req["status"] == "ready", req
    assert "The rules in your message weren't added with this booking: send them as a message of their own." \
        in m["text"], m


def test_yes_brings_the_other_weeks_to_the_new_rules_and_never_says_they_follow_the_old(fake, cal, monkeypatch):  # noqa: F811
    """"The new rules also apply to your other weeks": while YES brings them up to date (in the background) the
    thread never says they "still follow your old rules"; afterwards every week follows the new rules."""
    import time
    from test_enduser_m2 import publish
    h, _, rooms = two_hygienists(fake, cal, monkeypatch)
    r = client.post("/app/v1/appointments", headers=h, json={       # a booking in the next week, not published yet
        "type": "cleaning", "start": "2026-03-10T13:00", "end": "2026-03-10T13:45", "room_id": rooms[0]["id"],
        "customers": [{"email": BEN, "name": "Ben Test"}]})
    assert r.status_code == 201, r.text
    nxt = client.post("/app/v1/schedule/build", headers=h, json={"from": "2026-03-09", "to": "2026-03-15"}).json()
    assert nxt.get("status") == "optimal", nxt
    assert publish(h, nxt["schedule_id"])["status"] == "done"
    a = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    who = staff_of(h, "2026-03-03", a["id"])["staff"][0]
    model_says(monkeypatch,
               says(kind="absence", unavailable=f"staff:{who.lower()}", unavailable_words=who, from_day="2026-03-03",
                    to_day="2026-03-03", also_rules="Dr. Lee works at most 5 shifts a week."),
               blocks({"rule": "max_per_period", "person": "lee", "count": 5, "period": "week",
                       "quote": "Dr. Lee works at most 5 shifts a week"}))
    m, req = say(h, f"{who} is sick on Tuesday. Rules to respect: Dr. Lee works at most 5 shifts a week.")
    assert "The new rules also apply to your 1 other week." in m["text"], m
    r = client.post("/app/v1/thread", headers=h, json={"text": "YES"}).json()
    assert r["messages"][-1]["text"].startswith("Done."), r
    for _ in range(120):                                  # the other week is brought up to date meanwhile
        texts = [x["text"] for x in client.get("/app/v1/thread", headers=h).json()["messages"]]
        assert not any("follow your old" in t or "follows your old" in t for t in texts), texts
        fut = client.get("/app/v1/future", headers=h).json()
        if not fut["applying"]:
            break
        time.sleep(0.5)
    assert fut["weeks"] and all(w["up_to_date"] for w in fut["weeks"]), fut
    items = client.get("/app/v1/needs-you", headers=h).json()["items"]
    assert not [i for i in items if i["kind"] == "future_weeks_outdated"], items
    texts = [x["text"] for x in client.get("/app/v1/thread", headers=h).json()["messages"]]
    assert not any("follow your old" in t or "follows your old" in t for t in texts), texts
