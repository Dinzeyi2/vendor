"""Cognex Scheduling (native): rule blocks -> a schedule that keeps every hard rule. Runs in its own worker
process (CP-SAT uses several threads); see app/scheduling/."""
from __future__ import annotations

from typing import Any, Dict

from app.scheduling import solve


def build(inputs: Dict[str, Any]) -> Dict[str, Any]:
    return solve.build(inputs)


OPERATIONS = {"cognex_scheduling.build": build}
