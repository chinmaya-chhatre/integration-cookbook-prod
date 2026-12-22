"""Failure scenarios through signed capture, HTTP delivery, and durable CSV state."""

import csv
import json
import sqlite3
from types import SimpleNamespace

import pytest
from csv_pipeline_support import finish, report, submit

from common.fixtures import generic_event


@pytest.mark.parametrize(
    ("status", "error", "delay"),
    [(429, "target_rate_limited", 12), (500, "target_unavailable", 2)],
)
def test_crm_failure_retries_only_unconfirmed_row_after_restart(
    csv_pipeline, monkeypatch, status, error, delay
):
    p = csv_pipeline
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(p.runtime, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(p.runtime, "random", SimpleNamespace(uniform=lambda low, high: high))
    trigger = p.case["trigger"]
    submit(p, trigger)
    assert p.importer.tick()
    before = report(p, trigger["job_id"])
    assert before["counts"]["succeeded"] == 2

    if status == 429:
        p.crm.rate_limit_next(retry_after=delay)
    else:
        p.crm.fail_next(status=status)
    assert p.importer.tick()
    failed = report(p, trigger["job_id"])
    assert failed["status"] == "running"
    assert failed["rows"][:2] == before["rows"][:2]
    pending = failed["rows"][2]
    assert (pending["status"], pending["error"], pending["attempts"]) == ("pending", error, 1)
    first_attempt = p.crm.requests[-1]
    assert first_attempt.faulted
    assert p.crm.service.count() == 2

    p.importer = p.runtime.Importer(p.settings)
    p.intake.service = p.importer
    clock.now += delay - 1
    assert not p.importer.tick()
    assert len(p.crm.requests) == 3
    assert report(p, trigger["job_id"]) == failed

    clock.now += 1
    finish(p)
    result = report(p, trigger["job_id"])
    assert result["status"] == "completed"
    assert result["rows"][:2] == before["rows"][:2]
    recovered = result["rows"][2]
    assert (recovered["status"], recovered["error"], recovered["attempts"]) == ("succeeded", None, 2)
    assert recovered["confirmation"]
    assert len(p.crm.requests) == 4
    retry = p.crm.requests[-1]
    assert retry.body == first_attempt.body
    assert retry.headers["idempotency-key"] == first_attempt.headers["idempotency-key"]
    assert [request.json() for request in p.crm.handled()] == p.case["contacts"]
    assert p.crm.service.count() == 3


def test_late_csv_revision_is_reported_without_overwriting_current_contact(csv_pipeline, tmp_path):
    p = csv_pipeline
    submit(p, p.case["trigger"])
    finish(p)
    current = p.case["contacts"][0]
    older = dict(current, revision="6", name="Legacy supplier name")
    source = tmp_path / "older.csv"
    with source.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["external_id", "name", "email", "revision"])
        writer.writeheader()
        writer.writerow(older)
    p.runtime.register_upload(p.settings.upload_dir, "older-upload", source, p.settings.max_file_bytes)
    trigger = dict(p.case["trigger"], job_id="older-import", upload_id="older-upload")
    submit(p, trigger)
    finish(p)
    result = report(p, trigger["job_id"])
    assert result["status"] == "completed_with_errors"
    assert result["total"] == result["counts"]["rejected"] == 1
    [row] = result["rows"]
    assert (row["status"], row["error"], row["attempts"], row["confirmation"]) == (
        "rejected",
        "target_rejected",
        1,
        None,
    )
    stale_write = p.crm.requests[-1]
    assert stale_write.json() == older
    assert stale_write.headers["idempotency-key"] != p.crm.requests[0].headers["idempotency-key"]
    with sqlite3.connect(p.crm.service.path) as db:
        payload = db.execute(
            "SELECT payload FROM contacts WHERE external_id=?", (current["external_id"],)
        ).fetchone()[0]
        assert json.loads(payload) == current
        assert db.execute("SELECT count(*) FROM writes").fetchone()[0] == 3


def test_resend_after_intake_outage_preserves_job_and_contacts_on_duplicate(csv_pipeline):
    p = csv_pipeline
    trigger = p.case["trigger"]
    attempts = p.retry_attempts
    p.intake.fail_next(attempts, status=503)
    signed = generic_event(trigger)
    capture = p.hooks.post("/hooks/generic", content=signed.body, headers=signed.all_headers())
    assert capture.status_code == 202
    assert capture.json()["verification"] == "valid"
    event_id = capture.json()["id"]
    failures = p.captures.list_forwards(event_id)
    assert [attempt["status_code"] for attempt in failures] == [503] * attempts
    assert p.intake.handled() == []
    assert not p.importer.tick()
    assert p.crm.requests == []

    resend_path = f"/api/events/{event_id}/forwards/csv-import/resend"
    replay = p.hooks.post(resend_path)
    assert replay.status_code == 200
    assert replay.json()["status_code"] == 202
    assert report(p, trigger["job_id"])["status"] == "queued"
    finish(p)
    before = report(p, trigger["job_id"])
    assert before["status"] == "completed"
    assert before["counts"]["succeeded"] == len(p.case["contacts"])
    writes = list(p.crm.requests)

    duplicate = p.hooks.post(resend_path)
    assert duplicate.status_code == 200
    assert duplicate.json()["status_code"] == 202
    assert not p.importer.tick()
    assert report(p, trigger["job_id"]) == before
    assert p.crm.requests == writes
    assert [request.json() for request in p.intake.handled() if request.method == "POST"] == [
        trigger,
        trigger,
    ]
    assert [request.json() for request in writes] == p.case["contacts"]
