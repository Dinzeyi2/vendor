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

Cognex also writes first: every needs-you item (horizon.needs_you) is posted once as a message with its buttons
(`sync`, from the minute loop and on GET): "Ben Test declined ... offer it to Ali? [Yes] [No]", a week that couldn't
be scheduled with the solver's tested fixes [1] [2], published weeks following old rules [Yes] [No]. Items wait side
by side; a short reply answers only the newest message, and only when nothing else arrived beside it since the
owner last wrote, else Cognex asks "Yes to which? 1) ... 2) ...". A reply goes through the item's own action
(/actions/{id}/confirm|dismiss, /future/apply, /appointments/{id}/staff); an item handled elsewhere is closed here.

Every Cognex message also carries `sms`: the same message as a text message (at most SMS_MAX characters: who is
emailed as a count, no addresses, the choices numbered, the replies said: "Reply YES, 2/3 or NO").
"""
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from app.enduser import appointments_api as A
from app.enduser import automations as AU
from app.enduser import chat as C
from app.enduser import chat_api as CA
from app.enduser import horizon_api as HA
from app.enduser import store
from app.enduser.api import AppError, _db, router, signed_in

log = logging.getLogger("cognex.enduser.thread")
SORRY = "Something went wrong on our side, try again."

HISTORY = 10
HISTORY_HOURS = 24
YES = {"yes", "y", "ok", "okay", "confirm", "sure", "yep", "yeah", "do it", "go ahead", "book it", "yes please"}
NO = {"no", "n", "nope", "cancel", "stop", "never mind", "nevermind", "forget it", "dont", "don't", "no thanks"}
DETAILS = {"details", "detail", "more details", "show details", "the details", "full details", "show me the details",
           "details please", "more", "tell me more", "what exactly", "explain"}
ADDED = "(the owner adds)"


def _norm(t: str) -> str:
    return " ".join(re.sub(r"[^\w\s'@.+-]", " ", (t or "").lower()).split())


def _public(m: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": str(m["id"]), "seq": m["seq"], "role": m["role"], "text": m["text"], "buttons": m["buttons"],
            **({"sms": sms(m["text"], m["buttons"])} if m["role"] == "cognex" else {}),
            "open": m["state"] == "open", "created_at": m["created_at"].isoformat(),
            **({"proposal_id": str(m["proposal_id"])} if m.get("proposal_id") else {})}


# -- the short form (SMS) -----------------------------------------------------------------------------------------
SMS_MAX = 320
_EMAILS = re.compile(r"\s*Emails: [^\n]*?(?=\n|$)")
_ADDR = re.compile(r"\s*<[^<>@\s]+@[^<>\s]+>")


def _tight(s: str) -> str:
    """Words a text message can do without: addresses, the room's place in brackets, a time's end."""
    s = _ADDR.sub("", s)
    s = re.sub(r" \([A-Z][\w'-]*(?: [A-Z][\w'-]*)*\)(?=[,.;\n]|$)", "", s)   # "Chair 1 (Downtown)" -> "Chair 1"
    s = re.sub(r"(\d\d:\d\d)-\d\d:\d\d", r"\1", s)                      # "13:00-13:45" -> "13:00"
    return " ".join(s.split(" ")).strip()


def _cut(s: str, n: int) -> str:
    if len(s) <= n:
        return s
    return s[:max(n - 1, 0)].rsplit(" ", 1)[0].rstrip(" ,.;:(") + "…"


def sms(text: str, buttons: List[Dict[str, str]]) -> str:
    """The message as a text message (SMS-ready, at most SMS_MAX characters): who is emailed as a count, no
    addresses, the choices numbered and the replies said ("YES", "NO", "1-3"). What a reply means is the same as
    in the thread: a short reply is read without the model."""
    emails = _EMAILS.search(text)
    n = len(re.findall(r"\(([a-z][^()]*)\)", emails.group(0))) if emails else 0
    body = _EMAILS.sub("", text)
    body = body.split("\nOther times:")[0]
    lines = [ln for ln in body.split("\n") if not re.match(r"^\d+\) ", ln)]   # numbered lines come from buttons
    main = _tight(" ".join(ln.strip() for ln in lines if ln.strip()))
    if n:
        main += f" ({n} emailed)" if not main.endswith(".") else f" {n} emailed."
    replies = [b for b in buttons or [] if b.get("reply")]
    if main.endswith(" YES?") and any(b["reply"] == "YES" for b in replies):   # "Reply YES or NO" says it
        main = main[:-5]
    nums = [b for b in replies if b["reply"].isdigit()]
    yes = any(b["reply"] == "YES" for b in replies)
    no = any(b["reply"] == "NO" for b in replies)
    opts = [f"{b['reply']}) {_tight(b['label'])}" for b in nums]
    said = (["YES"] if yes else []) + ([f"1-{len(nums)}" if len(nums) > 1 and nums[0]["reply"] == "1" else
                                        "/".join(b["reply"] for b in nums)] if nums else []) + (["NO"] if no else [])
    ask = ("Reply " + " or ".join([", ".join(said[:-1]), said[-1]] if len(said) > 1 else said)) if said else ""
    links = [b for b in buttons or [] if b.get("link")]
    if links and not said:
        ask = "Open the app to " + links[0]["label"][:1].lower() + links[0]["label"][1:] + "."
    out_opts = "\n".join(opts)
    room = SMS_MAX - len(ask) - (len(out_opts) + 1 if out_opts else 0) - 1
    if room < 60 and opts:                                                  # long choices: shortened first
        per = max((SMS_MAX - len(ask) - 61) // len(opts) - 1, 12)
        out_opts = "\n".join(_cut(o, per) for o in opts)
        room = SMS_MAX - len(ask) - len(out_opts) - 2
    parts = [_cut(main, room)] + ([out_opts] if out_opts else []) + ([ask] if ask else [])
    return "\n".join(p for p in parts if p)[:SMS_MAX]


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
        if "failed" in (m.get("data") or {}):           # "Something went wrong": the owner's words stay, not this
            continue
        if m["role"] == "owner":
            out.append(f"Owner: {m['text']}")
            continue
        ab, bits = m.get("about") or {}, []
        bits += [f"customer {names[e][0]} ({names[e][1]})" for e in ab.get("customers", []) if e in names]
        bits += [f"appointment {appts[r]['id']} ({appts[r]['type']} {appts[r]['start'].replace('T', ' ')})"
                 for r in ab.get("appointments", []) if r in appts]
        bits += [f"staff {s}" for s in ab.get("staff", [])]
        text = C.EMAIL.sub("<email>", m["text"])
        out.append(f"Breachs: {text}" + (f" [about: {'; '.join(bits)}]" if bits else ""))
    return out


# -- Cognex's reply -------------------------------------------------------------------------------------------
def simple(q: Dict[str, Any]) -> str:
    """One plain question, never a list to pick from: two or three short choices are said in it ("What does Tom
    do: dentist or hygienist?"), choices the question already says or longer lists are left out (the owner
    answers in words; a number still works)."""
    text = q["question"]
    opts = [re.sub(r"\s*<[^<>]*>", "", o).strip() for o in q.get("options") or []]
    low = text.lower()
    if not opts or len(opts) > 3 or any(o.lower() in low for o in opts) or any(len(o) > 40 for o in opts):
        return text
    if len(opts) == 1:                       # one known answer is an example, not a choice
        return f"{text} (e.g. {opts[0]})"
    said = ", ".join(opts[:-1]) + " or " + opts[-1]
    head, sep, tail = text.partition("?")
    return (f"{head}: {said}?{tail}" if sep and not tail.strip() else f"{text} ({said})")


def _reply(view: Dict[str, Any]) -> Tuple[str, List[Dict[str, str]], str]:
    """(text, buttons, state) for a request's view: one plain question at a time (`simple`), a proposal with YES /
    NO (a typed 2 or 3 still takes its other times), or a plain answer."""
    status = view.get("status")
    if status == "needs_answers" and view.get("questions"):
        q = view["questions"][0]                 # "Add them as new staff?": YES / NO answer it
        return simple(q), ([{"label": "Yes", "reply": "YES"}, {"label": "No", "reply": "NO"}] if q.get("yes_no")
                           else []), "open"
    if status == "ready":                    # what will be done, in short; YES does it ("details": all of it)
        text = view.get("summary") or view.get("words") or ""
        return text + " YES?", [{"label": "Yes", "reply": "YES"}, {"label": "No", "reply": "NO"},
                               {"label": "Details", "reply": "details"}], "open"
    text = view.get("words") or view.get("message") or ""
    why = [w for w in view.get("why") or [] if isinstance(w, str) and w and w not in text]
    if why and view.get("status") in ("nothing_fits", "cant"):   # never a dead end without the reason
        text = text.rstrip(".") + ": " + "; ".join(why) + "."
    return text, [], "done"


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
    before = _db(store.thread, bid, 20)
    opens = _db(store.open_messages, bid)
    mine = _db(store.add_message, bid, "owner", body.text)
    reply, view = handle(bid, body.text, opens, before)
    out: Dict[str, Any] = {"messages": [_public(mine), _public(reply)]}
    if reply.get("state") != "open":         # the owner's request is finished: Cognex's next item, if any, now
        _db(sync_quietly, bid, True)
    if view is not None:
        out["request"] = view
    return out


def _is_request(m: Dict[str, Any]) -> bool:
    """A Cognex message about the owner's own request (not a needs-you item or "Yes to which?")."""
    return m.get("item_key") is None and not any(k in (m.get("data") or {}) for k in store._SIDE)


