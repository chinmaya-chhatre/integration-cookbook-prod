# trace-an-integration

An operator needs to answer what happened to one customer event across webhook
capture, forwarding, handler processing and a target write. This demonstration
links the captured envelope to durable processing evidence, structured logs and
a Grafana dashboard.

## 1. Problem and architecture

The runnable stack uses the pinned HookScope receiver, a tracing handler, a local
CRM-style target mock, Prometheus and Grafana. The handler validates a signed
contact envelope, records the operation before contacting the target, and stores
the target attempt and processing outcome in SQLite.

```mermaid
flowchart TD
    Sender["Signed contact envelope"] --> Receiver["HookScope capture and forwarding"]
    Receiver --> Handler["Tracing handler"]
    Handler --> State["SQLite outcome and attempt records"]
    Handler --> Target["CRM-style target mock"]
    Handler --> Logs["Structured logs"]
    Handler --> Metrics["Prometheus metrics"]
    Metrics --> Dashboard["Grafana"]
```

```mermaid
sequenceDiagram
    participant S as Sender
    participant H as HookScope
    participant W as Tracing handler
    participant T as Target mock
    S->>H: Signed event and correlation IDs
    H->>W: Forward envelope and signature
    W->>W: Validate identity and persist attempt
    W->>T: PUT with correlation, attempt and operation keys
    alt Confirmed write
        T-->>W: Matching contact and confirmation ID
        W->>W: Persist confirmed outcome
        W-->>H: HTTP 200
    else Rate limited
        T-->>W: HTTP 429 with Retry-After
        W->>W: Retain retry time and attempt budget
        W-->>H: HTTP 503
    else Result uncertain
        W->>W: Retain uncertainty for reconciliation
        W-->>H: HTTP 409
    end
    H-->>S: Capture acknowledgement
```

Receiver acknowledgement, handler acceptance and target confirmation are separate
milestones. Use the receiver's capture ID to inspect the stored envelope and
forwarding history. Use its correlation ID to join handler and target evidence.

### Identifier contract

| Identifier | Scope and purpose |
|---|---|
| Event ID | One immutable contact operation within this recipe |
| Correlation ID | Stable across repeated delivery and replay |
| Capture ID | HookScope's record of a single incoming delivery |
| Attempt ID | Fresh UUID for every handler-to-target request |
| Operation key | SHA-256 of the recipe namespace and event ID, used in the target path and Idempotency-Key header |
| Confirmation ID | The target contact ID, which must equal the operation key |

The handler accepts exactly this JSON shape.

```json
{
  "event_id": "contact-created-1",
  "correlation_id": "customer-flow-1",
  "event_type": "contact.upsert",
  "schema_version": 1,
  "payload": {
    "name": "Example",
    "email": "example@example.test"
  }
}
```

Event and correlation IDs contain 1–128 ASCII letters, digits, periods,
underscores or hyphens and begin with a letter or digit. Names contain 1–128
characters and email fields contain 1–254. Control characters, duplicate JSON
keys, unknown fields and unsupported schema versions receive HTTP 400.
The envelope's correlation ID is authoritative over transport headers.

A repeated event must preserve its canonical envelope and target origin.
Conflicting reuse receives HTTP 409. The durable store records a digest, delivery
count and operation key. Payloads and credentials stay out of evidence responses,
metrics and structured logs. The receiver and mock retain payloads for inspection,
so restrict their access and retention.

### Target and recovery behavior

The local mock accepts `PUT /contacts/<operation-key>`. Each request carries
`X-Correlation-ID`, `X-Attempt-ID` and `Idempotency-Key`. A matching HTTP 200 or 201
response confirms the exact expected contact. A confirmed duplicate returns
the stored result without sending another request.

HTTP 429 with an integer Retry-After from 0 through 3600 seconds permits another
attempt after at least one second. The handler persists that time and permits
four target attempts in total. HookScope redelivery or an explicit capture replay
drives eligible retries. The handler has no background retry scheduler. A retry
after HookScope exhausts its forwarding attempts requires replay of the original
capture after the retained retry time.

