"""Cognex Scheduling (native): plain English -> rule blocks. Runs inline in the API process (one model call
over HTTPS, no solver; see app/scheduling/translate.py)."""
from __future__ import annotations

from typing import Any, Dict

from app.scheduling import translate as tr


def translate(inputs: Dict[str, Any]) -> Dict[str, Any]:
    return tr.translate(inputs)


OPERATIONS = {"cognex_translate.translate": translate}
