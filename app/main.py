"""Unified algorithm API."""
from __future__ import annotations

import asyncio
import logging
import math
import os
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Literal, Optional

from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response, Security, status
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app import accounts, async_jobs, billing, catalog, catalog_collections, db, discovery, ratelimit, router
from app.imports import jobs as import_jobs, private as private_imports
from app.account_api import router as account_router
from app.billing_api import error_response, require_operator, router as billing_router
from app.errors import OperationError, ServiceUnavailable
from app.registry import CAPABILITIES, OPERATIONS, WORKERS, lookup, warm_list
from app.workers import WorkerFailure

log = logging.getLogger("uvicorn.error")
MAX_TASKS = 32
# Threads that wait on workers; each blocks only while its task runs.
_executor = ThreadPoolExecutor(max_workers=64, thread_name_prefix="task")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _executor
    loop = asyncio.get_running_loop()
    for name in warm_list():  # optional pre-start, in the background so /health is up immediately
        loop.run_in_executor(_executor, _warm, name)
    maintenance = importer = horizon_loop = automations_loop = None
    if db.configured():  # migrate at boot; failures are retried on first use
        loop.run_in_executor(_executor, _init_db)
        loop.run_in_executor(_executor, _mark_lost_jobs)
        maintenance = billing.Maintenance()  # heartbeat + release reservations of dead API processes
        maintenance.start()
        if import_jobs.enabled():
            importer = import_jobs.ImportWorker()  # customer GitHub imports, one at a time
            importer.start()
        if os.environ.get("APP_HORIZON", "on") != "off":
            from app.enduser import horizon
            horizon_loop = horizon.Loop()  # keeps every app business published weeks ahead (hourly)
            horizon_loop.start()
        if os.environ.get("APP_AUTOMATIONS", "on") != "off":
            from app.enduser import automations
            automations_loop = automations.Loop()  # watches kept up, missed changes read, offers moved on (1 min)
            automations_loop.start()
    yield
    if maintenance is not None:
        maintenance.stop.set()
    if importer is not None:
        importer.stop.set()
    if horizon_loop is not None:
        horizon_loop.stop.set()
    if automations_loop is not None:
        automations_loop.stop.set()
    for worker in WORKERS.values():
        worker.kill()
    # Swap in a fresh pool so the app object stays usable if it is started again (tests).
    old, _executor = _executor, ThreadPoolExecutor(max_workers=64, thread_name_prefix="task")
    old.shutdown(wait=False, cancel_futures=True)
    db.close()


def _mark_lost_jobs() -> None:
    try:
        async_jobs.mark_lost()
    except Exception as exc:  # noqa: BLE001 - before migrations ran, or the database is down
        log.info("job sweep skipped: %s", type(exc).__name__)


def _init_db() -> None:
    try:
        db.pool()
    except db.DatabaseUnavailable as exc:
        log.error("database init failed (will retry on first use): %s", exc)


def _warm(name: str) -> None:
    try:
        WORKERS[name].warm(timeout=900)
        log.info("worker %s warmed", name)
    except Exception as exc:
        log.error("worker %s failed to warm: %s", name, exc)


app = FastAPI(title="Cognex API", version="0.5.0", lifespan=lifespan)
app.include_router(account_router)
app.include_router(billing_router)
from app.imports_api import router as imports_router  # noqa: E402
app.include_router(imports_router)
from app.enduser import api as enduser_api  # noqa: E402  (the end-user app: APP_PLAN.md)
app.include_router(enduser_api.router)
app.middleware("http")(enduser_api.cors)


@app.exception_handler(enduser_api.AppError)
async def _app_error(request, exc):  # noqa: ANN001
    return enduser_api.error_response(exc)


@app.exception_handler(RequestValidationError)
async def _validation_error(request, exc):  # noqa: ANN001
    """The end-user app answers {"error", "message"} like its other errors; the rest of the API keeps 422 + detail."""
    if request.url.path.startswith("/app/"):
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(x) for x in first.get("loc", ())[1:]) or "body"
        return JSONResponse(status_code=400, content={"error": "invalid_input",
                                                      "message": f"{where}: {first.get('msg', 'invalid')}"})
    return await request_validation_exception_handler(request, exc)

API_KEY_ENV = "API_KEY"
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


@dataclass(frozen=True)
class Caller:
    """Who is calling the algorithm endpoints: the operator (API_KEY) or a customer key."""
    kind: Literal["operator", "customer"]
    owner: Optional[accounts.KeyOwner] = None


