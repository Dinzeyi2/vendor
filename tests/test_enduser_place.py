"""Placing an appointment (APP_PLAN.md section 7, step B): the earliest time in a bookable window that keeps every
rule and changes nobody else's work, two alternatives, the returning customer's same person, "nothing fits" with
the rule that blocks it; and the business name (set at sign-up or later, used in titles, a rename emails nobody).
Fake Google Calendar; staff and customers use only the owner's +test addresses."""
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import place as P
from app.enduser import store
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in, start  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, cal, model_says, blocks, publish  # noqa: F401
from test_enduser_appts import sends, wait_job

client = TestClient(app)
HANA, MIA = "mpakaobed90+test2@gmail.com", "mpakaobed90+test3@gmail.com"
ANNA, BEN = "mpakaobed90+test10@gmail.com", "mpakaobed90+test11@gmail.com"
NEEDS = ({"rule": "requires", "slot_type": "exam", "count": 1, "skill": "dentist", "quote": "Every exam needs a dentist"},
         {"rule": "requires", "slot_type": "cleaning", "count": 1, "skill": "hygienist",
          "quote": "every cleaning needs a hygienist"})
SAME = {"rule": "prefer", "all_groups": True, "same_person": True, "skill": "hygienist", "weight": 10,
        "quote": "patients keep the same hygienist"}


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # the test week is "next week"


def clinic(fake, cal, monkeypatch, hygienists=(("Hana", HANA),), chairs=1, extra_rules=(),  # noqa: F811
           bookable=("13:00", "17:00")):
    token, _ = sign_in(fake)
    h = auth(token)
    client.patch("/app/v1/business", headers=h, json={"name": "Smile Dental", "time_zone": "America/New_York"})
    client.post("/app/v1/staff", headers=h, json={"name": "Dr. Lee", "skills": ["dentist"]})
    staff = {}
    for name, email in hygienists:
        staff[name] = client.post("/app/v1/staff", headers=h, json={"name": name, "skills": ["hygienist"],
                                                                    "email": email}).json()
    rooms = [client.post("/app/v1/rooms", headers=h, json={"name": f"Chair {i + 1}", "type": "chair",
                                                           "location": "Downtown"}).json() for i in range(chairs)]
    r = client.put("/app/v1/hours", headers=h, json={"slots": [
        {"type": "exam", "room_id": rooms[0]["id"], "days": ["MO", "TU", "WE", "TH", "FR"],
         "times": [{"start": "09:00", "end": "09:45"}]},
        {"type": "cleaning", "kind": "bookable", "room_ids": [x["id"] for x in rooms],
         "days": ["MO", "TU", "WE", "TH", "FR"], "from": bookable[0], "to": bookable[1], "length_minutes": 45}]})
    assert r.status_code == 200, r.text
    model_says(monkeypatch, blocks(*NEEDS, *extra_rules))
    text = ". ".join(r["quote"] for r in (*NEEDS, *extra_rules)) + "."
    p = client.post("/app/v1/rules/describe", headers=h, json={"text": text}).json()
    assert client.post("/app/v1/rules/confirm", headers=h, json={"proposal_id": p["proposal_id"]}).status_code == 200
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    assert b["status"] == "optimal", b
    assert publish(h, b["schedule_id"])["status"] == "done"
    cal.sent.clear()
    return h, staff, rooms


def place(h, day_from, day_to, customers, **more):
    r = client.post("/app/v1/appointments/place", headers=h, json={
        "type": "cleaning", "window": {"from": day_from, "to": day_to}, "customers": customers, **more})
    assert r.status_code == 200, r.text
    return r.json()


def confirm(h, out, option=0):
    r = client.post(f"/app/v1/appointments/place/{out['proposal_id']}/confirm", headers=h, json={"option": option})
    return r


def rows(h, sid):
    bid = client.get("/app/v1/me", headers=h).json()["business"]["id"]
    import uuid
    return store.schedule(uuid.UUID(bid), uuid.UUID(sid))


