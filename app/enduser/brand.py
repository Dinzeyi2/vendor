"""The product name the owner sees (chat, previews, needs-you, errors, calendar descriptions). `say` is the last
safety net on everything written to the owner: no other product name ever reaches them."""
import re

NAME = "Breachs"
CALENDAR_DESCRIPTION = f"Written by {NAME}"
_OLD = re.compile(r"\bcognex(?: scheduling)?\b", re.I)


def say(text):
    return _OLD.sub(NAME, text) if isinstance(text, str) else text
