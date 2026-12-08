"""Import jobs: submission (with dedupe), persistent status, and the background worker pipeline.

Pipeline (one job at a time per API instance, claimed with FOR UPDATE SKIP LOCKED):
  fetching (the pinned commit, with GitHub submodules) -> reading_license (attribution only; a
  license never blocks) -> analyzing (detect the runtime and build plan, then apply the saved repo
  configuration, if any) -> building (dependencies from the lockfile, then an offline build in the
  sandbox; cached by build key) -> discovering (sandbox: find the operation and a real sample call)
  -> registering -> verifying (a real POST /v1/execute with a short-lived key of the customer) ->
  ready. Any problem -> failed with a specific code and reason; when a repo configuration would
  fix it, the failure lists exactly what is missing plus a configuration template. Only `ready`
  imports are callable, and only by the customer who submitted them (unless published).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import jsonschema

from app import accounts, catalog, db, manifests
from app.imports import (configs, github, installer, licensing, packaging, plan as plans, precheck, profiles,
                         runtimes, sandbox)
from app.imports.github import ImportFailure

log = logging.getLogger("uvicorn.error")

ACTIVE_LIMIT = 3          # queued + running imports per customer
DAILY_LIMIT = 20          # submissions per customer per 24 h
STALE_AFTER_S = 30 * 60   # a running job not finished by then is retried (worker died)
MAX_ATTEMPTS = 3
DISCOVER_TIMEOUT = 180
CALL_DEFAULT_TIMEOUT, CALL_MAX_TIMEOUT = 30, 120
FAILURE_CODES = {"invalid_url", "repo_not_found", "ref_not_found", "repo_empty", "repo_too_large", "github_unavailable",
                 "unsupported_language", "unsupported_build",
                 "no_python_package", "multiple_packages", "unsupported_dependency", "import_failed",
                 "no_callable_function", "multiple_entry_points", "entry_point_not_found", "unsupported_input",
                 "unsupported_output", "test_failed", "verification_failed", "sandbox_unavailable",
                 "sandbox_crashed", "timeout", "internal_error", "needs_configuration", "runtime_not_available",
                 "build_failed", "insufficient_resources", "service_failed", "choose_operation", "invalid_input",
                 "unsupported_requirement"}
CONVERT_RE = re.compile(r"^(tuple|set|ndarray|file|pil|fileobj:rb?|image:(rgb|bgr)|"
                        r"(enum|enumname|obj):[A-Za-z_][\w.]*:[A-Za-z_][\w.]*)$")
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")


def imports_dir() -> Path:
    explicit = os.environ.get("IMPORTS_DIR")
    if explicit:
        return Path(explicit)
    data = Path("/data")
    if data.is_dir() and os.access(data, os.W_OK):
        return data / "imports"
    return Path(tempfile.gettempdir()) / "cognex-imports"


def _slug(s: str, limit: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")[:limit].strip("_")
    return s if s and s[0].isalpha() else ("r" + s)[:limit]


# -- public view of an import -----------------------------------------------------------------------
COLUMNS = ("id, customer_id, repo_url, repo_full_name, commit_sha, entry_point, goal, status, stage, failure_code, "
           "failure_reason, failure_details, operation, manifest, spec, pins, license_spdx, example_response, "
           "created_at, updated_at, ready_at, attempts, published_name, published_summary, published_at, "
           "published_when_to_use, runtime, build_key, config_hash")


def _row(r) -> Dict[str, Any]:
    keys = [c.strip() for c in COLUMNS.split(",")]
    return dict(zip(keys, r))


def public_view(row: Dict[str, Any], base_url: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": str(row["id"]), "repo": row["repo_full_name"], "url": row["repo_url"], "commit": row["commit_sha"],
        "status": row["status"], "stage": row["stage"], "entry_point": row["entry_point"],
        **({"goal": row["goal"]} if row.get("goal") else {}),
        "created_at": row["created_at"], "updated_at": row["updated_at"], "ready_at": row["ready_at"]}
    if row.get("runtime"):
        out["runtime"] = row["runtime"]
    if row["status"] == "failed":
        details = dict(row["failure_details"] or {})
        out["failure"] = {"code": row["failure_code"], "reason": row["failure_reason"]}
        for key in ("missing", "config_template", "runtime"):  # how to fix it, when a configuration can
            if key in details:
                out["failure"][key] = details.pop(key)
        if details:
            out["failure"]["details"] = details
    m = row.get("manifest")
    if row["status"] == "ready" and m:
        body = {"tasks": [{"id": "1", "operation": row["operation"], "inputs": m["example"]["inputs"]}]}
        out.update({
            "operation": row["operation"], "summary": m["summary"],
            "function": (row.get("spec") or {}).get("signature"),
            "input_schema": m["input_schema"],
            "output_schema": m.get("output_schema"),
            "worker_profile": (row.get("spec") or {}).get("profile", "standard"),
            **({"assets_source": row["spec"]["assets_source"]} if (row.get("spec") or {}).get("assets_source") else {}),
            **({"verified_asset": row["spec"]["verified_asset"]} if (row.get("spec") or {}).get("verified_asset") else {}),
            **{k: row["spec"][k] for k in ("alternatives", "package_source", "entry_point_ignored", "path",
                                           "pinned_from", "suggested_operation", "operation_changed")
               if (row.get("spec") or {}).get(k)},
            **({"generated_attempts": row["spec"]["generated"]} if (row.get("spec") or {}).get("generated") else {}),
            **({"goal_unmet": True} if goal_unmet(row.get("spec"), row.get("goal")) else {}),
            # how the operation was found; an auto-wrapped one shows the generated code it runs
            **({"auto_wrapped": True, "wrapper_code": row["spec"]["wrapper"]}
               if (row.get("spec") or {}).get("wrapper") else {}),
            "license": {"spdx": row["license_spdx"], "copyright": m["built_on"]["copyright"]},
            "example_request": {
                "method": "POST", "url": f"{base_url}/v1/execute",
                "headers": {"Content-Type": "application/json", "X-API-Key": "<your Cognex API key>"},
                "body": body,
                "curl": (f"curl -sS {base_url}/v1/execute \\\n  -H \"Content-Type: application/json\" \\\n"
                         f"  -H \"X-API-Key: $COGNEX_API_KEY\" \\\n  -d '{json.dumps(body)}'")},
            "example_response": _as_example_response(row["example_response"]),
            "plain_english_example": {"tasks": [{"id": "1", "request": m["example"]["request"],
                                                 "data": m["example"]["data"]}]},
            "credits_per_call": catalog.CREDITS_PER_OPERATION})
    if row.get("published_name"):
        out["published"] = {"operation": row["published_name"], "live": bool(row["published_at"] and
                                                                                 row["status"] == "ready"),
                            "published_at": row["published_at"], "summary": row["published_summary"],
                            "when_to_use": row["published_when_to_use"]}
    return out


def _as_example_response(stored: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The verification call's response, with its task id matching example_request ("1")."""
    if not stored:
        return stored
    return {**stored, "results": [{**r, "id": "1"} for r in stored.get("results", [])]}


