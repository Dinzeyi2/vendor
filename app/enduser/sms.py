"""Texting Breachs: the same thread, by SMS (Twilio).

    GET    /app/v1/phone              the linked mobile, whether it is verified or said STOP, today's texts
    PUT    /app/v1/phone {phone}      a new mobile: Breachs texts it a 6-digit code (valid CODE_MINUTES)
    POST   /app/v1/phone/verify {code} the code typed in the app: the phone is linked (one business per phone)
    DELETE /app/v1/phone              unlinks it
    POST   /app/v1/sms/inbound        Twilio's webhook (form post, X-Twilio-Signature checked; anything else: 403)

A text from a linked phone is a message in that owner's thread, read exactly as one typed in the app
(thread.handle); it is answered at once with an empty TwiML response and read in the background (a model reading
takes longer than Twilio waits), then the reply is texted in the thread's short form (thread.sms). Breachs's own
messages (needs-you items) are texted too. What is texted is decided from the thread itself (`flush`): every
Breachs message after the last one handled that answers a text, or is a needs-you item; replies to messages typed
in the app stay in the app. Carrier keywords come first: STOP and its synonyms (CANCEL too, so "cancel" never means
NO by text) stop every text to that phone until START; HELP says who we are and how to stop. An unknown number is
told once that it isn't linked. Texts per business per day are limited (sms_daily_limit, APP_SMS_DAILY_LIMIT,
default 50): the last one says the limit is reached; the thread itself keeps working in the app.

Settings: TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, and TWILIO_FROM (the number, E.164) or
TWILIO_MESSAGING_SERVICE_SID; optional TWILIO_WEBHOOK_URL (the exact URL set in Twilio, else this server's public
origin from GOOGLE_REDIRECT_URI + /app/v1/sms/inbound), APP_SMS_HELP (the contact HELP gives; default the app)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit
from xml.sax.saxutils import escape

from fastapi import Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app import db
from app.enduser import brand, config, store
from app.enduser.api import AppError, _db, router, signed_in

log = logging.getLogger("cognex.enduser.sms")

PATH = "/app/v1/sms/inbound"
DAILY_LIMIT = 50
CODE_MINUTES = 10
CODE_TRIES = 5
CODES_PER_DAY = 5
CODE_GAP_SECONDS = 30
STOP = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit", "revoke", "optout", "opt out"}
START = {"start", "unstop"}          # never YES: by text, YES confirms what Breachs proposes
HELP = {"help", "info"}
UNKNOWN = f"This number isn't linked to a {brand.NAME} account."
LIMIT = (f"{brand.NAME}: that's today's last text. Your messages still reach me and my replies are in the app; "
         "texts start again tomorrow.")


# -- settings ------------------------------------------------------------------------------------------------------
def _env(k: str) -> str:
    return os.environ.get(k, "").strip()


def configured() -> bool:
    return bool(_env("TWILIO_ACCOUNT_SID") and _env("TWILIO_AUTH_TOKEN") and
                (_env("TWILIO_FROM") or _env("TWILIO_MESSAGING_SERVICE_SID")))


def _need() -> None:
    if not configured():
        raise AppError(503, "sms_not_configured", "texting is not set up on this server")


def webhook_url() -> str:
    """The URL Twilio posts to, exactly as set in the Twilio console (the signature covers it)."""
    if _env("TWILIO_WEBHOOK_URL"):
        return _env("TWILIO_WEBHOOK_URL")
    u = urlsplit(config.redirect_uri())
    return f"https://{u.netloc}{PATH}" if u.netloc else ""


def help_text() -> str:
    contact = _env("APP_SMS_HELP") or (config.frontend_origins() or [""])[0] or f"the {brand.NAME} app"
    return (f"{brand.NAME}: scheduling for your business by text. Help: {contact}. Msg&data rates may apply. "
            "Reply STOP to opt out.")


def start_text() -> str:
    return f"{brand.NAME}: texts are on again. Reply HELP for help, STOP to opt out."


# -- the signature -------------------------------------------------------------------------------------------------
def signature(token: str, url: str, params: List[Tuple[str, str]]) -> str:
    """Twilio's X-Twilio-Signature: base64(HMAC-SHA1(auth token, url + every param name and value, sorted))."""
    s = url + "".join(k + v for k, v in sorted(set(params)))
    return base64.b64encode(hmac.new(token.encode(), s.encode(), hashlib.sha1).digest()).decode()


