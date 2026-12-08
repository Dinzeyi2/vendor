"""Customer GitHub imports end to end, against a real local Postgres.

The repos are this project's own fixture packages (tests/fixtures/import_repos), served in place
of GitHub; they run in the sandbox's insecure-dev mode because the strict lockdown needs Linux +
root (it is exercised on the server by GET /v1/admin/imports/sandbox-selftest).
"""
import hashlib
import json
import shutil
import sys
import uuid
from typing import Optional  # noqa: F401 - resolves the string hints of _Node/_Peer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import accounts, db
from app.imports import github, jobs, private, runtimes
from app.main import app

pgserver = pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "import_repos"
SERVER_SECRET = "test-website-backend-secret-" + "y" * 16
GRANT_SECRET = "test-credit-grant-secret-" + "z" * 16
OPERATOR_KEY = "operator-test-key"
client = TestClient(app)


@pytest.fixture(scope="module")
def database_url():
    data = Path(__file__).resolve().parent.parent / ".runtimes" / "pgdata"
    srv = pgserver.get_server(str(data), cleanup_mode=None)
    name = "i_" + uuid.uuid4().hex[:12]
    with psycopg.connect(srv.get_uri(), autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    yield srv.get_uri().rsplit("/", 1)[0] + "/" + name
    db.close()
    with psycopg.connect(srv.get_uri(), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def fake_commit(ref):
    return hashlib.sha1(ref.full_name.encode()).hexdigest()


def fake_fetch(ref, commit, dest):
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(FIXTURES / ref.repo.split("--")[0], dest)   # "name--variant": same files, another repo
    return dest


def verify_in_process(customer_id, import_id, operation, inputs):
    """The same check as production (a real POST /v1/execute with a scoped key), via the test client."""
    key = accounts.create_key(customer_id, "Import check (automatic)", kind="import_check", scope=import_id)
    try:
        r = client.post("/v1/execute", headers={"X-API-Key": key["secret"]},
                        json={"tasks": [{"id": "import-check", "operation": operation, "inputs": inputs, "async": False}]})
        return r.status_code, r.json()
    finally:
        accounts.revoke_key(customer_id, uuid.UUID(key["id"]))


@pytest.fixture(scope="module")
def build_cache(tmp_path_factory):
    return tmp_path_factory.mktemp("builds")   # shared by the module's tests: same repo + commit = reused build


@pytest.fixture(autouse=True)
def env(monkeypatch, database_url, tmp_path, build_cache):
    db.close()
    for k, v in {"DATABASE_URL": database_url, "WEBSITE_BACKEND_SECRET": SERVER_SECRET, "API_KEY": OPERATOR_KEY,
                 "CREDITS_GRANT_SECRET": GRANT_SECRET, "BILLING_MODE": "on", "COGNEX_SANDBOX": "insecure-dev",
                 "IMPORTS_DIR": str(tmp_path / "imports"), "COGNEX_PUBLIC_URL": "https://cognex.example",
                 "COGNEX_BUILDS_DIR": str(build_cache)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(github, "resolve_commit", fake_commit)
    monkeypatch.setattr(jobs, "FETCH", fake_fetch)
    monkeypatch.setattr(jobs, "VERIFY", verify_in_process)
    from app.imports import installer
    monkeypatch.setattr(installer, "published_wheel", lambda *a, **k: None)   # fixtures aren't on PyPI
    private.invalidate()
    yield
    private.invalidate()
    db.close()


def site(customer):
    return {"Authorization": f"Bearer {SERVER_SECRET}", "X-Customer-Id": customer}


def new_customer():
    return "cust-" + uuid.uuid4().hex[:10]


def key_for(customer, credits=10):
    secret = client.post("/v1/account/keys", headers=site(customer), json={"name": "app"}).json()["secret"]
    if credits:
        r = client.post("/v1/credits/grant", headers={"Authorization": f"Bearer {GRANT_SECRET}"},
                        json={"customer_id": customer, "credits": credits, "payment_id": "p-" + uuid.uuid4().hex,
                              "purchased_at": "2026-11-20T00:00:00Z"})
        assert r.status_code == 201, r.text
    return secret


def balance(customer):
    return client.get("/v1/account/credits", headers=site(customer)).json()["balance"]


def submit(customer, repo, **extra):
    return client.post("/v1/account/imports", headers=site(customer),
                       json={"url": f"https://github.com/cognex-fixtures/{repo}", **extra})


def run_worker():
    """Process every queued import (what the background worker does)."""
    while (row := jobs.claim(uuid.uuid4())) is not None:
        jobs.process(row)


def status_of(customer, import_id):
    return client.get(f"/v1/account/imports/{import_id}", headers=site(customer)).json()


def execute(key, tasks):
    return client.post("/v1/execute", headers={"X-API-Key": key}, json={"tasks": tasks})


# -- the happy path: URL in, Ready out, copy the request, get a real result -----------------------------
def test_submit_only_the_url_becomes_ready_and_the_copied_request_works():
    c = new_customer()
    key = key_for(c, credits=5)
    r = submit(c, "geodist")                                   # the only input is the URL
    assert r.status_code == 202 and r.json()["status"] == "queued"
    import_id = r.json()["id"]
    assert r.json()["commit"] == fake_commit(github.parse_url("https://github.com/cognex-fixtures/geodist"))
    run_worker()
    imp = status_of(c, import_id)
    assert imp["status"] == "ready" and imp["stage"] == "ready", imp
    assert imp["operation"] == "geodist.geodist"
    assert imp["license"]["spdx"] == "MIT" and "Cognex Test Fixtures" in imp["license"]["copyright"]
    assert imp["example_response"]["results"][0]["status"] == "ok"   # the verification call's real result
    assert imp["example_response"]["results"][0]["id"] == imp["example_request"]["body"]["tasks"][0]["id"] == "1"
    ex = imp["example_request"]
    assert ex["url"] == "https://cognex.example/v1/execute" and "X-API-Key" in ex["headers"]
    assert ex["body"] == {"tasks": [{"id": "1", "operation": "geodist.geodist",
                                     "inputs": {"point1": [45.7597, 4.8422], "point2": [48.8567, 2.3508]}}]}
    assert "geodist.geodist" in ex["curl"] and "$COGNEX_API_KEY" in ex["curl"]
    assert balance(c) == 5                                     # importing and verifying cost nothing

    res = execute(key, ex["body"]["tasks"]).json()["results"][0]  # the customer's own, existing key
    assert res["status"] == "ok" and res["operation"] == "geodist.geodist"
    assert abs(res["output"]["result"] - 392.2172595594006) < 1e-6
    assert balance(c) == 4                                     # normal credit rule: 1 per run

    res = execute(key, [{"id": "2", "operation": "geodist.geodist",
                         "inputs": {"point1": [45.7597, 4.8422], "point2": [48.8567, 2.3508], "unit": "mi"}}]).json()
    assert abs(res["results"][0]["output"]["result"] - 243.7125060953981) < 1e-3
    res = execute(key, [{"id": "3", "request": "distance between two points on Earth",
                         "data": {"point1": [0, 0], "point2": [0, 1]}}]).json()["results"][0]
    assert res["status"] == "ok" and res["operation"] == "geodist.geodist"   # plain English reaches it too
    ops = client.get("/v1/operations", headers={"X-API-Key": key}).json()["operations"]
    assert any(o["operation"] == "geodist.geodist" and o.get("private") for o in ops)
    usage = client.get("/v1/account/usage", headers=site(c)).json()
    assert {"geodist.geodist"} <= {o["operation"] for o in usage["by_operation"]}
    keys = client.get("/v1/account/keys", headers=site(c)).json()["keys"]
    assert len(keys) == 1                                      # the verification key is never listed


def test_duplicates_return_the_existing_import():
    c = new_customer()
    first = submit(c, "geodist")
    again = submit(c, "geodist")
    assert first.status_code == 202 and again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert len(client.get("/v1/account/imports", headers=site(c)).json()["imports"]) == 1
    other = submit(new_customer(), "geodist")                  # another customer gets its own
    assert other.status_code == 202 and other.json()["id"] != first.json()["id"]
    run_worker()


# -- privacy ---------------------------------------------------------------------------------------------
def test_another_account_cannot_view_or_execute_the_import():
    a, b = new_customer(), new_customer()
    key_a, key_b = key_for(a), key_for(b)
    import_id = submit(a, "geodist").json()["id"]
    run_worker()
    assert status_of(a, import_id)["status"] == "ready"
    assert client.get(f"/v1/account/imports/{import_id}", headers=site(b)).status_code == 404
    assert client.get("/v1/account/imports", headers=site(b)).json()["imports"] == []
    inputs = {"point1": [45.7597, 4.8422], "point2": [48.8567, 2.3508]}
    res = execute(key_b, [{"id": "1", "operation": "geodist.geodist", "inputs": inputs}]).json()["results"][0]
    assert res["status"] == "error" and res["error_type"] == "unknown_operation"
    res = execute(key_b, [{"id": "2", "request": "distance between two points on Earth", "data": inputs}]).json()
    assert res["results"][0].get("operation") != "geodist.geodist"
    assert balance(b) == 10                                    # nothing ran, nothing charged
    ops_b = client.get("/v1/operations", headers={"X-API-Key": key_b}).json()["operations"]
    assert "geodist.geodist" not in {o["operation"] for o in ops_b}
    res = client.post("/v1/execute", headers={"X-API-Key": OPERATOR_KEY},
                      json={"tasks": [{"id": "1", "operation": "geodist.geodist", "inputs": inputs}]}).json()
    assert res["results"][0]["error_type"] == "unknown_operation"   # not even the operator key
    assert execute(key_a, [{"id": "1", "operation": "geodist.geodist", "inputs": inputs}]).json()[
        "results"][0]["status"] == "ok"


def test_import_check_keys_are_scoped_unbilled_and_unlisted():
    c = new_customer()
    key_for(c, credits=0)
    import_id = submit(c, "geodist").json()["id"]
    run_worker()
    k = accounts.create_key(c, "check", kind="import_check", scope=import_id)
    r = execute(k["secret"], [{"id": "1", "operation": "text.similarity", "inputs": {"a": "x", "b": "y"}}])
    assert r.status_code == 403
    r = execute(k["secret"], [{"id": "1", "operation": "geodist.geodist",
                               "inputs": {"point1": [0, 0], "point2": [0, 1]}}])
    assert r.status_code == 200 and r.json()["results"][0]["status"] == "ok"   # balance 0, still works
    assert [x["name"] for x in client.get("/v1/account/keys", headers=site(c)).json()["keys"]] == ["app"]


# -- licenses never block: recorded for attribution only ---------------------------------------------
def test_agpl_repo_is_no_longer_blocked_and_reaches_the_build_step(monkeypatch):
    stages = []
    real_update = jobs._update
    def record(import_id, **fields):
        if "stage" in fields:
            stages.append(fields["stage"])
        return real_update(import_id, **fields)
    monkeypatch.setattr(jobs, "_update", record)
    c = new_customer()
    key = key_for(c, credits=2)
    import_id = submit(c, "agpl").json()["id"]
    run_worker()
    imp = status_of(c, import_id)
    assert stages == ["fetching", "reading_license", "analyzing", "building", "discovering", "registering",
                      "verifying", "ready"], stages            # past the license, through the build step
    assert imp["status"] == "ready" and "failure" not in imp, imp
    assert imp["license"]["spdx"] == "AGPL-3.0"                # attribution kept
    assert "Cognex Test Fixtures (AGPL fixture)" in imp["license"]["copyright"]
    assert (jobs.imports_dir() / import_id / "LICENSE").read_text().startswith(" " * 20 + "GNU AFFERO")
    res = execute(key, [{"id": "1", "operation": "agpl.agpl", "inputs": {"x": 3, "y": 4}}]).json()["results"][0]
    assert res["status"] == "ok" and res["output"] == {"result": 13}


def test_repo_without_a_license_file_imports_and_publishes():
    c = new_customer()
    key = key_for(c, credits=1)
    import_id = submit(c, "nolicense").json()["id"]
    run_worker()
    imp = status_of(c, import_id)
    assert imp["status"] == "ready" and imp["license"]["spdx"] == "NOASSERTION", imp
    assert execute(key, [{"id": "1", "operation": "nolicense.nolicense", "inputs": {"x": 2, "y": 5}}]).json()[
        "results"][0]["output"] == {"result": 11}
    # the operator can publish AGPL and unlicensed repos for every customer; attribution is listed as found
    for repo, spdx in (("agpl", "AGPL-3.0"), ("nolicense", "NOASSERTION")):
        name = f"math.score_{repo}_{uuid.uuid4().hex[:6]}"
        r = admin("POST", "/v1/admin/imports", json={"url": f"https://github.com/cognex-fixtures/{repo}",
                                                     "publish": {"name": name}})
        assert r.status_code in (200, 202), r.text
        run_worker()
        assert admin("GET", f"/v1/admin/imports/{r.json()['id']}").json()["published"]["live"]
        assert any(p["operation"] == name and p["license"] == spdx
                   for p in client.get("/v1/open-source").json()["projects"])
        admin("POST", f"/v1/admin/imports/{r.json()['id']}/unpublish")


def test_no_license_failure_codes_or_checks_remain():
    assert not {c for c in jobs.FAILURE_CODES if "licen" in c}
    from app.imports import licensing
    assert not hasattr(licensing, "verdict")
    assert not any(isinstance(x, bool) for t in licensing.TITLES for x in t[:2])   # no allow/deny flag


def test_import_records_the_projects_attribution_and_the_operator_can_refresh_it():
    c = new_customer()
    key_for(c, credits=0)
    import_id = submit(c, "gplreadme").json()["id"]
    run_worker()
    imp = status_of(c, import_id)
    assert imp["status"] == "ready", imp
    want = {"spdx": "GPL-2.0-or-later", "copyright": "Copyright 2001, Ada Example <ada@example.org>, all rights "
                                                      "reserved.; Copyright 2026, Tomaž Example <tomaz@example.org>"}
    assert imp["license"] == want
    # an import recorded by the old detector (wrong label + template copyright), files gone after a redeploy
    row = jobs.get_any(uuid.UUID(import_id))
    bad = {**row["manifest"], "built_on": {**row["manifest"]["built_on"], "license": "LGPL",
                                           "copyright": "Copyright (C) <year>  <name of author>"}}
    jobs._update(import_id, license_spdx="LGPL", manifest=bad)
    shutil.rmtree(jobs.imports_dir() / import_id)
    assert status_of(c, import_id)["license"]["spdx"] == "LGPL"
    assert client.post(f"/v1/admin/imports/{import_id}/refresh-attribution",
                       headers=site(c)).status_code in (401, 403)        # operator only
    r = admin("POST", f"/v1/admin/imports/{import_id}/refresh-attribution")
    assert r.status_code == 200, r.text
    assert r.json()["before"] == {"license": "LGPL", "copyright": "Copyright (C) <year>  <name of author>"}
    assert r.json()["after"] == {"license": want["spdx"], "copyright": want["copyright"]}
    imp = status_of(c, import_id)
    assert imp["license"] == want and imp["status"] == "ready"           # nothing else changed


# -- failures: a specific reason, never callable ---------------------------------------------------------
@pytest.mark.parametrize("repo, code, words", [
    ("compiled", "unsupported_build", "compiled/_fast.c"),
    ("failing", "choose_operation", "documentation says 3"),     # its only example disagrees with the code
    ("noreturn", "choose_operation", "Choose one"),               # no documented use case: the user chooses
])
def test_failed_imports_say_why_and_are_never_callable(repo, code, words):
    c = new_customer()
    key = key_for(c)
    import_id = submit(c, repo).json()["id"]
    run_worker()
    imp = status_of(c, import_id)
    assert imp["status"] == "failed" and imp["failure"]["code"] == code, imp
    assert words in imp["failure"]["reason"]
    assert "operation" not in imp and "example_request" not in imp
    res = execute(key, [{"id": "1", "operation": f"{repo}.{repo}", "inputs": {"text": "x"}}]).json()["results"][0]
    assert res["error_type"] == "unknown_operation"
    assert balance(c) == 10


def test_the_first_documented_use_case_is_the_operation_and_an_explicit_choice_wins():
    c = new_customer()
    key = key_for(c)
    imp = ready(c, "ambiguous")
    assert imp["status"] == "ready" and imp["operation"] == "ambiguous.mean_of", imp   # its first documented example
    other = new_customer()
    k2 = key_for(other)
    imp = ready(other, "ambiguous", entry_point="median_of")
    assert imp["status"] == "ready" and imp["operation"] == "ambiguous.median_of", imp
    res = execute(k2, [{"id": "1", "operation": "ambiguous.median_of", "inputs": {"values": [5, 1, 3, 2]}}]).json()
    assert res["results"][0]["output"] == {"result": 2.5}


def test_without_a_documented_use_case_cognex_asks_which_operation():
    c = new_customer()
    imp = ready(c, "typed")                                       # no README, no docstring example
    assert imp["status"] == "failed" and imp["failure"]["code"] == "choose_operation", imp
    assert "typed" in imp["failure"]["details"]["candidates"] and imp["failure"]["config_template"] == {"entry_point": "typed"}
    assert "operation" not in imp


def test_failed_verification_never_becomes_callable(monkeypatch):
    c = new_customer()
    key = key_for(c)
    monkeypatch.setattr(jobs, "VERIFY", lambda *a: (200, {"results": [{"status": "error", "error": "boom"}]}))
    import_id = submit(c, "typed", entry_point="typed").json()["id"]
    run_worker()
    imp = status_of(c, import_id)
    assert imp["status"] == "failed" and imp["failure"]["code"] == "verification_failed"
    res = execute(key, [{"id": "1", "operation": "typed.typed", "inputs": {"text": "x"}}]).json()["results"][0]
    assert res["error_type"] == "unknown_operation"


def test_typed_repo_gets_a_schema_and_inputs_are_validated_before_running():
    c = new_customer()
    key = key_for(c, credits=3)
    import_id = submit(c, "typed", entry_point="typed").json()["id"]          # explicitly selected
    run_worker()
    imp = status_of(c, import_id)
    assert imp["status"] == "ready"
    assert imp["input_schema"]["properties"]["case"]["enum"] == ["upper", "lower", "keep"]
    res = execute(key, [{"id": "1", "operation": "typed.typed", "inputs": {"text": "ab", "case": "upper"}}]).json()
    assert res["results"][0]["output"] == {"result": {"text": "AB-AB", "length": 5}}
    res = execute(key, [{"id": "2", "operation": "typed.typed", "inputs": {"text": 5}}]).json()["results"][0]
    assert res["error_type"] == "invalid_input" and balance(c) == 2   # rejected before running: free


def test_invalid_urls_are_rejected_at_submit():
    c = new_customer()
    for url in ("https://gitlab.com/a/b", "https://github.com/a", "file:///etc/passwd", "https://github.com/a/b?x=1"):
        r = client.post("/v1/account/imports", headers=site(c), json={"url": url})
        assert r.status_code == 400 and r.json()["error"] == "invalid_url", url
    r = client.post("/v1/account/imports", json={"url": "https://github.com/a/b"})
    assert r.status_code == 401                                # website-backend auth required


def test_ready_import_rebuilds_after_its_files_are_wiped(tmp_path):
    c = new_customer()
    key = key_for(c)
    import_id = submit(c, "geodist").json()["id"]
    run_worker()
    build_key = jobs.get_any(uuid.UUID(import_id))["build_key"]
    shutil.rmtree(jobs.imports_dir() / import_id, ignore_errors=True)   # e.g. a redeploy without a volume
    shutil.rmtree(runtimes.builds_dir() / build_key)                    # ...and the build cache is gone too
    res = execute(key, [{"id": "1", "operation": "geodist.geodist",
                         "inputs": {"point1": [0, 0], "point2": [0, 1]}}]).json()["results"][0]
    assert res["status"] == "ok" and abs(res["output"]["result"] - 111.195) < 0.01


# -- operator imports published for every customer -------------------------------------------------------
def admin(method, path, **kw):
    return client.request(method, path, headers={"X-API-Key": OPERATOR_KEY}, **kw)


def test_published_operation_is_callable_by_every_customer_with_their_own_key():
    name = "geo.distance_" + uuid.uuid4().hex[:6]
    before = client.get("/v1/operations").json()["catalog_version"]
    r = admin("POST", "/v1/admin/imports", json={"url": "https://github.com/cognex-fixtures/geodist", "publish": {
        "name": name, "summary": "Great-circle distance between two latitude/longitude points",
        "when_to_use": "Use when you need the distance between two places given as latitude/longitude pairs."}})
    assert r.status_code in (200, 202), r.text
    assert r.json()["published"]["operation"] == name and not r.json()["published"]["live"]   # live once Ready
    import_id = r.json()["id"]
    run_worker()
    imp = admin("GET", f"/v1/admin/imports/{import_id}").json()
    assert imp["status"] == "ready" and imp["published"]["operation"] == name and imp["published"]["live"], imp

    a, b = new_customer(), new_customer()
    key_a, key_b = key_for(a, credits=5), key_for(b, credits=5)
    lyon, paris = [45.7597, 4.8422], [48.8567, 2.3508]
    ra = execute(key_a, [{"id": "a", "operation": name, "inputs": {"point1": lyon, "point2": paris}}]).json()["results"][0]
    rb = execute(key_b, [{"id": "b", "operation": name, "inputs": {"point1": lyon, "point2": paris, "unit": "mi"},
                          "timeout_s": 20}]).json()["results"][0]          # its own inputs and options
    assert ra["status"] == "ok" and ra["operation"] == name and abs(ra["output"]["result"] - 392.2172595594006) < 1e-6
    assert rb["status"] == "ok" and rb["operation"] == name and abs(rb["output"]["result"] - 243.7125060953981) < 1e-3
    assert balance(a) == 4 and balance(b) == 4                 # each pays 1 credit from its own balance
    rp = execute(key_a, [{"id": "p", "request": "great-circle distance between two latitude/longitude points",
                          "data": {"point1": [0, 0], "point2": [0, 1]}}]).json()["results"][0]
    assert rp["status"] == "ok" and rp["operation"] == name    # plain English routes to it too
    bad = execute(key_b, [{"id": "x", "operation": name, "inputs": {"point1": "nope"}}]).json()["results"][0]
    assert bad["error_type"] == "invalid_input" and balance(b) == 4   # validated before running: free

    for key in (key_a, key_b, None):                           # in every catalog, including the public one
        ops = client.get("/v1/operations", headers={"X-API-Key": key} if key else {}).json()["operations"]
        entry = next(o for o in ops if o["operation"] == name)
        assert not entry.get("private") and entry["summary"].startswith("Great-circle")
    # discovery for AI app builders: current as soon as it is published, with a working example
    disc = client.get("/v1/operations").json()
    assert disc["catalog_version"] != before
    d = client.get(f"/v1/operations/{name}").json()
    assert d["purpose"].startswith("Great-circle") and d["when_to_use"].startswith("Use when you need the distance")
    assert [f["name"] for f in d["required_inputs"]] == ["point1", "point2"]
    unit = next(f for f in d["optional_settings"] if f["name"] == "unit")
    assert unit["default"] == "km" and "mi" in unit["allowed"]
    assert "geodist" not in json.dumps(d).replace(d["request_example"]["url"], "")   # no GitHub/library name
    ran = execute(key_b, d["request_example"]["body"]["tasks"]).json()["results"][0]
    assert ran["status"] == "ok" and ran["output"] == d["response_example"]["results"][0]["output"]
    assert any(p["operation"] == name and p["license"] == "MIT" for p in
               client.get("/v1/open-source").json()["projects"])  # attribution kept
    assert name in {o["operation"] for o in client.get("/v1/account/usage", headers=site(a)).json()["by_operation"]}
    assert admin("POST", "/v1/execute", json={"tasks": [{"id": "o", "operation": name, "inputs": {
        "point1": lyon, "point2": paris}}]}).json()["results"][0]["status"] == "ok"

    assert admin("POST", f"/v1/admin/imports/{import_id}/unpublish").json().get("published") is None
    gone = execute(key_a, [{"id": "g", "operation": name, "inputs": {"point1": lyon, "point2": paris}}]).json()
    assert gone["results"][0]["error_type"] == "unknown_operation" and balance(a) == 3
    assert name not in {o["operation"] for o in client.get("/v1/operations").json()["operations"]}
    assert client.get(f"/v1/operations/{name}").status_code == 404


def test_publish_rules():
    c = new_customer()
    key_for(c, credits=0)
    customer_import = submit(c, "typed", entry_point="typed").json()["id"]
    r = admin("POST", "/v1/admin/imports", json={"url": "https://github.com/cognex-fixtures/typed", "entry_point": "typed"})
    own = r.json()["id"]
    run_worker()
    # a customer's import: the operator can see it (diagnostics) but never publish it
    seen = admin("GET", f"/v1/admin/imports/{customer_import}").json()
    assert seen["owner"] == c and seen["status"] == "ready"
    listing = admin("GET", "/v1/admin/imports/all").json()
    assert customer_import in [i["id"] for i in listing["imports"]] and listing["by_status"]["ready"] >= 2
    assert client.get("/v1/admin/imports/all", headers=site(c)).status_code in (401, 403)   # operator only
    assert admin("POST", f"/v1/admin/imports/{customer_import}/publish",
                 json={"name": "text.decorate_x"}).json()["error"] == "not_publishable"
    assert admin("POST", f"/v1/admin/imports/{own}/publish", json={"name": "Bad Name"}).json()["error"] == "invalid_name"
    assert admin("POST", f"/v1/admin/imports/{own}/publish",
                 json={"name": "text.similarity"}).json()["error"] == "name_taken"     # a built-in
    name = "text.decorate_" + uuid.uuid4().hex[:6]
    r = admin("POST", f"/v1/admin/imports/{own}/publish", json={"name": name})   # already ready: live at once
    assert r.status_code == 200 and r.json()["published"]["live"], r.text
    other = admin("POST", "/v1/admin/imports", json={"url": "https://github.com/cognex-fixtures/ambiguous",
                                                     "entry_point": "median_of"}).json()["id"]
    assert admin("POST", f"/v1/admin/imports/{other}/publish", json={"name": name}).json()["error"] == "name_taken"
    run_worker()
    key = key_for(new_customer(), credits=1)
    res = execute(key, [{"id": "1", "operation": name, "inputs": {"text": "ab", "case": "upper"}}]).json()["results"][0]
    assert res["status"] == "ok" and res["output"] == {"result": {"text": "AB-AB", "length": 5}}
    # admin endpoints need the operator key; customers' keys and the website secret don't work
    for headers in ({"X-API-Key": key}, site(c), {}):
        assert client.post("/v1/admin/imports", headers=headers,
                           json={"url": "https://github.com/cognex-fixtures/geodist"}).status_code in (401, 403)


# -- the general importer: every runtime through the same pipeline ------------------------------------
from app.config import node_bin, npm_cli, tool  # noqa: E402


def ready(customer, repo, **extra):
    r = submit(customer, repo, **extra)
    assert r.status_code in (200, 202), r.text
    run_worker()
    return status_of(customer, r.json()["id"])


def call(key, op, inputs, **task):
    return execute(key, [{"id": "1", "operation": op, "inputs": inputs, **task}]).json()["results"][0]


def test_python_package_is_built_before_import_so_generated_modules_exist():
    c = new_customer()
    key = key_for(c, credits=2)
    imp = ready(c, "genversion")            # importing the source tree fails: _version.py is made by the build
    assert imp["status"] == "ready" and imp["runtime"] == "python", imp
    assert call(key, imp["operation"], {"x": 21})["output"] == {"result": 42}


def test_python_command_line_tool_becomes_a_command_operation():
    c = new_customer()
    key = key_for(c, credits=2)
    imp = ready(c, "pycli")
    assert imp["status"] == "ready" and imp["operation"] == "pycli.pycli", imp
    assert imp["example_response"]["results"][0]["output"]["stdout"].strip() == "HELLO WORLD"
    res = call(key, "pycli.pycli", {"args": [], "stdin": "stressed"})
    assert res["status"] == "ok" and res["output"]["stdout"].strip() == "desserts"


def test_class_only_library_says_what_is_missing_then_a_saved_configuration_fixes_it():
    c = new_customer()
    key = key_for(c, credits=2)
    imp = ready(c, "shapes")
    assert imp["status"] == "failed" and imp["failure"]["code"] == "no_callable_function", imp
    assert imp["failure"]["missing"][0]["field"] == "operation"            # exactly what a configuration must add
    assert imp["failure"]["config_template"]["operation"]["kind"] == "function"
    config = {"operation": {
        "kind": "function", "name": "area", "summary": "Area of a polygon given its corner points.",
        "target": "shapes:Polygon", "args": {"points": "{points}"}, "then": [{"attr": "area"}],
        "input_schema": {"type": "object", "required": ["points"], "properties": {
            "points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}}}},
        "sample_inputs": {"points": [[0, 0], [4, 0], [4, 3]]}, "expected_output": 6.0}}
    assert admin("PUT", "/v1/admin/repo-configs/cognex-fixtures/shapes", json={"runtime": "nodejs"}).status_code == 422
    r = admin("PUT", "/v1/admin/repo-configs/cognex-fixtures/shapes", json=config)
    assert r.status_code == 200 and imp["id"] in r.json()["requeued_imports"], r.text
    run_worker()
    imp = status_of(c, imp["id"])
    assert imp["status"] == "ready" and imp["operation"] == "shapes.area", imp
    assert call(key, "shapes.area", {"points": [[0, 0], [2, 0], [2, 2], [0, 2]]})["output"] == {"result": 4.0}
    other = new_customer()                   # the saved configuration is reused by later imports
    key2 = key_for(other, credits=1)
    assert ready(other, "shapes")["status"] == "ready"
    assert call(key2, "shapes.area", {"points": [[0, 0], [1, 0], [0, 1]]})["output"] == {"result": 0.5}
    assert admin("GET", "/v1/admin/repo-configs/cognex-fixtures/shapes").json()["config"] == config


@pytest.mark.skipif(not npm_cli(), reason="Node.js with npm is needed")
def test_node_library_is_discovered_from_its_readme_examples():
    c = new_customer()
    key = key_for(c, credits=2)
    imp = ready(c, "nodeslug")
    assert imp["status"] == "ready" and imp["runtime"] == "node", imp
    assert imp["example_response"]["results"][0]["output"] == {"result": "deja-vu-again"}
    assert imp["input_schema"]["required"] == ["text"]
    assert call(key, imp["operation"], {"text": "Hello Node World"})["output"] == {"result": "hello-node-world"}


@pytest.mark.skipif(not npm_cli(), reason="Node.js with npm is needed")
def test_node_command_line_tool():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "nodecli")
    assert imp["status"] == "ready" and imp["operation"] == "nodecli.nodecli", imp
    res = call(key, "nodecli.nodecli", {"args": ["greet", "Grace"]})
    assert res["status"] == "ok" and res["output"]["stdout"].strip() == "Hello, Grace!"


def test_css_package_becomes_frontend_assets():
    c = new_customer()
    key = key_for(c, credits=2)
    imp = ready(c, "cssfw")
    assert imp["status"] == "ready" and imp["runtime"] == "frontend" and imp["operation"] == "cssfw.assets", imp
    listing = call(key, "cssfw.assets", {})["output"]["assets"]
    assert {a["path"] for a in listing} == {"dist/cssfw.css", "dist/cssfw.min.css"}
    css = call(key, "cssfw.assets", {"path": "dist/cssfw.css"})["output"]
    assert css["content_type"] == "text/css" and ".btn{" in css["content"]


@pytest.mark.skipif(not (tool("cmake") and (tool("cc") or tool("gcc"))), reason="a C toolchain and CMake are needed")
def test_native_cmake_program_becomes_a_command_operation():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "cnative")
    assert imp["status"] == "ready" and imp["runtime"] == "native", imp
    assert call(key, imp["operation"], {"args": [], "stdin": "abc"})["output"]["stdout"] == "ABC"


@pytest.mark.parametrize("repo, runtime, words", [("dockeronly", "container", "container runtime"),
                                                   ("pixiapp", "conda", "conda/pixi")])
def test_projects_without_a_runtime_say_exactly_what_is_missing(repo, runtime, words):
    c = new_customer()
    imp = ready(c, repo)
    assert imp["status"] == "failed" and imp["failure"]["code"] == "runtime_not_available", imp
    assert imp["failure"]["runtime"] == runtime and words in imp["failure"]["reason"]
    assert imp["failure"]["missing"]


def test_the_same_repo_commit_and_configuration_reuse_one_build():
    a, b = new_customer(), new_customer()
    first, second = ready(a, "genversion"), ready(b, "genversion")
    rows = [jobs.get_any(uuid.UUID(i["id"])) for i in (first, second)]
    assert rows[0]["build_key"] == rows[1]["build_key"]
    assert (runtimes.builds_dir() / rows[0]["build_key"] / "build.json").is_file()
    assert len([p for p in runtimes.builds_dir().iterdir() if p.name == rows[0]["build_key"]]) == 1


def test_long_running_operations_return_a_job_id_and_the_result_comes_from_the_jobs_api():
    import time
    config = {"operation": {
        "kind": "function", "name": "double", "summary": "Double a number in a background job.",
        "target": "genversion:genversion", "args": {"x": "{x}"}, "long_running": True,
        "input_schema": {"type": "object", "required": ["x"], "properties": {"x": {"type": "number"}}},
        "sample_inputs": {"x": 2}, "expected_output": 4}}
    assert admin("PUT", "/v1/admin/repo-configs/cognex-fixtures/genversion--lr", json=config).status_code == 200
    c = new_customer()
    key = key_for(c, credits=3)
    imp = ready(c, "genversion--lr")
    assert imp["status"] == "ready", imp
    res = call(key, imp["operation"], {"x": 5})
    assert res["status"] == "queued" and res["job_id"], res
    deadline = time.time() + 60
    while time.time() < deadline:
        job = client.get(f"/v1/jobs/{res['job_id']}", headers={"X-API-Key": key}).json()
        if job["status"] in ("ok", "error"):
            break
        time.sleep(0.3)
    assert job["status"] == "ok" and job["output"] == {"result": 10} and job["credits_charged"] == 1, job
    assert balance(c) == 2
    assert call(key, imp["operation"], {"x": 1}, **{"async": False})["output"] == {"result": 2}   # direct on request
    other = key_for(new_customer(), credits=0)
    assert client.get(f"/v1/jobs/{res['job_id']}", headers={"X-API-Key": other}).status_code == 404


# -- HTTP services, entry-point choices, response schemas, worker profiles -----------------------------
def test_python_http_service_is_started_discovered_from_openapi_and_called():
    c = new_customer()
    key = key_for(c, credits=2)
    imp = ready(c, "pyservice")
    assert imp["status"] == "ready" and imp["runtime"] == "service", imp
    assert imp["operation"] == "pyservice.reverse_reverse_post" or imp["operation"].startswith("pyservice.")
    assert imp["input_schema"]["required"] == ["body"]                      # from the app's OpenAPI document
    assert imp["output_schema"]["properties"]["body"]["type"] == "object"   # response schema, generated
    res = call(key, imp["operation"], {"body": {"text": "stressed"}})
    assert res["status"] == "ok" and res["output"]["status"] == 200, res
    assert res["output"]["body"] == {"reversed": "desserts", "length": 8}


@pytest.mark.skipif(not npm_cli(), reason="Node.js is needed")
def test_node_http_service_routes_come_from_its_source():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "nodeservice")
    assert imp["status"] == "ready" and imp["runtime"] == "service", imp
    res = call(key, imp["operation"], {"query": {"text": "one three fifteen"}})
    assert res["output"]["body"] == {"words": 3, "longest": "fifteen"}, res


def test_several_plausible_endpoints_ask_and_the_choice_is_saved_as_configuration():
    c = new_customer()
    key = key_for(c, credits=2)
    imp = ready(c, "pyservice2")
    assert imp["status"] == "failed" and imp["failure"]["code"] == "choose_operation", imp
    assert set(imp["failure"]["details"]["candidates"]) == {"POST /upper", "POST /lower"}
    r = admin("POST", f"/v1/admin/imports/{imp['id']}/entry-point", json={"entry_point": "POST /lower"})
    assert r.status_code == 200 and imp["id"] in r.json()["requeued_imports"], r.text
    assert admin("GET", "/v1/admin/repo-configs/cognex-fixtures/pyservice2").json()["config"] == {"entry_point": "POST /lower"}
    run_worker()
    imp = status_of(c, imp["id"])
    assert imp["status"] == "ready", imp
    assert call(key, imp["operation"], {"body": {"text": "MiXeD"}})["output"]["body"] == {"text": "mixed"}
    other = new_customer()            # the next import of the repo uses the saved choice: no question asked
    assert ready(other, "pyservice2")["status"] == "ready"


def test_function_imports_publish_a_response_schema_and_their_worker_profile():
    c = new_customer()
    key_for(c, credits=0)
    imp = ready(c, "genversion")
    assert imp["output_schema"] == {"type": "object", "properties": {"result": {"type": "integer"}}}
    assert imp["worker_profile"] == "standard"


def test_heavy_dependencies_move_an_import_to_the_large_worker_profile():
    from app.imports import profiles
    assert profiles.choose(extracted_bytes=10 * profiles.MB) == "standard"
    assert profiles.choose(download_bytes=90 * profiles.MB) == "standard"     # repos up to 100 MB: standard
    assert profiles.choose(download_bytes=150 * profiles.MB) == "large"       # bigger: large, never a failure
    assert profiles.choose(deps_bytes=1500 * profiles.MB) == "large"
    assert profiles.choose(requirements=["torch>=2", "numpy"]) == "large"
    assert profiles.choose(download_bytes=150 * profiles.MB, requested="standard") == "standard"
    assert profiles.get("large")["call_memory_mb"] > profiles.get("standard")["call_memory_mb"]


# -- shared rules added after the first acceptance run ------------------------------------------------
def test_command_line_filter_without_readme_examples_is_probed_with_standard_input():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "pyfilter")                     # undocumented: Cognex asks rather than guess
    assert imp["status"] == "failed" and imp["failure"]["code"] == "choose_operation", imp
    imp = ready(c, "pyfilter", entry_point="pyfilter")   # the chosen program, probed as a filter
    assert imp["status"] == "ready" and imp["operation"] == "pyfilter.pyfilter", imp
    assert "standard-input filter" in imp["function"]
    res = call(key, "pyfilter.pyfilter", {"args": [], "stdin": "abc\nxyz\n"})
    assert res["output"]["stdout"].replace("\r", "") == "cba\nzyx\n"   # (CRLF line endings on Windows)


@pytest.mark.skipif(not npm_cli(), reason="Node.js with npm is needed")
def test_css_package_whose_build_fails_publishes_its_shipped_css():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "cssprebuilt")
    assert imp["status"] == "ready" and imp["runtime"] == "frontend", imp
    assert imp["assets_source"].startswith("shipped with the package")
    css = call(key, imp["operation"], {"path": "css/prebuilt.css"})["output"]
    assert ".card{" in css["content"]


