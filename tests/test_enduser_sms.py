"""Texting Breachs (sms.py): the same thread by SMS. Fake Twilio (what would be texted is recorded), fake model, fake
Google Calendar, real Postgres and the real thread code. Phone numbers are fictional 555-01xx numbers."""
import re
import uuid
from datetime import datetime
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from app.enduser import place as P
from app.enduser import sms, store
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import FakeCalendar, cal, model_says  # noqa: F401
from test_enduser_appts import wait_job
from test_enduser_chat import says
from test_enduser_place import ANNA, clinic

client = TestClient(app)
TOKEN = "test-auth-token-not-real"
URL = "https://api.example.com/app/v1/sms/inbound"      # from GOOGLE_REDIRECT_URI's origin (test_enduser.fake)
MINE = OTHER = ""          # fresh fictional numbers per test (the database is shared)


def _number() -> str:
    return "+1555" + f"{uuid.uuid4().int % 10 ** 7:07d}"


class FakeTwilio:
    def __init__(self):
        self.sent = []          # (to, body)
        self.refuse = None      # a Twilio error code to answer with

    def __call__(self, to, body):
        if self.refuse:
            return False, self.refuse
        self.sent.append((to, body))
        return True, None

    def last(self, to=None):
        got = [b for t, b in self.sent if t == (to or MINE)]
        return got[-1] if got else None


@pytest.fixture
def tw(monkeypatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("TWILIO_FROM", "+15555550199")
    monkeypatch.delenv("TWILIO_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("TWILIO_MESSAGING_SERVICE_SID", raising=False)
    monkeypatch.delenv("APP_SMS_DAILY_LIMIT", raising=False)
    global MINE, OTHER
    MINE, OTHER = _number(), _number()
    f = FakeTwilio()
    monkeypatch.setattr(sms, "_twilio", f)
    monkeypatch.setattr(sms, "_background", sms.drain)     # the text is read before the webhook returns
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))
    return f


_n = [0]


def text(body, frm=None, signed=True, **more):
    """Twilio posting a text to our webhook (signed with the auth token, as Twilio does)."""
    _n[0] += 1
    params = {"MessageSid": f"SM{uuid.uuid4().hex}", "AccountSid": "AC" + "0" * 32, "From": frm or MINE,
              "To": "+15555550199", "Body": body, "NumMedia": "0", **more}
    sig = sms.signature(TOKEN, URL, list(params.items())) if signed else None
    r = client.post("/app/v1/sms/inbound", content=urlencode(params),
                    headers={"Content-Type": "application/x-www-form-urlencoded",
                             **({"X-Twilio-Signature": sig} if sig else {})})
    return r, params


def reply_of(r):
    m = re.search(r"<Message>(.*)</Message>", r.text, re.S)
    return m.group(1) if m else ""


def link(h, tw, phone=None):
    r = client.put("/app/v1/phone", headers=h, json={"phone": phone or MINE})
    assert r.status_code == 200, r.text
    code = re.search(r"\b(\d{6})\b", tw.last(r.json()["phone"])).group(1)
    r = client.post("/app/v1/phone/verify", headers=h, json={"code": code})
    assert r.status_code == 200 and r.json()["verified"], r.text
    return r.json()


def bid_of(h):
    return uuid.UUID(client.get("/app/v1/me", headers=h).json()["business"]["id"])


def test_the_signature_matches_twilios_own_validator():
    # computed with Twilio's own RequestValidator (twilio-python) for this token, URL and params
    params = [("CallSid", "CA1234567890ABCDE"), ("Caller", "+12349013030"), ("Digits", "1234"),
              ("From", "+12349013030"), ("To", "+18005551212")]
    assert sms.signature("12345", "https://mycompany.com/myapp.php?foo=1&bar=2", params) == \
        "0/KCTR6DLpKmkAf8muzZqo1nDgQ="


def test_numbers_are_written_with_their_country_code():
    assert sms.normalize("(415) 555-0100", "US") == "+14155550100"
    assert sms.normalize("+44 7700 900123", "GB") == "+447700900123"
    assert sms.normalize("0044 7700 900123", None) == "+447700900123"
    with pytest.raises(Exception):
        sms.normalize("07700 900123", "GB")              # no country code: asked to write it with one
    assert sms.gsm("It’s 9:00 – 10:00…") == "It's 9:00 - 10:00..."