def _urls(url: str) -> List[str]:
    """The URL as set, and with/without the default port (Twilio may sign either)."""
    u = urlsplit(url)
    out = [url]
    if u.port is None and u.hostname:
        port = 443 if u.scheme == "https" else 80
        out.append(u._replace(netloc=f"{u.netloc}:{port}").geturl())
    elif u.port in (80, 443) and u.hostname:
        out.append(u._replace(netloc=u.hostname).geturl())
    return out


def signed(url: str, params: List[Tuple[str, str]], got: str) -> bool:
    token = _env("TWILIO_AUTH_TOKEN")
    if not token or not got or not url:
        return False
    return any(hmac.compare_digest(signature(token, u, params), got) for u in _urls(url))


# -- sending -------------------------------------------------------------------------------------------------------
_GSM = {"…": "...", "’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", "·": "-", " ": " ", "•": "-"}


def gsm(text: str) -> str:
    """Punctuation a phone shows the same in plain GSM characters (one unicode character makes every part of a
    text 70 characters instead of 160, so a reply costs up to 3 times more)."""
    for a, b in _GSM.items():
        text = text.replace(a, b)
    return text


def _twilio(to: str, body: str) -> Tuple[bool, Optional[int]]:
    """Sends one text through Twilio's REST API -> (sent, Twilio error code)."""
    import httpx
    sid, token = _env("TWILIO_ACCOUNT_SID"), _env("TWILIO_AUTH_TOKEN")
    data = {"To": to, "Body": body}
    if _env("TWILIO_MESSAGING_SERVICE_SID"):
        data["MessagingServiceSid"] = _env("TWILIO_MESSAGING_SERVICE_SID")
    else:
        data["From"] = _env("TWILIO_FROM")
    try:
        r = httpx.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json", auth=(sid, token),
                       data=data, timeout=20)
    except Exception:  # noqa: BLE001 - a network failure is one text not sent
        log.warning("sending a text failed (network)")
        return False, None
    if r.status_code < 300:
        return True, None
    try:
        code = r.json().get("code")
    except ValueError:
        code = None
    log.warning("Twilio refused a text: HTTP %s, code %s", r.status_code, code)
    return False, code


def _day(business_id: uuid.UUID):
    from app.enduser import place as P
    return P.now_local(store.business(business_id)["time_zone"]).date()


def daily_limit(business_id: uuid.UUID) -> int:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT sms_daily_limit FROM app_businesses WHERE id = %s", (business_id,)).fetchone()
    if row and row[0] is not None:
        return row[0]
    return int(_env("APP_SMS_DAILY_LIMIT") or DAILY_LIMIT)


def _take(business_id: uuid.UUID, day, cap: int) -> bool:
    """Counts one text if fewer than `cap` were sent that day."""
    if cap <= 0:
        return False
    with db.pool().connection() as conn:
        row = conn.execute("INSERT INTO app_sms_usage (business_id, day, sent) VALUES (%s, %s, 1) "
                           "ON CONFLICT (business_id, day) DO UPDATE SET sent = app_sms_usage.sent + 1 "
                           "WHERE app_sms_usage.sent < %s RETURNING sent", (business_id, day, cap)).fetchone()
    return row is not None


def texts_today(business_id: uuid.UUID) -> Dict[str, Any]:
    day = _day(business_id)
    with db.pool().connection() as conn:
        row = conn.execute("SELECT sent FROM app_sms_usage WHERE business_id = %s AND day = %s",
                           (business_id, day)).fetchone()
    return {"sent": row[0] if row else 0, "limit": daily_limit(business_id), "day": day.isoformat()}


def send(business_id: uuid.UUID, to: str, body: str, notice: bool = True) -> str:
    """One text to the business's phone, within its daily limit -> "sent", "limit" (none left; the last one
    allowed said so), "failed" or "opted_out" (Twilio says the phone said STOP). `notice` False (a code): the last
    text of the day is kept for the notice, never used for this one."""
    day, cap = _day(business_id), daily_limit(business_id)
    if not _take(business_id, day, cap - 1):
        if not notice or not _take(business_id, day, cap):
            return "limit"
        body = LIMIT
    ok, code = _twilio(to, gsm(body))
    if ok:
        return "sent"
    if code == 21610:                                   # the phone said STOP (Twilio's own list)
        _opted(to, True)
        return "opted_out"
    return "failed"