# -- submission -------------------------------------------------------------------------------------
class SubmitError(Exception):
    def __init__(self, status: int, code: str, reason: str):
        super().__init__(reason)
        self.status, self.code, self.reason = status, code, reason


def submit(customer_id: str, url: str, entry_point: Optional[str] = None,
           retry: bool = False, goal: Optional[str] = None) -> Tuple[Dict[str, Any], bool]:
    """Validate, pin the commit and queue an import. Returns (row, created). Dedupes per commit."""
    if entry_point is not None and not re.fullmatch(r"(?:[A-Za-z_$][A-Za-z0-9_$.]{0,199}|(?:GET|POST|PUT|PATCH|DELETE) /[^\s]{0,200})", entry_point):
        raise SubmitError(400, "invalid_entry_point", "entry_point must be a function, export or command name, or an "
                                                      "HTTP endpoint like 'POST /predict'.")
    try:
        ref = github.parse_url(url)
        commit = github.resolve_commit(ref)
    except ImportFailure as exc:
        status = {"invalid_url": 400, "github_unavailable": 503}.get(exc.code, 422)
        raise SubmitError(status, exc.code, exc.reason) from None
    with db.pool().connection() as conn:
        conn.execute("INSERT INTO customers (id) VALUES (%s) ON CONFLICT (id) DO NOTHING", (customer_id,))
        conn.execute("INSERT INTO credit_accounts (customer_id) VALUES (%s) ON CONFLICT (customer_id) DO NOTHING",
                     (customer_id,))
        conn.execute("SELECT 1 FROM customers WHERE id = %s FOR UPDATE", (customer_id,))
        existing = conn.execute(f"SELECT {COLUMNS} FROM github_imports WHERE customer_id = %s "
                                f"AND lower(repo_full_name) = lower(%s) AND commit_sha = %s",
                                (customer_id, ref.full_name, commit)).fetchone()
        if existing:
            row = _row(existing)
            new_config = row.get("config_hash") is not None and row["config_hash"] != configs.current_hash(ref.full_name)
            rerun_failed = row["status"] == "failed" and (retry or new_config or (entry_point and entry_point !=
                                                                                 row["entry_point"])
                                                          or (goal and goal != row.get("goal")))
            new_goal = row["status"] == "ready" and goal and goal != row.get("goal")   # a different operation wanted
            # Ready with a documented example only because nothing generated for its goal worked: retry tries again
            unmet = row["status"] == "ready" and retry and goal_unmet(row.get("spec"), row.get("goal"))
            if rerun_failed or new_goal or unmet:
                fresh = conn.execute(
                    f"UPDATE github_imports SET status = 'queued', stage = 'queued', failure_code = NULL, "
                    f"failure_reason = NULL, failure_details = NULL, operation = NULL, manifest = NULL, spec = NULL, "
                    f"entry_point = COALESCE(%s, entry_point), goal = COALESCE(%s, goal), attempts = 0, "
                    f"claimed_by = NULL, updated_at = now() "
                    f"WHERE id = %s RETURNING {COLUMNS}", (entry_point, goal, row["id"])).fetchone()
                return _row(fresh), True
            return row, False
        active, today = conn.execute(
            "SELECT count(*) FILTER (WHERE status IN ('queued', 'running')), "
            "count(*) FILTER (WHERE created_at > now() - interval '1 day') FROM github_imports WHERE customer_id = %s",
            (customer_id,)).fetchone()
        if active >= ACTIVE_LIMIT:
            raise SubmitError(429, "too_many_active_imports",
                              f"You already have {active} imports in progress; wait for one to finish.")
        if today >= DAILY_LIMIT:
            raise SubmitError(429, "daily_import_limit", f"At most {DAILY_LIMIT} imports per day.")
        row = conn.execute(
            f"INSERT INTO github_imports (id, customer_id, repo_url, repo_full_name, commit_sha, entry_point, goal) "
            f"VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING {COLUMNS}",
            (uuid.uuid4(), customer_id, ref.url + (f"/tree/{ref.ref}" if ref.ref else ""), ref.full_name, commit,
             entry_point, goal)).fetchone()
    return _row(row), True


def choose_entry_point(import_id: uuid.UUID, entry_point: str) -> Dict[str, Any]:
    """The operator picks one of several plausible entry points: saved as the repo's configuration
    (so every later import of the repo uses it) and that repo's failed imports re-run with it."""
    row = get_any(import_id)
    if row is None:
        raise SubmitError(404, "not_found", "import not found")
    if not re.fullmatch(r"(?:[A-Za-z_$][A-Za-z0-9_$.]{0,199}|(?:GET|POST|PUT|PATCH|DELETE) /[^\s]{0,200})", entry_point):
        raise SubmitError(400, "invalid_entry_point", "entry_point must be a function, export or command name, or an "
                                                      "HTTP endpoint like 'POST /predict'.")
    config = dict(configs.get(row["repo_full_name"]) or {})
    config["entry_point"] = entry_point
    try:
        saved = configs.save(row["repo_full_name"], config)
    except ValueError as exc:
        raise SubmitError(422, "invalid_config", str(exc)) from None
    return {"repo": row["repo_full_name"], "config": saved["config"], "requeued_imports": requeue_failed(row["repo_full_name"])}


