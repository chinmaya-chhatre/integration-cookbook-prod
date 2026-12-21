"""Signed CSV business scenarios through HookScope, intake, and CRM HTTP."""

import hashlib
import json
import sqlite3
from dataclasses import replace

import pytest
from csv_pipeline_support import finish, report, submit


@pytest.mark.parametrize("csv_pipeline", ["contacts", "partial", "empty"], indirect=True)
def test_signed_csv_produces_confirmed_contacts_and_reconciled_report(csv_pipeline):
    p = csv_pipeline
    trigger = p.case["trigger"]
    event_id, signed = submit(p, trigger)
    capture = p.captures.get(event_id)
    assert capture["source"] == "generic"
    assert capture["verification"] == "valid"
    assert capture["body"].encode() == signed.body
    assert [
        (entry["rule"], entry["target_url"], entry["status_code"])
        for entry in p.captures.list_forwards(event_id)
    ] == [("csv-import", p.intake.url + "/jobs", 202)]
    intake = [request for request in p.intake.requests if request.method == "POST"]
    assert len(intake) == 1 and intake[0].json() == trigger
    queued = report(p, trigger["job_id"])
    assert queued["status"] == "queued" and queued["total"] == 0
    assert p.crm.requests == []

    finish(p)
    result = report(p, trigger["job_id"])
    expected = p.case["contacts"]
    assert result["status"] == p.case["status"]
    assert result["sha256"] == p.checksum
    assert result["mapping_version"] == trigger["mapping_version"]
    assert result["error"] is None
    assert result["total"] == sum(result["counts"].values()) == p.case["total"]
    assert result["counts"] == {
        "pending": 0,
        "succeeded": len(expected),
        "invalid": len(p.case["invalid_ordinals"]),
        "rejected": 0,
        "uncertain": 0,
    }
    assert [row["ordinal"] for row in result["rows"]] == list(range(1, result["total"] + 1))
    assert [row["ordinal"] for row in result["rows"] if row["status"] == "invalid"] == (
        p.case["invalid_ordinals"]
    )
    writes = [request for request in p.crm.requests if request.method == "POST"]
    assert [request.json() for request in writes] == expected
    assert len({request.headers["idempotency-key"] for request in writes}) == len(expected)
    assert all(request.path == "/v1/contacts" for request in writes)
    assert all(request.headers["authorization"] == "Bearer " + p.settings.target_token for request in writes)
    assert all("x-signature" not in request.headers for request in writes)
    confirmed = [row for row in result["rows"] if row["status"] == "succeeded"]
    assert [row["confirmation"] for row in confirmed] == [
        hashlib.sha256(contact["external_id"].encode()).hexdigest() for contact in expected
    ]
    assert all(row["attempts"] == 1 and row["error"] is None for row in confirmed)
    assert all(
        row["attempts"] == 0 and row["confirmation"] is None and row["error"] == "invalid_row"
        for row in result["rows"]
        if row["status"] == "invalid"
    )
    with sqlite3.connect(p.crm.service.path) as db:
        persisted = db.execute("SELECT payload FROM contacts ORDER BY rowid").fetchall()
        assert [json.loads(row[0]) for row in persisted] == expected
        assert db.execute("SELECT count(*) FROM writes").fetchone()[0] == len(expected)
    assert p.settings.target_token not in json.dumps(result)
    assert all(contact["email"] not in json.dumps(result) for contact in expected)


def test_restart_between_batches_preserves_confirmations_and_skips_completed_rows(csv_pipeline):
    p = csv_pipeline
    trigger = p.case["trigger"]
    submit(p, trigger)
    assert p.importer.tick()
    before = report(p, trigger["job_id"])
    assert before["status"] == "running"
    assert before["counts"]["succeeded"] == 2 and before["counts"]["pending"] == 1
    completed = before["rows"][:2]

    p.importer = p.runtime.Importer(replace(p.settings, batch_size=1))
    p.intake.service = p.importer
    finish(p)
    result = report(p, trigger["job_id"])
    assert result["status"] == "completed"
    assert result["rows"][:2] == completed
    writes = [request for request in p.crm.requests if request.method == "POST"]
    assert [request.json() for request in writes] == p.case["contacts"]
    assert len(writes) == 3
    assert p.importer.report(trigger["job_id"]) == result


def test_repeated_signed_trigger_returns_same_report_without_new_writes(csv_pipeline):
    p = csv_pipeline
    trigger = p.case["trigger"]
    submit(p, trigger)
    finish(p)
    before = report(p, trigger["job_id"])
    writes = list(p.crm.requests)
    submit(p, trigger)
    finish(p)
    assert report(p, trigger["job_id"]) == before
    assert p.crm.requests == writes
    assert p.captures.count() == 2
    assert len([request for request in p.intake.requests if request.method == "POST"]) == 2