def _opted(phone: str, out: bool) -> None:
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_phones SET opted_out = %s WHERE phone = %s", (out, phone))


# -- linking a phone -----------------------------------------------------------------------------------------------
def normalize(raw: str, country: Optional[str]) -> str:
    """The number as E.164 (+15550100...). Without a country code only US/Canada numbers are understood."""
    s = re.sub(r"[\s().\-/]", "", raw or "")
    if s.startswith("00"):
        s = "+" + s[2:]
    if s.startswith("+"):
        digits = s[1:]
    elif (country or "").upper() in ("US", "CA") and re.fullmatch(r"1?\d{10}", s):
        digits = s if len(s) == 11 else "1" + s
    else:
        digits = ""
    if not re.fullmatch(r"[1-9]\d{7,14}", digits):
        raise AppError(400, "bad_phone", "Write the mobile number with its country code, e.g. +1 415 555 0100.")
    return "+" + digits


def _code_hash(business_id: uuid.UUID, phone: str, code: str) -> str:
    return hmac.new(config.token_key(), f"{business_id}:{phone}:{code}".encode(), hashlib.sha256).hexdigest()


def _phone_row(business_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT phone, verified_at, code_hash, code_expires, code_tries, codes_day, codes_sent, "
                           "code_sent_at, opted_out, texted_seq FROM app_phones WHERE business_id = %s",
                           (business_id,)).fetchone()
    return dict(zip(("phone", "verified_at", "code_hash", "code_expires", "code_tries", "codes_day", "codes_sent",
                     "code_sent_at", "opted_out", "texted_seq"), row)) if row else None


def _view(business_id: uuid.UUID) -> Dict[str, Any]:
    p = _phone_row(business_id)
    return {"phone": p["phone"] if p else None, "verified": bool(p and p["verified_at"]),
            "opted_out": bool(p and p["opted_out"]), "code_pending": bool(p and not p["verified_at"] and p["code_hash"]),
            "breachs_number": _env("TWILIO_FROM") or None, "texts_today": texts_today(business_id)}


class PhoneIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    phone: str = Field(min_length=4, max_length=32)


class CodeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=12)


@router.get("/phone")
def get_phone(who: Dict[str, Any] = Depends(signed_in)):
    return _db(_view, who["business_id"])


def _start_link(business_id: uuid.UUID, raw: str) -> Dict[str, Any]:
    phone = normalize(raw, store.business(business_id).get("country"))
    now = datetime.now(timezone.utc)
    day = _day(business_id)
    with db.pool().connection() as conn:
        taken = conn.execute("SELECT 1 FROM app_phones WHERE phone = %s AND verified_at IS NOT NULL AND "
                             "business_id <> %s", (phone, business_id)).fetchone()
        stopped = conn.execute("SELECT bool_or(opted_out) FROM app_phones WHERE phone = %s", (phone,)).fetchone()[0]
    if taken:
        raise AppError(409, "phone_taken", "That number is linked to another account.")
    if stopped:
        raise AppError(409, "phone_opted_out", f"That phone said STOP. Text START to {_env('TWILIO_FROM') or 'our number'} "
                                               "first, then try again.")
    p = _phone_row(business_id)
    sent_today = p["codes_sent"] if p and p["codes_day"] == day else 0
    if sent_today >= CODES_PER_DAY:
        raise AppError(429, "too_many_codes", "That's today's codes; try again tomorrow.")
    if p and p["code_sent_at"] and now - p["code_sent_at"] < timedelta(seconds=CODE_GAP_SECONDS):
        raise AppError(429, "wait", f"A code was just sent; wait {CODE_GAP_SECONDS} seconds before asking again.")
    code = f"{secrets.randbelow(10 ** 6):06d}"
    got = send(business_id, phone, f"{brand.NAME}: your code is {code}. It links this phone to your {brand.NAME} "
                                    "account. Msg&data rates may apply. Reply HELP for help, STOP to opt out.",
               notice=False)
    if got == "limit":
        raise AppError(429, "sms_limit", "That's today's texts for your business; try again tomorrow.")
    if got != "sent":
        raise AppError(502, "sms_failed", "We couldn't text that number. Check it and try again.")
    with db.pool().connection() as conn:
        conn.execute(
            "INSERT INTO app_phones (business_id, phone, code_hash, code_expires, code_tries, codes_day, codes_sent, "
            "code_sent_at) VALUES (%s, %s, %s, %s, 0, %s, %s, %s) ON CONFLICT (business_id) DO UPDATE SET "
            "phone = EXCLUDED.phone, verified_at = NULL, code_hash = EXCLUDED.code_hash, code_expires = "
            "EXCLUDED.code_expires, code_tries = 0, codes_day = EXCLUDED.codes_day, codes_sent = EXCLUDED.codes_sent, "
            "code_sent_at = EXCLUDED.code_sent_at, opted_out = false",
            (business_id, phone, _code_hash(business_id, phone, code), now + timedelta(minutes=CODE_MINUTES), day,
             sent_today + 1, now))
    return {**_view(business_id), "code_sent": True, "expires_in": CODE_MINUTES * 60}


