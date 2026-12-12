"""Customer appointments (APP_PLAN.md section 7, step 1): customers as the only guests of their own event,
invites when booked, and notifications only to the customer and the affected staff when a repair moves or
cancels an appointment. Fake Google Calendar; staff and customers use only the owner's +test addresses."""
import pytest
from fastapi.testclient import TestClient

from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, cal, model_says, blocks, publish  # noqa: F401

client = TestClient(app)
LEE, HANA, KIM = "mpakaobed90+test1@gmail.com", "mpakaobed90+test2@gmail.com", None
ANNA, BEN = "mpakaobed90+test10@gmail.com", "mpakaobed90+test11@gmail.com"
RULES = ({"rule": "requires", "slot_type": "exam", "count": 1, "skill": "dentist", "quote": "Every exam needs a dentist"},
         {"rule": "requires", "slot_type": "cleaning", "count": 1, "skill": "hygienist",
          "quote": "every cleaning needs a hygienist"})


def clinic(fake, cal, monkeypatch):  # noqa: F811
    token, _ = sign_in(fake)
    h = auth(token)
    client.patch("/app/v1/business", headers=h, json={"name": "Smile Dental", "time_zone": "America/New_York"})
    for name, skills, email in (("Dr. Lee", ["dentist"], LEE), ("Dr. Kim", ["dentist"], KIM),
                                ("Hana", ["hygienist"], HANA)):
        client.post("/app/v1/staff", headers=h, json={"name": name, "skills": skills, "email": email})
    room = client.post("/app/v1/rooms", headers=h, json={"name": "Chair 1", "type": "chair",
                                                         "location": "Downtown"}).json()
    r = client.put("/app/v1/hours", headers=h, json={"slots": [
        {"type": "exam", "room_id": room["id"], "days": ["MO", "TU", "WE", "TH", "FR"],
         "times": [{"start": "09:00", "end": "09:45"}]},
        {"type": "cleaning", "kind": "bookable", "room_ids": [room["id"]], "days": ["MO", "TU", "WE", "TH", "FR"],
         "from": "13:00", "to": "17:00", "length_minutes": 45}]})
    assert r.status_code == 200, r.text
    model_says(monkeypatch, blocks(*RULES))
    p = client.post("/app/v1/rules/describe", headers=h,
                    json={"text": "Every exam needs a dentist, and every cleaning needs a hygienist."}).json()
    client.post("/app/v1/rules/confirm", headers=h, json={"proposal_id": p["proposal_id"]})
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    assert b["status"] == "optimal", b
    assert publish(h, b["schedule_id"])["status"] == "done"
    cal.sent.clear()
    return h, room


def wait_job(h, job_id):
    from test_enduser_m2 import wait
    j = wait(h, job_id)
    assert j["status"] == "done", j
    return j


def sends(cal, calendar_prefix=None):
    return [(what, summary, send) for what, summary, send, _ in cal.sent
            if calendar_prefix is None or summary.startswith(calendar_prefix)]


def test_hours_can_be_bookable_windows(fake, cal, monkeypatch):  # noqa: F811
    token, _ = sign_in(fake)
    h = auth(token)
    room = client.post("/app/v1/rooms", headers=h, json={"name": "Chair 1"}).json()
    ok = client.put("/app/v1/hours", headers=h, json={"slots": [
        {"type": "Cleaning", "kind": "bookable", "room_ids": [room["id"]], "days": ["MO"], "from": "13:00",
         "to": "17:00", "length_minutes": 45},
        {"type": "exam", "room_id": room["id"], "days": ["MO"], "times": [{"start": "09:00", "end": "09:45"}]}]})
    assert ok.status_code == 200 and ok.json()["slots"][0]["type"] == "cleaning"
    assert ok.json()["slots"][1]["kind"] == "fixed"
    bad = client.put("/app/v1/hours", headers=h, json={"slots": [
        {"type": "cleaning", "kind": "bookable", "days": ["MO"], "from": "13:00", "to": "12:00", "length_minutes": 45}]})
    assert bad.status_code == 400


