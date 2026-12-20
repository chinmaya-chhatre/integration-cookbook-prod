"""Runtime tests for durable CSV imports and the contact mock."""

import importlib.util
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

RECIPE = Path(__file__).resolve().parents[1] / "recipes" / "bulk-csv-import"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, RECIPE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


runtime = load("csv_runtime", "csv_runtime.py")
crm_module = load("csv_crm", "csv_crm.py")
config = load("csv_runtime_settings", "settings.py")


@pytest.fixture
def settings(tmp_path):
    return config.Settings(
        upload_dir=tmp_path / "uploads",
        state_db=tmp_path / "jobs.db",
        target_origin="http://localhost:9000",
        target_token="test-target-token",
        mapping_version="contacts-v1",
        max_file_bytes=100000,
        max_rows=100,
        max_field_chars=4096,
        batch_size=2,
        concurrency=1,
        max_attempts=3,
        request_timeout=1,
        job_timeout=60,
        lease_seconds=5,
        idempotency_window=120,
    )


def upload(settings, content, upload_id="upload-1"):
    source = settings.upload_dir.parent / (upload_id + ".csv")
    source.write_bytes(content)
    runtime.register_upload(settings.upload_dir, upload_id, source, settings.max_file_bytes)
    return {"job_id": "job-1", "upload_id": upload_id, "mapping_version": "contacts-v1"}


def test_partial_report_and_restart(settings, monkeypatch):
    trigger = upload(
        settings,
        (
            b"external_id,name,email,revision\r\n"
            b'first,"Name, with\r\nnewline",first@example.test,1\r\n'
            b"bad,Name,invalid-email,1\r\n"
            b"second,Second,second@example.test,1\r\n"
            b"repeat,One,one@example.test,1\r\n"
            b"repeat,Two,two@example.test,1\r\n"
        ),
    )
    crm = crm_module.CRM(settings.state_db.parent / "crm.db", settings.target_token)
    sent = []

    def send(_settings, payload, key):
        sent.append((payload, key))
        code, result = crm.write("Bearer " + settings.target_token, key, payload)
        return code, {}, runtime.encoded(result)

    monkeypatch.setattr(runtime, "send_contact", send)
    importer = runtime.Importer(settings)
    assert importer.submit(trigger)["status"] == "queued"
    importer.tick()
    importer = runtime.Importer(settings)
    importer.tick()
    report = importer.report("job-1")
    assert report["status"] == "completed_with_errors"
    assert report["total"] == sum(report["counts"].values()) == 5
    assert report["counts"] == {"succeeded": 2, "invalid": 3, "pending": 0, "rejected": 0, "uncertain": 0}
    assert [row["ordinal"] for row in report["rows"]] == [1, 2, 3, 4, 5]
    assert json.loads(sent[0][0])["name"] == "Name, with\r\nnewline"
    assert len(sent) == crm.count() == 2
    assert "first@example.test" not in json.dumps(report)
    assert importer.submit(trigger) == report
    assert not importer.tick()


@pytest.mark.parametrize(
    "content",
    [
        b"wrong,header\n",
        b"external_id,name,email,revision\n\xff",
        b'external_id,name,email,revision\na,"unterminated',
        b"external_id,name,email,revision\na,b,c,1,extra\n",
    ],
)
def test_structural_errors_never_write(settings, monkeypatch, content):
    trigger = upload(settings, content)
    monkeypatch.setattr(runtime, "send_contact", lambda *_: pytest.fail("unexpected target write"))
    importer = runtime.Importer(settings)
    importer.submit(trigger)
    importer.tick()
    report = importer.report("job-1")
    assert report["status"] == "failed" and report["total"] == 0


def test_digest_conflicts_and_registry_paths(settings, monkeypatch):
    trigger = upload(settings, b"external_id,name,email,revision\na,A,a@example.test,1\n")
    importer = runtime.Importer(settings)
    importer.submit(trigger)
    (settings.upload_dir / "upload-1.csv").write_bytes(b"changed")
    monkeypatch.setattr(runtime, "send_contact", lambda *_: pytest.fail("unexpected target write"))
    importer.tick()
    assert importer.report("job-1")["error"] == "upload_digest_changed"
    other = upload(settings, b"external_id,name,email,revision\nb,B,b@example.test,1\n", "other")
    with pytest.raises(runtime.ImportProblem, match="job_identity_conflict"):
        importer.submit(other)
    with pytest.raises(runtime.ImportProblem, match="invalid_identifier"):
        importer.submit({**trigger, "upload_id": "../outside"})