def _close(bid: uuid.UUID, m: Dict[str, Any]) -> None:
    _db(store.update_message, bid, m["id"], state="done")


def handle(bid: uuid.UUID, text: str, opens: List[Dict[str, Any]], before: List[Dict[str, Any]]):
    """The owner's message -> (Cognex's reply message, the request's view or None). `opens`: the Cognex messages
    waiting for a reply, newest first; `before`: the thread before this message, newest first.

    A short reply (YES, NO, a number) answers the owner's own open request first (Cognex's items wait while one is
    open and come one at a time), else the newest waiting item; "Yes to which?" is only for an old thread that
    still has several items waiting side by side."""
    t = _norm(text)
    short = t in YES or t in NO or t.isdigit()
    req_open = next((m for m in opens if _is_request(m)), None)
    if t in DETAILS and req_open is not None and req_open.get("proposal_id"):   # the full words of the proposal
        got = _details(bid, req_open)
        if got is not None:
            return got
    if short and req_open is not None:          # the request the owner is in the middle of: always first
        got = _answer(bid, req_open, t)
        if got is not None:
            return got
    if short and opens and req_open is None:
        newest = next((m for m in before if m["role"] == "cognex"), None)
        if newest is not None and newest["state"] == "open" and (newest["data"] or {}).get("which"):
            return _which_reply(bid, newest, t, opens)
        last_mine = next((m["seq"] for m in before if m["role"] == "owner"), 0)
        fresh = [m for m in opens if m["seq"] > last_mine]
        if newest is not None and newest["state"] == "open" and len(fresh) <= 1:
            got = _answer(bid, newest, t)
            if got is not None:
                return got
        else:
            return _ask_which(bid, opens, t, text)
    for m in opens:                                 # the owner wrote something else: "which?" waits no more
        if (m["data"] or {}).get("which"):
            _close(bid, m)
    p = _db(store.proposal, bid, req_open["proposal_id"], "chat") if req_open and req_open.get("proposal_id") else None
    return _request(bid, text, req_open, p)


