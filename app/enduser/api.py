"""The end-user app's endpoints (milestone 1: "Continue with Google", sessions, the business, staff and rooms).

Sign-in (APP_PLAN.md 1.1): the Lovable button links to /app/v1/auth/google/start; one Google consent screen
creates the account and connects the calendar; the callback returns the browser to the app with a one-time
login code, which POST /app/v1/auth/session turns into a session token. Every other call sends
`Authorization: Bearer <session token>`; the user and their business come from the session only.
Errors are {"error": code, "message": text}.
"""

import logging
import os
import re
import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from app import db
from app.enduser import brand, config, connection, google, store

log = logging.getLogger("cognex.enduser")
router = APIRouter(prefix="/app/v1", tags=["end-user app"])


class AppError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def error_response(exc: AppError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"error": exc.code, "message": brand.say(exc.message)})


def _configured() -> None:
    missing = config.missing()
    if missing:
        raise AppError(503, "app_not_configured", "the app's sign-in isn't set up on this server")


def _db(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except db.DatabaseUnavailable:
        raise AppError(503, "storage_unavailable", "storage is unavailable; try again in a moment") from None


def signed_in(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    """The session's user and business (401 without a live session)."""
    _configured()
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AppError(401, "not_signed_in", "sign in with Google first")
    s = _db(store.session, token.strip())
    if s is None:
        raise AppError(401, "not_signed_in", "this session has ended; sign in again")
    return {**s, "token": token.strip()}


def _with_params(url: str, **params: str) -> str:
    u = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True) if k not in params] + list(params.items())
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(query), u.fragment))


def _zone(tz: Optional[str]) -> str:
    try:
        return str(ZoneInfo(tz)) if tz and len(tz) <= 64 else "UTC"
    except (ZoneInfoNotFoundError, ValueError):
        return "UTC"


BUSINESS_NAME_MAX = 60
_TLD = ("com|net|org|io|co|dev|app|ai|biz|info|me|us|uk|ca|de|fr|es|it|nl|au|in|xyz|shop|site|online|store|"
        "link|ly|gl|ru|cn|tk|top|click")
_LINK = re.compile(r"[a-z][a-z0-9+.-]*://"                       # https://, ftp://
                   r"|\bwww\."                                    # www.
                   r"|[^\s@]+@[^\s@]+\.[a-z]{2,}"                  # an email address
                   r"|\b[a-z0-9-]+(\.[a-z0-9-]+)*\.(" + _TLD + r")\b", re.IGNORECASE)   # example.com


def business_name(raw: Optional[str]) -> str:
    """The business name as stored: trimmed (inner runs of spaces made one), 1-60 characters, no links. It is
    shown in every calendar and event title, and customers see it in their invites."""
    name = " ".join((raw or "").split())
    if not name:
        raise AppError(400, "bad_business_name", "the business name can't be empty")
    if len(name) > BUSINESS_NAME_MAX:
        raise AppError(400, "bad_business_name", f"the business name can be at most {BUSINESS_NAME_MAX} characters "
                                                 f"(this one has {len(name)})")
    if _LINK.search(name):
        raise AppError(400, "bad_business_name", "the business name can't contain a link, web address or email")
    return name


def _to_google(return_to: str, tz: Optional[str], force_consent: bool,
               business_name: Optional[str] = None) -> RedirectResponse:
    verifier, challenge = google.pkce()
    state = _db(store.new_state, verifier, return_to, tz, force_consent, business_name)
    return RedirectResponse(google.auth_url(state, challenge, force_consent), status_code=302)


# -- sign-in -----------------------------------------------------------------------------------------
@router.get("/auth/google/start")
def google_start(return_to: str = Query(..., max_length=2000), tz: Optional[str] = Query(None, max_length=64),
                 business_name: Optional[str] = Query(None, max_length=500)):
    """The "Continue with Google" link: redirects to Google's consent screen (account + calendar).
    `business_name` (optional) names the business when this sign-in creates it; returning users keep theirs.
    It must be 1-60 characters without links (400 bad_business_name, before Google is asked)."""
    _configured()
    if not config.allowed_return_to(return_to):
        raise AppError(400, "bad_return_to", "return_to must be a page of the app (APP_FRONTEND_ORIGINS)")
    name = globals()["business_name"](business_name) if business_name is not None and business_name.strip() else None
    return _to_google(return_to, _zone(tz), force_consent=False, business_name=name)


