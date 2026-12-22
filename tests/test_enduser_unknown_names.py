"""Names the business doesn't have: a customer that isn't one can't be moved or cancelled (and says why); the
words the owner reads are plain. New staff, resources and services in a message are the plan's (tests/
test_enduser_plan.py). Through the thread; the model is faked, the rest is the real code. Fake Google Calendar;
customers use only the owner's +test addresses."""
from app.main import app  # noqa: F401  (loads the app first)
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, blocks, cal, model_says  # noqa: F401
from app.enduser import chat as C
from test_enduser_chat import says
from test_enduser_place import BEN, clinic
from test_enduser_thread import before_the_week, book, client, send  # noqa: F401

OPTIONS = ""                     # one plain question, never a list to pick from (a number still works)


def staff_names(h):
    return [s["name"] for s in client.get("/app/v1/staff", headers=h).json()["staff"]]


def test_an_unknown_customer_cant_be_moved_or_cancelled_and_says_why(fake, cal, monkeypatch):  # noqa: F811
    """Nobody of that name: nothing of theirs to cancel, said at once; "she's Ben Test" (read by the model with the
    conversation) is that customer."""
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", BEN, "Ben Test")
    m, _ = send(h, monkeypatch, "cancel Maria Lopez's cleaning on Tuesday",
                says(kind="cancel", customer_words="Maria Lopez"))
    assert m["text"] == "No customer of yours is called Maria Lopez, so nothing of theirs is booked to cancel.", m
    m, req = send(h, monkeypatch, "she's Ben Test", says(kind="cancel", customer_words="Ben Test", continues=True))
    assert req["status"] == "ready" and "Ben Test" in m["text"], m


def test_cancelling_the_only_booking_of_a_week_and_booking_again(fake, cal, monkeypatch):  # noqa: F811
    """A business with bookable hours only: the week's one booking cancelled leaves the week with no slot (not an
    error), and the next booking goes into it."""
    from test_enduser_m2 import publish
    token, _ = sign_in(fake)
    h = auth(token)
    client.patch("/app/v1/business", headers=h, json={"name": "Test Driving School", "time_zone": "America/New_York"})
    client.post("/app/v1/staff", headers=h, json={"name": "Maria", "skills": ["instructor"],
                                                   "email": "mpakaobed90+test21@gmail.com"})
    car = client.post("/app/v1/rooms", headers=h, json={"name": "Car 1", "type": "car", "location": "School"}).json()
    assert client.put("/app/v1/hours", headers=h, json={"slots": [
        {"type": "lesson", "kind": "bookable", "room_ids": [car["id"]], "days": ["MO", "TU", "WE", "TH", "FR"],
         "from": "08:00", "to": "19:00", "length_minutes": 60}]}).status_code == 200
    assert client.post("/app/v1/appointments", headers=h, json={
        "type": "lesson", "start": "2026-03-03T08:00", "end": "2026-03-03T09:00", "room_id": car["id"],
        "customers": [{"email": BEN, "name": "Ben Test"}]}).status_code == 201
    b = client.post("/app/v1/schedule/build", headers=h, json={"from": WEEK[0], "to": WEEK[1]}).json()
    assert publish(h, b["schedule_id"])["status"] == "done"
    m, req = send(h, monkeypatch, "cancel Ben Test's lesson on Tuesday", says(kind="cancel", customer_words="Ben Test"))
    assert req["status"] == "ready", m
    m, _ = send(h, monkeypatch, "YES")
    assert m["text"].startswith("Done. Cancel Ben Test's lesson"), m
    m, req = send(h, monkeypatch, "book Ben Test with Maria on Wednesday morning",
                  says(type="lesson", customer="c1", customer_words="Ben Test", staff="maria", staff_words="Maria",
                       from_day="2026-03-04", to_day="2026-03-04", day_part="morning"))
    assert req["status"] == "ready" and "Lesson with Maria, Wed 4 Mar 08:00" in m["text"], m
    m, _ = send(h, monkeypatch, "YES")
    assert m["text"].startswith("Done."), m


def test_what_the_owner_sees_has_no_internal_terms():
    from app.enduser import chat_api as CA
    assert CA.plain("Rules r1, r4 set different limits (r1, r4): the smallest counts") == \
        "Your rules set different limits: the smallest counts"
    assert CA.plain("Prefer that Hana works mornings (weight 10)") == "Prefer that Hana works mornings"
    assert CA._why("There is no 'advanced lesson' slot type, and no rule block can limit it. Lisa has the skill.") == \
        "there is no advanced lesson type"
    assert CA._staff_brief([{"op": "add_staff", "name": n, "skills": [r]} for n, r in
                            (("Tom", "dentist"), ("Lisa", "hygienist"), ("Sarah", "hygienist"))]) == \
        "Add Tom (dentist), Lisa and Sarah (hygienists)."


def test_rules_that_cant_apply_are_one_short_line_and_the_others_are_said_to_be_in_place():
    """"Can't apply 2 rules: there are no advanced lessons or cars here": the reasons merged, no quotes, never cut
    with "..."; the rules the owner has already are said in one sentence."""
    from app.enduser import chat_api as CA
    cant = [{"quote": "Only Lisa and Sarah are qualified for advanced lessons",
             "why": CA._why("There is no 'advanced lesson' type here, and no way to limit one kind of lesson.")},
            {"quote": "Car 3 is only for Tom", "why": CA._why("there are no cars here")}]
    assert CA.cant_line(cant) == "Can't apply 2 rules: there are no advanced lessons or cars here."
    assert CA.cant_line(cant[:1]) == "Can't apply a rule: there are no advanced lessons here."
    ops = [{"op": "rules", "rules_was": [{"id": "r1"}], "rules": [{"id": "r1"}, {"id": "r2"}, {"id": "r3"}],
            "words": [], "cant": cant, "already": 2}]
    out = CA.summary(ops, [], ["Tom is out Monday 2 Mar. Maria covers Tom's 3 lessons."], "absence")
    assert out == ("Add 2 rules. Your other rules are already in place. Tom is out Monday 2 Mar. Maria covers "
                   "Tom's 3 lessons. Can't apply 2 rules: there are no advanced lessons or cars here."), out
    long = ["Tom is out Monday 2 Mar. " + " ".join(f"Maria covers Tom's lesson number {k}." for k in range(12))]
    out = CA.summary(ops, [], long, "absence")
    assert "…" not in out and "..." not in out and out.endswith("there are no advanced lessons or cars here."), out
    assert '"' not in out, out
