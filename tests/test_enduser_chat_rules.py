"""Phase F: rules in chat. A standing rule in plain English ("Hana doesn't work Tuesdays") goes through the rules
translator (its questions asked in the chat), and "cleanings are now done by dentists" replaces the service's own
"needs a <role>" rules. One preview: the rules added and removed in the rules screen's words, what that does to the
published weeks starting after today (booked weeks repaired and shown, staff told; the others rebuilt quietly) and
who is emailed; one Confirm saves exactly that. The model is faked; the rest is the real code. Fake Google Calendar;
staff and customers use only the owner's +test addresses."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app.enduser import place as P
from app.main import app
import chat_calls as CC
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, blocks, cal, model_says  # noqa: F401
from test_enduser_appts import wait_job
from test_enduser_chat import book, chat, confirm, says, staff_of, two_hygienists
from test_enduser_horizon import wait_apply
from test_enduser_place import ANNA, HANA, clinic

client = TestClient(app)


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))   # Sunday; the test week is next week


def rule():
    return says(kind="rule")


def rules(h):
    return [r["words"] for r in client.get("/app/v1/rules", headers=h).json()["rules"]]


def done(h, r):
    assert r.status_code == 201, r.text
    for j in r.json()["job_ids"]:
        wait_job(h, j)
    wait_apply(h)
    return r.json()


def test_a_service_is_now_done_by_another_role(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    a = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    before = staff_of(h, "2026-03-03", a["id"])
    out = chat(h, monkeypatch, "cleanings are now done by dentists",
               says(kind="setup", setup_op="edit_service", type="cleaning", service_role="dentists"))
    assert out["status"] == "ready" and out["kind"] == "setup", out
    assert out["words"].startswith('Remove the rule "Every cleaning needs 1 hygienist". Add the rule "Every cleaning '
                                   'needs 1 dentist". From the week of Mon 2 Mar (the week already running keeps its '
                                   'rules): changes: '), out
    assert "Dr. Lee" in out["words"]
    assert "Every cleaning needs 1 hygienist" in rules(h)                   # nothing until Confirm
    cal.sent.clear()
    r = done(h, confirm(h, out))
    now = rules(h)
    assert "Every cleaning needs 1 dentist" in now and "Every cleaning needs 1 hygienist" not in now, now
    after = staff_of(h, "2026-03-03", a["id"])
    assert after["start"] == "2026-03-03T13:00" and after["staff"] == ["Dr. Lee"], after
    assert all(w["up_to_date"] for w in client.get("/app/v1/future", headers=h).json()["weeks"])
    # the customer isn't emailed: their time and place are the same
    assert not any(ANNA in str(body) and send != "none" for _, body, send, _ in cal.sent)
    # asked again: nothing to change; "anyone" drops the rule
    same = chat(h, monkeypatch, "cleanings are done by dentists",
                says(kind="setup", setup_op="edit_service", type="cleaning", service_role="a dentist"))
    assert same["status"] == "cant" and same["words"] == "Nothing to change: cleaning is already done by a dentist.", same
    out = chat(h, monkeypatch, "anyone can do cleanings",
               says(kind="setup", setup_op="edit_service", type="cleaning", service_role="anyone"))
    assert out["words"].startswith('Remove the rule "Every cleaning needs 1 dentist". From the week of'), out


def test_a_rule_in_plain_english_moves_only_what_breaks_it(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    a = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    who = staff_of(h, "2026-03-03", a["id"])["staff"][0]
    other = "Mia" if who == "Hana" else "Hana"
    ref = staff[who]["ref"]
    out = chat(h, monkeypatch, f"{who} doesn't work Tuesdays", rule(),
               blocks({"rule": "available", "person": ref, "days": ["MO", "WE", "TH", "FR", "SA", "SU"],
                       "quote": f"{who} doesn't work Tuesdays"}))
    assert out["status"] == "ready", out
    assert out["words"].startswith(f'Add the rule "{who} works only Mon, Wed, Thu, Fri, Sat, Sun". From the week of '
                                   f'Mon 2 Mar (the week already running keeps its rules): changes: Tue 3 Mar 13:00 '
                                   f'cleaning (Chair 1): {other} instead of {who}. Emails: '), out
    assert out["words"].count("(shift update)") == 2, out
    r = done(h, confirm(h, out))
    assert staff_of(h, "2026-03-03", a["id"])["staff"] == [other]
    assert any(w.startswith(f"{who} works only") for w in rules(h))


def test_the_translators_questions_are_asked_in_the_chat(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    q = {"about": "the limit", "question": "How many Saturdays a month at most?", "options": ["1", "2"]}
    out = chat(h, monkeypatch, "limit Saturdays", rule(), blocks(questions=[q]))
    assert out["status"] == "needs_answers", out
    assert [(x["question"], x["options"]) for x in out["questions"]] == [(q["question"], q["options"])]
    seen = []

    def fake_model(system, messages, schema, timeout):
        seen.append(messages[-1]["content"])
        if len(seen) == 1:                           # the plan: the rule as it now stands, with the answer in it
            from plan_fake import plan_from
            return plan_from({"kind": "rule", "continues": True,
                              "also_rules": "At most 2 Saturdays a month for each person."}, messages[-1]["content"])
        return blocks({"rule": "max_per_period", "count": 2, "period": "month", "unit": "days",
                       "days": ["SA"], "quote": "At most 2 Saturdays a month"})
    from app.scheduling import translate as T
    monkeypatch.setattr(T, "ask_claude", fake_model)
    r = CC.answer(h, out["proposal_id"], [{"question_id": out["questions"][0]["id"], "answer": "2"}])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "ready" and "How many Saturdays a month at most?" in seen[0], out   # read with it
    assert "At most 2 Saturdays a month" in seen[1], seen[1]          # the rules translator reads the rule as it stands
    assert out["words"] == ('Add the rule "At most 2 Sats per month for each person". From the week of Mon 2 Mar (the '
                            "week already running keeps its rules): 1 week without bookings rebuilt quietly; nobody's "
                            "booked work changes. Nobody is emailed."), out
    cal.sent.clear()
    done(h, confirm(h, out))
    assert "At most 2 Sats per month for each person" in rules(h)
    assert all(w["up_to_date"] for w in client.get("/app/v1/future", headers=h).json()["weeks"])
    assert all(send == "none" for _, _, send, _ in cal.sent)                  # rebuilt quietly


def test_a_rule_that_cant_hold_is_refused_with_why(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)                       # one hygienist
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")
    out = chat(h, monkeypatch, "every cleaning needs two hygienists", rule(),
               blocks({"rule": "requires", "slot_type": "cleaning", "count": 2, "skill": "hygienist",
                       "quote": "every cleaning needs two hygienists"}))
    assert out["status"] == "cant" and out["words"] == (
        "Every cleaning needs 2 hygienists can't work the week of Mon 2 Mar: only Hana is a hygienist. Fixes: add a "
        'hygienist, or keep "Every cleaning needs 1 hygienist" as it is (don\'t add this change).'), out
    assert confirm(h, out).status_code == 409
    # a clash with a rule already there: both named, the fact, and the tested fixes
    out = chat(h, monkeypatch, "Hana doesn't work Tuesdays", rule(),
               blocks({"rule": "available", "person": "hana", "days": ["MO", "WE", "TH", "FR"],
                       "quote": "Hana doesn't work Tuesdays"}))
    assert out["status"] == "cant" and out["words"] == (
        '"Hana works only Mon, Wed, Thu, Fri" and "Every cleaning needs 1 hygienist" can\'t all hold in the week of '
        'Mon 2 Mar: only Hana is a hygienist. Fixes: add a hygienist, change "Hana works only Mon, Wed, Thu, Fri" to '
        '"Hana works only Mon-Fri", or drop "Every cleaning needs 1 hygienist".'), out
    # a role nobody has, with cleanings booked
    out = chat(h, monkeypatch, "cleanings are now done by nurses",
               says(kind="setup", setup_op="edit_service", type="cleaning", service_role="nurses"))
    assert out["status"] == "cant" and out["words"] == (
        'Nobody on your staff is a nurse yet: add one first (e.g. "add Jo as a nurse"), then ask again.'), out
    nothing = chat(h, monkeypatch, "every cleaning needs a hygienist", rule(), blocks())
    assert nothing["status"] == "cant" and nothing["message"] == "Nothing to change: your rules already say that."


def test_a_fix_that_is_the_rule_as_it_was_says_keep_it(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)                       # Hana is the only hygienist
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test")    # a Tuesday cleaning
    weekdays = {"rule": "available", "person": "hana", "days": ["MO", "TU", "WE", "TH", "FR"]}
    out = chat(h, monkeypatch, "Hana works weekdays only", rule(), blocks({**weekdays, "quote": "Hana works weekdays only"}))
    assert out["status"] == "ready", out
    done(h, confirm(h, out))
    rid = next(r["id"] for r in client.get("/app/v1/rules", headers=h).json()["rules"]
               if r["block"]["rule"] == "available")
    change = blocks({**weekdays, "days": ["MO", "WE", "TH", "FR"], "quote": "Hana doesn't work Tuesdays"})
    change["remove"] = [{"id": rid, "quote": "Hana doesn't work Tuesdays"}]
    out = chat(h, monkeypatch, "Hana doesn't work Tuesdays", rule(), change)
    assert out["status"] == "cant" and out["words"] == (
        '"Hana works only Mon, Wed, Thu, Fri" and "Every cleaning needs 1 hygienist" can\'t all hold in the week of '
        'Mon 2 Mar: only Hana is a hygienist. Fixes: add a hygienist, keep "Hana works only Mon-Fri" as it is (don\'t '
        'add this change), or drop "Every cleaning needs 1 hygienist".'), out


def test_rules_changed_meanwhile_are_not_overwritten(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    out = chat(h, monkeypatch, "cleanings are now done by dentists",
               says(kind="setup", setup_op="edit_service", type="cleaning", service_role="dentists"))
    rid = client.get("/app/v1/rules", headers=h).json()["rules"][-1]["id"]
    assert client.delete(f"/app/v1/rules/{rid}", headers=h).status_code == 200
    r = confirm(h, out)
    assert r.status_code == 409 and r.json()["error"] == "changed", r.text
    assert "Every cleaning needs 1 dentist" not in rules(h)