@router.get("/auth/google/callback", include_in_schema=False)
def google_callback(state: str = "", code: str = "", error: str = ""):
    """Google redirects here; we redirect back to the app with ?login_code=... or ?error=..."""
    _configured()
    st = _db(store.take_state, state) if state else None
    if st is None:
        return HTMLResponse("<p>This sign-in link has expired. Go back to the app and choose Continue with Google "
                            "again.</p>", status_code=400)
    back = st["return_to"]
    if error or not code:
        return RedirectResponse(_with_params(back, error=error or "no_code"), status_code=302)
    try:
        tokens = google.exchange(code, st["verifier"])
        claims = google.id_claims(tokens["id_token"])
    except google.GoogleError as exc:
        log.warning("Google sign-in failed: %s", exc.code)
        return RedirectResponse(_with_params(back, error="google_" + exc.code), status_code=302)
    if not google.email_verified(claims):
        return RedirectResponse(_with_params(back, error="email_not_verified"), status_code=302)
    who = _db(store.sign_in, claims["sub"], claims["email"], claims.get("name"), st["time_zone"] or "UTC",
              st.get("business_name"))
    bid = who["business_id"]
    scopes = google.scopes_of(tokens)
    refresh = tokens.get("refresh_token")
    current = _db(store.connection, bid)
    if not google.has_calendar(scopes):
        _db(store.save_connection, bid, claims["email"], scopes, "not_granted", keep_token=bool(current))
    elif refresh:
        _db(store.save_connection, bid, claims["email"], scopes, "ok", refresh_token=refresh)
    elif current and current["has_token"] and current["status"] == "ok":
        _db(store.save_connection, bid, claims["email"], scopes, "ok", keep_token=True)
    elif not st["force_consent"]:   # no refresh token on file: once more through Google, asking for consent
        return _to_google(back, st["time_zone"], force_consent=True, business_name=st.get("business_name"))
    else:
        _db(store.save_connection, bid, claims["email"], scopes, "needs_reconnect", keep_token=True)
    code_ = _db(store.new_login_code, who["user_id"])
    return RedirectResponse(_with_params(back, login_code=code_), status_code=302)


class SessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login_code: str = Field(min_length=10, max_length=200)


@router.post("/auth/session")
def create_session(body: SessionRequest):
    """Turns the one-time login code from the sign-in redirect into a session token."""
    _configured()
    user_id = _db(store.take_login_code, body.login_code)
    if user_id is None:
        raise AppError(401, "bad_login_code", "this sign-in has expired; choose Continue with Google again")
    s = _db(store.new_session, user_id)
    return {"token": s["token"], "expires_at": s["expires_at"].isoformat()}


@router.get("/auth/done", include_in_schema=False)
def sign_in_done(login_code: str = "", error: str = "", show: str = ""):
    """A plain page for trying the sign-in before the app exists: list this server's own address in
    APP_FRONTEND_ORIGINS and use return_to=<this server>/app/v1/auth/done. It shows who signed in and whether
    the calendar is connected (never a token)."""
    import html
    _configured()
    if error or not login_code:
        return HTMLResponse(f"<h1>Not signed in</h1><p>{html.escape(error or 'no login code')}</p>", status_code=400)
    user_id = _db(store.take_login_code, login_code)
    if user_id is None:
        return HTMLResponse("<h1>This sign-in has expired</h1>", status_code=401)
    s = _db(store.new_session, user_id)
    who = _db(store.session, s["token"])
    keep = show == "session" and os.environ.get("APP_TEST_SESSIONS") == "1"
    if not keep:
        _db(store.end_session, s["token"])        # the page needs no session afterwards
    cal = _calendar(who["business_id"])
    biz = _db(store.business, who["business_id"])
    page = (f"<h1>Signed in</h1><p>{html.escape(who['email'])}: {html.escape(biz['name'])} "
            f"({html.escape(biz['time_zone'])})</p><p>Google Calendar: <b>{html.escape(cal['status'])}"
            f"</b> ({html.escape(cal['email'] or '')})</p>")
    if keep:   # testing before the app exists (APP_TEST_SESSIONS=1 on the server): your own session, shown once
        page += ("<h2>Test session</h2><p>Put this line in your .env (it acts as you for 30 days; sign out with "
                 "POST /app/v1/auth/logout):</p><pre>APP_TEST_SESSION=" + html.escape(s["token"]) + "</pre>")
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@router.post("/auth/logout")
def logout(who: Dict[str, Any] = Depends(signed_in)):
    _db(store.end_session, who["token"])
    return {"signed_out": True}