def test_linking_a_phone_with_a_texted_code(fake, cal, tw, monkeypatch):  # noqa: F811
    h = auth(sign_in(fake)[0])
    r = client.put("/app/v1/phone", headers=h, json={"phone": "(555) " + MINE[5:8] + "-" + MINE[8:]})
    assert r.status_code == 400 and r.json()["error"] == "bad_phone"   # the test business has no US country
    r = client.put("/app/v1/phone", headers=h, json={"phone": MINE})
    assert r.status_code == 200 and r.json()["code_pending"] and not r.json()["verified"], r.text
    msg = tw.last()
    assert "your code is" in msg and "STOP to opt out" in msg and "Msg&data rates may apply" in msg, msg
    code = re.search(r"\b(\d{6})\b", msg).group(1)
    bad = f"{(int(code) + 1) % 10 ** 6:06d}"
    r = client.post("/app/v1/phone/verify", headers=h, json={"code": bad})
    assert r.status_code == 400 and r.json()["error"] == "bad_code" and "4 tries left" in r.json()["message"]
    # before it is verified, the phone is a stranger
    r, _ = text("hello")
    assert reply_of(r) == "This number isn't linked to a Breachs account."
    r = client.post("/app/v1/phone/verify", headers=h, json={"code": code})
    assert r.status_code == 200 and r.json()["verified"] and r.json()["phone"] == MINE
    assert "this phone is linked" in tw.last()
    # one phone, one business
    h2 = auth(sign_in(fake)[0])
    r = client.put("/app/v1/phone", headers=h2, json={"phone": MINE})
    assert r.status_code == 409 and r.json()["error"] == "phone_taken"
    # too many wrong codes void it
    client.put("/app/v1/phone", headers=h2, json={"phone": OTHER})
    for _ in range(5):
        client.post("/app/v1/phone/verify", headers=h2, json={"code": "000000"})
    r = client.post("/app/v1/phone/verify", headers=h2, json={"code": "000000"})
    assert r.status_code == 429 and r.json()["error"] == "too_many_tries"
    assert client.delete("/app/v1/phone", headers=h).json() == {"unlinked": True}
    assert client.get("/app/v1/phone", headers=h).json()["phone"] is None


def test_only_twilio_signed_requests_are_read(fake, cal, tw, monkeypatch):  # noqa: F811
    h = auth(sign_in(fake)[0])
    link(h, tw)
    n = len(tw.sent)
    r, _ = text("book Anna", signed=False)
    assert r.status_code == 403 and r.json()["error"] == "bad_signature"
    params = {"MessageSid": "SM" + uuid.uuid4().hex, "From": MINE, "Body": "book Anna"}
    r = client.post("/app/v1/sms/inbound", content=urlencode(params),
                    headers={"Content-Type": "application/x-www-form-urlencoded",
                             "X-Twilio-Signature": sms.signature("another-token", URL, list(params.items()))})
    assert r.status_code == 403
    assert len(tw.sent) == n and not [m for m in store.thread(bid_of(h), 10) if m["role"] == "owner"]


def test_an_unknown_number_is_told_once(fake, cal, tw, monkeypatch):  # noqa: F811
    stranger = _number()
    r, _ = text("hi", frm=stranger)
    assert r.status_code == 200 and reply_of(r) == "This number isn't linked to a Breachs account."
    r, _ = text("hello?", frm=stranger)
    assert r.status_code == 200 and reply_of(r) == ""


def test_a_text_is_a_message_in_the_thread_and_the_reply_is_texted(fake, cal, tw, monkeypatch):  # noqa: F811
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    link(h, tw)
    model_says(monkeypatch, says(type="cleaning", customer="new", customer_words="Anna Test",
                                 new_customer_name="Anna Test", new_customer_email=ANNA,
                                 from_day="2026-03-03", to_day="2026-03-03", day_part="afternoon"))
    r, _ = text(f"Book Anna Test ({ANNA}) for a cleaning Tuesday afternoon")
    assert r.status_code == 200 and reply_of(r) == ""       # the reply comes as its own text
    sent = tw.last()
    print("TEXTED:", sent)
    assert "Tue 3 Mar 13:00" in sent and sent.endswith("Reply YES or NO") and len(sent) <= 320, sent
    assert "@" not in sent                                   # addresses never go by text
    thread = client.get("/app/v1/thread", headers=h).json()["messages"]
    assert thread[-2]["role"] == "owner" and thread[-2]["via"] == "sms" and thread[-1]["open"]
    r, _ = text("yes")                                       # read without the model
    done = tw.last()
    print("TEXTED:", done)
    assert done.startswith("Done."), done
    appts = client.get("/app/v1/appointments", headers=h, params={"from": "2026-03-03", "to": "2026-03-03"}).json()
    assert [a["customers"][0]["email"] for a in appts["appointments"] if a["status"] == "booked"] == [ANNA]
    for a in appts["appointments"]:
        if a.get("job_id"):
            wait_job(h, a["job_id"])
    # the owner then writes in the app: that reply stays in the app
    n = len(tw.sent)
    model_says(monkeypatch, says(kind="other"))
    client.post("/app/v1/thread", headers=h, json={"text": "thanks"})
    assert len(tw.sent) == n