def requeue_failed(repo_full_name: str) -> List[str]:
    """After a repo configuration is saved: retry that repo's failed imports (any customer) with it."""
    with db.pool().connection() as conn:
        rows = conn.execute(
            "UPDATE github_imports SET status = 'queued', stage = 'queued', failure_code = NULL, failure_reason = NULL, "
            "failure_details = NULL, operation = NULL, manifest = NULL, spec = NULL, attempts = 0, claimed_by = NULL, "
            "updated_at = now() WHERE lower(repo_full_name) = lower(%s) AND status = 'failed' RETURNING id",
            (repo_full_name,)).fetchall()
    return [str(r[0]) for r in rows]


def list_for(customer_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {COLUMNS} FROM github_imports WHERE customer_id = %s "
                            f"ORDER BY created_at DESC LIMIT %s", (customer_id, limit)).fetchall()
    return [_row(r) for r in rows]


def get_for(customer_id: str, import_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        r = conn.execute(f"SELECT {COLUMNS} FROM github_imports WHERE id = %s AND customer_id = %s",
                         (import_id, customer_id)).fetchone()
    return _row(r) if r else None


# -- publishing (operator only) -----------------------------------------------------------------------
OPERATOR_OWNER = "cognex-operator"   # account that owns imports the operator adds from GitHub links
PUBLIC_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}\.[a-z][a-z0-9_]{1,59}$")


def get_any(import_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        r = conn.execute(f"SELECT {COLUMNS} FROM github_imports WHERE id = %s", (import_id,)).fetchone()
    return _row(r) if r else None


def list_every(limit: int = 500, status: Optional[str] = None) -> List[Dict[str, Any]]:
    """Operator diagnostics: every import of every customer, newest first."""
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {COLUMNS} FROM github_imports WHERE (%s::text IS NULL OR status = %s) "
                            f"ORDER BY created_at DESC LIMIT %s", (status, status, limit)).fetchall()
    return [_row(r) for r in rows]


def list_all(limit: int = 200) -> List[Dict[str, Any]]:
    """Operator view: Cognex's own imports and everything published."""
    with db.pool().connection() as conn:
        rows = conn.execute(f"SELECT {COLUMNS} FROM github_imports WHERE customer_id = %s OR published_name IS NOT "
                            f"NULL ORDER BY created_at DESC LIMIT %s", (OPERATOR_OWNER, limit)).fetchall()
    return [_row(r) for r in rows]


def publish(import_id: uuid.UUID, name: str, summary: Optional[str] = None,
            when_to_use: Optional[str] = None) -> Dict[str, Any]:
    """Publish an operator import under a Cognex name, for every customer. Live as soon as it is
    ready (immediately if it already is). Customer imports stay private and can't be published."""
    if not PUBLIC_NAME_RE.match(name):
        raise SubmitError(400, "invalid_name", "name must look like 'category.action' (lowercase letters, digits, _).")
    if summary is not None and not 10 <= len(summary.strip()) <= 300:
        raise SubmitError(400, "invalid_summary", "summary must be 10-300 characters.")
    if when_to_use is not None and not 10 <= len(when_to_use.strip()) <= 500:
        raise SubmitError(400, "invalid_when_to_use", "when_to_use must be 10-500 characters.")
    if name in catalog.BY_NAME or name in catalog.ALIASES:
        raise SubmitError(409, "name_taken", f"'{name}' is already a built-in Cognex operation.")
    with db.pool().connection() as conn:
        row = conn.execute(f"SELECT {COLUMNS} FROM github_imports WHERE id = %s FOR UPDATE", (import_id,)).fetchone()
        if row is None:
            raise SubmitError(404, "not_found", "import not found")
        row = _row(row)
        if row["customer_id"] != OPERATOR_OWNER:
            raise SubmitError(409, "not_publishable", "Only imports added by Cognex (POST /v1/admin/imports) can be "
                                                      "published; customer imports stay private.")
        if row["status"] == "failed":
            raise SubmitError(409, "import_failed", f"The import failed ({row['failure_code']}); retry it first.")
        clash = conn.execute(
            "SELECT id FROM github_imports WHERE id <> %s AND (lower(published_name) = lower(%s) OR "
            "(operation = %s AND status IN ('running', 'ready')))", (import_id, name, name)).fetchone()
        if clash:
            raise SubmitError(409, "name_taken", f"'{name}' is already used by another operation.")
        live = row["status"] == "ready"
        fresh = conn.execute(
            f"UPDATE github_imports SET published_name = %s, published_summary = %s, published_when_to_use = %s, "
            f"published_at = CASE WHEN published_at IS NOT NULL AND published_name = %s THEN published_at "
            f"WHEN %s THEN now() END, updated_at = now() WHERE id = %s RETURNING {COLUMNS}",
            (name, summary.strip() if summary else None, when_to_use.strip() if when_to_use else None, name, live,
             import_id)).fetchone()
    from app.imports import private
    private.invalidate()
    return _row(fresh)


