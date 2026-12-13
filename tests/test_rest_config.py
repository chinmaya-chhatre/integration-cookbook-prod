"""Executable configuration contracts for the REST client."""

import base64
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from urllib.parse import urlencode

import pytest
import yaml

from scripts.list_recipes import recipes

ROOT = Path(__file__).resolve().parents[1]
RECIPE = ROOT / "recipes" / "customer-rest-api-client"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, RECIPE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


settings_module = load("rest_config_settings", "settings.py")


@pytest.fixture
def configured(tmp_path, monkeypatch):
    for line in (RECIPE / "recipe.env").read_text().splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("REST_STATE_DB", str(tmp_path / "state.sqlite3"))
    return settings_module.load_settings()


@pytest.fixture
def runtime(configured, monkeypatch):
    monkeypatch.syspath_prepend(str(RECIPE))
    module = load("rest_config_bootstrap", "bootstrap.py")
    module.initialize(configured)
    return module


@pytest.mark.parametrize(
    "key,value",
    [
        ("SOURCE_ORIGIN", "http://source.evil.test:9000"),
        ("SOURCE_ORIGIN", "http://crm:9000"),
        ("SOURCE_ORIGIN", "https://user:secret@example.test"),
        ("SOURCE_ORIGIN", "https://example.test/path"),
        ("SOURCE_ORIGIN", "https://example.test?token=bad"),
        ("SOURCE_ORIGIN", "https://example.test#bad"),
        ("SOURCE_ORIGIN", "https://example.test:bad"),
        ("SOURCE_ORIGIN", "https://example.test:0"),
        ("SOURCE_ORIGIN", "file:///tmp/api"),
        ("SOURCE_ORIGIN", "https://example.test\\@evil.test"),
        ("TARGET_ORIGIN", "http://source:9000"),
        ("ALLOW_LOCAL_HTTP", "yes"),
        ("ALLOW_LOCAL_HTTP", "false"),
        ("SOURCE_CLIENT_SECRET", ""),
        ("SOURCE_CLIENT_SECRET", " secret "),
        ("TARGET_CLIENT_ID", "cookbook-reader"),
        ("PAGE_SIZE", "0"),
        ("PAGE_SIZE", "101"),
        ("MAX_ATTEMPTS", "11"),
        ("MAX_ATTEMPTS", "1.5"),
        ("MAX_ATTEMPTS", "-1"),
        ("MAX_RESPONSE_BYTES", "10485761"),
        ("REQUEST_TIMEOUT_SECONDS", "60"),
        ("IDEMPOTENCY_WINDOW_SECONDS", "120"),
    ],
)
def test_invalid_settings_fail_before_startup(configured, monkeypatch, key, value):
    if key == "REQUEST_TIMEOUT_SECONDS":
        monkeypatch.setenv("REST_JOB_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("REST_" + key, value)
    with pytest.raises(ValueError):
        settings_module.load_settings()


def test_https_and_explicit_local_origins_and_secret_redaction(configured, monkeypatch):
    assert configured.page_size == 2 and configured.max_attempts == 4
    assert configured.source_client_secret not in repr(configured)
    assert configured.target_client_secret not in repr(configured)
    monkeypatch.setenv("REST_SOURCE_ORIGIN", "https://source.example.test")
    monkeypatch.setenv("REST_TARGET_ORIGIN", "https://crm.example.test")
    monkeypatch.setenv("REST_ALLOW_LOCAL_HTTP", "false")
    assert settings_module.load_settings().source_origin == "https://source.example.test"


def test_intake_commits_duplicate_identity_and_rejects_conflicts(runtime, configured):
    def accept(group):
        body = json.dumps({"job_id": "demo-1", "account_group": group}).encode()
        return runtime.dispatch("worker", configured, "POST", "/jobs", {}, body)

    code, status = accept("demo")
    assert code == 202 and status["state"] == "queued" and status["executor_available"]
    runtime.initialize(configured)  # a process reopening the same database retains the job
    assert accept("demo")[0] == 202
    assert accept("other")[0] == 409
    with sqlite3.connect(configured.state_db) as db:
        assert db.execute("SELECT id, group_name FROM jobs").fetchall() == [("demo-1", "demo")]
    code, status = runtime.dispatch("worker", configured, "GET", "/jobs/demo-1", {}, b"")
    assert code == 200 and status["state"] == "queued" and status["executor_available"]


@pytest.mark.parametrize("body", [b"[]", b"null", b"{", b"{}", b'{"job_id":"x","account_group":5}'])
def test_invalid_job_cannot_be_accepted(runtime, configured, body):
    assert runtime.dispatch("worker", configured, "POST", "/jobs", {}, body)[0] == 400


def token_headers(configured, role):
    source = role == "source"
    client = configured.source_client_id if source else configured.target_client_id
    secret = configured.source_client_secret if source else configured.target_client_secret
    scope = configured.source_scope if source else configured.target_scope
    headers = {"Authorization": "Basic " + base64.b64encode(f"{client}:{secret}".encode()).decode()}
    body = urlencode({"grant_type": "client_credentials", "scope": scope}).encode()
    return headers, body


def test_oauth_clients_scopes_and_bearer_tokens_are_isolated(runtime, configured):
    for role, other in (("source", "crm"), ("crm", "source")):
        headers, body = token_headers(configured, role)

        def call(service, data, headers=headers):
            return runtime.dispatch(service, configured, "POST", "/oauth/token", headers, data)

        code, token = call(role, body)
        assert code == 200 and token["token_type"] == "Bearer" and token["expires_in"] == 60
        assert call(other, body)[0] == 401
        assert call(role, b"grant_type=password&scope=wrong")[0] == 400
    assert runtime.dispatch("source", configured, "GET", "/v1/customers?group=demo", {}, b"")[0] == 401
    bad = {"Authorization": "Bearer cookbook-target-token"}
    assert runtime.dispatch("source", configured, "GET", "/v1/customers?group=demo", bad, b"")[0] == 401


def test_mock_pagination_and_durable_exact_byte_write_replay(runtime, configured):
    headers = {"Authorization": "Bearer cookbook-source-token"}
    code, first = runtime.dispatch("source", configured, "GET", "/v1/customers?group=demo", headers, b"")
    assert code == 200 and first["next_cursor"] == "page-two"
    path = "/v1/customers?group=demo&cursor=" + first["next_cursor"]
    code, last = runtime.dispatch("source", configured, "GET", path, headers, b"")
    assert code == 200 and last["next_cursor"] is None
    assert first["items"][0]["id"] != last["items"][0]["id"]
    headers = {"Authorization": "Bearer cookbook-target-token", "Idempotency-Key": "customer:acct-1:1"}
    body = b'{"id":"acct-1","name":"Demo"}'

    def write(data):
        return runtime.dispatch("crm", configured, "POST", "/v1/contacts", headers, data)

    code, stored = write(body)
    assert code == 201
    runtime.initialize(configured)
    assert write(body) == (200, stored)
    assert write(b'{"id":"acct-1","name":"Changed"}')[0] == 409
    with sqlite3.connect(configured.state_db) as db:
        assert db.execute("SELECT count(*) FROM writes").fetchone()[0] == 1


def test_rules_and_stack_keep_private_services_durable_and_pinned():
    from hookscope.rules import parse_rules

    rule = parse_rules(json.loads((RECIPE / "rules.json").read_text()))[0]
    assert rule.matches({"source": "generic", "verification": "valid"})
    for verification in ("invalid", "unsigned"):
        assert not rule.matches({"source": "generic", "verification": verification})
    assert rule.target_url == "http://worker:8080/jobs"
    services = yaml.safe_load((RECIPE / "docker-compose.yml").read_text())["services"]
    for name in ("worker", "source", "crm"):
        assert not services[name].get("ports")
        assert "healthcheck" in services[name]
    assert services["worker"]["volumes"] == ["rest-jobs:/data"]
    assert services["crm"]["volumes"] == ["rest-contacts:/data"]
    assert set(services["worker"]["depends_on"]) == {"source", "crm"}
    assert set(services["hookscope"]["depends_on"]) == {"worker"}
    base = yaml.safe_load((ROOT / "docker-compose.base.yml").read_text())
    assert base["services"]["hookscope"]["build"]["context"].endswith(
        "#b4e012c304ea69ca29fd544ab0ab2864e5cf11f6"
    )
    assert RECIPE.name in recipes(ROOT)