def _details(bid: uuid.UUID, m: Dict[str, Any]):
    """"details": everything the open proposal does, in full (who is emailed with their addresses), asked again."""
    p = _db(store.proposal, bid, m["proposal_id"], "chat")
    if p is None or p["result"]["interpret"]["status"] != "ready" or not p["result"]["proposal"]:
        return None
    view = CA._view(p["id"], p["result"]["interpret"], p["result"]["proposal"])
    if view.get("status") != "ready":
        return None
    return _again(bid, m, (view.get("words") or "").strip() + " YES?")


def _short(text: str, n: int = 70) -> str:
    line = (text or "").split("\n")[0]
    return line if len(line) <= n else line[:n].rsplit(" ", 1)[0].rstrip(" ,.;:(") + "…"


def _ask_which(bid: uuid.UUID, opens: List[Dict[str, Any]], t: str, text: str):
    cands = opens[:5]
    label = "Yes" if t in YES else "No" if t in NO else f'"{text.strip()}"'
    body = f"{label} to which?" + "".join(f"\n{i + 1}) {_short(m['text'])}" for i, m in enumerate(cands))
    return _say(bid, body, buttons=[{"label": _short(m["text"], 40), "reply": str(i + 1)} for i, m in enumerate(cands)],
                state="open", data={"which": [str(m["id"]) for m in cands], "reply": t}), None


def _which_reply(bid: uuid.UUID, w: Dict[str, Any], t: str, opens: List[Dict[str, Any]]):
    ids = w["data"]["which"]
    if t in NO:
        _close(bid, w)
        return _say(bid, "OK, nothing changed."), None
    if not (t.isdigit() and 1 <= int(t) <= len(ids)):
        _close(bid, w)
        return _say(bid, f"Reply with a number, 1-{len(ids)}." if len(ids) > 1 else "Reply 1, or NO.",
                    buttons=w["buttons"], state="open", data=w["data"]), None
    _close(bid, w)
    target = next((m for m in opens if str(m["id"]) == ids[int(t) - 1]), None)
    if target is None:
        return _say(bid, "That one is settled already; nothing was done."), None
    got = _answer(bid, target, w["data"]["reply"])
    return got if got is not None else (_say(bid, "Nothing was done: that reply doesn't fit it."), None)


