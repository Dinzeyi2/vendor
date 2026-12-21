"""Writing a schedule into Google Calendar (a background job), checking it back, and removing our calendars.

Publishing makes the calendars match the schedule for its dates: one calendar per active staff member and per
room (created once, recreated if deleted in Google); events created, updated in place (same key) or deleted;
unchanged events are left alone (content hash). Staff are guests with sendUpdates=none: no email per change.
"""
from __future__ import annotations

import logging
import threading
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dtime, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from app.enduser import brand, connection, gcal, schedule as S, store

log = logging.getLogger("cognex.enduser.publish")
WORKERS = 4


def _ours_outdated(description) -> bool:
    """A calendar description we wrote ("Written by ...") in an older wording; the owner's own words are kept."""
    d = (description or "").strip()
    return d.startswith("Written by ") and d != brand.CALENDAR_DESCRIPTION


def start(business_id: uuid.UUID, schedule_id: uuid.UUID, mode: str = "publish") -> Optional[uuid.UUID]:
    """Queue the job and run it in a background thread; None while another publish is running.
    mode "repair": the events a repair changed reach their guests (see `send_for`)."""
    jid = store.new_publish_job(business_id, schedule_id, mode)
    if jid is not None:
        threading.Thread(target=run, args=(business_id, schedule_id, jid, None, mode), daemon=True,
                         name=f"publish-{jid}").start()
    return jid


def start_quiet(business_id: uuid.UUID, schedule_ids: List[uuid.UUID]) -> bool:
    """Re-publishes these schedules one after another in the background (after a rename): only titles and
    descriptions change, and no event's guest-visible content, so nobody is notified. False while busy."""
    if store.publishing(business_id):
        return False

    def go() -> None:
        import time
        for sid in schedule_ids:
            jid = None
            for _ in range(600):                        # another publish began meanwhile: wait for it (10 min)
                jid = store.new_publish_job(business_id, sid, "publish")
                if jid is not None:
                    break
                time.sleep(1)
            if jid is None:
                log.warning("quiet re-publish of %s gave up: the calendars stayed busy", sid)
                return
            run(business_id, sid, jid, None, "publish")

    threading.Thread(target=go, daemon=True, name=f"republish-{business_id}").start()
    return True


def send_for(kind: str, action: str, mode: str, first_invite: bool = False, seen_changed: bool = True) -> str:
    """Who Google notifies for one change (sendUpdates). Unchanged events are never written, so never notify.
      customer appointment events (kind "business"): the first creation invites its customers; later updates
        and the cancellation always reach them (they change only when the appointment's time, place or
        customers change, or it is cancelled); a re-creation after a hand delete doesn't re-invite
      staff shift events: only in a repair (create, update, delete), so the affected staff are told
      room events (no guests) and everything in a normal publish: none
    An update that leaves the guest-visible content as it was (`seen_changed` False: e.g. only the business
    name in a title changed) never notifies."""
    if action == "update" and not seen_changed:
        return "none"
    if kind == "business":
        return "all" if (action != "create" or first_invite) else "none"
    if kind == "staff" and mode == "repair":
        return "all"
    return "none"


def run(business_id: uuid.UUID, schedule_id: uuid.UUID, jid: uuid.UUID, client: Optional[gcal.Client] = None,
        mode: str = "publish") -> None:
    store.set_job(jid, "running")
    try:
        counts = publish(business_id, schedule_id, client or gcal.Client(business_id), mode, jid)
        store.set_job(jid, "done", counts)
    except connection.NeedsReconnect:
        store.set_job(jid, "error", error="needs_reconnect: sign in with Google again to reconnect the calendar")
    except Exception as exc:  # noqa: BLE001 - reported on the job
        log.exception("publish %s failed", jid)
        store.set_job(jid, "error", error=f"{type(exc).__name__}: {str(exc)[:300]}")


def _owners(business_id: uuid.UUID):
    staff = [s for s in store.list_items("staff", business_id)]
    rooms = store.list_items("rooms", business_id)
    return staff, rooms


