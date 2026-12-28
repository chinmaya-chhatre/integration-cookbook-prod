"""Failure evidence, bounded retries and capture replay across the tracing pipeline."""

import json

import pytest
from trace_failure_support import event, replay, restart, submit

from common.mocks.base import Reply


def test_intake_outage_replay_and_duplicate_keep_one_target_write(trace_pipeline):
    p = trace_pipeline
    p.intake.fail_next(p.attempts, status=503)
    capture_id = submit(p, event())
    assert [f["status_code"] for f in p.captures.list_forwards(capture_id)] == [503] * p.attempts
    assert not p.target.requests
    assert p.server.tracer.evidence("contact-1") is None
    [dead] = p.hooks.get("/api/dead-letters").json()
    assert (dead["event_id"], dead["rule"], dead["resendable"]) == (capture_id, "trace-event", True)

    assert replay(p, capture_id) == 200
    before = p.server.tracer.evidence("contact-1")
    assert before["state"] == "confirmed"
    assert p.hooks.get("/api/dead-letters").json() == []
    restart(p)
    assert replay(p, capture_id) == 200
    after = p.server.tracer.evidence("contact-1")
    assert after["attempts"] == before["attempts"]
    assert after["deliveries"] == before["deliveries"] + 1
    assert len(p.target.requests) == len(p.target.contacts) == 1
    assert p.captures.get(capture_id)["body"] == json.dumps(event(), separators=(",", ":"), sort_keys=True)


def test_rate_limit_wait_survives_restart_and_replay_confirms_once(trace_pipeline):
    p = trace_pipeline
    p.target.rate_limit_next(retry_after=7)
    capture_id = submit(p, event())
    first = p.server.tracer.evidence("contact-1")
    assert (first["state"], first["next_retry"]) == ("retryable", 1007)
    assert len(first["attempts"]) == len(p.target.requests) == 1
    assert first["attempts"][0]["target_status"] == 429

    restart(p)
    p.clock.now = 1006
    assert replay(p, capture_id) == 503
    assert len(p.target.requests) == 1
    p.clock.now = 1007
    assert replay(p, capture_id) == 200
    after = p.server.tracer.evidence("contact-1")
    assert after["state"] == "confirmed"
    assert [a["outcome"] for a in after["attempts"]] == ["retryable", "confirmed"]
    assert len({a["attempt_id"] for a in after["attempts"]}) == 2
    assert {r.headers["idempotency-key"] for r in p.target.requests} == {first["operation_key"]}
    assert {r.headers["x-correlation-id"] for r in p.target.requests} == {"customer-1"}
    assert len(p.target.contacts) == 1
    assert replay(p, capture_id) == 200
    assert len(p.target.requests) == 2
    assert [r["outcome"] for r in p.records] == ["retryable", "confirmed"]


def test_persistent_rate_limit_exhausts_durable_attempt_budget(trace_pipeline):
    p = trace_pipeline
    p.target.rate_limit_next(4, retry_after=1)
    capture_id = submit(p, event())
    for expected in (2, 3, 4):
        p.clock.now += 1
        restart(p)
        assert replay(p, capture_id) == (409 if expected == 4 else 503)
        assert len(p.target.requests) == expected
    result = restart(p).evidence("contact-1")
    assert result["state"] == "failed"
    assert len(result["attempts"]) == 4
    p.clock.now += 3601
    assert replay(p, capture_id) == 409
    assert len(p.target.requests) == 4 and not p.target.contacts
    assert 'outcome="failed"} 1' in p.server.tracer.metrics().decode()


def test_target_500_preserves_uncertainty_after_service_recovers(trace_pipeline):
    p = trace_pipeline
    p.target.fail_next(status=500)
    capture_id = submit(p, event())
    result = p.server.tracer.evidence("contact-1")
    assert result["state"] == "uncertain"
    assert result["attempts"][0]["target_status"] == 500
    restart(p)
    assert replay(p, capture_id) == 409
    assert len(p.target.requests) == 1 and not p.target.contacts
    assert p.server.tracer.evidence("contact-1")["attempts"] == result["attempts"]


def test_lost_reply_after_target_write_is_reconciled_without_blind_replay(trace_pipeline):
    p = trace_pipeline

    def lose_reply(*args):
        p.core.send(*args)
        raise TimeoutError("private upstream response details")

    p.server.tracer = p.core.Tracer(p.config, transport=lose_reply, log=p.records.append)
    capture_id = submit(p, event())
    result = p.server.tracer.evidence("contact-1")
    assert result["state"] == "uncertain"
    assert result["attempts"][0]["target_status"] is None
    assert p.target.contacts[result["operation_key"]]["event_id"] == "contact-1"
    restart(p)
    assert replay(p, capture_id) == 409
    assert len(p.target.requests) == len(p.target.contacts) == 1
    telemetry = json.dumps(result) + json.dumps(p.records) + p.server.tracer.metrics().decode()
    for secret in ("private upstream response details", "example@example.test", p.config.target_token):
        assert secret not in telemetry


@pytest.mark.parametrize(
    "reply",
    [
        Reply(302, {}, {"Location": "http://127.0.0.1:1/redirect"}),
        Reply(201, {"id": "wrong-contact", "email": "private@example.test"}),
        Reply(429, {}, {"Retry-After": "tomorrow"}),
        Reply(429, {}, {"Retry-After": "3601"}),
    ],
)
def test_unusable_target_response_remains_uncertain_across_replay(trace_pipeline, reply):
    p = trace_pipeline
    p.target.next_reply = reply
    capture_id = submit(p, event())
    before = p.server.tracer.evidence("contact-1")
    assert before["state"] == "uncertain"
    assert before["attempts"][0]["target_status"] == reply.status
    restart(p)
    assert replay(p, capture_id) == 409
    assert len(p.target.requests) == 1
    assert p.server.tracer.evidence("contact-1")["attempts"] == before["attempts"]


def test_reordered_distinct_events_and_conflicting_duplicate_keep_separate_evidence(trace_pipeline):
    p = trace_pipeline
    newer = event("contact-2", name="Newer arrival")
    older = event("contact-1", name="Delayed arrival")
    newer_capture = submit(p, newer)
    older_capture = submit(p, older)
    first = p.server.tracer.evidence("contact-1")
    second = p.server.tracer.evidence("contact-2")
    assert first["state"] == second["state"] == "confirmed"
    assert first["correlation_id"] == second["correlation_id"] == "customer-1"
    assert first["operation_key"] != second["operation_key"]
    assert first["attempts"][0]["attempt_id"] != second["attempts"][0]["attempt_id"]
    assert len(p.target.contacts) == 2

    restart(p)
    assert replay(p, older_capture) == replay(p, newer_capture) == 200
    conflicting = submit(p, event("contact-1", correlation_id="another-customer", name="Changed"))
    assert [f["status_code"] for f in p.captures.list_forwards(conflicting)] == [409]
    assert p.server.tracer.evidence("contact-1")["correlation_id"] == "customer-1"
    assert len(p.target.requests) == 2
