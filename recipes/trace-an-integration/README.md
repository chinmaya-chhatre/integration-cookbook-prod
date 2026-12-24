# trace-an-integration

An operator needs to answer what happened to one customer event across webhook
capture, forwarding, handler processing and a target write. An HTTP success at
one boundary can leave the business outcome unresolved at another. The customer
needs a searchable chain of evidence that survives retries, duplicates and replay.

## 1. Problem and architecture

This page defines the tracing design. The runtime, Compose services, Grafana
panel and scenario tests are planned. The recipe carries `.wip` until its
implementation, failure checks, runbook and customer handover are complete.

The demonstration will use a signed generic HMAC event, the pinned HookScope
receiver, a handler and a local CRM-style target mock. HookScope will capture
and forward the event. The handler will retain processing and target-attempt
outcomes. Structured logs will link the boundaries, and bounded metrics will
summarize outcomes in Grafana. A customer adapter must establish the real
target's write and idempotency contracts before production use.

### Identifier contract

Use distinct identifiers for distinct questions. A correlation ID groups
evidence about one business event. It does not authorize a request or determine
whether a write has already happened.

| Identifier | Scope and lifetime | Purpose |
|---|---|---|
| Business event ID | Sender-defined immutable event identity within a named integration | Detect repeated delivery of the same intended event |
| Correlation ID | Stable across deliveries, retries and replay of that business event | Join capture, handler and target evidence |
| Capture ID | Receiver-local record for one captured delivery | Locate the retained HookScope request and forwarding history |
| Attempt ID | New for each handler-to-target request, including a retry | Distinguish individual requests and their outcomes |
| Target idempotency key | Stable for one intended target operation and its exact payload | Recover repeated writes under the target's retention contract |
| Target confirmation ID | Returned or reconciled target result | Demonstrate the business effect was confirmed |

The signed event envelope will carry `event_id`, `correlation_id`,
`event_type`, `schema_version` and a bounded business payload. The handler
will validate identifier syntax and length before using it in logs or forwarding
headers. Invalid identity will be rejected without a target write. The signed
envelope will be authoritative. Transport headers supplied by an untrusted
caller cannot override its correlation ID.

The same event ID with a different payload or correlation ID will be a conflict.
The handler will persist the accepted identity and payload digest before sending
target requests. The exact permitted character set, limits and HTTP error
responses will be defined with the configuration and implementation.

The outgoing request will include the accepted correlation ID and a newly
assigned attempt ID. It will retain the same target idempotency key and exact
write bytes across retries. Identity and outcome records must survive process
restart. A receiver capture ID can be linked through its captured envelope even
when the receiver does not propagate a custom header. The implementation and
tests must verify the pinned receiver's actual forwarding behavior.

### Architecture

```mermaid
flowchart TD
    Sender["Signed event envelope"] --> Receiver["HookScope capture and forwarding"]
    Receiver --> Handler["Handler and durable outcome store"]
    Handler --> Target["Local target mock"]
    Receiver --> Evidence["Capture history and structured evidence"]
    Handler --> Evidence
    Target --> Evidence
    Handler --> Metrics["Bounded outcome metrics"]
    Metrics --> Dashboard["Prometheus and Grafana"]
    Evidence --> Operator["Operator investigation"]
    Dashboard --> Operator
```

The capture history and durable outcome store will establish processing state.
Logs will provide supporting chronology. Metrics will show aggregate behavior.
A dashboard value alone cannot establish whether one customer's target write
succeeded.

### Sequence

```mermaid
sequenceDiagram
    participant S as Sender
    participant H as HookScope
    participant W as Handler
    participant T as Target mock
    S->>H: Signed envelope with event and correlation IDs
    H->>H: Verify signature and retain capture
    H->>W: Forward captured envelope
    W->>W: Validate and persist event identity
    W->>T: Write with correlation, attempt and operation keys
    alt Confirmed target write
        T-->>W: Confirmation ID
        W->>W: Persist confirmed outcome
        W-->>H: Successful processing response
    else Retryable target response
        T-->>W: 429 or selected transient failure
        W->>W: Persist attempt and retry eligibility
        W-->>H: Explicit retryable failure
    else Target result uncertain
        W->>W: Persist uncertainty and reconciliation need
        W-->>H: Explicit unresolved processing response
    end
    H-->>S: Receiver acknowledgement
```

Receiver acknowledgement timing and forwarding retries depend on the pinned
receiver and will be verified by the runtime tests. Retained capture, handler
acceptance and target confirmation will be reported as separate milestones.
A successful capture response must never be presented as proof of target
completion.

### Retry, duplicate and replay evidence

Every target attempt will record event ID, correlation ID, attempt ID, logical
stage, timestamp, elapsed time, sanitized outcome and optional target
confirmation. Use UTC timestamps and monotonic elapsed durations. Wall-clock
timestamps help navigation but do not establish causal order across machines.

A repeated business event will retain its correlation ID and original outcome.
A replay will create fresh delivery and attempt evidence while retaining the
business identity. A genuinely new business operation will require a new event
identity under the agreed source contract.

The handler will own target retry eligibility and persist it. HookScope may
redeliver a failed handler call, so repeated calls must reuse the persisted
operation. A target 429 will retain its retry time. A lost response after a
possible commit will remain unresolved until identical-key recovery or target
lookup confirms the result. An expired idempotency window will require operator
reconciliation before another write. Replaying a capture must not silently
reset a retry budget or turn an uncertain outcome into a new operation.

### Logs, metrics and dashboard

Structured evidence will use a fixed vocabulary for component, stage and
outcome. It will include validated identifiers as fields, with no payload,
authorization header, signing secret, token or raw target response. External
IDs can themselves be sensitive and need restricted access and retention.
Escape field values through structured serialization to prevent log injection.

Metrics will use bounded component, stage and outcome labels. Correlation,
event, capture, attempt and customer IDs will stay out of metric labels.
The planned Grafana panel will show attempt rates, error counts and latency,
with a defined time window and units. Operators will locate individual events
through restricted evidence queries using the correlation ID. Grafana access,
log collection and retention must be configured for the deployment.

A telemetry sink outage must not change the target's recorded outcome or cause
an additional business write. Missing logs will be a visibility gap. The
durable outcome record will retain the business state needed for recovery.

### Validation and acceptance

| Scenario | Evidence required |
|---|---|
| Signed normal event | Captured envelope, handler record and target confirmation share the same correlation ID |
| Invalid signature or identity | No target write and a sanitized rejection at the expected boundary |
| Duplicate delivery | Stable event identity and one intended target effect, with repeated delivery evidence |
| Target 429 or 500 | Distinct attempt IDs, retained correlation and operation keys, and bounded retry timing |
| Target commit followed by lost response | One target effect, followed by recovered confirmation or explicit uncertainty |
| Restart and capture replay | Retained outcome and retry budget, stable operation identity and fresh attempt evidence |
| Conflicting repeated event | Visible conflict and no replacement of accepted payload or correlation |
| Telemetry unavailable | Durable processing outcome remains inspectable and no extra write is introduced |
| Metrics scrape | No unbounded identifiers or customer data in label values |
| Grafana investigation | Panel units and time window match emitted metrics, with an operator path to restricted event evidence |

The on-call runbook will follow the event from capture through target
confirmation, distinguish transport and business failures, and describe
reconciliation before replay. The customer handover will establish ownership,
retention, target recovery guarantees and launch acceptance thresholds.
