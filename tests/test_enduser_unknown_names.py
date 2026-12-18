"""A name the business doesn't have, in any request, is offered to be added first ("Add Zara as a new staff
member", "Add Chair 3 as a new chair"); the request is then worked out as if it existed, and on YES both happen.
Answers to Cognex's questions never change what was asked for (the request is read again as a whole, as the same
kind). Through the thread; the model is faked, the rest is the real code. Fake Google Calendar; customers use only
the owner's +test addresses."""
from app.main import app  # noqa: F401  (loads the app first)
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, blocks, cal, model_says  # noqa: F401
from test_enduser_chat import says
from test_enduser_place import BEN, clinic
from test_enduser_thread import before_the_week, book, client, send  # noqa: F401

ADD_ZARA = "1) Add Zara as a new staff member"


def answer_zara(h, monkeypatch, raw):
    """Add her (1), as a hygienist (2 of dentist, hygienist), with no email (1): each answer reads the request again,
    as the same kind."""
    for reply in ("1", "2", "1"):
        m, req = send(h, monkeypatch, reply, raw)
    return m, req


def staff_names(h):
    return [s["name"] for s in client.get("/app/v1/staff", headers=h).json()["staff"]]


def test_someone_sick_who_isnt_on_the_staff(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    raw = says(kind="absence", unavailable_words="Zara", from_day="2026-03-03", to_day="2026-03-03")
    m, _ = send(h, monkeypatch, "Zara is sick on Tuesday", raw)
    assert m["text"].startswith("What is Zara? Nobody on your staff and nothing you have is called that.\n"
                                + ADD_ZARA + "\n2) Add Zara as something you have"), m
    m, req = answer_zara(h, monkeypatch, raw)
    assert req["status"] == "ready" and m["text"].startswith(
        "Add Zara to your staff: hygienist; no email: they get no calendar invites. Zara is out Tuesday 3 Mar."), m
    assert "Zara" not in staff_names(h)                                   # nothing before YES
    m, _ = send(h, monkeypatch, "YES")
    assert m["text"].startswith("Done. Add Zara to your staff") and m["text"].count("Add Zara") == 1, m
    assert "Zara" in staff_names(h)
    assert [a["name"] for a in client.get("/app/v1/absences", headers=h).json()["absences"]] == ["Zara"]


def test_something_closed_that_the_business_doesnt_have(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch, chairs=2)
    raw = says(kind="absence", unavailable_words="Chair 3", from_day="2026-03-04", to_day="2026-03-04")
    m, _ = send(h, monkeypatch, "Chair 3 is closed on Wednesday", raw)
    assert m["text"] == "Which chair? You have no Chair 3.\n1) Add Chair 3 as a new chair\n2) Chair 1\n3) Chair 2", m
    m, req = send(h, monkeypatch, "1", raw)
    assert req["status"] == "ready" and m["text"].startswith(
        "Add Chair 3 (chair, Downtown). Chair 3 is unavailable Wednesday 4 Mar."), m
    m, _ = send(h, monkeypatch, "YES")
    assert m["text"].startswith("Done.") and m["text"].count("Add Chair 3") == 1, m
    assert "Chair 3" in [r["name"] for r in client.get("/app/v1/rooms", headers=h).json()["rooms"]]
    assert [a["name"] for a in client.get("/app/v1/absences", headers=h).json()["absences"]] == ["Chair 3"]
    # "one of the chairs" is not a new chair: only a name (a number, a capital) is
    m, _ = send(h, monkeypatch, "one of the chairs is closed Thursday",
                says(kind="absence", unavailable_words="one of the chairs", from_day="2026-03-05", to_day="2026-03-05"))
    assert m["text"].startswith("Which chair?\n1) Chair 1"), m


def test_a_rule_about_someone_who_isnt_on_the_staff(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    who = {"question": "Who is Zara? No one in the list has that name.", "options": ["lee", "hana"]}
    m, _ = send(h, monkeypatch, "Zara never works Fridays", says(kind="rule"), blocks(questions=[who]))
    assert m["text"] == "Who is Zara? Nobody on your staff has that name.\n" + ADD_ZARA + "\n2) Dr. Lee\n3) Hana", m
    zara = {"rule": "available", "person": "zara", "days": ["MO", "TU", "WE", "TH", "SA", "SU"],
            "quote": "Zara never works Fridays"}
    send(h, monkeypatch, "1", says(kind="rule"))
    send(h, monkeypatch, "2", says(kind="rule"))
    m, req = send(h, monkeypatch, "1", says(kind="rule"), blocks(zara))     # the rule, read with Zara on the staff
    assert req["status"] == "ready" and m["text"].startswith(
        "Add Zara to your staff: hygienist; no email: they get no calendar invites. Add the rule \"Zara works only "
        "Mon, Tue, Wed, Thu, Sat, Sun\"."), m
    m, _ = send(h, monkeypatch, "YES")
    assert m["text"].startswith("Done."), m
    assert "Zara" in staff_names(h)
    assert any(r["words"] == "Zara works only Mon, Tue, Wed, Thu, Sat, Sun"
               for r in client.get("/app/v1/rules", headers=h).json()["rules"])


def test_a_new_service_done_by_someone_who_isnt_on_the_staff(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    raw = says(kind="setup", setup_op="add_service", service_name="whitening", service_minutes=60,
               service_days=["MO", "TU", "WE", "TH", "FR"], service_from="09:00", service_to="12:00",
               service_rooms_words="Chair 1", service_role="Zara")
    m, _ = send(h, monkeypatch, "we now offer whitening, 60 minutes, weekdays 9 to 12, in Chair 1, done by Zara", raw)
    assert m["text"].startswith("Who is Zara? Nobody on your staff has that name.\n" + ADD_ZARA +
                                "\n2) zara is a role"), m
    m, req = answer_zara(h, monkeypatch, raw)
    assert req["status"] == "ready" and m["text"] == (
        "Add Zara to your staff: hygienist; no email: they get no calendar invites. Add a new service: whitening, "
        "bookable Mon-Fri 09:00-12:00, 60 min, in Chair 1, done by a hygienist (Zara's role). Nobody is emailed."), m
    m, _ = send(h, monkeypatch, "YES")
    assert m["text"].startswith("Done.") and "Zara" in staff_names(h), m
    hours = client.get("/app/v1/hours", headers=h).json()["slots"]
    assert any(x["type"] == "whitening" for x in hours), hours
    # someone on the staff: what they do ("done by Hana": a hygienist), nothing asked
    m, req = send(h, monkeypatch, "we now offer polishing, 30 minutes, weekdays 9 to 12, in Chair 1, done by Hana",
                  {**raw, "service_name": "polishing", "service_minutes": 30, "service_role": "Hana"})
    assert req["status"] == "ready" and "done by a hygienist (Hana's role)" in m["text"], m


def test_an_unknown_customer_cant_be_moved_or_cancelled_and_says_why(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", BEN, "Ben Test")
    m, _ = send(h, monkeypatch, "cancel Maria Lopez's cleaning on Tuesday",
                says(kind="cancel", customer_words="Maria Lopez"))
    assert m["text"].startswith("Who is Maria Lopez? No customer of yours has that name, so nothing of theirs is "
                                "booked to cancel.\n1) Ben Test"), m