def require_api_key(provided: Optional[str] = Security(_api_key_header)) -> Caller:
    """Accept the operator API_KEY or an active customer key in X-API-Key.

    Customer keys are checked against Postgres on every call, so a revoked key fails on its
    next request. Fails closed: with neither API_KEY nor a database configured, returns 503.
    """
    expected = os.environ.get(API_KEY_ENV)
    if not expected and not db.configured():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="API key not configured on server")
    if provided and expected and secrets.compare_digest(provided.encode(), expected.encode()):
        return Caller("operator")
    if provided and db.configured() and accounts.looks_like_customer_key(provided):
        try:
            owner = accounts.authenticate_key(provided)
        except db.DatabaseUnavailable:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="key store unavailable") from None
        if owner is not None:
            return Caller("customer", owner)
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="invalid, revoked or missing API key",
                        headers={"WWW-Authenticate": "APIKey"})


class Task(BaseModel):
    """Either name an operation (`operation` + `inputs`) or describe the goal in plain English
    (`request` + `data`) and let Cognex pick the matching registered operation."""
    id: str
    operation: Optional[str] = Field(default=None, description="A Cognex operation name from GET /v1/operations, "
                                                               "e.g. text.similarity")
    inputs: Dict[str, Any] = Field(default_factory=dict)
    request: Optional[str] = Field(default=None, min_length=1, max_length=router.MAX_REQUEST_CHARS,
                                   description="Plain-English goal, e.g. 'Compare these two names' (instead of operation)")
    data: Any = Field(default=None, description="The data for a plain-English request, in any reasonable shape")
    timeout_s: Optional[float] = Field(default=None, gt=0, description="Override the operation's default timeout (capped).")
    run_async: Optional[bool] = Field(default=None, alias="async",
                                      description="Run as a background job: the result is status 'queued' with a "
                                                  "job_id; fetch it from GET /v1/jobs/{job_id}. Long-running "
                                                  "operations do this by default; false forces a direct answer.")
    model_config = ConfigDict(populate_by_name=True)

    @model_validator(mode="after")
    def operation_or_request(self) -> "Task":
        if (self.operation is None) == (self.request is None):
            raise ValueError("give either 'operation' (with 'inputs') or 'request' (with 'data'), not both")
        if self.request is not None and self.data is None and self.inputs:
            self.data = self.inputs  # plain-English request that put its data in 'inputs'
        return self


class ExecuteRequest(BaseModel):
    tasks: List[Task] = Field(min_length=1, max_length=MAX_TASKS)

    @field_validator("tasks")
    @classmethod
    def unique_ids(cls, tasks: List[Task]) -> List[Task]:
        if len({t.id for t in tasks}) != len(tasks):
            raise ValueError("task ids must be unique within a request")
        return tasks


ErrorType = Literal["unknown_operation", "invalid_input", "operation_failed", "timeout", "worker_crashed",
                    "not_configured", "translator_unavailable"]


class TaskResult(BaseModel):
    id: str
    operation: Optional[str] = None   # the operation that ran (for plain-English requests: the one chosen)
    status: Literal["ok", "error", "needs_clarification", "queued"]
    job_id: Optional[str] = None      # queued: GET /v1/jobs/{job_id} returns the result
    output: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    error_type: Optional[ErrorType] = None
    question: Optional[str] = None    # needs_clarification: one short question; nothing ran or was charged
    options: Optional[List[str]] = None
    routing: Optional[Dict[str, Any]] = None  # plain-English requests: why this operation was chosen
    duration_ms: float


class ExecuteResponse(BaseModel):
    results: List[TaskResult]


@app.get("/health")
def health() -> Dict[str, str]:
    # RAILWAY_GIT_COMMIT_SHA is set by Railway for GitHub deploys; lets callers confirm what is live.
    return {"status": "ok", "commit": (os.environ.get("RAILWAY_GIT_COMMIT_SHA") or "unknown")[:7]}


def optional_caller(provided: Optional[str] = Security(_api_key_header)) -> Optional[Caller]:
    """No key: public view. A key, if sent, must be valid (so a typo is not silently ignored)."""
    return require_api_key(provided) if provided else None


def _published_safe() -> Dict[str, Any]:
    try:
        return private_imports.published() if db.configured() else {}
    except db.DatabaseUnavailable:
        return {}