def test_booking_invites_the_customer_and_tells_only_the_staff_it_affects(fake, cal, monkeypatch):  # noqa: F811
    h, room = clinic(fake, cal, monkeypatch)
    r = client.post("/app/v1/appointments", headers=h, json={
        "type": "cleaning", "start": "2026-03-03T15:00", "end": "2026-03-03T15:45", "room_id": room["id"],
        "customers": [{"email": ANNA, "name": "Anna Test"}]})
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["scheduled"] is True and out["changes"] == ["Tue 3 Mar 15:00 cleaning (chair-1): now Hana"]
    job = wait_job(h, out["job_id"])
    assert job["mode"] == "repair"
    # the customer's own event: on the Appointments calendar, the customer the only guest, no staff anywhere
    appt = [b for what, summary, send, b in cal.sent if summary.startswith("Appointments")]
    assert len(appt) == 1 and appt[0]["attendees"] == [{"email": ANNA, "displayName": "Anna Test"}]
    assert appt[0]["summary"] == "Cleaning at Smile Dental" and "Hana" not in str(appt[0])
    assert sends(cal, "Appointments") == [("create", "Appointments · Smile Dental", "all")]      # the invite
    # Hana's shift that day changed: she is told; nobody else is
    assert sends(cal, "Hana") == [("create", "Hana · Smile Dental", "all")]
    assert all(send == "none" for what, summary, send in sends(cal) if not summary.startswith(("Hana", "Appoint")))
    hana_event = next(b for what, summary, send, b in cal.sent if summary.startswith("Hana"))
    assert "15:00-15:45 Cleaning · Chair 1 (Downtown) · Anna Test" in hana_event["description"]
    assert {n["action"] for n in job["notified"]} == {"invite", "update"}
    listed = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-01"}).json()["appointments"]
    assert listed[0]["staff"] == ["Hana"] and listed[0]["invited_at"]


def test_moving_and_cancelling_notify_the_customer_and_the_affected_staff_only(fake, cal, monkeypatch):  # noqa: F811
    h, room = clinic(fake, cal, monkeypatch)
    a = client.post("/app/v1/appointments", headers=h, json={
        "type": "cleaning", "start": "2026-03-03T15:00", "end": "2026-03-03T15:45", "room_id": room["id"],
        "customers": [{"email": ANNA}]}).json()
    wait_job(h, a["job_id"])
    aid = a["appointment"]["id"]
    cal.sent.clear()
    moved = client.patch(f"/app/v1/appointments/{aid}", headers=h,
                         json={"start": "2026-03-04T14:00", "end": "2026-03-04T14:45"})
    assert moved.status_code == 200, moved.text
    wait_job(h, moved.json()["job_id"])
    assert sends(cal, "Appointments") == [("update", "Appointments · Smile Dental", "all")]   # the new time
    assert {(w, s) for w, _, s in sends(cal, "Hana")} == {("delete", "all"), ("create", "all")}  # Tue gone, Wed new
    assert not sends(cal, "Dr.") and all(s == "none" for _, summary, s in sends(cal) if summary.startswith("Chair"))
    cal.sent.clear()
    gone = client.delete(f"/app/v1/appointments/{aid}", headers=h)
    assert gone.status_code == 200 and gone.json()["appointment"]["status"] == "cancelled"
    wait_job(h, gone.json()["job_id"])
    assert sends(cal, "Appointments") == [("delete", "Appointments · Smile Dental", "all")]   # the cancellation
    assert sends(cal, "Hana") == [("delete", "Hana · Smile Dental", "all")]
    assert not sends(cal, "Dr.")


def test_unchanged_events_are_never_written_or_notified(fake, cal, monkeypatch):  # noqa: F811
    h, room = clinic(fake, cal, monkeypatch)
    a = client.post("/app/v1/appointments", headers=h, json={
        "type": "cleaning", "start": "2026-03-03T15:00", "end": "2026-03-03T15:45", "room_id": room["id"],
        "customers": [{"email": ANNA}, {"email": BEN, "name": "Ben Test"}]}).json()
    wait_job(h, a["job_id"])
    cal.sent.clear()
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    assert any(ap["type"] == "cleaning" for d in b["days"] for s in d["shifts"] for ap in s["appointments"])
    job = publish(h, b["schedule_id"])                    # a rebuild of the same week
    assert job["status"] == "done" and job["counts"]["notified"] == 0
    assert all(s == "none" for _, _, s in sends(cal))
    assert not sends(cal, "Appointments")                 # the customer's event didn't change: not touched
    # the Appointments calendar is deleted by hand: it comes back, without inviting the customers again
    appt_cal = next(k for k, v in cal.cals.items() if v["summary"].startswith("Appointments"))
    del cal.cals[appt_cal]
    cal.sent.clear()
    assert publish(h, b["schedule_id"])["status"] == "done"
    assert sends(cal, "Appointments") == [("create", "Appointments · Smile Dental", "none")]