def test_lost_response_reuses_intent_and_rate_limit_pauses(settings, monkeypatch):
    trigger = upload(
        settings, b"external_id,name,email,revision\na,A,a@example.test,1\nb,B,b@example.test,1\n"
    )
    clock = [time.time()]
    monkeypatch.setattr(runtime.time, "time", lambda: clock[0])
    crm = crm_module.CRM(settings.state_db.parent / "crm.db", settings.target_token)
    calls = []

    def send(_settings, payload, key):
        calls.append((payload, key))
        if len(calls) == 1:
            return 429, {"Retry-After": "4"}, b""
        code, result = crm.write("Bearer " + settings.target_token, key, payload)
        if len(calls) == 2:
            return 0, {}, b""
        return code, {}, runtime.encoded(result)

    monkeypatch.setattr(runtime, "send_contact", send)
    importer = runtime.Importer(settings)
    importer.submit(trigger)
    importer.tick()
    assert len(calls) == 1
    assert not importer.tick()
    clock[0] += 5
    importer.tick()
    clock[0] += 10
    importer = runtime.Importer(replace(settings, batch_size=1))
    importer.tick()
    assert calls[0] == calls[1] == calls[-1]
    assert importer.report("job-1")["status"] == "completed"
    assert crm.count() == 2


def test_crash_claim_and_attempt_budget_are_durable(settings, monkeypatch):
    trigger = upload(settings, b"external_id,name,email,revision\na,A,a@example.test,1\n")
    importer = runtime.Importer(settings)
    importer.submit(trigger)
    job, token = importer.claim()
    assert runtime.Importer(settings).claim() is None
    importer.stage(job, token)
    for _ in range(settings.max_attempts):
        assert importer.prepare(job, token)
    assert importer.prepare(job, token) is None
    report = importer.report("job-1")
    assert report["status"] == "blocked"
    assert report["rows"][0]["attempts"] == settings.max_attempts
    assert report["rows"][0]["status"] == "uncertain"


def test_expired_lease_replays_unconfirmed_write(settings, monkeypatch):
    trigger = upload(settings, b"external_id,name,email,revision\na,A,a@example.test,1\n")
    clock = [time.time()]
    monkeypatch.setattr(runtime.time, "time", lambda: clock[0])
    importer = runtime.Importer(settings)
    importer.submit(trigger)
    job, token = importer.claim()
    importer.stage(job, token)
    row = importer.prepare(job, token)
    crm = crm_module.CRM(settings.state_db.parent / "crm.db", settings.target_token)
    code, result = crm.write("Bearer " + settings.target_token, row["write_key"], row["payload"])
    clock[0] += settings.lease_seconds + 1
    assert not importer.record(job, token, row, (code, {}, runtime.encoded(result)))
    monkeypatch.setattr(
        runtime,
        "send_contact",
        lambda _s, payload, key: (
            200,
            {},
            runtime.encoded(crm.write("Bearer " + settings.target_token, key, payload)[1]),
        ),
    )
    runtime.Importer(settings).tick()
    assert importer.report("job-1")["status"] == "completed"
    assert crm.count() == 1


def test_mock_commits_key_and_contact_atomically(settings):
    crm = crm_module.CRM(settings.state_db.parent / "crm.db", settings.target_token)
    body = runtime.encoded({"external_id": "a", "name": "A", "email": "a@example.test", "revision": "2"})
    key = runtime.digest(b"operation")
    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(
            workers.map(lambda _: crm.write("Bearer " + settings.target_token, key, body), range(4))
        )
    assert len({json.dumps(result) for result in results}) == 1
    assert crm.count() == 1
    changed = runtime.encoded({**json.loads(body), "name": "Other"})
    assert crm.write("Bearer " + settings.target_token, key, changed)[0] == 409
    old = runtime.encoded({**json.loads(body), "revision": "1"})
    assert crm.write("Bearer " + settings.target_token, runtime.digest(b"older"), old)[0] == 409
    assert crm.write("wrong", key, body)[0] == 401