def _discoverable(caller: Optional[Caller], base: str, collection: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every operation this caller can run: built-in, published, then the caller's own imports; with a
    collection, only that collection's operations, in its order (unknown collection: 404)."""
    items = None
    if collection is not None:
        try:
            found = catalog_collections.get(collection) if db.configured() else None
        except db.DatabaseUnavailable:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="catalog store unavailable") from None
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown collection '{collection}'")
        items = found["items"]
    operator = caller is not None and caller.kind == "operator"
    ops = []
    for name, spec in OPERATIONS.items():
        item = discovery.describe(CAPABILITIES[name], base)
        if operator:  # aliases and worker internals are for the operator only
            item.update({
                "aliases": [a for a, n in catalog.ALIASES.items() if n == name],
                "runs_in": "api" if spec.inline else f"worker:{spec.worker}",
                "worker_running": bool(spec.worker and WORKERS[spec.worker].alive),
                "worker_unexpected_exits": WORKERS[spec.worker].exits if spec.worker else 0,
                "worker_notes": list(WORKERS[spec.worker].notes) if spec.worker else []})
        ops.append(item)
    published = _published_safe()
    ops += [discovery.describe(cap, base) for cap, _ in published.values()]
    own: Dict[str, Any] = {}
    if caller is not None and caller.owner is not None and caller.owner.kind == "customer":
        own = {n: v for n, v in private_imports.capabilities_for(caller.owner.customer_id).items() if n not in published}
        ops += [discovery.describe(cap, base, private=True) for cap, _ in own.values()]
    if items is None:
        return ops
    repo_of = {n: spec.library for n, (_, spec) in {**published, **own}.items()}
    return catalog_collections.select(ops, items, repo_of, list(published) + list(reversed(list(own))))


@app.get("/v1/operations")
def list_operations(request: Request, response: Response,
                    caller: Optional[Caller] = Depends(optional_caller),
                    collection: Optional[str] = Query(default=None, max_length=40,
                                                      description="List only this product's collection")):
    """Discovery for apps and AI app builders: every operation you can run, with its purpose, when to
    use it, required inputs, optional settings, and a working POST /v1/execute request and response.

    Built-in and published operations are listed for everyone; with a customer key, that customer's
    own private imports are added. Newly published operations appear within seconds.
    `catalog_version` (also the ETag) changes whenever the list changes; send If-None-Match to get
    304 when nothing changed. Compatibility aliases are accepted by /v1/execute but not listed.
    `?collection=NAME` lists only a product's collection (e.g. scheduling), in its order.
    """
    base = discovery.base_url(request)
    ops = _discoverable(caller, base, collection)
    ver = discovery.version(ops)
    headers = {"ETag": f'"{ver}"', "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match", "").strip('W/ "') == ver:
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return {"catalog_version": ver, "count": len(ops), **({"collection": collection} if collection else {}),
            "credits_per_operation": catalog.CREDITS_PER_OPERATION,
            "how_to_call": discovery.how_to_call(base, MAX_TASKS), "operations": ops,
            "open_source_acknowledgements": "/v1/open-source"}


@app.get("/v1/operations/{name}")
def get_operation(name: str, request: Request, caller: Optional[Caller] = Depends(optional_caller),
                  collection: Optional[str] = Query(default=None, max_length=40)):
    """One operation's discovery entry (by its name or a compatibility alias)."""
    base = discovery.base_url(request)
    found = discovery.find(_discoverable(caller, base, collection), name)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown operation '{name}'; see GET /v1/operations")
    return {**found, "how_to_call": discovery.how_to_call(base, MAX_TASKS)}


def _collections_call(fn, *args):
    if not db.configured():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="catalog store not configured")
    try:
        return fn(*args)
    except catalog_collections.CollectionError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    except db.DatabaseUnavailable:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="catalog store unavailable") from None


@app.get("/v1/admin/app/connection", dependencies=[Depends(require_operator)], include_in_schema=False)
def admin_app_connection(email: str):
    """The end-user app: is this user's Google connection stored and usable (operator; never shows a token)."""
    return enduser_api.connection_check(email)


@app.post("/v1/admin/app/chat-interpret", dependencies=[Depends(require_operator)], include_in_schema=False)
def admin_chat_interpret(body: Dict[str, Any] = Body(...)):
    """The end-user app's plain-English appointment requests, read only (operator; the eval set runs through it):
    {context, text, answers} -> what chat.interpret makes of them. Nothing is booked or stored. In a conversation
    (the thread): history (the messages so far, as the thread shows them to the model), recent (what they talked
    about: {customers, appointments} ids) and open ({text, answers, question?}: the request Cognex waits on, which
    the message continues when the model says so); kind (optional): the open request's kind, which answers keep.
    `usage`: each model call's tokens and cost, and their sum."""
    from app import ai_usage
    calls = ai_usage.collect()       # every model call of this reading: tokens and cost (operator only)
    out = _chat_interpret(body)
    out["usage"] = {"calls": calls, "cost_usd": round(sum(c["cost_usd"] or 0 for c in calls), 6)}
    return out


