# Cognex API guide

Cognex gives you eleven algorithms behind one HTTP endpoint: text similarity and list matching, vector search, machine learning, optimization, causal inference, computer vision, OCR, equation discovery, scheduling and physics simulation. Name the operation you want, or just describe the task in plain English and send your data: Cognex picks the matching operation. Send one task or many in a single request; each task that runs costs 1 credit.

## Quickstart

**1. Create an API key.** Sign in, open **API keys** in your dashboard and click **Create key**. The full key (it starts with `uak_`) is shown only once, so copy it somewhere safe.

**2. Store the key in an environment variable.** Every example in this guide reads it from `COGNEX_API_KEY`.

macOS / Linux / WSL / Git Bash:

```bash
export COGNEX_API_KEY="uak_your_key_here"
```

Windows PowerShell:

```powershell
$env:COGNEX_API_KEY = "uak_your_key_here"
```

**3. Send your first request.**

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "text.similarity",
      "inputs": {"a": "Drift Protein", "b": "Drift Proteins"}
    }
  ]
}'
```

Response:

```json
{
  "results": [
    {
      "id": "1",
      "operation": "text.similarity",
      "status": "ok",
      "output": {"score": 96.2963, "scorer": "ratio"},
      "duration_ms": 0.4
    }
  ]
}
```

The curl examples run in macOS and Linux terminals, WSL and Git Bash. On Windows PowerShell, use the [PowerShell example](#powershell) instead.

## Basics

| | |
|---|---|
| **Base URL** | `https://vendor-production-41cd558f.up.railway.app` |
| **Run tasks** | `POST /v1/execute` |
| **List operations** | `GET /v1/operations` (public, no key needed) |
| **Authentication** | Header `X-API-Key: <your key>` on every `/v1/execute` call |
| **Format** | JSON in, JSON out (`Content-Type: application/json`) |
| **Cost** | 1 credit per task |
| **Tasks per request** | 1 to 32 |

### Keep your key secret

- Call the API from your server or from scripts, never from code that runs in a browser or a mobile app: anyone who has your key can spend your credits.
- Don't commit keys to Git. Read them from an environment variable or a secrets manager.
- If a key leaks, revoke it under **API keys** in your dashboard. It stops working on the next request; your usage history stays.
- Create one key per app or environment, so you can revoke one without affecting the others.

### Request format

```json
{
  "tasks": [
    {"id": "your-id", "operation": "text.similarity", "inputs": {"a": "...", "b": "..."}, "timeout_s": 10}
  ]
}
```

| Field | Required | Description |
|---|---|---|
| `id` | yes | Your label for the task, unique within the request. It is returned with the result. |
| `operation` | one of `operation` or `request` | One of the operation names below. |
| `inputs` | with `operation` | The operation's inputs (see each operation). |
| `request` | one of `operation` or `request` | What you want done, in plain English, e.g. `"Compare these two names"`. See [Plain-English requests](#plain-english-requests). |
| `data` | with `request` | The data to work on, in any reasonable shape. |
| `timeout_s` | no | Seconds to allow; defaults to the operation's default and is capped at its maximum. |

All tasks in a request run in parallel. Results are returned in the same order as the tasks, and one failed task never fails the others.

### Response format

```json
{
  "results": [
    {"id": "your-id", "operation": "text.similarity", "status": "ok", "output": {"score": 96.2963, "scorer": "ratio"}, "duration_ms": 0.4}
  ]
}
```

A failed task has `"status": "error"` with `error_type` and `error` in place of `output`:

```json
{"id": "your-id", "operation": "text.similarity", "status": "error", "error_type": "invalid_input", "error": "missing required input 'b'", "duration_ms": 0.1}
```

| `error_type` | Meaning | What to do |
|---|---|---|
| `invalid_input` | The inputs were missing or not valid for the operation. | Fix the inputs; the message says which one. Missing fields and wrong types are caught before the task runs and aren't charged. |
| `unknown_operation` | The operation name doesn't exist. | Check the name against the list below. Not charged. |
| `timeout` | The task ran longer than its timeout. | Send a smaller problem or raise `timeout_s` (up to the maximum). |
| `operation_failed` | The algorithm raised an error on these inputs. | Check that the inputs make sense for the problem. |
| `worker_crashed` | The engine stopped unexpectedly. It restarts automatically. | Retry the task. |
| `not_configured` | The operation isn't switched on for this server. | Not charged. |
| `translator_unavailable` | `scheduling.translate` got no answer from its AI model. | Retry in a moment. Not charged. |

### HTTP status codes

| Status | Meaning |
|---|---|
| `200` | The request ran. Check each task's `status`. |
| `401` | Missing, invalid or revoked API key. |
| `402` | Not enough credits. Nothing ran and nothing was charged. |
| `422` | The request body isn't valid (for example, no tasks, more than 32 tasks, or duplicate task ids). |
| `503` | Temporarily unavailable. Retry after a short wait. |

## Credits

- **Each task that runs costs its operation's credits: 1 for most, 2 for `scheduling.build` and `scheduling.repair`** (the table under [Operations](#operations), and `credits` in `GET /v1/operations`). A request with 10 one-credit tasks costs 10 credits. These cost nothing: a task with an unknown operation name, a task whose inputs are missing fields or have the wrong types, and a plain-English request that Cognex answers with a question.
- **The whole request is reserved before anything runs.** If your balance is lower than the request's cost, you get HTTP `402` and nothing runs:

  ```json
  {"error": "insufficient_credits", "message": "this request needs 10 credit(s) but the available balance is 4", "required": 10, "balance": 4}
  ```

- **A task that starts is charged, even if it ends with an error** (for example `invalid_input` or `timeout`), because it used compute. A task that never got to start is refunded automatically.
- **Welcome credits are used first** and don't expire. **Purchased credits expire 12 months after purchase**; the ones expiring soonest are used first. Expired credits can't be used.
- Your balance, next expiration date and usage per key are in your dashboard.

## Plain-English requests

If you don't want to look up operation names and input formats, describe the task in `request` and put your data in `data`. Cognex picks the matching operation, fits your data to its inputs, checks them, runs it and tells you which operation ran:

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "request": "Compare these two names",
      "data": ["Drift Protein", "Drift Proteins"]
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "text.similarity",
      "status": "ok",
      "output": {"score": 96.2963, "scorer": "ratio"},
      "routing": {"matched": "compare these two names", "confidence": 1.0},
      "duration_ms": 0.2
    }
  ]
}
```

`operation` is the operation that ran, and `routing.matched` is the phrase your request matched. A second example:

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "request": "Find the closest names in this list",
      "data": {
        "name": "Jon Smith",
        "list": ["Jane Doe", "John Smith", "Jonathan Smythe", "J. Smith", "Bob Jones"]
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "text.rank_matches",
      "status": "ok",
      "output": {
        "query": "Jon Smith",
        "scorer": "WRatio",
        "matches": [
          {"choice": "John Smith", "score": 94.7368, "index": 1},
          {"choice": "J. Smith", "score": 83.125, "index": 3},
          {"choice": "Jonathan Smythe", "score": 66.6667, "index": 2},
          {"choice": "Bob Jones", "score": 44.4444, "index": 4},
          {"choice": "Jane Doe", "score": 35.2941, "index": 0}
        ]
      },
      "routing": {"matched": "find the closest names in this list", "confidence": 1.0},
      "duration_ms": 0.2
    }
  ]
}
```

