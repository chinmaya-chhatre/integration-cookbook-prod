# bulk-csv-import

A customer needs to load a CSV export into a CRM without losing the successful
rows when a few records are invalid or the target becomes rate limited.
An interrupted run needs to resume from durable row outcomes and produce a
report that accounts for every input record.

## 1. Problem and architecture

The importer stages bounded CSV input, persists row outcomes in SQLite and
executes idempotent contact writes. The local CRM enforces monotonically
increasing positive integer revisions. Signed fixtures, failure scenarios,
troubleshooting and a customer handover pack accompany the runtime.

The source is an immutable UTF-8 CSV file registered in a private import
directory. A signed generic HMAC webhook references that file by an opaque
upload ID. The target is a local CRM mock with an explicit idempotency
contract. A customer deployment needs adapters for its upload process,
record mapping and target API.

| Boundary | Contract |
|---|---|
| Input | Header with `external_id,name,email,revision` and one logical CSV record per customer |
| Trigger | Stable `job_id`, registered `upload_id` and named mapping version |
| File identity | SHA-256 of exact file bytes, retained with the upload |
| Repeated trigger | Same job ID, file digest and mapping returns the stored job |
| Conflicting trigger | Same job ID with different input or mapping returns a conflict |
| Target write | Contact request with a stable key and immutable bytes |
| Acceptance | Importer acknowledges only after durable job registration |
| Completion | Every staged row has a terminal outcome and the final report is committed |

HookScope verifies the trigger signature, captures the event and forwards the
reference to the importer. Its capture acknowledgement confirms receipt.
The importer's HTTP 202 confirms registration. The job status and report
supply the eventual import result. Keep the importer behind private ingress
or authenticate it independently.

### Architecture

```mermaid
flowchart TD
    Upload["Private registered CSV"] -->|Immutable bytes and digest| Stage["CSV staging"]
    Trigger["Signed import request"] --> Capture["HookScope"]
    Capture -->|Upload and job references| Intake["Importer intake"]
    Intake --> State["SQLite job and row store"]
    Intake --> Stage
    Stage -->|Validated rows and row errors| State
    State --> Executor["Import executor"]
    Executor -->|Bounded batches and stable write keys| CRM["CRM mock"]
    CRM -->|Confirmed result or retry decision| Executor
    Executor -->|Persist outcome before advancing| State
    State --> Report["Partial-failure report"]
```

The trigger carries references, so the CSV remains outside webhook capture
and forwarding history. Resolve upload IDs through a registry owned by the
service. Reject arbitrary paths and URLs supplied by a caller. Restrict
file and database access, bound retained storage and apply an agreed retention
period to uploads, staged rows, operation payloads and reports.

### Input validation and staging

Use a CSV parser that handles quoting, embedded commas and quoted newlines.
Identify rows by logical record ordinal after the header. A quoted newline
does not create a second record. Require the exact documented header and
reject duplicate headers, malformed CSV and invalid UTF-8 before target
writes begin. Bound file bytes, records, columns and field lengths.

Stage the complete bounded file before executing writes. Recompute its
digest while staging and compare it with the registered digest. Commit the
staged input and validation results before marking the job ready to execute.
An incomplete staging transaction can be discarded and rebuilt from the
retained immutable upload.

For each row require a nonempty external ID, name, email and revision, with
documented field validation. Record row-level validation errors in the report
and continue with valid rows. Repeated external IDs within one file are
validation errors for all occurrences, avoiding an ambiguous choice of winner.
Structural file errors fail the job before any writes.

The customer must define what a revision means and whether imports may
overwrite newer CRM data. The target adapter must enforce that policy.
A successful import alone cannot establish that an export was a consistent
snapshot of a changing source system.

### Sequence