def publish(business_id: uuid.UUID, schedule_id: uuid.UUID, client: gcal.Client, mode: str = "publish",
            jid: Optional[uuid.UUID] = None) -> Dict[str, int]:
    business = store.business(business_id)
    sched = store.schedule(business_id, schedule_id)
    if sched is None or sched["status"] == "conflict":
        raise ValueError("this schedule can't be published")
    staff, rooms = _owners(business_id)
    appts = store.appointments(business_id, sched["from"], sched["to"])
    quiet = {f"appt:{a['id']}" for a in store.appointments(business_id, sched["from"], sched["to"], False)
             if a["status"] in ("declined", "removed")}   # they declined, or the owner deleted it in Google
                                                            # (and chose there whether to tell them): not told again
    invited = {a["id"]: bool(a["invited_at"]) for a in appts}
    owners = {("staff", s["id"]): s for s in staff if s["active"]} | {("room", r["id"]): r for r in rooms}
    if any(a.get("customers") for a in appts):          # the customers' own calendar
        owners[("business", business["id"])] = business
    cals = {(k, str(o)): c for (k, o), c in store.calendars(business_id).items()}
    named = store.calendar_names(business_id)
    lock = threading.Lock()

    def calendar_for(kind: str, owner_id: str, fresh: bool = False) -> str:
        with lock:
            name = S.calendar_name(owners[(kind, owner_id)], business)
            if fresh or (kind, owner_id) not in cals:
                cid = client.create_calendar(name, business["time_zone"], brand.CALENDAR_DESCRIPTION)
                store.save_calendar(business_id, kind, uuid.UUID(owner_id), cid, name)
                cals[(kind, owner_id)] = cid
                named[cid] = name
            return cals[(kind, owner_id)]

    links = store.event_links(business_id, sched["from"], sched["to"])
    counts: Counter = Counter()

    def count(what: str) -> None:
        with lock:
            counts[what] += 1

    for kind, owner_id in owners:                       # one calendar per staff member and per room
        cid = cals.get((kind, owner_id))
        info = client.calendar(cid) if cid else None
        if cid and info is None:                        # deleted by hand in Google: make it again, rewrite its events
            calendar_for(kind, owner_id, fresh=True)
            store.drop_calendar_links(business_id, cid)
            links = {k: v for k, v in links.items() if v["calendar_id"] != cid}
        elif info is not None and _ours_outdated(info.get("description")):   # our description, an older wording
            client.describe_calendar(cid, brand.CALENDAR_DESCRIPTION)
        cid = calendar_for(kind, owner_id)
        name = S.calendar_name(owners[(kind, owner_id)], business)
        if named.get(cid) != name:                      # renamed business or staff member: rename the calendar
            client.rename_calendar(cid, name)
            store.set_calendar_name(business_id, cid, name)
            count("renamed")
    wanted = {e["key"]: e for e in S.events(business, [s for s in staff if s["active"]], rooms,
                                            sched["result"].get("schedule", []), appts)}

    def told(e_key: str, kind: str, action: str, send: str, guests: int) -> None:
        if send == "all" and guests:
            store.note(business_id, jid, e_key, action, guests)
            count("notified")

    def put(e: Dict[str, Any]) -> None:
        owner = (e["kind"], e["owner_id"])
        link = links.get(e["key"])
        cid = calendar_for(*owner)
        guests = len(e["body"].get("attendees", []))
        if link and link["hash"] == e["hash"] and link["calendar_id"] == cid:
            count("unchanged")
            return
        if link and link["calendar_id"] == cid:
            try:
                seen = link.get("guest_hash") != e.get("guest_hash")    # unknown (older link): counts as changed
                send = send_for(e["kind"], "update", mode, seen_changed=seen)
                client.update_event(cid, link["event_id"], e["body"], send)
                store.save_link(business_id, e["key"], e["day"], cid, link["event_id"], e["hash"], schedule_id,
                                e.get("guest_hash"), guests)
                told(e["key"], e["kind"], "update", send, guests)
                count("updated")
                return
            except gcal.Gone:                           # deleted by hand: write it again
                pass
        elif link:
            client.delete_event(link["calendar_id"], link["event_id"])
        first = e["kind"] == "business" and not invited.get(e.get("appointment_id"))
        send = send_for(e["kind"], "create", mode, first_invite=first)
        try:
            eid = client.insert_event(cid, e["body"], send)
        except gcal.Gone:                               # the calendar itself was deleted in Google
            cid = calendar_for(*owner, fresh=True)
            eid = client.insert_event(cid, e["body"], send)
        if first:                                       # invited once; a later re-creation doesn't invite again
            store.mark_invited(business_id, uuid.UUID(e["appointment_id"]))
        store.save_link(business_id, e["key"], e["day"], cid, eid, e["hash"], schedule_id, e.get("guest_hash"), guests)
        told(e["key"], e["kind"], "invite" if e["kind"] == "business" else "update", send, guests)
        count("created")

    def drop(key: str) -> None:
        link = links[key]
        kind = {"appt": "business", "staff": "staff", "room": "room"}.get(key.split(":", 1)[0], "room")
        send = "none" if key in quiet else send_for(kind, "delete", mode)
        client.delete_event(link["calendar_id"], link["event_id"], send)
        store.drop_link(business_id, key)
        guests = link.get("guests")
        if guests is None:                              # written before guests were stored: from its owner now
            guests = _guests_of(business_id, key, staff)
        told(key, kind, "cancel", send, guests)         # Google tells the event's guests it was cancelled
        count("deleted")

    with ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(put, wanted.values()))
        list(pool.map(drop, [k for k in links if k not in wanted]))
    store.mark_published(business_id, schedule_id)
    return {**{k: 0 for k in ("created", "updated", "deleted", "unchanged", "notified", "renamed")}, **dict(counts),
            "calendars": len(owners), "google_calls": client.calls}


