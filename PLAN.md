# Plan: imports without hand-picked entry points

Goal: a CPU-only, pip-installable repo becomes working operations with no manual `entry_point`.
Today an import stops at `choose_operation` when the README has no runnable example with inputs,
or when the useful API is a class that needs constructor arguments or library-object inputs.

## Where things live today

| Stage | Code |
|---|---|
| Fetch, license, plan, offline install (wheels) | `app/imports/github.py`, `licensing.py`, `plan.py`, `installer.py`, `runtimes.py` (python section) |
| Discovery (sandboxed) | `runner.discover()`: `_candidates` (public functions + class methods, submodules), `_run_units` / `_documented` (README, then examples/docs, block by block), `_score`, `_attempt` |
| Inputs | `_plan_params` + `schema_for_type` / `schema_for_value` (JSON Schema), `convert_in` (ndarray, tuple, set, enum, files) |
| Outputs | `to_json` (numpy, torch, PIL, dataclass, namedtuple, pandas, geo, datetime) |
| Class methods | `_score` / `_bound`: `Class.method` works only if the README built the instance, or the constructor needs no arguments |
| Verification | `jobs.py`: a real `/v1/execute` call, compared with `sample_output` |
| Saved operation and calls | `jobs.py` (spec saved with the import), `private.py` → `runtimes` call → `runner.call()` (function, `Class.method` with `init`, or `workflow`) |
| Sandbox | `sandbox.py` + `sandbox_boot.py` (seccomp: no network, rlimits, uid) |

Why the named repos fail:
- **TrueSkill:** `rate` takes `Rating` objects, which have no JSON schema, and the README example takes no inputs.
- **FilterPy:** `KalmanFilter(dim_x, dim_z)` needs constructor arguments and configuration (F, H, P, R), so only the `plot_*` helpers are left.
- **Voyager and Matching:** each needs an object built first.

## Features, mapped onto the code

1. **Discovery ranking** (`runner._candidates`, `_score`)
   - Rank every candidate with recorded reasons, e.g. `{"score": 7, "why": ["named in README +1", "plot helper -8"]}`.
   - Exclude plot, print, I/O, `_x`, test and setup functions outright instead of only down-ranking them. `UTILITY` and `IO_WORDS` gain `plot*`, `draw*`, `render*`.
   - The ranked list is saved with every import and shown with `choose_operation`.

2. **Class support** (`_score`, `_bound`, `runner.call`)
   - A "constructed" operation: `ClassName(**init_args)`, then `.method(**call_args)`, optionally with setup attribute assignments (FilterPy's `kf.F = ...`).
   - `init_args` become optional inputs whose defaults are the discovered values, so callers can override them.
   - Constructor arguments come from the README, from synthesis (5), or from types.

3. **JSON → library objects** (`schema_for_type`, `convert_in`)
   - A parameter typed or observed as a package class gets the converter `obj:<module>:<Class>`. A dict becomes constructor kwargs, a list becomes positional args, and a list of those becomes a list of objects.
   - The schema comes from the class constructor's signature. NumPy arrays already work (`ndarray`).

4. **Library objects → JSON** (`to_json`)
   - Add plain objects: the public `__dict__` or `__slots__` and public read-only properties, e.g. `Rating` → `{mu, sigma}`.
   - Never return a `repr`: still `OutputError` when nothing usable is found.

5. **Example synthesis** (new: `app/imports/synth.py` on the trusted side; examples run with `runner`)
   - When no documented use case is found, the LLM gets the top-ranked candidates (signature, type hints, docstring, README excerpt). For each it writes a small, realistic input, the constructor setup if needed, and a property check, e.g. "the winner's mu goes up".
   - The sandbox runs each example. It is kept only if it runs, takes inputs, returns valid non-trivial JSON, passes its check, and repeats in a fresh process.
   - Then it goes through the same `/v1/execute` verification as today.

6. **Auto-wrapper fallback** (`synth.py` + a new `wrapper` spec kind in `runner.call`)
   - The LLM writes a thin module of plain JSON-in/JSON-out functions, each with a docstring example.
   - Every example runs in the sandbox. The wrapper is saved with the import only if all of them pass.
   - The import is marked `auto-wrapped`, and the code is shown in `public_view`.
   - `cognex_wrappers.py` is the reference for the prompt and for tests only. It is never looked up by repo name (no repo-specific code paths).

Every import records which path succeeded: `readme_example`, `synthesized_example`, `class_support` or `auto_wrapper`.

## Decisions I need from you

1. **LLM key.** There is no LLM in the codebase yet, and the router is deliberately model-free.
   - Features 5–6 call the Claude API from the trusted import side, with `claude-sonnet-5-5` as the default model (configurable). This needs `ANTHROPIC_API_KEY` set in Railway; I won't change Railway variables myself.
   - The LLM sees only public repo text and signatures. Generated code runs only in the sandbox, never in the API process.
   - Without the key, imports behave as today.
2. **What "Ready" means.** Today Ready requires a documented result. A synthesized example has no documented result, so I propose:
   - Ready once its own property check passes and `/v1/execute` reproduces the sandbox result.
   - The import is labelled `synthesized` or `auto-wrapped`, so it's visibly weaker evidence than a README example.
3. **NetworkX PageRank with no entry point.** An import exposes one operation today, and NetworkX's README use case (`shortest_path`) already wins. "PageRank with no manual choice" therefore needs one of these:
   - **(a)** An import exposes several operations: the README use case plus the top synthesized ones, PageRank among them. This is bigger: new operation naming and verification per operation.
   - **(b)** An optional plain-English "what I want" field, e.g. "PageRank on an edge list", that steers discovery.
   - I recommend (b) first, (a) later.
4. **"Large model download → fail fast."** Depth-Anything works today with weights downloaded at build time. I'll keep that and fail fast only beyond the existing profile limits (2 GB standard, 10 GB large), unless you want a lower cap.

## Order, commits, tests

Each feature is one commit. After each:
- `pytest tests` (new fixtures: a stateful class with constructor arguments, a library-object parameter, a plot-only decoy, a repo with no README example)
- the 18-repo regression suite
- the existing working imports: shapely `box`, PyVRP `penalised_cost`, python-slugify, MABWiser

The 12 built-in algorithms go through `scripts/smoke_test.py`.

Acceptance on Railway after deploy, with no `entry_point`:
- **TrueSkill:** 1v1 rate, winner's mu up and loser's down.
- **FilterPy:** smooth noisy GPS points; the output has lower variance than the input and stays near the true track.
- **Voyager:** nearest neighbours; known closest vector returned first.
- **Matching:** stable marriage; the result is stable (no blocking pair).
- **NetworkX:** PageRank on an edge list; ranks sum to 1 and the hub ranks highest.
- **MABWiser:** unchanged.

The report lists the path used for each one, and the exact blocker for anything that fails.

Risk to state up front: features 1–4 are deterministic and fully testable. Features 5–6 depend on LLM output, so they will make many more repos work, but not every repo every time; a failed synthesis still ends in a clear `choose_operation`.
