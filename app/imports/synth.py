"""Example synthesis and wrapper generation for imports whose docs have no usable example (trusted side).

The model only ever sees public repo text (README excerpt, signatures, docstrings) and writes code as
plain text. That code is never run here: it goes to the sandbox like a README example (runner.discover,
payload "synth" or "wrapper"), where it must run, pass its own check and replay before it can become an
operation. Without ANTHROPIC_API_KEY this module is off and imports behave as before.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Optional

log = logging.getLogger("cognex.imports.synth")

MODEL = os.environ.get("COGNEX_SYNTH_MODEL", "claude-sonnet-5-5")
TIMEOUT_S = 180
README_CHARS = 8000

EXAMPLES_SCHEMA = {
    "type": "object",
    "properties": {"examples": {"type": "array", "items": {
        "type": "object",
        "properties": {"operation": {"type": "string"}, "code": {"type": "string"}, "check": {"type": "string"},
                       "why": {"type": "string"}},
        "required": ["operation", "code", "check", "why"], "additionalProperties": False}}},
    "required": ["examples"], "additionalProperties": False}

WRAPPER_SCHEMA = {
    "type": "object",
    "properties": {"code": {"type": "string"}, "why": {"type": "string"}},
    "required": ["code", "why"], "additionalProperties": False}

RULES = """Rules for the code:
- CPU only, no network, no files, no plotting, no printing, no user input. Finishes in a few seconds.
- Small, realistic literal inputs written inline (e.g. a short list of numbers, a few short strings).
  The caller will replace those literals with their own data, so put the data in literals or in
  variables built from literals, never generated at random.
- Use the package's real public API exactly as its signatures and docs show. Import what you use.
- Build and configure any objects the operation needs first (constructor arguments, attributes).
- The data the operation works on (the points, the graph's edges, the preferences) must be a literal that
  a caller can replace: passed to the call, or loaded by a setup call such as `G.add_edges_from([...])`.
  Never build it in a loop or with a comprehension. Tuning options go as keyword arguments.
- The check runs on the Python value of `result` (before any JSON conversion: dict keys keep their type)
  and must import every module it uses (e.g. `import numpy as np`)."""


def enabled() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _ask(system: str, prompt: str, schema: dict) -> Optional[dict]:
    """One structured call; None when the model declines, fails or returns something unusable."""
    import anthropic
    client = anthropic.Anthropic(timeout=TIMEOUT_S, max_retries=2)
    try:
        resp = client.beta.messages.create(
            model=MODEL, max_tokens=16000, system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    except anthropic.APIStatusError as exc:
        log.warning("synthesis call failed: HTTP %s (request %s)", exc.status_code, getattr(exc, "request_id", ""))
        return None
    except anthropic.APIConnectionError as exc:
        log.warning("synthesis call failed: %s", type(exc).__name__)
        return None
    from app import ai_usage as AU
    AU.record(resp, "import_synthesis")
    if resp.stop_reason in ("refusal", "max_tokens"):
        log.warning("synthesis stopped: %s", resp.stop_reason)
        return None
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        return json.loads(text)
    except ValueError:
        return None


def _context_text(pkg: str, goal: Optional[str], readme: str, context: List[dict]) -> str:
    cands = "\n\n".join(
        f"- {c.get('name')}{c.get('signature', '')}   (module {c.get('module', '')})"
        + (f"\n  constructor: {c['constructor']}" if c.get("constructor") else "")
        + (f"\n  class doc: {c['class_doc']}" if c.get("class_doc") else "")
        + (f"\n  doc: {c['doc']}" if c.get("doc") else "")
        for c in context[:15])
    return (f"Python package: {pkg}\n"
            + (f"What the user wants this operation to do: {goal}\n" if goal else "")
            + f"\nREADME (excerpt):\n{readme[:README_CHARS]}\n\nPublic API, best candidates first:\n{cands or '(none listed)'}\n")


def examples(pkg: str, goal: Optional[str], readme: str, context: List[dict],
             tried: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """Up to 3 runnable examples, the most useful operation first: [{"operation", "code", "check"}]."""
    system = ("You write tiny, correct usage examples for Python libraries so they can be turned into an API. "
              "Each example is a complete script; its LAST line must be `result = <one call to the package>` "
              "that performs the library's main computation on the example's inputs. `check` is 1-3 Python "
              "assert lines about `result` that prove the call did the intended job (e.g. the winner's rating "
              "went up, the nearest neighbour of a point is itself, the matching is stable). The check must "
              "not be a tautology and must not just test types.\n\n" + RULES)
    prompt = (_context_text(pkg, goal, readme, context)
              + ("\nEarlier attempts failed:\n" + "\n".join(f"- {t}" for t in (tried or [])[:8]) + "\n" if tried else "")
              + ("\nWrite up to 3 examples. The first must do what the user wants." if goal else
                 "\nWrite up to 3 examples of the package's most useful operations, most useful first."))
    out = _ask(system, prompt, EXAMPLES_SCHEMA) or {}
    good = []
    for ex in out.get("examples") or []:
        if isinstance(ex, dict) and isinstance(ex.get("code"), str) and len(ex["code"]) <= 8000 \
                and isinstance(ex.get("check"), str) and len(ex["check"]) <= 2000:
            good.append({"operation": str(ex.get("operation", ""))[:80], "code": ex["code"], "check": ex["check"]})
    return good[:3]


def wrapper(pkg: str, goal: Optional[str], readme: str, context: List[dict],
            tried: Optional[List[str]] = None) -> Optional[str]:
    """A thin module of JSON-in/JSON-out functions over the package, each with a docstring example."""
    system = ("You write a thin Python wrapper module that turns a library into plain functions: inputs and "
              "outputs are only JSON types (numbers, strings, booleans, lists, dicts). Build any library "
              "objects inside the function and convert results back to plain data. Every function's "
              "docstring must contain a doctest-style example in exactly this form:\n"
              "    >>> result = function_name(<small realistic literal inputs>)\n"
              "    >>> assert <a check that proves it did the intended job>\n"
              "Put the most useful function first. 1-4 functions, no classes, no module-level work besides "
              "imports. Do not print. Each function's data parameters (what it works on) have no default "
              "value; only tuning options have defaults.\n\n" + RULES)
    prompt = (_context_text(pkg, goal, readme, context)
              + ("\nThese attempts already failed:\n" + "\n".join(f"- {t}" for t in (tried or [])[:8]) + "\n" if tried else "")
              + ("\nThe first function must do what the user wants." if goal else ""))
    out = _ask(system, prompt, WRAPPER_SCHEMA) or {}
    code = out.get("code")
    return code if isinstance(code, str) and 0 < len(code) <= 60_000 else None
