"""Per-API-key rate limit for the algorithm endpoints (customer keys; the operator key is exempt).

A sliding one-minute window per key, kept in memory: the API runs as one process (uvicorn, one
replica). RATE_LIMIT_PER_MINUTE sets the limit (default 120 requests per key per minute; 0 = off).
Over the limit: 429 rate_limited with Retry-After, and nothing runs or is charged.
"""
from __future__ import annotations

import collections
import math
import os
import threading
import time
from typing import Deque, Dict, Optional, Tuple

WINDOW_S = 60.0
_lock = threading.Lock()
_hits: Dict[str, Deque[float]] = collections.defaultdict(collections.deque)


def limit() -> int:
    try:
        return max(0, int(os.environ.get("RATE_LIMIT_PER_MINUTE", "120")))
    except ValueError:
        return 120


def check(key_id: str, now: Optional[float] = None) -> Tuple[bool, int, int, float]:
    """Count one request for this key: (allowed, limit, remaining, seconds until a slot frees up)."""
    cap = limit()
    if cap == 0:
        return True, 0, 0, 0.0
    now = time.monotonic() if now is None else now
    with _lock:
        q = _hits[key_id]
        while q and q[0] <= now - WINDOW_S:
            q.popleft()
        if len(q) >= cap:
            return False, cap, 0, max(0.0, q[0] + WINDOW_S - now)
        q.append(now)
        if len(_hits) > 100_000:   # forget idle keys
            for k in [k for k, v in _hits.items() if not v or v[-1] <= now - WINDOW_S][:50_000]:
                _hits.pop(k, None)
        return True, cap, cap - len(q), 0.0


def headers(cap: int, remaining: int, retry: float) -> Dict[str, str]:
    out = {"X-RateLimit-Limit": str(cap), "X-RateLimit-Remaining": str(remaining)}
    if retry:
        out["Retry-After"] = str(max(1, math.ceil(retry)))
    return out


def reset() -> None:   # tests
    with _lock:
        _hits.clear()
