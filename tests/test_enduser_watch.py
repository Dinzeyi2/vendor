"""Watching our Google calendars for changes (push channels + incremental sync): only the channel's own token is
accepted, what changed since the last sync is read (a customer's decline too), an expired sync token starts again,
and what Google refuses is reported per calendar. Fake Google Calendar; customers use only +test addresses."""
import time
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app import db
from app.enduser import gcal
from app.enduser import place as P
from app.main import app
from test_enduser import FakeGoogle, auth, database_url, fake, sign_in  # noqa: F401  (fixtures)
from test_enduser_m2 import WEEK, FakeCalendar, model_says, publish  # noqa: F401
from test_enduser_place import ANNA, clinic

client = TestClient(app)


class WatchedCalendar(FakeCalendar):
    """The fake Google Calendar plus push channels, sync tokens and guests answering invites."""

    def __init__(self):
        super().__init__()
        self.log, self.watches, self.stopped, self.refuse_watch, self.expired = {}, [], [], False, set()

    def changed(self, cid, eid):
        self.log.setdefault(cid, []).append(eid)

    def __call__(self, method, url, token, body=None, params=None):
        from urllib.parse import unquote
        path = unquote(url.split("/calendar/v3", 1)[1])
        parts = path.strip("/").split("/")
        if parts == ["channels", "stop"]:
            self.stopped.append(body["id"])
            return 204, {}
        if len(parts) == 4 and parts[3] == "watch":
            if self.refuse_watch:
                return 403, {"error": {"message": "Push notifications are not supported by this resource."}}
            self.watches.append({"calendar": parts[1], **body})
            return 200, {"kind": "api#channel", "id": body["id"], "resourceId": "res-" + parts[1][:6],
                         "expiration": str(int((time.time() + 7 * 86400) * 1000))}
        if len(parts) == 3 and method == "GET" and (params or {}).get("showDeleted") == "true":
            cid, events = parts[1], self.cals[parts[1]]["events"]
            log = self.log.get(cid, [])
            if "syncToken" not in params:
                items = [{"id": k, **v} for k, v in events.items()]
            else:
                since = int(params["syncToken"].split("|")[1])
                if params["syncToken"] in self.expired:
                    return 410, {"error": {"message": "Sync token is no longer valid, a full sync is required."}}
                ids = list(dict.fromkeys(log[since:]))
                items = [{"id": e, **events[e]} if e in events else {"id": e, "status": "cancelled"} for e in ids]
            self.issued = getattr(self, "issued", 0) + 1                # every token Google gives is new
            return 200, {"items": items, "nextSyncToken": f"{cid}|{len(log)}|{self.issued}"}
        st, out = super().__call__(method, url, token, body, params)
        if len(parts) == 3 and method == "POST" and st == 200:
            self.stamp(parts[1], out["id"])
            self.changed(parts[1], out["id"])
        elif len(parts) == 4 and method in ("PUT", "DELETE") and st in (200, 204):
            self.stamp(parts[1], parts[3])
            self.changed(parts[1], parts[3])
        return st, out

    def stamp(self, cid, eid, later=0):
        """Google's `updated`: when the event last changed (ours: now; the owner's own edit: `later` s from now)."""
        from datetime import datetime, timedelta, timezone
        if eid in self.cals[cid]["events"]:
            t = datetime.now(timezone.utc) + timedelta(seconds=later)
            self.cals[cid]["events"][eid]["updated"] = t.isoformat().replace("+00:00", "Z")

    def answer(self, email, response):
        """A guest answers an invite (in Gmail): their response shows on our copy of the event."""
        for cid, c in self.cals.items():
            for eid, e in c["events"].items():
                for a in e.get("attendees") or []:
                    if a["email"] == email:
                        a["responseStatus"] = response
                        self.changed(cid, eid)
                        return eid
        raise AssertionError(f"no invite to {email}")