def _chat_interpret(body: Dict[str, Any]) -> Dict[str, Any]:
    """The conversation -> the checked plan (plan.py), as the thread reads it: `history` (the messages so far, as
    "Owner: ..." / "Breachs: ..." lines) or `answers` (Q/A pairs after `text`), then `text`, the new message;
    `plan`: the plan so far (optional)."""
    from app.enduser import plan as PL
    from app.scheduling import translate as T
    if not T.enabled():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="translator not configured")
    if not isinstance(body.get("context"), dict) or not isinstance(body.get("text"), str):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="body must be {context, text, answers?}")
    try:
        text, ctx = body["text"][:2000], dict(body["context"])
        conversation = [str(h)[:2000] for h in body.get("history") or []][-PL.HISTORY:]
        answers = [a for a in body.get("answers") or [] if isinstance(a, dict)][:10]
        if answers and not conversation:          # a request and the answers to its questions, in order
            conversation = [f"Owner: {text}"]
            for a in answers:
                conversation += [f"Breachs: {a.get('question', '')}", f"Owner: {a.get('answer', '')}"]
        else:
            conversation.append(f"Owner: {text}")
        so_far = body.get("plan") if isinstance(body.get("plan"), dict) else None
        return PL.interpret(ctx, conversation, so_far)
    except T.SchemaRejected as exc:          # the operator sees why the model's service refused the plan's schema
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"schema rejected: {exc}") from None
    except T.TranslatorUnavailable as exc:   # the operator sees the model's own error, when there was one
        why = T.LAST_ERROR.get()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=str(exc) + (f" ({why})" if why else "")) from None
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=f"bad context: {exc}") from None


@app.post("/v1/admin/app/horizon/run", dependencies=[Depends(require_operator)], include_in_schema=False)
def admin_horizon_run():
    """One pass of the end-user app's rolling horizon now (operator; it also runs hourly by itself)."""
    from app.enduser import horizon
    return horizon.tick()


@app.post("/v1/admin/app/watch/{action}", dependencies=[Depends(require_operator)], include_in_schema=False)
def admin_app_watch(action: str, body: Dict[str, Any] = Body(...)):
    """Push notifications for one business's calendars (operator): start | stop | sync | status, body {email}.
    start: a channel per calendar we created; sync: what changed since the last sync (attendee answers too)."""
    from app.enduser import watch
    if action not in ("start", "stop", "sync", "status") or not isinstance(body.get("email"), str):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="POST .../watch/start|stop|sync|status {email}")
    return watch.operator(action, body["email"])


@app.post("/v1/admin/app/automations/run", dependencies=[Depends(require_operator)], include_in_schema=False)
def admin_automations_run():
    """One pass of the end-user app's automations now (operator; it also runs every minute by itself)."""
    from app.enduser import automations
    return automations.tick()


@app.get("/v1/admin/collections", dependencies=[Depends(require_operator)], include_in_schema=False)
def admin_collections():
    """Every catalog collection with its items (operator)."""
    return {"collections": list(_collections_call(catalog_collections.all_collections).values())}


@app.put("/v1/admin/collections/{name}", dependencies=[Depends(require_operator)], include_in_schema=False)
def admin_put_collection(name: str, body: Dict[str, Any] = Body(...)):
    """Create or replace a collection: {"title": ..., "items": [{"repo": "owner/repo"} | {"operation": NAME}]}.
    It narrows GET /v1/operations?collection=NAME; nothing is deleted or blocked."""
    return _collections_call(catalog_collections.put, name, body)


@app.delete("/v1/admin/collections/{name}", dependencies=[Depends(require_operator)], include_in_schema=False)
def admin_delete_collection(name: str):
    if not _collections_call(catalog_collections.delete, name):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown collection '{name}'")
    return {"deleted": name}


@app.get("/v1/open-source")
def open_source() -> Dict[str, Any]:
    """Public: the open-source projects behind the operations, with their licenses (attribution page)."""
    projects = [{"operation": e.name, "project": b.project, "license": b.license, "copyright": b.copyright,
                 "source": b.source} for e in catalog.ENTRIES for b in e.projects]
    published = _published_safe()
    projects += [{"operation": name, "project": cap.built_on.project, "license": cap.built_on.license,
                  "copyright": cap.built_on.copyright, "source": cap.built_on.source}
                 for name, (cap, _) in published.items()]
    return {"projects": projects}


