"""The owner's conversation with Cognex as one thread, read the way a text thread is read (SMS later).

    POST   /app/v1/thread {text}     the owner's message -> Cognex's reply (and the request behind it)
    GET    /app/v1/thread            the messages, newest last (?before=<seq> for older ones)
    DELETE /app/v1/thread            forgets the thread (the requests stay in the chat history until deleted)

A message is one of:
  a short reply to the open Cognex message, read here without the model (and not counted toward the daily
          limit): "YES" confirms what it proposes, "NO" drops it, "1"-"3" picks a time or an answer's option;
  a continuation of the request Cognex is waiting on (its question answered, or "actually make it 4pm"): the
          same request worked out again with the new words, nobody emailed until it is confirmed;
  a new request, read with the conversation so far: the last messages (up to HISTORY, from the last
          HISTORY_HOURS) with what each Cognex message was about, so "move her to Thursday" is the customer
          just talked about. A pronoun points only at what the thread talked about; otherwise it is asked.
Every request goes through the same path as POST /chat (chat_api): the same checks, preview and confirm.
"""
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from app.enduser import appointments_api as A
from app.enduser import chat as C
from app.enduser import chat_api as CA
from app.enduser import store
from app.enduser.api import AppError, _db, router, signed_in

HISTORY = 10
HISTORY_HOURS = 24
YES = {"yes", "y", "ok", "okay", "confirm", "sure", "yep", "yeah", "do it", "go ahead", "book it", "yes please"}
NO = {"no", "n", "nope", "cancel", "stop", "never mind", "nevermind", "forget it", "dont", "don't", "no thanks"}
ADDED = "(the owner adds)"


def _norm(t: str) -> str:
    return " ".join(re.sub(r"[^\w\s'@.+-]", " ", (t or "").lower()).split())


def _public(m: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": str(m["id"]), "seq": m["seq"], "role": m["role"], "text": m["text"], "buttons": m["buttons"],
            "open": m["state"] == "open", "created_at": m["created_at"].isoformat(),
            **({"proposal_id": str(m["proposal_id"])} if m.get("proposal_id") else {})}


