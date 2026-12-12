"""Signed sync fixtures reach real HTTP APIs and durable CRM confirmations."""

import base64
import copy
import json
import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest
from rest_sync_support import job_status, submit


@pytest.mark.parametrize(
    "pipeline", ["regional-accounts", "empty-middle-page", "empty-account-group"], indirect=True
)
def test_signed_fixture_completes_all_pages_and_preserves_contact_fields(pipeline):
    p = pipeline
    trigger = p.case["trigger"]
    signed = submit(p, trigger)
    capture = p.captures.get(1)
    assert (capture["source"], capture["verification"]) == ("generic", "valid")
    assert capture["body"].encode() == signed.body
    assert [
        (item["rule"], item["target_url"], item["status_code"]) for item in p.captures.list_forwards(1)
    ] == [("customer-rest-sync", p.worker.url + "/jobs", 202)]
    assert p.worker.requests[0].json() == trigger
    assert job_status(p, trigger["job_id"]) == {
        "job_id": trigger["job_id"],
        "state": "queued",
        "pages": 0,
        "contacts": 0,
        "error": None,
        "executor_available": True,
    }
    assert p.source.requests == [] and p.crm.requests == []

    assert p.executor.run_once()
    assert job_status(p, trigger["job_id"]) == {
        "job_id": trigger["job_id"],
        "state": "completed",
        "pages": len(p.case["pages"]),
        "contacts": len(p.case["expected_contacts"]),
        "error": None,
        "executor_available": True,
    }
    assert not p.executor.run_once()
    reads = [r for r in p.source.requests if r.method == "GET"]
    assert [parse_qs(urlsplit(r.path).query).get("cursor", [None])[0] for r in reads] == [
        page["cursor"] for page in p.case["pages"]
    ]
    writes = [r for r in p.crm.requests if r.path == "/v1/contacts"]
    assert [r.json() for r in writes] == p.case["expected_contacts"]
    assert len({r.headers["idempotency-key"] for r in writes}) == len(writes)
    assert all(r.headers["authorization"] == "Bearer cookbook-source-token" for r in reads)
    assert all(r.headers["authorization"] == "Bearer cookbook-target-token" for r in writes)
    assert all("x-signature" not in r.headers for r in [*reads, *writes])
    for service, identity, secret, scope in (
        (p.source, p.settings.source_client_id, p.settings.source_client_secret, p.settings.source_scope),
        (p.crm, p.settings.target_client_id, p.settings.target_client_secret, p.settings.target_scope),
    ):
        exchanges = [r for r in service.requests if r.path == "/oauth/token"]
        assert len(exchanges) == (1 if service is p.source or writes else 0)
        for exchange in exchanges:
            assert exchange.headers["authorization"] == (
                "Basic " + base64.b64encode(f"{identity}:{secret}".encode()).decode()
            )
            assert parse_qs(exchange.body.decode()) == {
                "grant_type": ["client_credentials"],
                "scope": [scope],
            }
    confirmed = p.http.get(
        p.crm.url + "/v1/contacts", headers={"Authorization": "Bearer cookbook-target-token"}
    )
    assert confirmed.status_code == 200
    assert sorted(confirmed.json()["items"], key=lambda c: c["id"]) == sorted(
        [{"id": c["id"], "stored": True} for c in p.case["expected_contacts"]],
        key=lambda c: c["id"],
    )
    with sqlite3.connect(p.settings.state_db) as db:
        assert db.execute("SELECT cursor,page,read_attempts FROM jobs").fetchone() == (None, None, 0)
        persisted = db.execute("SELECT payload,done,attempts FROM operations ORDER BY rowid").fetchall()
    assert [json.loads(row[0]) for row in persisted] == p.case["expected_contacts"]
    assert all((done, attempts) == (1, 1) for _, done, attempts in persisted)


def test_later_account_revision_creates_one_new_confirmed_operation(pipeline):
    p = pipeline
    submit(p, p.case["trigger"])
    assert p.executor.run_once()
    first_writes = [r for r in p.crm.requests if r.path == "/v1/contacts"]
    revised = copy.deepcopy(p.case["pages"][0]["response"]["items"][0])
    revised.update(revision="2026-12-10T11:00:00Z", name="Beacon & Harbor Supplies East")
    p.case["pages"][0]["response"]["items"][0] = revised
    trigger = {**p.case["trigger"], "job_id": "regional_accounts_afternoon"}
    submit(p, trigger)
    assert p.executor.run_once()
    result = job_status(p, trigger["job_id"])
    assert (result["state"], result["pages"], result["contacts"], result["error"]) == (
        "completed",
        3,
        5,
        None,
    )
    writes = [r for r in p.crm.requests if r.path == "/v1/contacts"]
    assert len(writes) == len(first_writes) + 1
    assert writes[-1].json() == revised
    assert writes[-1].headers["idempotency-key"] not in {r.headers["idempotency-key"] for r in first_writes}
    with sqlite3.connect(p.settings.state_db) as db:
        assert db.execute("SELECT count(*) FROM operations WHERE done=1").fetchone()[0] == 6
    with sqlite3.connect(p.crm.settings.state_db) as db:
        assert db.execute("SELECT count(*) FROM writes").fetchone()[0] == 6