@router.put("/phone")
def put_phone(body: PhoneIn, who: Dict[str, Any] = Depends(signed_in)):
    """A new mobile for texting Breachs: a 6-digit code is texted to it (it replaces the phone linked before)."""
    _need()
    return _db(_start_link, who["business_id"], body.phone)


def _verify(business_id: uuid.UUID, code: str) -> Dict[str, Any]:
    p = _phone_row(business_id)
    if p is None or p["verified_at"] or not p["code_hash"]:
        raise AppError(400, "no_code", "Ask for a code first.")
    if p["code_tries"] >= CODE_TRIES:
        raise AppError(429, "too_many_tries", "Too many wrong codes; ask for a new one.")
    if datetime.now(timezone.utc) > p["code_expires"]:
        raise AppError(400, "code_expired", "That code has expired; ask for a new one.")
    typed = re.sub(r"\D", "", code)
    if not hmac.compare_digest(_code_hash(business_id, p["phone"], typed), p["code_hash"]):
        with db.pool().connection() as conn:
            conn.execute("UPDATE app_phones SET code_tries = code_tries + 1 WHERE business_id = %s", (business_id,))
        left = CODE_TRIES - p["code_tries"] - 1
        raise AppError(400, "bad_code", "That code isn't right." + (f" {left} tries left." if left else
                                                                     " Ask for a new one."))
    try:
        with db.pool().connection() as conn:
            seq = conn.execute("SELECT coalesce(max(seq), 0) FROM app_thread WHERE business_id = %s",
                               (business_id,)).fetchone()[0]
            conn.execute("UPDATE app_phones SET verified_at = now(), code_hash = NULL, code_expires = NULL, "
                         "code_tries = 0, opted_out = false, texted_seq = %s WHERE business_id = %s",
                         (seq, business_id))
    except Exception as exc:  # noqa: BLE001 - the unique index: linked elsewhere meanwhile
        if "app_phones_linked" in str(exc):
            raise AppError(409, "phone_taken", "That number is linked to another account.") from None
        raise
    send(business_id, p["phone"], f"{brand.NAME}: this phone is linked. Text me what you need, e.g. \"Book Anna "
                                  "for a cleaning on Tuesday\". Reply HELP for help, STOP to opt out.")
    return _view(business_id)


@router.post("/phone/verify")
def verify_phone(body: CodeIn, who: Dict[str, Any] = Depends(signed_in)):
    return _db(_verify, who["business_id"], body.code)


@router.delete("/phone")
def delete_phone(who: Dict[str, Any] = Depends(signed_in)):
    """Unlinks the phone: its texts are not read any more and nothing is texted to it."""
    def go(bid):
        with db.pool().connection() as conn:
            return conn.execute("DELETE FROM app_phones WHERE business_id = %s", (bid,)).rowcount
    return {"unlinked": bool(_db(go, who["business_id"]))}


# -- texts coming in -----------------------------------------------------------------------------------------------
def keyword(body: str) -> Optional[str]:
    w = " ".join(re.sub(r"[^\w\s]", " ", (body or "").lower()).split())
    return "stop" if w in STOP else "start" if w in START else "help" if w in HELP else None


def _linked(phone: str) -> Optional[Tuple[uuid.UUID, bool]]:
    with db.pool().connection() as conn:
        row = conn.execute("SELECT business_id, opted_out FROM app_phones WHERE phone = %s AND verified_at IS NOT "
                           "NULL", (phone,)).fetchone()
    return (row[0], row[1]) if row else None