def test_a_booking_that_breaks_the_rules_is_refused_and_not_saved(fake, cal, monkeypatch):  # noqa: F811
    h, room = clinic(fake, cal, monkeypatch)
    r = client.post("/app/v1/appointments", headers=h, json={       # Chair 1 has an exam at 09:00 every weekday
        "type": "cleaning", "start": "2026-03-03T09:00", "end": "2026-03-03T09:45", "room_id": room["id"],
        "customers": [{"email": ANNA}]})
    assert r.status_code == 409 and r.json()["error"] == "does_not_fit"
    assert client.get("/app/v1/appointments", headers=h).json()["appointments"] == []
    assert cal.sent == []


def test_outside_a_published_schedule_it_waits_for_the_next_build(fake, cal, monkeypatch):  # noqa: F811
    h, room = clinic(fake, cal, monkeypatch)
    r = client.post("/app/v1/appointments", headers=h, json={
        "type": "cleaning", "start": "2026-03-17T15:00", "end": "2026-03-17T15:45", "room_id": room["id"],
        "customers": [{"email": ANNA}]})
    assert r.status_code == 201 and r.json()["scheduled"] is False and cal.sent == []
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": "2026-03-16", "to": "2026-03-20"}).json()
    tue = next(d for d in b["days"] if d["date"] == "2026-03-17")
    assert any(ap["start"] == "15:00" for s in tue["shifts"] for ap in s["appointments"])
    publish(h, b["schedule_id"])
    assert sends(cal, "Appointments") == [("create", "Appointments · Smile Dental", "all")]    # invited once, now


@pytest.mark.parametrize("body, message", [
    ({"type": "cleaning", "start": "2026-03-03T15:00", "end": "2026-03-03T14:00"}, "end after it starts"),
    ({"type": "cleaning", "start": "2026-03-03T15:00+01:00", "end": "2026-03-03T16:00+01:00"}, "local time"),
    ({"type": "cleaning", "start": "2026-03-03T15:00", "end": "2026-03-03T15:45",
      "customers": [{"email": "not-an-email"}]}, "isn't an email"),
])
def test_bad_appointments_are_refused(fake, cal, body, message):  # noqa: F811
    token, _ = sign_in(fake)
    r = client.post("/app/v1/appointments", headers=auth(token), json=body)
    assert r.status_code == 400 and message in r.json()["message"]


def test_a_rule_for_a_type_with_no_bookings_yet_is_shown_as_not_active(fake, cal, monkeypatch):  # noqa: F811
    h, room = clinic(fake, cal, monkeypatch)
    rules = {r["words"]: r for r in client.get("/app/v1/rules", headers=h).json()["rules"]}
    assert rules["Every exam needs 1 dentist"]["active"] is True
    cleaning = rules["Every cleaning needs 1 hygienist"]
    assert cleaning["active"] is False and cleaning["note"] == "not active yet: no cleanings booked"
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    assert b["not_active"] == [{"words": "Every cleaning needs 1 hygienist", "why": "no cleanings booked"}]
    # describing a new rule about cleanings says so before the owner confirms it
    model_says(monkeypatch, blocks({"rule": "max_per_period", "count": 3, "period": "day", "slot_type": "cleaning",
                                    "quote": "At most 3 cleanings a day for each person"}))
    p = client.post("/app/v1/rules/describe", headers=h, json={"text": "At most 3 cleanings a day for each person."}).json()
    new = next(r for r in p["rules"] if r["id"] in p["added"])
    assert new["active"] is False and new["note"] == "not active yet: no cleanings booked"
    assert p["confirm"].endswith('is not active yet: no cleanings booked.')
    # once a cleaning is booked, the rule is active and enforced (Hana, the hygienist, takes it)
    a = client.post("/app/v1/appointments", headers=h, json={
        "type": "cleaning", "start": "2026-03-03T15:00", "end": "2026-03-03T15:45", "room_id": room["id"],
        "customers": [{"email": ANNA}]}).json()
    assert a["changes"] == ["Tue 3 Mar 15:00 cleaning (chair-1): now Hana"]
    wait_job(h, a["job_id"])


def test_a_rule_naming_a_type_the_business_doesnt_have_is_refused(fake, cal, monkeypatch, database_url):  # noqa: F811
    import uuid
    from app.enduser import store
    h, room = clinic(fake, cal, monkeypatch)
    bid = uuid.UUID(client.get("/app/v1/me", headers=h).json()["business"]["id"])
    rules = client.get("/app/v1/rules", headers=h).json()["rules"]
    typo = {"id": "r9", "rule": "requires", "slot_type": "cleening", "count": 1, "skill": "hygienist"}
    store.save_rule_set(bid, [r["block"] for r in rules] + [typo], None)
    r = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]})
    assert r.status_code == 400 and "unknown slot type 'cleening'" in r.json()["message"]
