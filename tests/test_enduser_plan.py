"""One message, one complete plan (plan.py, the owner's rule "like Lovable's chat"): the model reads the whole
conversation and returns everything new it mentions (staff, resources, services, a customer) and what to do; the code
only checks the plan (every id real, every email typed by the owner, every date from the list, every new thing
complete) and asks only what is truly missing; one YES creates it all and does the request. Through the thread; the
model is faked with the plan it returns, the rest is the real code. Fake Google Calendar; only the owner's +test
addresses."""
from app.main import app  # noqa: F401  (loads the app first)
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, blocks, cal, model_says  # noqa: F401
from test_enduser_place import clinic
from test_enduser_thread import appts, before_the_week, client, send  # noqa: F401

NORA, DANIEL = "mpakaobed90+test36@gmail.com", "mpakaobed90+test37@gmail.com"
WHITENING = ("We now offer teeth whitening, 60 minutes, weekdays 9 to 12, in Chair 3, done by a hygienist. Chair 3 is "
             f"a new chair in Downtown. Nora just joined as a hygienist, her email is {NORA}. Book Daniel Price for a "
             f"whitening with Nora on Thursday morning, his email is {DANIEL}.")


def plan(**kw):
    """The model's plan: every field, empty unless given."""
    out = {"continues": False, "kind": "other", "new_staff": [], "new_resources": [], "new_services": [], "changes": [],
           "rules": "", "customer": "", "new_customer_name": "", "new_customer_email": "", "appointment": "",
           "type": "", "staff": "", "same_as_last": False, "away": "", "from_day": "", "to_day": "",
           "day_part": "any", "earliest_time": "", "latest_time": "", "missing": [], "cant": ""}
    out.update(kw)
    return out


def staff(name, roles=(), email="", no_email=False):
    return {"name": name, "roles": list(roles), "email": email, "no_email": no_email}


def whitening_plan():
    return plan(kind="add", new_staff=[staff("Nora", ["hygienist"], NORA)],
                new_resources=[{"name": "Chair 3", "type": "chair", "location": "Downtown"}],
                new_services=[{"name": "whitening", "minutes": 60, "days": "MO TU WE TH FR", "from": "09:00",
                               "to": "12:00", "rooms": ["Chair 3"], "any_room": False, "roles": ["hygienist"],
                               "anyone": False}],
                customer="new", new_customer_name="Daniel Price", new_customer_email=DANIEL, type="whitening",
                staff="Nora", from_day="2026-03-05", to_day="2026-03-05", day_part="morning")


def test_the_whitening_message_is_one_plan_and_one_yes_does_it_all(fake, cal, monkeypatch):  # noqa: F811
    """A new service in a new chair, a new hygienist and a booking with her, in one message: nothing is asked (the
    message says it all), one preview, and YES creates the chair, the service, Nora, and books Daniel with Nora on
    Thursday morning in Chair 3: Daniel gets the invite, Nora her shift."""
    h, _, rooms = clinic(fake, cal, monkeypatch)
    m, req = send(h, monkeypatch, WHITENING, whitening_plan())
    assert req["status"] == "ready" and req["kind"] == "add", (m, req)
    print("PREVIEW:", m["text"])
    print("DETAILS:", req["words"])
    assert m["text"].endswith(" YES?") and len(m["text"]) <= 320, m
    for part in ("Add Nora (hygienist).", "Chair 3", "whitening", "Daniel Price", "Thu 5 Mar 09:00", "2 people are emailed"):
        assert part in m["text"] or part in req["words"], (part, m["text"], req["words"])
    assert [r["name"] for r in client.get("/app/v1/rooms", headers=h).json()["rooms"]] == ["Chair 1"]   # nothing yet
    cal.sent.clear()
    m, req = send(h, monkeypatch, "YES")
    print("DONE:", m["text"])
    assert m["text"].startswith("Done."), m
    rooms = {r["name"]: r for r in client.get("/app/v1/rooms", headers=h).json()["rooms"]}
    assert rooms["Chair 3"]["type"] == "chair" and rooms["Chair 3"]["location"] == "Downtown", rooms
    nora = next(s for s in client.get("/app/v1/staff", headers=h).json()["staff"] if s["name"] == "Nora")
    assert nora["skills"] == ["hygienist"] and nora["email"] == NORA, nora
    slots = client.get("/app/v1/hours", headers=h).json()["slots"]
    w = next(x for x in slots if x["type"] == "whitening")
    assert (w["days"], w["from"], w["to"], w["length_minutes"], w["room_ids"]) == (
        ["MO", "TU", "WE", "TH", "FR"], "09:00", "12:00", 60, [rooms["Chair 3"]["id"]]), w
    assert "Every whitening needs 1 hygienist" in [r["words"] for r in client.get("/app/v1/rules", headers=h).json()["rules"]]
    fut = client.get("/app/v1/future", headers=h).json()                # the booked week follows the new rules
    assert all(w["up_to_date"] for w in fut["weeks"]), fut
    got = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-05", "to": "2026-03-05"}).json()
    [dan] = [a for a in got["appointments"] if a["customers"][0]["email"] == DANIEL]
    assert (dan["type"], dan["start"], dan["staff"], dan["room_id"]) == (
        "whitening", "2026-03-05T09:00", ["Nora"], rooms["Chair 3"]["id"]), dan
    told = {(kind, summary.split(" ·")[0], tuple(sorted(a["email"] for a in (body or {}).get("attendees", []))))
            for kind, summary, send_, body in cal.sent if send_ == "all"}
    assert any(DANIEL in x[2] for x in told) and any(NORA in x[2] for x in told), told
    assert all(set(x[2]) <= {DANIEL, NORA} for x in told), told          # nobody else is emailed