@pytest.fixture
def cal(monkeypatch, fake):  # noqa: F811
    c = WatchedCalendar()
    monkeypatch.setattr(gcal, "_request", c)
    monkeypatch.setattr(gcal.time, "sleep", lambda s: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    return c


@pytest.fixture(autouse=True)
def before_the_week(monkeypatch):
    monkeypatch.setattr(P, "now_local", lambda tz: datetime(2026, 3, 1, 8, 0))


def op(action, email, key="op-key"):
    return client.post(f"/v1/admin/app/watch/{action}", headers={"X-API-Key": key}, json={"email": email})


def push(channel, token, state="exists", n="2"):
    return client.post("/app/v1/google/push", headers={"X-Goog-Channel-ID": channel, "X-Goog-Channel-Token": token,
                                                      "X-Goog-Resource-State": state, "X-Goog-Message-Number": n})


def setup(fake, cal, monkeypatch):  # noqa: F811
    monkeypatch.setenv("API_KEY", "op-key")
    h, staff, rooms = clinic(fake, cal, monkeypatch)
    email = client.get("/app/v1/me", headers=h).json()["user"]["email"]
    return h, rooms, email


def test_start_watches_every_calendar_and_only_the_channel_token_is_accepted(fake, cal, monkeypatch):  # noqa: F811
    h, rooms, email = setup(fake, cal, monkeypatch)
    assert op("start", email, key="wrong").status_code == 401
    out = op("start", email).json()
    assert out["errors"] == [] and out["address"] == "https://api.example.com/app/v1/google/push"
    names = sorted(c["calendar"] for c in out["channels"])
    assert len(names) == len(cal.cals) and {"staff:Dr. Lee", "staff:Hana", "room:Chair 1"} <= set(names), names
    assert len(cal.watches) == len(cal.cals) and {w["address"] for w in cal.watches} == {out["address"]}
    w = cal.watches[0]
    with db.pool().connection() as conn:                      # only the token's hash is stored
        stored = conn.execute("SELECT token_hash FROM app_watch_channels WHERE id = %s", (uuid.UUID(w["id"]),)
                              ).fetchone()[0]
    assert stored != w["token"] and len(stored) == 64
    assert push(w["id"], w["token"], "sync", "1").status_code == 204
    assert push(w["id"], "not-the-token").status_code == 404
    assert push(str(uuid.uuid4()), w["token"]).status_code == 404
    assert push("not-a-uuid", w["token"]).status_code == 404
    got = {c["channel"]: c for c in op("status", email).json()["channels"]}
    assert got[w["id"]]["received"] == 1 and got[w["id"]]["last_state"] == "sync"
    # starting again replaces the channels; stopping stops them and refuses their notifications
    op("start", email)
    assert w["id"] in cal.stopped and push(w["id"], w["token"]).status_code == 404
    assert op("stop", email).json()["stopped"] == len(cal.cals)
    assert op("status", email).json()["channels"] == []


def test_sync_reads_what_changed_including_a_customers_decline(fake, cal, monkeypatch):  # noqa: F811
    h, rooms, email = setup(fake, cal, monkeypatch)
    r = client.post("/app/v1/appointments", headers=h, json={
        "type": "cleaning", "start": "2026-03-03T13:00", "end": "2026-03-03T13:45", "room_id": rooms[0]["id"],
        "customers": [{"email": ANNA, "name": "Anna Test"}]})
    assert r.status_code == 201, r.text
    from test_enduser_appts import wait_job
    wait_job(h, r.json()["job_id"])
    appt = r.json()["appointment"]["id"]
    op("start", email)
    assert op("sync", email).json() == {"changed": [], "restarted": [], "not_watched": []}
    cal.answer(ANNA, "declined")
    got = op("sync", email).json()["changed"]
    assert [(c["ours"], c["attendees"]) for c in got] == [(f"appt:{appt}", [{"email": ANNA, "response": "declined"}])]
    assert op("sync", email).json()["changed"] == got              # read only: the automations still get it


def test_an_expired_sync_token_starts_again_and_a_refused_watch_is_reported(fake, cal, monkeypatch):  # noqa: F811
    h, rooms, email = setup(fake, cal, monkeypatch)
    op("start", email)
    with db.pool().connection() as conn:
        cal.expired |= {r[0] for r in conn.execute("SELECT sync_token FROM app_calendar_sync").fetchall()}
    out = op("sync", email).json()
    assert len(out["restarted"]) == len(cal.cals)                  # listed again in full (answers count once)
    assert op("sync", email).json()["restarted"] == out["restarted"]    # read only: nothing marked as handled
    cal.refuse_watch = True
    out = op("start", email).json()
    assert out["channels"] == [] and len(out["errors"]) == len(cal.cals)
    assert out["errors"][0]["status"] == 403 and "not supported" in out["errors"][0]["error"]
    assert op("bogus", email).status_code == 400