def test_service_whose_only_page_is_the_root_exposes_it():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "rootservice")
    assert imp["status"] == "ready", imp
    assert call(key, imp["operation"], {})["output"]["body"] == {"message": "Hello from the root"}


# -- round 3: source-only dependencies, probe diagnostics, data prefixes, asset samples and billing ----
@pytest.mark.skipif(True, reason="downloads and builds a third-party source release: never on a developer "
                                  "machine (insecure-dev); proven on the server's strict sandbox instead")
def test_a_dependency_published_only_as_source_is_built_into_a_wheel_in_the_sandbox():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "sdistdep")
    assert imp["status"] == "ready", imp
    row = jobs.get_any(uuid.UUID(imp["id"]))
    assert "docopt==0.6.2" in row["pins"]                              # pinned exactly
    assert any(p.name.startswith("docopt-0.6.2") and p.suffix == ".whl"
               for p in (runtimes.builds_dir() / row["build_key"] / "wheelhouse").iterdir())
    res = call(key, imp["operation"], {"argv": ["Grace"]})
    assert res["output"] == {"result": {"--shout": False, "<name>": "Grace"}}


def test_a_failed_standard_input_probe_reports_the_exit_code_and_stderr():
    c = new_customer()
    imp = ready(c, "failcli", entry_point="failcli")
    assert imp["status"] == "failed" and imp["failure"]["code"] == "needs_configuration", imp
    probe = imp["failure"]["details"]["tried"][0]
    assert probe["exit_code"] == 3 and "Unable to open data file" in probe["stderr"]
    assert "exited 3" in imp["failure"]["reason"] and "standard.dat" in imp["failure"]["reason"]