**When Cognex needs more information, it asks one short question instead of guessing.** It does this when the goal is unclear, when two operations fit equally well, or when data is missing. Nothing runs and nothing is charged:

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "request": "Find the closest names in this list",
      "data": ["John Smith", "Jane Doe"]
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "text.rank_matches",
      "status": "needs_clarification",
      "question": "Which name should I look for, and in whi…",
      "options": ["text.rank_matches"],
      "duration_ms": 0.0
    }
  ]
}
```

Answer by sending the request again with the missing data, or by naming the operation from `options` directly.

Tips:

- **`data` can take many shapes.** For example:
  - a list of two strings, to compare them
  - `{"name": ..., "list": [...]}`, to find matches in a list
  - a base64 image, for the image operations
  - the operation's exact inputs
- **Key names are flexible.** Common synonyms are understood, such as `list` for `choices` or `image` for `image_base64`. The full input schema for each operation is in `GET /v1/operations`.
- **Plain-English and named tasks can be mixed** in one request. For production code with a fixed task, naming the operation is faster and fully predictable.
- **Requests are read in English.** Cognex only ever picks one of the operations listed below.

## Operations

| Operation | What it does | Credits | Default / max timeout |
|---|---|---|---|
| [`text.similarity`](#textsimilarity) | Scores how similar two strings are (0 to 100) | 1 | 5 s / 10 s |
| [`text.rank_matches`](#textrank_matches) | Ranks a list of strings by how well each matches a query | 1 | 10 s / 30 s |
| [`vectors.nearest_neighbors`](#vectorsnearest_neighbors) | Finds the closest vectors to each query vector | 1 | 30 s / 120 s |
| [`tabular.train_and_predict`](#tabulartrain_and_predict) | Trains a model on your rows and predicts new rows | 1 | 60 s / 300 s |
| [`optimization.solve_convex`](#optimizationsolve_convex) | Solves linear, quadratic and conic optimization problems | 1 | 30 s / 300 s |
| [`causal.estimate_effect`](#causalestimate_effect) | Estimates a treatment's causal effect on an outcome | 1 | 60 s / 300 s |
| [`image.detect_edges`](#imagedetect_edges) | Finds the edges in an image | 1 | 60 s / 120 s |
| [`image.extract_text`](#imageextract_text) | Reads the text in an image (OCR) | 1 | 120 s / 300 s |
| [`math.discover_equation`](#mathdiscover_equation) | Finds a readable formula that fits your data | 1 | 300 s / 900 s |
| [`scheduling.school_timetable`](#schedulingschool_timetable) | Assigns lessons to timeslots and rooms without conflicts | 1 | 60 s / 180 s |
| [`physics.simulate_rigid_bodies`](#physicssimulate_rigid_bodies) | Simulates 3-D objects falling and colliding | 1 | 30 s / 120 s |
| [`scheduling.build`](#schedulingbuild) | Puts people on time slots under your rule blocks; every hard rule holds | 2 | 30 s / 90 s |
| [`scheduling.repair`](#schedulingrepair) | Fixes a schedule after a change, moving as few people as possible | 2 | 30 s / 90 s |
| [`scheduling.free_slots`](#schedulingfree_slots) | Finds open booking slots between existing bookings | 1 | 10 s / 30 s |
| [`scheduling.translate`](#schedulingtranslate) | Turns rules in plain English into rule blocks to confirm | 1 | 40 s / 40 s |

The same list is available as JSON from `GET /v1/operations`. If an operation hasn't been used for a while, its first request can take longer while its engine starts.

## Discover operations (for apps and AI app builders)

`GET /v1/operations` (no key needed) is the machine-readable list of everything you can run, including operations added after this guide was written. Point your app or AI builder at it. For one operation, use `GET /v1/operations/{name}`. Run any operation with the same `POST /v1/execute` and your own API key.

Each entry has:

| Field | What it tells you |
|---|---|
| `purpose` | What the operation does |
| `when_to_use` | When to pick it (and which operation to use instead when it's the wrong fit) |
| `required_inputs` | Inputs you must send: name, type, description, allowed values |
| `optional_settings` | Inputs you may send, with defaults and allowed values, plus `timeout_s` |
| `request_example` | A working `POST /v1/execute` request (URL, headers, body) |
| `response_example` | The response that request returns |
| `plain_english_example` | The same task as a plain-English `request` + `data` |
| `input_schema` | The full JSON Schema for `inputs` |

The response also has `how_to_call` (endpoint, headers, body shape, credit rules, result format) and `catalog_version`. `catalog_version` (also the `ETag` header) changes whenever an operation is added, removed or changed: send it back as `If-None-Match` to get `304 Not Modified` when nothing changed.

```json
{
  "operation": "text.similarity",
  "purpose": "Score how similar two strings are, 0-100 (normalized Indel similarity).",
  "when_to_use": "Use when you need a 0-100 score for how alike two strings are, for example to check whether two names, product titles or addresses refer to the same thing despite typos. To find the best matches in a list, use text.rank_matches.",
  "credits": 1,
  "required_inputs": [
    {"name": "a", "type": "string", "description": "First string"},
    {"name": "b", "type": "string", "description": "Second string"}
  ],
  "optional_settings": [
    {"name": "timeout_s", "type": "number", "where": "task (next to operation and inputs)", "default": 5.0, "maximum": 10.0,
     "description": "Seconds before the run is stopped; capped at the maximum."}
  ],
  "request_example": {
    "method": "POST",
    "url": "https://vendor-production-41cd558f.up.railway.app/v1/execute",
    "headers": {"Content-Type": "application/json", "X-API-Key": "<your Cognex API key>"},
    "body": {"tasks": [{"id": "1", "operation": "text.similarity", "inputs": {"a": "Drift Protein", "b": "Drift Proteins"}}]}
  },
  "response_example": {"results": [{"id": "1", "operation": "text.similarity", "status": "ok",
                                    "output": {"score": 96.2962962962963, "scorer": "ratio"}}]}
}
```

---

### `text.similarity`

Scores how similar two strings are, from 0 (nothing in common) to 100 (identical), using normalized Indel similarity. Useful for matching product names, deduplicating records and fuzzy search.

| Input | Type | Description |
|---|---|---|
| `a` | string, required | First string |
| `b` | string, required | Second string |

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "text.similarity",
      "inputs": {"a": "Drift Protein", "b": "Drift Proteins"}
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "text.similarity",
      "status": "ok",
      "output": {"score": 96.2963, "scorer": "ratio"},
      "duration_ms": 0.4
    }
  ]
}
```

---

### `text.rank_matches`

Ranks a list of strings by how closely each one matches a query string, best match first. Useful for looking up a customer or product name in a list, deduplication, and autocomplete with typos. Case and punctuation are ignored.

| Input | Type | Description |
|---|---|---|
| `query` | string, required | The string to look for |
| `choices` | list of strings, required | The list to search (up to 100,000 strings) |
| `limit` | integer, default 5 | How many matches to return (1 to 1,000) |
| `scorer` | string, default `"WRatio"` | `WRatio` (robust default), `ratio`, `partial_ratio` (best matching substring), `token_sort_ratio` (ignores word order) or `token_set_ratio` (ignores word order and duplicates) |
| `score_cutoff` | number, default 0 | Only return matches scoring at least this (0 to 100) |

Output: `matches`, best first. Each match has the `choice`, its `score` (0 to 100) and its `index` in `choices`.

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "text.rank_matches",
      "inputs": {
        "query": "Jon Smith",
        "choices": ["Jane Doe", "John Smith", "Jonathan Smythe", "J. Smith", "Bob Jones"],
        "limit": 3
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "text.rank_matches",
      "status": "ok",
      "output": {
        "query": "Jon Smith",
        "scorer": "WRatio",
        "matches": [
          {"choice": "John Smith", "score": 94.7368, "index": 1},
          {"choice": "J. Smith", "score": 83.125, "index": 3},
          {"choice": "Jonathan Smythe", "score": 66.6667, "index": 2}
        ]
      },
      "duration_ms": 0.5
    }
  ]
}
```

---

### `vectors.nearest_neighbors`

Builds a search index over your vectors and returns the `k` nearest ones to each query, using approximate (HNSW) search. Useful for semantic search over embeddings, recommendations and similarity lookups.

| Input | Type | Description |
|---|---|---|
| `vectors` | list of number lists, required | The vectors to search, all the same length (up to 200,000 vectors of up to 4,096 dimensions) |
| `queries` | list of number lists, required | Vectors to find neighbours for (up to 10,000) |
| `k` | integer, default 1 | How many neighbours to return per query |
| `space` | `"l2"` (default), `"ip"` or `"cosine"` | Distance: Euclidean (squared), inner product or cosine |
| `ids` | list of integers, optional | Your own non-negative ids, one per vector (defaults to 0, 1, 2, …) |

Output: `labels[i]` lists the ids of the neighbours of query `i`, nearest first, and `distances[i]` their distances.

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "vectors.nearest_neighbors",
      "inputs": {"vectors": [[0, 0], [1, 0], [0, 1], [5, 5]], "queries": [[0.9, 0.1]], "k": 2}
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "vectors.nearest_neighbors",
      "status": "ok",
      "output": {"labels": [[1, 0]], "distances": [[0.02, 0.82]], "space": "l2", "k": 2},
      "duration_ms": 2.9
    }
  ]
}
```