def _first_time(phone: str) -> bool:
    """True once per unknown number (only a hash of it is kept)."""
    h = hashlib.sha256(f"stranger:{phone}".encode()).hexdigest()
    with db.pool().connection() as conn:
        return conn.execute("INSERT INTO app_sms_strangers (phone_hash) VALUES (%s) ON CONFLICT DO NOTHING",
                            (h,)).rowcount > 0


def _record(sid: str, business_id: uuid.UUID, body: str) -> bool:
    with db.pool().connection() as conn:
        return conn.execute("INSERT INTO app_sms_inbound (sid, business_id, body) VALUES (%s, %s, %s) "
                            "ON CONFLICT DO NOTHING", (sid, business_id, body)).rowcount > 0


def twiml(text: str = "") -> Response:
    body = f"<Message>{escape(gsm(text))}</Message>" if text else ""
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><Response>{body}</Response>',
                    media_type="application/xml")


def _inbound(params: List[Tuple[str, str]]) -> Tuple[str, Optional[uuid.UUID]]:
    """A signed text -> (the immediate reply, the business whose thread now has a text to read)."""
    p = dict(params)
    frm, body = p.get("From", ""), (p.get("Body") or "").strip()
    sid = p.get("MessageSid") or p.get("SmsSid") or ""
    twilio_said = bool(p.get("OptOutType"))          # Advanced Opt-Out answered the keyword already
    word = keyword(body)
    if word == "stop":                               # carriers: nothing more is sent (Twilio confirms it)
        _opted(frm, True)
        return "", None
    if word == "start":
        _opted(frm, False)
        return ("" if twilio_said else start_text()), None
    if word == "help":
        return ("" if twilio_said else help_text()), None
    link = _linked(frm)
    if link is None:
        return (UNKNOWN if _first_time(frm) else ""), None
    bid, opted_out = link
    if opted_out and p.get("OptOutType") == "START":  # Twilio took this as opting in again (e.g. YES)
        _opted(frm, False)
        opted_out = False
    if opted_out or not body or not sid:
        return "", None
    return "", (bid if _record(sid, bid, body) else None)


@router.post("/sms/inbound", include_in_schema=False)
async def sms_inbound(request: Request):
    """Twilio's webhook for texts to our number. Only a request Twilio signed is read."""
    if not configured():
        raise AppError(503, "sms_not_configured", "texting is not set up on this server")
    raw = (await request.body()).decode("utf-8", "replace")
    params = parse_qsl(raw, keep_blank_values=True)
    url = webhook_url()
    if request.url.query and "?" not in url:
        url += "?" + request.url.query
    if not signed(url, params, request.headers.get("x-twilio-signature", "")):
        raise AppError(403, "bad_signature", "not signed by Twilio")
    reply, bid = await run_in_threadpool(_db, _inbound, params)
    if bid is not None:
        _background(bid)
    return twiml(reply)


def _background(bid: uuid.UUID) -> None:
    threading.Thread(target=drain, args=(bid,), daemon=True, name=f"sms-{bid}").start()


_locks: Dict[uuid.UUID, threading.Lock] = {}
_guard = threading.Lock()


def _lock(bid: uuid.UUID) -> threading.Lock:
    with _guard:
        return _locks.setdefault(bid, threading.Lock())


def _claim(bid: uuid.UUID) -> Optional[Tuple[str, str]]:
    with db.pool().connection() as conn:
        row = conn.execute("UPDATE app_sms_inbound SET state = 'working' WHERE sid = (SELECT sid FROM app_sms_inbound "
                           "WHERE business_id = %s AND state = 'pending' ORDER BY created_at, sid LIMIT 1 FOR UPDATE "
                           "SKIP LOCKED) RETURNING sid, body", (bid,)).fetchone()
    return (row[0], row[1]) if row else None


def _pending(bid: uuid.UUID) -> bool:
    with db.pool().connection() as conn:
        return conn.execute("SELECT 1 FROM app_sms_inbound WHERE business_id = %s AND state = 'pending' LIMIT 1",
                            (bid,)).fetchone() is not None


def drain(bid: uuid.UUID) -> None:
    """Reads the business's texts in the order they came, one at a time, then texts what Breachs said back."""
    lk = _lock(bid)
    try:
        while lk.acquire(blocking=False):
            try:
                while True:
                    got = _claim(bid)
                    if got is None:
                        break
                    sid, body = got
                    try:
                        read(bid, body)
                    finally:
                        with db.pool().connection() as conn:
                            conn.execute("UPDATE app_sms_inbound SET state = 'done', body = NULL WHERE sid = %s", (sid,))
            finally:
                lk.release()
            flush_quietly(bid)
            if not _pending(bid):                    # a text that came while the lock was being let go
                break
    except Exception:  # noqa: BLE001 - the minute loop tries again
        log.exception("reading texts failed for %s", bid)


