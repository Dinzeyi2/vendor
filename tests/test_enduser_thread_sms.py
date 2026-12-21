"""Every Cognex message in the thread carries `sms`: the same message as a text message (at most 320 characters, no
email addresses, the choices numbered, the replies said), and the replies it names work as typed. The model is
faked; the rest is the real code. Fake Google Calendar; customers use only the owner's +test addresses."""
from app.main import app  # noqa: F401  (loads the app first)
from app.enduser import thread as TH
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, cal, model_says  # noqa: F401
from test_enduser_chat import says, staff_of, two_hygienists
from test_enduser_place import ANNA, BEN, clinic
from test_enduser_thread import appts, before_the_week, book, send  # noqa: F401


def test_a_booking_reads_as_a_text_message_and_its_replies_work(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    m, _ = send(h, monkeypatch, f"book Ben Test ({BEN}) for a cleaning on Tuesday afternoon",
                says(type="cleaning", customer="new", customer_words="Ben Test", new_customer_name="Ben Test",
                     new_customer_email=BEN, from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon"))
    assert m["sms"] == ("Book Ben Test for a cleaning: Cleaning with Hana, Tue 3 Mar 13:00, Chair 1. 2 people are emailed.\n"
                        "Reply YES or NO"), m["sms"]                      # no list of other times
    assert "@" not in m["sms"] and "@" not in m["text"]                 # addresses only in "details"
    m, _ = send(h, monkeypatch, "2")                                   # a number still takes the 2nd time
    assert m["sms"].startswith("Done. ") and len(m["sms"]) <= TH.SMS_MAX and "@" not in m["sms"], m
    assert ("Ben Test", "2026-03-03T13:45") in appts(h, "2026-03-03")


def test_a_question_reads_as_one_plain_question(fake, cal, monkeypatch):  # noqa: F811
    h, staff, rooms = two_hygienists(fake, cal, monkeypatch)
    anna = book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", ANNA, "Anna Test", room=0)
    book(h, rooms, "2026-03-03T13:00", "2026-03-03T13:45", BEN, "Ben Test", room=1)
    absent = staff_of(h, "2026-03-03", anna["id"])["staff"][0]
    send(h, monkeypatch, f"{absent} is sick on Tuesday",
         says(kind="absence", staff=absent.lower(), staff_words=absent, from_day="2026-03-03", to_day="2026-03-03"))
    m, _ = send(h, monkeypatch, "yes")
    assert m["sms"].startswith("Done.") and "1) " not in m["sms"], m["sms"]
    m, _ = send(h, monkeypatch, "Zoe is off on Wednesday",
                says(kind="absence", unavailable_words="Zoe", from_day="2026-03-04", to_day="2026-03-04"))
    assert m["sms"] == m["text"] + "\nReply YES or NO" and m["text"] == "Zoe isn't on your staff yet. Add them as new staff?", m


def test_a_long_message_is_cut_to_fit_and_keeps_its_replies():
    text = "Done. " + "; ".join(f"Tue 3 Mar {9 + i}:00 cleaning (Chair 1): Mia instead of Hana" for i in range(12)) + \
        ". Emails: " + "; ".join(f"Person {i} <mpakaobed90+test{i}@gmail.com> (shift update)" for i in range(8)) + "."
    out = TH.sms(text, [{"label": "Yes", "reply": "YES"}, {"label": "No", "reply": "NO"}])
    assert len(out) <= TH.SMS_MAX and out.endswith("\nReply YES or NO") and "@" not in out and "…" in out, out
    many = [{"label": f"Cleaning with Hana, Tue 3 Mar 1{i}:00-1{i}:45, Chair 1 (Downtown), a long room name", "reply":
             str(i + 1)} for i in range(3)]
    out = TH.sms("Which time? " + "x " * 120, many)
    assert len(out) <= TH.SMS_MAX and out.endswith("Reply 1-3") and out.count("\n") == 4, out
    assert TH.sms("Reconnect Google: Cognex can't write your calendars.",
                  [{"label": "Reconnect Google", "link": "/app/v1/auth/google/start"}]).endswith(
        "Open the app to reconnect Google.")


def test_the_owner_never_reads_another_product_name():
    """Everything the owner reads says Breachs: thread messages (whatever wrote them), needs-you words, errors."""
    import ast
    import pathlib
    from app.enduser import brand
    assert brand.say("Reconnect Google: Cognex can't write your calendars.") == \
        "Reconnect Google: Breachs can't write your calendars."
    assert brand.say("Written by Cognex Scheduling") == brand.CALENDAR_DESCRIPTION == "Written by Breachs"
    for path in pathlib.Path("app/enduser").glob("*.py"):       # no string the code writes says Cognex
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef,
                ast.ClassDef, ast.AsyncFunctionDef)) and n.body and isinstance(n.body[0], ast.Expr)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
                assert "Cognex" not in n.value, (path, n.lineno, n.value[:80])
