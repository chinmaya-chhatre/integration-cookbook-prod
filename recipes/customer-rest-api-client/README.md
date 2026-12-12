# customer-rest-api-client

A customer needs to copy account records from a paginated REST API into a CRM.
The first page works in a proof of concept, but an expired token, a rate limit,
or a lost response can leave the CRM incomplete or create the same contact twice.

> **Work in progress.** The local stack executes a signed, two-page customer
> sync with durable recovery and bounded retries. Signed business fixtures also
> verify account pagination, CRM outcomes and failure recovery. Troubleshooting
> guidance is available. Customer handover remains planned before this recipe is marked complete.

## 1. Problem and architecture

The customer wants a repeatable account sync that reports which records reached
the CRM and where processing stopped. A webhook starts a bounded sync job.
An account's stable ID and revision identify the intended CRM write.

| Boundary | Contract |
|---|---|
| Trigger | Signed generic HMAC event with a stable `job_id` and a bounded `account_group` |
| Source | Customer API mock, exposing `GET /v1/customers?group=...&cursor=...` |
| Target | CRM mock, exposing `POST /v1/contacts` with an agreed `Idempotency-Key` contract |
| Authentication | Separate OAuth2 client credentials for source reads and CRM writes |
| Acceptance | Worker acknowledges a trigger after committing the job and its input |
| Completion | Job reaches `completed` only after every page and intended write succeeds |
| Repeated trigger | Same job ID and input returns the stored job status, without a second run |
| Conflicting trigger | Reusing a job ID with different input returns a conflict |

These endpoints and field names are the recipe's mock contract. A customer
deployment needs an adapter for its API, token endpoint, pagination format and
idempotency behavior.

### Architecture

```mermaid
flowchart TD
    Trigger["Signed sync request"] --> Capture["HookScope"]
    Capture -->|Job reference and bounded group| Worker["Sync worker"]
    Worker -->|Commit acceptance and write intent| State["SQLite job store"]
    Worker -->|Client credentials| Auth["OAuth token endpoints"]
    Worker -->|Bearer token and opaque cursor| Source["Customer API"]
    Worker -->|Bearer token and stable write key| CRM["CRM API"]
    Source -->|Records and next cursor| Worker
    CRM -->|Result or retry decision| Worker
```

HookScope verifies and captures the trigger, then forwards it to the worker.
The worker validates the job ID and group, commits the job in SQLite and
returns HTTP 202. A separate execution loop processes accepted jobs. The
worker requires a private network boundary or its own authenticated ingress
when deployed.

A HookScope acknowledgement confirms capture. Worker acceptance confirms the
durable job. The job status supplies the eventual business outcome. HookScope
forward retries handle worker acceptance failures. The client owns retries
of individual token and API requests inside an accepted job. This keeps an
API rate limit from restarting the entire sync through webhook retries.

The SQLite store records the job input, state, completed cursor boundary and
each write's stable key, immutable request bytes, attempt count and confirmed
outcome. Credentials and access tokens remain outside these operation records. Database files
and backups contain customer data and require restricted access and retention.

### Sequence

```mermaid
sequenceDiagram
    participant H as HookScope
    participant W as Sync worker
    participant A as OAuth endpoints
    participant S as Customer API
    participant C as CRM API
    H->>W: Forward signed job reference
    W->>W: Commit new job or locate repeated job
    W-->>H: HTTP 202 with stored job status
    W->>A: Client credentials for required scopes
    A-->>W: Access tokens and expiry
    loop Each page within job limits
        W->>S: GET page with source token and current cursor
        alt Rate limited
            S-->>W: HTTP 429 and optional Retry-After
            W->>W: Wait within remaining retry budget
            W->>S: Retry the same page
        end
        S-->>W: Validated records and next cursor
        loop Each record
            W->>W: Persist write key and immutable payload
            W->>C: POST contact with target token and write key
            alt Response lost after CRM commit
                W->>C: Retry identical bytes with the same key
                C-->>W: Previously stored result
            else Write succeeds
                C-->>W: Contact result
            end
            W->>W: Record successful write
        end
        W->>W: Commit page completion and next cursor
    end
    W->>W: Mark completed after final page
```