---

### `tabular.train_and_predict`

Trains a gradient-boosted tree model on your rows (`X`, `y`) and predicts the rows in `X_predict` in the same call. Use `"task": "regression"` to predict numbers, or `"classification"` to predict classes. Nothing is stored: the model exists only for the duration of the call.

| Input | Type | Description |
|---|---|---|
| `X` | list of number lists, required | Training rows (features) |
| `y` | list of numbers, required | Target for each training row. For classification: class labels 0, 1, …, k-1 |
| `X_predict` | list of number lists, required | Rows to predict, with the same number of features as `X` |
| `task` | `"regression"` (default) or `"classification"` | |
| `n_estimators` | integer, default 100 | Number of trees (1 to 2,000) |
| `max_depth` | integer, default 3 | Maximum tree depth (1 to 16) |
| `learning_rate` | number, default 0.1 | |
| `random_state` | integer, default 0 | Seed, for repeatable results |

Output: `predictions` (one per row of `X_predict`), `probabilities` for classification, and `feature_importances`.

This example predicts whether a customer will upgrade (1) or not (0) from two features:

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "tabular.train_and_predict",
      "inputs": {
        "task": "classification",
        "X": [
          [1, 4],
          [2, 5],
          [2, 8],
          [3, 6],
          [4, 7],
          [5, 5],
          [6, 8],
          [7, 6],
          [8, 7],
          [9, 8],
          [1, 9],
          [8, 3]
        ],
        "y": [0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 0, 1],
        "X_predict": [[1.5, 6], [8.5, 6]],
        "n_estimators": 50
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "tabular.train_and_predict",
      "status": "ok",
      "output": {
        "task": "classification",
        "n_train": 12,
        "n_features": 2,
        "predictions": [0, 1],
        "probabilities": [[0.7987, 0.2013], [0.2013, 0.7987]],
        "feature_importances": [1.0, 0.0]
      },
      "duration_ms": 3395.0
    }
  ]
}
```

---

### `optimization.solve_convex`

Solves convex optimization problems of the form

> minimize ½·xᵀPx + cᵀx  subject to  Ax + s = b, s ∈ K

This covers linear programs, quadratic programs, second-order cone programs and semidefinite programs. `K` is described by `cone`, and the rows of `A` and `b` must be ordered by cone: `z` (equalities), `l` (inequalities, `Ax ≤ b`), `q` (second-order cones), `s` (semidefinite), `ep`, `ed` (exponential cones).

| Input | Type | Description |
|---|---|---|
| `c` | list of numbers, required | Linear objective |
| `A` | list of number lists, required | Constraint matrix, one row per constraint |
| `b` | list of numbers, required | Constraint right-hand side |
| `cone` | object, required | Number of rows of each cone type, e.g. `{"z": 1, "l": 4}` or `{"l": 2, "q": [3]}` |
| `P` | symmetric matrix, optional | Quadratic objective (for quadratic programs) |
| `eps_abs`, `eps_rel` | numbers, default 1e-6 | Accuracy |
| `max_iters` | integer, default 100,000 | |

Output: `status` (`"solved"` when an optimum was found), the solution `x`, `objective`, and the dual values `y` and slacks `s`.

This example maximizes x + y (minimizes −x − y) subject to x + 2y ≤ 4, 3x + y ≤ 6, x ≥ 0, y ≥ 0. The optimum is x = 1.6, y = 1.2:

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "optimization.solve_convex",
      "inputs": {
        "c": [-1, -1],
        "A": [[1, 2], [3, 1], [-1, 0], [0, -1]],
        "b": [4, 6, 0, 0],
        "cone": {"l": 4}
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "optimization.solve_convex",
      "status": "ok",
      "output": {
        "status": "solved",
        "status_val": 1,
        "x": [1.6, 1.2],
        "y": [0.4, 0.2, 0.0, 0.0],
        "s": [0.0, 0.0, 1.6, 1.2],
        "objective": -2.8,
        "dual_objective": -2.8,
        "iterations": 50,
        "solve_time_ms": 0.1361
      },
      "duration_ms": 1.5
    }
  ]
}
```

---

### `causal.estimate_effect`

Estimates the average causal effect of a treatment on an outcome from observational data, adjusting for the confounders you name, so the answer is the effect of the treatment rather than a plain correlation.

| Input | Type | Description |
|---|---|---|
| `data` | object, required | Columns: `{"column name": [numbers…]}`, all the same length (10 to 200,000 rows) |
| `treatment` | string, required | Treatment column |
| `outcome` | string, required | Outcome column |
| `common_causes` | list of strings | Confounders: columns that affect both treatment and outcome |
| `instruments` | list of strings | Instrumental variables (for `iv.instrumental_variable`) |
| `method` | string, default `"backdoor.linear_regression"` | Also: `backdoor.propensity_score_matching`, `backdoor.propensity_score_stratification`, `backdoor.propensity_score_weighting` (these need a 0/1 treatment), `iv.instrumental_variable` |

Output: `effect`, the estimated change in the outcome per unit of treatment.

In this example, loyal customers get bigger discounts *and* spend more anyway. A plain correlation would overstate the discount's effect; adjusting for `loyalty` recovers the true effect (3 per unit of discount):

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "causal.estimate_effect",
      "inputs": {
        "data": {
          "discount": [2.7, 5.7, 5.0, 4.6, 3.7, 5.5, 2.0, 4.3, 3.2, 2.6, 4.0, 1.9, 2.5, 1.8, 5.3, 2.8, 5.1, 6.7, 4.5, 7.3, 3.4, 3.6, 2.8, 2.3],
          "spend": [20.7, 34.9, 31.2, 18.6, 16.7, 33.9, 6.4, 29.2, 25.8, 17.2, 18.2, 11.7, 12.3, 14.5, 25.8, 19.4, 34.9, 35.7, 25.8, 42.0, 14.9, 13.6, 20.4, 7.9],
          "loyalty": [6.3, 9.0, 7.8, 2.3, 3.0, 8.7, 0.1, 8.2, 8.0, 4.7, 3.0, 2.8, 2.5, 4.5, 5.0, 5.5, 10.0, 7.9, 6.2, 9.9, 2.2, 1.6, 6.1, 0.4]
        },
        "treatment": "discount",
        "outcome": "spend",
        "common_causes": ["loyalty"]
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "causal.estimate_effect",
      "status": "ok",
      "output": {
        "effect": 2.9898,
        "method": "backdoor.linear_regression",
        "treatment": "discount",
        "outcome": "spend",
        "estimand_type": "EstimandType.NONPARAMETRIC_ATE",
        "n_rows": 24
      },
      "duration_ms": 3134.6
    }
  ]
}
```

---

### `image.detect_edges`

Finds the edges in an image using the Canny algorithm. Returns the number of edge pixels and, by default, a black-and-white PNG of the edges.

| Input | Type | Description |
|---|---|---|
| `image_base64` | string, required | The image (PNG, JPEG, …) as base64, optionally as a `data:image/...;base64,` URL. Up to 16 megapixels |
| `low_threshold`, `high_threshold` | numbers, default 0.1 and 0.2 | Edge strength thresholds (0 to 1) |
| `kernel_size` | odd integer, default 5 | Blur kernel size |
| `sigma` | number, default 1.0 | Blur strength |
| `return_image` | boolean, default true | Set `false` to get only the statistics |

Output: `edge_pixels`, `edge_fraction`, `width`, `height` and `edges_png_base64` (edges in white on black).

This example sends a 48×48 PNG of a white square on black:

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "image.detect_edges",
      "inputs": {
        "image_base64": "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAAAAAByaaZbAAAAJ0lEQVR42mNgGAWjgDqAEZnznwhFTKTaMKphVMOohlENo2AUDAwAALq1ATA8CXn2AAAAAElFTkSuQmCC"
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "image.detect_edges",
      "status": "ok",
      "output": {
        "width": 48,
        "height": 48,
        "edge_pixels": 92,
        "edge_fraction": 0.0399,
        "edges_png_base64": "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAAAAABy…"
      },
      "duration_ms": 22.8
    }
  ]
}
```

