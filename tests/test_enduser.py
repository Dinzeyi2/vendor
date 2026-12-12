"""The end-user app, milestone 1: "Continue with Google" (one consent for the account and the calendar),
sessions, the business, staff and rooms. Real local Postgres (pgserver), fake Google (no network)."""
import base64
import hashlib
import json
import os
import secrets
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app import db
from app.enduser import config, crypto, google, store
from app.main import app

pgserver = pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

client = TestClient(app)
APP = "https://app.example.com"
CLIENT_ID = "test-client.apps.googleusercontent.com"
CAL = config.CALENDAR_SCOPE


@pytest.fixture(scope="module")
def database_url():
    data = Path(__file__).resolve().parent.parent / ".runtimes" / "pgdata"
    srv = pgserver.get_server(str(data), cleanup_mode=None)
    name = "t_" + uuid.uuid4().hex[:12]
    with psycopg.connect(srv.get_uri(), autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    base = srv.get_uri().rsplit("/", 1)[0]
    yield f"{base}/{name}"
    db.close()
    with psycopg.connect(srv.get_uri(), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


class FakeGoogle:
    """Google's token and revoke endpoints. `grant(...)` decides what the next consent returns."""

    def __init__(self):
        self.codes, self.challenges, self.revoked, self.refresh_ok = {}, {}, [], set()
        self.next = None

    def grant(self, sub, email, scopes=("openid", "email", "profile", CAL), refresh=True, aud=CLIENT_ID,
              name="Ana Owner"):
        self.next = {"sub": sub, "email": email, "scopes": list(scopes), "refresh": refresh, "aud": aud, "name": name}

    def consent(self, auth_location):
        """The user approves on Google's screen: returns the callback query Google would send."""
        q = parse_qs(urlparse(auth_location).query)
        code = "code-" + secrets.token_hex(8)
        self.codes[code] = dict(self.next)
        self.challenges[code] = q["code_challenge"][0]
        return {"state": q["state"][0], "code": code}

    def __call__(self, url, data):
        if url == google.REVOKE_URL:
            self.revoked.append(data["token"])
            return 200, {}
        assert data["client_id"] == CLIENT_ID and data["client_secret"] == "test-secret"
        if data["grant_type"] == "refresh_token":
            if data["refresh_token"] in self.refresh_ok:
                return 200, {"access_token": "ya29.x", "expires_in": 3599, "scope": CAL}
            return 400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."}
        g = self.codes.pop(data["code"], None)
        if g is None:
            return 400, {"error": "invalid_grant"}
        want = self.challenges.pop(data["code"])
        got = base64.urlsafe_b64encode(hashlib.sha256(data["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        assert got == want, "PKCE verifier doesn't match the challenge"
        claims = {"iss": "https://accounts.google.com", "aud": g["aud"], "sub": g["sub"], "email": g["email"],
                  "email_verified": True, "name": g["name"], "exp": time.time() + 3600}
        idt = "e30." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".sig"
        out = {"access_token": "ya29.x", "expires_in": 3599, "id_token": idt, "scope": " ".join(g["scopes"])}
        if g["refresh"]:
            out["refresh_token"] = "1//refresh-" + secrets.token_hex(6)
            self.refresh_ok.add(out["refresh_token"])
        return 200, out


@pytest.fixture
def fake(monkeypatch, database_url):
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://api.example.com/app/v1/auth/google/callback")
    monkeypatch.setenv("APP_FRONTEND_ORIGINS", f"{APP}, http://localhost:5173")
    monkeypatch.setenv("APP_TOKEN_KEY", base64.b64encode(os.urandom(32)).decode())
    f = FakeGoogle()
    monkeypatch.setattr(google, "_post", f)
    return f


def start(return_to=f"{APP}/welcome", tz="Europe/Paris", **more):
    return client.get("/app/v1/auth/google/start", params={"return_to": return_to, "tz": tz, **more},
                      follow_redirects=False)


def sign_in(fake, sub=None, email=None, business_name=None, **grant):
    """The whole flow; returns (session token, the final redirect's query)."""
    sub = sub or "sub-" + secrets.token_hex(6)
    fake.grant(sub, email or f"{sub}@example.com", **grant)
    r = start(**({"business_name": business_name} if business_name else {}))
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    for _ in range(2):          # Google, then (at most once) Google again asking for consent
        cb = client.get("/app/v1/auth/google/callback", params=fake.consent(loc), follow_redirects=False)
        assert cb.status_code == 302, cb.text
        loc = cb.headers["location"]
        if loc.startswith(APP):
            break
    q = parse_qs(urlparse(loc).query)
    if "login_code" not in q:
        return None, q
    s = client.post("/app/v1/auth/session", json={"login_code": q["login_code"][0]})
    assert s.status_code == 200, s.text
    return s.json()["token"], q


def auth(token):
    return {"Authorization": f"Bearer {token}"}


# -- sign-in -------------------------------------------------------------------------------------------
def test_without_settings_the_app_says_so(monkeypatch):
    for k in ("GOOGLE_CLIENT_ID", "APP_TOKEN_KEY"):
        monkeypatch.delenv(k, raising=False)
    r = client.get("/app/v1/me", headers=auth("x"))
    assert r.status_code == 503 and r.json()["error"] == "app_not_configured"


def test_one_consent_creates_the_account_and_connects_the_calendar(fake, database_url):
    r = start()
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert r.headers["location"].startswith(google.AUTH_URL)
    assert q["scope"][0].split() == ["openid", "email", "profile", CAL]
    assert q["access_type"] == ["offline"] and q["prompt"] == ["select_account"]
    assert q["code_challenge_method"] == ["S256"] and q["client_id"] == [CLIENT_ID]
    token, back = sign_in(fake, sub="g-ana", email="ana@clinic.example", name="Ana Owner")
    assert token.startswith("cas_") and set(back) == {"login_code"}
    me = client.get("/app/v1/me", headers=auth(token)).json()
    assert me["user"]["email"] == "ana@clinic.example" and me["user"]["name"] == "Ana Owner"
    assert me["business"]["name"] == "Ana Owner's business" and me["business"]["time_zone"] == "Europe/Paris"
    assert me["calendar"] == {"status": "ok", "email": "ana@clinic.example"}
    bid = uuid.UUID(me["business"]["id"])
    stored = store.refresh_token(bid)
    assert stored in fake.refresh_ok                             # the refresh token round-trips...
    with psycopg.connect(database_url) as conn:                  # ...and is stored encrypted
        raw = conn.execute("SELECT refresh_token_enc FROM app_google_connections WHERE business_id = %s",
                           (bid,)).fetchone()[0]
    assert stored.encode() not in bytes(raw)
    with pytest.raises(Exception):
        crypto.decrypt(raw, str(uuid.uuid4()))                   # bound to its business


def test_a_returning_user_keeps_their_account_and_token(fake):
    token, _ = sign_in(fake, sub="g-ret", email="ret@example.com")
    bid = uuid.UUID(client.get("/app/v1/me", headers=auth(token)).json()["business"]["id"])
    first = store.refresh_token(bid)
    token2, _ = sign_in(fake, sub="g-ret", email="ret@example.com", refresh=False)   # Google sends none this time
    me = client.get("/app/v1/me", headers=auth(token2)).json()
    assert me["business"]["id"] == str(bid) and me["calendar"]["status"] == "ok"
    assert store.refresh_token(bid) == first


def test_no_token_on_file_sends_the_user_through_consent_once(fake):
    token, _ = sign_in(fake, sub="g-dis", email="dis@example.com")
    client.delete("/app/v1/google", headers=auth(token))
    fake.grant("g-dis", "dis@example.com", refresh=False)
    cb = client.get("/app/v1/auth/google/callback", params=fake.consent(start().headers["location"]),
                    follow_redirects=False)
    again = parse_qs(urlparse(cb.headers["location"]).query)
    assert cb.headers["location"].startswith(google.AUTH_URL) and again["prompt"] == ["consent"]
    fake.grant("g-dis", "dis@example.com", refresh=True)
    cb = client.get("/app/v1/auth/google/callback", params=fake.consent(cb.headers["location"]), follow_redirects=False)
    code = parse_qs(urlparse(cb.headers["location"]).query)["login_code"][0]
    token = client.post("/app/v1/auth/session", json={"login_code": code}).json()["token"]
    assert client.get("/app/v1/me", headers=auth(token)).json()["calendar"]["status"] == "ok"


def test_an_unticked_calendar_still_signs_in(fake):
    token, _ = sign_in(fake, scopes=("openid", "email", "profile"), refresh=False)
    assert client.get("/app/v1/me", headers=auth(token)).json()["calendar"]["status"] == "not_granted"


def test_return_to_must_be_the_app(fake):
    for bad in ("https://evil.example/x", "javascript:alert(1)", "http://app.example.com/x",
                "https://user:pw@app.example.com/x"):
        r = start(return_to=bad)
        assert r.status_code == 400 and r.json()["error"] == "bad_return_to", bad
    assert start(return_to="http://localhost:5173/x").status_code == 302


def test_states_and_login_codes_work_once(fake):
    fake.grant("g-once", "once@example.com")
    params = fake.consent(start().headers["location"])
    cb = client.get("/app/v1/auth/google/callback", params=params, follow_redirects=False)
    assert cb.status_code == 302
    again = client.get("/app/v1/auth/google/callback", params=params, follow_redirects=False)
    assert again.status_code == 400 and "expired" in again.text
    code = parse_qs(urlparse(cb.headers["location"]).query)["login_code"][0]
    assert client.post("/app/v1/auth/session", json={"login_code": code}).status_code == 200
    r = client.post("/app/v1/auth/session", json={"login_code": code})
    assert r.status_code == 401 and r.json()["error"] == "bad_login_code"


def test_cancel_and_bad_tokens_go_back_to_the_app_with_an_error(fake):
    params = {"state": parse_qs(urlparse(start().headers["location"]).query)["state"][0], "error": "access_denied"}
    cb = client.get("/app/v1/auth/google/callback", params=params, follow_redirects=False)
    assert cb.headers["location"] == f"{APP}/welcome?error=access_denied"
    _, q = sign_in(fake, aud="someone-else")
    assert q == {"error": ["google_bad_id_token"]}


# -- sessions ---------------------------------------------------------------------------------------
def test_sessions_are_required_and_end_on_logout(fake):
    assert client.get("/app/v1/me").json()["error"] == "not_signed_in"
    assert client.get("/app/v1/me", headers=auth("cas_nonsense")).status_code == 401
    token, _ = sign_in(fake)
    assert client.get("/app/v1/me", headers=auth(token)).status_code == 200
    assert client.post("/app/v1/auth/logout", headers=auth(token)).json() == {"signed_out": True}
    assert client.get("/app/v1/me", headers=auth(token)).status_code == 401


def test_an_idle_session_expires(fake, database_url):
    token, _ = sign_in(fake)
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("UPDATE app_sessions SET last_used_at = now() - interval '31 days' WHERE token_hash = %s",
                     (hashlib.sha256(token.encode()).hexdigest(),))
    assert client.get("/app/v1/me", headers=auth(token)).status_code == 401


# -- the business, staff and rooms ---------------------------------------------------------------------
def test_the_business_can_be_renamed_and_given_a_time_zone(fake):
    token, _ = sign_in(fake)
    r = client.patch("/app/v1/business", headers=auth(token),
                     json={"name": "Smile Dental", "time_zone": "America/New_York", "country": "us",
                           "group_label": "patient"})
    assert r.status_code == 200 and r.json()["name"] == "Smile Dental" and r.json()["country"] == "US"
    r = client.patch("/app/v1/business", headers=auth(token), json={"time_zone": "Mars/Olympus"})
    assert r.status_code == 400 and r.json()["error"] == "bad_time_zone"
    r = client.patch("/app/v1/business", headers=auth(token), json={"owner_id": "x"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_input"


def test_staff_and_rooms_belong_to_one_business(fake):
    a, _ = sign_in(fake)
    b, _ = sign_in(fake)
    r = client.post("/app/v1/staff", headers=auth(a), json={"name": "James", "email": "mpakaobed90+test3@gmail.com",
                                                            "skills": ["Hygienist", "hygienist", " dentist "]})
    assert r.status_code == 201 and r.json()["skills"] == ["hygienist", "dentist"]
    sid = r.json()["id"]
    room = client.post("/app/v1/rooms", headers=auth(a), json={"name": "Chair 1", "type": "chair",
                                                               "location": "Downtown"}).json()
    assert [x["name"] for x in client.get("/app/v1/staff", headers=auth(a)).json()["staff"]] == ["James"]
    assert client.get("/app/v1/staff", headers=auth(b)).json()["staff"] == []        # another business
    assert client.patch(f"/app/v1/staff/{sid}", headers=auth(b), json={"name": "X"}).status_code == 404
    assert client.delete(f"/app/v1/rooms/{room['id']}", headers=auth(b)).status_code == 404
    r = client.patch(f"/app/v1/staff/{sid}", headers=auth(a), json={"active": False})
    assert r.json()["active"] is False and r.json()["name"] == "James"
    assert client.post("/app/v1/staff", headers=auth(a), json={"name": "Z", "email": "not-an-email"}).status_code == 400
    assert client.delete(f"/app/v1/rooms/{room['id']}", headers=auth(a)).json() == {"deleted": room["id"]}
    assert client.get("/app/v1/rooms", headers=auth(a)).json()["rooms"] == []
    assert client.patch("/app/v1/staff/not-a-uuid", headers=auth(a), json={}).status_code == 404


# -- disconnecting and deleting ---------------------------------------------------------------------------
def test_disconnect_revokes_and_signing_in_reconnects(fake):
    token, _ = sign_in(fake, sub="g-rev", email="rev@example.com")
    bid = uuid.UUID(client.get("/app/v1/me", headers=auth(token)).json()["business"]["id"])
    refresh = store.refresh_token(bid)
    r = client.delete("/app/v1/google", headers=auth(token))
    assert r.json()["calendar"]["status"] == "disconnected" and fake.revoked == [refresh]
    assert store.refresh_token(bid) is None
    token, _ = sign_in(fake, sub="g-rev", email="rev@example.com")
    assert client.get("/app/v1/me", headers=auth(token)).json()["calendar"]["status"] == "ok"


def test_deleting_the_account_removes_everything(fake, database_url):
    token, _ = sign_in(fake)
    client.post("/app/v1/staff", headers=auth(token), json={"name": "James"})
    assert client.delete("/app/v1/account", headers=auth(token)).json() == {"deleted": True}
    assert len(fake.revoked) == 1
    assert client.get("/app/v1/me", headers=auth(token)).status_code == 401
    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT count(*) FROM app_staff s LEFT JOIN app_businesses b ON b.id = s.business_id "
                            "WHERE b.id IS NULL").fetchone()[0] == 0


def test_access_tokens_come_from_the_stored_token_and_a_dead_one_asks_to_reconnect(fake):
    from app.enduser import connection
    token, _ = sign_in(fake)
    bid = uuid.UUID(client.get("/app/v1/me", headers=auth(token)).json()["business"]["id"])
    assert connection.access_token(bid) == "ya29.x"
    connection.forget(bid)
    fake.refresh_ok.clear()                                     # e.g. the user revoked access in Google
    with pytest.raises(connection.NeedsReconnect):
        connection.access_token(bid)
    assert client.get("/app/v1/me", headers=auth(token)).json()["calendar"]["status"] == "needs_reconnect"


# -- CORS --------------------------------------------------------------------------------------------
def test_cors_allows_only_the_app(fake):
    pre = {"Origin": APP, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"}
    r = client.options("/app/v1/me", headers=pre)
    assert r.status_code == 204 and r.headers["access-control-allow-origin"] == APP
    assert "Authorization" in r.headers["access-control-allow-headers"]
    r = client.options("/app/v1/me", headers={**pre, "Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
    r = client.get("/v1/operations", headers={"Origin": APP})           # the rest of the API: no CORS
    assert "access-control-allow-origin" not in r.headers


def test_the_test_landing_page_shows_who_signed_in(fake, monkeypatch):
    monkeypatch.setenv("APP_FRONTEND_ORIGINS", f"{APP}, https://testserver")
    fake.grant("g-page", "page@example.com")
    r = start(return_to="https://testserver/app/v1/auth/done")
    cb = client.get("/app/v1/auth/google/callback", params=fake.consent(r.headers["location"]), follow_redirects=False)
    page = client.get(cb.headers["location"].replace("https://testserver", ""))
    assert page.status_code == 200 and "page@example.com" in page.text and "<b>ok</b>" in page.text
    assert "cas_" not in page.text


def test_the_operator_can_check_a_connection_without_seeing_a_token(fake, monkeypatch):
    monkeypatch.setenv("API_KEY", "operator-test-key")
    token, _ = sign_in(fake, sub="g-diag", email="Diag@Example.com")
    r = client.get("/v1/admin/app/connection", params={"email": "diag@example.com"},
                   headers={"X-API-Key": "operator-test-key"})
    assert r.status_code == 200, r.text
    c = r.json()["connection"]
    assert c["status"] == "ok" and c["token_stored"] and c["token_decrypts"] and c["calendar_access"] == "ok"
    assert c["scopes"] == sorted(["openid", "email", "profile", CAL])
    assert "1//" not in r.text and "ya29" not in r.text
    assert client.get("/v1/admin/app/connection", params={"email": "diag@example.com"},
                      headers={"X-API-Key": "wrong"}).status_code in (401, 403)
    assert client.get("/v1/admin/app/connection", params={"email": "nobody@example.com"},
                      headers={"X-API-Key": "operator-test-key"}).status_code == 404


def test_the_test_page_shows_a_session_only_when_the_server_allows_it(fake, monkeypatch):
    monkeypatch.setenv("APP_FRONTEND_ORIGINS", f"{APP}, https://testserver")

    def page(show):
        fake.grant("g-show", "show@example.com")
        r = start(return_to=f"https://testserver/app/v1/auth/done?show={show}")
        cb = client.get("/app/v1/auth/google/callback", params=fake.consent(r.headers["location"]),
                        follow_redirects=False)
        return client.get(cb.headers["location"].replace("https://testserver", "")).text

    assert "APP_TEST_SESSION=" not in page("session")                  # off unless the server says so
    monkeypatch.setenv("APP_TEST_SESSIONS", "1")
    text = page("session")
    token = text.split("APP_TEST_SESSION=")[1].split("<")[0]
    assert client.get("/app/v1/me", headers=auth(token)).json()["user"]["email"] == "show@example.com"
    assert "APP_TEST_SESSION=" not in page("")