def _answer(bid: uuid.UUID, m: Dict[str, Any], t: str):
    """A short reply to one waiting message -> (reply, view), or None when it doesn't answer it."""
    d = m["data"] or {}
    p = _db(store.proposal, bid, m["proposal_id"], "chat") if m.get("proposal_id") else None
    if d.get("choosing"):
        got = _choice(bid, m, p, t)
        if got is not None:
            return got
    if d.get("item"):
        return _item_reply(bid, m, t)
    if p is not None and (t in YES or t in NO):     # a yes/no question of the open request: YES / NO answer it
        interp = p["result"]["interpret"]
        qs = interp.get("questions") or []
        if interp["status"] == "needs_answers" and qs and qs[0].get("yes_no"):
            return _request(bid, "yes" if t in YES else "no", m, p, force=True)
    if t in NO:
        _close(bid, m)
        if d.get("action_id"):                      # a staff rework's appointment choice: the proposal is dismissed
            try:
                AU.dismiss(bid, uuid.UUID(d["action_id"]))
            except AppError:
                pass
        return _say(bid, "OK, nothing changed."), None
    if p is not None:
        interp, prop = p["result"]["interpret"], p["result"]["proposal"]
        ready = interp["status"] == "ready" and prop is not None and prop.get("status") == "ready"
        n = int(t) if t.isdigit() else None
        if ready and t in YES:
            return _confirm(bid, m, p, 0)
        if ready and n and 1 < n <= len(prop.get("options") or []):
            return _confirm(bid, m, p, n - 1)
        qs = interp.get("questions") or []
        if interp["status"] == "needs_answers" and qs and n and 1 <= n <= len(qs[0].get("options") or []):
            return _request(bid, qs[0]["options"][n - 1], m, p, force=True)   # "2": the second option, as typed
    return None


def _request(bid: uuid.UUID, text: str, open_, p, force: bool = False):
    """A message the model reads, with the conversation so far: it continues the open request or is a new one."""
    setup = A._setup_all(bid)
    ctx = CA.context(bid, setup)
    since = datetime.now(timezone.utc) - timedelta(hours=HISTORY_HOURS)
    msgs = [m for m in reversed(_db(store.thread, bid, HISTORY + 1)) if m["created_at"] >= since][:-1]  # not this one
    ctx["recent"] = _recent(ctx, msgs)
    history = _history(ctx, msgs)
    state: Dict[str, Any] = {"continues": False}
    asked = _question(p)
    known, requests, unread = _earlier(bid, msgs, open_)

    def then(raw):
        if p is not None and (force or raw.get("continues")):
            state["continues"] = True
            # what the owner wrote since this question, in order: the replies a model error left unread, then this
            # one; a retry of the same words counts once, and the request said again is no answer (it resumes).
            # A tapped option (force) answers the question on screen.
            replies: List[str] = [text] if force else []
            for r in ([] if force else unread + [text]):
                if (not replies or _norm(r) != _norm(replies[-1])) and _norm(r) not in requests:
                    replies.append(r)
            answers = list(p["request"].get("answers", []))
            q = asked or {"question": ADDED}
            if replies:
                first = replies if q["question"] == ADDED else replies[:1]
                answers += [{"question": q["question"], "answer": r, **({"about": q["about"]} if q.get("about") else {})}
                            for r in first]
                replies = replies[len(first):]
            return p["request"]["text"], answers, {"replies": replies, "known": known}
        return text, [], {"known": known}
    seen: Dict[str, Any] = {}
    was = (p or {}).get("result", {}).get("interpret") or {}
    kind = was.get("request", {}).get("kind") if was.get("status") == "needs_answers" else None  # answers keep it
    if force and p is not None:                 # an option picked: it answers the open request, read as a whole
        t, a, _ = then({})
        tries = [(t, a, None)]
    else:                                       # one bad message never kills the thread: on a model error it is
        tries = [(text, [], h) for h in ([history, []] if history else [history])]   # read again without the
    got = None                                  # conversation (what the model rejected may be in it), then sorry
    for i, (t, a, h) in enumerate(tries):
        state["continues"] = False
        seen.clear()
        try:
            got = CA._run(bid, t, a, ctx, history=h, then=then, seen=seen, count=i == 0, kind=kind)
            break
        except AppError as exc:
            if exc.code != "translator_unavailable":
                raise
            log.warning("thread: the model couldn't read a message (%s)%s", exc.message,
                        "; read again without the conversation" if h else "")
        except Exception:
            log.exception("thread: reading a message failed" + ("; read again without the conversation" if h else ""))
    if got is None:                       # what was said is kept: the next message resumes the request with it
        return _say(bid, SORRY, data={"failed": text, **({"open": str(open_["id"])} if open_ else {}),
                                      **({"question": asked["question"]} if asked else {})}), None
    _, interp, prop = got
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


