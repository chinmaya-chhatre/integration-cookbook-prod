# Integration design checklist

Use this checklist with the customer developer, business owner and service
owners before implementing an integration or approving a proof of concept.
Record each decision with supporting evidence, an owner and any unresolved
question. Review it again when the source, target, data contract or recovery
policy changes.

For each applicable row, mark it agreed or open. Mark an excluded case with
its reason and the person who accepted that exclusion. Keep credential values
and customer payloads in the approved restricted systems.

## Design record

| Field | Record |
|---|---|
| Integration and business owner | Name the workflow, customer outcome and person who accepts that outcome |
| Source and target owners | Name the teams responsible for input, processing and the downstream effect |
| Scope and exclusions | Identify the events, records, accounts and operations included in this design |
| Environment and revision | Record the source and target environments, code revision and configuration reference |
| Evidence and review | Link the approved schema, synthetic examples, test results and decision notes |
| Open decisions | Record the question, impact, owner and review date for each unresolved item |

## Review the design

### Outcome and system boundaries

- [ ] Define the business effect and how the customer will verify it in the
  target system. Record the tolerated delay and acceptable error rate.
- [ ] Identify who initiates the operation and which service owns each step.
  Draw the data path, acknowledgement points and persistence boundaries.
- [ ] Record the selected push, pull or batch interface and the constraints
  behind that choice. Include polling windows or upload boundaries where used.
- [ ] Agree on exclusions such as historical backfill, deletes, merges,
  attachments or ordered revisions, and assign their business impact.

### Data contract and identity

- [ ] Agree on schema version, content type, encoding, required fields and
  field mapping. Include limits and examples for empty or invalid input.
- [ ] Define an immutable event or job ID and the business record ID.
  Record the scope of each identifier and who creates it.
- [ ] Define duplicate and conflict behavior. Specify what happens when the
  same ID carries identical input, changed input or simultaneous requests.
- [ ] Decide how delayed and reordered events affect the target. If the
  target represents revisions of one record, define the version comparison
  or ordering rule and test a stale revision.
- [ ] Define pagination, snapshot consistency, checkpoints and resume rules
  for pulls or batches. Record cursor expiry and mutable-source behavior.
- [ ] List personal or sensitive fields and where they are stored, forwarded,
  redacted or deleted. Agree on access and retention for each copy.

### Access and trust boundaries

- [ ] Identify the caller identity, credentials and permissions at each hop.
  Record provisioning and rotation owners and the approved secret store.
- [ ] For webhooks, specify the signed bytes, signature inputs, timestamp
  policy where applicable and the externally visible URL behind proxies.
  Include verification failure behavior and a signed synthetic fixture.
- [ ] Approve destination origins, transport protection, network access and
  any redirect policy. Record who may change destinations or initiate replay.
- [ ] Agree on authorization for configuration, evidence, metrics and
  operator actions. Record the required support access and audit evidence.

### Delivery, acknowledgement and recovery

- [ ] State exactly what each acknowledgement proves. Identify when input,
  queue acceptance, processing state and the target effect become durable.
- [ ] Establish the target's idempotency contract, key scope and retention
  period. Confirm behavior for repeated keys and conflicting request bytes.
- [ ] Define timeouts, retryable responses, backoff, Retry-After handling,
  retry budgets and deadlines. Relate them to quotas and expected outages.
- [ ] Define how a lost acknowledgement or interrupted process is handled.
  Specify how the operator can look up a possibly committed target write.
- [ ] Assign exhausted, rejected and uncertain operations to an owner.
  Document permitted recovery actions, replay preconditions and evidence
  required before authorizing another business operation.
- [ ] Record what survives process, container and host failure. Agree on
  state ownership, concurrency control, backup and restore behavior.
- [ ] Check that capture retention, retry windows and target key retention
  support the agreed recovery procedure.

### Capacity and operational evidence

- [ ] Estimate normal and peak input rates, payload sizes and backlog after
  an outage. Identify source, queue, worker and target quotas and bottlenecks.
- [ ] Agree on concurrency and backpressure behavior. State what the producer
  observes when capacity or storage is unavailable.
- [ ] Choose identifiers that join capture, processing and target evidence.
  Record aggregate metrics and the logs needed to investigate one operation.
- [ ] Assign monitoring and escalation owners. Define signals for delayed,
  rejected, exhausted or uncertain work and missing telemetry.
- [ ] Specify a support evidence package with IDs, times, sanitized outcomes
  and relevant configuration. Restrict access to captured payloads and secrets.

### Validation and review decision

- [ ] Test a representative successful operation and reconcile the expected
  target effect with the processing evidence.
- [ ] Test duplicates, conflicting IDs and applicable reordering. Verify the
  count and contents of target effects after retry or restart.
- [ ] Exercise target rate limits, server errors, intake outages and a lost
  write response. Check deadlines, attempt limits and recovery decisions.
- [ ] Test invalid signatures or permissions, malformed input and configured
  limits. Verify that rejection occurs at the intended boundary.
- [ ] Record how mock results will be validated against the real provider
  and target in an approved test environment.
- [ ] Review unresolved decisions with their owners. Record the approved
  scope, conditions for proceeding and any changes needed before the next
  evaluation or release.

## Example review for a traced contact write

A signed contact event is captured by HookScope, forwarded to a tracing
handler and written to a CRM-style target. The following example uses the
[tracing recipe](../recipes/trace-an-integration/README.md).

| Decision | Evidence or follow-up |
|---|---|
| Completion | A capture acknowledges receipt. Handler evidence must report confirmed, and the expected contact must match the target response. |
| Identity | Keep the event ID and canonical envelope stable on repeat delivery. The correlation ID joins related operations, and each target attempt has its own ID. |
| Recovery | A retained retry deadline controls eligible rate-limit retries. An uncertain write needs target investigation before another business action. |
| Persistence | Handler evidence survives restart with its volume. The demonstration target stores contacts in memory, so record target restart history during investigation. |
| Customer validation | The target owner must establish real authentication, confirmation, idempotency retention and lookup behavior in a customer-controlled test environment. |

For other design boundaries, see the
[queue acknowledgement and worker recipe](../recipes/webhook-to-queue-on-aws/README.md),
[REST pagination and resume recipe](../recipes/customer-rest-api-client/README.md)
and [CSV partial-failure recipe](../recipes/bulk-csv-import/README.md).
Use each recipe's customer pack for its integration-specific acceptance and
handover questions.