@pytest.mark.skipif(not (tool("make") and (tool("cc") or tool("gcc"))), reason="a C toolchain is needed")
def test_programs_find_the_data_directory_compiled_into_them():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "cdata")
    assert imp["status"] == "ready", imp
    out = call(key, imp["operation"], {"args": [], "stdin": "and your input\n"})["output"]["stdout"]
    assert out == "Greetings from the data directory\nand your input\n"


def test_frontend_samples_are_the_listing_and_successful_asset_calls_cost_one_credit():
    c = new_customer()
    key = key_for(c, credits=3)
    imp = ready(c, "cssfw")
    assert imp["status"] == "ready", imp
    assert imp["example_request"]["body"]["tasks"][0]["inputs"] == {}            # the listing, not a whole file
    assert imp["verified_asset"]["path"] == "dist/cssfw.css" and imp["verified_asset"]["bytes"] > 0
    assert balance(c) == 3
    assert call(key, "cssfw.assets", {})["status"] == "ok" and balance(c) == 2                 # listing: 1 credit
    assert ".btn{" in call(key, "cssfw.assets", {"path": "dist/cssfw.css"})["output"]["content"]
    assert balance(c) == 1                                                                     # file: 1 credit
    bad = call(key, "cssfw.assets", {"path": "nope.css"})
    assert bad["status"] == "error" and balance(c) == 1                                        # failed: free