To send your own image file: `base64 -w0 photo.png` (Linux), `base64 -i photo.png` (macOS) or `[Convert]::ToBase64String([IO.File]::ReadAllBytes("photo.png"))` (PowerShell).

---

### `image.extract_text`

Reads printed text in an image (OCR) and returns each line with a confidence score and bounding box.

| Input | Type | Description |
|---|---|---|
| `image_base64` | string, required | The image as base64 (see `image.detect_edges`). Up to 16 megapixels |
| `lang` | string, default `"en"` | `en`, `ch`, `fr`, `german`, `es`, `it`, `pt`, `ru`, `japan` or `korean` |

Output: `text` (all lines joined with newlines) and `lines`, each with `text`, `confidence` (0 to 1) and `box` (`[x_min, y_min, x_max, y_max]` in pixels).

This example sends a 200×44 PNG that says "Hello Cognex":

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "image.extract_text",
      "inputs": {
        "image_base64": "iVBORw0KGgoAAAANSUhEUgAAAMgAAAAsAQAAAAAI9sqnAAABZklEQVR42u2TwUrDQBCG/00LBkFa78KuvoEXaaCYUDz4GH0C0SdIoKDX+gTtYwRBSEWoB6F9g65QaG5urIeNbDMe2sS0kIs3wf80MHzzz87sMEKFLPxnfpf5gMBXDOAt2MlYEOtwONyGKCFOyZiIeIPKsmABsAVAItyplm2qZd5OC7QkPkrGyjf0rvyec2c450REoIRcpIvINUSRixZTjYGb+8zaASbSAJNZ21PL8H3js2LohLJ5DaB/1Qn36kdna0dSaPvOgk80EX/NnHS8nG+6ZiQDQKAOCAA1G6aYAZiW0AaAZjBJ87D0nljAriOGTR5DpgpGkoTUCIzULKw1MioYBFoKG5gL27eNxjzImRNcim5kRXb3CWDic79g5CMQ99nUi/sPqJlpFOUMe25JR+Cm6Ry/eObg4l7m+3FH6UIRSV/R7WlquDtYT3RLmV/aXFmryr9jnf/EbOsayaIKhvWqmL9yJd+ZxNGFwTTURwAAAABJRU5ErkJggg=="
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "image.extract_text",
      "status": "ok",
      "output": {
        "lines": [{"text": "Hello Cognex", "confidence": 0.9999, "box": [5, 7, 167, 39]}],
        "text": "Hello Cognex",
        "lang": "en"
      },
      "duration_ms": 4466.8
    }
  ]
}
```

---

### `math.discover_equation`

Searches for a readable mathematical formula that fits your data (symbolic regression). Instead of a black-box model, you get an equation such as `x0*x0 + 2.0`, plus simpler and more complex alternatives.

| Input | Type | Description |
|---|---|---|
| `X` | list of number lists, required | Input rows; columns are named `x0`, `x1`, … (5 to 10,000 rows, up to 20 columns) |
| `y` | list of numbers, required | Value to explain, one per row |
| `binary_operators` | list, default `["+", "-", "*", "/"]` | Any of `+ - * / ^ max min` |
| `unary_operators` | list, default `[]` | Any of `sin cos exp log sqrt abs square cube neg inv tanh` |
| `niterations` | integer, default 20 | More iterations search longer (1 to 500) |
| `maxsize` | integer, default 20 | Maximum equation size |
| `random_state` | integer, default 0 | Seed, for repeatable results |

Output: `best` (the equation with the best fit for its complexity, with its `loss`) and `pareto_front` (the best equation at each complexity).

This search can take from several seconds to a few minutes. The example below rediscovers y = x² + 2:

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "math.discover_equation",
      "inputs": {
        "X": [[-2], [-1.5], [-1], [-0.5], [0], [0.5], [1], [1.5], [2], [2.5]],
        "y": [6, 4.25, 3, 2.25, 2, 2.25, 3, 4.25, 6, 8.25],
        "niterations": 15,
        "random_state": 0
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "math.discover_equation",
      "status": "ok",
      "output": {
        "best": {
          "equation": "x0*x0 + 2.0",
          "julia": "(x0 * x0) + 2.0",
          "loss": 0.0,
          "complexity": 5
        },
        "pareto_front": [
          {"equation": "4.12499950000000", "loss": 3.8156, "complexity": 1},
          {"equation": "x0 - 1*(-3.874997)", "loss": 3.8156, "complexity": 3},
          {"equation": "x0*x0 + 2.0", "loss": 0.0, "complexity": 5}
        ],
        "feature_names": ["x0"]
      },
      "duration_ms": 5265.2
    }
  ]
}
```

---

### `scheduling.school_timetable`

Assigns every lesson a timeslot and a room. Hard rules: no room, teacher or student group is booked twice at the same time. Soft rule: each teacher stays in one room where possible. The solver stops early when it finds a perfect timetable.

| Input | Type | Description |
|---|---|---|
| `timeslots` | list, required | `{"id", "day_of_week", "start_time", "end_time"}` (strings), up to 500 |
| `rooms` | list, required | `{"id", "name"}`, up to 200 |
| `lessons` | list, required | `{"id", "subject", "teacher", "student_group"}`, up to 2,000 |
| `time_limit_seconds` | number, default 5 | How long to search (1 to 120) |