Unexpected responses, redirects, malformed confirmations, transport failures,
unsupported Retry-After values and interrupted attempts remain uncertain.
Later delivery returns HTTP 409 and retains that outcome. The operator must
compare the target contact and captured envelope before deciding how to resolve
the operation. This demonstration exposes evidence for that investigation.
Automated reconciliation and resetting uncertain operations require an adapter
with the real target's lookup and retention guarantees.

SQLite stores attempt identity before the network request. A process crash can
leave an attempt marked `started` with the event marked `uncertain`. A shared file
lock serializes target writes across handler processes using this state file.
Competing requests receive HTTP 503 and can be redelivered.

## 2. Configuration and startup

Run from the repository root with Docker Compose available.

```sh
make up RECIPE=trace-an-integration
docker compose -f docker-compose.base.yml -f recipes/trace-an-integration/docker-compose.yml exec -T tracer python smoke.py
```

The smoke check sends a signed generic event through HookScope and checks the
durable confirmation, target contact, Prometheus scrape and provisioned dashboard.
CI starts the same stack and requires this smoke check to pass.

Open [local Grafana](http://localhost:3000) with user `admin` and password
`cookbook-trace-grafana`. Find the Integration tracing dashboard. Its panels show
target attempts per second by outcome and mean target request duration in seconds,
both over five-minute windows. The initial dashboard range is fifteen minutes.
A new instance needs multiple scrapes before rate panels have data.

The handler exposes `GET /events/<event-id>` on the private Compose network.
The response includes correlation, operation key, delivery count, retry time as
Unix seconds, and attempt timestamps, durations and sanitized outcomes.
Structured JSON logs use UTC timestamps and monotonic elapsed durations.
Metrics have fixed outcome labels. Individual identifiers stay in evidence and
logs. A log sink failure preserves the committed processing result.

| Setting | Value in recipe.env | Validation |
|---|---|---|
| TRACE_STATE_DB | /data/trace.sqlite3 | Absolute file path without parent traversal |
| TRACE_TARGET_ORIGIN | http://target:9000 | HTTPS origin without credentials, path, query or fragment |
| TRACE_ALLOW_LOCAL_HTTP | true | Explicit exception for target, localhost or 127.0.0.1 |
| TRACE_TARGET_TOKEN | cookbook-trace-target-token | Nonempty token without surrounding whitespace or control characters |
| TRACE_TRIGGER_SECRET | cookbook-trace-trigger-secret | Shared with HookScope's generic signature setting |
| TRACE_MAX_BODY_BYTES | 65536 | Integer from 1 through 1048576 |
| TRACE_REQUEST_TIMEOUT_SECONDS | 5 | Integer from 1 through 30 |

The handler verifies the generic HMAC signature again before processing.
The mock uses disposable in-memory storage and accepts the demonstration token
without enforcing it. A production adapter must establish authentication,
idempotency, confirmation and recovery contracts.

Grafana and HookScope bind to loopback. Handler evidence, target and Prometheus
are reachable through the Compose network. Credentials in recipe.env are local
demonstration values. Configure access, log collection and retention for any
shared deployment.

The named `trace-state` volume retains handler evidence across restarts.
To stop the stack while preserving volumes, run the following command.

```sh
docker compose -f docker-compose.base.yml -f recipes/trace-an-integration/docker-compose.yml down
```

`make down RECIPE=trace-an-integration` discards the receiver and handler volumes.
Use it when intentionally resetting local data.

## 4. Happy-path tests

See the [signed scenario checks](TESTING.md) for fixture coverage and execution.

## 5. Failure-mode tests

The [failure and recovery scenarios](TESTING.md#failure-and-recovery-scenarios)
cover signed capture replay after an intake outage, durable rate-limit deadlines,
attempt-budget exhaustion, target uncertainty and reordered deliveries. Each
scenario checks the recorded outcome and whether another target write occurred.

## 6. Troubleshooting and on-call response

Use the [on-call runbook](RUNBOOK.md) to trace one operation, interpret forwarding
and target evidence, recover eligible retries, investigate uncertain writes, and
check logs, Prometheus and Grafana. It also covers data preservation and incident
handover.

## 7. Customer handover

Use the [customer pack](CUSTOMER-PACK.md) for discovery questions, operator FAQ,
pilot acceptance evidence and a go-live checklist. It identifies the target
contracts, access controls and recovery decisions to resolve with the customer
before enabling live traffic.