def test_only_what_is_truly_missing_is_asked_and_the_answer_is_read_with_the_conversation(fake, cal, monkeypatch):  # noqa: F811
    """The same message without Nora's email: the one question is her email (never the chair, the service or
    anything the message says); the answer, read with the conversation, completes the very same plan."""
    h, _, rooms = clinic(fake, cal, monkeypatch)
    p = whitening_plan()
    p["new_staff"] = [staff("Nora", ["hygienist"])]
    m, req = send(h, monkeypatch, WHITENING.replace(f", her email is {NORA}", ""), p)
    assert req["status"] == "needs_answers" and [q["question"] for q in req["questions"]] == [
        "What is Nora's email address? Their shifts go to their own calendar; with no email they get no calendar "
        "invites."], req
    m, req = send(h, monkeypatch, f"it's {NORA}", {**whitening_plan(), "continues": True})
    assert req["status"] == "ready" and "Add Nora (hygienist)." in m["text"], m


def test_an_email_the_owner_never_typed_is_never_used(fake, cal, monkeypatch):  # noqa: F811
    h, _, rooms = clinic(fake, cal, monkeypatch)
    m, req = send(h, monkeypatch, WHITENING.replace(f", his email is {DANIEL}", ""), whitening_plan())
    assert req["status"] == "needs_answers" and [q["question"] for q in req["questions"]] == [
        "What is Daniel Price's email address? (The invite goes there.)"], req


def test_the_driving_school_conversation(fake, cal, monkeypatch):  # noqa: F811
    """Tom sick with rules naming people the school doesn't have: they are new staff (no yes/no step); what they do
    and their emails are asked together, each answer read with the conversation; then one preview and one YES."""
    h, _, rooms = clinic(fake, cal, monkeypatch, hygienists=(("Maria", "mpakaobed90+test21@gmail.com"),))
    first = ("Tom is sick all day tomorrow. Find cover for his lessons. Rules to respect: Lisa and Sarah must never "
             "be scheduled at the same time.")
    names = ["Tom", "Lisa", "Sarah"]
    p = plan(kind="absence", new_staff=[staff(n) for n in names], away="Tom", from_day="2026-03-02",
             to_day="2026-03-02", rules="Lisa and Sarah must never be scheduled at the same time.")
    m, req = send(h, monkeypatch, first, p)
    assert req["status"] == "needs_answers", req
    assert [q["question"] for q in req["questions"]] == [
        "What do Tom, Lisa and Sarah do?",
        "What are the email addresses of Tom, Lisa and Sarah? Shifts go to their own calendars; say \"none\" for no "
        "calendar invites."], req
    assert m["text"].startswith("What do Tom, Lisa and Sarah do"), m
    p2 = {**p, "continues": True, "new_staff": [staff("Tom", ["dentist"]), staff("Lisa", ["hygienist"]),
                                                 staff("Sarah", ["hygienist"])]}
    m, req = send(h, monkeypatch, "tom is dentist, but lisa and sarah are hygienist", p2)
    assert [q["question"] for q in req["questions"]] == [
        "What are the email addresses of Tom, Lisa and Sarah? Shifts go to their own calendars; say \"none\" for no "
        "calendar invites."], req                        # what they do is never asked again
    p3 = {**p2, "new_staff": [{**s, "no_email": True} for s in p2["new_staff"]]}
    m, req = send(h, monkeypatch, "none", p3,
                  blocks({"rule": "never_together", "people": ["lisa", "sarah"],
                          "quote": "Lisa and Sarah must never be scheduled at the same time"}))
    assert req["status"] == "ready", req
    assert m["text"].startswith("Add Tom (dentist), Lisa and Sarah (hygienists). Add the rule"), m
    m, req = send(h, monkeypatch, "YES")
    assert m["text"].startswith("Done."), m
    have = {s["name"]: s["skills"] for s in client.get("/app/v1/staff", headers=h).json()["staff"]}
    assert have["Tom"] == ["dentist"] and have["Lisa"] == have["Sarah"] == ["hygienist"], have


def test_a_new_request_while_one_waits_starts_over(fake, cal, monkeypatch):  # noqa: F811
    """continues false: the new message is its own plan; the one waiting is left."""
    h, _, rooms = clinic(fake, cal, monkeypatch)
    p = whitening_plan()
    p["new_staff"] = [staff("Nora", ["hygienist"])]
    send(h, monkeypatch, WHITENING.replace(f", her email is {NORA}", ""), p)
    m, req = send(h, monkeypatch, "add Jon as a hygienist, no email",
                  plan(kind="setup", new_staff=[staff("Jon", ["hygienist"], no_email=True)]))
    assert req["status"] == "ready" and req["kind"] == "setup" and "Jon" in m["text"] and "Nora" not in m["text"], m