Output: `assignments` (a timeslot and room for each lesson), `score`, and `feasible` (`true` when no hard rule is broken).

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "scheduling.school_timetable",
      "inputs": {
        "timeslots": [
          {
            "id": "mon-1",
            "day_of_week": "MONDAY",
            "start_time": "08:30",
            "end_time": "09:30"
          },
          {
            "id": "mon-2",
            "day_of_week": "MONDAY",
            "start_time": "09:30",
            "end_time": "10:30"
          }
        ],
        "rooms": [{"id": "a", "name": "Room A"}, {"id": "b", "name": "Room B"}],
        "lessons": [
          {
            "id": "math-9",
            "subject": "Math",
            "teacher": "A. Turing",
            "student_group": "9th"
          },
          {
            "id": "physics-9",
            "subject": "Physics",
            "teacher": "M. Curie",
            "student_group": "9th"
          },
          {
            "id": "chemistry-10",
            "subject": "Chemistry",
            "teacher": "M. Curie",
            "student_group": "10th"
          },
          {
            "id": "history-10",
            "subject": "History",
            "teacher": "I. Jones",
            "student_group": "10th"
          }
        ],
        "time_limit_seconds": 5
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "scheduling.school_timetable",
      "status": "ok",
      "output": {
        "score": "0hard/0soft",
        "hard_score": 0,
        "soft_score": 0,
        "feasible": true,
        "assignments": [
          {"lesson_id": "math-9", "timeslot_id": "mon-1", "room_id": "b"},
          {"lesson_id": "physics-9", "timeslot_id": "mon-2", "room_id": "a"},
          {"lesson_id": "chemistry-10", "timeslot_id": "mon-1", "room_id": "a"},
          {"lesson_id": "history-10", "timeslot_id": "mon-2", "room_id": "b"}
        ]
      },
      "duration_ms": 775.3
    }
  ]
}
```

---

### `physics.simulate_rigid_bodies`

Simulates 3-D rigid bodies (balls, boxes and capsules) under gravity, with collisions, friction and bounce, and returns where each body ends up.

| Input | Type | Description |
|---|---|---|
| `bodies` | list, required | Up to 2,000 bodies, see below |
| `steps` | integer, default 120 | Number of simulation steps |
| `timestep` | number, default 1/60 | Seconds per step |
| `gravity` | `[x, y, z]`, default `[0, -9.81, 0]` | |
| `record_every` | integer, default 0 | Also return every body's state every N steps (`trajectory`) |

Each body: `id`; `type` (`"dynamic"`, `"fixed"` or `"kinematic"`); `position` `[x, y, z]`; `shape`: `{"type": "ball", "radius"}`, `{"type": "cuboid", "half_extents": [x, y, z]}` or `{"type": "capsule", "half_height", "radius"}`; optional `linvel`, `angvel`, `restitution` (bounce, 0 to 1), `friction`, `density`.

Output: each body's final `position`, `rotation` (quaternion `[x, y, z, w]`), `linvel` and whether it is `sleeping` (at rest).

This example drops a ball of radius 0.5 from a height of 5 onto the ground; after 4 simulated seconds it rests at y ≈ 0.6:

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "physics.simulate_rigid_bodies",
      "inputs": {
        "bodies": [
          {
            "id": "ground",
            "type": "fixed",
            "position": [0, 0, 0],
            "shape": {"type": "cuboid", "half_extents": [10, 0.1, 10]}
          },
          {
            "id": "ball",
            "type": "dynamic",
            "position": [0, 5, 0],
            "shape": {"type": "ball", "radius": 0.5}
          }
        ],
        "steps": 240
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "physics.simulate_rigid_bodies",
      "status": "ok",
      "output": {
        "steps": 240,
        "timestep": 0.0167,
        "simulated_time": 4,
        "bodies": [
          {
            "id": "ground",
            "position": [0, 0, 0],
            "rotation": [0, 0, 0, 1],
            "linvel": [0, 0, 0],
            "sleeping": false
          },
          {
            "id": "ball",
            "position": [0, 0.5987, 0],
            "rotation": [0, 0, 0, 1],
            "linvel": [0, 0, 0],
            "sleeping": true
          }
        ]
      },
      "duration_ms": 22.3
    }
  ]
}
```

---

## Scheduling

Three operations build schedules for any business from **rule blocks**: small JSON objects with blanks, such as `{"rule": "buffer_after", "minutes": 15, "resource_type": "chair"}`. Stack rule blocks to describe how your business works. Every hard rule is guaranteed in a returned schedule: before a schedule is sent, Cognex re-checks it against every hard rule. People can also describe their rules in plain English: `scheduling.translate` turns the text into rule blocks for them to confirm.

| Rule block | What it says | Main blanks |
|---|---|---|
| `available` | [person] only works [days], [from]-[to] | `person`, `days`, `from`, `to`, `locations`, `dates`, `except_dates` |
| `requires` | [slots] need [count] people with [skill] | `count`, `skill`, and which slots: `slot`, `slot_type`, `resource`, `resource_type`, `location`, `days` |
| `max_per_period` | at most [count] slots or days per day/week/month | `count`, `period`, `unit` (`slots` or `days`), `person` (default everyone), slot filters |
| `buffer_after` | [minutes] free after every booking on a resource | `minutes`, `resource` or `resource_type`, `slot_type` |
| `always_with` | [person] always works with one of [people] | `person`, `with`, `scope` (`location`: same place and time, default; `slot`: same slot) |
| `never_together` | [people] never work together | `people`, `scope` (`location`, `slot` or `time`) |
| `min_rest` | at least [hours] between slots or working days | `hours`, `between` (`slots` or `days`), `person` (default everyone) |
| `prefer` (soft) | prefer [person] gets, avoids or works only [slots]; or each group keeps the same person | `person` + slot filters + `from`/`to` (time of day) + `mode` (`get`, `avoid`, `only`), or `all_groups`/`group` + `same_person` + `skill`; `weight` 1-100 |

`GET /v1/schedule/rules` returns each rule block's JSON schema and an example (free, no key needed), so a form can show them as fill-in-the-blanks and an AI can only write valid blocks.