# -- the account and business ----------------------------------------------------------------------------
def _calendar(business_id) -> Dict[str, Any]:
    c = _db(store.connection, business_id)
    if c is None:
        return {"status": "disconnected", "email": None}
    return {"status": c["status"], "email": c["email"]}


AI_DAILY_LIMIT = 100        # plain-English requests per business per day, unless APP_AI_DAILY_LIMIT or the business's own


def ai_today(business_id: uuid.UUID) -> Dict[str, Any]:
    """{"used", "limit", "day"}: plain-English requests today (the business's date)."""
    from app.enduser import place as P
    business = _db(store.business, business_id)
    day = P.now_local(business["time_zone"]).date()
    limit = _db(store.ai_limit, business_id, int(os.environ.get("APP_AI_DAILY_LIMIT") or AI_DAILY_LIMIT))
    return {"used": _db(store.ai_used, business_id, day), "limit": limit, "day": day.isoformat()}


def ai_call(business_id: uuid.UUID) -> None:
    """Counts one plain-English request (rules describe/answer, a thread message the model reads) before the model is asked; over the
    business's daily limit: 429 ai_limit, and nothing is asked."""
    t = ai_today(business_id)
    if _db(store.ai_take, business_id, t["day"], t["limit"]) is None:
        raise AppError(429, "ai_limit", f"You've used today's {t['limit']} plain-English requests; they come back "
                                        "tomorrow. Replies like YES, NO or 1-3 still work.")


@router.get("/me")
def me(who: Dict[str, Any] = Depends(signed_in)):
    """The user, their business, the calendar connection (ok, not_granted, needs_reconnect, disconnected) and
    today's plain-English requests (used / limit)."""
    return {"user": {"id": str(who["user_id"]), "email": who["email"], "name": who["name"]},
            "business": _db(store.business, who["business_id"]), "calendar": _calendar(who["business_id"]),
            "ai_today": ai_today(who["business_id"])}


class BusinessUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = Field(None, max_length=500)   # the rules: business_name()
    time_zone: Optional[str] = Field(None, max_length=64)
    country: Optional[str] = Field(None, min_length=2, max_length=2)
    group_label: Optional[str] = Field(None, max_length=40)
    horizon_weeks: Optional[int] = Field(None, ge=0, le=26)   # kept published this many weeks ahead (0: off)


@router.patch("/business")
def update_business(body: BusinessUpdate, who: Dict[str, Any] = Depends(signed_in)):
    """Name, time zone, country, group label. A new name is used in every calendar and event title: the
    published schedules from today on are re-published at once, silently (nobody is emailed about a rename)."""
    fields = body.model_dump(exclude_unset=True)
    if "time_zone" in fields and _zone(fields["time_zone"]) != fields["time_zone"]:
        raise AppError(400, "bad_time_zone", "time_zone must be an IANA name such as Europe/London")
    if fields.get("country"):
        fields["country"] = fields["country"].upper()
    if "name" in fields:
        fields["name"] = business_name(fields["name"])
    before = _db(store.business, who["business_id"])
    out = _db(store.update_business, who["business_id"], fields)
    if "name" in fields and fields["name"] != before["name"]:
        from app.enduser import place, publish
        sids = _db(store.published_schedules, who["business_id"], place.now_local(out["time_zone"]).date())
        out = {**out, "republishing": bool(sids and publish.start_quiet(who["business_id"], sids))}
    return out


