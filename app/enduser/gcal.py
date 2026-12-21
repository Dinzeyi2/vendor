"""Google Calendar API calls for the end-user app (scope calendar.app.created: only calendars we created).

Every request goes through `_request`, which tests replace with a fake Google Calendar. Rate limits (429, 403
rateLimitExceeded) are retried with backoff; an expired access token is refreshed once.
"""
from __future__ import annotations

import random
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.enduser import connection

API = "https://www.googleapis.com/calendar/v3"
RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}


class CalendarError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class Gone(CalendarError):
    """404 or 410: the calendar or event no longer exists in Google (deleted by hand)."""


def _request(method: str, url: str, token: str, body: Optional[Dict[str, Any]] = None,
             params: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, Any]]:
    import httpx
    r = httpx.request(method, url, headers={"Authorization": f"Bearer {token}"}, json=body, params=params, timeout=30)
    try:
        return r.status_code, (r.json() if r.content else {})
    except ValueError:
        return r.status_code, {}


def _reason(body: Dict[str, Any]) -> str:
    errs = (body.get("error") or {}).get("errors") or [{}]
    return errs[0].get("reason", "") if isinstance(errs, list) and errs else ""


class Client:
    def __init__(self, business_id: uuid.UUID, sleep: Optional[Callable[[float], None]] = None):
        self.business_id = business_id
        self.sleep = sleep or time.sleep
        self.calls = 0

    def call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None,
             params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        refreshed = False
        for attempt in range(7):
            self.calls += 1
            st, out = _request(method, API + path, connection.access_token(self.business_id), body, params)
            if st in (200, 201, 204):
                return out
            if st == 401 and not refreshed:
                connection.forget(self.business_id)
                refreshed = True
                continue
            if st == 429 or (st == 403 and _reason(out) in RATE_REASONS) or st >= 500:
                self.sleep(min(32.0, 2 ** attempt) + random.random())
                continue
            message = (out.get("error") or {}).get("message", "") if isinstance(out.get("error"), dict) else str(out)
            if st in (404, 410):
                raise Gone(st, message)
            raise CalendarError(st, message)
        raise CalendarError(429, "Google kept answering 'rate limit exceeded'")

    # -- calendars --------------------------------------------------------------------------------------
    def create_calendar(self, summary: str, time_zone: str, description: str = "") -> str:
        return self.call("POST", "/calendars", {"summary": summary, "timeZone": time_zone,
                                                "description": description})["id"]

    def calendar_exists(self, calendar_id: str) -> bool:
        return self.calendar(calendar_id) is not None

    def calendar(self, calendar_id: str) -> Optional[Dict[str, Any]]:
        """The calendar's settings (summary, description...), or None when it was deleted."""
        try:
            return self.call("GET", f"/calendars/{_q(calendar_id)}")
        except Gone:
            return None

    def describe_calendar(self, calendar_id: str, description: str) -> None:
        self.call("PATCH", f"/calendars/{_q(calendar_id)}", {"description": description})

    def rename_calendar(self, calendar_id: str, summary: str) -> None:
        self.call("PATCH", f"/calendars/{_q(calendar_id)}", {"summary": summary})

    def delete_calendar(self, calendar_id: str) -> None:
        try:
            self.call("DELETE", f"/calendars/{_q(calendar_id)}")
        except Gone:
            pass

    # -- events -------------------------------------------------------------------------------------------
    # send: Google's sendUpdates. "none" unless the app decides this one change must reach its guests.
    def insert_event(self, calendar_id: str, event: Dict[str, Any], send: str = "none") -> str:
        return self.call("POST", f"/calendars/{_q(calendar_id)}/events", event, {"sendUpdates": send})["id"]

    def update_event(self, calendar_id: str, event_id: str, event: Dict[str, Any], send: str = "none") -> None:
        self.call("PUT", f"/calendars/{_q(calendar_id)}/events/{_q(event_id)}", event, {"sendUpdates": send})

    def delete_event(self, calendar_id: str, event_id: str, send: str = "none") -> None:
        try:
            self.call("DELETE", f"/calendars/{_q(calendar_id)}/events/{_q(event_id)}", None, {"sendUpdates": send})
        except Gone:
            pass

    def list_events(self, calendar_id: str, time_min: str, time_max: str) -> List[Dict[str, Any]]:
        out, token = [], None
        while True:
            params = {"timeMin": time_min, "timeMax": time_max, "singleEvents": "true", "maxResults": "2500",
                      "showDeleted": "false"}
            if token:
                params["pageToken"] = token
            page = self.call("GET", f"/calendars/{_q(calendar_id)}/events", None, params)
            out += page.get("items", [])
            token = page.get("nextPageToken")
            if not token:
                return out


    # -- watching for changes (push notifications + incremental sync) -----------------------------------
    def watch_events(self, calendar_id: str, channel_id: str, address: str, token: str,
                     ttl_seconds: int) -> Dict[str, Any]:
        """Asks Google to POST to `address` whenever an event of this calendar changes: {resourceId, expiration}.
        Each notification carries no content, only the channel id, our `token` and a resource state."""
        return self.call("POST", f"/calendars/{_q(calendar_id)}/events/watch",
                         {"id": channel_id, "type": "web_hook", "address": address, "token": token,
                          "params": {"ttl": str(ttl_seconds)}})

    def stop_channel(self, channel_id: str, resource_id: str) -> None:
        try:
            self.call("POST", "/channels/stop", {"id": channel_id, "resourceId": resource_id})
        except Gone:
            pass

    def changes(self, calendar_id: str, sync_token: Optional[str]) -> Tuple[List[Dict[str, Any]], str]:
        """The events changed since `sync_token` (deleted ones too, status 'cancelled'), and the next token.
        Without a token: every event, and the first token. A token Google no longer accepts raises Gone (410):
        start again without one."""
        out, page = [], None
        while True:
            params = {"showDeleted": "true", "maxResults": "2500"}
            if sync_token:
                params["syncToken"] = sync_token
            if page:
                params["pageToken"] = page
            got = self.call("GET", f"/calendars/{_q(calendar_id)}/events", None, params)
            out += got.get("items", [])
            page = got.get("nextPageToken")
            if not page:
                return out, got.get("nextSyncToken", "")


def _q(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")
