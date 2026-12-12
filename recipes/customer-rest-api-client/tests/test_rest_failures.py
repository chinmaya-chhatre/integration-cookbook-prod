"""HTTP failure exercises retain signed job identity and confirmed CRM progress."""

import json
import sqlite3
import time

import pytest
from rest_sync_support import job_status, submit

from common import fixtures
from common.mocks.base import Reply


def contact_requests(pipeline):
    return [request for request in pipeline.crm.requests if request.path == "/v1/contacts"]


def confirmed_writes(pipeline):
    with sqlite3.connect(pipeline.crm.settings.state_db) as db:
        return db.execute("SELECT count(*) FROM writes").fetchone()[0]


def assert_completed(pipeline, trigger):
    result = job_status(pipeline, trigger["job_id"])
    assert (result["state"], result["pages"], result["contacts"], result["error"]) == (
        "completed",
        3,
        5,
        None,
    )
    assert confirmed_writes(pipeline) == 5


@pytest.mark.parametrize("status", [429, 500])
def test_target_recovers_with_same_write_identity_and_observed_backoff(pipeline, status):
    p = pipeline
    submit(p, p.case["trigger"])
    # Prime the separate target token so the injected failure reaches a contact write.
    p.executor.client.token("target", time.time() + 120)
    if status == 429:
        p.crm.rate_limit_next(retry_after=2)
    else:
        p.crm.fail_next(status=500)
    waits = []
    p.executor.client.sleep = waits.append
    p.executor.client.jitter = lambda: 0
    assert p.executor.run_once()
    assert_completed(p, p.case["trigger"])
    writes = contact_requests(p)
    assert len(writes) == 6 and writes[0].faulted
    assert writes[0].headers["idempotency-key"] == writes[1].headers["idempotency-key"]
    assert writes[0].body == writes[1].body
    assert waits == ([2] if status == 429 else [1])


def test_repeated_signed_trigger_before_and_after_completion_keeps_one_job(pipeline):
    p = pipeline
    for _ in range(2):
        submit(p, p.case["trigger"])
    assert p.executor.run_once()
    submit(p, p.case["trigger"])
    assert not p.executor.run_once()
    assert_completed(p, p.case["trigger"])
    assert len(contact_requests(p)) == 5
    with sqlite3.connect(p.settings.state_db) as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    assert len(p.worker.requests) >= 3


def test_out_of_order_job_triggers_share_the_same_record_revision_operations(pipeline):
    p = pipeline
    later = {**p.case["trigger"], "job_id": "sync_2026_12_11_later"}
    earlier = {**p.case["trigger"], "job_id": "sync_2026_12_11_earlier"}
    submit(p, later)
    submit(p, earlier)
    assert p.executor.run_once()
    assert_completed(p, later)
    assert job_status(p, earlier["job_id"])["state"] == "queued"
    assert p.executor.run_once()
    assert_completed(p, earlier)
    assert len(contact_requests(p)) == 5


def test_restart_after_crm_commit_replays_stored_page_with_identical_key_and_bytes(pipeline):
    p = pipeline
    submit(p, p.case["trigger"])
    send = p.executor.client.transport

    def crash_after_commit(method, url, headers, body, timeout, maximum):
        response = send(method, url, headers, body, timeout, maximum)
        if url.endswith("/v1/contacts"):
            assert response.status == 201
            raise SystemExit("simulated process exit after remote commit")
        return response

    p.executor.client.transport = crash_after_commit
    with pytest.raises(SystemExit):
        p.executor.run_once()
    original = p.executor.read_job(p.case["trigger"]["job_id"])
    assert original["state"] == "running" and original["pages"] == 0 and original["page"]
    assert confirmed_writes(p) == 1
    # A moving source must not change the already-persisted first page on recovery.
    p.case["pages"][0]["response"]["items"][0]["name"] = "Changed after first fetch"
    recovered = type(p.executor)(p.settings)
    assert recovered.run_once()
    assert_completed(p, p.case["trigger"])
    assert recovered.read_job(p.case["trigger"]["job_id"])["deadline"] == original["deadline"]
    writes = contact_requests(p)
    assert len(writes) == 6
    assert writes[0].body == writes[1].body
    assert writes[0].headers["idempotency-key"] == writes[1].headers["idempotency-key"]
    assert json.loads(writes[1].body) == p.case["expected_contacts"][0]
    assert len([r for r in p.source.requests if r.method == "GET"]) == 3


