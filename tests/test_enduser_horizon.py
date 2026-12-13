"""The rolling horizon (weeks kept published ahead, quietly), "apply to future weeks" after a change of hours, and
the owner's "needs you" list. Fake Google Calendar; customers use only the owner's +test addresses."""
import time
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import horizon as H
from app.enduser import place as P
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import FakeCalendar, cal, model_says  # noqa: F401
from test_enduser_appts import sends, wait_job
from test_enduser_place import ANNA, clinic

client = TestClient(app)


@pytest.fixture(autouse=True)
def sunday(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; WEEK is Mon 2 - Sun 8


def bid_of(h):
    return uuid.UUID(client.get("/app/v1/me", headers=h).json()["business"]["id"])


def wait_apply(h):
    for _ in range(400):
        if not client.get("/app/v1/future", headers=h).json()["applying"]:
            return
        time.sleep(0.05)
    raise AssertionError("apply to future weeks didn't finish")


def add_exam(h, room_id, start="11:00", end="11:45"):
    hours = client.get("/app/v1/hours", headers=h).json()["slots"]
    hours.append({"type": "exam", "room_id": room_id, "days": ["MO", "TU", "WE", "TH", "FR"],
                  "times": [{"start": start, "end": end}]})
    assert client.put("/app/v1/hours", headers=h, json={"slots": hours}).status_code == 200


def test_missing_weeks_are_built_and_published_quietly_then_placing_works_there(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    bid = bid_of(h)
    assert H.gaps(bid, datetime(2026, 3, 1).date(), 3)[:3] == [
        (datetime(2026, 3, 1).date(), datetime(2026, 3, 1).date()),        # today (Sunday), then whole weeks
        (datetime(2026, 3, 9).date(), datetime(2026, 3, 15).date()),
        (datetime(2026, 3, 16).date(), datetime(2026, 3, 22).date())]
    cal.sent.clear()
    done = H.extend(bid, weeks_per_tick=3)
    assert [(d["from"], d["status"]) for d in done] == [("2026-03-01", "built"), ("2026-03-09", "built"),
                                                        ("2026-03-16", "built")], done
    assert cal.sent and all(send in (None, "none") for _, _, send, _ in cal.sent)    # nobody is emailed
    out = client.post("/app/v1/appointments/place", headers=h, json={
        "type": "cleaning", "window": {"from": "2026-03-17", "to": "2026-03-17"}, "customers": [{"email": ANNA}]}).json()
    assert out["status"] == "fits" and out["options"][0]["start"] == "2026-03-17T13:00", out
    assert len(H.gaps(bid, datetime(2026, 3, 1).date(), 3)) == 0
    assert client.get("/app/v1/needs-you", headers=h).json()["items"] == []


def test_apply_to_future_weeks_rebuilds_empty_weeks_and_repairs_booked_ones(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    bid = bid_of(h)
    H.extend(bid, weeks_per_tick=2)                                    # Sunday 1 and the week of 9 March
    r = client.post("/app/v1/appointments", headers=h, json={
        "type": "cleaning", "start": "2026-03-10T13:00", "end": "2026-03-10T13:45", "room_id": rooms[0]["id"],
        "customers": [{"email": ANNA, "name": "Anna Test"}]})
    assert r.status_code == 201, r.text
    wait_job(h, r.json()["job_id"])
    add_exam(h, rooms[0]["id"])                                         # the hours change: an 11:00 exam
    weeks = {w["from"]: w for w in client.get("/app/v1/future", headers=h).json()["weeks"]}
    assert weeks["2026-03-02"]["follows_old"] == ["hours"] and weeks["2026-03-09"]["follows_old"] == ["hours"]
    [item] = [i for i in client.get("/app/v1/needs-you", headers=h).json()["items"]
              if i["kind"] == "future_weeks_outdated"]
    assert item["words"] == "2 published weeks still follow your old hours." and len(item["weeks"]) == 2, item
    cal.sent.clear()
    assert client.post("/app/v1/future/apply", headers=h).status_code == 202
    wait_apply(h)
    tried = {w["from"]: w for w in client.get("/app/v1/future", headers=h).json()["tried"]}
    assert tried["2026-03-02"]["status"] == "built" and tried["2026-03-09"]["status"] == "built", tried
    weeks = client.get("/app/v1/future", headers=h).json()["weeks"]
    assert all(w["up_to_date"] for w in weeks if w["starts_after_today"]), weeks
    day = client.get("/app/v1/schedule", headers=h, params={"date": "2026-03-10"}).json()
    starts = sorted(a["start"] for d in day["days"] if d["date"] == "2026-03-10" for sh in d["shifts"]
                    for a in sh["appointments"])
    assert starts == ["09:00", "11:00", "13:00"], starts               # the new exam, and Anna's cleaning kept
    assert sends(cal, "Appointments") == []                             # Anna isn't told: her time didn't change
    assert [i for i in client.get("/app/v1/needs-you", headers=h).json()["items"]
            if i["kind"] == "future_weeks_outdated"] == []


def test_a_week_that_cant_be_scheduled_is_not_published_and_needs_the_owner(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch, chairs=2)
    bid = bid_of(h)
    add_exam(h, rooms[1]["id"], "09:00", "09:45")                      # two exams at 09:00, one dentist
    done = H.extend(bid, weeks_per_tick=2)
    week = next(d for d in done if d["from"] == "2026-03-09")
    assert week["status"] == "conflict" and week["words"], week
    items = client.get("/app/v1/needs-you", headers=h).json()["items"]
    [nope] = [i for i in items if i["kind"] == "week_not_scheduled" and i["from"] == "2026-03-09"]
    assert nope["words"].startswith("The week of Monday 9 Mar couldn't be scheduled: "), nope
    assert client.get("/app/v1/schedule", headers=h, params={"date": "2026-03-10"}).json().get("schedule_id") is None \
        or client.get("/app/v1/schedule", headers=h, params={"date": "2026-03-10"}).json().get("status") != "published"
    # applying the new hours to the published week can't work either: it keeps its schedule and is reported
    before = client.get("/app/v1/schedule", headers=h, params={"date": "2026-03-03"}).json()["schedule_id"]
    assert client.post("/app/v1/future/apply", headers=h).status_code == 202
    wait_apply(h)
    tried = {w["from"]: w for w in client.get("/app/v1/future", headers=h).json()["tried"]}
    assert tried["2026-03-02"]["status"] == "conflict", tried
    assert client.get("/app/v1/schedule", headers=h, params={"date": "2026-03-03"}).json()["schedule_id"] == before


def test_the_job_can_be_limited_to_some_businesses(monkeypatch):
    a, b = uuid.uuid4(), uuid.uuid4()
    monkeypatch.delenv("APP_HORIZON_BUSINESSES", raising=False)
    assert H.allowed([a, b]) == [a, b]                                   # empty: every business
    monkeypatch.setenv("APP_HORIZON_BUSINESSES", f" {str(b).upper()} ")
    assert H.allowed([a, b]) == [b]