The scheduling operations also have their own paths, with the same key, credits and rate limit (the body is the operation's `inputs`; the response is its `output`):

```text
POST /v1/schedule/build        same as operation scheduling.build
POST /v1/schedule/repair       same as operation scheduling.repair
POST /v1/schedule/free_slots   same as operation scheduling.free_slots
POST /v1/schedule/translate    same as operation scheduling.translate
```

**When the rules can't all hold**, `status` is `conflict`: `conflicts.words` names the smallest set of rules that clash, in plain words, and `suggestions` lists 2-3 changes. Each suggestion is tested before it is shown: with it, a schedule exists. Pass a suggestion's `change` to `scheduling.repair` (or edit your rules) to apply it. `conflicts.reasons` adds the facts behind the clash that the rule words don't say ("only Hana is a hygienist", "Tue 3 Mar 13:00 has 3 cleanings at once, needing 3 hygienists; there are only 2"), and `staffing` lists people with a needed skill who would make it work, each tested the same way (`{"add_people": {"skill": "hygienist", "count": 1}, "words": "Add a hygienist"}`).

```json
{"status": "conflict",
 "conflicts": {"rules": ["cleaning-hygienist", "two-saturdays"],
               "words": ["Every cleaning needs 1 hygienist", "At most 2 Sats per month for each person"],
               "minimal": true},
 "suggestions": [{"change": {"replace_rule": {"id": "two-saturdays", "rule": "max_per_period", "count": 4,
                                              "period": "month", "unit": "days", "days": ["SA"]}},
                  "rule": "two-saturdays",
                  "words": "Change \"At most 2 Sats per month for each person\" to \"At most 4 Sats per month for each person\""}]}
```

---

### `scheduling.build`

Puts people on time slots so that every hard rule holds, and scores the preferences. Costs **2 credits**.

| Input | Type | Description |
|---|---|---|
| `people` | list, required | `{"id", "name", "skills": [...]}`, up to 300 |
| `slots` | list | `{"id", "start", "end", "resource", "location", "type", "group", "required"}` (local ISO date-times), up to 5,000. `group` ties slots together (a patient's visits); a slot with `"required": false` is used only if it can be staffed |
| `slot_templates` | list | Repeating slots instead of (or as well as) `slots`: `{"id", "repeat": "FREQ=WEEKLY;BYDAY=MO,WE", "from", "until" or "count", "start": "09:00", "end": "09:45", "resource", "type"}` |
| `closed_on_holidays` | string or object | Leave template slots off public holidays: a country code (`"US"`) or `{"country", "subdiv"}` |
| `closed_dates` | list | Dates when template slots are left off (`"2026-12-24"`) |
| `resources` | list | `{"id", "type", "location"}`: chairs, rooms... A resource holds one slot at a time |
| `rules` | list | Rule blocks (see the table above). Give each an `id` to refer to it later |
| `time_limit_s` | number, default 10 | Search time, at most 60 |
| `deterministic` | boolean, default false | One search thread: the same answer every time |
| `ics` | boolean, default false | Also return one `.ics` calendar per person |

Output: `status` (`optimal`, `feasible`, `conflict` or `timeout`), `schedule` (one row per person per slot), `rules_met` (each rule, in plain words, with `met`; preferences say how many were `kept` `of` how many), `soft_score`, `unstaffed` (optional slots left empty), and `ics` when asked. On a conflict: `conflicts` and `suggestions` (above).

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "scheduling.build",
      "inputs": {
        "people": [
          {"id": "lee", "name": "Dr. Lee", "skills": ["dentist"]},
          {"id": "kim", "name": "Dr. Kim", "skills": ["dentist"]},
          {"id": "ana", "name": "Ana", "skills": ["hygienist"]}
        ],
        "resources": [{"id": "chair-1", "type": "chair", "location": "downtown"}],
        "slots": [
          {"id": "mon-0900", "start": "2026-03-02T09:00", "end": "2026-03-02T09:45", "resource": "chair-1", "type": "appointment"},
          {"id": "mon-1000", "start": "2026-03-02T10:00", "end": "2026-03-02T10:45", "resource": "chair-1", "type": "appointment"},
          {"id": "fri-0900", "start": "2026-03-06T09:00", "end": "2026-03-06T09:45", "resource": "chair-1", "type": "appointment"}
        ],
        "rules": [
          {"rule": "requires", "slot_type": "appointment", "count": 1, "skill": "dentist"},
          {"rule": "requires", "slot_type": "appointment", "count": 1, "skill": "hygienist"},
          {"rule": "available", "person": "lee", "days": ["MO", "TU", "WE", "TH"]},
          {"rule": "buffer_after", "minutes": 15, "resource_type": "chair"},
          {"rule": "prefer", "person": "lee", "slot_type": "appointment", "weight": 5}
        ],
        "deterministic": true
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "scheduling.build",
      "status": "ok",
      "output": {
        "status": "optimal",
        "schedule": [
          {"slot": "mon-0900", "person": "ana", "start": "2026-03-02T09:00", "end": "2026-03-02T09:45", "resource": "chair-1", "location": "downtown", "type": "appointment"},
          {"slot": "mon-0900", "person": "lee", "start": "2026-03-02T09:00", "end": "2026-03-02T09:45", "resource": "chair-1", "location": "downtown", "type": "appointment"},
          {"slot": "mon-1000", "person": "ana", "start": "2026-03-02T10:00", "end": "2026-03-02T10:45", "resource": "chair-1", "location": "downtown", "type": "appointment"},
          {"slot": "mon-1000", "person": "lee", "start": "2026-03-02T10:00", "end": "2026-03-02T10:45", "resource": "chair-1", "location": "downtown", "type": "appointment"},
          {"slot": "fri-0900", "person": "ana", "start": "2026-03-06T09:00", "end": "2026-03-06T09:45", "resource": "chair-1", "location": "downtown", "type": "appointment"},
          {"slot": "fri-0900", "person": "kim", "start": "2026-03-06T09:00", "end": "2026-03-06T09:45", "resource": "chair-1", "location": "downtown", "type": "appointment"}
        ],
        "rules_met": [
          {"id": "r1", "rule": "requires", "met": true, "words": "Every appointment needs 1 dentist"},
          {"id": "r2", "rule": "requires", "met": true, "words": "Every appointment needs 1 hygienist"},
          {"id": "r3", "rule": "available", "met": true, "words": "Dr. Lee works only Mon-Thu"},
          {"id": "r4", "rule": "buffer_after", "met": true, "words": "15 minutes free after every booking on every chair"},
          {"id": "r5", "rule": "prefer", "soft": true, "kept": 2, "of": 3, "words": "Prefer that Dr. Lee gets every appointment (weight 5)"}
        ],
        "soft_score": {"score": 10, "max": 15, "percent": 66.7},
        "unstaffed": [],
        "solve_ms": 12,
        "size": {"people": 3, "slots": 3, "rules": 5}
      },
      "duration_ms": 140.2
    }
  ]
}
```

---

### `scheduling.repair`

Fixes an existing schedule after a change, moving **as few people as possible**, and lists each change in words. Costs **2 credits**.

Send the same `people`, `slots` (or `slot_templates`), `resources` and `rules` as for the build, plus:

| Input | Type | Description |
|---|---|---|
| `current_schedule` | list, required | The `schedule` from the build (rows with `slot` and `person`) |
| `change` | object or list, required | One change, or up to 20: `{"person_unavailable": {"person", "from", "to"}}`, `{"person_changed": {"person", "skills"?, "name"?}}` (their new skills: only the work that no longer fits moves), `{"add_slot": {...}}`, `{"remove_slot": "id"}`, `{"add_rule": {...}}`, `{"remove_rule": "id"}`, `{"replace_rule": {...}}`. A conflict suggestion's `change` works as is |

Output: `schedule`, `changes` (each changed slot: `removed`, `added`, and `words`), `changed_assignments`, `fewest_changes_proven`, `applied`, `rules_met`, `soft_score`; or a conflict, as for the build.

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "scheduling.repair",
      "inputs": {
        "people": [
          {"id": "lee", "name": "Dr. Lee", "skills": ["dentist"]},
          {"id": "kim", "name": "Dr. Kim", "skills": ["dentist"]},
          {"id": "ana", "name": "Ana", "skills": ["hygienist"]}
        ],
        "resources": [{"id": "chair-1", "type": "chair", "location": "downtown"}],
        "slots": [
          {"id": "mon-0900", "start": "2026-03-02T09:00", "end": "2026-03-02T09:45", "resource": "chair-1", "type": "appointment"},
          {"id": "mon-1000", "start": "2026-03-02T10:00", "end": "2026-03-02T10:45", "resource": "chair-1", "type": "appointment"},
          {"id": "fri-0900", "start": "2026-03-06T09:00", "end": "2026-03-06T09:45", "resource": "chair-1", "type": "appointment"}
        ],
        "rules": [
          {"rule": "requires", "slot_type": "appointment", "count": 1, "skill": "dentist"},
          {"rule": "requires", "slot_type": "appointment", "count": 1, "skill": "hygienist"},
          {"rule": "available", "person": "lee", "days": ["MO", "TU", "WE", "TH"]},
          {"rule": "buffer_after", "minutes": 15, "resource_type": "chair"}
        ],
        "current_schedule": [
          {"slot": "mon-0900", "person": "ana"}, {"slot": "mon-0900", "person": "lee"},
          {"slot": "mon-1000", "person": "ana"}, {"slot": "mon-1000", "person": "lee"},
          {"slot": "fri-0900", "person": "ana"}, {"slot": "fri-0900", "person": "kim"}
        ],
        "change": {"person_unavailable": {"person": "lee", "from": "2026-03-02T09:00", "to": "2026-03-02T10:00"}}
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "scheduling.repair",
      "status": "ok",
      "output": {
        "status": "optimal",
        "applied": ["Dr. Lee is away from 2026-03-02 09:00 to 2026-03-02 10:00"],
        "changes": [
          {"slot": "mon-0900", "start": "2026-03-02T09:00", "removed": ["lee"], "added": ["kim"],
           "words": "Mon 2 Mar 09:00 appointment (chair-1): Dr. Kim instead of Dr. Lee"}
        ],
        "changed_assignments": 2,
        "fewest_changes_proven": true,
        "schedule": ["... the full schedule, as for the build ..."],
        "rules_met": ["... as for the build ..."]
      },
      "duration_ms": 160.4
    }
  ]
}
```

---

### `scheduling.free_slots`

Finds the open slots for live booking: times of a given length that fit between existing bookings (keeping a buffer after each one and after the new one), inside opening hours, skipping public holidays and closed dates. Fast: about 10 ms for a month of bookings. Costs **1 credit**.

| Input | Type | Description |
|---|---|---|
| `resources` | list, required | The resources to search (ids), up to 1,000 |
| `slot_length` | integer, required | Minutes |
| `window` | object, required | `{"start", "end"}` (local ISO date-times), up to 366 days |
| `bookings` | list | `{"resource", "start", "end"}`, up to 100,000 |
| `step` | integer | Start times every N minutes from midnight (default: `slot_length`) |
| `buffer_after` | integer, default 0 | Minutes kept free after each booking and after the new slot |
| `open_hours` | list | `{"days": ["MO", ...], "from": "09:00", "to": "17:00"}` (default: open all day) |
| `closed_on_holidays` | string or object | A country code (`"US"`) or `{"country", "subdiv"}` |
| `closed_dates` | list | Dates that are closed |
| `limit` | integer, default 1000 | At most 10,000 slots, earliest first |