def test_signed_job_resumes_after_target_outage_without_repeating_confirmed_page(pipeline, monkeypatch):
    p = pipeline
    submit(p, p.case["trigger"])
    target = p.crm.handle
    blocked_id = p.case["expected_contacts"][2]["id"]

    def unavailable(method, path, headers, body):
        if path == "/v1/contacts" and json.loads(body)["id"] == blocked_id:
            return Reply(503, {"error": "maintenance"})
        return target(method, path, headers, body)

    monkeypatch.setattr(p.crm, "handle", unavailable)

    def process_stops_during_backoff(delay):
        raise SystemExit("simulated worker exit while target is unavailable")

    p.executor.client.sleep = process_stops_during_backoff
    with pytest.raises(SystemExit):
        p.executor.run_once()
    before = job_status(p, p.case["trigger"]["job_id"])
    assert (before["state"], before["pages"], before["contacts"]) == ("running", 1, 2)
    monkeypatch.setattr(p.crm, "handle", target)
    assert type(p.executor)(p.settings).run_once()
    assert_completed(p, p.case["trigger"])
    writes = contact_requests(p)
    assert len(writes) == 6
    assert writes[2].body == writes[3].body
    assert writes[2].headers["idempotency-key"] == writes[3].headers["idempotency-key"]
    assert len([r for r in p.source.requests if r.method == "GET"]) == 3


@pytest.mark.parametrize("problem", ["cursor_repeated", "invalid_record"])
def test_invalid_second_page_preserves_only_first_page_confirmations(pipeline, problem):
    p = pipeline
    page = p.case["pages"][1]["response"]
    if problem == "cursor_repeated":
        page["next_cursor"] = p.case["pages"][1]["cursor"]
    else:
        del page["items"][1]["revision"]
    submit(p, p.case["trigger"])
    assert p.executor.run_once()
    result = job_status(p, p.case["trigger"]["job_id"])
    assert (result["state"], result["pages"], result["contacts"], result["error"]) == (
        "failed",
        1,
        2,
        problem,
    )
    assert confirmed_writes(p) == 2
    assert [r.json() for r in contact_requests(p)] == p.case["expected_contacts"][:2]
    assert len([r for r in p.source.requests if r.method == "GET"]) == 2


@pytest.mark.parametrize("status", [400, 403, 409])
def test_permanent_target_rejection_stops_at_last_confirmed_page(pipeline, monkeypatch, status):
    p = pipeline
    target = p.crm.handle
    rejected_id = p.case["expected_contacts"][2]["id"]

    def reject(method, path, headers, body):
        if path == "/v1/contacts" and json.loads(body)["id"] == rejected_id:
            return Reply(status, {"error": "sensitive upstream detail"})
        return target(method, path, headers, body)

    monkeypatch.setattr(p.crm, "handle", reject)
    submit(p, p.case["trigger"])
    assert p.executor.run_once()
    result = job_status(p, p.case["trigger"]["job_id"])
    # An attempted write without a confirmed result remains visible for reconciliation.
    assert (result["state"], result["pages"], result["contacts"], result["error"]) == (
        "uncertain",
        1,
        2,
        "api_rejected",
    )
    assert confirmed_writes(p) == 2 and len(contact_requests(p)) == 3
    submit(p, p.case["trigger"])
    assert not p.executor.run_once()
    assert len(contact_requests(p)) == 3
    assert "sensitive upstream detail" not in json.dumps(job_status(p, p.case["trigger"]["job_id"]))


def test_exhausted_target_retry_budget_does_not_claim_business_completion(pipeline):
    p = pipeline
    submit(p, p.case["trigger"])
    p.executor.client.token("target", time.time() + 120)
    p.crm.fail_next(p.settings.max_attempts, status=500)
    waits = []
    p.executor.client.sleep = waits.append
    p.executor.client.jitter = lambda: 0
    assert p.executor.run_once()
    result = job_status(p, p.case["trigger"]["job_id"])
    assert (result["state"], result["pages"], result["contacts"], result["error"]) == (
        "uncertain",
        0,
        0,
        "api_attempts_exhausted",
    )
    writes = contact_requests(p)
    assert len(writes) == p.settings.max_attempts
    assert len({r.headers["idempotency-key"] for r in writes}) == 1
    assert len({r.body for r in writes}) == 1
    assert waits == [1, 2, 4] and confirmed_writes(p) == 0
    assert not type(p.executor)(p.settings).run_once()


def test_tampered_signed_trigger_cannot_reach_worker_or_oauth_endpoints(pipeline):
    p = pipeline
    signed = fixtures.generic_event(p.case["trigger"])
    tampered = signed.body.replace(b"regional_accounts", b"changed_accounts")
    assert tampered != signed.body
    response = p.hooks.post("/hooks/generic", content=tampered, headers=signed.all_headers())
    assert response.status_code == 401
    assert p.worker.requests == p.source.requests == p.crm.requests == []
    with sqlite3.connect(p.settings.state_db) as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
