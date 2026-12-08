"""Cognex Scheduling (native): open slots for live booking. Runs inline in the API process (plain Python, no
solver; see app/scheduling/free_slots.py)."""
from __future__ import annotations

from typing import Any, Dict

from app.scheduling import free_slots as fs


def free_slots(inputs: Dict[str, Any]) -> Dict[str, Any]:
    return fs.free_slots(inputs)


OPERATIONS = {"cognex_booking.free_slots": free_slots}
