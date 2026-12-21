"""A name the business doesn't have, in any request, is asked about (all such names in one question: new staff, a
customer, a room/car/machine, or one the business has under another name), answered in words or by number; the
request is then worked out as if a new one existed, and on YES both happen.
Answers to Cognex's questions never change what was asked for (the request is read again as a whole, as the same
kind). Through the thread; the model is faked, the rest is the real code. Fake Google Calendar; customers use only
the owner's +test addresses."""
from app.main import app  # noqa: F401  (loads the app first)
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, blocks, cal, model_says  # noqa: F401
from app.enduser import chat as C
from test_enduser_chat import says
from test_enduser_place import BEN, clinic
from test_enduser_thread import before_the_week, book, client, send  # noqa: F401

OPTIONS = ""                     # one plain question, never a list to pick from (a number still works)


def ask(*names, guess="staff", kind=""):
    x = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    be = "is" if len(names) == 1 else "are"
    if guess == "customer":
        return f"{x} {be}n't one of your customers yet. Add them as a new customer?"
    if guess == "resource":
        return f"{x} {be}n't in your list yet. Add it as a new {kind}?"
    return f"{x} {be}n't on your staff yet. Add them as new staff?"


def answer_zara(h, monkeypatch, raw):
    """Answered in words: new staff, a hygienist, no email; each answer reads the request again, as the same kind."""
    for reply in ("new staff", "hygienist", "no email"):
        m, req = send(h, monkeypatch, reply, {**raw, "continues": True}, raw)
    return m, req


def staff_names(h):
    return [s["name"] for s in client.get("/app/v1/staff", headers=h).json()["staff"]]


