"""The plain-English translator (app/scheduling/translate.py) with a fake model: no network, no key."""
from __future__ import annotations

import json

import pytest

from app.errors import OperationError
from app.scheduling import problem as P
from app.scheduling import samples
from app.scheduling import translate as T

DENTAL_TEXT = ("Dr. Lee only works Monday to Thursday. The trainee always works with Dr. Patel or Dr. Kim. "
               "Nobody works more than 2 Saturdays a month. Keep 15 minutes free after every appointment. "
               "Patients should keep the same hygienist.")


def dental_context():
    d = samples.dental_group()
    return {k: d[k] for k in ("people", "resources", "slots")}


def small_context(**extra):
    ctx = {"people": [{"id": "lee", "name": "Dr. Lee", "skills": ["dentist"]},
                      {"id": "joon-kim", "name": "Dr. Joon Kim", "skills": ["dentist"]},
                      {"id": "sara-kim", "name": "Dr. Sara Kim", "skills": ["dentist"]},
                      {"id": "hana", "name": "Hana", "skills": ["hygienist"]}],
           "resources": [{"id": "dt-1", "type": "chair", "location": "downtown"}],
           "slot_types": ["exam", "cleaning"]}
    ctx.update(extra)
    return ctx


class Fake:
    """Answers in order; records each call."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, system, messages, schema, timeout):
        self.calls.append({"system": system, "messages": messages, "schema": schema, "timeout": timeout})
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


def answer(add=(), questions=(), not_rules=(), remove=(), unsupported=()):
    out = {"add": list(add), "questions": list(questions), "not_rules": list(not_rules),
           "unsupported": list(unsupported)}
    if remove:
        out["remove"] = list(remove)
    return out


def walk(s):
    yield s
    if isinstance(s, dict):
        for v in s.values():
            yield from walk(v)
    elif isinstance(s, list):
        for v in s:
            yield from walk(v)


# -- schema and prompt ----------------------------------------------------------------------------------
def test_the_output_schema_names_only_this_requests_ids():
    n = T.vocabulary(small_context())
    schema = T.output_schema(n, [])
    blocks = {b["properties"]["rule"]["const"]: b for b in schema["properties"]["add"]["items"]["anyOf"]}
    assert set(blocks) == {"available", "requires", "max_per_period", "buffer_after", "always_with",
                           "never_together", "min_rest", "prefer"}
    assert blocks["available"]["properties"]["person"]["enum"] == ["hana", "joon-kim", "lee", "sara-kim"]
    assert blocks["always_with"]["properties"]["with"]["items"]["enum"] == ["hana", "joon-kim", "lee", "sara-kim"]
    assert blocks["requires"]["properties"]["skill"]["enum"] == ["dentist", "hygienist"]
    assert blocks["requires"]["properties"]["slot_type"]["enum"] == ["cleaning", "exam"]
    assert blocks["buffer_after"]["properties"]["resource_type"]["enum"] == ["chair"]
    assert blocks["available"]["properties"]["locations"]["items"]["enum"] == ["downtown"]
    assert "group" not in blocks["prefer"]["properties"]           # no groups in this request
    assert "slot" not in blocks["requires"]["properties"]          # no slots either
    assert "remove" not in schema["properties"]                    # nothing to remove
    for node in walk(schema):                                      # only what structured outputs supports
        if isinstance(node, dict):
            assert not set(node) & T.DROP, node
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
    for b in blocks.values():
        assert "quote" in b["required"] and "id" not in b["properties"]


def test_existing_rules_can_be_removed_by_id_only():
    n = T.vocabulary(small_context())
    schema = T.output_schema(n, ["r1", "r2"])
    assert schema["properties"]["remove"]["items"]["properties"]["id"]["enum"] == ["r1", "r2"]


def test_the_vocabulary_reads_slots_and_templates():
    ctx = small_context(slot_types=None, slots=[{"id": "s1", "start": "2026-03-02T09:00", "end": "2026-03-02T10:00",
                                                 "resource": "dt-1", "type": "exam", "group": "p1"}],
                        slot_templates=[{"id": "t", "repeat": "FREQ=WEEKLY", "from": "2026-03-02", "start": "09:00",
                                         "end": "10:00", "location": "northside", "type": "cleaning"}])
    del ctx["slot_types"]
    n = T.vocabulary(ctx)
    assert n.slots == {"s1"} and n.slot_types == {"exam", "cleaning"} and n.groups == {"p1"}
    assert n.locations == {"downtown", "northside"}


def test_the_prompt_lists_the_blocks_and_the_names():
    system = T.system_prompt()
    for name in ("available", "requires", "max_per_period", "buffer_after", "always_with", "never_together",
                 "min_rest", "prefer"):
        assert f"### {name}" in system
    msg = T.user_message("Hana works Mondays.", T.vocabulary(small_context()), [], [])
    assert "- joon-kim: Dr. Joon Kim (skills: dentist)" in msg and msg.endswith("<text>\nHana works Mondays.\n</text>")


# -- translating ----------------------------------------------------------------------------------------
def test_the_dental_rules_come_back_in_cognexs_own_words():
    ctx = dental_context()
    fake = Fake(answer(add=[
        {"rule": "available", "person": "lee", "days": ["MO", "TU", "WE", "TH"],
         "quote": "Dr. Lee only works Monday to Thursday"},
        {"rule": "always_with", "person": "tia", "with": ["patel", "kim"],
         "quote": "The trainee always works with Dr. Patel or Dr. Kim"},
        {"rule": "max_per_period", "count": 2, "period": "month", "unit": "days", "days": ["SA"],
         "quote": "Nobody works more than 2 Saturdays a month"},
        {"rule": "buffer_after", "minutes": 15, "quote": "Keep 15 minutes free after every appointment"},
        {"rule": "prefer", "all_groups": True, "same_person": True, "skill": "hygienist",
         "quote": "Patients should keep the same hygienist"}]))
    out = T.translate({"text": DENTAL_TEXT, "context": ctx}, ask=fake)
    assert out["status"] == "ready", out
    assert out["added"] == ["r1", "r2", "r3", "r4", "r5"] and out["questions"] == []
    words = [w["words"] for w in out["words"]]
    assert words[0] == "Dr. Lee works only Mon-Thu"
    assert words[1].startswith("Tia (trainee) always works with Dr. Patel or Dr. Kim")
    assert words[2] == "At most 2 Sats per month for each person"
    assert out["confirm"].startswith("Is this right?\nAdd:\n1. Dr. Lee works only Mon-Thu")
    assert all("quote" not in r for r in out["rules"])
    P.parse({**ctx, "rules": out["rules"]})                        # the blocks build as they are
    assert len(fake.calls) == 1


def test_an_invalid_block_goes_back_once_with_the_exact_error():
    fake = Fake(answer(add=[{"rule": "available", "person": "hana", "from": "17:00", "to": "09:00",
                             "quote": "Hana works 9 to 5"}]),
                answer(add=[{"rule": "available", "person": "hana", "from": "09:00", "to": "17:00",
                             "quote": "Hana works 9 to 5"}]))
    out = T.translate({"text": "Hana works 9 to 5.", "context": small_context()}, ask=fake)
    assert out["status"] == "ready" and out["words"][0]["words"] == "Hana works only 09:00-17:00"
    retry = fake.calls[1]["messages"]
    assert retry[1]["role"] == "assistant" and "'from' must be before 'to'" in retry[2]["content"]


def test_a_block_still_invalid_after_the_retry_becomes_a_question():
    bad = answer(add=[{"rule": "available", "person": "hana", "from": "25:00", "quote": "Hana starts late"}])
    out = T.translate({"text": "Hana starts late.", "context": small_context()}, ask=Fake(bad, bad))
    assert out["status"] == "needs_answers" and out["rules"] == [] and out["added"] == []
    assert out["questions"][0]["id"] == "q1" and "Hana starts late" in out["questions"][0]["question"]


def test_a_block_whose_quote_is_not_in_the_text_is_not_trusted():
    made_up = answer(add=[{"rule": "min_rest", "hours": 11, "quote": "eleven hours of rest"}])
    out = T.translate({"text": "Hana works Mondays.", "context": small_context()}, ask=Fake(made_up, made_up))
    assert out["status"] == "needs_answers" and out["rules"] == []


def test_an_ambiguous_name_is_asked_even_if_the_model_guessed():
    guess = answer(add=[{"rule": "available", "person": "joon-kim", "days": ["MO", "TU", "WE", "TH"],
                         "quote": "Dr. Kim only works Monday to Thursday"}])
    text = "Dr. Kim only works Monday to Thursday."
    out = T.translate({"text": text, "context": small_context()}, ask=Fake(guess))
    assert out["status"] == "needs_answers" and out["rules"] == []
    q = out["questions"][0]
    assert q["about"] == "Dr. Kim" and q["options"] == ["joon-kim", "sara-kim"]
    assert "Dr. Joon Kim (joon-kim)" in q["question"]
    # the next round, with the answer: the block is kept
    out = T.translate({"text": text, "context": small_context(),
                       "answers": [{"question": q["question"], "about": q["about"], "answer": "joon-kim"}]},
                      ask=Fake(guess))
    assert out["status"] == "ready" and out["rules"][0]["person"] == "joon-kim"


def test_a_full_name_is_not_ambiguous():
    ok = answer(add=[{"rule": "available", "person": "sara-kim", "days": ["FR"],
                      "quote": "Dr. Sara Kim only works Fridays"}])
    out = T.translate({"text": "Dr. Sara Kim only works Fridays.", "context": small_context()}, ask=Fake(ok))
    assert out["status"] == "ready"


def test_an_unknown_titled_name_is_asked():
    out = T.translate({"text": "Dr. Smith only works Mondays.", "context": small_context()}, ask=Fake(answer()))
    assert out["status"] == "needs_answers"
    assert out["questions"][0]["question"] == "Who is Dr. Smith? Nobody of that name is in the people list."


def test_names_in_sentences_that_are_not_rules_are_left_alone():
    text = "Our clinic was opened by Dr. Smith in 2019."
    out = T.translate({"text": text, "context": small_context()}, ask=Fake(answer(not_rules=[text])))
    assert out["status"] == "nothing_to_add" and out["not_rules"] == [text] and out["confirm"] == ""


def test_the_models_own_questions_are_passed_on_once():
    q = {"about": "not too many Saturdays", "question": "At most how many Saturdays a month?", "options": ["1", "2"]}
    out = T.translate({"text": "Not too many Saturdays for anyone.", "context": small_context()},
                      ask=Fake(answer(questions=[q, dict(q)])))
    assert out["status"] == "needs_answers" and len(out["questions"]) == 1
    assert out["questions"][0] == {**q, "id": "q1"}


def test_a_change_removes_the_old_rule_and_adds_the_new_one():
    existing = [{"id": "r1", "rule": "available", "person": "lee", "days": ["MO", "TU", "WE", "TH"]},
                {"id": "r2", "rule": "buffer_after", "minutes": 15}]
    fake = Fake(answer(add=[{"rule": "available", "person": "lee", "days": ["MO", "TU", "WE", "TH", "FR"],
                             "quote": "Dr. Lee now also works Fridays"}],
                       remove=[{"id": "r1", "quote": "Dr. Lee now also works Fridays"}]))
    out = T.translate({"text": "Dr. Lee now also works Fridays.", "context": small_context(), "rules": existing},
                      ask=fake)
    assert out["status"] == "ready" and out["removed"] == ["r1"] and out["added"] == ["r3"]
    assert [r["id"] for r in out["rules"]] == ["r2", "r3"]
    assert "Remove:\n1. Dr. Lee works only Mon-Thu" in out["confirm"]
    assert "r1: Dr. Lee works only Mon-Thu" in fake.calls[0]["messages"][0]["content"]


def test_a_block_an_existing_rule_already_says_is_not_added_twice():
    existing = [{"id": "r1", "rule": "buffer_after", "minutes": 15}]
    dup = {"rule": "buffer_after", "minutes": 15, "quote": "15 minutes free after every booking"}
    out = T.translate({"text": "Keep 15 minutes free after every booking.", "context": small_context(),
                       "rules": existing}, ask=Fake(answer(add=[dup, dict(dup)])))
    assert out["status"] == "nothing_to_add" and out["rules"] == existing


def test_two_availability_rules_for_one_person_are_flagged():
    existing = [{"id": "r1", "rule": "available", "person": "hana", "days": ["MO"]}]
    out = T.translate({"text": "Hana works Fridays.", "context": small_context(), "rules": existing},
                      ask=Fake(answer(add=[{"rule": "available", "person": "hana", "days": ["FR"],
                                            "quote": "Hana works Fridays"}])))
    assert out["status"] == "ready" and "Hana has 2 availability rules (r1, r2)" in out["warnings"][0]


def test_unsupported_rules_are_reported():
    u = {"quote": "Hana prefers mornings", "why": "prefer has no time-of-day field"}
    out = T.translate({"text": "Hana prefers mornings.", "context": small_context()},
                      ask=Fake(answer(unsupported=[u])))
    assert out["status"] == "nothing_to_add" and out["unsupported"] == [u]


def test_a_refused_schema_falls_back_to_the_loose_one():
    loose = answer(add=[{"rule": "requires", "quote": "Every cleaning needs a hygienist",
                         "fields_json": json.dumps({"slot_type": "cleaning", "count": 1, "skill": "hygienist"})}])
    fake = Fake(T.SchemaRejected("too complex"), loose)
    out = T.translate({"text": "Every cleaning needs a hygienist.", "context": small_context()}, ask=fake)
    assert out["status"] == "ready" and out["words"][0]["words"] == "Every cleaning needs 1 hygienist"
    assert "fields_json" in json.dumps(fake.calls[1]["schema"])


def test_no_answer_from_the_model_is_an_error_not_a_guess():
    with pytest.raises(T.TranslatorUnavailable):
        T.translate({"text": "Hana works Mondays.", "context": small_context()}, ask=Fake(None))


@pytest.mark.parametrize("inputs, message", [
    ({"context": small_context()}, "input 'text'"),
    ({"text": "x" * 4001, "context": small_context()}, "the limit is 4000"),
    ({"text": "Hana works Mondays.", "context": {**small_context(), "chairs": []}}, "unknown field(s) ['chairs']"),
    ({"text": "Hana works Mondays."}, "input 'context' must be an object"),
    ({"text": "Hana works Mondays.", "context": small_context(),
      "rules": [{"rule": "available", "person": "who"}]}, "unknown person 'who'"),
    ({"text": "Hana works Mondays.", "context": small_context(), "answers": [{"answer": "x"}]}, "answers[0]"),
    ({"text": "Hana works Mondays.", "context": small_context(), "mode": "x"}, "unknown input(s) ['mode']"),
])
def test_bad_requests_are_refused_before_any_call(inputs, message):
    with pytest.raises(OperationError, match=None) as exc:
        T.precheck(inputs)
    assert message in str(exc.value)


def test_build_now_checks_the_locations_of_an_availability_rule():
    ctx = dental_context()
    with pytest.raises(OperationError, match="unknown location 'uptown'"):
        P.parse({**ctx, "rules": [{"rule": "available", "person": "lee", "locations": ["uptown"]}]})


def test_the_same_choice_is_asked_once():
    guess = answer(add=[{"rule": "always_with", "person": "hana", "with": ["joon-kim"],
                         "quote": "Hana always works with Dr. Kim"}],
                   questions=[{"about": "Dr. Kim never works Fridays", "question": "Which Dr. Kim never works Fridays?",
                               "options": ["sara-kim", "joon-kim"]}])
    out = T.translate({"text": "Hana always works with Dr. Kim. Dr. Kim never works Fridays.",
                       "context": small_context()}, ask=Fake(guess))
    assert out["status"] == "needs_answers" and len(out["questions"]) == 1
    assert out["questions"][0]["about"] == "Dr. Kim"


def test_buffer_words_name_the_slot_type():
    from app.scheduling import rules as R
    assert R.words({"rule": "buffer_after", "minutes": 10, "slot_type": "cleaning"}) == \
        "10 minutes free after every cleaning"
    assert R.words({"rule": "buffer_after", "minutes": 15, "resource_type": "chair"}) == \
        "15 minutes free after every booking on every chair"



def test_a_group_label_and_day_parts_reach_the_prompt_and_the_words():
    ctx = small_context(groups=["p1", "p2"], group_label="patient",
                        day_parts={"morning": {"from": "07:00", "to": "12:00"}})
    fake = Fake(answer(add=[{"rule": "prefer", "all_groups": True, "same_person": True, "skill": "hygienist",
                             "quote": "Patients keep the same hygienist"},
                            {"rule": "prefer", "person": "hana", "from": "07:00", "to": "12:00", "mode": "only",
                             "quote": "Hana would like mornings only"}]))
    out = T.translate({"text": "Patients keep the same hygienist. Hana would like mornings only.", "context": ctx},
                      ask=fake)
    msg = fake.calls[0]["messages"][0]["content"]
    assert "(each group is a patient)" in msg and "Day parts: morning = 07:00-12:00" in msg
    assert [w["words"] for w in out["words"]] == [
        "Prefer that each patient keeps the same hygienist (weight 10)",
        "Prefer that Hana works only slots 07:00-12:00 (weight 10)"]


def test_bad_day_parts_are_refused():
    with pytest.raises(OperationError, match="day_parts.morning"):
        T.precheck({"text": "x", "context": small_context(day_parts={"morning": {"from": "7am"}})})


def test_the_evaluation_sets_expected_blocks_are_valid():
    import json
    from pathlib import Path
    data = json.loads((Path(__file__).parent / "translator_eval.json").read_text(encoding="utf-8"))
    assert len(data["cases"]) >= 40
    for c in data["cases"]:
        ctx = data["contexts"][c["context"]]
        if c["category"] == "appointments":         # appointment requests (step C): the ids they expect exist
            want = c["expect"].get("request", {})
            ids = {"appointment": {a["id"] for a in ctx["appointments"]}, "staff": {p["id"] for p in ctx["staff"]},
                   "type": {t["type"] for t in ctx["types"]} | set(c["expect"].get("new_types", [])),   # new in the plan
                   "resource": {r["id"] for r in ctx.get("resources", [])}}
            for k, allowed in ids.items():
                assert k not in want or want[k] in allowed, (c["id"], k)
            cust = want.get("customer")
            assert cust is None or cust.get("new") or cust["id"] in {x["id"] for x in ctx["customers"]}, c["id"]
            assert c["expect"]["status"] in ("ready", "needs_answers", "rule", "not_understood", "not_found", "cant"), c["id"]
            continue
        T.precheck({"text": c["text"], "context": ctx, **{k: c[k] for k in ("rules", "answers") if k in c}})
        n = T.vocabulary(ctx)
        for want in c["expect"].get("add_one_of") or [c["expect"].get("add", [])]:
            for i, b in enumerate(want):
                P.check_rule(b, i, n)