The diagram assumes the requests recover within their limits. A permanent
error, invalid page or exhausted deadline ends execution with a recorded
failure or uncertain outcome. It cannot fall through to `completed`.

### OAuth2 lifecycle

Use the client-credentials grant for a confidential service client. The
mock authenticates the client at its fixed token endpoint and accepts
a form body with `grant_type=client_credentials` and configured scopes.
Each client instance has immutable configuration and separate source and target
token caches. A new configuration creates a new client and cache.

Cache a validated bearer token in memory until its advertised expiry minus
a safety margin. Require a positive lifetime for caching. Obtain another
client-credentials token when needed. The recipe does not depend on a
refresh token. OAuth2 defines these request and response fields in
[RFC 6749 sections 4.4 and 5.1](https://www.rfc-editor.org/rfc/rfc6749).

Production token and API origins use HTTPS with certificate verification.
Permit HTTP only for explicitly configured local mock origins. Keep secrets,
token responses and Authorization headers out of HookScope events, logs and
saved job results. Disable automatic redirects on authenticated requests.
A response cannot supply a new token endpoint or destination origin.

On an API 401, invalidate the token used by that request, acquire one
replacement and retry the same operation once within its existing attempt
and time budgets. A second 401 stops the operation. Treat a 403 or a token
endpoint `invalid_client` or `invalid_scope` response as a configuration
failure. Refreshing credentials does not reset the job deadline.

### Pagination and progress

The source returns an object containing `items` and `next_cursor`.
Each item has a bounded string `id`, an immutable `revision` and validated
contact fields. A null `next_cursor` ends the scan. An empty page with a new
cursor can be followed. Missing fields, invalid types and a repeated cursor
fail explicitly.

Treat the cursor as an opaque query value on the configured source endpoint.
Never follow a URL supplied by the response or attach a bearer token to a
different origin. Bound page size, response bytes, pages per job and total
elapsed time. These limits make a looping or expanding response stop with a
diagnosable outcome.

Validate a whole page before writing its contacts. Save the next cursor only
after every write on that page has a confirmed outcome. Persist the validated
page before writing, so a restart resumes those same records without refetching
a moving page. Completed writes remain identifiable. If a cursor expires,
record the failure and reconcile the affected run before starting a new one.

The source contract must define stable revisions and cursor behavior during
concurrent changes. Without a snapshot or equivalent API guarantee, a scan
can observe moving data. A completed job confirms processing of the pages
returned by the API. It does not establish a point-in-time copy of a changing
customer system.

### Retry budgets and idempotency

The client uses bounded attempts and a total job deadline, including token
requests, backoff and API requests. Configure connection and read timeouts.
Retry eligible reads after network failures, HTTP 429 and selected transient
5xx responses. Retry writes only when the target's idempotency contract
covers the request and remains valid.

HTTP 429 may include `Retry-After`, and that field can express delay seconds
or an HTTP date. Parse both forms. Use bounded exponential backoff with
jitter when the value is absent or invalid. Wait at least a valid server
delay. If that delay exceeds the remaining deadline, stop with a failed, rate-limited outcome instead of retrying early. See
[RFC 6585 section 4](https://www.rfc-editor.org/rfc/rfc6585) and
[RFC 9110 section 10.2.3](https://www.rfc-editor.org/rfc/rfc9110).

Before a write, persist a key scoped to the integration, source account ID,
revision and operation, including configured source and target identities and
scopes. Persist the exact request bytes and reject a changed payload for the
same key.
Reuse the same key and bytes across retries and process restarts. A new
attempt number or renewed token must not change the write key. A changed
revision represents a new intended operation.

The CRM mock atomically stores the key, payload digest, business change
and response. An identical replay returns its stored result. The same key
with a different payload returns a conflict. This is an explicit target
contract, including key scope and retention, that must be confirmed for any
real API.

A timeout after sending a write can leave its result uncertain. Resume with
the stored key only while the target's deduplication window covers it.
Otherwise use a target lookup or operator reconciliation before resending.
Keep uncertain records visible and stop page advancement. Two workers must
not claim the same job concurrently. Recovery of a stale claim must preserve
the stored operation identity and request bytes.

### Validation plan

Core tests use synthetic customer records, deterministic clocks and injectable
transport, sleep and randomness. They exercise token expiry, bounded 401/429
handling, malformed pages, cursor loops, write replay, restart recovery,
persisted attempt budgets and deadline exhaustion. The Compose smoke test
exercises a signed trigger through HookScope to confirmed CRM writes. The
following table also guides the business fixtures below and the failure exercises
still planned for this recipe.

| Scenario | Required evidence |
|---|---|
| Multiple pages and multiple records | All expected contacts, final page checkpoint and completed job |
| Cached token and expiry | Reuse before expiry, renewal before the next protected request |
| API 401 and permanent authentication failure | One renewal, unchanged write key, bounded failure on repeated rejection |
| 429 with seconds, date or malformed delay | Correct wait decision and preserved retry budget |
| Repeated or malformed cursor | Explicit failure with no skipped page checkpoint |
| Write committed but response lost | Replayed key and bytes produce one CRM business effect |
| Repeated job or process restart mid-page | Durable operation identity and no second job execution |
| Key reused with changed input | Conflict without an extra CRM write |
| Redirect or unapproved response destination | No credential-bearing request leaves the configured origin |
| Permanent write rejection or exhausted budget | Visible failed or uncertain job, with the last completed page retained |

## 2. Configuration

Run these commands from the repository root with Docker Compose v2:

```sh
make up RECIPE=customer-rest-api-client
docker compose -f docker-compose.base.yml -f recipes/customer-rest-api-client/docker-compose.yml exec -T worker python smoke.py
make down RECIPE=customer-rest-api-client
```

The smoke probe submits a signed generic trigger through HookScope, waits for
`completed` with two page checkpoints and two confirmed contacts, then checks
the CRM records. The blocking GitHub CI job repeats this after restarting the
worker and CRM to verify persisted deduplication. A passing healthcheck confirms
configuration and storage access; job status confirms business completion.

[Compose](docker-compose.yml) extends the pinned HookScope base and waits for
healthy dependencies in this order: source and CRM, worker, then HookScope.
Only HookScope is reachable from the host, on localhost port 8000 by default.
The worker and mocks have no published ports. Use an isolated local Docker
network: worker intake trusts that boundary and does not authenticate direct
callers. Do not expose it as a public endpoint.

[Rules](rules.json) forward verified generic events to `http://worker:8080/jobs`.
The body contains exactly `job_id` and `account_group`, each 1 to 64 ASCII
letters, digits, underscores or hyphens. Repeating a job ID and identical group
returns its current stored status. A different group returns HTTP 409. Acceptance is
committed in SQLite before HTTP 202; database errors return HTTP 503.
`executor_available: true` identifies the executable worker. Status includes
`state`, confirmed `pages` and `contacts`, and a safe `error` code. Terminal
`failed` or `uncertain` jobs require reconciliation; repeating their trigger
does not silently restart execution.

### Settings and credentials

[recipe.env](recipe.env) contains public synthetic credentials, never customer
secrets. [settings.py](settings.py) validates settings before serving requests.
Source and CRM have distinct client IDs, secrets and scopes. The fixed token
endpoint on each origin is `/oauth/token`; the mocks require HTTP Basic client
authentication and the form fields `grant_type=client_credentials` and `scope`.
Demo bearer tokens expire after 60 seconds in the advertised contract; these
synthetic mocks accept their fixed tokens and do not model expiry enforcement.
They are not production OAuth servers.

| Setting | Local value or bound |
|---|---|
| `REST_SOURCE_ORIGIN` | `http://source:9000`; resource `/v1/customers` |
| `REST_TARGET_ORIGIN` | `http://crm:9000`; resource `/v1/contacts` |
| `REST_SOURCE_SCOPE` / `REST_TARGET_SCOPE` | `customers.read` / `contacts.write` |
| `REST_ALLOW_LOCAL_HTTP` | `true` for explicit `source`, `crm`, localhost and loopback mock hosts only |
| `REST_STATE_DB` | `/data/jobs.sqlite3` |
| `REST_PAGE_SIZE` / `REST_MAX_PAGES` | 2 / 20, with bounds 1 to 100 / 1 to 10,000 |
| `REST_MAX_RESPONSE_BYTES` | 65,536; maximum 10 MiB |
| `REST_MAX_ATTEMPTS` | 4; maximum 10 |
| `REST_JOB_TIMEOUT_SECONDS` | 120; maximum 3,600 |
| `REST_REQUEST_TIMEOUT_SECONDS` | 5; must be shorter than the job deadline |
| `REST_TOKEN_MARGIN_SECONDS` | 5; maximum 60 |
| `REST_IDEMPOTENCY_WINDOW_SECONDS` | 86,400; must exceed the job deadline |

These bounds govern token requests, API attempts, pagination and retry waits.
The persisted job deadline and per-page/per-write API attempt counts survive
restarts. Request timeouts bound connection and response I/O; deployment DNS
resolution must also be bounded by the platform. Origins
must contain no user information, path, query or fragment. HTTPS is required
outside the explicit local HTTP allowlist. Do not put secrets in origins, job
bodies, logs or command lines. For a real deployment supply secret-managed
environment overrides, disable local HTTP, use TLS and restrict ingress.
The synthetic bootstrap services must be replaced by the real adapters.

### State and mock contracts

The named `rest-jobs` volume preserves job inputs, validated pages, completed
cursor checkpoints and immutable write operations. Existing configuration-only
job tables are migrated on startup, retaining queued jobs. A Linux file lock
serializes executors sharing this local SQLite volume; this is a single-host
recipe, not a distributed database or multi-host lease. The OS releases the
lock on process exit. Running jobs resume with their original deadlines,
configuration identity and retry budgets; changing non-secret configuration
ends an in-progress job explicitly. The separate
`rest-contacts` volume preserves mock write keys, exact-byte payload digests and
stored results. Restarting containers retains them; `make down` removes the
volumes. They contain synthetic customer data and still need appropriate access
controls when adapted. The mock retains keys until the volume is deleted; it
does not simulate a real API's retention expiration.

The source mock accepts `group=demo`, returns `acct-1` then `acct-2` using the
opaque `page-two` cursor, and rejects other groups or cursors. The CRM mock
requires `Idempotency-Key`, commits each new key with its payload digest and
response, returns the stored response for identical bytes, and returns HTTP 409
for different bytes. The worker uses these same endpoints during sync.
Authenticated `GET /v1/contacts` exposes confirmed mock records for verification.

## 4. Happy-path business tests

Run the signed fixtures with the same HookScope dependency used by CI:

```sh
make test RECIPE=customer-rest-api-client
```

[The tests](tests/test_rest_happy_paths.py) sign each fixture's `trigger` with
`common.fixtures.generic_event`, submit the exact bytes to HookScope, and use
the recipe's forwarding rule to reach a worker over HTTP. Acceptance leaves a
queued SQLite job before any source or CRM request. The test then runs the
normal executor with its HTTP client against local OAuth, source and CRM mocks.

| Synthetic fixture | Expected business outcome |
|---|---|
| [Regional accounts](fixtures/regional-accounts.json) | Five exact contact records across three pages, preserving accents, Japanese text, punctuation and revisions |
| [Empty middle page](fixtures/empty-middle-page.json) | Two contacts and three completed pages, including the empty page's continuation cursor |
| [Empty account group](fixtures/empty-account-group.json) | Completed job with one page and zero contacts, without acquiring a CRM token |

Fixture cursors include spaces, plus signs, slashes, ampersands and a question
mark. Tests verify that the source receives each complete cursor as one query
value. They also verify separate source and CRM credentials and scopes, one
token exchange per used API, unique write keys, exact persisted payloads,
confirmed mock CRM IDs and final job counts. The regional fixture gets a second
signed sync with one changed account revision. Only that revision creates a new
confirmed write; the other four contacts retain their existing operations.

The JSON files contain public synthetic account data, trigger inputs, source
pages and independently listed expected contacts. Signatures are generated at
execution time using the shared demo secret. The tests override the source's
small `demo` dataset with these pages while retaining the bootstrap token and
CRM persistence contracts. The Compose probe continues to exercise the shipped
two-page dataset. These tests run in the full Python 3.11 and 3.12 CI suites.

## 5. Failure and recovery tests

Run the same recipe test command above. [Failure tests](tests/test_rest_failures.py)
use the signed trigger, normal executor and local HTTP source, OAuth and CRM
services from the business fixtures.

| Exercise | Checked outcome |
|---|---|
| Target 429 or 500 followed by recovery | Backoff is observed and the retried write uses identical bytes and key, producing five confirmed contacts |
| Repeated signed trigger before and after completion | One durable job and five writes |
| Later trigger submitted before an earlier trigger for the same record revisions | Two completed jobs share the same five recorded write operations |
| Worker exits after the CRM commits but before confirmation is saved | A new executor replays the persisted page and key, preserves the original deadline and creates five effects from six POSTs |
| Target outage on the second page, followed by worker restart | The confirmed first page stays checkpointed and the unconfirmed write is retried with identical bytes and key |
| Repeated cursor or invalid record on the second page | Processing stops with only the first page's two confirmed contacts |
| Permanent target rejection or exhausted retry budget | Job reports its terminal error and confirmed progress without claiming completion |
| Tampered signed trigger | Signature rejection prevents worker, source, OAuth and CRM calls |

The interruption tests raise `SystemExit` at the HTTP boundary or during
backoff, then construct a new executor using the same SQLite database. They
exercise persisted recovery state without killing an operating-system process.
The outage recovery stays within the job's original deadline and remaining
attempt budget. The CRM mock retains its idempotency records throughout.

Out-of-order trigger labels use identical immutable source revisions. Ordering
different business revisions requires a customer-specific source and target
contract. Jobs marked `uncertain` stop for reconciliation. Sending their
trigger again returns the stored outcome and does not restart the job.

These tests use synthetic data and injected failures. They run in the full
Python 3.11 and 3.12 CI suites with the pinned HookScope dependency.

## 6. Troubleshooting

Start with the same job ID at each boundary. A successful HookScope forward to
the worker confirms acceptance. Check the worker's job status to establish
whether the source pages and CRM writes completed.

### Capture, acceptance and completion

From the repository root, set the recipe file and inspect the local services:

```sh
export HOOKSCOPE_RULES_FILE=./recipes/customer-rest-api-client/rules.json
docker compose -f docker-compose.base.yml -f recipes/customer-rest-api-client/docker-compose.yml ps
docker compose -f docker-compose.base.yml -f recipes/customer-rest-api-client/docker-compose.yml logs --tail=100 hookscope worker source crm
```

For a job ID returned by the worker, query its status from inside the private
worker container. Replace the synthetic ID below with the ID being investigated:

```sh
docker compose -f docker-compose.base.yml -f recipes/customer-rest-api-client/docker-compose.yml exec -T worker python - <<'PY'
import json
import urllib.request

job_id = "troubleshoot_demo"
with urllib.request.urlopen("http://localhost:8080/jobs/" + job_id, timeout=5) as response:
    print(json.dumps(json.load(response), sort_keys=True))
PY
```

Use HookScope's authenticated dashboard or forward-history API to inspect the
captured event and the worker's HTTP result. The HookScope event ID and the
payload's `job_id` are separate identifiers. Health checks only prove that the
service can open its database. Likewise, `executor_available: true` reports
the runtime's configured capability. Neither proves a particular job completed.

| Symptom | Likely cause | How to check | Fix |
|---|---|---|---|
| Trigger rejected with HTTP 401 | Wrong generic signing secret or changed body bytes | Inspect the capture's verification and compare the sender's exact bytes with its signing input | Sign the transmitted bytes with the configured secret. Generate a fresh valid request after correcting the sender |
| HookScope captured the trigger, but worker has no job | Forward failed, rule did not select the event, or invalid worker input | Inspect the capture's matched rules, worker forward and error. A worker 400 indicates invalid input | Use the rule's private worker URL and a JSON object containing only a valid `job_id` and `account_group`, each 1–64 ASCII letters, digits, underscores or hyphens |
| Worker returns HTTP 409 | A job ID was reused for another group | Compare the original job's input with the submitted group | Keep the original ID for retries of identical input. Assign a distinct ID to a distinct sync request |
| Worker returns HTTP 503 `storage_unavailable` | Database unavailable, unwritable or busy beyond its timeout | Check volume access, disk capacity and container logs | Restore access to the existing volume and retry acceptance with the same input and ID |
| Job stays `queued` or `running` | Execution loop stopped, another executor holds the file lock, or an HTTP request is still bounded by its timeout | Inspect worker health, process/container state and successive status reads. Compare database counts below | Restore the worker with its existing volume. Run one executor per shared local volume. Pending/running jobs resume subject to their original deadline and budgets |
| `token_rejected` or `token_attempts_exhausted` | Wrong client identity/scope, unavailable token endpoint or exhausted token retries | Check source and CRM credentials independently, endpoint reachability and the sanitized job error | Correct the affected credentials or endpoint. Reconcile the terminal job before starting a new bounded job |
| API 401 followed by failure | Renewed token was rejected, or the target uses an incompatible authentication contract | Check which API failed and its token endpoint's client/scope contract | Correct that API's credentials or adapter. Each request permits one token renewal within its attempt budget |
| API 429 or 500, slow progress | Rate limiting or transient target outage | Observe job progress and upstream status. Check `Retry-After`, request timeout, job deadline and remaining attempts | Let bounded retries proceed. Restore the endpoint before the deadline. Avoid overlapping new jobs as a rate-limit workaround |
| `api_rejected` | Permanent API rejection, such as an unsupported group, schema or permission | Read the sanitized error and last confirmed page/contact counts. Check source/target API contract without sharing credentials or payloads | Correct the group, schema or permission. Reconcile any unconfirmed write before creating another job |
| `cursor_repeated`, `invalid_page`, `invalid_record` or `duplicate_page_record` | Invalid pagination or source records | Compare the adapter contract with the failing source page. The persisted page may contain customer data | Correct the source adapter and validate its fixtures. Preserve checkpoints and confirmed writes |
| `operation_payload_conflict` or target HTTP 409 | Same intended operation/key now has different bytes, or a target key conflict | Compare the retained operation digest with the target's stored result through an authorized support path | Preserve the original bytes and key. Resolve revision/identity semantics with the API owner before another write |
| `deadline_exhausted`, `page_limit_exceeded` or `write_attempts_exhausted` | Configured bounds reached | Check the job's counts and retained configuration and deadline | Choose suitable bounds for a new job after reconciliation. Restarting the old job does not grant a fresh budget |
| `configuration_changed` | A running job was reopened with a changed non-secret configuration identity | Compare source/target origins, client identities, scopes and execution bounds | Restore the intended configuration for other resumable jobs and reconcile this terminal job before a new run |
| `uncertain` or `write_result_unconfirmed` | A write was sent without a confirmed result, or the response was ambiguous | Inspect confirmed operations and unconfirmed sent operations below. Query the target by its agreed key contract | Reconcile with the target. Repeating the terminal trigger returns its stored result and does not restart it |
| `idempotency_window_expired` | The target's deduplication guarantee no longer covers the original write | Check the first-send time against the agreed target retention window | Resolve whether the effect exists at the target before choosing a new operation. Keep the original evidence |

### Observed output and business metrics

The Compose smoke check prints the following line after signed intake, two
source pages, two confirmed CRM contacts, and authenticated source/CRM reads.
It has also passed after restarting the worker and CRM with their volumes retained:

```text
Sync verified: signed intake completed, two pages and two confirmed contacts
```

Run it against an isolated local demonstration stack:

```sh
docker compose -f docker-compose.base.yml -f recipes/customer-rest-api-client/docker-compose.yml exec -T worker python smoke.py
```

The probe creates a new synthetic job ID on each run. It is an active sync check
and uses the shipped `demo` group. The runtime intentionally suppresses HTTP
access logs and does not emit per-job success messages. The smoke line is
validation output. Inspect the job API and database counters for business progress.

These JSON status responses were observed using the normal executor and local
HTTP source/CRM mocks with separate temporary databases. The first job used
`account_group=demo`. The second used the unsupported group `unknown`:

```json
{"contacts": 2, "error": null, "executor_available": true, "job_id": "troubleshoot_demo", "pages": 2, "state": "completed"}
{"contacts": 0, "error": "api_rejected", "executor_available": true, "job_id": "troubleshoot_invalid", "pages": 0, "state": "failed"}
```

Both intake responses initially reported HTTP 202 and `state=queued`, with
zero pages and contacts. The completed outcome came from the executor's later
work. The unsupported group stopped at the source with zero CRM contacts.

Read aggregated counters without exporting stored payloads:

```sh
docker compose -f docker-compose.base.yml -f recipes/customer-rest-api-client/docker-compose.yml exec -T worker python - <<'PY'
import os
import sqlite3

path = os.environ["REST_STATE_DB"]
with sqlite3.connect("file:" + path + "?mode=ro", uri=True) as db:
    print("jobs_by_state", db.execute(
        "SELECT state, COUNT(*) FROM jobs GROUP BY state ORDER BY state"
    ).fetchall())
    print("operations", db.execute(
        "SELECT COALESCE(SUM(done), 0), "
        "COALESCE(SUM(CASE WHEN sent_at IS NOT NULL AND done=0 THEN 1 ELSE 0 END), 0), "
        "COALESCE(SUM(attempts), 0) FROM operations"
    ).fetchone())
PY
```

For the two observed jobs above, these queries returned:

```text
jobs_by_state [('completed', 1), ('failed', 1)]
operations (2, 0, 2)
```

The operation tuple means confirmed operations, sent-but-unconfirmed operations,
and total persisted write attempts. These are database-derived business
metrics. They count operations across retained jobs, so a repeated sync sharing
the same revision can add a completed job without adding another operation.
The runtime supplies no Prometheus exporter for these counters. HookScope
transport metrics and successful forwards measure capture/delivery to the worker
and cannot establish CRM completion.

### Recovery and evidence handling

Restarting the worker with the existing `rest-jobs` volume lets queued/running
jobs resume. Preserve `rest-contacts` too when exercising the mock's deduplication
behavior. The executor reuses persisted pages, immutable request bytes and keys.
It retains the original job deadline and attempt budgets. A terminal
`failed`, `uncertain` or `completed` job does not run again when its trigger
is repeated.

Before starting a replacement job, reconcile the old job's confirmed and
unconfirmed operations with the target API owner. A new job can share the same
retained operations for identical record revisions. Changing record identity,
configuration identity or revision may create a new operation. Confirm the
business effect and the target's key retention guarantee first.

Collect the job ID, capture ID, sanitized error, counts, relevant timestamps,
configuration names and target confirmation identifiers through an approved
support channel. Keep tokens, client secrets, authorization headers, full
customer pages and SQLite files out of shared logs. Protect authorized database
snapshots. `make down` removes the local volumes and their recovery evidence.

## Implementation status

Architecture, local configuration, typed core execution, signed happy-path tests
failure-mode business exercises and troubleshooting guidance are available.
The customer handover pack remains to be implemented. Configuration, core and
business tests plus the Compose sync probe run in CI. Documentation checks
validate links and diagram structure.
