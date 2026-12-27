"""Exercise tracing through real HTTP boundaries and durable state."""

import importlib.util
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path

import pytest

from common.mocks.crm import CrmMock
from common.signing import generic

ROOT = Path(__file__).resolve().parents[1]
RECIPE = ROOT / "recipes" / "trace-an-integration"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, RECIPE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


settings = load("trace_core_settings", "settings.py")
core = load("trace_core_module", "trace_core.py")


@pytest.fixture
def stack(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "settings", settings)
    monkeypatch.setitem(sys.modules, "trace_core", core)
    runtime = load("trace_http_runtime", "bootstrap.py")
    with CrmMock() as target:
        cfg = settings.Settings(
            str(tmp_path / "trace.db"), target.url, "secret-token", trigger_secret="secret"
        )
        tracer = core.Tracer(cfg)
        server = runtime.ThreadingHTTPServer(("127.0.0.1", 0), runtime.Handler)
        server.tracer = tracer
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield cfg, tracer, target, server
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


def body(**changes):
    return json.dumps(
        {
            "event_id": "evt-1",
            "correlation_id": "corr-1",
            "event_type": "contact.upsert",
            "schema_version": 1,
            "payload": {"name": "Example", "email": "example@example.test"},
            **changes,
        }
    ).encode()


def test_signed_http_contact_write_and_durable_evidence(stack):
    cfg, tracer, target, server = stack
    request = generic(body(), cfg.trigger_secret)
    connection = HTTPConnection(*server.server_address, timeout=3)
    try:
        connection.request(
            "POST", "/events", request.body, {**request.all_headers(), "X-Correlation-ID": "untrusted-header"}
        )
        response = connection.getresponse()
        assert response.status == 200
        result = json.loads(response.read())
        assert result["state"] == "confirmed"
        assert result["correlation_id"] == "corr-1"
        assert result["operation_key"] in target.contacts
        actual = target.requests[0]
        assert actual.headers["x-correlation-id"] == "corr-1"
        assert actual.headers["x-attempt-id"] == result["attempts"][0]["attempt_id"]
        assert actual.headers["idempotency-key"] == result["operation_key"]
        assert actual.json()["email"] == "example@example.test"

        connection.request("GET", "/events/evt-1")
        response = connection.getresponse()
        assert response.status == 200 and json.loads(response.read()) == result
        assert "example@example.test" not in json.dumps(result)
        restarted = core.Tracer(cfg)
        assert restarted.process(body())[0] == 200
        assert len(target.requests) == 1
        assert restarted.evidence("evt-1")["deliveries"] == 2
    finally:
        connection.close()


@pytest.mark.parametrize(
    "change",
    [
        {"event_id": "evt\ninjected"},
        {"correlation_id": "a" * 129},
        {"schema_version": True},
        {"schema_version": 2},
        {"payload": []},
        {"extra": "unexpected"},
    ],
)
def test_invalid_envelope_never_writes(stack, change):
    _, tracer, target, _ = stack
    assert tracer.process(body(**change)) == (400, {"error": "invalid_event"})
    assert not target.requests


def test_payload_or_correlation_conflicts_preserve_original(stack):
    _, tracer, target, _ = stack
    assert tracer.process(body())[0] == 200
    assert tracer.process(body(correlation_id="other"))[0] == 409
    assert tracer.process(body(payload={"name": "changed", "email": "new@example.test"}))[0] == 409
    assert len(target.requests) == 1
    assert tracer.evidence("evt-1")["correlation_id"] == "corr-1"


def test_retry_schedule_and_attempt_budget_survive_restart(stack, monkeypatch):
    cfg, tracer, target, _ = stack
    now = [1000]
    monkeypatch.setattr(core.time, "time", lambda: now[0])
    target.rate_limit_next(4, retry_after=10)
    assert tracer.process(body())[0] == 503
    assert tracer.process(body())[0] == 503
    assert len(target.requests) == 1
    for _ in range(3):
        now[0] += 10
        core.Tracer(cfg).process(body())
    assert tracer.evidence("evt-1")["state"] == "failed"
    assert len({r.headers["x-attempt-id"] for r in target.requests}) == 4
    assert len({r.headers["idempotency-key"] for r in target.requests}) == 1
    assert tracer.process(body())[0] == 409 and len(target.requests) == 4


def test_lost_target_response_preserves_uncertainty(stack):
    cfg, _, target, _ = stack

    def lost(*args):
        core.send(*args)
        raise TimeoutError("upstream text with sensitive data")

    tracer = core.Tracer(cfg, transport=lost)
    assert tracer.process(body())[1]["state"] == "uncertain"
    assert core.Tracer(cfg).process(body())[0] == 409
    assert len(target.contacts) == len(target.requests) == 1


def test_concurrent_duplicate_can_only_start_one_write(stack):
    cfg, _, target, _ = stack
    target.slow_next(seconds=0.15)
    with ThreadPoolExecutor(max_workers=5) as pool:
        replies = list(pool.map(lambda _: core.Tracer(cfg).process(body())[0], range(5)))
    assert 200 in replies and set(replies) <= {200, 503}
    assert len(target.requests) == 1