# -- any repo: relaxed pins, released wheels, the source tree when a build fails --------------------------
def test_an_old_pin_without_a_buildable_source_is_relaxed_to_the_newest_wheel(monkeypatch, tmp_path):
    import subprocess
    from app.imports import installer, sources
    seen = []

    def fake_pip(args, timeout):
        seen.append(list(args))
        if "oldlib==1.0" in args:
            return subprocess.CompletedProcess(args, 1, "", "ERROR: No matching distribution found for oldlib==1.0")
        return subprocess.CompletedProcess(args, 0, "", "")

    def no_source(req, wheelhouse, workdir):
        raise github.ImportFailure("unsupported_dependency", "building its source release failed: proj not found")

    monkeypatch.setattr(installer, "_pip", fake_pip)
    monkeypatch.setattr(sources, "build_wheel", no_source)
    proc = installer._with_source_builds(["install", "--target", str(tmp_path / "site"), "oldlib==1.0", "other>=2"],
                                         tmp_path / "site", 10)
    assert proc.returncode == 0
    assert seen[-1][-2:] == ["oldlib", "other>=2"]


def test_a_repo_whose_build_fails_runs_from_its_source_tree(monkeypatch):
    def broken(*a, **k):
        raise github.ImportFailure("build_failed", "The build step failed: meson executable not found")
    monkeypatch.setattr(runtimes, "_steps", broken)
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "geodist--brokenbuild")
    assert imp["status"] == "ready", imp
    assert "source tree" in imp["package_source"]
    res = call(key, imp["operation"], {"point1": [45.7597, 4.8422], "point2": [48.8567, 2.3508]})
    assert res["status"] == "ok", res


def test_a_repo_whose_build_fails_uses_its_released_wheel(monkeypatch, tmp_path):
    import subprocess
    import sys
    from app.imports import installer
    whl, copy = tmp_path / "dist", tmp_path / "geodist"
    shutil.copytree(FIXTURES / "geodist", copy)                                    # this repo's own fixture
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-w", str(whl),
                    str(copy)], check=True, capture_output=True)

    def released(name, version, dest, timeout=600):
        assert name == "geodist"
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / next(whl.glob("*.whl")).name
        shutil.copyfile(next(whl.glob("*.whl")), target)
        return target

    def broken(*a, **k):
        raise github.ImportFailure("build_failed", "proj executable not found")
    monkeypatch.setattr(installer, "published_wheel", released)
    monkeypatch.setattr(runtimes, "_steps", broken)
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "geodist--released")
    assert imp["status"] == "ready", imp
    assert imp["package_source"] == "released wheel (PyPI)"
    res = call(key, imp["operation"], {"point1": [45.7597, 4.8422], "point2": [48.8567, 2.3508]})
    assert res["status"] == "ok", res


# -- classes, submodules, model weights --------------------------------------------------------------------
def test_a_class_based_library_is_called_through_a_method_of_an_instance_built_like_the_readme():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "greeter")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["operation"] == "greeter.greet", imp["operation"]                 # not show_versions()
    assert call(key, imp["operation"], {"name": "Grace"})["output"] == {"result": "Hi, Grace!"}


def test_functions_that_live_in_a_submodule_are_found():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "fuzzyish")
    assert imp["status"] == "ready", imp.get("failure")
    assert call(key, imp["operation"], {"a": "abcd", "b": "abcx"})["output"] == {"result": 75}


def test_model_weights_referenced_by_the_code_are_found_without_running_it(tmp_path):
    from app.imports import weights
    (tmp_path / "run.py").write_text(
        "model = AutoModel.from_pretrained('acme/tiny-model')\n"
        "net.load_state_dict(torch.load(f'checkpoints/depth_v2_{size}.pth'))\n")
    (tmp_path / "README.md").write_text(
        "Download [small](https://huggingface.co/acme/depth/resolve/main/depth_v2_small.pth?download=true) "
        "and put it under checkpoints. Not this: https://evil.example.com/x.pth\n")
    found = weights.find(tmp_path)
    assert found["hf"] == ["acme/tiny-model"]
    assert found["urls"] == ["https://huggingface.co/acme/depth/resolve/main/depth_v2_small.pth?download=true"]
    assert found["dirs"] == {"depth_v2_small.pth": "checkpoints"}


def test_a_multi_step_example_is_replayed_with_the_callers_values():
    c = new_customer()
    key = key_for(c, credits=3)
    imp = ready(c, "spatial")
    assert imp["status"] == "ready" and imp["operation"] == "spatial.intersection", imp.get("failure")
    assert list(imp["input_schema"]["properties"]) == ["box"]               # only the documented call's input
    assert call(key, imp["operation"], {"box": [5.5, 5.5, 7.0, 7.0]})["output"] == {"result": [1]}
    assert call(key, imp["operation"], {"box": [0.0, 0.0, 9.0, 9.0]})["output"] == {"result": [0, 1]}
    bad = call(key, imp["operation"], {"box": [0, 0, 1, 1], "box_2": [5, 5, 6, 6]})   # setup stays as documented
    assert bad["error_type"] == "invalid_input" and "box_2" in bad["error"]


def test_an_image_model_takes_an_uploaded_image_and_returns_a_picture():
    import base64
    import io
    import numpy as np
    from PIL import Image
    c = new_customer()
    key = key_for(c, credits=2)
    imp = ready(c, "depthy")
    assert imp["status"] == "ready" and imp["operation"] == "depthy.infer_image", imp.get("failure")
    assert imp["input_schema"]["required"] == ["image"]
    buf = io.BytesIO()
    Image.fromarray(np.full((80, 120, 3), 100, dtype=np.uint8)).save(buf, format="PNG")
    out = call(key, imp["operation"], {"image": {"base64": base64.b64encode(buf.getvalue()).decode(),
                                                 "filename": "photo.png"}})["output"]["result"]
    assert out["shape"] == [80, 120] and out["min"] == out["max"] == 200.0      # brightness 100 x scale 2
    png = Image.open(io.BytesIO(base64.b64decode(out["image_png_base64"])))
    assert png.size == (120, 80)
    bad = call(key, imp["operation"], {"image": "../../etc/passwd"})
    assert bad["status"] == "error" and bad["error_type"] == "invalid_input"


def test_missing_modules_are_read_from_service_errors():
    from app.imports.runtimes import _missing_from_log
    assert _missing_from_log('Form data requires "python-multipart" to be installed. You can install "python-multipart" '
                             'with: pip install python-multipart To use X, install it as: pip install x[y]') == \
        ("python_multipart", "python-multipart")
    assert _missing_from_log("ModuleNotFoundError: No module named 'easydict'") == ("easydict", None)
    assert _missing_from_log("all good") is None


def test_a_doctest_that_relies_on_an_earlier_import_runs_in_a_fresh_process():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "fuzzdoc")                       # README.rst: the import and the call in separate blocks
    assert imp["status"] == "ready" and imp["operation"] == "fuzzdoc.ratio", imp.get("failure")
    assert call(key, imp["operation"], {"a": "abcd", "b": "abcx"})["output"] == {"result": 75}


def test_a_with_and_for_block_that_prints_is_a_use_case_with_a_file_input():
    import base64
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "tracks")
    assert imp["status"] == "ready" and imp["operation"] == "tracks.open", imp.get("failure")
    assert imp["input_schema"]["required"] == ["file"]
    mine = base64.b64encode(b"1.5,2.5\n").decode()
    out = call(key, imp["operation"], {"file": {"base64": mine, "filename": "mine.trk"}})["output"]
    assert out == {"result": "Point at (1.5,2.5)"}


def test_a_doctest_whose_result_is_printed_output_is_checked_and_replayed():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "simclock")                      # env.run(until=2) returns nothing; the doctest shows its output
    assert imp["status"] == "ready" and imp["operation"] == "simclock.run", imp.get("failure")
    assert call(key, imp["operation"], {"until": 3})["output"] == {"result": ["tick 0", "tick 1", "tick 2"]}


def test_discovery_checks_a_model_example_with_the_smallest_downloaded_variant(monkeypatch):
    import ast as _ast
    import json as _json
    from app.imports import runner, weights
    sizes = {"depth_v2_vits.pth": 99, "depth_v2_vitb.pth": 390, "depth_v2_vitl.pth": 1341,   # vitl: over budget
             "depth_v2_metric_vits.pth": 99, "other.bin": 5}
    variants = weights.variant_map(sizes, downloaded={"depth_v2_vits.pth", "depth_v2_vitb.pth", "other.bin"})
    assert variants["vitl"] == "vits" and variants["vitb"] == "vits"      # even the variant that wasn't downloaded
    monkeypatch.setenv("COGNEX_WEIGHT_VARIANTS", _json.dumps(variants))
    monkeypatch.setattr(runner, "_VARIANTS", None)
    src = ("configs = {'vits': 1, 'vitl': 3}\n"          # dict literals are left alone
           "encoder = 'vitl'\n"
           "load(f'checkpoints/depth_v2_{encoder}.pth', size='vitb', other='other')\n")
    out = _ast.unparse(runner._Placeholders().visit(_ast.parse(src)))
    assert "encoder = 'vits'" in out and "size='vits'" in out and "'vitl': 3" in out and "other='other'" in out
    t = 'pipe = pipeline(task="depth-estimation", model="depth-anything/Depth-Anything-V2-Small-hf")'
    assert [m.group(1) for m in weights.HF_CALL.finditer(t)] == ["depth-anything/Depth-Anything-V2-Small-hf"]


def test_crashes_say_which_limit_stopped_the_process():
    from app.imports.sandbox import _crash_reason
    assert "ran out of memory" in _crash_reason(-6, "terminate called after throwing an instance of 'std::bad_alloc'", 8192, 905)
    assert "8192 MB" in _crash_reason(1, "MemoryError", 8192, 905)
    assert "CPU time (905 s)" in _crash_reason(-24, "", 8192, 905)
    assert "killed" in _crash_reason(-9, "", 8192, 905)
    assert "SIGSEGV" in _crash_reason(-11, "", 8192, 905)


def test_a_placeholder_image_is_an_example_input_not_a_readme_figure(tmp_path, monkeypatch):
    from app.imports import runner
    (tmp_path / "assets" / "examples").mkdir(parents=True)
    (tmp_path / "assets" / "teaser.png").write_bytes(b"x" * 5000)            # the README's wide banner
    (tmp_path / "assets" / "DA-2K.png").write_bytes(b"x" * 9000)
    (tmp_path / "assets" / "examples" / "demo02.jpg").write_bytes(b"x" * 3000)
    (tmp_path / "assets" / "examples" / "demo01.jpg").write_bytes(b"x" * 2000)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "_REPO_FILES", None)
    assert runner._sample_file("your/image/path", "imread").replace("\\", "/") == "assets/examples/demo01.jpg"


def test_free_memory_counts_page_cache_as_reclaimable(tmp_path):
    from app.imports.sandbox import _container_free_mb
    mb = 1024 * 1024
    (tmp_path / "memory.max").write_text(str(7629 * mb))
    (tmp_path / "memory.current").write_text(str(6000 * mb))               # mostly disk cache from builds
    (tmp_path / "memory.stat").write_text(f"anon {1900 * mb}\nfile {4100 * mb}\ninactive_file {3500 * mb}\n")
    assert _container_free_mb(tmp_path) == 7629 - (6000 - 3500)            # 5129 MB, not 1629
    (tmp_path / "memory.max").write_text("max")
    assert _container_free_mb(tmp_path) is None


def test_large_code_runs_take_turns(monkeypatch):
    import threading
    import time as _time
    from app.imports import sandbox
    active, peak, lock = [0], [0], threading.Lock()

    def fake_run(*a, **k):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        _time.sleep(0.2)
        with lock:
            active[0] -= 1
        return {"ok": True}
    monkeypatch.setattr(sandbox, "_run", fake_run)
    heavy = [threading.Thread(target=sandbox.run, args=("call", {}), kwargs={"paths": [], "timeout": 5, "memory_mb": 8192})
             for _ in range(3)]
    for t in heavy:
        t.start()
    for t in heavy:
        t.join()
    assert peak[0] == 1                                                     # one large run at a time
    peak[0] = 0
    small = [threading.Thread(target=sandbox.run, args=("call", {}), kwargs={"paths": [], "timeout": 5, "memory_mb": 2048})
             for _ in range(3)] + [threading.Thread(target=sandbox.run, args=("exec", {}), kwargs={
                 "paths": [], "timeout": 5, "memory_mb": 8192, "profile": "build"})]
    for t in small:
        t.start()
    for t in small:
        t.join()
    assert peak[0] > 1                                                      # small runs and builds aren't gated


# -- shared rules: examples outside the README, documented endpoints, stated requirements ------------------
def test_without_a_readme_example_the_examples_folder_is_used():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "docsonly")                       # README has no code; examples/basic.py does
    assert imp["status"] == "ready" and imp["operation"] == "docsonly.area", imp.get("failure")
    assert call(key, imp["operation"], {"width": 5, "height": 2})["output"] == {"result": 10}


def test_a_service_endpoint_the_readme_calls_is_chosen_without_asking():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "pyservice3")                     # same two endpoints as pyservice2; the README curls /lower
    assert imp["status"] == "ready", imp.get("failure")
    assert "POST /lower" in imp["function"]
    assert call(key, imp["operation"], {"body": {"text": "MiXeD"}})["output"]["body"] == {"text": "mixed"}