_STDERR_MARKER = "; last stderr:"


@dataclass
class _Plan:
    """A task after routing and input validation, before anything runs or is charged."""
    task: Task
    echo: Optional[str] = None          # operation name to report (what the caller sent, or the chosen one)
    public: Optional[str] = None
    spec: Any = None
    inputs: Optional[Dict[str, Any]] = None
    routing: Optional[Dict[str, Any]] = None
    done: Optional[Dict[str, Any]] = None  # answered without running: error or clarification (free)

    @property
    def runnable(self) -> bool:
        return self.done is None


def _precheck(ref: str, inputs: Dict[str, Any]) -> Optional[str]:
    """A manifest's precheck (module:function): None, or why the inputs are invalid (OperationError)."""
    import importlib
    module, fn = ref.split(":")
    try:
        problem = getattr(importlib.import_module(module), fn)(inputs)
    except OperationError as exc:
        return str(exc)
    return problem if isinstance(problem, str) and problem else None


def _plan(task: Task, private: Optional[Dict[str, Any]] = None) -> _Plan:
    private = private or {}
    if task.operation is not None:
        found = lookup(task.operation)
        if found is None and task.operation in private:  # a published import, or the caller's own
            cap, spec = private[task.operation]
            problem = router.validation_error(cap, task.inputs)
            if problem:
                return _Plan(task, echo=task.operation, done={"status": "error", "error_type": "invalid_input",
                                                              "error": problem})
            return _Plan(task, echo=task.operation, public=task.operation, spec=spec, inputs=task.inputs)
        if found is None:
            return _Plan(task, echo=task.operation, done={
                "status": "error", "error_type": "unknown_operation",
                "error": f"unknown operation '{task.operation}'; see GET /v1/operations"})
        public, spec = found
        cap = CAPABILITIES.get(public)
        problem = router.validation_error(cap, task.inputs) if cap else None
        missing = [k for k in (cap.requires_env if cap else ()) if not os.environ.get(k)]
        if missing:  # free: the server can't run it
            return _Plan(task, echo=task.operation, done={
                "status": "error", "error_type": "not_configured",
                "error": f"operation '{public}' is not configured on this server"})
        if not problem and cap is not None and cap.precheck:
            problem = _precheck(cap.precheck, task.inputs)
        if problem:  # rejected before running, so not charged
            return _Plan(task, echo=task.operation, done={"status": "error", "error_type": "invalid_input",
                                                          "error": problem})
        return _Plan(task, echo=task.operation, public=public, spec=spec, inputs=task.inputs)

    caps = list(CAPABILITIES.values()) + [cap for cap, _ in private.values()]
    decision = router.route(task.request, task.data, caps)
    if not decision.runnable:
        return _Plan(task, echo=decision.capability.name if decision.capability else None, done={
            "status": "needs_clarification", "question": decision.question, "options": decision.options})
    name = decision.capability.name
    if any(not os.environ.get(k) for k in decision.capability.requires_env):
        return _Plan(task, echo=name, done={"status": "error", "error_type": "not_configured",
                                            "error": f"operation '{name}' is not configured on this server"})
    spec = OPERATIONS[name] if name in OPERATIONS else private[name][1]
    return _Plan(task, echo=name, public=name, spec=spec, inputs=decision.inputs,
                 routing={"matched": decision.matched, "confidence": decision.confidence})