def unpublish(import_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        r = conn.execute(f"UPDATE github_imports SET published_name = NULL, published_summary = NULL, "
                         f"published_when_to_use = NULL, published_at = NULL, updated_at = now() WHERE id = %s AND customer_id = %s "
                         f"RETURNING {COLUMNS}", (import_id, OPERATOR_OWNER)).fetchone()
    from app.imports import private
    private.invalidate()
    return _row(r) if r else None


# -- attribution refresh (operator) --------------------------------------------------------------------
def refresh_attribution(import_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    """Re-detect an import's license and copyright from its pinned commit and update the record.

    Informational only: it changes the attribution shown for the import, never whether it can
    be imported, tested, published or called."""
    row = get_any(import_id)
    if row is None or not row.get("manifest"):
        return None
    work = imports_dir() / str(import_id)
    src, tmp = work / "src", None
    if not src.is_dir():  # e.g. after a redeploy without a volume: fetch the same commit again
        tmp = Path(tempfile.mkdtemp(prefix="cognex-attr-"))
        src = FETCH(github.parse_url(row["repo_url"]), row["commit_sha"], tmp / "src")
    try:
        files = licensing.license_files(src)
        try:
            info = packaging.analyze(src, row["repo_full_name"].split("/")[1])
            package_dir = info.root / info.module
        except ImportFailure:
            package_dir = None
        spdx, lic, holders = licensing.attribution(files, src, package_dir)
        if lic is not None and work.is_dir():
            shutil.copyfile(src / lic["file"], work / "LICENSE")
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
    m = row["manifest"]
    before = {"license": row["license_spdx"], "copyright": m["built_on"]["copyright"]}
    copyright_text = "; ".join(holders)[:500] or f"Copyright the {row['repo_full_name']} authors"
    m = {**m, "built_on": {**m["built_on"], "license": spdx, "copyright": copyright_text,
                           "license_file": m["built_on"]["license_file"] if lic is not None else "none"}}
    manifests.parse(m)
    _update(import_id, license_spdx=spdx, license_text=lic["text"][:200_000] if lic else None, manifest=m)
    from app.imports import private
    private.invalidate()
    return {"id": str(import_id), "repo": row["repo_full_name"], "commit": row["commit_sha"],
            "before": before, "after": {"license": spdx, "copyright": copyright_text}}


# -- worker -------------------------------------------------------------------------------------------
def _update(import_id, **fields) -> None:
    sets = ", ".join(f"{k} = %s" for k in fields) + ", updated_at = now()"
    vals = [json.dumps(v) if k in ("failure_details", "manifest", "spec", "pins", "example_response", "plan") and v is not None
            else v for k, v in fields.items()]
    with db.pool().connection() as conn:
        conn.execute(f"UPDATE github_imports SET {sets} WHERE id = %s", (*vals, import_id))


def _fail(import_id, code: str, reason: str, details: Optional[dict] = None) -> None:
    code = code if code in FAILURE_CODES else "internal_error"
    _update(import_id, status="failed", stage="failed", failure_code=code, failure_reason=(reason or "")[:1000],
            failure_details=details, operation=None)
    from app.imports import private
    private.invalidate()


def claim(instance: uuid.UUID) -> Optional[Dict[str, Any]]:
    with db.pool().connection() as conn:
        r = conn.execute(
            f"UPDATE github_imports SET status = 'running', claimed_by = %s, claimed_at = now(), "
            f"attempts = attempts + 1, updated_at = now() WHERE id = ("
            f"  SELECT id FROM github_imports WHERE status = 'queued' OR (status = 'running' AND claimed_at < "
            f"  now() - make_interval(secs => %s) AND attempts < %s) ORDER BY created_at "
            f"  FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING {COLUMNS}", (instance, STALE_AFTER_S, MAX_ATTEMPTS)).fetchone()
        if r is None:  # jobs that kept dying are failed rather than retried forever
            conn.execute("UPDATE github_imports SET status = 'failed', stage = 'failed', failure_code = "
                         "'internal_error', failure_reason = 'The import stopped unexpectedly several times.', "
                         "updated_at = now() WHERE status = 'running' AND attempts >= %s AND claimed_at < "
                         "now() - make_interval(secs => %s)", (MAX_ATTEMPTS, STALE_AFTER_S))
    return _row(r) if r else None


def _validate_discovery(res: Dict[str, Any], module: str) -> None:
    """The discovery result came from the sandbox: check its shape before trusting any of it."""
    fn, mod, init = res.get("function"), res.get("module"), res.get("init")
    if (not isinstance(fn, str) or not all(IDENT_RE.match(p) for p in fn.split(".")) or fn.count(".") > 1
            or not isinstance(mod, str) or not (mod == module or mod.startswith(module + "."))
            or not all(IDENT_RE.match(p) for p in mod.split("."))      # the package or one of its submodules
            or (init is not None and not (isinstance(init, dict) and isinstance(init.get("args"), list)
                                          and isinstance(init.get("kwargs"), dict) and "." in fn))):
        raise ImportFailure("internal_error", "The analysis returned an invalid function reference.")
    params = res.get("params")
    if not isinstance(params, list) or len(params) > 50:
        raise ImportFailure("internal_error", "The analysis returned invalid parameters.")
    for p in params:
        if not isinstance(p, dict) or not IDENT_RE.match(str(p.get("name", ""))) or not isinstance(p.get("schema"), dict):
            raise ImportFailure("internal_error", "The analysis returned an invalid parameter.")
        conv = p.get("convert")
        if conv is not None and (not isinstance(conv, str) or not CONVERT_RE.match(conv) or
                                 (conv.startswith(("enum", "obj:")) and not conv.split(":", 1)[1].startswith(module))):
            raise ImportFailure("internal_error", "The analysis returned an invalid input converter.")
    schema = res.get("input_schema")
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
        jsonschema.validate(res.get("sample_inputs"), schema)
    except (jsonschema.SchemaError, jsonschema.ValidationError) as exc:
        raise ImportFailure("internal_error", f"The inferred schema is invalid: {exc.message}") from None
    for key, limit in (("input_schema", 64_000), ("sample_inputs", 256_000), ("sample_output", 256_000)):
        if len(json.dumps(res.get(key))) > limit:
            raise ImportFailure("unsupported_output", f"The {key.replace('_', ' ')} is too large to publish.")


def _operation_name(customer_id: str, import_id, repo: str, function: str, commit: str) -> str:
    base = f"{_slug(repo, 30)}.{_slug(function, 40)}"
    taken = set(catalog.BY_NAME) | set(catalog.ALIASES)
    with db.pool().connection() as conn:
        taken |= {r[0] for r in conn.execute(
            "SELECT operation FROM github_imports WHERE customer_id = %s AND id <> %s AND operation IS NOT NULL "
            "AND status IN ('running', 'ready')", (customer_id, import_id)).fetchall()}
        taken |= {r[0] for r in conn.execute(  # published operations are visible to every customer
            "SELECT published_name FROM github_imports WHERE published_name IS NOT NULL").fetchall()}
    name = base if base not in taken else f"{base}_{commit[:7]}"
    return name if name not in taken else f"{base}_{uuid.uuid4().hex[:6]}"


def _manifest(name: str, row: Dict[str, Any], plan: Dict[str, Any], res: Dict[str, Any],
              spdx: str, copyright_lines: List[str], has_license_file: bool = True) -> Dict[str, Any]:
    fn, repo = res["function"], row["repo_full_name"]
    summary = (res.get("summary") or f"Run {fn} from {repo}").strip()
    summary = (summary if len(summary) >= 10 else f"{summary} ({fn} from {repo})")[:300]
    words = re.sub(r"[_.-]+", " ", fn)
    intents = list(dict.fromkeys(x for x in [summary.rstrip("."), words, f"run {words}",
                                             f"{repo.split('/')[1]} {words}"] if x and len(x) >= 3))
    while len(intents) < 3:
        intents.append(f"use {repo.split('/')[1]} {len(intents)}")
    sample = res["sample_inputs"]
    prof = profiles.get(plan.get("profile", "standard"))
    t = res.get("timeout") or ({"default": 300, "max": 3600} if res.get("long_running") else
                               {"default": prof["call_timeout"], "max": prof["call_timeout_max"]})
    m = {
        "name": name, "summary": summary, "intents": intents[:12],
        "clarify": f"What inputs should I pass to {fn}? Send data like {json.dumps(sample)[:200]}."[:300],
        "runtime": {"kind": "sandbox", "internal": f"{plan['runtime']}:{fn}", "import_id": str(row["id"])},
        "timeouts": {"default": min(t["default"], t["max"]), "max": t["max"]},
        "input_schema": res["input_schema"],
        "example": {"request": summary.rstrip("."), "data": sample, "inputs": sample, "output": res["sample_output"]},
        "built_on": {"project": repo, "license": spdx,
                     "copyright": "; ".join(copyright_lines)[:500] or f"Copyright the {repo} authors",
                     "source": f"https://github.com/{repo}/tree/{row['commit_sha']}",
                     "license_file": f"imports/{row['id']}/LICENSE" if has_license_file else "none",
                     "dependency": {"manager": "github", "name": repo, "version": row["commit_sha"][:12],
                                    "commit": row["commit_sha"]}},
    }
    if res.get("long_running"):
        m["long_running"] = True
    m["output_schema"] = schema_of(res["sample_output"])
    return m


def schema_of(value: Any, depth: int = 0) -> Dict[str, Any]:
    """A JSON Schema for a response, inferred from the verified sample output."""
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if isinstance(value, str):
        return {"type": "string"}
    if value is None:
        return {"type": "null"}
    if isinstance(value, list):
        return {"type": "array", **({"items": schema_of(value[0], depth + 1)} if value and depth < 6 else {})}
    if isinstance(value, dict):
        if depth >= 6:
            return {"type": "object"}
        return {"type": "object", "properties": {k: schema_of(v, depth + 1) for k, v in list(value.items())[:100]}}
    return {}


def _validate_workflow(spec: Dict[str, Any], module: str) -> None:
    """A documented use case from the sandbox: plain data only (it is only ever run in the sandbox)."""
    mod = spec.get("module")
    if not isinstance(spec.get("program"), str) or not 0 < len(spec["program"]) <= 100_000 or             not isinstance(mod, str) or not (mod == module or mod.startswith(module + ".")):
        raise ImportFailure("internal_error", "The analysis returned an invalid use case.")
    params = spec.get("params")
    if not isinstance(params, list) or len(params) > 50:
        raise ImportFailure("internal_error", "The analysis returned invalid parameters.")
    for p in params:
        conv = p.get("convert") if isinstance(p, dict) else None
        if not isinstance(p, dict) or not IDENT_RE.match(str(p.get("name", ""))) or not isinstance(p.get("schema"), dict)                 or (conv is not None and (not isinstance(conv, str) or not CONVERT_RE.match(conv) or
                                          (conv.startswith(("enum", "obj:")) and not conv.split(":", 1)[1].startswith(module)))):
            raise ImportFailure("internal_error", "The analysis returned an invalid parameter.")
    if len(json.dumps(params)) > 4_000_000:
        raise ImportFailure("unsupported_output", "The use case's default inputs are too large to store.")
    if spec.get("wrapper") is not None and (not isinstance(spec["wrapper"], str) or len(spec["wrapper"]) > 60_000):
        raise ImportFailure("internal_error", "The generated wrapper is invalid.")


def _check_result(res: Dict[str, Any], build: Dict[str, Any]) -> None:
    """Everything discovery returned came from the sandbox: check its shape before trusting it."""
    spec = res.get("spec") or {}
    if spec.get("kind") == "function":
        _validate_discovery(res["_raw"], build["module"])
    if spec.get("kind") == "workflow":
        _validate_workflow(spec, build["module"])
    if not isinstance(res.get("function"), str) or not re.fullmatch(r"[A-Za-z0-9_.$@/+-]{1,100}", res["function"]):
        raise ImportFailure("internal_error", "The analysis returned an invalid operation name.")
    try:
        jsonschema.Draft202012Validator.check_schema(res.get("input_schema"))
        jsonschema.validate(res.get("sample_inputs"), res["input_schema"])
    except (jsonschema.SchemaError, jsonschema.ValidationError) as exc:
        raise ImportFailure("internal_error", f"The inferred schema is invalid: {exc.message}") from None
    if not isinstance(res.get("sample_output"), dict):
        raise ImportFailure("internal_error", "The analysis returned no sample output.")
    for key, limit in (("input_schema", 64_000), ("sample_inputs", 256_000), ("sample_output", 256_000)):
        if len(json.dumps(res.get(key))) > limit:
            raise ImportFailure("unsupported_output", f"The {key.replace('_', ' ')} is too large to publish.")


def _http_verify(customer_id: str, import_id: str, operation: str, inputs: dict) -> Tuple[int, dict]:
    """A real call through POST /v1/execute with a short-lived, scoped, never-billed key of the customer."""
    key = accounts.create_key(customer_id, "Import check (automatic)", kind="import_check", scope=import_id)
    base = os.environ.get("COGNEX_SELF_URL") or f"http://127.0.0.1:{os.environ.get('PORT', '8000')}"
    try:
        req = urllib.request.Request(f"{base}/v1/execute", method="POST", data=json.dumps(
            {"tasks": [{"id": "import-check", "operation": operation, "inputs": inputs, "async": False}]}).encode(),
            headers={"Content-Type": "application/json", "X-API-Key": key["secret"]})
        try:
            with urllib.request.urlopen(req, timeout=CALL_MAX_TIMEOUT + 60) as r:  # noqa: S310 (own server)
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, {"error": exc.read().decode("utf-8", "replace")[:500]}
    finally:
        accounts.revoke_key(customer_id, uuid.UUID(key["id"]))


VERIFY: Callable[[str, str, str, dict], Tuple[int, dict]] = _http_verify  # tests swap in an in-process client


# -- pinned operations: a repo that was Ready keeps its operation on re-import ------------------------
# Imports made under the current Ready rules carry this stamp. Imports from before generated examples
# (no "path") are pinned too; the ones made in between, under rules later found too weak (an operation
# whose only input was a tuning setting; pins taken from the oldest imports), never are.
RELEASE_FIRST = ("native", "container", "conda")   # runtimes a published Python wheel replaces
READY_RULES = 4
PORTABLE_SPEC = ("kind", "module", "function", "program", "params", "init", "wrapper", "path", "package_source")


def goal_unmet(spec: Optional[Dict[str, Any]], goal: Optional[str]) -> bool:
    """Ready with a README/docs example although the import has a goal and generated examples and wrappers
    were tried: none of them did the goal, so the documented use case was kept as a fallback."""
    spec = spec or {}
    return bool(goal) and spec.get("path") in ("readme_example", "docs_example") and bool(spec.get("generated"))


def _pinned(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """This repo's latest Ready import whose operation is a documented (or generated, tested) use case
    that discovery chose: no entry point, same goal. Never an old import from before use cases were
    required (those exposed whatever function came first)."""
    if row.get("entry_point"):
        return None
    with db.pool().connection() as conn:
        r = conn.execute(
            "SELECT id, spec, manifest, example_response FROM github_imports WHERE repo_full_name = %s "
            "AND status = 'ready' AND entry_point IS NULL AND COALESCE(goal, '') = %s AND id <> %s "
            "AND spec->>'kind' = 'workflow' "
            "AND NOT (COALESCE(goal, '') <> '' AND spec->>'path' IN ('readme_example', 'docs_example') "
            "AND spec ? 'generated') "   # a fallback that didn't meet its goal is never kept (goal_unmet)
            "AND ((spec->>'ready_rules')::int >= %s OR spec->>'path' IS NULL) ORDER BY ready_at DESC NULLS LAST LIMIT 1",
            (row["repo_full_name"], row.get("goal") or "", row["id"], READY_RULES)).fetchone()
    if r is None or not r[1] or not r[2]:
        return None
    results = (r[3] or {}).get("results") or [{}]
    if not isinstance(results[0].get("output"), dict):
        return None
    return {"id": str(r[0]), "spec": r[1], "manifest": r[2], "output": results[0]["output"]}


def _pinned_result(pin: Dict[str, Any], plan: Dict[str, Any], build: Dict[str, Any], key: str
                   ) -> Tuple[Optional[Dict[str, Any]], str]:
    """The pinned operation on this build, if it still returns its saved result: (result, why not)."""
    from app.imports.runner import _close
    old, m = pin["spec"], pin["manifest"]
    spec = {k: old[k] for k in PORTABLE_SPEC if k in old}
    if spec.get("module") != build.get("module") and not str(spec.get("module", "")).startswith(
            str(build.get("module")) + "."):
        return None, f"the package is now '{build.get('module')}', not '{spec.get('module')}'"
    sample = m["example"]["inputs"]
    res = {"spec": spec, "function": old.get("function") or "run", "summary": m.get("summary") or "",
           "input_schema": m["input_schema"], "sample_inputs": sample, "sample_output": pin["output"],
           "signature": old.get("signature"),
           "_raw": {**spec, "input_schema": m["input_schema"], "sample_inputs": sample,
                    "sample_output": pin["output"], "expected_checked": True}}
    try:
        _check_result(res, build)
    except ImportFailure as exc:
        return None, exc.reason
    prof = profiles.get(plan.get("profile", "standard"))
    full = {**spec, "build_key": key, "runtime": plan["runtime"], "profile": plan["profile"],
            "build_dir": str(runtimes.builds_dir() / key)}
    out = runtimes.call(full, build, sample, timeout=prof["call_timeout"])
    if not out.get("ok"):
        return None, f"calling it failed: {str(out.get('error'))[:200]}"
    if not _close(out.get("output"), pin["output"]):
        return None, f"it now returns {json.dumps(out.get('output'))[:120]}, not {json.dumps(pin['output'])[:120]}"
    return res, ""


def _discover_pinned(row: Dict[str, Any], plan: Dict[str, Any], build: Dict[str, Any], key: str = ""
                     ) -> Dict[str, Any]:
    """Discovery, but a repo that was Ready before keeps the operation it had (never silently swapped):
    when discovery now picks something else, that becomes a suggestion; when the pinned operation no
    longer works on this commit, the new one is used and the change is recorded with the reason."""
    pin = _pinned(row) if plan.get("runtime") == "python" else None
    failure = None
    try:
        res = runtimes.discover(plan, build, row["entry_point"], goal=row.get("goal"))
    except ImportFailure as exc:
        if pin is None:
            raise
        res, failure = None, exc
    if pin is None or (res is not None and res.get("signature") == pin["spec"].get("signature")):
        return res
    pinned, why = _pinned_result(pin, plan, build, key or row.get("build_key") or "")
    if pinned is not None:
        pinned["spec"]["pinned_from"] = pin["id"]
        if res is not None:
            pinned["spec"]["suggested_operation"] = {"function": str(res.get("signature") or "")[:300],
                                                     "path": str((res.get("spec") or {}).get("path") or "")[:40]}
        log.info("import %s: kept the pinned operation %s", row["id"], pin["spec"].get("signature"))
        return pinned
    if failure is not None:
        raise failure
    res["spec"]["operation_changed"] = {"was": str(pin["spec"].get("signature") or "")[:300],
                                        "why": f"the earlier operation no longer works on this commit: {why}"[:500]}
    return res


def _detect(src: Path, ref: "github.RepoRef", commit: str, config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The build plan for the fetched tree."""
    plan = plans.detect(src, ref.repo, config)
    plan["repo_name"], plan["repo_full_name"] = ref.repo, ref.full_name
    if plan["runtime"] in RELEASE_FIRST and not (config or {}).get("runtime"):
        # a C/C++ (or conda/Docker) repository that publishes its own Python package: install that
        # wheel; never build C/C++ from source when a wheel exists (google/or-tools -> ortools)
        own = runtimes.released_python_project(src, plan, runtimes._readme(src))
        if own:
            plan.update({"runtime": "python", "pypi_project": own, "built_as": plan["runtime"], "root": "",
                         "python": {"build": False, "build_requires": [], "scripts": {}, "name": own}})
    if plan["runtime"] == "python" and not plan.get("version"):
        plan["version_hint"] = github.version_hint(ref, commit)
    return plan


def process(row: Dict[str, Any]) -> None:
    import_id = row["id"]
    work = imports_dir() / str(import_id)
    src = work / "src"
    try:
        ref = github.parse_url(row["repo_url"])
        _update(import_id, stage="fetching")
        FETCH(ref, row["commit_sha"], src)   # without git submodules: fetched below only if a build needs them
        _update(import_id, stage="reading_license")  # recorded for attribution; never accepts or rejects
        files = licensing.license_files(src)
        spdx, lic, holders = licensing.attribution(files, src)
        if lic is not None:
            shutil.copyfile(src / lic["file"], work / "LICENSE")
        _update(import_id, stage="analyzing", license_spdx=spdx, license_text=lic["text"][:200_000] if lic else None)
        config = configs.get(ref.full_name)
        _update(import_id, config_hash=plans.config_hash(config))
        plan = _detect(src, ref, row["commit_sha"], config)
        if (src / ".gitmodules").is_file():
            # Submodules are source code for a build. A project whose own prebuilt wheel is installed instead
            # (Nixtla/statsforecast: eigen from GitLab) never needs them, so they're never fetched.
            if runtimes.prebuilt_release(src, plan):
                plan["submodules_skipped"] = True
            else:
                _update(import_id, stage="fetching")
                SUBMODULES(ref, row["commit_sha"], src)
                plan = _detect(src, ref, row["commit_sha"], config)   # they can hold what detection reads
        _update(import_id, runtime=plan["runtime"], plan=plan)
        started = time.monotonic()   # the pre-check: can it run here at all? (seconds, before any build)
        blocked = precheck.check(src, plan, runtimes._readme(src / plan["root"] if plan.get("root") else src)
                                 or runtimes._readme(src))
        if blocked:
            note = {**blocked, "seconds": round(time.monotonic() - started, 2)}
            if plan["runtime"] not in plans.AVAILABLE:   # keeps what a repo configuration could fill in
                details = dict(plans.unavailable(plan).details)
                raise ImportFailure("runtime_not_available", f"This repository {blocked['reason']}.",
                                    **details, precheck=note)
            raise ImportFailure("unsupported_requirement", f"This repository {blocked['reason']}.", precheck=note)
        if plan["runtime"] not in plans.AVAILABLE:
            raise plans.unavailable(plan)
        files_count = sum(len(f) for _, _, f in os.walk(src))
        repo_bytes = profiles.size_of(src)
        plan["profile"] = profiles.choose(download_bytes=github.downloaded_bytes(src), extracted_bytes=repo_bytes,
                                          files=files_count, runtime=plan["runtime"],
                                          requirements=(plan.get("python") or {}).get("requires") or [],
                                          requested=plan.get("profile"))
        prof = profiles.get(plan["profile"])
        profiles.require_disk(runtimes.builds_dir(), int(repo_bytes * 4 / profiles.MB) +
                              (prof["deps_mb"] // 2 if plan["profile"] == "large" else 512), "Building this repository")
        _update(import_id, stage="building", plan=plan)
        try:
            key, build, reused = runtimes.build(src, plan, row["commit_sha"])
        except ImportFailure as exc:  # out of time or memory on standard: the large profile, once
            if plan["profile"] != "standard" or not re.search(r"(?i)timed out|memory|killed|exceeding its", exc.reason):
                raise
            plan["profile"] = "large"
            _update(import_id, plan=plan)
            key, build, reused = runtimes.build(src, plan, row["commit_sha"])
        built_bytes = profiles.size_of(runtimes.builds_dir() / key)
        if plan["profile"] == "standard" and profiles.choose(deps_bytes=built_bytes) == "large":
            plan["profile"] = "large"      # large dependencies: calls get the large profile's memory and time
            _update(import_id, plan=plan)
        log.info("import %s: %s build %s (%s)", import_id, plan["runtime"], key[:12], "reused" if reused else "built")
        _update(import_id, stage="discovering", build_key=key, pins=build.get("pins") or [])
        try:
            res = _discover_pinned(row, plan, build, key)
        except ImportFailure as exc:   # over the standard profile's memory: the large profile, once
            if plan["profile"] != "standard" or exc.code not in ("insufficient_resources", "sandbox_crashed")                     or "memory" not in exc.reason:
                raise
            plan["profile"] = "large"
            _update(import_id, plan=plan)
            res = _discover_pinned(row, plan, build, key)
        if build.get("undeclared"):   # dependencies installed during discovery: record their pins
            _update(import_id, pins=build.get("pins") or [])
        _check_result(res, build)
        _update(import_id, stage="registering")
        name_hint = (plan.get("operation") or {}).get("name") or res["function"]
        name = _operation_name(row["customer_id"], import_id, ref.repo, name_hint, row["commit_sha"])
        manifest = _manifest(name, row, plan, res, spdx, holders, has_license_file=lic is not None)
        manifests.parse(manifest)  # same format checks as built-in operations
        spec = {**res["spec"], "build_key": key, "runtime": plan["runtime"], "profile": plan["profile"],
                "build_dir": str(runtimes.builds_dir() / key), "signature": res.get("signature"),
                "ready_rules": READY_RULES}
        _update(import_id, stage="verifying", operation=name, manifest=manifest, spec=spec)
        status, body = VERIFY(row["customer_id"], str(import_id), name, res["sample_inputs"])
        result = (body.get("results") or [{}])[0] if isinstance(body, dict) else {}
        if status != 200 or result.get("status") != "ok" or result.get("operation") != name:
            why = result.get("error") or body.get("error") or f"HTTP {status}"
            raise ImportFailure("verification_failed",
                                f"The test call through POST /v1/execute didn't succeed: {str(why)[:400]}")
        raw = res.get("_raw") or {}
        if raw.get("expected_checked"):   # Ready means: /v1/execute returns the documented result
            from app.imports.runner import _close
            if not _close(result.get("output"), res["sample_output"]):
                raise ImportFailure("verification_failed", "The test call through POST /v1/execute returned "
                                    f"{json.dumps(result.get('output'))[:300]}, not the expected "
                                    f"{json.dumps(res['sample_output'])[:300]}.")
        _update(import_id, status="ready", stage="ready", example_response={"results": [result]})
        with db.pool().connection() as conn:  # a name reserved at submit goes live now
            conn.execute("UPDATE github_imports SET ready_at = now(), published_at = CASE WHEN published_name "
                         "IS NOT NULL THEN now() END WHERE id = %s", (import_id,))
        from app.imports import private
        private.invalidate()
        shutil.rmtree(src, ignore_errors=True)  # the build keeps its own copy
        log.info("import %s ready as %s", import_id, name)
    except ImportFailure as exc:
        exc = _with_requirements(exc, src)
        log.info("import %s failed: %s", import_id, exc.code)
        _fail(import_id, exc.code, exc.reason, exc.details or None)
        shutil.rmtree(work, ignore_errors=True)
    except Exception as exc:  # noqa: BLE001 - never leave a job running
        log.exception("import %s crashed", import_id)
        _fail(import_id, "internal_error", f"The import failed unexpectedly ({type(exc).__name__}).")
        shutil.rmtree(work, ignore_errors=True)


STATED_REQUIREMENT_CODES = {"choose_operation", "import_failed", "sandbox_crashed", "test_failed", "needs_configuration",
                            "build_failed", "unsupported_dependency", "timeout", "service_failed", "verification_failed"}


def _with_requirements(exc: ImportFailure, src: Path) -> ImportFailure:
    """A failure the repository explains itself: it states a requirement the workers can't meet (a GPU,
    folders of files, API keys). Report that requirement, in the repo's own words, as the reason."""
    if exc.code not in STATED_REQUIREMENT_CODES or not src.is_dir():
        return exc
    from app.imports import repodocs
    reqs = repodocs.requirements(src, runtimes._readme(src))
    if not reqs:
        return exc
    reason = ("This repository needs something Cognex's workers don't provide: "
              + "; ".join(f"it {r['why']} (the repository says: “{r['evidence']}”)" for r in reqs)
              + f". Discovery stopped with {exc.code}: {exc.reason[:300]}")
    keep = {k: v for k, v in (exc.details or {}).items() if k in ("candidates", "operations", "tried", "ranking", "log_tail")}
    return ImportFailure("unsupported_requirement", reason[:1800], requirements=reqs,
                         discovery={"code": exc.code, "reason": exc.reason[:600]}, **keep)


def _fetch(ref: "github.RepoRef", commit: str, dest: Path) -> Path:
    return github.download(ref, commit, dest, submodules=False)


FETCH: Callable = _fetch  # the commit without its submodules; tests swap in a local fixture copier
SUBMODULES: Callable = github.fetch_submodules


class ImportWorker(threading.Thread):
    """Background thread: claims queued imports and processes them one at a time."""

    def __init__(self, poll_s: float = 2.0):
        super().__init__(name="github-imports", daemon=True)
        self.stop = threading.Event()
        self.poll_s = poll_s
        self.instance = uuid.uuid4()

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                row = claim(self.instance)
            except Exception as exc:  # noqa: BLE001 - database hiccup: try again later
                log.error("import queue unavailable: %s", type(exc).__name__)
                row = None
            if row is None:
                self.stop.wait(self.poll_s)
                continue
            done = threading.Event()
            beat = threading.Thread(target=_heartbeat, args=(row["id"], self.instance, done),
                                    name="github-imports-heartbeat", daemon=True)
            beat.start()
            try:
                process(row)
            finally:
                done.set()
                beat.join(timeout=5)


HEARTBEAT_S = 60.0   # a running import renews its claim this often, so only a dead worker's job is retried


def _heartbeat(import_id, instance, done: threading.Event) -> None:
    """While this worker is processing an import, keep its claim fresh: STALE_AFTER_S then means 'nobody
    has been working on it for 30 minutes', never 'a long discovery is still running'."""
    while not done.wait(HEARTBEAT_S):
        try:
            with db.pool().connection() as conn:
                conn.execute("UPDATE github_imports SET claimed_at = now() WHERE id = %s AND claimed_by = %s "
                             "AND status = 'running'", (import_id, instance))
        except Exception as exc:  # noqa: BLE001 - a database hiccup: the next beat tries again
            log.warning("import heartbeat failed: %s", type(exc).__name__)


def enabled() -> bool:
    return os.environ.get("COGNEX_IMPORTS", "on").strip().lower() != "off"