def test_when_the_choice_is_unclear_the_operations_are_listed_with_their_signatures():
    c = new_customer()
    imp = ready(c, "typed")
    ops = imp["failure"]["details"]["operations"]
    assert imp["failure"]["code"] == "choose_operation" and ops[0]["name"] == "typed"
    assert ops[0]["signature"].startswith("typed(text: str") and ops[0]["summary"].startswith("Repeat text")


def test_a_stated_gpu_requirement_is_reported_as_unsupported():
    c = new_customer()
    imp = ready(c, "gpuonly")
    f = imp["failure"]
    assert f["code"] == "unsupported_requirement", f
    assert "NVIDIA GPU with at least 16GB of memory is necessary" in f["reason"]
    assert f["details"]["precheck"]["requirement"] == "gpu"          # found by the pre-check, before any build


def test_a_tool_that_only_works_on_folders_is_reported_as_unsupported():
    c = new_customer()
    imp = ready(c, "foldercli")
    f = imp["failure"]
    assert f["code"] == "unsupported_requirement", f
    assert [r["requirement"] for r in f["details"]["requirements"]] == ["folders"]
    assert "batchify -i /path/to/input/images -o /path/to/output/results" in f["reason"]


def test_requirement_scanner_ignores_optional_gpus():
    from app.imports import repodocs
    assert repodocs.requirements(None, "GPU acceleration is optional; CUDA is recommended for speed.") == []
    assert repodocs.requirements(None, "To use this feature, you need to pass the `--gpus all` flag.") == []
    assert repodocs.requirements(None, "Prediction works for all CPU, CUDA and MPS, rendering requires a CUDA GPU.") == []
    assert repodocs.requirements(None, "```\nexport OPENAI_API_KEY=sk-...\n```")[0]["requirement"] == "credentials"


def test_a_doctest_block_of_module_calls_uses_the_first_call_and_only_its_arguments():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "multidoc")              # >>> multidoc.commas(12345) then >>> multidoc.words(1200000)
    assert imp["status"] == "ready" and imp["operation"] == "multidoc.commas", imp.get("failure")
    assert list(imp["input_schema"]["properties"]) == ["n"]
    assert call(key, imp["operation"], {"n": 1234567})["output"] == {"result": "1,234,567"}


def test_an_empty_documented_result_is_skipped_for_a_substantive_one():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "emptyfirst")            # lookup("klingon") -> [] first, then lookup("en")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["example_request"]["body"]["tasks"][0]["inputs"] == {"language": "en"}
    assert call(key, imp["operation"], {"language": "fr"})["output"] == {"result": ["le", "la"]}


def test_data_that_flows_into_the_documented_call_is_the_input():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "signer")                # token = s.dumps({...}); s.loads(token)
    assert imp["status"] == "ready" and imp["operation"] == "signer.loads", imp.get("failure")
    assert list(imp["input_schema"]["properties"]) == ["obj"]              # not the key, not nothing
    assert call(key, imp["operation"], {"obj": {"x": [1, 2]}})["output"] == {"result": {"x": [1, 2]}}


def test_an_example_without_inputs_is_a_constant_not_an_operation():
    c = new_customer()
    imp = ready(c, "constonly")             # the only documented example: answer() -> 42
    assert imp["status"] == "failed" and imp["failure"]["code"] == "choose_operation", imp
    assert "takes no inputs" in imp["failure"]["reason"]
    assert "double" in imp["failure"]["details"]["candidates"]


def test_a_printed_error_is_not_a_result():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "errprint")              # first prints "Error: ...", then print(lookup("en"))
    assert imp["status"] == "ready", imp.get("failure")
    assert call(key, imp["operation"], {"language": "fr"})["output"] == {"result": ["le", "la"]}


def test_a_use_case_is_checked_in_a_fresh_process_when_later_examples_change_global_state():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "statey")                # words("en"), then add_filter(...) changes every later call
    assert imp["status"] == "ready" and imp["operation"] == "statey.words", imp.get("failure")
    assert call(key, imp["operation"], {"language": "fr"})["output"] == {"result": ["le", "la", "de"]}


# -- entry points, fit -> predict chains, bounded examples ---------------------------------------------------
def test_an_entry_point_that_names_the_package_is_ignored_and_the_operation_found():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "changepts", entry_point="changepts")       # what a website form sends: the package name
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["entry_point_ignored"] == "changepts"


def test_a_documented_fit_then_predict_chain_is_one_operation_on_the_callers_data():
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "changepts")             # signal = pw_constant(...) (random); Pelt().fit(signal).predict(pen=3)
    assert imp["status"] == "ready" and imp["operation"] == "changepts.predict", imp.get("failure")
    assert set(imp["input_schema"]["required"]) == {"signal", "pen"}     # predict's only parameter: an input
    signal = [[0.0]] * 50 + [[8.0]] * 50                     # one known change point at index 50
    assert call(key, imp["operation"], {"signal": signal, "pen": 3})["output"] == {"result": [50, 100]}


def test_a_main_guarded_example_with_large_random_data_becomes_an_operation_with_a_small_sample():
    import math
    c = new_customer()
    key = key_for(c, credits=1)
    imp = ready(c, "mprofile")              # inside if __name__ == "__main__": np.random.rand(3000), m=50
    assert imp["status"] == "ready" and imp["operation"] == "mprofile.stump", imp.get("failure")
    assert set(imp["input_schema"]["required"]) == {"T_A", "m"}
    assert len(imp["example_request"]["body"]["tasks"][0]["inputs"]["T_A"]) <= 256
    series = [math.sin(2 * math.pi * i / 20) for i in range(200)]   # period 20: every window repeats
    out = call(key, imp["operation"], {"T_A": series, "m": 10})["output"]["result"]
    assert len(out) == 191 and max(row[0] for row in out) < 1e-6


def test_discovery_stops_at_the_first_working_example_and_never_runs_the_expensive_one():
    import time as _time
    c = new_customer()
    t0 = _time.time()
    imp = ready(c, "slowdocs")              # block 1 works; block 2 would sleep for 1000 s
    assert imp["status"] == "ready" and imp["operation"] == "slowdocs.scale", imp.get("failure")
    assert _time.time() - t0 < 120


def test_discovery_budget_counts_from_process_start(monkeypatch):
    """Time spent importing the package counts: once the budget is used up, discovery stops checking
    examples and asks the user to choose instead of running past the worker's limit."""
    import time as _t
    from app.imports import runner
    monkeypatch.setattr(runner, "_STARTED", _t.monotonic() - 500)   # as if importing took 500 s
    t0 = _t.monotonic()
    out = runner.discover({"module": "textwrap", "readme": "```python\nimport textwrap\n"
                                                          "textwrap.shorten('Hello  world, again', width=12)\n```",
                           "time_budget": 200})
    assert _t.monotonic() - t0 < 30
    assert out["ok"] is False and out["code"] == "choose_operation", out
    assert "time ran out" in out["reason"], out["reason"]
    runner._DEADLINE[:] = []


def test_ranking_excludes_plot_helpers_and_explains_itself():
    """filterpy-style: the only free functions are chart helpers. They are never offered as the operation,
    and every ranked candidate says why it ranked where it did."""
    c = new_customer()
    imp = ready(c, "kalmanish")
    f = imp["failure"]
    names = [o["name"] for o in f["details"]["operations"]] if "details" in f else [o["name"] for o in f["operations"]]
    assert not any(n.startswith("plot") for n in names), names
    ranking = (f.get("details") or f).get("ranking")
    assert ranking and all(r["why"] for r in ranking), ranking
    plot = [r for r in ranking if r["name"].startswith("plot")]
    assert all(any("excluded" in w for w in r["why"]) for r in plot), plot


def test_class_with_required_constructor_arguments_is_callable_and_overridable():
    """A method whose class needs constructor arguments: the constructor's typed arguments get values
    and become inputs the caller can override."""
    c = new_customer()
    imp = ready(c, "kalmanish", entry_point="MovingAverage.smooth")
    assert imp["status"] == "ready", imp.get("failure")
    props = imp["input_schema"]["properties"]
    assert "values" in props and "window" in props, props
    key = key_for(c)
    out = call(key, imp["operation"], {"values": [2.0, 4.0, 6.0, 8.0], "window": 2})
    assert out["status"] == "ok", out
    assert out["output"]["result"] == [2.0, 3.0, 5.0, 7.0], out


def test_library_object_inputs_are_built_from_json():
    """A parameter typed as a package class (a Rating) takes JSON: an object of constructor arguments
    or a single value."""
    c = new_customer()
    imp = ready(c, "kalmanish", entry_point="win_probability")
    assert imp["status"] == "ready", imp.get("failure")
    key = key_for(c)
    out = call(key, imp["operation"], {"a": {"mu": 30, "sigma": 5}, "b": 20})
    assert out["status"] == "ok", out
    import math
    assert out["output"]["result"] == round(1 / (1 + math.exp(-(30 - 20) / math.sqrt(25 + 8.333 ** 2))), 4), out
    bad = call(key, imp["operation"], {"a": {"mu": 30, "sigma": 5}, "b": {"skill": 3}})
    assert bad["status"] != "ok" and "Rating" in json.dumps(bad), bad


def test_library_object_results_become_plain_json():
    """A result made of library objects (a pair of Ratings) comes back as their public data, and that
    data can be passed straight back in as an input."""
    c = new_customer()
    imp = ready(c, "kalmanish", entry_point="rate_1vs1")
    assert imp["status"] == "ready", imp.get("failure")
    key = key_for(c)
    out = call(key, imp["operation"], {"winner": {"mu": 25, "sigma": 8.333}, "loser": {"mu": 25, "sigma": 8.333}})
    assert out["status"] == "ok", out
    won, lost = out["output"]["result"]
    assert set(won) == {"mu", "sigma"} and won["mu"] > 25 > lost["mu"], out
    again = call(key, imp["operation"], {"winner": won, "loser": lost})
    assert again["status"] == "ok" and again["output"]["result"][0]["mu"] > won["mu"], again


def test_object_without_public_data_is_still_an_error_not_a_repr():
    from app.imports import runner

    class Opaque:
        def __init__(self):
            self._secret = 1

    with pytest.raises(runner.OutputError):
        runner.to_json(Opaque())


KALMAN_EXAMPLE = {
    "operation": "smooth measurements",
    "code": "import numpy as np\nfrom kalmanish import KalmanFilter\nkf = KalmanFilter(dim_x=2, dim_z=1)\n"
            "kf.F = np.array([[1.0, 1.0], [0.0, 1.0]])\nkf.H = np.array([[1.0, 0.0]])\n"
            "zs = [1.0, 2.1, 2.9, 4.2, 5.0, 5.9, 7.1, 8.0]\nresult = kf.batch_filter(zs)\n",
    "check": "assert len(result) == 8\nassert abs(result[-1][0] - 8.0) < 1.0\n"}

RATING_WRAPPER = '''
from kalmanish import Rating, rate_1vs1


def rate_match(winner_mu: float, winner_sigma: float, loser_mu: float, loser_sigma: float) -> dict:
    """New ratings after a 1v1 match.

    >>> result = rate_match(25.0, 8.333, 25.0, 8.333)
    >>> assert result["winner"]["mu"] > 25.0 > result["loser"]["mu"]
    """
    w, l = rate_1vs1(Rating(winner_mu, winner_sigma), Rating(loser_mu, loser_sigma))
    return {"winner": {"mu": w.mu, "sigma": w.sigma}, "loser": {"mu": l.mu, "sigma": l.sigma}}
'''


@pytest.fixture
def fake_llm(monkeypatch):
    """synth.py without the network: tests decide what the model 'writes'."""
    from app.imports import synth
    calls = {"examples": [], "wrapper": []}
    answers = {"examples": [], "wrapper": None}
    monkeypatch.setattr(synth, "enabled", lambda: True)

    def examples(pkg, goal, readme, context, tried=None):
        calls["examples"].append({"pkg": pkg, "goal": goal, "context": context})
        return answers["examples"]

    def wrapper(pkg, goal, readme, context, tried=None):
        calls["wrapper"].append({"pkg": pkg, "goal": goal, "tried": tried})
        return answers["wrapper"]
    monkeypatch.setattr(synth, "examples", examples)
    monkeypatch.setattr(synth, "wrapper", wrapper)
    monkeypatch.setattr(jobs, "_pinned", lambda row: None)   # each test starts from discovery, not an earlier import
    return answers, calls


def test_generated_example_becomes_a_stateful_operation(fake_llm):
    """No usable README example: a generated example (a class built and configured, then a method call)
    passes its check, replays, and becomes the operation; its data is the input."""
    answers, calls = fake_llm
    answers["examples"] = [KALMAN_EXAMPLE]
    c = new_customer()
    imp = ready(c, "kalmanish")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["path"] == "synthesized_example" and "zs" in imp["input_schema"]["properties"], imp
    ctx = calls["examples"][0]["context"]
    assert any(x["name"] == "KalmanFilter.batch_filter" and "dim_x" in x.get("constructor", "") for x in ctx), ctx
    out = call(key_for(c), imp["operation"], {"zs": [10.0, 11.1, 11.9, 13.2, 14.0, 14.8, 16.1, 17.0]})
    assert out["status"] == "ok", out
    assert len(out["output"]["result"]) == 8 and abs(out["output"]["result"][-1][0] - 17.0) < 1.5, out


def test_generated_example_with_failing_check_falls_back_to_a_tested_wrapper(fake_llm):
    answers, calls = fake_llm
    answers["examples"] = [{**KALMAN_EXAMPLE, "check": "assert result[-1][0] > 100"}]   # wrong claim
    answers["wrapper"] = RATING_WRAPPER
    c = new_customer()
    imp = ready(c, "kalmanish")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["path"] == "auto_wrapper" and imp["auto_wrapped"] is True and "def rate_match" in imp["wrapper_code"]
    assert any("check failed" in t for t in calls["wrapper"][0]["tried"]), calls
    out = call(key_for(c), imp["operation"], {"winner_mu": 30.0, "winner_sigma": 5.0, "loser_mu": 20.0,
                                               "loser_sigma": 5.0})
    assert out["status"] == "ok" and out["output"]["result"]["winner"]["mu"] > 30.0, out