def test_metrics_and_log_sink_failure_cannot_change_confirmation(stack):
    cfg, _, target, _ = stack

    def unavailable(_):
        raise OSError("log collection unavailable")

    tracer = core.Tracer(cfg, log=unavailable)
    assert tracer.process(body())[1]["state"] == "confirmed"
    assert len(target.requests) == 1
    text = tracer.metrics().decode()
    assert 'outcome="confirmed"} 1' in text
    assert "evt-1" not in text and "corr-1" not in text and "secret-token" not in text


def test_unsigned_body_never_reaches_target(stack):
    _, _, target, server = stack
    connection = HTTPConnection(*server.server_address, timeout=3)
    try:
        connection.request("POST", "/events", body(), {"Content-Type": "application/json"})
        response = connection.getresponse()
        assert response.status == 401
        assert json.loads(response.read()) == {"error": "invalid_signature"}
        assert not target.requests
    finally:
        connection.close()


def test_changed_target_is_a_conflict(stack):
    cfg, tracer, target, _ = stack
    tracer.process(body())
    changed = core.Tracer(replace(cfg, target_origin="https://other.test"))
    assert changed.process(body())[0] == 409
    assert len(target.requests) == 1


def test_logs_include_only_validated_identity_and_outcome(stack):
    cfg, _, _, _ = stack
    records = []
    tracer = core.Tracer(cfg, log=records.append)
    tracer.process(body())
    assert len(records) == 1
    assert records[0]["event_id"] == "evt-1" and records[0]["correlation_id"] == "corr-1"
    serialized = json.dumps(records)
    assert "example@example.test" not in serialized and cfg.target_token not in serialized
    assert records[0]["outcome"] == "confirmed" and records[0]["elapsed_seconds"] >= 0


def test_server_failure_stays_uncertain_and_raw_error_is_not_stored(stack):
    cfg, _, target, _ = stack
    target.fail_next(status=500)
    tracer = core.Tracer(cfg)
    status, result = tracer.process(body())
    assert status == 409 and result["state"] == "uncertain"
    assert result["attempts"][0]["target_status"] == 500
    assert core.Tracer(cfg).process(body())[0] == 409
    assert len(target.requests) == 1


def test_duplicate_json_key_is_rejected(stack):
    _, tracer, target, _ = stack
    value = body().replace(b'"event_id": "evt-1"', b'"event_id": "evt-1", "event_id": "evt-2"')
    assert tracer.process(value)[0] == 400
    assert not target.requests


def test_signed_scenario_fixtures_keep_traces_distinct_and_durable(stack):
    cfg, _, target, server = stack
    records = []
    server.tracer = core.Tracer(cfg, log=records.append)
    confirmed = {}
    for name in ("new-contact", "unicode-contact", "independent-contact"):
        raw = (RECIPE / "fixtures" / (name + ".json")).read_bytes()
        event = json.loads(raw)
        signed = generic(raw, cfg.trigger_secret)
        connection = HTTPConnection(*server.server_address, timeout=3)
        try:
            connection.request(
                "POST",
                "/events",
                signed.body,
                {**signed.all_headers(), "X-Correlation-ID": "transport-only"},
            )
            response = connection.getresponse()
            assert response.status == 200
            result = json.loads(response.read())
        finally:
            connection.close()
        assert result["state"] == "confirmed"
        assert result["event_id"] == event["event_id"]
        assert result["correlation_id"] == event["correlation_id"]
        assert len(result["attempts"]) == 1
        attempt = result["attempts"][0]
        assert attempt["outcome"] == "confirmed" and attempt["target_status"] == 201
        assert attempt["elapsed_seconds"] >= 0
        actual = target.requests[-1]
        assert actual.headers["x-correlation-id"] == event["correlation_id"]
        assert actual.headers["x-attempt-id"] == attempt["attempt_id"]
        assert actual.headers["idempotency-key"] == result["operation_key"]
        assert target.contacts[result["operation_key"]] == {
            **event["payload"],
            "event_id": event["event_id"],
            "correlation_id": event["correlation_id"],
            "id": result["operation_key"],
        }
        confirmed[event["event_id"]] = (raw, result)

    assert len(target.contacts) == len(target.requests) == 3
    assert len({r["attempt_id"] for r in records}) == 3
    assert {r["correlation_id"] for r in records} == {
        "onboarding-acme-2026",
        "renewal-north-2026",
    }
    restarted = core.Tracer(cfg)
    for event_id, (raw, result) in confirmed.items():
        assert restarted.evidence(event_id) == result
        status, replayed = restarted.process(raw)
        assert status == 200 and replayed["deliveries"] == 2
        assert replayed["attempts"] == result["attempts"]
    assert len(target.requests) == 3
    metrics = restarted.metrics().decode()
    assert 'outcome="confirmed"} 3' in metrics
    assert "cookbook_trace_target_duration_seconds_count 3" in metrics
    serialized = json.dumps(records) + json.dumps([v[1] for v in confirmed.values()]) + metrics
    for raw, _ in confirmed.values():
        for value in json.loads(raw)["payload"].values():
            assert value not in serialized
    assert cfg.target_token not in serialized and cfg.trigger_secret not in serialized