def _question(p) -> Optional[Dict[str, Any]]:
    """The question the open request asks now (None when it asks nothing)."""
    if p is None:
        return None
    interp = p["result"]["interpret"]
    qs = interp.get("questions") or [] if interp["status"] == "needs_answers" else []
    return qs[0] if qs else None


def _earlier(bid: uuid.UUID, msgs: List[Dict[str, Any]], open_) -> Tuple[List[Dict[str, str]], set, List[str]]:
    """What the conversation so far already said, oldest first: (the answers to Cognex's questions, the requests'
    own words (normalized), the owner's replies to the open message that a model error left unread)."""
    known: List[Dict[str, str]] = []
    requests: set = set()
    unread: List[str] = []
    seen: set = set()
    for m in msgs:
        d = m.get("data") or {}
        if "failed" in d:
            if d.get("question"):
                known.append({"question": d["question"], "answer": d["failed"]})
            if open_ is not None and d.get("open") == str(open_["id"]):
                unread.append(d["failed"])
            continue
        pid = m.get("proposal_id")
        if m["role"] != "cognex" or pid is None or pid in seen:
            continue
        seen.add(pid)
        q = _db(store.proposal, bid, pid, "chat")
        if q is None:
            continue
        requests.add(_norm(q["request"].get("text", "")))
        known += [a for a in q["request"].get("answers", []) if a.get("question") != ADDED]
    known = [a for a in known if _norm(a["answer"]) not in requests]   # the request said again is no answer
    return known, requests, unread


def _confirm(bid: uuid.UUID, open_, p, option: int, choices: Optional[Dict[str, Any]] = None):
    """YES (or a number): what the open message proposes is done, through chat_api.confirm_proposal: exactly what
    it said, an appointment nobody can cover at its new time shown there (the first one), or cancelled when no time
    fits (the proposal says so); nothing is asked again."""
    prop = p["result"]["proposal"]
    items = [it for it in prop.get("uncovered") or [] if not it.get("shift")]
    if choices is None and items:
        choices = {it["ref"]: 0 if it.get("options") else "cancel" for it in items}
    choices = {**{it["ref"]: "leave_open" for it in prop.get("uncovered") or [] if it.get("shift")},
               **(choices or {})}
    aid = (open_.get("data") or {}).get("action_id")
    try:
        if aid:                                     # a staff rework (needs-you): through the action's own confirm
            out = AU.confirm(bid, uuid.UUID(aid), choices={k: v for k, v in choices.items() if v != "leave_open"})
            _close(bid, open_)
            return _say(bid, _did(out), about=open_.get("about")), None
        out = CA.confirm_proposal(bid, p["id"], option, choices)
    except AppError as exc:
        if exc.status in (400, 404, 409):
            _db(store.update_message, bid, open_["id"], state="done")
            return _say(bid, f"Nothing was done: {exc.message}."), None
        raise
    _db(store.update_message, bid, open_["id"], state="done")
    ref = [(out.get("appointment") or {}).get("id")] if (out.get("appointment") or {}).get("id") else []
    view = CA._view(p["id"], p["result"]["interpret"], prop)
    if view.get("summary"):                         # what was done, as short as it was proposed
        text = "Done. " + view["summary"]
    else:
        done = out.get("words") or prop.get("words") or ""
        tell = out.get("emails_words") or ""
        text = "Done. " + done + ("" if not tell or tell in done else " " + tell)
    if p["request"].get("source") == "week_fix":
        text += " The weeks still missing are scheduled now."
        _schedule_weeks_now(bid)
    about = dict(open_.get("about") or {})
    if ref:
        about["appointments"] = list(dict.fromkeys(ref + about.get("appointments", [])))
    return _say(bid, text, proposal_id=p["id"], about=about), CA._public(out)


def _ask_choice(bid: uuid.UUID, open_, p, choices: Dict[str, Any], it: Dict[str, Any], extra=None):
    opts = [o["words"] for o in it.get("options") or []]
    text = f"{it['words']} can't stay as it is" + (f" ({it['why']})" if it.get("why") else "") + ". Choose:" + \
        "".join(f"\n{i + 1}) {o}" for i, o in enumerate(opts)) + f"\n{len(opts) + 1}) Cancel it"
    buttons = [{"label": o, "reply": str(i + 1)} for i, o in enumerate(opts)] + \
        [{"label": "Cancel it", "reply": str(len(opts) + 1)}]
    extra = extra if extra is not None else {k: v for k, v in (open_.get("data") or {}).items() if k == "action_id"}
    _close(bid, open_)
    return _say(bid, text, buttons=buttons, proposal_id=p["id"], about=open_.get("about"), state="open",
                data={"choosing": it["ref"], "choices": choices, **extra})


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