```mermaid
sequenceDiagram
    participant H as HookScope
    participant I as Importer
    participant D as SQLite state
    participant C as CRM mock
    H->>I: Forward job ID and upload reference
    I->>D: Register immutable job identity
    D-->>I: Stored job
    I-->>H: HTTP 202 and job status
    I->>I: Parse and verify the bounded CSV
    I->>D: Commit staged rows and validation errors
    loop Each bounded batch of eligible rows
        I->>D: Claim work and persist write intent
        I->>C: Contact request with stable key and bytes
        alt Confirmed success
            C-->>I: Contact confirmation
            I->>D: Commit successful row outcome
        else Target rate limited
            C-->>I: HTTP 429 and optional Retry-After
            I->>D: Persist next eligible time and attempt count
        else Write outcome unknown
            I->>D: Record uncertain row and block unsafe progress
        end
    end
    I->>D: Commit report after terminal row outcomes
```

### Durable resume and idempotency

Persist job identity, mapping and target configuration identity, row ordinal,
validation result, exact write bytes, write key, attempt count, next eligible
time and target confirmation. A row state is `invalid`, `pending`,
`succeeded`, `rejected` or `uncertain`. Batch membership is scheduling
information. It cannot substitute for a per-row outcome.

Derive the write key from the integration and target identities, external ID,
revision and operation. Persist the key and payload before sending. Retain
that key and the exact payload across retries, batch-size changes and process
restarts. Reuse of a key with changed bytes is a conflict.

The mock must commit the key, payload digest, contact change and response
atomically. An identical replay returns the stored response. A real target
needs an equivalent contract with a known key retention window. If a response
is lost after a possible commit, replay only while that window still covers
the operation. Otherwise mark the row uncertain and block automatic resume
until an operator reconciles the target result.

Lease one job to one executor at a time. Persist row outcomes before updating
batch progress. After a crash, recover an expired lease and select unresolved
rows from durable state. Successful and invalid rows keep their outcomes.
Resume requires the same file digest and mapping. It preserves attempts and
the original execution deadline. A changed file or mapping starts a new job
after the customer has reconciled any earlier target effects.

### Rate-aware batching

Process a configurable bounded number of rows per batch, with bounded
concurrency and request timeouts. The initial target contract uses individual
contact requests inside each batch. This gives every row its own confirmation.

On HTTP 429, persist the retry time and pause further requests to that target.
Honor a valid `Retry-After` delay expressed as seconds or an HTTP date.
Otherwise use bounded exponential backoff with jitter. Retry transient network
and selected 5xx failures only within the operation's persisted attempt budget
and the job deadline. A valid delay beyond the remaining deadline ends with
an explicit unresolved outcome. Authentication failures stop the job for
configuration repair. Permanent row rejection is reported per row while
other valid rows can continue.

HookScope retries delivery of the job reference when intake fails. Once the
job is registered, the importer owns row retries and rate limiting. Repeated
trigger delivery cannot restart the import or reset its budgets.

### Report and completion

Expose job states `queued`, `running`, `blocked`, `completed`,
`completed_with_errors` and `failed`. A blocked job has unresolved writes
that require reconciliation. Structural input failures and unrecoverable
execution failures remain visible with their reason and retained progress.

The report includes the job ID, file digest, mapping version, logical row
ordinal, external ID, status, attempt count, sanitized error code and any
target confirmation ID. Do not echo full input rows, email addresses,
credentials or target response bodies into error messages.

For every staged record the report accounts for exactly one row. Its totals
reconcile input rows with succeeded, invalid, rejected, pending and uncertain
counts. Publish `completed` only when every row succeeded.
Publish `completed_with_errors` when all rows are terminal and at least one
is invalid or permanently rejected. Pending or uncertain rows prevent either
completion state. Produce a durable progress report for blocked or failed jobs.

### Validation plan

