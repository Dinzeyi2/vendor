"""Tokens and cost of every model call: one log line per call (model, purpose, tokens in/out, cache, US dollars) and,
for whoever asks (`collect()`), the calls made in the current request. Prices are US dollars per million tokens from
Anthropic's price list (input, output, cache read); a cache write (5-minute cache) is 1.25x input. A model not in
the list is logged with its tokens and no cost. Never logs the request or the answer."""
from __future__ import annotations

import contextvars
import logging
from typing import Any, Dict, List, Optional

log = logging.getLogger("cognex.ai_usage")

PRICES = {                       # $ per million tokens: input, output, cache read
    "claude-sonnet-5-5": (2.00, 10.00, 0.20),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-sonnet-4-6": (3.00, 15.00, 0.30),
}
CACHE_WRITE = 1.25

_calls: "contextvars.ContextVar[Optional[List[Dict[str, Any]]]]" = contextvars.ContextVar("ai_calls", default=None)


def collect() -> List[Dict[str, Any]]:
    """From now on in this request (context), every call is also added to the returned list."""
    calls: List[Dict[str, Any]] = []
    _calls.set(calls)
    return calls


def cost(model: str, inp: int, out: int, cache_write: int = 0, cache_read: int = 0) -> Optional[float]:
    p = PRICES.get(model) or next((v for k, v in PRICES.items() if model.startswith(k + "-")), None)
    if p is None:
        return None
    return round((inp * p[0] + cache_write * p[0] * CACHE_WRITE + cache_read * p[2] + out * p[1]) / 1e6, 6)


def record(resp: Any, purpose: str) -> Dict[str, Any]:
    """One finished call (any stop reason: every one is billed) -> its usage, logged and collected."""
    u = getattr(resp, "usage", None)
    n = lambda k: int(getattr(u, k, 0) or 0)   # noqa: E731
    model = str(getattr(resp, "model", "") or "")
    call = {"purpose": purpose, "model": model, "input_tokens": n("input_tokens"),
            "cache_write_tokens": n("cache_creation_input_tokens"), "cache_read_tokens": n("cache_read_input_tokens"),
            "output_tokens": n("output_tokens")}
    call["cost_usd"] = cost(model, call["input_tokens"], call["output_tokens"], call["cache_write_tokens"],
                            call["cache_read_tokens"])
    log.info("model call %s: %s in=%d cache_write=%d cache_read=%d out=%d cost=%s", purpose, model,
             call["input_tokens"], call["cache_write_tokens"], call["cache_read_tokens"], call["output_tokens"],
             "?" if call["cost_usd"] is None else f"${call['cost_usd']:.5f}")
    calls = _calls.get()
    if calls is not None:
        calls.append(call)
    return call