# -- needs-you items, posted into the thread (Cognex writes first) ----------------------------------------------
SYNC_SECONDS = 30
_synced: Dict[uuid.UUID, float] = {}


def _h(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _key(it: Dict[str, Any]) -> str:
    """One stable key per needs-you item: posted once while it lasts, again only if it comes back after it ended."""
    k = it["kind"]
    if k == "publish_failed":
        return f"publish_failed:{it['job_id']}"
    if k == "week_not_scheduled":
        return f"week:{it['from']}:{_h(it['words'], it.get('fixes'))}"
    if k == "future_weeks_outdated":
        return f"outdated:{_h(it['words'], it['weeks'])}"
    if k == "automation_proposed":
        return f"action:{it['action_id']}"
    if k == "kept_unstaffed":
        return f"unstaffed:{it['appointment_id']}"
    if k == "left_open":
        return f"left_open:{it['absence_id']}:{_h(it['words'])}"
    return f"{k}:{_h(it['words'])}"                 # reconnect_google, ai_limit


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


YES_NO = [{"label": "Yes", "reply": "YES"}, {"label": "No", "reply": "NO"}]


def _item_message(bid: uuid.UUID, it: Dict[str, Any]):
    """(text, buttons, state, data, about) for a needs-you item; the buttons are replies, read like typed ones."""
    k, words = it["kind"], it["words"]
    data: Dict[str, Any] = {"item": k}
    about: Dict[str, Any] = {}
    if k == "reconnect_google":
        return words, [{"label": "Reconnect Google", "link": it["action"]["path"]}], "done", data, about
    if k == "week_not_scheduled":
        fixes = it.get("fixes") or []
        if not fixes:
            return (words.rstrip(".") + ". Tell me what to change (a rule, your hours or your staff); the week is "
                    "tried again every hour.", [], "done", data, about)
        text = words.rstrip(".") + f". {_cap(fixes[0]['words'])}?" + (    # one question: the first tested fix
            " (Or: " + "; ".join(f["words"] for f in fixes[1:]) + ".)" if len(fixes) > 1 else "")
        buttons = YES_NO
        return text, buttons, "open", {**data, "item": "week", "from": it["from"], "fixes": fixes}, about
    if k == "future_weeks_outdated":
        one = len(it.get("weeks") or []) == 1
        return (words + (" Bring it up to date? (If it has bookings it is repaired, and the staff whose shifts change "
                         "are told; otherwise it is rebuilt quietly.)" if one else
                         " Bring them up to date? (Weeks with bookings are repaired, and the staff whose shifts "
                         "change are told; the others are rebuilt quietly.)"), YES_NO, "open",
                {**data, "item": "outdated"}, about)
    if k == "automation_proposed":
        a = AU.action(bid, uuid.UUID(it["action_id"])) or {}
        d = a.get("data") or {}
        data = {"item": "action", "action_id": it["action_id"], "kind": a.get("kind")}
        if d.get("appointment_id"):
            appt = _db(store.appointment, bid, uuid.UUID(d["appointment_id"]))
            if appt:
                about = {"appointments": [str(appt["id"])],
                         "customers": [c["email"].lower() for c in appt.get("customers") or []]}
        if it.get("choices"):                       # an edit in Google Calendar that breaks a rule
            return (words + " Keep it there? (No puts it back.)", YES_NO, "open",
                    {**data, "choices": {"1": "keep", "2": "put_back", "YES": "keep", "NO": "put_back"}}, about)
        if a.get("kind") == "tell":
            return words, [{"label": "Send", "reply": "YES"}, {"label": "They know", "reply": "NO"}], "open", data, about
        if a.get("kind") == "hand_shift":
            return words, [{"label": "Put it back", "reply": "YES"}, {"label": "No", "reply": "NO"}], "open", data, about
        if d.get("proposal_id"):
            data["proposal_id"] = d["proposal_id"]
        return words, YES_NO, "open", data, about
    if k == "kept_unstaffed":
        appt = _db(store.appointment, bid, uuid.UUID(it["appointment_id"]))
        if appt:
            about = {"appointments": [str(appt["id"])],
                     "customers": [c["email"].lower() for c in appt.get("customers") or []]}
        return (words + " Try to staff it now?", YES_NO, "open",
                {"item": "unstaffed", "appointment_id": it["appointment_id"]}, about)
    return words, [], "done", data, about           # publish_failed, ai_limit, left_open: for the owner to know


def sync(bid: uuid.UUID, force: bool = False) -> int:
    """Posts every needs-you item not posted yet (once; `item_key`), and closes the posted ones that ended
    (handled elsewhere, or no longer true), so an item that comes back later is posted again. Returns how many
    were posted."""
    from app.enduser import horizon as H
    now = time.monotonic()
    if not force and now - _synced.get(bid, -1e9) < SYNC_SECONDS:
        return 0
    _synced[bid] = now
    items = H.needs_you(bid)
    waiting = any(m["state"] == "open" for m in store.thread(bid, 20) if m["role"] == "cognex")   # one thing at a
    asked = [i for i in items if i["kind"] == "automation_proposed"]                    # time: none while open          # listed newest first: posted oldest
    items = [i for i in items if i["kind"] != "automation_proposed"] + asked[::-1]   # first, so the newest is last
    posted = store.item_messages(bid)
    have = {m["item_key"] for m in posted if m.get("item_key")}
    keys, n = set(), 0
    for it in items:
        k = _key(it)
        keys.add(k)
        if k in have or waiting:
            continue
        text, buttons, state, data, about = _item_message(bid, it)
        if store.add_message(bid, "cognex", text, buttons=buttons, state=state, item_key=k, about=about,
                             data={**data, "key": k}):
            n += 1
            waiting = state == "open"           # the next one after this is answered
    for m in posted:
        k = m.get("item_key") or (m["data"] or {}).get("key")
        if k in keys:
            continue
        store.update_message(bid, m["id"], state="done", **({"item_key": None} if m.get("item_key") else {}))
    return n


def sync_quietly(bid: uuid.UUID, force: bool = False) -> None:
    try:
        sync(bid, force)
    except Exception:  # noqa: BLE001 - the thread still answers; the next tick posts what is missing
        log.exception("posting needs-you items failed for %s", bid)


def _again(bid: uuid.UUID, m: Dict[str, Any], text: str):
    """The same waiting item asked again in other words ("Reply 1 or 2")."""
    _close(bid, m)
    return _say(bid, text, buttons=m["buttons"], proposal_id=m.get("proposal_id"), about=m.get("about"),
                state="open", data=m["data"]), None


def _did(out: Dict[str, Any]) -> str:
    then = [c["words"] for c in out.get("followed_by") or [] if c.get("words")]
    return "Done." + ("" if not then else " " + " ".join(then))


def _item_reply(bid: uuid.UUID, m: Dict[str, Any], t: str):
    """A reply to a needs-you item, through the very action its screen uses."""
    d = m["data"]
    kind, yes, no = d["item"], t in YES, t in NO
    n = int(t) if t.isdigit() else None

    def done(text: str, view=None, **kw):
        _close(bid, m)
        return _say(bid, text, about=m.get("about"), **kw), view
    try:
        if kind == "week":
            fx = d["fixes"]
            if no:
                return done("OK, nothing changed; the week is tried again every hour.")
            said = " ".join(t.lower().split())
            if yes:
                n = 1
            elif n is None:                           # the other fix, said in words
                n = next((i + 1 for i, f in enumerate(fx) if f["words"].lower() in said or said in f["words"].lower()),
                         None)
            if n is None or not 1 <= n <= len(fx):
                return _again(bid, m, f"{_cap(fx[0]['words'])}? YES or NO.")
            f = fx[n - 1]
            if f.get("add"):
                return done(f"Who? Tell me their name and email, e.g. \"add Jo as a {f['add']['skill']}\"; the week "
                            "is scheduled again once they are on your staff.")
            return _week_fix(bid, m, f)
        if kind == "outdated":
            if no:
                return done("OK, they stay as they are for now.")
            if yes:
                HA.start_apply(bid)
                return done("Started: weeks with bookings are repaired (the staff whose shifts change are told); the "
                            "others are rebuilt quietly.")
            return _again(bid, m, "Reply YES to bring them up to date, or NO.")
        if kind == "action":
            aid = uuid.UUID(d["action_id"])
            if d.get("choices"):                       # an edit that breaks a rule: YES keeps it, NO puts it back
                c = d["choices"].get("YES" if yes else "NO" if no else t)
                if c is None:
                    return _again(bid, m, "Keep it where you put it? YES, or NO to put it back.")
                return done(_did(AU.confirm(bid, aid, choice=c)))
            if no:
                AU.dismiss(bid, aid)
                return done("OK, nothing was sent." if d.get("kind") == "tell" else "OK, nothing changed.")
            if not yes:
                return _again(bid, m, "Reply YES or NO.")
            if d.get("proposal_id"):                  # a staff rework: each appointment needing a new time first
                p = _db(store.proposal, bid, uuid.UUID(d["proposal_id"]), "chat")
                items = [x for x in ((p or {}).get("result", {}).get("proposal") or {}).get("uncovered") or []
                         if not x.get("shift")]
                if p is not None and items:          # each at the new time its proposal said (or cancelled)
                    return _confirm(bid, m, p, 0)
            return done(_did(AU.confirm(bid, aid)))
        if kind == "unstaffed":
            if no:
                return done("OK, it stays where it is, unstaffed for now.")
            if not yes:
                return _again(bid, m, "Reply YES to staff it now, or NO.")
            out = A.move_internal(bid, uuid.UUID(d["appointment_id"]), {"optional": False})
            return done("Done: it is staffed now (the staff whose shifts change are told).", _moved(out))
    except AppError as exc:
        if exc.code == "busy":                       # for a moment only: the item keeps waiting
            return _again(bid, m, "The calendars are being updated right now; nothing was done. Reply " +
                          (t.upper() if not t.isdigit() else t) + " again in a moment.")
        if exc.status in (400, 404, 409):
            return done(f"Nothing was done: {exc.message}.")
        raise
    return None


def _moved(out: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in out.items() if k in ("scheduled", "job_id")}


def _week_fix(bid: uuid.UUID, m: Dict[str, Any], f: Dict[str, Any]):
    """A tested rule fix for a week that couldn't be scheduled -> the same preview as asking for it in chat (the
    rules added and removed, what it does to the published weeks), YES to confirm; the week is then scheduled."""
    setup = A._setup_all(bid)
    ctx = CA.context(bid, setup)
    have = CA._rules_now(bid)
    ch = f["change"]
    if "remove_rule" in ch:
        new = [r for r in have if r.get("id") != ch["remove_rule"]]
    else:
        new = [ch["replace_rule"] if r.get("id") == ch["replace_rule"]["id"] else r for r in have]
    _close(bid, m)
    if new == have:
        return _say(bid, "Nothing to change: your rules changed since; the week is tried again every hour."), None
    day = date.fromisoformat(m["data"]["from"])
    text = f"Fix for the week of {day:%a} {day.day} {day:%b}: {f['words']}"
    interp = {"status": "ready", "questions": [], "request": {"kind": "setup", "setup": [
        {"op": "rules", "rules_was": have, "rules": new, "words": [], "text": f["words"]}]}}
    interp, prop = CA._propose(bid, setup, ctx, interp, text, [])
    pid = _db(store.new_proposal, bid, "chat", {"text": text, "context": ctx, "answers": [], "source": "week_fix",
                                                "week": m["data"]["from"]}, {"interpret": interp, "proposal": prop})
    view = CA._view(pid, interp, prop)
    words, buttons, st = _reply(view)
    return _say(bid, words, buttons=buttons, proposal_id=pid, state=st), view


def _schedule_weeks_now(bid: uuid.UUID) -> None:
    """After a week's fix is confirmed: the horizon tries the missing weeks again at once (in the background)."""
    from app.enduser import horizon as H

    def go() -> None:
        try:
            CA._wait_free(bid)
            H.extend(bid)
            sync_quietly(bid, True)
        except Exception:  # noqa: BLE001 - the hourly job tries again
            log.exception("scheduling the fixed week failed")
    threading.Thread(target=go, daemon=True, name=f"week-fix-{bid}").start()


@router.get("/thread")
def get_thread(limit: int = Query(50, ge=1, le=200), before: Optional[int] = None,
               who: Dict[str, Any] = Depends(signed_in)):
    """The messages, newest last; what needs the owner is posted first (at most every SYNC_SECONDS)."""
    if before is None:
        _db(sync_quietly, who["business_id"])
    msgs = _db(store.thread, who["business_id"], limit, before)
    return {"messages": [_public(m) for m in reversed(msgs)],
            "next_before": msgs[-1]["seq"] if len(msgs) == limit else None}


@router.delete("/thread")
def delete_thread(who: Dict[str, Any] = Depends(signed_in)):
    """Deletes the whole conversation: its messages and the requests behind them (none can be confirmed any more).
    Nothing else is kept of what the owner wrote."""
    bid = who["business_id"]
    return {"deleted": _db(store.delete_thread, bid), "requests": _db(store.delete_proposals, bid, "chat")}