| Scenario | Required evidence |
|---|---|
| Valid CSV with quoted commas and newlines | Correct logical row ordinals and one confirmed contact per valid record |
| Mixed valid and invalid records | Successful rows retained and a complete partial-failure report |
| Duplicate external IDs | All conflicting occurrences reported before writes |
| Malformed file or changed digest | Failed job with zero target writes |
| HTTP 429 during a batch | Persisted delay, bounded requests and unchanged row identities |
| Permanent row rejection | Other valid rows continue and totals reconcile |
| Target commits but response is lost | Identical key and bytes yield one contact change |
| Crash after target commit or between batches | Resume skips confirmed rows and reconciles unresolved writes |
| Concurrent executors or repeated triggers | One lease owner and one durable job |
| Changed file, mapping or payload for the same identity | Conflict without silently replacing prior work |
| Expired target deduplication window | Visible uncertain row and operator reconciliation |
| Exhausted retry budget or deadline | Retained progress and an explicit failure report |

## 2. Configuration

From the repository root, provision the sample upload, then start the services.
The upload command writes only to the private upload volume. Reusing its upload
ID fails instead of replacing existing bytes.

```bash
export HOOKSCOPE_RULES_FILE=./recipes/bulk-csv-import/rules.json
docker compose -f docker-compose.base.yml -f recipes/bulk-csv-import/docker-compose.yml run --build --rm upload
make up RECIPE=bulk-csv-import
docker compose -f docker-compose.base.yml -f recipes/bulk-csv-import/docker-compose.yml exec -T importer python smoke.py
```

The smoke script signs a trigger through HookScope, waits for a completed
report and requires two contact confirmations. Run it again after restarting
the importer and CRM to check the retained result. Health reports
`executor_available: true` on the importer.

The Compose stack extends the pinned HookScope base. The importer and CRM
have private service ports. The importer mounts registered uploads read-only,
and job state and CRM state have separate persistent volumes. Provision the
upload volume through a trusted registration process that records immutable
files and their digests. Caller-supplied paths and URLs are outside the trigger contract.

`recipe.env` contains local demonstration values. Replace the target token,
trigger secret and admin password before customer use. Settings validate on
startup. The target origin uses HTTPS unless `CSV_ALLOW_LOCAL_HTTP=true`
explicitly allows the local CRM, localhost or loopback.

| Setting | Default | Bound or purpose |
|---|---|---|
| `CSV_UPLOAD_DIR` | `/uploads` | Absolute registered upload directory |
| `CSV_STATE_DB` | `/data/imports.sqlite3` | Absolute state path outside uploads |
| `CSV_TARGET_ORIGIN` | `http://crm:9000` | Origin without credentials, path, query or fragment |
| `CSV_TARGET_TOKEN` | Demo token | Required and omitted from settings representation |
| `CSV_MAPPING_VERSION` | `contacts-v1` | Stable named mapping identity, up to 64 characters |
| `CSV_MAX_FILE_BYTES` | 10485760 | 1 to 104857600 bytes |
| `CSV_MAX_ROWS` | 10000 | 1 to 100000 logical records |
| `CSV_MAX_FIELD_CHARS` | 4096 | 1 to 65536 characters per field |
| `CSV_BATCH_SIZE` | 50 | 1 to 1000, within the row limit |
| `CSV_CONCURRENCY` | 1 | 1 to 16, within the batch size |
| `CSV_MAX_ATTEMPTS` | 4 | 1 to 10 attempts per operation |
| `CSV_REQUEST_TIMEOUT_SECONDS` | 10 | 1 to 60 seconds, below the lease |
| `CSV_LEASE_SECONDS` | 30 | 1 to 300 seconds, below the job deadline |
| `CSV_JOB_TIMEOUT_SECONDS` | 3600 | 1 to 86400 seconds, below the idempotency window |
| `CSV_IDEMPOTENCY_WINDOW_SECONDS` | 86400 | 1 to 604800 seconds |

The input schema is fixed at four columns. Configure file, row and field
limits together to fit available disk and memory. The runtime applies these
budgets while staging and importing. It sends one request at a time per executor,
which stays within the configured concurrency ceiling. Changing a mapping or target
requires a new job identity after reconciliation of earlier target effects.

## 3. Core runtime

