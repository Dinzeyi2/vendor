"""Phase B: changing a staff member in chat. A new email, no email, a new name, a new role ("Mia is now a dentist",
"also does exams", "no longer a trainee"): one preview with what changes and who is told, one Confirm. A role
change moves only the work that no longer fits (repair's person_changed), from now on; when nobody can take it,
the preview says why and nothing changes. The model is faked; the rest is the real code. Fake Google Calendar;
staff and customers use only the owner's +test addresses."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import place as P
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, cal, model_says, publish  # noqa: F401
from test_enduser_appts import wait_job
from test_enduser_chat import book, chat, confirm, says, staff_of, two_hygienists
from test_enduser_place import ANNA, BEN, HANA, MIA

client = TestClient(app)
NEW = "mpakaobed90+test14@gmail.com"


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; the test week is next week


def edit(**kw):
    return says(kind="setup", setup_op="edit_staff", **kw)


def person(h, name):
    return next(s for s in client.get("/app/v1/staff", headers=h).json()["staff"] if s["name"] == name)


def settled(h):
    import time
    from app.enduser import store
    import uuid
    bid = uuid.UUID(client.get("/app/v1/me", headers=h).json()["business"]["id"])
    for _ in range(400):
        if not store.publishing(bid):
            return
        time.sleep(0.05)


def test_a_new_email_no_email_and_a_new_name(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    out = chat(h, monkeypatch, f"Hana's new email is {NEW}", edit(staff_words="Hana's", new_staff_email=NEW))
    assert out["status"] == "ready" and out["kind"] == "setup", out
    assert out["words"] == (f"Change Hana's email to {NEW}: their shifts go to that calendar from now; {HANA} stops "
                            "getting them. Nobody is emailed.")
    assert person(h, "Hana")["email"] == HANA                          # nothing until Confirm
    r = confirm(h, out)
    assert r.status_code == 201, r.text
    settled(h)
    assert person(h, "Hana")["email"] == NEW
    out = chat(h, monkeypatch, "Hana has no email any more", edit(staff_words="Hana", remove_email=True))
    assert out["words"] == "Remove Hana's email: they get no calendar invites from now. Nobody is emailed."
    assert confirm(h, out).status_code == 201
    settled(h)
    assert person(h, "Hana")["email"] is None
    out = chat(h, monkeypatch, "rename Hana to Hanna", edit(staff_words="Hana", new_staff_name="Hanna"))
    assert out["words"] == "Rename Hana to Hanna: their calendar and shift titles follow. Nobody is emailed."
    assert confirm(h, out).status_code == 201
    settled(h)
    assert person(h, "Hanna")["ref"] == "hana"                         # the ref stays: rules keep naming her
    # nothing to change, and someone unknown
    same = chat(h, monkeypatch, "rename Hanna to Hanna", edit(staff_words="Hanna", new_staff_name="Hanna"))
    assert same["status"] == "cant" and same["message"] == "Nothing to change: Hanna already has that."
    who = chat(h, monkeypatch, "Zed's new email is x", edit(staff_words="Zed", new_staff_email=NEW))
    assert who["status"] == "needs_answers" and who["questions"][0]["question"] == \
        "Who is Zed? Nobody on your staff has that name."


def test_a_new_role_moves_only_the_work_that_no_longer_fits(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    a = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    has = staff_of(h, "2026-03-03", a["id"])["staff"][0]                 # whoever got it
    other = "Mia" if has == "Hana" else "Hana"
    out = chat(h, monkeypatch, f"{has} is now a dentist", edit(staff_words=has, new_staff_role="dentist",
                                                               role_change="replace"))
    assert out["status"] == "ready", out
    emails = {"Hana": HANA, "Mia": MIA}
    assert out["words"] == (f"{has}'s role: hygienist -> dentist. Changes: Tue 3 Mar 13:00 cleaning (Chair 1): "
                            f"{other} instead of {has}. Emails: " + "; ".join(
                                f"{n} <{emails[n]}> (shift update)" for n in sorted((has, other))) + ".")
    assert staff_of(h, "2026-03-03", a["id"])["staff"] == [has]          # nothing until Confirm
    r = confirm(h, out)
    assert r.status_code == 201, r.text
    for j in r.json()["job_ids"]:
        wait_job(h, j)
    assert staff_of(h, "2026-03-03", a["id"])["staff"] == [other]
    assert person(h, has)["skills"] == ["dentist"]
    # also does exams: a role on top moves nothing
    out = chat(h, monkeypatch, f"{other} also does exams", edit(staff_words=other, new_staff_role="exams",
                                                                 role_change="add"))
    assert out["words"] == (f"{other}'s role: hygienist -> hygienist, exams (exams: a new role, no rule mentions it "
                            "yet). Nobody's work changes. Nobody is emailed.")


def test_a_role_nobody_else_can_cover_is_refused_with_why(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", BEN, "Ben Test", room=1)     # both hygienists busy
    out = chat(h, monkeypatch, "Mia is now a dentist", edit(staff_words="Mia", new_staff_role="dentist",
                                                            role_change="replace"))
    assert out["status"] == "cant", out
    assert "Mia's role can't change yet: " in out["words"] and "Every cleaning needs 1 hygienist" in out["words"]
    assert "Change who does that work first (or a rule), then ask again." in out["words"]
    assert person(h, "Mia")["skills"] == ["hygienist"]


def test_a_change_made_meanwhile_is_not_overwritten(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    out = chat(h, monkeypatch, f"Hana's new email is {NEW}", edit(staff_words="Hana", new_staff_email=NEW))
    client.patch(f"/app/v1/staff/{person(h, 'Hana')['id']}", headers=h, json={"name": "Hana B"})
    settled(h)
    r = confirm(h, out)
    assert r.status_code == 409 and r.json()["error"] == "changed", r.text
    assert person(h, "Hana B")["email"] == HANA
