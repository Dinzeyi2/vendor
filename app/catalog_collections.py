"""Catalog collections: a named subset of the catalog for one product (e.g. "scheduling").

A collection only narrows what `GET /v1/operations?collection=NAME` lists; nothing is deleted, hidden
from the full catalog or blocked in /v1/execute, and GitHub imports work as before. Items, in the order
the product wants them listed:
  {"operation": "text.similarity"}        a built-in, published or imported operation by name
  {"repo": "google/or-tools"}             the operation imported from that repository: a published import
                                          of it, else the caller's newest Ready import of it
  {"repo": "PyVRP/PyVRP", "operation": "pyvrp.penalised_cost"}   that repo, that exact operation
Collections are stored in Postgres (`catalog_collections`) and edited with the operator key
(`PUT /v1/admin/collections/{name}`).
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Dict, List, Optional

from app import db

NAME = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
OPERATION = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")
MAX_ITEMS = 200
TTL_S = 10.0

_lock = threading.Lock()
_cache: Dict[str, Any] = {}


class CollectionError(ValueError):
    pass


def validate(name: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """{"title", "items"} checked; raises CollectionError with a message for the operator."""
    if not NAME.match(name or ""):
        raise CollectionError("a collection name is 1-40 lower-case letters, digits, '-' or '_', starting with a letter")
    items = body.get("items")
    if not isinstance(items, list) or not items or len(items) > MAX_ITEMS:
        raise CollectionError(f"items must be a list of 1-{MAX_ITEMS} entries")
    clean: List[Dict[str, str]] = []
    for i, it in enumerate(items):
        if not isinstance(it, dict) or not set(it) <= {"repo", "operation"} or not it:
            raise CollectionError(f"items[{i}] must be {{\"operation\": NAME}}, {{\"repo\": \"owner/repo\"}} or both")
        if "repo" in it and not (isinstance(it["repo"], str) and REPO.match(it["repo"])):
            raise CollectionError(f"items[{i}].repo must look like owner/repo")
        if "operation" in it and not (isinstance(it["operation"], str) and OPERATION.match(it["operation"])):
            raise CollectionError(f"items[{i}].operation isn't an operation name")
        clean.append({k: it[k] for k in ("repo", "operation") if k in it})
    title = body.get("title")
    if title is not None and (not isinstance(title, str) or len(title) > 200):
        raise CollectionError("title must be text of at most 200 characters")
    return {"title": title or name, "items": clean}


def put(name: str, body: Dict[str, Any]) -> Dict[str, Any]:
    c = validate(name, body)
    import json
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO catalog_collections (name, title, items) VALUES (%s, %s, %s) "
                     "ON CONFLICT (name) DO UPDATE SET title = EXCLUDED.title, items = EXCLUDED.items, "
                     "updated_at = now()", (name, c["title"], json.dumps(c["items"])))
    invalidate()
    return {"name": name, **c}


def delete(name: str) -> bool:
    with db.pool().connection() as conn:
        n = conn.execute("DELETE FROM catalog_collections WHERE name = %s", (name,)).rowcount
    invalidate()
    return bool(n)


def all_collections() -> Dict[str, Dict[str, Any]]:
    now = time.monotonic()
    with _lock:
        if _cache.get("until", 0) > now:
            return _cache["data"]
    with db.pool().connection() as conn:
        rows = conn.execute("SELECT name, title, items FROM catalog_collections ORDER BY name").fetchall()
    data = {n: {"name": n, "title": t, "items": list(items or [])} for n, t, items in rows}
    with _lock:
        _cache.update(until=now + TTL_S, data=data)
    return data


def get(name: str) -> Optional[Dict[str, Any]]:
    return all_collections().get(name)


def invalidate() -> None:
    with _lock:
        _cache.clear()


def select(ops: List[Dict[str, Any]], items: List[Dict[str, str]], repo_of: Dict[str, str],
           newest_first: List[str]) -> List[Dict[str, Any]]:
    """The collection's operations among `ops` (what this caller can run), in the collection's order.
    `repo_of`: operation name -> owner/repo for imported operations; `newest_first`: imported operation
    names, published ones first, then the caller's own from the newest Ready import to the oldest."""
    by_name = {o["operation"]: o for o in ops}
    out: List[Dict[str, Any]] = []
    seen = set()
    rank = {n: i for i, n in enumerate(newest_first)}
    for it in items:
        name = it.get("operation")
        if "repo" in it:
            repo = it["repo"].lower()
            names = [n for n in by_name if repo_of.get(n, "").lower() == repo and (name is None or n == name)]
            names.sort(key=lambda n: rank.get(n, len(rank)))
            name = names[0] if names else None
        if name and name in by_name and name not in seen:
            seen.add(name)
            out.append(by_name[name])
    return out