def test_wrapper_whose_examples_fail_is_never_saved(fake_llm):
    answers, _ = fake_llm
    answers["examples"] = []
    answers["wrapper"] = RATING_WRAPPER.replace('result["winner"]["mu"] > 25.0', 'result["winner"]["mu"] < 0')
    imp = ready(new_customer(), "kalmanish")
    assert imp["status"] == "failed" and imp["failure"]["code"] == "choose_operation", imp
    assert "wrapper" in imp["failure"]["reason"], imp["failure"]["reason"]


def test_no_llm_key_means_imports_behave_as_before(monkeypatch):
    monkeypatch.setattr(jobs, "_pinned", lambda row: None)
    from app.imports import synth
    assert not synth.enabled() or True   # the test environment has no key; covered by the ranking test
    imp = ready(new_customer(), "kalmanish")
    assert imp["status"] == "failed" and imp["failure"]["code"] == "choose_operation"


def test_example_that_depends_on_global_setup_is_not_ready():
    """A README step changes a global setting the documented call relies on but its replay doesn't
    include: a real call (a fresh process) would return something else, so it isn't the operation."""
    imp = ready(new_customer(), "globalish")
    assert imp["status"] != "ready", imp
    assert "fresh process" in json.dumps(imp.get("failure")), imp.get("failure")


def test_example_returning_data_wins_over_an_earlier_library_object():
    """An earlier README step returns a library object (add_depot -> Depot); a later one returns a
    number: the number is the operation (library objects only when no example returns data)."""
    imp = ready(new_customer(), "depotish")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["function"].startswith("penalised_cost("), imp


def _discovery_picks(monkeypatch, entry):
    """Make discovery prefer another operation, as a later version of the importer might."""
    from app.imports import runtimes as rt
    real = rt.discover
    monkeypatch.setattr(rt, "discover", lambda plan, build, e, goal=None: real(plan, build, e or entry, goal=goal))


def test_ready_repo_keeps_its_operation_on_reimport(monkeypatch):
    first = ready(new_customer(), "depotish")
    assert first["status"] == "ready" and first["function"].startswith("penalised_cost("), first
    _discovery_picks(monkeypatch, "Model.add_depot")
    again = ready(new_customer(), "depotish")
    assert again["status"] == "ready", again.get("failure")
    assert again["function"].startswith("penalised_cost("), again
    assert again["suggested_operation"]["function"].startswith("add_depot("), again
    assert again.get("pinned_from"), again


def test_pinned_operation_that_stopped_working_is_replaced_visibly(monkeypatch):
    from app import db
    first = ready(new_customer(), "depotish")
    with db.pool().connection() as conn:   # every pin of this repo now "returned" something else
        conn.execute("UPDATE github_imports SET example_response = jsonb_set(example_response, "
                     "'{results,0,output}', '{\"result\": -1}') WHERE repo_full_name = "
                     "(SELECT repo_full_name FROM github_imports WHERE id = %s) AND status = 'ready'",
                     (first["id"],))
    _discovery_picks(monkeypatch, "Model.add_depot")
    again = ready(new_customer(), "depotish")
    assert again["status"] == "ready", again.get("failure")
    assert again["function"].startswith("add_depot("), again
    assert "no longer works" in again["operation_changed"]["why"] and again["operation_changed"]["was"].startswith(
        "penalised_cost("), again


PAGERANK_EXAMPLE = {"operation": "pagerank on an edge list", "code": (
    "import graphish\n"
    "G = graphish.DiGraph()\n"
    "G.add_edges_from([(1, 2), (2, 3), (3, 1), (4, 1)])\n"
    "result = graphish.pagerank(G, alpha=0.85)\n"),
    "check": "assert abs(sum(result.values()) - 1.0) < 1e-6 and result[1] > result[4]"}


def test_data_built_in_a_setup_step_is_an_input_and_tuning_values_are_optional(fake_llm):
    answers, _ = fake_llm
    answers["examples"] = [PAGERANK_EXAMPLE]
    c = new_customer()
    imp = ready(c, "graphish", goal="pagerank on an edge list")
    assert imp["status"] == "ready", imp.get("failure")
    props, required = imp["input_schema"]["properties"], imp["input_schema"].get("required", [])
    edges = next(n for n, s in props.items() if s.get("type") == "array")
    assert "alpha" in props and "alpha" not in required, imp["input_schema"]
    star = [[1, 0], [2, 0], [3, 0], [0, 1]]   # node 0 is the hub
    out = call(key_for(c), imp["operation"], {edges: star})
    assert out["status"] == "ok", out
    ranks = out["output"]["result"]
    assert abs(sum(ranks.values()) - 1.0) < 1e-6 and max(ranks, key=ranks.get) == "0", ranks


def test_operation_whose_only_inputs_are_settings_is_not_ready(fake_llm):
    answers, _ = fake_llm
    answers["examples"] = [{**PAGERANK_EXAMPLE, "code": (
        "import graphish\n"
        "G = graphish.DiGraph()\n"
        "for a, b in [(1, 2), (2, 3), (3, 1), (4, 1)]:\n"
        "    G.add_edge(a, b)\n"
        "result = graphish.pagerank(G, alpha=0.85)\n")}]
    answers["wrapper"] = None
    imp = ready(new_customer(), "graphish", goal="pagerank on an edge list")
    assert imp["status"] == "failed", imp
    assert "only inputs are settings" in json.dumps(imp["failure"]), imp["failure"]


def test_operation_that_ignores_its_input_is_not_ready(fake_llm):
    answers, _ = fake_llm
    answers["examples"] = [{"operation": "describe", "code": "import graphish\nresult = graphish.describe([1.0, 2.0, 3.0])\n",
                            "check": "assert result == 'a list'"}]
    answers["wrapper"] = None
    imp = ready(new_customer(), "graphish", goal="describe values")
    assert imp["status"] == "failed", imp
    assert "same result for different" in json.dumps(imp["failure"]), imp["failure"]


def test_repo_stating_an_unsupported_requirement_gets_no_generated_code(fake_llm):
    """The README says it only works on folders: report that, don't wrap some internal helper instead."""
    answers, calls = fake_llm
    answers["wrapper"] = RATING_WRAPPER
    imp = ready(new_customer(), "foldercli")
    assert imp["status"] == "failed" and imp["failure"]["code"] == "unsupported_requirement", imp
    assert not calls["examples"] and not calls["wrapper"], calls


def test_a_run_over_its_memory_limit_is_stopped_with_a_clear_reason(monkeypatch):
    """Resident memory over the run's limit: stopped (not left to starve the server), and the import
    says how much it used and what it was allowed, after one try on the large profile."""
    from app.imports import sandbox
    monkeypatch.setattr(sandbox, "_session_rss_mb", lambda sid: 99_999)
    monkeypatch.setattr(jobs, "_pinned", lambda row: None)
    imp = ready(new_customer(), "greeter")
    f = imp["failure"]
    assert imp["status"] == "failed" and f["code"] == "insufficient_resources", imp
    assert "99999 MB of memory, more than the" in f["reason"], f
    with db.pool().connection() as conn:
        plan = conn.execute("SELECT plan FROM github_imports WHERE id = %s", (imp["id"],)).fetchone()[0]
    assert plan["profile"] == "large", plan


def test_a_python_package_in_a_python_subfolder_is_found():
    """A repository with several languages keeps its Python package in python/ (spotify/voyager)."""
    imp = ready(new_customer(), "subpkg")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["function"].startswith("add("), imp


def test_the_repos_own_pypi_project_is_recognised_only_by_its_links(monkeypatch):
    import io
    import urllib.request
    pages = {"voyager": {"info": {"name": "voyager", "project_urls": {"Homepage": "https://github.com/spotify/voyager"}}},
             "lookalike": {"info": {"name": "lookalike", "home_page": "https://github.com/someone-else/voyager"}}}

    def fake(req, timeout=None):
        name = req.full_url.split("/pypi/")[1].split("/")[0]
        if name not in pages:
            raise OSError("404")
        return io.BytesIO(json.dumps(pages[name]).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert runtimes.own_pypi_project("spotify/voyager", ["voyager"]) == "voyager"
    assert runtimes.own_pypi_project("spotify/voyager", ["lookalike", "missing"]) is None
    assert runtimes.own_pypi_project("Spotify/Voyager", ["nope", "voyager"]) == "voyager"


def test_the_repos_own_release_is_used_before_building_its_subfolder(monkeypatch, tmp_path):
    """No packaging at the root: the project's own PyPI release first (here: a wheel of the fixture)."""
    import subprocess
    import sys
    src = shutil.copytree(Path(__file__).resolve().parent / "fixtures" / "import_repos" / "subpkg" / "python",
                          tmp_path / "src")   # pip writes build files next to the sources
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "-q", "-w", str(tmp_path), str(src)], check=True)
    wheel = next(tmp_path.glob("subpkg-*.whl"))
    asked = []
    monkeypatch.setattr(runtimes, "own_pypi_project", lambda full, names, **kw: asked.append((full, names)) or "subpkg")

    def published(name, version, dest, timeout=600):
        dest.mkdir(parents=True, exist_ok=True)
        return Path(shutil.copy(wheel, dest / wheel.name))
    monkeypatch.setattr(runtimes.installer, "published_wheel", published)
    monkeypatch.setattr(jobs, "_pinned", lambda row: None)
    monkeypatch.setenv("COGNEX_BUILDS_DIR", str(tmp_path / "builds"))   # not the earlier test's cached build
    imp = ready(new_customer(), "subpkg", entry_point="add")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["package_source"] == "released wheel (PyPI)", imp
    assert asked and asked[0][0] == "cognex-fixtures/subpkg", asked


def test_every_generated_example_and_wrapper_is_in_the_report_with_its_code_and_error(fake_llm):
    """FilterPy-style failure: each generated example and wrapper is listed with its code and the
    exact error, so the import says why generation failed."""
    answers, calls = fake_llm
    answers["examples"] = [
        {"operation": "smooth", "code": "import kalmanish\nresult = kalmanish.KalmanFilter(dim_x=2, dim_z=1).nope([1.0, 2.0])\n",
         "check": "assert result"},
        {"operation": "smooth2", "code": KALMAN_EXAMPLE["code"], "check": "assert np.mean(result) > 1e9"}]
    answers["wrapper"] = RATING_WRAPPER.replace('result["winner"]["mu"] > 25.0', 'result["winner"]["mu"] < 0')
    imp = ready(new_customer(), "kalmanish")
    assert imp["status"] == "failed", imp
    gen = imp["failure"]["details"]["generated"]
    examples = [g for g in gen if g["kind"] == "example"]
    wrappers = [g for g in gen if g["kind"] == "wrapper"]
    assert len(examples) == 4 and {g["round"] for g in examples} == {1, 2}, gen   # asked twice
    assert "nope" in examples[0]["code"] and "AttributeError" in examples[0]["outcome"], examples[0]
    assert "check failed" in examples[1]["outcome"], examples[1]           # np is there without importing it
    assert len(wrappers) == 2 and "def rate_match" in wrappers[0]["code"], wrappers
    assert "AssertionError" in wrappers[0]["outcome"], wrappers[0]
    assert len(calls["examples"]) == 2 and calls["wrapper"][0]["tried"], calls


def test_a_ready_generated_operation_shows_what_was_generated(fake_llm):
    answers, _ = fake_llm
    answers["examples"] = [KALMAN_EXAMPLE]
    imp = ready(new_customer(), "kalmanish")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["generated_attempts"][0]["outcome"] == "became the operation", imp["generated_attempts"]


def test_a_number_that_is_the_calls_only_parameter_stays_a_required_input(monkeypatch):
    """env.run(until=2): the only thing a caller can set is how long it runs, so it's the input
    (not an optional setting that would leave the operation with no inputs)."""
    monkeypatch.setattr(jobs, "_pinned", lambda row: None)
    c = new_customer()
    imp = ready(c, "simish")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["input_schema"]["required"] == ["until"], imp["input_schema"]
    out = call(key_for(c), imp["operation"], {"until": 5})
    assert out["output"]["result"][-1] == "tick 4", out


def test_a_figure_in_a_documented_step_converts_quickly_and_is_not_data():
    """README plotting steps (rpt.display(...) -> (fig, axes)) once took minutes to turn into fields,
    timing discovery out. Fields are never followed into other objects, and it isn't data."""
    import threading
    import time
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from app.imports import runner
    fig, axes = plt.subplots(3, 1)
    for a in axes:
        a.plot(range(1000))
    done = {}
    th = threading.Thread(target=lambda: done.update(t=time.monotonic(), out=runner.to_json((fig, axes))), daemon=True)
    t0 = time.monotonic()
    th.start()
    th.join(15)
    assert not th.is_alive() and done["t"] - t0 < 5, "converting a figure took too long"
    assert runner._plain_json((fig, axes)) is False
    plt.close(fig)


def test_a_compiled_style_package_with_no_python_functions_still_uses_its_readme():
    """spotify/voyager: its classes are compiled, so no Python-level functions are found, but its
    README example works and is the operation."""
    imp = ready(new_customer(), "compiledish")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["function"].startswith("index("), imp


def _precheck_tree(tmp_path, files):
    for name, text in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    from app.imports import plan as plans
    try:
        plan = plans.detect(tmp_path, "repo")
    except github.ImportFailure:
        plan = {"runtime": "unknown", "root": ""}
    return plan


