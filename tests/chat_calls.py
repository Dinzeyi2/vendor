"""The chat's request steps called directly, for the tests that check what a request proposes and what its confirm
saves. The only chat endpoint is the thread (POST /app/v1/thread, tests/test_enduser_thread*.py), which runs these
very steps: `chat_api._run` (the text, with the answers so far), the proposal stored, `chat_api._view`, and
`chat_api.confirm_proposal`. A result reads like an HTTP response (status_code, json(), text) so the tests stay as
they were."""
import json
from typing import Any, Dict, List

from app.enduser import chat_api as CA, store
from app.enduser.api import AppError, _db, _id, signed_in


class Result:
    def __init__(self, status: int, body: Dict[str, Any]):
        self.status_code, self._body = status, body

    def json(self) -> Dict[str, Any]:
        return self._body

    @property
    def text(self) -> str:
        return json.dumps(self._body, default=str)


def _bid(h: Dict[str, str]):
    return signed_in(h["Authorization"])["business_id"]


def _call(fn, ok: int = 200) -> Result:
    try:
        return Result(ok, json.loads(json.dumps(fn(), default=str)))
    except AppError as exc:
        return Result(exc.status, {"error": exc.code, "message": exc.message})


def ask(h: Dict[str, str], text: str) -> Result:
    """A new request: what would change, in words, or questions, or why nothing fits."""
    def run():
        bid = _bid(h)
        conversation = [f"Owner: {text}"]
        interp, prop = CA.run_plan(bid, conversation)
        pid = _db(store.new_proposal, bid, "chat", {"text": text, "conversation": conversation, "answers": []},
                  {"interpret": interp, "proposal": prop, "plan": interp.get("plan")})
        return CA._view(pid, interp, prop)
    return _call(run)


def answer(h: Dict[str, str], proposal_id: str, answers: List[Dict[str, str]]) -> Result:
    """Answers to a request's questions ([{question_id, answer}]): the request read again with them (same id)."""
    def run():
        bid = _bid(h)
        p = _db(store.proposal, bid, _id(proposal_id), "chat")
        if p is None:
            raise AppError(404, "not_found", "this request has expired; ask again")
        asked = {q["id"]: q for q in p["result"]["interpret"].get("questions", [])}
        unknown = [a["question_id"] for a in answers if a["question_id"] not in asked]
        if unknown:
            raise AppError(400, "invalid_input", f"no question {unknown[0]} in this request")
        req = dict(p["request"])
        req["answers"] = req.get("answers", []) + [
            {"question": asked[a["question_id"]]["question"], "answer": a["answer"],
             **({"about": asked[a["question_id"]]["about"]} if asked[a["question_id"]].get("about") else {})}
            for a in answers]
        conversation = list(req.get("conversation") or [f"Owner: {req['text']}"])
        for a in answers:
            conversation += [f"Breachs: {asked[a['question_id']]['question']}", f"Owner: {a['answer']}"]
        req["conversation"] = conversation
        interp, prop = CA.run_plan(bid, conversation, p["result"].get("plan"))
        _db(store.update_proposal, p["id"], req, {"interpret": interp, "proposal": prop, "plan": interp.get("plan")})
        return CA._view(p["id"], interp, prop)
    return _call(run)


def confirm(h: Dict[str, str], proposal_id: str, option: int = 0, choices: Dict[str, Any] = None) -> Result:
    """Does what the request proposes (a YES in the thread)."""
    return _call(lambda: CA.confirm_proposal(_bid(h), _id(proposal_id), option, choices or {}), 201)