def test_place_picks_the_earliest_fit_with_two_alternatives_and_changes_nobody(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    out = place(h, "2026-03-03", "2026-03-03", [{"email": ANNA, "name": "Anna Test"}])
    assert out["status"] == "fits"
    assert [o["start"] for o in out["options"]] == ["2026-03-03T13:00", "2026-03-03T13:45", "2026-03-03T14:30"]
    assert out["options"][0]["words"] == "Cleaning with Hana, Tue 3 Mar 13:00-13:45, Chair 1 (Downtown)"
    assert all(o["staff"] == ["Hana"] and o["room_id"] == rooms[0]["id"] for o in out["options"])
    before = client.get("/app/v1/schedule", headers=h, params={"date": "2026-03-03"}).json()
    r = confirm(h, out, option=1)
    assert r.status_code == 201, r.text
    booked = r.json()
    assert booked["appointment"]["source"] == "placed" and booked["appointment"]["start"] == "2026-03-03T13:45"
    job = wait_job(h, booked["job_id"])
    assert job["mode"] == "repair"
    assert sends(cal, "Appointments") == [("create", "Appointments · Smile Dental", "all")]   # the invite
    assert sends(cal, "Hana") == [("create", "Hana · Smile Dental", "all")]                   # her new shift
    assert all(s == "none" for _, summary, s in sends(cal) if not summary.startswith(("Hana", "Appoint")))
    # every existing assignment is exactly as it was; only the new appointment was staffed
    new = rows(h, booked["schedule_id"])["result"]
    old = rows(h, before["schedule_id"])["result"] if "schedule_id" in before else None
    added = [x for x in new["schedule"] if x["slot"] == "a-" + booked["appointment"]["id"]]
    assert [x["person"] for x in added] == ["hana"]
    if old:
        assert [x for x in new["schedule"] if x not in added] == old["schedule"]
    assert new["changed_assignments"] == 0
    # the proposal is used up
    assert confirm(h, out, option=0).status_code == 404


def test_a_short_window_still_gives_two_alternatives(fake, cal, monkeypatch):  # noqa: F811
    # 15:00-17:00 holds only two 45-minute times that don't overlap: the third is another free start time
    h, _, _ = clinic(fake, cal, monkeypatch, bookable=("15:00", "17:00"))
    out = place(h, "2026-03-03", "2026-03-03", [{"email": ANNA}])
    assert [o["start"] for o in out["options"]] == ["2026-03-03T15:00", "2026-03-03T15:15", "2026-03-03T15:45"]


def test_nothing_fits_says_which_rule_blocks_it(fake, cal, monkeypatch):  # noqa: F811
    only_mondays = {"rule": "available", "person": "hana", "days": ["MO"], "quote": "Hana works Mondays only"}
    h, _, _ = clinic(fake, cal, monkeypatch, extra_rules=(only_mondays,))
    out = place(h, "2026-03-03", "2026-03-04", [{"email": ANNA}])
    assert out["status"] == "nothing_fits" and "proposal_id" not in out
    assert any("Hana" in w and "blocks" in w and "Mon" in w for w in out["why"]), out["why"]
    ok = place(h, "2026-03-02", "2026-03-04", [{"email": ANNA}])       # Monday is in the window: it fits there
    assert ok["options"][0]["start"] == "2026-03-02T13:00"
    nope = client.post("/app/v1/appointments/place", headers=h, json={
        "type": "whitening", "window": {"from": "2026-03-03", "to": "2026-03-03"}})
    assert nope.status_code == 400 and nope.json()["error"] == "not_bookable" and "cleaning" in nope.json()["message"]
    later = place(h, "2026-04-06", "2026-04-07", [{"email": ANNA}])     # no published schedule there yet
    assert later["status"] == "nothing_fits" and any("no published schedule" in w for w in later["why"])


def test_nothing_fits_says_exactly_why_per_day(fake, cal, monkeypatch):  # noqa: F811
    h, _, rooms = clinic(fake, cal, monkeypatch, bookable=("15:00", "17:00"))
    sat = place(h, "2026-03-07", "2026-03-07", [{"email": ANNA}])
    assert sat["status"] == "nothing_fits"
    assert sat["why"] == ["Saturday 7 Mar is outside cleaning hours (Mon-Fri 15:00-17:00)"], sat["why"]
    for t0, t1 in (("15:00", "15:45"), ("16:00", "16:45")):        # the gaps left are 15 minutes each
        r = client.post("/app/v1/appointments", headers=h, json={
            "type": "cleaning", "start": f"2026-03-03T{t0}", "end": f"2026-03-03T{t1}", "room_id": rooms[0]["id"],
            "customers": [{"email": BEN}]})
        assert r.status_code == 201, r.text
        wait_job(h, r.json()["job_id"])
    tue = place(h, "2026-03-03", "2026-03-03", [{"email": ANNA}])
    assert tue["why"] == ["no 45-minute gap on Tuesday 3 Mar 15:00-17:00: Chair 1 is taken 15:00-15:45, 16:00-16:45"],         tue["why"]
    both = place(h, "2026-03-03", "2026-03-07", [{"email": ANNA}])  # Wednesday is free: it fits there
    assert both["options"][0]["start"] == "2026-03-04T15:00"
    # a public holiday of the business's country: Friday 6 March is Independence Day in Ghana
    assert client.patch("/app/v1/business", headers=h, json={"country": "GH"}).status_code == 200
    fri = place(h, "2026-03-06", "2026-03-06", [{"email": ANNA}])
    assert fri["status"] == "nothing_fits"
    assert fri["why"] == ["Friday 6 Mar is closed (Independence Day)"], fri["why"]


def test_returning_customer_keeps_the_same_person_when_possible(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch, hygienists=(("Hana", HANA), ("Mia", MIA)), chairs=2,
                             extra_rules=(SAME,))
    first = place(h, "2026-03-03", "2026-03-03", [{"email": ANNA, "name": "Anna Test"}],
                  preferred_staff_id=staff["Mia"]["id"])
    assert first["options"][0]["staff"] == ["Mia"] and first["options"][0]["note"] == "as asked"
    wait_job(h, confirm(h, first).json()["job_id"])
    # Ben takes Mia at Wednesday 13:00 on Chair 1
    ben = place(h, "2026-03-04", "2026-03-04", [{"email": BEN}], preferred_staff_id=staff["Mia"]["id"])
    assert ben["options"][0]["start"] == "2026-03-04T13:00" and ben["options"][0]["staff"] == ["Mia"]
    wait_job(h, confirm(h, ben).json()["job_id"])
    # Anna again on Wednesday: Mia saw her last time; Mia's first free time wins, the earlier Hana time is offered too
    again = place(h, "2026-03-04", "2026-03-04", [{"email": ANNA, "name": "Anna Test"}])
    pick, *alts = again["options"]
    assert pick["start"] == "2026-03-04T13:45" and pick["staff"] == ["Mia"], again
    assert pick["note"] == "Mia saw Anna Test last time"
    assert any(a["start"] == "2026-03-04T13:00" and a["staff"] == ["Hana"] for a in alts), alts


def test_confirm_refuses_a_time_taken_meanwhile(fake, cal, monkeypatch):  # noqa: F811
    h, _, rooms = clinic(fake, cal, monkeypatch)
    out = place(h, "2026-03-03", "2026-03-03", [{"email": ANNA}])
    assert out["options"][0]["start"] == "2026-03-03T13:00"
    b = client.post("/app/v1/appointments", headers=h, json={
        "type": "cleaning", "start": "2026-03-03T13:00", "end": "2026-03-03T13:45", "room_id": rooms[0]["id"],
        "customers": [{"email": BEN}]})
    assert b.status_code == 201, b.text
    wait_job(h, b.json()["job_id"])
    r = confirm(h, out)
    assert r.status_code == 409 and r.json()["error"] == "taken"
    later = confirm(h, out, option=1)                                # 13:45 is still free
    assert later.status_code == 201
    wait_job(h, later.json()["job_id"])


# -- the business name ------------------------------------------------------------------------------------
def test_business_name_from_sign_up_or_later(fake):  # noqa: F811
    token, _ = sign_in(fake, business_name="Bright Smiles")
    b = client.get("/app/v1/me", headers=auth(token)).json()["business"]
    assert b["name"] == "Bright Smiles" and b["name_set"] is True
    token2, _ = sign_in(fake)
    b2 = client.get("/app/v1/me", headers=auth(token2)).json()["business"]
    assert b2["name"] == "Ana Owner's business" and b2["name_set"] is False
    r = client.patch("/app/v1/business", headers=auth(token2), json={"name": "  Ana's Clinic "})
    assert r.status_code == 200 and r.json()["name"] == "Ana's Clinic" and r.json()["name_set"] is True
    assert client.patch("/app/v1/business", headers=auth(token2), json={"name": "   "}).status_code == 400


def test_business_name_rules_trim_60_characters_no_links(fake):  # noqa: F811
    token, _ = sign_in(fake, business_name="   Bright    Smiles  Dental ")
    h = auth(token)
    assert client.get("/app/v1/me", headers=h).json()["business"]["name"] == "Bright Smiles Dental"   # trimmed
    ok = client.patch("/app/v1/business", headers=h, json={"name": " " + "A" * 60 + "  "})
    assert ok.status_code == 200 and ok.json()["name"] == "A" * 60                       # 60 is the most
    for bad, why in [("A" * 61, "at most 60 characters (this one has 61)"), ("   ", "can't be empty"),
                     ("", "can't be empty"), ("Smile Dental https://smile.example", "link"),
                     ("Book at smiledental.com", "link"), ("www.smile-dental.co.uk", "link"),
                     ("Smile mail office@smile.example.org", "email")]:
        r = client.patch("/app/v1/business", headers=h, json={"name": bad})
        assert r.status_code == 400 and r.json()["error"] == "bad_business_name" and why in r.json()["message"], (bad, r.text)
        s = start(business_name=bad) if bad.strip() else None                          # the same at sign-up,
        if s is not None:                                                               # before Google is asked
            assert s.status_code == 400 and s.json()["error"] == "bad_business_name", (bad, s.text)
    for fine in ["Smith & Co. Dental", "St. Mary's Clinic", "Smiles @ Downtown", "Dental Care 24/7"]:
        r = client.patch("/app/v1/business", headers=h, json={"name": fine})
        assert r.status_code == 200 and r.json()["name"] == fine, (fine, r.text)
    assert client.get("/app/v1/me", headers=h).json()["business"]["name"] == "Dental Care 24/7"


def test_a_rename_updates_every_title_and_emails_nobody(fake, cal, monkeypatch):  # noqa: F811
    h, _, rooms = clinic(fake, cal, monkeypatch)
    out = place(h, "2026-03-03", "2026-03-03", [{"email": ANNA}])
    wait_job(h, confirm(h, out).json()["job_id"])
    cal.sent.clear()
    r = client.patch("/app/v1/business", headers=h, json={"name": "Smile Dental Group"})
    assert r.status_code == 200 and r.json()["republishing"] is True
    bid = r.json()["id"]
    import uuid
    for _ in range(200):
        if not store.publishing(uuid.UUID(bid)):
            break
        time.sleep(0.05)
    names = {c["summary"] for c in cal.cals.values()}
    assert "Appointments · Smile Dental Group" in names and "Hana · Smile Dental Group" in names
    assert not any(n.endswith("· Smile Dental") for n in names)
    appt = [e for c in cal.cals.values() if c["summary"].startswith("Appointments") for e in c["events"].values()]
    assert [e["summary"] for e in appt] == ["Cleaning at Smile Dental Group"]
    assert {what for what, _, _, _ in cal.sent} <= {"rename", "update"}
    assert all(send in (None, "none") for _, _, send, _ in cal.sent)     # nobody is told about a rename