async def _run(plan: _Plan, diagnostics: bool, on_start: Optional[Callable[[], None]] = None,
               on_refund: Optional[Callable[[], None]] = None) -> TaskResult:
    started = time.perf_counter()
    task = plan.task

    def result(**kw) -> TaskResult:
        return TaskResult(id=task.id, operation=plan.echo, routing=plan.routing,
                          duration_ms=round((time.perf_counter() - started) * 1000, 1), **kw)

    if plan.done is not None:
        return result(**plan.done)
    public, spec, inputs = plan.public, plan.spec, plan.inputs
    timeout = min(task.timeout_s or spec.default_timeout, spec.max_timeout)
    loop = asyncio.get_running_loop()
    try:
        if spec.runner is not None:  # customer import: a fresh sandbox per call
            output = await loop.run_in_executor(_executor, spec.runner, inputs, timeout, on_start)
        elif spec.inline is not None:
            def run_inline():
                if on_start is not None:
                    on_start()
                return spec.inline(inputs)
            output = await asyncio.wait_for(loop.run_in_executor(_executor, run_inline), timeout)
        else:
            output = await loop.run_in_executor(_executor, WORKERS[spec.worker].call,
                                                spec.internal or public, inputs, timeout, on_start)
        if plan.echo == public:  # engine-specific fields are only kept for the original names
            for key in catalog.ENGINE_FIELDS.get(public, ()):
                output.pop(key, None)
        return result(status="ok", output=output)
    except OperationError as exc:
        return result(status="error", error_type="invalid_input", error=str(exc))
    except ServiceUnavailable as exc:  # nothing wrong with the request: not charged
        if on_refund is not None:
            on_refund()
        return result(status="error", error_type=exc.error_type, error=str(exc))
    except WorkerFailure as exc:
        message = str(exc)
        if not diagnostics:  # worker stderr is shared across requests: never show it to customers
            message = message.split(_STDERR_MARKER, 1)[0]
            if spec.internal:  # name the operation the way the customer knows it
                message = message.replace(spec.internal, public)
        return result(status="error", error_type=exc.error_type, error=message)
    except asyncio.TimeoutError:
        return result(status="error", error_type="timeout", error=f"operation exceeded {timeout:g}s")
    except Exception as exc:  # never let one task fail the whole request
        log.exception("task %s failed", task.id)
        return result(status="error", error_type="operation_failed", error=f"{type(exc).__name__}: {exc}")


@app.post("/v1/execute", response_model=ExecuteResponse, response_model_exclude_none=True,
          responses={402: {"description": "insufficient_credits: nothing was run"}})
async def execute(request: ExecuteRequest, response: Response, caller: Caller = Depends(require_api_key)):
    """Run all tasks concurrently; tasks for the same library are queued on that library's worker.

    A task names an operation, or gives a plain-English `request` plus `data`; Cognex then picks
    a registered operation or answers with one short question (status needs_clarification).
    Every task is routed and its inputs validated before anything runs.

    Customer keys (when BILLING_MODE=on): 1 credit per operation that will run. The full batch
    cost is reserved atomically before any work starts (402 insufficient_credits otherwise);
    operations that never start are refunded. Clarifications, unknown operations and inputs that
    fail validation are free. Calls made with a customer key are recorded as usage. The operator
    key is never charged.
    """
    started = time.perf_counter()
    loop = asyncio.get_running_loop()
    reservation: Optional[billing.Reservation] = None
    owner = caller.owner
    if owner is not None and owner.kind == "customer":   # per-key rate limit: nothing runs or is charged
        allowed, cap, left, retry = ratelimit.check(str(owner.key_id))
        if allowed and cap:
            response.headers.update(ratelimit.headers(cap, left, 0.0))
        if not allowed:
            return JSONResponse(status_code=429, headers=ratelimit.headers(cap, 0, retry), content={
                "error": "rate_limited", "limit_per_minute": cap, "retry_after_s": max(1, math.ceil(retry)),
                "message": f"Too many requests for this API key: the limit is {cap} per minute. "
                           f"Try again in {max(1, math.ceil(retry))} s, or send several tasks in one request."})
    private: Dict[str, Any] = {}   # imported operations this caller may use (published + its own)
    checking = owner is not None and owner.kind == "import_check"
    if checking or any(t.request is not None or lookup(t.operation) is None for t in request.tasks):
        def load_imports() -> Dict[str, Any]:
            if checking:
                return private_imports.capabilities_for(owner.customer_id, owner.scope)
            own = private_imports.capabilities_for(owner.customer_id) if owner is not None else {}
            return {**own, **(private_imports.published() if db.configured() else {})}
        try:
            private = await loop.run_in_executor(_executor, load_imports)
        except db.DatabaseUnavailable:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="key store unavailable") from None
    if checking:  # Cognex's verification key: its one import only
        if any(t.operation not in private for t in request.tasks):
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="this key may only call the import it verifies")
    plans = await loop.run_in_executor(_executor, lambda: [_plan(t, private) for t in request.tasks])
    background = [p for p in plans if p.runnable and _runs_as_job(p, private)]
    queued: Dict[str, TaskResult] = {}
    if background:
        if not db.configured():
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="background jobs need the database")
        for p in background:  # each job reserves its own credit and runs on its own
            res = await _start_job(p, caller, private)
            if isinstance(res, JSONResponse):
                return res
            queued[p.task.id] = res
    runnable = [p for p in plans if p.runnable and p.task.id not in queued]
    cost = sum(_credits(p) for p in runnable)
    if owner is not None and owner.kind == "customer" and cost and billing.enforced():
        max_seconds = sum(min(p.task.timeout_s or p.spec.default_timeout, p.spec.max_timeout) for p in runnable) + 120
        try:
            reservation = await loop.run_in_executor(_executor, billing.reserve, caller.owner, cost, max_seconds)
        except billing.BillingError as exc:
            return error_response(exc)
        except db.DatabaseUnavailable:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="credit store unavailable") from None

    charged = 0
    try:
        def on_start_of(p: "_Plan") -> Optional[Callable[[], None]]:
            return (lambda: reservation.mark_started(_credits(p))) if reservation is not None else None

        def on_refund_of(p: "_Plan") -> Optional[Callable[[], None]]:
            return (lambda: reservation.unmark_started(_credits(p))) if reservation is not None else None
        direct = [p for p in plans if p.task.id not in queued]
        ran = dict(zip([p.task.id for p in direct],
                       await asyncio.gather(*(_run(p, caller.kind == "operator", on_start_of(p), on_refund_of(p)) for p in direct))))
        results = [queued.get(p.task.id) or ran[p.task.id] for p in plans]
    finally:
        if reservation is not None:  # charge started operations, release the rest (also on errors)
            try:
                charged = await loop.run_in_executor(_executor, billing.settle, reservation)
            except Exception as exc:  # the sweeper settles it from the persisted start count
                log.error("settling reservation %s failed: %s", reservation.id, type(exc).__name__)
                charged = reservation.started
    if owner is not None and owner.kind == "customer":
        await _record_usage(owner, (time.perf_counter() - started) * 1000,
                            [r for r in results if r.status != "queued"], charged, private)
    return ExecuteResponse(results=results)