def test_someone_sick_who_isnt_on_the_staff(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    raw = says(kind="absence", unavailable_words="Zara", from_day="2026-03-03", to_day="2026-03-03")
    m, _ = send(h, monkeypatch, "Zara is sick on Tuesday", raw)
    assert m["text"] == ask("Zara") + OPTIONS, m
    m, req = answer_zara(h, monkeypatch, raw)
    assert req["status"] == "ready" and m["text"] == (
        "Add Zara (hygienist). Zara is out Tuesday 3 Mar. Zara has no work then. Nobody is emailed. YES?"), m
    assert req["words"].startswith(
        "Add Zara to your staff: hygienist; no email: they get no calendar invites. Zara is out Tuesday 3 Mar."), req
    assert "Zara" not in staff_names(h)                                   # nothing before YES
    m, _ = send(h, monkeypatch, "YES")
    assert m["text"].startswith("Done. Add Zara (hygienist).") and m["text"].count("Add Zara") == 1, m
    assert "Zara" in staff_names(h)
    assert [a["name"] for a in client.get("/app/v1/absences", headers=h).json()["absences"]] == ["Zara"]


def test_something_closed_that_the_business_doesnt_have(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch, chairs=2)
    raw = says(kind="absence", unavailable_words="Chair 3", from_day="2026-03-04", to_day="2026-03-04")
    m, _ = send(h, monkeypatch, "Chair 3 is closed on Wednesday", raw)
    assert m["text"] == ask("Chair 3", guess="resource", kind="chair") + OPTIONS, m
    m, req = send(h, monkeypatch, "it's a chair", {**raw, "continues": True}, raw)
    assert req["status"] == "ready" and m["text"].startswith(
        "Add Chair 3 (chair, Downtown). Chair 3 is unavailable Wednesday 4 Mar."), m
    m, _ = send(h, monkeypatch, "YES")
    assert m["text"].startswith("Done.") and m["text"].count("Add Chair 3") == 1, m
    assert "Chair 3" in [r["name"] for r in client.get("/app/v1/rooms", headers=h).json()["rooms"]]
    assert [a["name"] for a in client.get("/app/v1/absences", headers=h).json()["absences"]] == ["Chair 3"]
    # "one of the chairs" is not a new chair: only a name (a number, a capital) is
    m, _ = send(h, monkeypatch, "one of the chairs is closed Thursday",
                says(kind="absence", unavailable_words="one of the chairs", from_day="2026-03-05", to_day="2026-03-05"))
    assert m["text"] == "Which chair: Chair 1, Chair 2 or Chair 3?", m


def test_a_rule_about_someone_who_isnt_on_the_staff(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    who = {"question": "Who is Zara? No one in the list has that name.", "options": ["lee", "hana"]}
    m, _ = send(h, monkeypatch, "Zara never works Fridays", says(kind="rule"), blocks(questions=[who]))
    assert m["text"] == ask("Zara") + OPTIONS, m
    zara = {"rule": "available", "person": "zara", "days": ["MO", "TU", "WE", "TH", "SA", "SU"],
            "quote": "Zara never works Fridays"}
    send(h, monkeypatch, "new staff", says(kind="rule", continues=True), says(kind="rule"))
    m, _ = send(h, monkeypatch, "hygienist", says(kind="rule", continues=True), says(kind="rule"))
    assert m["text"].startswith("What is Zara's email address?") and "\n" not in m["text"], m
    m, req = send(h, monkeypatch, "no email", says(kind="rule", continues=True), says(kind="rule"), blocks(zara))     # the rule, read with Zara on the staff
    assert req["status"] == "ready" and req["words"].startswith(
        "Add Zara to your staff: hygienist; no email: they get no calendar invites. Add the rule \"Zara works only "
        "Mon, Tue, Wed, Thu, Sat, Sun\"."), m
    assert m["text"] == 'Add Zara (hygienist). Add the rule "Zara works only Mon, Tue, Wed, Thu, Sat, Sun". ' \
        "Nobody is emailed. YES?", m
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
    assert m["text"] == "I don't know Zara. Is Zara new staff, a role, or someone you have under another name?", m
    m, req = answer_zara(h, monkeypatch, raw)
    assert req["status"] == "ready" and m["text"] == (
        "Add Zara (hygienist). Add a new service: whitening, "
        "bookable Mon-Fri 09:00-12:00, 60 min, in Chair 1, done by a hygienist (Zara's role). Nobody is emailed. YES?"), m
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
    assert m["text"] == ask("Maria Lopez", guess="customer") + OPTIONS, m
    m, req = send(h, monkeypatch, "she's Ben Test", says(kind="cancel", customer_words="Maria Lopez", continues=True),
                  says(kind="cancel", customer_words="Maria Lopez"))     # someone they have under another name
    assert req["status"] == "ready" and "Ben Test" in m["text"], m
    send(h, monkeypatch, "NO")
    m, _ = send(h, monkeypatch, "cancel Lisa Lopez's cleaning on Tuesday", says(kind="cancel", customer_words="Lisa Lopez"))
    assert m["text"] == ask("Lisa Lopez", guess="customer") + OPTIONS, m
    m, _ = send(h, monkeypatch, "a customer", says(kind="cancel", customer_words="Lisa Lopez", continues=True),
                says(kind="cancel", customer_words="Lisa Lopez"))
    assert m["text"] == "No customer of yours is called Lisa Lopez, so nothing of theirs is booked to cancel.", m


def test_every_name_it_doesnt_know_is_asked_together_and_answered_in_words(fake, cal, monkeypatch):  # noqa: F811
    """A sick day with rules naming three more people nobody has: one question for all four, answered in words
    ("Tom, Lisa and Sarah are new hygienists, no emails. Mia is Hana"); the new people are added for the request,
    the rules are read with them and with Mia written as Hana, and the absence goes ahead."""
    from app.scheduling import translate as T
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    rules = "Only Lisa and Sarah do cleanings.\nMia never works after 17:00."
    raw = says(kind="absence", unavailable_words="Tom", from_day="2026-03-03", to_day="2026-03-03",
               also_rules=rules, unknown_names=["Tom", "Lisa", "Sarah", "Mia"])
    m, req = send(h, monkeypatch, f"Tom is sick on Tuesday. Rules to respect: {rules}", raw)
    assert req["status"] == "needs_answers" and m["text"] == ask("Tom", "Lisa", "Sarah", "Mia"), m
    assert m["buttons"] == [{"label": "Yes", "reply": "YES"}, {"label": "No", "reply": "NO"}] and m["open"], m   # YES, or words
    read = []
    queue = [{**raw, "continues": True}, raw, blocks({"rule": "available", "person": "hana", "to": "17:00",
                                                       "quote": "Hana never works after 17:00"})]

    def model(system, messages, schema, timeout):
        read.append(messages[-1]["content"])
        return queue.pop(0)
    monkeypatch.setattr(T, "ask_claude", model)
    r = client.post("/app/v1/thread", headers=h,
                    json={"text": "Tom, Lisa and Sarah are new hygienists, no emails. Mia is Hana"}).json()
    m, req = r["messages"][-1], r["request"]
    assert req["status"] == "ready" and req["kind"] == "absence", m
    for who in ("Tom", "Lisa", "Sarah"):
        assert f"Add {who} to your staff: hygienist; no email: they get no calendar invites." in req["words"], req
    assert m["text"].startswith("Add Tom, Lisa and Sarah (hygienists). "), m
    assert "Add Mia" not in m["text"] and "Tom is out Tuesday 3 Mar." in m["text"], m
    assert "Hana never works after 17:00." in read[-1] and "Mia never" not in read[-1], read[-1]   # Mia is Hana
    assert "lisa" in read[-1] and "sarah" in read[-1]                    # the rules are read with the new people
    assert not {"Tom", "Lisa", "Sarah"} & set(staff_names(h))            # nothing before YES
    m, _ = send(h, monkeypatch, "YES")
    assert m["text"].startswith("Done."), m
    assert {"Tom", "Lisa", "Sarah"} <= set(staff_names(h)) and "Mia" not in staff_names(h)
    assert [a["name"] for a in client.get("/app/v1/absences", headers=h).json()["absences"]] == ["Tom"]


def test_only_the_names_still_unsettled_are_asked_again(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    raw = says(kind="absence", unavailable_words="Tom", from_day="2026-03-03", to_day="2026-03-03",
               also_rules="Mia never works after 17:00.", unknown_names=["Tom", "Mia"])
    m, _ = send(h, monkeypatch, "Tom is sick on Tuesday. Rules to respect: Mia never works after 17:00.", raw)
    assert m["text"] == ask("Tom", "Mia"), m
    m, req = send(h, monkeypatch, "Tom is a hygienist", {**raw, "continues": True}, raw)
    assert m["text"] == ask("Mia") + OPTIONS, m                          # Tom is settled; Mia is asked alone
    m, req = send(h, monkeypatch, "someone I have under another name", {**raw, "continues": True}, raw)
    assert m["text"] == "Which one is Mia: Dr. Lee, Hana or Chair 1?", m
    m, req = send(h, monkeypatch, "Hana", {**raw, "continues": True}, raw)
    assert m["text"].startswith("What is Tom's email address?"), m
    m, req = send(h, monkeypatch, "no email", {**raw, "continues": True}, raw,
                  blocks({"rule": "available", "person": "hana", "to": "17:00", "quote": "Hana never works after 17:00"}))
    assert req["status"] == "ready" and m["text"].startswith("Add Tom (hygienist)."), m
    assert 'Add the rule "Hana works only' in m["text"], m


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


def test_a_change_for_someone_it_doesnt_know_asks_who_they_are(fake, cal, monkeypatch):  # noqa: F811
    """"Zed's new email is ..." read as a setup with no name: the one question about Zed, then what was meant."""
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    raw = says(kind="setup", new_staff_email="mpakaobed90+test31@gmail.com", unknown_names=["Zed"])
    m, req = send(h, monkeypatch, "Zed's new email is mpakaobed90+test31@gmail.com", raw)
    assert m["text"] == ask("Zed"), m
    m, req = send(h, monkeypatch, "a new hygienist", {**raw, "continues": True}, raw)
    assert req["status"] == "ready" and m["text"].startswith("Add Zed (hygienist)."), m
    assert req["words"].startswith("Add Zed to your staff: hygienist; email mpakaobed90+test31@gmail.com"), req
    edit = says(kind="setup", setup_op="edit_staff", new_staff_email="mpakaobed90+test31@gmail.com",
                unknown_names=["Zed"])                   # read as an edit naming nobody: still the question about Zed
    from test_enduser_chat_several import client
    assert client.delete("/app/v1/thread", headers=h).status_code in (200, 204)   # a fresh conversation
    m, req = send(h, monkeypatch, "Zed's new email is mpakaobed90+test31@gmail.com", edit)
    assert m["text"] == ask("Zed"), m


def test_yes_adds_them_all_and_their_details_are_asked_together(fake, cal, monkeypatch):  # noqa: F811
    """"Add them as new staff?" YES, then one question for what they do and one for their emails, for all of them."""
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    raw = says(kind="absence", unavailable_words="Tom", from_day="2026-03-03", to_day="2026-03-03",
               also_rules="Lisa and Sarah never work together.", unknown_names=["Tom", "Lisa", "Sarah"])
    m, _ = send(h, monkeypatch, "Tom is sick on Tuesday. Rules to respect: Lisa and Sarah never work together.", raw)
    assert m["text"] == ask("Tom", "Lisa", "Sarah"), m
    m, _ = send(h, monkeypatch, "YES", raw)                              # no list, no model needed: YES answers it
    assert m["text"] == "What do Tom, Lisa and Sarah do: dentist or hygienist?", m
    m, _ = send(h, monkeypatch, "hygienists", {**raw, "continues": True}, raw)
    assert m["text"].startswith("What are the email addresses of Tom, Lisa and Sarah?"), m
    m, req = send(h, monkeypatch, "none", {**raw, "continues": True}, raw,
                  blocks({"rule": "never_together", "people": ["lisa", "sarah"], "quote": "Lisa and Sarah never work together"}))
    assert req["status"] == "ready", m
    for who in ("Tom", "Lisa", "Sarah"):
        assert f"Add {who} to your staff: hygienist; no email" in req["words"], req
    assert m["text"].startswith("Add Tom, Lisa and Sarah (hygienists). ") and "Tom is out Tuesday 3 Mar." in m["text"], m


def test_the_owners_own_words_for_what_each_one_does_are_understood(fake, cal, monkeypatch):  # noqa: F811
    """The owner's words, as typed: "tom is dentist , but lisa , sarah and mia are hygienist". The model reads what
    each one is (`people`); Cognex asks nothing more about it, only the emails."""
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    names = ["Tom", "Lisa", "Sarah", "Mia"]
    raw = says(kind="absence", unavailable_words="Tom", from_day="2026-03-03", to_day="2026-03-03",
               also_rules="Lisa and Sarah never work together.", unknown_names=names)
    send(h, monkeypatch, "Tom is sick on Tuesday. Rules to respect: Lisa and Sarah never work together.", raw)
    m, _ = send(h, monkeypatch, "YES", raw)
    assert m["text"].startswith("What do Tom, Lisa, Sarah and Mia do"), m
    person = lambda n, role: {"name": n, "is": "new_staff", "role": role, "email": "", "no_email": False,  # noqa: E731
                              "same_as": "", "resource_type": ""}
    read = {**raw, "people": [person("Tom", "dentist")] + [person(n, "hygienist") for n in names[1:]]}
    m, _ = send(h, monkeypatch, "tom is dentist , but lisa , sarah and mia are hygienist", {**read, "continues": True},
                read)
    assert m["text"].startswith("What are the email addresses of Tom, Lisa, Sarah and Mia?"), m
    m, req = send(h, monkeypatch, "none", {**read, "continues": True}, read,
                  blocks({"rule": "never_together", "people": ["lisa", "sarah"], "quote": "Lisa and Sarah never work together"}))
    assert req["status"] == "ready", m
    assert m["text"].startswith("Add Tom (dentist), " + C._and(names[1:]) + " (hygienists). "), m   # grouped
    assert "Add Tom to your staff: dentist; no email" in req["words"], req
    for who in names[1:]:
        assert f"Add {who} to your staff: hygienist; no email" in req["words"], req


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