# -- what a message was about, kept by stable refs (the model's ids are per request) ----------------------------
def _about(ctx: Dict[str, Any], req: Dict[str, Any], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    by_c = {c["id"]: c for c in ctx.get("customers", [])}
    by_a = {a["id"]: a for a in ctx.get("appointments", [])}
    out: Dict[str, List[str]] = {"customers": [], "appointments": [], "staff": []}
    cust = req.get("customer") or {}
    if cust.get("id") in by_c:
        out["customers"].append(by_c[cust["id"]]["email"].lower())
    elif cust.get("email"):
        out["customers"].append(cust["email"].lower())
    if req.get("appointment") in by_a:
        out["appointments"].append(by_a[req["appointment"]]["ref"])
        c = by_c.get(by_a[req["appointment"]]["customer"])
        if c and c["email"].lower() not in out["customers"]:
            out["customers"].append(c["email"].lower())
    if req.get("staff"):
        out["staff"].append(req["staff"])
    for k, v in (extra or {}).items():
        out[k] = list(dict.fromkeys(out.get(k, []) + v))
    return {k: v for k, v in out.items() if v}


def _recent(ctx: Dict[str, Any], msgs: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """What the thread talked about, as this request's ids (customers c1.., appointments a1..)."""
    cid = {c["email"].lower(): c["id"] for c in ctx.get("customers", [])}
    aid = {a["ref"]: a["id"] for a in ctx.get("appointments", [])}
    out: Dict[str, List[str]] = {"customers": [], "appointments": []}
    for m in msgs:
        ab = m.get("about") or {}
        out["customers"] += [cid[e] for e in ab.get("customers", []) if e in cid]
        out["appointments"] += [aid[r] for r in ab.get("appointments", []) if r in aid]
    return {k: list(dict.fromkeys(v)) for k, v in out.items()}


def _history(ctx: Dict[str, Any], msgs: List[Dict[str, Any]]) -> List[str]:
    """The conversation as the model reads it: Cognex's words without email addresses (the model sees a customer's
    email only when the owner wrote it), each with what it was about by this request's ids."""
    names = {c["email"].lower(): (c["id"], c.get("name") or c["id"]) for c in ctx.get("customers", [])}
    appts = {a["ref"]: a for a in ctx.get("appointments", [])}
    out = []
    for m in msgs:
        if m["role"] == "owner":
            out.append(f"Owner: {m['text']}")
            continue
        ab, bits = m.get("about") or {}, []
        bits += [f"customer {names[e][0]} ({names[e][1]})" for e in ab.get("customers", []) if e in names]
        bits += [f"appointment {appts[r]['id']} ({appts[r]['type']} {appts[r]['start'].replace('T', ' ')})"
                 for r in ab.get("appointments", []) if r in appts]
        bits += [f"staff {s}" for s in ab.get("staff", [])]
        text = C.EMAIL.sub("<email>", m["text"])
        out.append(f"Cognex: {text}" + (f" [about: {'; '.join(bits)}]" if bits else ""))
    return out


# -- Cognex's reply -------------------------------------------------------------------------------------------
def _reply(view: Dict[str, Any]) -> Tuple[str, List[Dict[str, str]], str]:
    """(text, buttons, state) for a request's view: one question at a time with numbered options, a proposal
    with YES / NO (and its other times as 2 and 3), or a plain answer."""
    status = view.get("status")
    if status == "needs_answers" and view.get("questions"):
        q = view["questions"][0]
        opts = q.get("options") or []
        text = q["question"] + ("".join(f"\n{i + 1}) {o}" for i, o in enumerate(opts)))
        return text, [{"label": o, "reply": str(i + 1)} for i, o in enumerate(opts)], "open"
    if status == "ready":
        opts = view.get("options") or []
        text = view.get("words") or ""
        if len(opts) > 1:
            text += "\nOther times: " + "; ".join(f"{i + 1}) {o['words']}" for i, o in enumerate(opts) if i)
        buttons = [{"label": "Yes", "reply": "YES"}] + [{"label": opts[i]["words"], "reply": str(i + 1)}
                                                        for i in range(1, len(opts))] + [{"label": "No", "reply": "NO"}]
        return text, buttons, "open"
    return view.get("words") or view.get("message") or "", [], "done"


def _say(bid: uuid.UUID, text: str, *, buttons=(), proposal_id=None, about=None, state="done", data=None):
    return _db(store.add_message, bid, "cognex", text, buttons=buttons, proposal_id=proposal_id, about=about,
               state=state, data=data)


# -- the owner's message --------------------------------------------------------------------------------------
class ThreadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=2000)


@router.post("/thread")
def post_message(body: ThreadIn, who: Dict[str, Any] = Depends(signed_in)):
    bid = who["business_id"]
    open_ = _db(store.open_message, bid)
    mine = _db(store.add_message, bid, "owner", body.text)
    reply, view = handle(bid, body.text, open_)
    out: Dict[str, Any] = {"messages": [_public(mine), _public(reply)]}
    if view is not None:
        out["request"] = view
    return out


def handle(bid: uuid.UUID, text: str, open_: Optional[Dict[str, Any]]):
    """The owner's message -> (Cognex's reply message, the request's view or None)."""
    p = None
    if open_ is not None and open_.get("proposal_id"):
        p = _db(store.proposal, bid, open_["proposal_id"], "chat")
    t = _norm(text)
    if open_ is not None and (open_.get("data") or {}).get("choosing"):
        got = _choice(bid, open_, p, t)
        if got is not None:
            return got
    if open_ is not None and t in NO:
        _db(store.update_message, bid, open_["id"], state="done")
        return _say(bid, "OK, nothing changed."), None
    if p is not None:
        interp, prop = p["result"]["interpret"], p["result"]["proposal"]
        ready = interp["status"] == "ready" and prop is not None and prop.get("status") == "ready"
        n = int(t) if t.isdigit() else None
        if ready and t in YES:
            return _confirm(bid, open_, p, 0)
        if ready and n and 1 < n <= len(prop.get("options") or []):
            return _confirm(bid, open_, p, n - 1)
        qs = interp.get("questions") or []
        if interp["status"] == "needs_answers" and qs and n and 1 <= n <= len(qs[0].get("options") or []):
            text = qs[0]["options"][n - 1]                       # "2": the second option, as if typed
            return _request(bid, text, open_, p, force=True)
    return _request(bid, text, open_, p)


def _request(bid: uuid.UUID, text: str, open_, p, force: bool = False):
    """A message the model reads, with the conversation so far: it continues the open request or is a new one."""
    setup = A._setup_all(bid)
    ctx = CA.context(bid, setup)
    since = datetime.now(timezone.utc) - timedelta(hours=HISTORY_HOURS)
    msgs = [m for m in reversed(_db(store.thread, bid, HISTORY + 1)) if m["created_at"] >= since][:-1]  # not this one
    ctx["recent"] = _recent(ctx, msgs)
    history = _history(ctx, msgs)
    state: Dict[str, Any] = {"continues": False}

    def then(raw):
        if p is not None and (force or raw.get("continues")):
            interp = p["result"]["interpret"]
            qs = interp.get("questions") or [] if interp["status"] == "needs_answers" else []
            q = qs[0] if qs else {"question": ADDED}
            state["continues"] = True
            answers = list(p["request"].get("answers", [])) + [
                {"question": q["question"], "answer": text, **({"about": q["about"]} if q.get("about") else {})}]
            return p["request"]["text"], answers
        return text, []
    seen: Dict[str, Any] = {}
    _, interp, prop = CA._run(bid, text, [], ctx, history=history, then=then, seen=seen)
    said = (seen.get("text", text), seen.get("answers", []))
    if state["continues"]:
        pid = p["id"]
        _db(store.update_proposal, pid, {"text": said[0], "context": ctx, "answers": said[1]},
            {"interpret": interp, "proposal": prop})
    else:
        pid = _db(store.new_proposal, bid, "chat", {"text": text, "context": ctx, "answers": []},
                  {"interpret": interp, "proposal": prop})
    view = CA._view(pid, interp, prop)
    words, buttons, st = _reply(view)
    about = _about(ctx, interp.get("request") or {})
    msg = _say(bid, words, buttons=buttons, proposal_id=pid, about=about, state=st)
    if st != "open" and open_ is not None:                    # the owner moved on: the old one waits no more
        _db(store.update_message, bid, open_["id"], state="done")
    return msg, view


def _confirm(bid: uuid.UUID, open_, p, option: int, choices: Optional[Dict[str, Any]] = None):
    """YES (or a number): what the open message proposes is done, through the same confirm as POST /chat/confirm.
    An absence whose appointments need a new time asks for each one first."""
    prop = p["result"]["proposal"]
    items = [it for it in prop.get("uncovered") or [] if not it.get("shift")]
    if choices is None and items:
        choices = {it["ref"]: "leave_open" for it in prop.get("uncovered") or [] if it.get("shift")}
        return _ask_choice(bid, open_, p, choices, items[0]), None
    choices = {**{it["ref"]: "leave_open" for it in prop.get("uncovered") or [] if it.get("shift")},
               **(choices or {})}
    try:
        out = CA.confirm_proposal(bid, p["id"], option, choices)
    except AppError as exc:
        if exc.status in (400, 404, 409):
            _db(store.update_message, bid, open_["id"], state="done")
            return _say(bid, f"Nothing was done: {exc.message}."), None
        raise
    _db(store.update_message, bid, open_["id"], state="done")
    ref = [(out.get("appointment") or {}).get("id")] if (out.get("appointment") or {}).get("id") else []
    done = out.get("words") or prop.get("words") or ""
    tell = out.get("emails_words") or ""
    text = "Done. " + done + ("" if not tell or tell in done else " " + tell)
    about = dict(open_.get("about") or {})
    if ref:
        about["appointments"] = list(dict.fromkeys(ref + about.get("appointments", [])))
    return _say(bid, text, proposal_id=p["id"], about=about), CA._public(out)


def _ask_choice(bid: uuid.UUID, open_, p, choices: Dict[str, Any], it: Dict[str, Any]):
    opts = [o["words"] for o in it.get("options") or []]
    text = f"{it['words']} can't stay as it is" + (f" ({it['why']})" if it.get("why") else "") + ". Choose:" + \
        "".join(f"\n{i + 1}) {o}" for i, o in enumerate(opts)) + f"\n{len(opts) + 1}) Cancel it"
    buttons = [{"label": o, "reply": str(i + 1)} for i, o in enumerate(opts)] + \
        [{"label": "Cancel it", "reply": str(len(opts) + 1)}]
    return _say(bid, text, buttons=buttons, proposal_id=p["id"], about=open_.get("about"), state="open",
                data={"choosing": it["ref"], "choices": choices})


def _choice(bid: uuid.UUID, open_, p, t: str):
    """A number while Cognex asks what to do with one appointment of an absence."""
    if p is None or not t.isdigit():
        return None
    prop = p["result"]["proposal"]
    items = [it for it in prop.get("uncovered") or [] if not it.get("shift")]
    ref = open_["data"]["choosing"]
    it = next((x for x in items if x["ref"] == ref), None)
    n = int(t)
    if it is None or not 1 <= n <= len(it.get("options") or []) + 1:
        return None
    choices = {**open_["data"].get("choices", {}), ref: n - 1 if n <= len(it.get("options") or []) else "cancel"}
    left = [x for x in items if x["ref"] not in choices]
    if left:
        return _ask_choice(bid, open_, p, choices, left[0]), None
    return _confirm(bid, open_, p, 0, choices)


@router.get("/thread")
def get_thread(limit: int = Query(50, ge=1, le=200), before: Optional[int] = None,
               who: Dict[str, Any] = Depends(signed_in)):
    msgs = _db(store.thread, who["business_id"], limit, before)
    return {"messages": [_public(m) for m in reversed(msgs)],
            "next_before": msgs[-1]["seq"] if len(msgs) == limit else None}


@router.delete("/thread")
def delete_thread(who: Dict[str, Any] = Depends(signed_in)):
    return {"deleted": _db(store.delete_thread, who["business_id"])}