def read(bid: uuid.UUID, body: str) -> None:
    """One text: a message in the owner's thread, read exactly as one typed in the app."""
    from app.enduser import thread as T
    before = store.thread(bid, 20)
    opens = store.open_messages(bid)
    store.add_message(bid, "owner", body, data={"via": "sms"})
    try:
        reply, _view_ = T.handle(bid, body, opens, before)
    except AppError as exc:                          # e.g. today's plain-English requests are used up
        T._say(bid, exc.message if exc.message.endswith(".") else exc.message + ".")
        return
    except Exception:  # noqa: BLE001 - the owner is told, as in the app
        log.exception("a text couldn't be read")
        T._say(bid, T.SORRY)
        return
    if reply.get("state") != "open":                 # finished: Breachs's next item, if any, now
        T.sync_quietly(bid, True)


# -- texts going out -----------------------------------------------------------------------------------------------
def _item(m: Dict[str, Any]) -> bool:
    d = m.get("data") or {}
    return m.get("item_key") is not None or "key" in d or "item" in d


def flush(bid: uuid.UUID) -> int:
    """Texts the Breachs messages not handled yet that answer a text or are needs-you items (each once: the last
    message handled is moved on before anything is sent). Nothing while the phone said STOP. Returns how many."""
    with db.pool().connection() as conn:
        with conn.transaction():
            row = conn.execute("SELECT phone, texted_seq, opted_out FROM app_phones WHERE business_id = %s AND "
                               "verified_at IS NOT NULL FOR UPDATE", (bid,)).fetchone()
            if row is None:
                return 0
            phone, seq, opted_out = row
            msgs = conn.execute("SELECT seq, role, text, buttons, item_key, data FROM app_thread WHERE business_id = "
                                "%s AND seq > %s ORDER BY seq LIMIT 50", (bid, seq)).fetchall()
            if not msgs:
                return 0
            last = conn.execute("SELECT data FROM app_thread WHERE business_id = %s AND role = 'owner' AND seq <= %s "
                                "ORDER BY seq DESC LIMIT 1", (bid, seq)).fetchone()
            via = bool(last and (last[0] or {}).get("via") == "sms")
            out = []
            for s, role, text, buttons, item_key, data in msgs:
                m = {"role": role, "text": text, "buttons": buttons, "item_key": item_key, "data": data or {}}
                if role == "owner":
                    via = m["data"].get("via") == "sms"
                elif _item(m) or via:
                    out.append(m)
            conn.execute("UPDATE app_phones SET texted_seq = %s WHERE business_id = %s", (msgs[-1][0], bid))
    if opted_out:
        return 0
    from app.enduser import thread as T
    n = 0
    for m in out:
        text = T.sms(m["text"], m["buttons"])
        if _item(m):                                 # Breachs writes first: say who it is
            text = f"{brand.NAME}: {text}"
        got = send(bid, phone, text)
        if got in ("limit", "opted_out"):
            break
        n += got == "sent"
    return n


def flush_quietly(bid: uuid.UUID) -> None:
    try:
        flush(bid)
    except Exception:  # noqa: BLE001 - the thread itself is unaffected
        log.exception("texting the thread failed for %s", bid)


def recover() -> int:
    """From the minute loop: texts whose reading never finished (a restart) are read again; read ones are forgotten
    after two days."""
    with db.pool().connection() as conn:
        conn.execute("UPDATE app_sms_inbound SET state = 'pending' WHERE state = 'working' AND "
                     "created_at < now() - interval '10 minutes'")
        conn.execute("DELETE FROM app_sms_inbound WHERE state = 'done' AND created_at < now() - interval '2 days'")
        bids = [r[0] for r in conn.execute("SELECT DISTINCT business_id FROM app_sms_inbound WHERE state = 'pending' "
                                           "AND created_at < now() - interval '30 seconds'")]
    for bid in bids:
        drain(bid)
    return len(bids)


def linked_businesses() -> List[uuid.UUID]:
    with db.pool().connection() as conn:
        return [r[0] for r in conn.execute("SELECT business_id FROM app_phones WHERE verified_at IS NOT NULL")]