def _guests_of(business_id: uuid.UUID, key: str, staff: List[Dict[str, Any]]) -> int:
    """Guests of an event whose count wasn't stored: a staff shift has its person (with an email), an appointment
    its customers, a room event nobody."""
    kind, _, rest = key.partition(":")
    owner = rest.split(":", 1)[0]
    if kind == "staff":
        return int(any(str(s["id"]) == owner and s.get("email") for s in staff))
    if kind == "appt":
        try:
            a = store.appointment(business_id, uuid.UUID(owner))
        except ValueError:
            return 0
        return len((a or {}).get("customers") or [])
    return 0


def check(business_id: uuid.UUID, schedule_id: uuid.UUID, client: Optional[gcal.Client] = None) -> Dict[str, Any]:
    """Reads the staff calendars back from Google for the schedule's dates, rebuilds who works which slot from
    the events, and checks it against the schedule and against every rule (the independent checker)."""
    from app.scheduling import check as checker
    from app.scheduling.problem import parse
    client = client or gcal.Client(business_id)
    business = store.business(business_id)
    sched = store.schedule(business_id, schedule_id)
    staff, _ = _owners(business_id)
    cals = store.calendars(business_id)
    tz = ZoneInfo(business["time_zone"])
    t0 = datetime.combine(sched["from"], dtime(0), tz).isoformat()
    t1 = datetime.combine(sched["to"] + timedelta(days=1), dtime(0), tz).isoformat()
    by_staff = {}
    found = 0
    for s in staff:
        cid = cals.get(("staff", uuid.UUID(s["id"])))
        if cid and s["active"]:
            evs = client.list_events(cid, t0, t1)
            found += len(evs)
            by_staff[s["ref"]] = evs
    got = S.assignments_from_events(by_staff)
    want: Dict[str, List[str]] = {}
    for r in sched["result"].get("schedule", []):
        want.setdefault(r["slot"], []).append(r["person"])
    same = {k: sorted(v) for k, v in got.items()} == {k: sorted(v) for k, v in want.items()}
    p = parse(sched["request"], internal=True)   # absences are internal unavailable rules
    local = checker.check(p, got)
    return {"events_read": found, "matches_schedule": same,
            "rules_broken": [v["words"] for v in local["violations"]],
            "slots": len(want)}


def remove_calendars(business_id: uuid.UUID, client: Optional[gcal.Client] = None) -> int:
    """Deletes every calendar we created for this business from Google, and forgets them."""
    client = client or gcal.Client(business_id)
    cals = store.calendars(business_id)
    for cid in cals.values():
        client.delete_calendar(cid)
    store.forget_calendars(business_id)
    return len(cals)