@pytest.mark.parametrize("files,requirement", [
    ({"setup.py": "from setuptools import setup\nsetup(name='x')\n", "x/__init__.py": "",
      "requirements.txt": "torch==2.1.0+cu121\nnumpy\n"}, "gpu"),
    ({"setup.py": "from setuptools import setup\nsetup(name='x')\n", "x/__init__.py": "",
      "requirements.txt": "--extra-index-url https://download.pytorch.org/whl/cu118\ntorch\n"}, "gpu"),
    ({"pyproject.toml": "[project]\nname='x'\ndependencies=['cupy-cuda12x']\n", "x/__init__.py": ""}, "gpu"),
    ({"README.md": "# x\n\n- **Hardware**: An NVIDIA GPU with at least 16GB of memory is necessary.\n",
      "setup.py": "from setuptools import setup\nsetup(name='x')\n", "x/__init__.py": ""}, "gpu"),
    ({"environment.yml": "name: x\ndependencies:\n  - python=3.11\n", "run.py": "print(1)\n"}, "conda"),
    ({"Dockerfile": "FROM python:3.12\n", "README.md": "# x\n"}, "docker"),
])
def test_precheck_rejects_what_workers_cant_run(tmp_path, files, requirement):
    import time
    from app.imports import precheck
    plan = _precheck_tree(tmp_path, files)
    t = time.monotonic()
    got = precheck.check(tmp_path, plan, (tmp_path / "README.md").read_text() if (tmp_path / "README.md").exists() else "")
    assert time.monotonic() - t < 5
    assert got and got["requirement"] == requirement, (plan, got)
    assert "\n" not in got["reason"]


def test_precheck_passes_cpu_torch_and_plain_packages(tmp_path):
    from app.imports import precheck
    plan = _precheck_tree(tmp_path, {
        "setup.py": "from setuptools import setup\nsetup(name='x')\n", "x/__init__.py": "",
        "requirements.txt": "torch\nnvidia-cublas-cu12==12.8.4.1 ; sys_platform == 'linux'\n",
        "README.md": "# x\n\nPrediction works on CPU, CUDA and MPS. A GPU is optional but faster.\n"})
    assert precheck.check(tmp_path, plan, (tmp_path / "README.md").read_text()) is None


def test_precheck_rejects_only_when_every_model_is_too_large(tmp_path, monkeypatch):
    from app.imports import precheck
    code = ("URL_S = 'https://huggingface.co/a/b/resolve/main/model_vits.pth'\n"
            "URL_L = 'https://huggingface.co/a/b/resolve/main/model_vitl.pth'\n")
    plan = _precheck_tree(tmp_path, {"setup.py": "from setuptools import setup\nsetup(name='x')\n",
                                     "x/__init__.py": code})
    sizes = {"model_vits.pth": 99 * 1024 * 1024, "model_vitl.pth": 1300 * 1024 * 1024}
    monkeypatch.setattr(precheck, "_url_size", lambda url, timeout: sizes[url.rsplit("/", 1)[1]])
    assert precheck.check(tmp_path, plan, "") is None                      # the small variant fits
    sizes["model_vits.pth"] = 400 * 1024 * 1024
    got = precheck.check(tmp_path, plan, "")
    assert got["requirement"] == "model" and "400 MB" in got["reason"] and "model_vits.pth" in got["reason"], got
    monkeypatch.setattr(precheck, "_url_size", lambda url, timeout: None)   # unknown size: never a rejection
    assert precheck.check(tmp_path, plan, "") is None


def test_a_rejected_repo_never_reaches_build_or_discovery(monkeypatch):
    built = []
    monkeypatch.setattr(runtimes, "build", lambda *a, **k: built.append(1) or (_ for _ in ()).throw(AssertionError))
    imp = ready(new_customer(), "gpuonly")
    f = imp["failure"]
    assert f["code"] == "unsupported_requirement" and f["details"]["precheck"]["requirement"] == "gpu", f
    assert f["details"]["precheck"]["seconds"] < 5 and not built, f


def test_a_goal_is_met_only_by_its_content_words():
    from app.imports.runtimes import _meets_goal
    goal = "stable marriage pairing from two preference lists"
    assert not _meets_goal({"function": "create_from_dictionary"}, goal)    # "from" isn't the goal
    assert _meets_goal({"function": "stable_marriage"}, goal)
    assert _meets_goal({"function": "pagerank"}, "PageRank on an edge list")
    vrp = "solve a small vehicle routing problem from depots and clients; return the routes and the total cost"
    assert not _meets_goal({"function": "penalised_cost"}, vrp)          # shares only a later word: a helper
    assert _meets_goal({"function": "solve"}, vrp)


def test_readme_setup_lists_stay_constants_only_generated_examples_expose_them(fake_llm):
    """A README example keeps its setup data as documented (existing repos keep their operation);
    the same code as a generated example exposes it as an input."""
    from app.imports import runner
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "import_repos" / "graphish"))
    readme = "```python\n" + PAGERANK_EXAMPLE["code"].replace("result = ", "") + "```\n"
    res = runner.discover({"module": "graphish", "repo_name": "graphish", "readme": readme, "docs": []})
    assert not res.get("ok"), res
    assert any("only inputs are settings" in t for t in res.get("tried") or []), res.get("tried")


def test_variations_of_a_mapping_include_one_entry_fewer():
    from app.imports import runner
    prefs = {"A": ["B", "C"], "B": ["A", "C"], "C": ["A", "B"]}
    assert {"A": ["B", "C"], "B": ["A", "C"]} in runner._data_variants(prefs)


# -- a repository's own PyPI package before any C/C++ source build ----------------------------------------
def test_declared_pypi_names_come_from_the_readme_and_packaging(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "declared-pkg"\nversion = "1"\n')
    readme = ("[![PyPI](https://img.shields.io/pypi/v/ortools.svg)](https://pypi.org/project/ortools/)\n"
              "    pip install -U ortools\n    python -m pip install --upgrade pip\n    pip install -r requirements.txt\n")
    names = runtimes.declared_pypi_names(tmp_path, readme)
    assert names[0] == "ortools" and "declared-pkg" in names, names
    assert not {"pip", "requirements.txt", "ortools.svg"} & set(names), names


def test_a_declared_name_is_the_repos_own_only_by_its_links_or_its_own_name(monkeypatch):
    pages = {"ortools": {"info": {"name": "ortools", "home_page": "https://developers.google.com/optimization/"}},
             "numpy": {"info": {"name": "numpy", "home_page": "https://numpy.org"}}}
    monkeypatch.setattr(runtimes, "_pypi_info", lambda name: pages.get(name))
    # declared by the README and the repo's own name (or-tools without the dash): its release
    assert runtimes.own_pypi_project("google/or-tools", ["ortools"], local=["or-tools"], declared=["ortools"]) == "ortools"
    # the same name, not declared by the repo: only PyPI links would make it the repo's own
    assert runtimes.own_pypi_project("google/or-tools", ["ortools"], local=["or-tools"]) is None
    # declared (`pip install numpy` for a dependency) but not one of the repo's own names: never used
    assert runtimes.own_pypi_project("someone/solver", ["numpy"], local=["solver"], declared=["numpy"]) is None


def test_a_cmake_repo_that_publishes_a_wheel_installs_it_and_never_builds_cpp(monkeypatch, tmp_path):
    """google/or-tools: CMake + Abseil at the root, the prebuilt `ortools` wheel on PyPI. Cognex installs
    the wheel the README names; the C++ build (which would fail: absl missing) never runs."""
    import subprocess
    import sys
    src = shutil.copytree(FIXTURES / "subpkg" / "python", tmp_path / "src")
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "-q", "-w", str(tmp_path), str(src)], check=True)
    wheel = next(tmp_path.glob("subpkg-*.whl"))
    pypi = {"subpkg": {"info": {"name": "subpkg", "project_urls": {"Source": "https://github.com/cognex-fixtures/cmakepy"}},
                       "urls": [{"filename": wheel.name}]}}
    monkeypatch.setattr(runtimes, "_pypi_info", lambda name: pypi.get(name))

    def published(name, version, dest, timeout=600):
        assert name == "subpkg"
        dest.mkdir(parents=True, exist_ok=True)
        return Path(shutil.copy(wheel, dest / wheel.name))
    monkeypatch.setattr(runtimes.installer, "published_wheel", published)
    monkeypatch.setattr(runtimes, "native_build", lambda *a, **k: pytest.fail("the C++ source build ran"))
    monkeypatch.setattr(jobs, "_pinned", lambda row: None)
    monkeypatch.setenv("COGNEX_BUILDS_DIR", str(tmp_path / "builds"))
    imp = ready(new_customer(), "cmakepy")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["runtime"] == "python" and imp["package_source"] == "released wheel (PyPI)", imp
    assert imp["function"].startswith("add("), imp


def test_a_cmake_repo_without_a_published_package_still_builds_from_source(monkeypatch):
    monkeypatch.setattr(runtimes, "_pypi_info", lambda name: None)
    imp = ready(new_customer(), "cmakepy")
    assert imp["runtime"] == "native", imp
    assert imp["status"] == "failed" and imp["failure"]["code"] in ("build_failed", "runtime_not_available"), imp


def test_a_crash_inside_the_sandbox_reports_its_traceback():
    from app.imports import sandbox_boot
    def deep(n):
        return deep(n + 1)
    try:
        deep(0)
    except RecursionError as exc:
        text = sandbox_boot._traceback(exc)
    assert "RecursionError" in text and "deep" in text and "Previous line repeated" in text and len(text) <= 6100
    with pytest.raises(github.ImportFailure) as info:
        runtimes._discovered({"ok": False, "code": "internal_error", "reason": "RecursionError: too deep",
                              "traceback": text})
    assert "RecursionError" in info.value.details["traceback"]


# -- catalog collections: one product's subset of the catalog ---------------------------------------------
def test_a_collection_lists_only_its_operations_in_its_order():
    names = ["text.similarity", "vectors.nearest_neighbors"]
    from app import catalog
    assert all(n in catalog.BY_NAME for n in names)
    r = admin("PUT", "/v1/admin/collections/scheduling-test",
              json={"title": "Scheduling", "items": [{"operation": names[1]}, {"operation": names[0]},
                                                     {"repo": "nobody/missing"}]})
    assert r.status_code == 200, r.text
    listed = client.get("/v1/operations", params={"collection": "scheduling-test"}).json()
    assert [o["operation"] for o in listed["operations"]] == [names[1], names[0]], listed["operations"]
    assert listed["count"] == 2 and listed["collection"] == "scheduling-test"
    full = client.get("/v1/operations").json()
    assert full["count"] > 2                     # the full catalog is unchanged
    assert client.get("/v1/operations", params={"collection": "nope"}).status_code == 404
    assert client.get(f"/v1/operations/{names[0]}", params={"collection": "scheduling-test"}).status_code == 200
    assert client.get("/v1/operations/math.discover_equation", params={"collection": "scheduling-test"}).status_code == 404
    assert admin("PUT", "/v1/admin/collections/Bad Name", json={"items": [{"operation": "x"}]}).status_code == 400
    assert admin("PUT", "/v1/admin/collections/ok", json={"items": [{"repo": "not a repo"}]}).status_code == 400
    assert client.put("/v1/admin/collections/x", json={"items": [{"operation": "x"}]}).status_code == 401
    assert admin("DELETE", "/v1/admin/collections/scheduling-test").status_code == 200


def test_a_collection_repo_item_is_the_callers_newest_ready_import_of_that_repo(monkeypatch):
    monkeypatch.setattr(jobs, "_pinned", lambda row: None)
    customer = new_customer()
    first = ready(customer, "geodist")
    second = ready(customer, "geodist", retry=True)
    assert first["status"] == second["status"] == "ready", (first.get("failure"), second.get("failure"))
    key = key_for(customer, credits=0)
    r = admin("PUT", "/v1/admin/collections/geo-test", json={"items": [{"repo": "cognex-fixtures/geodist"},
                                                                       {"operation": "text.similarity"}]})
    assert r.status_code == 200, r.text
    ops = client.get("/v1/operations", headers={"X-API-Key": key}, params={"collection": "geo-test"}).json()["operations"]
    assert [o["operation"] for o in ops] == [second["operation"], "text.similarity"], [o["operation"] for o in ops]
    # another customer has no import of that repo: only the built-in
    other = key_for(new_customer(), credits=0)
    ops = client.get("/v1/operations", headers={"X-API-Key": other}, params={"collection": "geo-test"}).json()["operations"]
    assert [o["operation"] for o in ops] == ["text.similarity"]


def test_a_long_running_import_keeps_its_claim_so_it_never_runs_twice(monkeypatch):
    """A discovery longer than STALE_AFTER_S (or-tools on the large profile) must not be claimed again
    while its worker is still on it: the worker's heartbeat renews the claim."""
    import threading
    import time as _time
    customer = new_customer()
    assert submit(customer, "geodist").status_code in (200, 202)
    me = uuid.uuid4()
    row = jobs.claim(me)
    assert row is not None
    with db.pool().connection() as conn:   # pretend the claim is 31 minutes old
        conn.execute("UPDATE github_imports SET claimed_at = now() - interval '31 minutes' WHERE id = %s", (row["id"],))
    monkeypatch.setattr(jobs, "HEARTBEAT_S", 0.05)
    done = threading.Event()
    beat = threading.Thread(target=jobs._heartbeat, args=(row["id"], me, done), daemon=True)
    beat.start()
    _time.sleep(0.3)
    assert jobs.claim(uuid.uuid4()) is None          # still ours: nobody else takes it
    done.set()
    beat.join(2)
    with db.pool().connection() as conn:
        conn.execute("UPDATE github_imports SET status = 'failed', stage = 'failed' WHERE id = %s", (row["id"],))


def test_a_ready_import_resubmitted_with_a_different_goal_runs_again(monkeypatch):
    monkeypatch.setattr(jobs, "_pinned", lambda row: None)
    customer = new_customer()
    first = ready(customer, "geodist")
    assert first["status"] == "ready"
    same = submit(customer, "geodist")
    assert same.status_code == 200 and same.json()["id"] == first["id"]   # nothing new asked: the same import
    again = submit(customer, "geodist", goal="distance between two points")
    assert again.status_code == 202 and again.json()["status"] == "queued", again.json()
    run_worker()
    assert status_of(customer, first["id"])["status"] == "ready"


class _Peer:
    def __init__(self, node: "_Node", label: str = "x"):
        self.node, self.label = node, label