def test_the_same_twilio_message_is_read_once(fake, cal, tw, monkeypatch):  # noqa: F811
    h = auth(sign_in(fake)[0])
    link(h, tw)
    model_says(monkeypatch, says(kind="other"))
    r, params = text("what can you do")
    sig = sms.signature(TOKEN, URL, list(params.items()))
    again = client.post("/app/v1/sms/inbound", content=urlencode(params),
                        headers={"Content-Type": "application/x-www-form-urlencoded", "X-Twilio-Signature": sig})
    assert again.status_code == 200
    assert len([m for m in store.thread(bid_of(h), 20) if m["role"] == "owner"]) == 1


def test_stop_help_start(fake, cal, tw, monkeypatch):  # noqa: F811
    h = auth(sign_in(fake)[0])
    link(h, tw)
    bid = bid_of(h)
    r, _ = text("HELP")
    assert "Breachs" in reply_of(r) and "Reply STOP to opt out" in reply_of(r) and "Help: " in reply_of(r)
    r, _ = text("help", OptOutType="HELP")                   # Twilio's Advanced Opt-Out answered already
    assert reply_of(r) == ""
    n = len(tw.sent)
    r, _ = text("Cancel")                                    # a carrier opt-out word, never "NO" by text
    assert reply_of(r) == "" and client.get("/app/v1/phone", headers=h).json()["opted_out"]
    r, _ = text("book Anna for Tuesday")                     # not read while opted out
    store.add_message(bid, "cognex", "A week couldn't be scheduled.", item_key="test-item", data={"item": "week"})
    sms.flush(bid)                                           # nor is anything texted
    assert len(tw.sent) == n and not [m for m in store.thread(bid, 20) if m["role"] == "owner"]
    r, _ = text("START")
    assert reply_of(r).startswith("Breachs: texts are on again")
    assert not client.get("/app/v1/phone", headers=h).json()["opted_out"]


def test_needs_you_items_are_texted_and_replied_to(fake, cal, tw, monkeypatch):  # noqa: F811
    h = auth(sign_in(fake)[0])
    link(h, tw)
    bid = bid_of(h)
    store.add_message(bid, "cognex", "2 published weeks follow your old rules. Bring them up to date?",
                      buttons=[{"label": "Yes", "reply": "YES"}, {"label": "No", "reply": "NO"}], state="open",
                      item_key="test-outdated", data={"item": "outdated", "key": "test-outdated"})
    sms.flush(bid)
    assert tw.last() == "Breachs: 2 published weeks follow your old rules. Bring them up to date?\nReply YES or NO", \
        tw.last()
    sms.flush(bid)                                           # once
    assert sum(1 for _, b in tw.sent if "old rules" in b) == 1
    r, _ = text("no")                                        # answers the item, by text
    assert tw.last() == "OK, they stay as they are for now.", tw.last()


def test_the_daily_limit_ends_with_one_notice(fake, cal, tw, monkeypatch):  # noqa: F811
    monkeypatch.setenv("APP_SMS_DAILY_LIMIT", "4")
    h = auth(sign_in(fake)[0])
    link(h, tw)                                              # 2 texts: the code and "linked"
    model_says(monkeypatch, *[says(kind="other")] * 3)
    text("one")                                              # 3rd text: the reply
    text("two")                                              # 4th: the last one says the limit is reached
    assert tw.last().startswith("Breachs: that's today's last text"), tw.last()
    n = len(tw.sent)
    text("three")                                            # read (its reply is in the app), not texted
    assert len(tw.sent) == n
    msgs = store.thread(bid_of(h), 20)
    assert [m["text"] for m in msgs if m["role"] == "owner"][0] == "three" and msgs[0]["role"] == "cognex"
    assert client.get("/app/v1/phone", headers=h).json()["texts_today"]["sent"] == 4
    from app import db
    with db.pool().connection() as conn:                     # the last code was a while ago
        conn.execute("UPDATE app_phones SET code_sent_at = now() - interval '1 hour' WHERE business_id = %s",
                     (bid_of(h),))
    r = client.put("/app/v1/phone", headers=h, json={"phone": _number()})   # no text left for a code
    assert r.status_code == 429 and r.json()["error"] == "sms_limit"
    assert client.get("/app/v1/phone", headers=h).json()["verified"]      # the linked phone stays linked