Output: `free` (`{"resource", "start", "end"}`, earliest first), `count`, `truncated`, `closed` (the closed days in the window and why).

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "scheduling.free_slots",
      "inputs": {
        "resources": ["chair-1", "chair-2"],
        "slot_length": 45,
        "step": 15,
        "buffer_after": 15,
        "bookings": [
          {"resource": "chair-1", "start": "2026-12-24T09:00", "end": "2026-12-24T09:45"},
          {"resource": "chair-2", "start": "2026-12-24T10:00", "end": "2026-12-24T11:00"}
        ],
        "window": {"start": "2026-12-24T09:00", "end": "2026-12-26T00:00"},
        "open_hours": [{"days": ["MO", "TU", "WE", "TH", "FR"], "from": "09:00", "to": "11:00"}],
        "closed_on_holidays": "US"
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "scheduling.free_slots",
      "status": "ok",
      "output": {
        "free": [
          {"resource": "chair-2", "start": "2026-12-24T09:00", "end": "2026-12-24T09:45"},
          {"resource": "chair-1", "start": "2026-12-24T10:00", "end": "2026-12-24T10:45"},
          {"resource": "chair-1", "start": "2026-12-24T10:15", "end": "2026-12-24T11:00"}
        ],
        "count": 3,
        "truncated": false,
        "closed": [{"date": "2026-12-25", "why": "Christmas Day"}],
        "search_ms": 0.4
      },
      "duration_ms": 3.1
    }
  ]
}
```

---

### `scheduling.translate`

Turns rules written in plain English into rule blocks, and says them back in plain words for the user to confirm. When something is unclear (a name that matches two people, a missing number, a phrase that could mean two rules) it asks instead of guessing. It never builds a schedule: build with `scheduling.build` after the user confirms. Costs **1 credit** (also when it answers with questions). English only for now.

| Input | Type | Description |
|---|---|---|
| `text` | string, required | The rules in plain English, up to 4,000 characters |
| `context` | object, required | The names rules may use: `people` (`id`, `name`, `skills`), and `resources`, `slots` or `slot_templates` (as for `scheduling.build`), or plain lists of `slot_types`, `locations` and `groups` when there are no slots yet. Optional: `group_label` (what a group is, such as `"patient"`) and `day_parts` (`{"morning": {"from": "07:00", "to": "12:00"}}`; by default morning is before 12:00, afternoon 12:00-17:00, evening from 17:00) |
| `rules` | list | The rules so far (rule blocks with ids). The text adds to them, or changes or drops them |
| `answers` | list | The user's answers to the previous round's questions: `{"question", "about", "answer"}` |

Output:

- `status`: `ready` (every block is valid; show `confirm`), `needs_answers` (ask the `questions`, then send the same text with `answers`), or `nothing_to_add`.
- `rules`: the full rule list after this text (kept, changed and new rules), ready for `scheduling.build`.
- `added`, `removed`: the ids that changed.
- `words`: each rule in plain words. `confirm`: the text to show the user.
- `questions`: `{"id", "about", "question", "options"}`.
- `not_rules`: sentences that aren't scheduling rules. `unsupported`: rules no rule block can express, with the reason. `already`: words of the text that an existing rule already says (nothing added for them).
- `warnings`: for example, two availability rules for one person.

Every block is checked like a `scheduling.build` request before it is returned, and the plain words are Cognex's own, so what the user confirms is exactly what will be built. Your text and the names you send are processed by Claude, an AI model by Anthropic. Nothing else is sent. If the model can't answer, the call returns `503` `translator_unavailable` and is not charged.

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "1",
      "operation": "scheduling.translate",
      "inputs": {
        "text": "Dr. Lee only works Monday to Thursday. Every cleaning needs a hygienist.",
        "context": {
          "people": [
            {"id": "lee", "name": "Dr. Lee", "skills": ["dentist"]},
            {"id": "kim", "name": "Dr. Kim", "skills": ["dentist"]},
            {"id": "hana", "name": "Hana", "skills": ["hygienist"]}
          ],
          "slot_types": ["exam", "cleaning"]
        }
      }
    }
  ]
}'
```

```json
{
  "results": [
    {
      "id": "1",
      "operation": "scheduling.translate",
      "status": "ok",
      "output": {
        "status": "ready",
        "rules": [
          {"rule": "available", "person": "lee", "days": ["MO", "TU", "WE", "TH"], "id": "r1"},
          {"rule": "requires", "slot_type": "cleaning", "count": 1, "skill": "hygienist", "id": "r2"}
        ],
        "added": ["r1", "r2"],
        "removed": [],
        "words": [
          {"id": "r1", "words": "Dr. Lee works only Mon-Thu"},
          {"id": "r2", "words": "Every cleaning needs 1 hygienist"}
        ],
        "questions": [],
        "not_rules": [],
        "unsupported": [],
        "already": [],
        "warnings": [],
        "confirm": "Is this right?\nAdd:\n1. Dr. Lee works only Mon-Thu\n2. Every cleaning needs 1 hygienist"
      },
      "duration_ms": 6200.0
    }
  ]
}
```

When a name is unclear, for example "Dr. Kim" with two Dr. Kims in `people`, `status` is `needs_answers`:

```json
{"status": "needs_answers",
 "questions": [{"id": "q1", "about": "Dr. Kim", "options": ["joon-kim", "sara-kim"],
                "question": "Which Dr. Kim do you mean: Dr. Joon Kim (joon-kim) or Dr. Sara Kim (sara-kim)?"}]}
```

Send the same `text` again with `"answers": [{"question": "Which Dr. Kim do you mean: ...", "about": "Dr. Kim", "answer": "joon-kim"}]`.

---

## All eleven operations in one request

Tasks in one request run in parallel, so this returns about as fast as the slowest task (here `math.discover_equation`). It costs **11 credits**.

