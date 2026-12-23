# Troubleshooting CSV imports

Use the job ID to follow a signed trigger from HookScope capture to the importer's
durable report. The importer returning HTTP 202 means registration committed.
Completion requires the report's row outcomes and target confirmations.

## Read the report and check service health

Run these commands from the repository root against the configured Compose stack.
Replace `contacts-import` with the job ID. The HTTP call runs inside the private
importer container.

```bash
docker compose -f docker-compose.base.yml -f recipes/bulk-csv-import/docker-compose.yml ps
docker compose -f docker-compose.base.yml -f recipes/bulk-csv-import/docker-compose.yml exec -T importer python -c 'import urllib.request; print(urllib.request.urlopen("http://localhost:8080/healthz").read().decode())'
docker compose -f docker-compose.base.yml -f recipes/bulk-csv-import/docker-compose.yml exec -T importer python -c 'import urllib.request; print(urllib.request.urlopen("http://localhost:8080/jobs/contacts-import").read().decode())'
```

A healthy importer returns `{"status": "ready", "executor_available": true}`.
This checks the HTTP service and its role. To confirm execution, inspect changing
attempts, row outcomes and confirmations over successive reports.

## Symptoms, evidence and repair

| Symptom | Likely cause | How to check | Repair |
|---|---|---|---|
| No job report, HTTP 404 | Trigger failed before registration or job ID differs | Inspect the HookScope event's verification and forward attempts for `csv-import`, then compare the trigger's job ID | Repair the forwarding target or intake availability and resend the captured event through HookScope |
| Intake returns 400 | Invalid trigger, unsupported mapping or invalid upload reference | Read the intake error code and compare the three trigger fields with [configuration](README.md) | Register a valid upload and use the supported mapping |
| Intake returns 404 for an upload | CSV or digest registration missing | Check the upload ID and mounted upload volume | Register the CSV with `register_upload.py` in a trusted environment, then resend |
| Intake returns 409 | Same job ID reused with different file digest, mapping or target | Compare the existing report's digest and mapping with the intended input and configured target | Preserve the existing job. Use a distinct job ID for a separately reviewed import |
| Job failed before target writes | Invalid CSV structure or changed registered bytes | Read the report's job-level error and inspect the original file in a trusted environment | Correct the source and register a new upload ID and job ID |
| Some rows are invalid | Bad fields or duplicate external IDs in the CSV | Inspect invalid row ordinals and `invalid_row` errors | Correct those records in a new file. Every duplicate occurrence is invalidated before target writes |
| Job running with pending rows | Retry delay or active worker lease | Read persisted `next_at`, `lease_until` and target pause using the query below | Wait for the recorded delay. For an unavailable target, restore service before retry time |
| Pending row has `target_rate_limited` | CRM returned HTTP 429 | Inspect `pauses.until_at` and row attempts | Honor the persisted target pause. Check target quotas and reduce batch size if needed |
| Pending row has `target_unavailable` | Transport error, HTTP 408 or retryable 5xx | Check CRM health and row retry time | Restore target availability. The importer retries automatically within the original budget |
| Pending row has `invalid_confirmation` | Target returned success without a valid confirmation ID | Review the adapter response contract | Repair the adapter, then let the existing row retry within its budget using the same write key |
| Row rejected with `target_rejected` | Permanent target rejection, including revision conflicts | Inspect the target's private request evidence and current revision | Reconcile the source revision and data. Submit corrected records as a new reviewed import |
| Job blocked | Authentication, configuration, deadline, attempt or idempotency coverage problem | Read the job error, uncertain rows and target confirmations | Reconcile target outcomes and repair configuration before considering a new import. Follow the blocked-job procedure below |

The HTTP server suppresses access logs and the worker catches transient filesystem
and SQLite errors. `docker compose logs importer` can expose startup failures,
but a quiet log alone cannot establish progress. The report and persisted state
are the primary execution evidence. This recipe exposes no Prometheus endpoint.

## Inspect retry timing and derive operational counts

This read-only query uses the configured state database and omits contact payloads,
credentials and write keys. Run it inside the importer container with the same
Compose prefix as above, replacing its final command with `exec -T importer python -`
and passing the following Python on standard input.

```python
import json
import sqlite3

from settings import load_settings

db = sqlite3.connect(load_settings().state_db)
db.row_factory = sqlite3.Row
try:
    queries = {
        "jobs_by_status": "SELECT status, count(*) AS jobs FROM jobs GROUP BY status",
        "rows_by_status": "SELECT status, count(*) AS rows, sum(attempts) AS attempts "
        "FROM rows GROUP BY status",
        "retry_timing": "SELECT job_id, ordinal, attempts, next_at FROM rows "
        "WHERE status='pending' ORDER BY job_id, ordinal",
        "target_pauses": "SELECT until_at FROM pauses",
        "worker_leases": "SELECT id, status, lease_until FROM jobs WHERE token IS NOT NULL",
    }
    print(
        json.dumps({name: [dict(row) for row in db.execute(sql)] for name, sql in queries.items()}, indent=2)
    )
finally:
    db.close()
```

The counts are a snapshot derived from SQLite, suitable for an operator check.
They are cumulative persisted values, rather than rates. A sample during a
three-row import after the first two contacts succeed and the third receives 429 is
`succeeded=2, pending=1, attempts=3`. After the retry succeeds it becomes
`succeeded=3, pending=0, attempts=4`. The [failure suite](tests/test_csv_failure_modes.py)
asserts these row transitions, retry timing and preservation across restart.
Reports account for every staged row, including invalid and rejected records.

## Resume and reconcile

For a running job, keep the original upload, state database, target identity and
mapping. Restart the importer with the existing volume when needed. Expired leases
become eligible for recovery. Confirm that completed rows retain their confirmation
IDs and attempts while pending rows resume. Avoid removing volumes during recovery.

For an intake outage before registration, restore intake, then use HookScope's
resend action on the original capture and `csv-import` forward. A repeated trigger
with the same job identity returns the existing job. Check the durable report after
resend. An already completed job should preserve its report and target writes.

For a blocked job, first preserve its report and restricted state backup. Determine
which rows have confirmed outcomes, which requests may have committed without a
usable reply, and how long the target retains idempotency records. Reconcile
uncertain rows against the target using restricted operational evidence. Repair
authentication or mapping issues, then decide the scope of a new reviewed import.
The service has no automatic unblock or reset API. Editing attempts, deadlines,
row statuses or write keys can cause duplicate side effects.

Treat job IDs and external IDs as sensitive operational identifiers. Export only
the minimum report fields needed for support. Keep CSVs, database backups, request
bodies and credentials out of shared tickets.