def test_http_entry_points(settings, monkeypatch):
    monkeypatch.syspath_prepend(str(RECIPE))
    bootstrap = load("csv_runtime_bootstrap", "bootstrap.py")
    trigger = upload(settings, b"external_id,name,email,revision\na,A,a@example.test,1\n")
    crm = crm_module.CRM(settings.state_db.parent / "crm.db", settings.target_token)
    server = bootstrap.server_for(crm, ("127.0.0.1", 0))
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    try:
        settings = replace(settings, target_origin=f"http://127.0.0.1:{server.server_port}")
        importer = runtime.Importer(settings)
        code, body = bootstrap.dispatch(importer, "POST", "/jobs", runtime.encoded(trigger))
        assert code == 202 and body["job_id"] == "job-1"
        importer.tick()
        assert bootstrap.dispatch(importer, "GET", "/jobs/job-1")[1]["status"] == "completed"
        assert crm.count() == 1
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


@pytest.mark.parametrize(
    "code,expected", [(401, "blocked"), (422, "completed_with_errors"), (503, "running")]
)
def test_target_failures_have_explicit_outcomes(settings, monkeypatch, code, expected):
    trigger = upload(settings, b"external_id,name,email,revision\na,A,a@example.test,1\n")
    monkeypatch.setattr(runtime, "send_contact", lambda *_: (code, {}, b"private upstream response"))
    importer = runtime.Importer(settings)
    importer.submit(trigger)
    importer.tick()
    report = importer.report("job-1")
    assert report["status"] == expected
    assert report["rows"][0]["attempts"] == 1
    assert "private upstream response" not in json.dumps(report)


@pytest.mark.parametrize("limit", ["deadline", "window"])
def test_unresolved_work_blocks_after_original_budget(settings, monkeypatch, limit):
    trigger = upload(settings, b"external_id,name,email,revision\na,A,a@example.test,1\n")
    importer = runtime.Importer(settings)
    importer.submit(trigger)
    job, token = importer.claim()
    importer.stage(job, token)
    assert importer.prepare(job, token)
    with runtime.connect(settings.state_db) as conn:
        if limit == "deadline":
            conn.execute("UPDATE jobs SET deadline=?", (time.time() - 1,))
        else:
            conn.execute("UPDATE rows SET first_sent=?", (time.time() - 1000,))
        conn.execute("UPDATE jobs SET token=NULL, lease_until=NULL")
    monkeypatch.setattr(runtime, "send_contact", lambda *_: pytest.fail("expired intent was sent"))
    runtime.Importer(settings).tick()
    report = importer.report("job-1")
    assert report["status"] == "blocked"
    assert report["counts"]["uncertain"] == 1
    assert report["rows"][0]["attempts"] == 1


def test_staging_limits_and_future_retry_date(settings):
    data = b"external_id,name,email,revision\na,A,a@example.test,1\nb,B,b@example.test,1\n"
    with pytest.raises(runtime.ImportProblem, match="too_many_rows"):
        runtime.stage_rows(data, replace(settings, max_rows=1))
    rows = runtime.stage_rows(data, replace(settings, max_field_chars=1))
    assert all(row["error"] == "invalid_row" for row in rows)
    assert runtime.retry_time({"retry-after": "Mon, 21 Dec 2026 12:00:00 GMT"}, 1, 0) > 1000000


def test_concurrent_registration_and_job_claim(settings):
    trigger = upload(settings, b"external_id,name,email,revision\na,A,a@example.test,1\n")
    importer = runtime.Importer(settings)
    with ThreadPoolExecutor(max_workers=4) as workers:
        reports = list(workers.map(lambda _: importer.submit(trigger), range(4)))
        claims = list(workers.map(lambda _: importer.claim(), range(4)))
    assert all(report == reports[0] for report in reports)
    assert sum(claim is not None for claim in claims) == 1