```bash
curl -sS https://vendor-production-41cd558f.up.railway.app/v1/execute \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $COGNEX_API_KEY" \
  -d '{
  "tasks": [
    {
      "id": "similarity",
      "operation": "text.similarity",
      "inputs": {"a": "Drift Protein", "b": "Drift Proteins"}
    },
    {
      "id": "closest",
      "operation": "text.rank_matches",
      "inputs": {
        "query": "Jon Smith",
        "choices": ["Jane Doe", "John Smith", "Jonathan Smythe", "J. Smith", "Bob Jones"],
        "limit": 3
      }
    },
    {
      "id": "neighbors",
      "operation": "vectors.nearest_neighbors",
      "inputs": {"vectors": [[0, 0], [1, 0], [0, 1], [5, 5]], "queries": [[0.9, 0.1]], "k": 2}
    },
    {
      "id": "prediction",
      "operation": "tabular.train_and_predict",
      "inputs": {
        "task": "classification",
        "X": [
          [1, 4],
          [2, 5],
          [2, 8],
          [3, 6],
          [4, 7],
          [5, 5],
          [6, 8],
          [7, 6],
          [8, 7],
          [9, 8],
          [1, 9],
          [8, 3]
        ],
        "y": [0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 0, 1],
        "X_predict": [[1.5, 6], [8.5, 6]],
        "n_estimators": 50
      }
    },
    {
      "id": "optimization",
      "operation": "optimization.solve_convex",
      "inputs": {
        "c": [-1, -1],
        "A": [[1, 2], [3, 1], [-1, 0], [0, -1]],
        "b": [4, 6, 0, 0],
        "cone": {"l": 4}
      }
    },
    {
      "id": "causal-effect",
      "operation": "causal.estimate_effect",
      "inputs": {
        "data": {
          "discount": [2.7, 5.7, 5.0, 4.6, 3.7, 5.5, 2.0, 4.3, 3.2, 2.6, 4.0, 1.9, 2.5, 1.8, 5.3, 2.8, 5.1, 6.7, 4.5, 7.3, 3.4, 3.6, 2.8, 2.3],
          "spend": [20.7, 34.9, 31.2, 18.6, 16.7, 33.9, 6.4, 29.2, 25.8, 17.2, 18.2, 11.7, 12.3, 14.5, 25.8, 19.4, 34.9, 35.7, 25.8, 42.0, 14.9, 13.6, 20.4, 7.9],
          "loyalty": [6.3, 9.0, 7.8, 2.3, 3.0, 8.7, 0.1, 8.2, 8.0, 4.7, 3.0, 2.8, 2.5, 4.5, 5.0, 5.5, 10.0, 7.9, 6.2, 9.9, 2.2, 1.6, 6.1, 0.4]
        },
        "treatment": "discount",
        "outcome": "spend",
        "common_causes": ["loyalty"]
      }
    },
    {
      "id": "edges",
      "operation": "image.detect_edges",
      "inputs": {
        "image_base64": "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAAAAAByaaZbAAAAJ0lEQVR42mNgGAWjgDqAEZnznwhFTKTaMKphVMOohlENo2AUDAwAALq1ATA8CXn2AAAAAElFTkSuQmCC"
      }
    },
    {
      "id": "ocr",
      "operation": "image.extract_text",
      "inputs": {
        "image_base64": "iVBORw0KGgoAAAANSUhEUgAAAMgAAAAsAQAAAAAI9sqnAAABZklEQVR42u2TwUrDQBCG/00LBkFa78KuvoEXaaCYUDz4GH0C0SdIoKDX+gTtYwRBSEWoB6F9g65QaG5urIeNbDMe2sS0kIs3wf80MHzzz87sMEKFLPxnfpf5gMBXDOAt2MlYEOtwONyGKCFOyZiIeIPKsmABsAVAItyplm2qZd5OC7QkPkrGyjf0rvyec2c450REoIRcpIvINUSRixZTjYGb+8zaASbSAJNZ21PL8H3js2LohLJ5DaB/1Qn36kdna0dSaPvOgk80EX/NnHS8nG+6ZiQDQKAOCAA1G6aYAZiW0AaAZjBJ87D0nljAriOGTR5DpgpGkoTUCIzULKw1MioYBFoKG5gL27eNxjzImRNcim5kRXb3CWDic79g5CMQ99nUi/sPqJlpFOUMe25JR+Cm6Ry/eObg4l7m+3FH6UIRSV/R7WlquDtYT3RLmV/aXFmryr9jnf/EbOsayaIKhvWqmL9yJd+ZxNGFwTTURwAAAABJRU5ErkJggg=="
      }
    },
    {
      "id": "equation",
      "operation": "math.discover_equation",
      "inputs": {
        "X": [[-2], [-1.5], [-1], [-0.5], [0], [0.5], [1], [1.5], [2], [2.5]],
        "y": [6, 4.25, 3, 2.25, 2, 2.25, 3, 4.25, 6, 8.25],
        "niterations": 15,
        "random_state": 0
      }
    },
    {
      "id": "timetable",
      "operation": "scheduling.school_timetable",
      "inputs": {
        "timeslots": [
          {
            "id": "mon-1",
            "day_of_week": "MONDAY",
            "start_time": "08:30",
            "end_time": "09:30"
          },
          {
            "id": "mon-2",
            "day_of_week": "MONDAY",
            "start_time": "09:30",
            "end_time": "10:30"
          }
        ],
        "rooms": [{"id": "a", "name": "Room A"}, {"id": "b", "name": "Room B"}],
        "lessons": [
          {
            "id": "math-9",
            "subject": "Math",
            "teacher": "A. Turing",
            "student_group": "9th"
          },
          {
            "id": "physics-9",
            "subject": "Physics",
            "teacher": "M. Curie",
            "student_group": "9th"
          },
          {
            "id": "chemistry-10",
            "subject": "Chemistry",
            "teacher": "M. Curie",
            "student_group": "10th"
          },
          {
            "id": "history-10",
            "subject": "History",
            "teacher": "I. Jones",
            "student_group": "10th"
          }
        ],
        "time_limit_seconds": 5
      }
    },
    {
      "id": "physics",
      "operation": "physics.simulate_rigid_bodies",
      "inputs": {
        "bodies": [
          {
            "id": "ground",
            "type": "fixed",
            "position": [0, 0, 0],
            "shape": {"type": "cuboid", "half_extents": [10, 0.1, 10]}
          },
          {
            "id": "ball",
            "type": "dynamic",
            "position": [0, 5, 0],
            "shape": {"type": "ball", "radius": 0.5}
          }
        ],
        "steps": 240
      }
    }
  ]
}'
```

Response (outputs left out for brevity; each one matches the examples above):

```json
{
  "results": [
    {
      "id": "similarity",
      "operation": "text.similarity",
      "status": "ok",
      "duration_ms": 2.5
    },
    {
      "id": "closest",
      "operation": "text.rank_matches",
      "status": "ok",
      "duration_ms": 2.5
    },
    {
      "id": "neighbors",
      "operation": "vectors.nearest_neighbors",
      "status": "ok",
      "duration_ms": 3.3
    },
    {
      "id": "prediction",
      "operation": "tabular.train_and_predict",
      "status": "ok",
      "duration_ms": 15.2
    },
    {
      "id": "optimization",
      "operation": "optimization.solve_convex",
      "status": "ok",
      "duration_ms": 2.5
    },
    {
      "id": "causal-effect",
      "operation": "causal.estimate_effect",
      "status": "ok",
      "duration_ms": 15.5
    },
    {
      "id": "edges",
      "operation": "image.detect_edges",
      "status": "ok",
      "duration_ms": 10.7
    },
    {
      "id": "ocr",
      "operation": "image.extract_text",
      "status": "ok",
      "duration_ms": 506.1
    },
    {
      "id": "equation",
      "operation": "math.discover_equation",
      "status": "ok",
      "duration_ms": 468.9
    },
    {
      "id": "timetable",
      "operation": "scheduling.school_timetable",
      "status": "ok",
      "duration_ms": 35.7
    },
    {
      "id": "physics",
      "operation": "physics.simulate_rigid_bodies",
      "status": "ok",
      "duration_ms": 4.1
    }
  ]
}
```

## From code

### Python

Uses the [`requests`](https://pypi.org/project/requests/) package (`pip install requests`).

```python
import os
import requests

response = requests.post(
    "https://vendor-production-41cd558f.up.railway.app/v1/execute",
    headers={"X-API-Key": os.environ["COGNEX_API_KEY"]},
    json={"tasks": [
        {"id": "1", "operation": "text.similarity", "inputs": {"a": "Drift Protein", "b": "Drift Proteins"}},
    ]},
    timeout=300,
)
if response.status_code == 402:
    raise SystemExit("Not enough credits: " + response.json()["message"])
response.raise_for_status()
for result in response.json()["results"]:
    if result["status"] == "ok":
        print(result["id"], result["output"])
    else:
        print(result["id"], "failed:", result["error_type"], result["error"])
```

### JavaScript (Node.js 18 or later, server-side)

```javascript
const response = await fetch("https://vendor-production-41cd558f.up.railway.app/v1/execute", {
  method: "POST",
  headers: { "Content-Type": "application/json", "X-API-Key": process.env.COGNEX_API_KEY },
  body: JSON.stringify({
    tasks: [
      { id: "1", operation: "text.similarity", inputs: { a: "Drift Protein", b: "Drift Proteins" } },
    ],
  }),
});
if (response.status === 402) throw new Error("Not enough credits: " + (await response.json()).message);
if (!response.ok) throw new Error(`HTTP ${response.status}: ${await response.text()}`);
for (const result of (await response.json()).results) {
  if (result.status === "ok") console.log(result.id, result.output);
  else console.log(result.id, "failed:", result.error_type, result.error);
}
```

Save it as `cognex.mjs` and run `node cognex.mjs`.

### PowerShell

```powershell
$body = @{ tasks = @(
    @{ id = "1"; operation = "text.similarity"; inputs = @{ a = "Drift Protein"; b = "Drift Proteins" } }
) } | ConvertTo-Json -Depth 10
$response = Invoke-RestMethod -Method Post -Uri "https://vendor-production-41cd558f.up.railway.app/v1/execute" `
    -Headers @{ "X-API-Key" = $env:COGNEX_API_KEY } -ContentType "application/json" -Body $body
$response.results | ConvertTo-Json -Depth 10
```

## Open-source acknowledgements

Cognex is built with open-source software. See our [Open-source acknowledgements](open-source-acknowledgements) page for the projects we use and their licenses. The same list is available as JSON from `GET /v1/open-source`.