Trusted upload provisioning writes `UPLOAD_ID.csv` and `UPLOAD_ID.json` containing
the SHA-256 digest. To register a customer file, run
`python register_upload.py UPLOAD_ID SOURCE_FILE` from a trusted environment with
the upload volume mounted for writing. HTTP callers cannot register files.
The importer opens only regular files for opaque IDs and refuses symlinks.

Send a signed JSON trigger with `job_id`, `upload_id` and
`mapping_version: "contacts-v1"` to HookScope's `/hooks/generic` endpoint.
The importer accepts the forwarded reference at `POST /jobs` and returns HTTP
202 only after job registration commits. Read `GET /jobs/JOB_ID` on its private
service port for the durable progress report. Invalid triggers return 400,
missing uploads return 404, and identity conflicts return 409.

Staging validates the entire file before target writes. Revisions are canonical
positive decimal integers up to 15 digits. External IDs use letters, digits,
underscores or hyphens and contain at most 64 characters. Names and emails must
be nonempty and fit the field limit. Email validation checks a basic address
shape. Repeated external IDs invalidate every occurrence. Bad UTF-8, headers,
column counts or CSV structure fail the job with zero target writes.

Each executor claims a job lease and processes at most one configured batch
before releasing it. A restart recovers expired leases. Exact payload bytes,
write keys, attempts, first-send time, execution deadline, target identity and
mapping survive restarts. The target mock commits contact changes and
idempotency responses together. An older revision or changed bytes for an
existing revision returns a conflict.

HTTP 429 pauses the target until the persisted retry time. Network failures,
HTTP 408 and selected 5xx responses retry within the original budget. Permanent
target rejection becomes a row error. Authentication failure, exhausted budgets,
expired idempotency coverage or changed configuration block the job with an
explicit report. Blocked jobs require operator reconciliation before submitting
a new job. The service provides no automatic reset of those safety decisions.

Reports contain row ordinals, external IDs, statuses, attempts, sanitized error
codes and target confirmation IDs. Successful rows are preserved across resume.
Private SQLite databases contain contact payloads, so apply access restrictions
and retention to both state volumes. The demonstration mock retains idempotency
records until its data volume is removed. A production adapter must honor the
configured minimum retention window.


## 4. Signed CSV scenario tests

The [happy-path suite](tests/test_csv_happy_paths.py) signs triggers with the shared
generic fixture and passes them through the pinned HookScope receiver and the
checked-in forwarding rule. Local HTTP services run the import intake and the
CRM mock, with separate temporary databases for captures, import state and contacts.
The executor advances one batch at a time so the tests can inspect durable progress.

The [contacts fixture](fixtures/contacts.csv) includes a quoted comma, UTF-8 text
and an embedded newline. Assertions compare exact CRM contact fields and persisted
confirmations. The [partial fixture](fixtures/partial.csv) expects two successful
contacts and one invalid row. The [empty fixture](fixtures/empty.csv) expects a
completed zero-row report. Companion JSON files define the signed trigger and
expected business results. All names and addresses are illustrative test data.

Additional cases reopen the importer between batches and submit the same signed
trigger after completion. They require stable reports and confirmations, with one
target write per successful row. Run this suite with the pinned HookScope source
on `PYTHONPATH` using `make test RECIPE=bulk-csv-import`. The full Python CI suites
include these tests.

The [failure scenarios](tests/test_csv_failure_modes.py) inject CRM HTTP 429
and 500 responses after an initial batch commits. They check the retry delay,
stable write keys, and preservation of confirmed rows across an importer restart.
They also verify that a stale CSV revision leaves the newer contact intact and
that resending a captured trigger after intake recovery produces one import.

## 5. Troubleshooting

Use the [troubleshooting guide](TROUBLESHOOTING.md) to inspect durable reports,
retry timing, worker leases and target pauses. It covers intake failures,
partial results, restart recovery and reconciliation of blocked jobs.


## 6. Customer handover

Use the [customer pack](CUSTOMER-PACK.md) for discovery questions, FAQ,
pilot acceptance and the go-live checklist. Confirm the customer's upload,
mapping, target idempotency and recovery contracts before enabling live imports.