# -- Cognex Scheduling: REST paths onto the same operations (same key, rate limit, validation and credits) --
SCHEDULE_HTTP = {"timeout": 504, "invalid_input": 400, "not_configured": 503, "translator_unavailable": 503}


async def _schedule(operation: str, body: Dict[str, Any], response: Response, caller: "Caller"):
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "invalid_input", "message": "the body must be a JSON object"})
    task = Task(id="schedule", operation=operation, inputs=body)
    out = await execute(ExecuteRequest(tasks=[task]), response, caller)
    if isinstance(out, Response):   # 429 rate_limited, 402 insufficient_credits: as /v1/execute answers them
        return out
    r = out.results[0]
    if r.status == "ok":
        return r.output
    code = SCHEDULE_HTTP.get(r.error_type or "", 500)
    return JSONResponse(status_code=code, content={"error": r.error_type, "message": r.error})


@app.post("/v1/schedule/build", tags=["scheduling"], responses={402: {"description": "insufficient_credits"}})
async def schedule_build(response: Response, body: Dict[str, Any] = Body(...), caller: Caller = Depends(require_api_key)):
    """Build a schedule: {people, resources, slots, rules} -> {status, schedule, rules_met, soft_score}.
    The same as POST /v1/execute with operation scheduling.build (2 credits)."""
    return await _schedule("scheduling.build", body, response, caller)


@app.post("/v1/schedule/repair", tags=["scheduling"], responses={402: {"description": "insufficient_credits"}})
async def schedule_repair(response: Response, body: Dict[str, Any] = Body(...), caller: Caller = Depends(require_api_key)):
    """Repair a schedule after a change, moving as few people as possible:
    {people, resources, slots, rules, current_schedule, change} -> {status, schedule, changes, ...}.
    The same as POST /v1/execute with operation scheduling.repair (2 credits)."""
    return await _schedule("scheduling.repair", body, response, caller)


@app.post("/v1/schedule/free_slots", tags=["scheduling"], responses={402: {"description": "insufficient_credits"}})
async def schedule_free_slots(response: Response, body: Dict[str, Any] = Body(...), caller: Caller = Depends(require_api_key)):
    """Open slots for booking: {resources, bookings, slot_length, window, ...} -> {free, count, truncated, closed}.
    The same as POST /v1/execute with operation scheduling.free_slots (1 credit)."""
    return await _schedule("scheduling.free_slots", body, response, caller)


@app.post("/v1/schedule/translate", tags=["scheduling"], responses={402: {"description": "insufficient_credits"},
                                                                    503: {"description": "not_configured or "
                                                                          "translator_unavailable (not charged)"}})
