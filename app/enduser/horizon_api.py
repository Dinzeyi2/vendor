"""The rolling horizon and the owner's "needs you" list (see horizon.py): GET /app/v1/future,
POST /app/v1/future/apply, GET /app/v1/needs-you. Registered on the same router as api.py."""
import threading
import uuid
from typing import Any, Dict, Set

from fastapi import Depends

from app.enduser import horizon as H
from app.enduser import store
from app.enduser.api import AppError, _db, router, signed_in

_applying: Set[uuid.UUID] = set()
_lock = threading.Lock()


@router.get("/future")
def get_future(who: Dict[str, Any] = Depends(signed_in)):
    """The published weeks from today on (up to date with the rules and hours, or not), what the horizon job and
    "apply to future weeks" did with each week, and whether an apply is running."""
    bid = who["business_id"]
    business = _db(store.business, bid)
    return {"horizon_weeks": business["horizon_weeks"], "applying": bid in _applying,
            "weeks": _db(H.future, bid), "tried": _db(store.week_statuses, bid, H._today(business))}


@router.post("/future/apply", status_code=202)
def apply_future(who: Dict[str, Any] = Depends(signed_in)):
    """Brings the published weeks that start after today up to the current rules and hours, in the background:
    weeks without appointments are rebuilt quietly, weeks with appointments are repaired (the staff whose shifts
    change are told). GET /app/v1/future shows the progress ("applying") and the outcome ("tried")."""
    start_apply(who["business_id"])
    return {"started": True}


def start_apply(bid: uuid.UUID) -> None:
    """Starts "apply to future weeks" in the background (409 busy while calendars are being written)."""
    with _lock:
        if bid in _applying or _db(store.publishing, bid):
            raise AppError(409, "busy", "the calendars are being updated; try again in a moment")
        _applying.add(bid)

    def go():
        try:
            H.apply_future(bid)
        finally:
            with _lock:
                _applying.discard(bid)

    threading.Thread(target=go, daemon=True, name=f"apply-future-{bid}").start()


@router.get("/needs-you")
def needs_you(who: Dict[str, Any] = Depends(signed_in)):
    """What needs the owner: reconnect Google, a failed calendar update, weeks that couldn't be scheduled (with
    why), published weeks that follow old rules or hours (apply them), slots left open because someone is out."""
    return {"items": _db(H.needs_you, who["business_id"])}