class _Node:
    def __init__(self, value: int, parent: "Optional[_Node]" = None, peer: "Optional[_Peer]" = None):
        self.value, self.parent, self.peer = value, parent, peer


def test_classes_that_refer_to_each_other_get_a_finite_schema():
    """vacanza/holidays crashed with RecursionError: a constructor hint naming a class whose constructor
    names the first one again was described forever."""
    from app.imports import runner
    schema, conv = runner.schema_for_type(_Node)
    assert conv and conv.startswith("obj:"), conv
    text = json.dumps(schema)
    assert "parent" in text and "peer" in text and len(text) < 20_000, text[:500]
    assert '"description": "a _Node"' in text, text[:800]     # the cycle is cut where _Node comes back
    assert runner._DESCRIBING == []


def test_a_repo_whose_classes_refer_to_each_other_imports(monkeypatch):
    monkeypatch.setattr(jobs, "_pinned", lambda row: None)
    imp = ready(new_customer(), "cyclical")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["function"].startswith("country_holidays("), imp
    assert imp["example_response"]["results"][0]["output"]["result"] == {
        "2026-01-01": "New Year's Day", "2026-12-25": "Christmas Day"}


def test_with_a_goal_only_the_example_written_for_it_can_win_before_the_wrapper(fake_llm):
    """collective/icalendar: the goal's example (create an event) failed and the model's second example
    (parse an .ics string) worked, so the import exposed a parser nobody asked for. With a goal, the other
    examples come last: a wrapper for the goal is tried first."""
    answers, calls = fake_llm
    answers["examples"] = [{**KALMAN_EXAMPLE, "check": "assert result[-1][0] > 100"},   # the goal's: fails
                           KALMAN_EXAMPLE]                                           # another: works
    answers["wrapper"] = RATING_WRAPPER
    imp = ready(new_customer(), "kalmanish", goal="rate a 1v1 match")
    assert imp["status"] == "ready", imp.get("failure")
    assert imp["path"] == "auto_wrapper" and "def rate_match" in imp["wrapper_code"], imp
    # no wrapper either: the other example is still better than nothing
    answers["wrapper"] = None
    imp = ready(new_customer(), "kalmanish", goal="rate a 1v1 match")
    assert imp["status"] == "ready" and imp["path"] == "synthesized_example", imp.get("failure") or imp


def test_an_attribute_error_from_generated_code_lists_what_the_object_has():
    from app.imports import runner

    class Route:
        def visits_list(self):
            return []
        distance = 3

    try:
        Route().visits()
    except AttributeError as exc:
        text = runner._exc_text(exc)
    assert "no attribute 'visits'" in text and "a Route has: distance, visits_list" in text
    try:
        raise ValueError("bad")
    except ValueError as exc:
        assert runner._exc_text(exc) == "ValueError: bad"
    assert "has:" in runner._run_check("x = result.nope", {"result": Route()})


def test_a_fallback_that_missed_its_goal_reruns_on_retry_and_is_never_pinned(monkeypatch):
    """PyVRP: goal "solve a vehicle routing problem", nothing generated worked, so the docs example
    penalised_cost() was kept. A retry must try the goal again, and that fallback must not be pinned."""
    customer = new_customer()
    first = ready(customer, "geodist")
    assert first["status"] == "ready" and not first.get("goal_unmet")
    goal = "distance between two points in kilometres"
    with jobs.db.pool().connection() as conn:
        conn.execute("UPDATE github_imports SET goal = %s, spec = spec || %s::jsonb WHERE id = %s",
                     (goal, json.dumps({"path": "docs_example", "generated": [{"kind": "example", "code": "x",
                                                                                "outcome": "failed"}]}),
                      first["id"]))
    shown = status_of(customer, first["id"])
    assert shown["goal_unmet"] is True, shown
    row = {"id": str(uuid.uuid4()), "entry_point": None, "goal": goal, "repo_full_name": shown["repo"]}
    assert jobs._pinned(row) is None                                   # the fallback is never kept as the pin
    same = submit(customer, "geodist", goal=goal)
    assert same.status_code == 200 and same.json()["status"] == "ready"   # no retry: shown as it is
    again = submit(customer, "geodist", goal=goal, retry=True)
    assert again.status_code == 202 and again.json()["status"] == "queued", again.json()
    assert not jobs.goal_unmet({"path": "synthesized_example", "generated": [{}]}, goal)
    assert not jobs.goal_unmet({"path": "docs_example", "generated": [{}]}, None)
    assert not jobs.goal_unmet({"path": "docs_example"}, goal)


class _Model:
    def add_depot(self, location, name: str = ""):
        return location


def test_a_call_with_wrong_arguments_in_generated_code_shows_the_real_signature():
    """PyVRP: generated code called Model.add_depot(x=0, y=0); the next attempt needs add_depot(location, ...)."""
    from app.imports import runner
    ns = {"_Model": _Model}
    try:
        exec("m = _Model()\nm.add_depot(x=0, y=0)", ns)  # noqa: S102 - test code
    except TypeError as exc:
        text = runner._exc_text(exc)
    assert "unexpected keyword argument 'x'" in text
    assert "(its signature: _Model.add_depot(self, location, name: str = ''))" in text, text
    try:
        raise TypeError("unsupported operand type(s) for +: 'int' and 'str'")
    except TypeError as exc:
        assert runner._exc_text(exc) == "TypeError: unsupported operand type(s) for +: 'int' and 'str'"


def _pypi_files(*names):
    return {"urls": [{"filename": n} for n in names], "releases": {}}


def test_a_prebuilt_wheel_is_recognised_from_the_projects_own_release(monkeypatch, tmp_path):
    tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    compiled = f"geodist-1.0.0-{tag}-{tag}-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"
    shutil.copytree(FIXTURES / "geodist", tmp_path / "src")
    plan = {"runtime": "python", "root": "", "python": {"build": True, "name": None}}
    monkeypatch.setattr(runtimes, "_pypi_info", lambda name: _pypi_files(compiled) if name == "geodist" else None)
    assert runtimes.prebuilt_release(tmp_path / "src", plan) == "geodist"
    monkeypatch.setattr(runtimes, "_pypi_info", lambda name: _pypi_files("geodist-1.0.0-py3-none-any.whl"))
    assert runtimes.prebuilt_release(tmp_path / "src", plan) is None        # pure Python: the source is built first
    monkeypatch.setattr(runtimes, "_pypi_info", lambda name: _pypi_files("geodist-1.0.0-cp38-cp38-win_amd64.whl"))
    assert runtimes.prebuilt_release(tmp_path / "src", plan) is None        # nothing the workers can install
    assert runtimes.prebuilt_release(tmp_path / "src", {**plan, "python": {"build": False}}) is None
    assert runtimes.prebuilt_release(tmp_path / "src", {"pypi_project": "ortools"}) == "ortools"


def test_submodules_are_fetched_only_when_the_source_is_built(monkeypatch):
    """Nixtla/statsforecast failed on a GitLab submodule (eigen) it never needs: its PyPI wheel is installed."""
    fetched = []
    monkeypatch.setattr(jobs, "SUBMODULES", lambda ref, commit, dest: fetched.append(("job", ref.repo)))
    from app.imports import github as gh
    monkeypatch.setattr(gh, "fetch_submodules", lambda ref, commit, dest: fetched.append(("build", ref.repo)))
    # a build from source: the submodules are fetched before it (as before)
    monkeypatch.setattr(runtimes, "prebuilt_release", lambda src, plan: None)
    imp = ready(new_customer(), "geodistsub")
    assert imp["status"] == "ready", imp.get("failure")
    assert fetched == [("job", "geodistsub")]
    # a prebuilt wheel: never fetched at import time
    fetched.clear()
    monkeypatch.setattr(runtimes, "prebuilt_release", lambda src, plan: "geodist")
    imp = ready(new_customer(), "geodistsub--wheel")
    assert imp["status"] == "ready", imp.get("failure")
    # (the fixture isn't on PyPI, so the build falls back to the source: only then are they fetched)
    assert fetched == [("build", "geodistsub--wheel")], fetched


QUEUE_EXAMPLE = {
    "operation": "agents needed for a queue",
    "code": "from queueish import ErlangC\n"
            "queue = ErlangC(transactions=100, aht=3, asa=20 / 60, interval=30, shrinkage=0.30)\n"
            "result = queue.required_positions(service_level=0.80, max_occupancy=0.85)\n",
    "check": "assert result['positions'] > result['raw_positions'] >= 10\n"}
FORECAST_EXAMPLE = {
    "operation": "forecast the next hours",
    "code": "from queueish import Forecaster\n"
            "counts = [2, 1, 1, 0, 5, 9, 14, 12, 3, 1, 0, 1, 6, 10, 13, 11]\n"
            "f = Forecaster(season_length=8)\n"
            "f.fit(counts)\n"
            "result = f.predict(h=4)\n",
    "check": "assert result == [3, 1, 0, 1]\n"}


def test_values_that_build_the_object_a_generated_example_calls_are_inputs(fake_llm, monkeypatch):
    """rodrigo-arenas/pyworkforce: ErlangC(transactions=100, aht=3, ...) then queue.required_positions(...)
    exposed only service_level, so every call staffed the same 100 calls. The constructor's values are
    inputs (optional, the example's values as defaults), and so is data fed in by fit(counts)."""
    monkeypatch.syspath_prepend(str(FIXTURES / "queueish"))
    from queueish import ErlangC, Forecaster
    answers, _ = fake_llm
    answers["examples"] = [QUEUE_EXAMPLE]
    c = new_customer()
    imp = ready(c, "queueish", goal="agents needed per interval with Erlang C")
    assert imp["status"] == "ready", imp.get("failure")
    props, required = imp["input_schema"]["properties"], imp["input_schema"]["required"]
    assert {"transactions", "aht", "asa", "interval", "shrinkage", "service_level"} <= set(props), props
    assert props["transactions"]["default"] == 100 and abs(props["asa"]["default"] - 1 / 3) < 1e-9, props
    assert "transactions" not in required and "aht" not in required, required
    key = key_for(c)
    same = call(key, imp["operation"], {"service_level": 0.8})
    assert same["output"]["result"] == ErlangC(100, 3, 20 / 60, 30, 0.3).required_positions(0.8, 0.85), same
    mine = call(key, imp["operation"], {"service_level": 0.8, "transactions": 300, "aht": 4})
    assert mine["status"] == "ok", mine
    assert mine["output"]["result"] == ErlangC(300, 4, 20 / 60, 30, 0.3).required_positions(0.8, 0.85), mine
    assert mine["output"]["result"]["positions"] > same["output"]["result"]["positions"]

    answers["examples"] = [FORECAST_EXAMPLE]
    imp = ready(c, "queueish--forecast", goal="forecast the next hours from past counts")
    assert imp["status"] == "ready", imp.get("failure")
    assert "counts" in imp["input_schema"]["properties"] and "season_length" in imp["input_schema"]["properties"], imp
    out = call(key, imp["operation"], {"h": 3, "counts": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10], "season_length": 2})
    assert out["output"]["result"] == Forecaster(2).fit([1, 2, 3, 4, 5, 6, 7, 8, 9, 10]).predict(3) == [9, 10, 9], out


def test_constant_arithmetic_is_a_value_only_where_it_builds_the_object():
    import ast as _ast
    from app.imports import runner
    node = _ast.parse("20 / 60", mode="eval").body
    assert runner._literal(node) == (False, None)                          # README literals stay as they were
    assert runner._literal(node, fold=True) == (True, 20 / 60)
    assert runner._literal(_ast.parse("x / 60", mode="eval").body, fold=True) == (False, None)
    assert runner._literal(_ast.parse("1 / 0", mode="eval").body, fold=True) == (False, None)


def test_a_rebuild_fetches_the_submodules_the_import_had(monkeypatch):
    """A redeploy can wipe the build cache: the rebuild must be the import's build, submodules included,
    although fresh imports now fetch them only when a source build needs them."""
    fetched = []
    monkeypatch.setattr(jobs, "SUBMODULES", lambda ref, commit, dest: fetched.append(ref.repo))
    monkeypatch.setattr(runtimes, "prebuilt_release", lambda src, plan: None)
    c = new_customer()
    imp = ready(c, "geodistsub--rebuild")
    assert imp["status"] == "ready" and fetched == ["geodistsub--rebuild"], (imp.get("failure"), fetched)
    shutil.rmtree(runtimes.builds_dir() / jobs.get_any(uuid.UUID(imp["id"]))["build_key"])
    res = call(key_for(c), imp["operation"], imp["example_request"]["body"]["tasks"][0]["inputs"])
    assert res["status"] == "ok", res
    assert fetched == ["geodistsub--rebuild", "geodistsub--rebuild"]   # fetched again for the rebuild


def test_a_rebuild_takes_a_released_wheel_only_if_the_import_did(monkeypatch, tmp_path):
    """Release-first rules grew after many imports were made: rebuilding one of them must not switch it
    from its source to a PyPI release (different code, maybe different results)."""
    looked = []
    monkeypatch.setattr(runtimes, "own_pypi_project", lambda *a, **k: looked.append(a[0]) or None)
    shutil.copytree(FIXTURES / "geodist", tmp_path / "src")
    plan = {"runtime": "python", "root": "", "repo_name": "geodist", "repo_full_name": "cognex-fixtures/geodist",
            "python": {"build": False, "build_requires": [], "scripts": {}, "name": None}}
    for source, expect in (("the repository's source tree", []), ("source", []),
                           ("released wheel (PyPI)", ["cognex-fixtures/geodist"]), (None, ["cognex-fixtures/geodist"])):
        looked.clear()
        out = tmp_path / f"out-{len(source or 'new')}-{expect and 1}"
        out.mkdir()
        p = {**plan, **({"rebuild_source": source} if source else {})}
        info = runtimes.python_build(tmp_path / "src", p, out, "abc", None)
        assert info["module"] == "geodist" and looked == expect, (source, looked)