async def schedule_translate(response: Response, body: Dict[str, Any] = Body(...), caller: Caller = Depends(require_api_key)):
    """Plain English -> rule blocks, said back in plain words to confirm (or questions when something is
    unclear): {text, context, rules?, answers?} -> {status, rules, added, removed, words, questions, confirm, ...}.
    It never builds a schedule. The same as POST /v1/execute with operation scheduling.translate (1 credit)."""
    return await _schedule("scheduling.translate", body, response, caller)


@app.get("/v1/schedule/rules", tags=["scheduling"])
def schedule_rules() -> Dict[str, Any]:
    """The rule blocks: a JSON schema and an example for each (free, no key needed)."""
    from app.scheduling import rules as schedule_rules_mod
    return schedule_rules_mod.catalog()


def _credits(p: "_Plan") -> int:
    """What a task costs when it runs: its operation's `credits` (1 unless the manifest says otherwise)."""
    return int(getattr(p.spec, "credits", catalog.CREDITS_PER_OPERATION))


def _runs_as_job(p: "_Plan", private: Dict[str, Any]) -> bool:
    if p.task.run_async is not None:
        return bool(p.task.run_async)
    cap = CAPABILITIES.get(p.public) or (private.get(p.public) or (None,))[0]
    return bool(getattr(cap, "long_running", False))


async def _start_job(p: "_Plan", caller: "Caller", private: Dict[str, Any]):
    """Queue one task as a background job (its credit is reserved now and settled when it ends)."""
    loop = asyncio.get_running_loop()
    owner = caller.owner
    reservation = None
    if owner is not None and owner.kind == "customer" and billing.enforced() and _credits(p):
        max_seconds = min(p.task.timeout_s or p.spec.default_timeout, p.spec.max_timeout) + 120
        try:
            reservation = await loop.run_in_executor(_executor, billing.reserve, owner, _credits(p), max_seconds)
        except billing.BillingError as exc:
            return error_response(exc)
    job_id = await loop.run_in_executor(_executor, async_jobs.create, owner.customer_id if owner else None,
                                        owner.key_id if owner else None, p.echo or p.public)

    def record(result: "TaskResult", charged: int) -> None:
        if owner is not None and owner.kind == "customer":
            accounts.record_usage(owner, result.duration_ms, [{
                "operation": _usage_name(result, private), "status": result.status,
                "error_type": result.error_type, "duration_ms": result.duration_ms}], charged)

    refund = (lambda: reservation.unmark_started(_credits(p))) if reservation is not None else None
    async_jobs.start(job_id, lambda on_start: _run(p, caller.kind == "operator", on_start, refund), reservation, record,
                     _credits(p))
    return TaskResult(id=p.task.id, operation=p.echo, routing=p.routing, status="queued", job_id=str(job_id),
                      duration_ms=0.0)


@app.get("/v1/jobs/{job_id}")
def get_job(job_id: uuid.UUID, caller: Caller = Depends(require_api_key)) -> Dict[str, Any]:
    """The result of a background job started by POST /v1/execute (same customer, any of its keys).

    status: queued | running | ok (output) | error (error_type, error). Results are kept for a day."""
    if caller.owner is not None and caller.owner.kind != "customer":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    try:
        job = async_jobs.get(job_id, caller.owner.customer_id if caller.owner else None)
    except db.DatabaseUnavailable:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="job store unavailable") from None
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    return job


def _usage_name(r: TaskResult, private: Dict[str, Any]) -> str:
    if r.operation and r.operation in private:
        return r.operation
    if r.status == "needs_clarification" and (r.operation is None or lookup(r.operation) is None):
        return "router"
    found = lookup(r.operation) if r.operation else None
    return found[0] if found else "unknown"


async def _record_usage(owner: accounts.KeyOwner, duration_ms: float, results: List[TaskResult],
                        credits_charged: int, private: Optional[Dict[str, Any]] = None) -> None:
    # Only the operation's public name (registered names only), outcome and timing are recorded:
    # never inputs, data, plain-English requests, outputs or questions.
    entries = [{"operation": _usage_name(r, private or {}), "status": r.status, "error_type": r.error_type,
                "duration_ms": r.duration_ms} for r in results]
    try:
        await asyncio.get_running_loop().run_in_executor(
            _executor, accounts.record_usage, owner, round(duration_ms, 1), entries, credits_charged)
    except Exception as exc:  # the work is done; don't fail the response, but make it visible
        log.error("usage recording failed for key %s: %s", owner.key_id, type(exc).__name__)
