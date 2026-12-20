"""Every model call's tokens and cost (app/ai_usage.py): Anthropic's prices per million tokens, a 5-minute cache
write at 1.25x input, a fallback model priced as itself, an unknown model logged with no cost."""
import logging
from types import SimpleNamespace as N

from app import ai_usage as A


def resp(model, inp, out, write=0, read=0):
    return N(model=model, usage=N(input_tokens=inp, output_tokens=out, cache_creation_input_tokens=write,
                                  cache_read_input_tokens=read))


def test_each_call_is_priced_logged_and_collected(caplog):
    calls = A.collect()
    with caplog.at_level(logging.INFO, logger="cognex.ai_usage"):
        a = A.record(resp("claude-sonnet-5-5", 1000, 500, 2000, 3000), "chat")
        b = A.record(resp("claude-opus-5-5", 1_000_000, 0), "import_synthesis")
        c = A.record(resp("some-other-model", 10, 10), "rules")
    assert a["cost_usd"] == (1000 * 2 + 2000 * 2.5 + 3000 * 0.2 + 500 * 10) / 1e6 == 0.0126
    assert b["cost_usd"] == 4.0 and c["cost_usd"] is None
    assert calls == [a, b, c]
    assert "model call chat: claude-sonnet-5-5 in=1000 cache_write=2000 cache_read=3000 out=500 cost=$0.01260" \
        in caplog.text and "cost=?" in caplog.text


def test_a_dated_model_name_is_priced_like_its_model():
    assert A.cost("claude-sonnet-5-5-20261001", 1_000_000, 0) == 2.0