def _revoke(business_id) -> None:
    try:
        token = _db(store.refresh_token, business_id)
    except Exception:   # noqa: BLE001 - an undecryptable token is dropped anyway
        token = None
    if token:
        try:
            google.revoke(token)
        except Exception as exc:  # noqa: BLE001 - revoking is best effort; the token is deleted either way
            log.warning("revoking a Google token failed: %s", type(exc).__name__)


@router.delete("/google")
def disconnect_calendar(who: Dict[str, Any] = Depends(signed_in)):
    """Revokes calendar access and deletes the token. The calendars we made stay in Google; signing in again
    reconnects."""
    _revoke(who["business_id"])
    connection.forget(who["business_id"])
    if _db(store.connection, who["business_id"]):
        _db(store.set_status, who["business_id"], "disconnected", drop_token=True)
    return {"calendar": _calendar(who["business_id"])}


@router.delete("/account")
def delete_account(who: Dict[str, Any] = Depends(signed_in)):
    """Deletes the user, their business and everything stored for it (the Google token is revoked first)."""
    _revoke(who["business_id"])
    connection.forget(who["business_id"])
    _db(store.delete_user, who["user_id"])
    return {"deleted": True}


# -- staff and rooms ------------------------------------------------------------------------------------
class StaffIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    email: Optional[str] = Field(None, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    skills: List[str] = Field(default_factory=list, max_length=20)
    active: bool = True


class StaffPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = Field(None, max_length=500)   # the rules: business_name()
    email: Optional[str] = Field(None, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    skills: Optional[List[str]] = Field(None, max_length=20)
    active: Optional[bool] = None


class RoomIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    type: Optional[str] = Field(None, max_length=60)
    location: Optional[str] = Field(None, max_length=120)


class RoomPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Optional[str] = Field(None, max_length=500)   # the rules: business_name()
    type: Optional[str] = Field(None, max_length=60)
    location: Optional[str] = Field(None, max_length=120)


def _skills(fields: Dict[str, Any]) -> Dict[str, Any]:
    if fields.get("skills") is not None:
        skills = [s.strip().lower() for s in fields["skills"] if isinstance(s, str) and s.strip()]
        if any(len(s) > 60 for s in skills):
            raise AppError(400, "bad_skill", "a skill is at most 60 characters")
        fields["skills"] = list(dict.fromkeys(skills))
    return fields


def _id(item_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(item_id)
    except ValueError:
        raise AppError(404, "not_found", "no such item") from None


def _republish_now(bid: uuid.UUID) -> bool:
    """Quietly re-publishes the schedules from today on (once the calendars aren't being written, if they are)."""
    from app.enduser import place, publish
    business = _db(store.business, bid)
    sids = _db(store.published_schedules, bid, place.now_local(business["time_zone"]).date())
    if not sids:
        return False
    if publish.start_quiet(bid, sids):
        return True

    def later() -> None:
        import time
        for _ in range(120):                       # up to ten minutes
            time.sleep(5)
            if publish.start_quiet(bid, sids):
                return
        log.warning("re-publishing after a staff change gave up: the calendars stayed busy")
    import threading
    threading.Thread(target=later, daemon=True, name=f"republish-staff-{bid}").start()
    return True


def join(bid: uuid.UUID, person: Dict[str, Any]) -> None:
    """A new staff member joins the weeks already built: available for the next booking or change from today."""
    from app.enduser import place as P
    from app.enduser import schedule as S
    if person.get("active", True):
        today = P.now_local(_db(store.business, bid)["time_zone"]).date()
        _db(store.join_schedules, bid, S.people([{**person, "active": True}])[0], today)


def _crud(kind: str, model_in, model_patch) -> None:
    @router.get(f"/{kind}", name=f"list_{kind}")
    def list_(who: Dict[str, Any] = Depends(signed_in)):
        return {kind: _db(store.list_items, kind, who["business_id"])}

    @router.post(f"/{kind}", status_code=201, name=f"add_{kind}")
    def add(body: model_in, who: Dict[str, Any] = Depends(signed_in)):  # type: ignore[valid-type]
        out = _db(store.add_item, kind, who["business_id"], _skills(body.model_dump()))
        if kind == "staff":
            join(who["business_id"], out)
        return out

    @router.patch(f"/{kind}/{{item_id}}", name=f"update_{kind}")
    def update(item_id: str, body: model_patch, who: Dict[str, Any] = Depends(signed_in)):  # type: ignore[valid-type]
        bid = who["business_id"]
        before = next((x for x in _db(store.list_items, kind, bid) if str(x["id"]) == item_id), None)
        out = _db(store.update_item, kind, bid, _id(item_id), _skills(body.model_dump(exclude_unset=True)))
        if out is None:
            raise AppError(404, "not_found", f"no such {kind[:-1] if kind == 'rooms' else 'staff member'}")
        if kind == "staff" and before and any((before.get(k) or None) != (out.get(k) or None) for k in ("email", "name")):
            # their shift events change now, not at the next publish: a removed or changed email comes off them
            # (Google drops the event from that calendar; nobody is emailed), a new name shows in their titles
            out = {**out, "republishing": _republish_now(bid)}
        return out

    @router.delete(f"/{kind}/{{item_id}}", name=f"delete_{kind}")
    def delete(item_id: str, who: Dict[str, Any] = Depends(signed_in)):
        if not _db(store.delete_item, kind, who["business_id"], _id(item_id)):
            raise AppError(404, "not_found", f"no such {kind[:-1] if kind == 'rooms' else 'staff member'}")
        return {"deleted": item_id}


_crud("staff", StaffIn, StaffPatch)
_crud("rooms", RoomIn, RoomPatch)


# -- operator diagnostics (registered in main.py behind the operator key) ------------------------------------
def connection_check(email: str) -> Dict[str, Any]:
    """Is this user's Google connection stored and usable? Never returns a token: whether one is stored, whether
    it decrypts with APP_TOKEN_KEY, and whether Google accepts it for a fresh access token."""
    who = _db(store.business_of_email, email)
    if who is None:
        raise AppError(404, "not_found", "no user with that email")
    bid = who["business_id"]
    c = _db(store.connection, bid)
    out: Dict[str, Any] = {"user": {"created_at": who["created_at"], "last_login_at": who["last_login_at"]},
                           "business": _db(store.business, bid), "connection": None}
    if c is None:
        return out
    try:
        decrypts = _db(store.refresh_token, bid) is not None
    except Exception:   # noqa: BLE001 - e.g. APP_TOKEN_KEY changed since the token was stored
        decrypts = False
    access = "not_tried"
    if decrypts and c["status"] == "ok":
        connection.forget(bid)
        try:
            connection.access_token(bid)
            access = "ok"
        except connection.NeedsReconnect:
            access = "needs_reconnect"
        except Exception as exc:  # noqa: BLE001
            access = f"error: {type(exc).__name__}"
    out["connection"] = {"status": c["status"], "google_email": c["email"], "scopes": c["scopes"],
                         "token_stored": c["has_token"], "token_decrypts": decrypts, "calendar_access": access,
                         "updated_at": c["updated_at"]}
    return out


# -- CORS for the Lovable app (only its own origins, only on /app/) ---------------------------------------
async def cors(request: Request, call_next):
    origin = request.headers.get("origin")
    allowed = bool(origin) and request.url.path.startswith("/app/") and origin.rstrip("/") in config.frontend_origins()
    if allowed and request.method == "OPTIONS" and request.headers.get("access-control-request-method"):
        resp: Response = Response(status_code=204)
    else:
        resp = await call_next(request)
    if allowed:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, PUT, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        resp.headers["Access-Control-Max-Age"] = "600"
    return resp


from app.enduser import schedule_api  # noqa: E402,F401  (milestone 2 routes on the same router)
from app.enduser import appointments_api  # noqa: E402,F401  (section 7: customer appointments)
from app.enduser import chat_api  # noqa: E402,F401  (section 7 step C: requests in plain English)
from app.enduser import horizon_api  # noqa: E402,F401  (the rolling horizon and the needs-you list)
from app.enduser import watch  # noqa: E402,F401  (Google push notifications for our calendars)
from app.enduser import automations_api  # noqa: E402,F401  (the waiting list, the log, undo)
from app.enduser import thread  # noqa: E402,F401  (the conversation as one thread)
from app.enduser import sms  # noqa: E402,F401  (texting: the same thread by SMS)
