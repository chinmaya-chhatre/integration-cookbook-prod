# AWS queue integration customer pack

Use this pack with the [recipe setup and message contract](README.md) and
[troubleshooting and recovery guide](TROUBLESHOOTING.md). Record the answers,
named owners and acceptance evidence in the customer's deployment handover.

The runnable example uses LocalStack and a persistent HTTP target mock.
GitHub CI validates the Python suites, signed local-stack delivery, failure
recovery, private Compose configuration and Terraform syntax. A real AWS
rollout needs its own environment, security, capacity and recovery validation.

## Discovery questions

| Decision | Questions to resolve | Evidence to record |
|---|---|---|
| Business operation | What independent action does each job request? What proves it completed? | Approved source-to-target mapping and exact durable completion response |
| Producer identity | Who assigns the stable event ID? Can the producer retry identical signed bytes after a timeout? | ID ownership, byte-preserving retry example and reconciliation procedure |
| Acknowledgement | How long will the producer wait? What happens after a 503 or lost response? | Measured handoff latency, timeout budget and bounded producer retry policy |
| Ordering | Can jobs complete in any order? Do multiple events update shared business state? | Approved independent-job contract or a separately reviewed ordering design |
| Deduplication | Does the real target persist the idempotency key and body digest? How does it resolve a lost success response? | Target contract and crash-window reconciliation test |
| Load | What are normal and peak arrival rates, payload sizes and target rate limits? | Capacity measurements, queue age objective and worker concurrency plan |
| Retry budget | Which failures are transient? How long may recovery take before the work expires? | Visibility, receive count, source/DLQ retention and alert thresholds |
| Data handling | Which payload fields contain personal data? Who may access captures, queues, ledgers and backups? | Approved field mapping, access policy and coordinated retention/deletion plan |
| Operations | Who owns producer, queue, worker, target and incident decisions? Who can authorize redrive? | Named primary/backup owners and escalation contacts |
| Recovery | Where is authoritative source data retained? How are target and deduplication records restored together? | Rehearsed restore/reconciliation procedure and replay window |
| Deployment | Where will each service run? How are TLS, private access and credentials managed? | Reviewed hosting, IAM, networking, secrets and monitoring design |

Resolve the completion contract before connecting a real target. The supplied
worker accepts HTTP 200/201 only when the response proves completion for the
same key and digest. An asynchronous target requires an adapter that reconciles
its eventual completion with this contract.

## Frequently asked questions

### What does a successful webhook response mean?

The public edge returns HTTP 202 after it confirms a successful bridge handoff
to the queue for that capture, rule and bridge URL. It says the job was queued.
The worker may still be processing it. Use the target record and completed
ledger outcome to establish business completion.

### Which endpoint should the producer call?

Use the edge at `/hooks/generic`. The local URL is
`http://127.0.0.1:8082/hooks/generic`, with `QUEUE_PORT` available to change
the loopback port. Use the full private Compose command in the README,
including `private.yml`, so the shared HookScope port mapping is removed.
Real deployments need a reviewed TLS endpoint and private internal services.

### Why can one job have several captures or SQS messages?

A queue write can succeed before the producer receives its response.
Producer retries, forwarding retries and standard-queue redelivery can create
more records. Keep the original signed bytes and event ID. The business key
is `namespace:event_id`, with `cookbook` as the demonstration namespace.
Capture IDs, message IDs and receipt handles are correlation or delivery data.

### How are duplicate business actions prevented?

The worker records the business key, original-byte digest and outcome in a
persistent ledger. Completed duplicates skip the target call. The target also
deduplicates the same key and digest, closing the interval where it commits
but the worker has not yet committed its own outcome. Verify that guarantee
with the real target before relying on retries. Reusing an identity with a
different payload produces a conflict requiring review.

### Can the source submit arbitrary JSON or large attachments?

The source sends a UTF-8 object with `event_id`, `kind: "support.job"`
and object-valued `data`. The recipe rejects duplicate JSON keys and enforces
64 KiB raw-body and 128 KiB encoded-envelope bounds. Attachment URLs travel
as metadata. The worker does not download the attachment. Agree on an
approved data mapping and a separate large-object design when needed.

### Does signing expire a request?

Generic HMAC verifies possession of the shared secret over the exact bytes.
This recipe has no timestamp freshness window. Durable business-key evidence
must cover the approved replay period. Agree on source access, secret rotation
and any freshness requirements before rollout.

### What happens when the target is unavailable?

Transport failures, 408, 425, 429 and 5xx leave work undeleted for retry.
The worker changes visibility using bounded exponential delay and jitter.
Permanent responses create a blocked outcome and suppress further target
calls for that unchanged job. Invalid, conflicting and blocked messages remain
available for configured redrive and operator investigation.

### What are the demonstration queue settings?

Source retention is four days, DLQ retention is fourteen days, visibility is
30 seconds, and redrive follows five receives. The worker uses a three-second
target timeout. Choose deployment settings from measured processing time,
outage tolerance and the target's constraints. Deduplication evidence must
outlive the source, DLQ and authorized manual-replay windows.

### Can an operator replay every DLQ message immediately?

First diagnose the failure and reconcile the target key and digest with the
worker outcome. Approve replay of the original envelope only after resolving
the cause. A blocked row needs an explicit remediation decision. Preserve
conflict evidence and existing outcomes. Follow the reviewed replay procedure
in the troubleshooting guide and confirm acceptance before removing the DLQ copy.

### What survives a local restart?

Named volumes retain HookScope captures, worker outcomes and mock target
records across service restarts. LocalStack queue storage is ephemeral across
container replacement in this example. `down -v` intentionally removes local
volumes. Keep authoritative source data and use synthetic jobs for the demo.
A real AWS restore exercise must cover queue, target and deduplication evidence.

### Does the Terraform module deploy the whole integration?

The module defines the standard queue and DLQ with their redrive, retention
and encryption settings. CI runs format, initialization and validation checks.
Hosting, IAM, TLS, private networking, secret management and operational
monitoring require a deployment design. The recipe validation does not apply
infrastructure or use a customer's AWS credentials.

## Proof-of-concept acceptance

Run the commands from the README against synthetic data and retain the exact
configuration and results. The tests exercise the pinned HookScope dependency
`b4e012c304ea69ca29fd544ab0ab2864e5cf11f6`.

| Scenario | Required evidence |
|---|---|
| Signed happy paths | All three fixtures reach the target with the original digest, namespaced key and approved nested data |
| Queue-before-acknowledgement | With the worker paused, edge 202 corresponds to queued work before target completion |
| Rejected ingress | Invalid signatures and unsupported envelopes create no accepted queue work |
| Queue outage | The edge returns a retryable failure when it cannot confirm the bridge handoff |
| Retry recovery | Injected 429/500 and transport failures recover with the original business identity |
| Duplicates and restart | Duplicate copies and restarted worker/target services retain one durable business effect |
| Commit interruption | Lost responses and failures around target/ledger commits retain recoverability and stable idempotency |
| Queue deletion failure | Completed work is deleted on a later receive using the current receipt without another target effect |
| DLQ recovery | Temporary LocalStack queues demonstrate receive exhaustion, DLQ arrival and reviewed replay |
| Static validation | Lint, docs, Compose checks, full Python suites, recipe tests and Terraform validation pass |

Set customer-specific thresholds for acknowledgement latency, queue age,
throughput, target rate limits, recovery time and tolerated data loss. Capture
measurements in the intended environment before approving those thresholds.

## Go-live checklist

- [ ] Business owner approves the message mapping, independent-job assumption and
  durable target completion contract.
- [ ] Producer owner demonstrates byte-preserving retries with a stable event ID
  after a lost response and retryable edge failure.
- [ ] Target owner demonstrates persistent idempotency and reconciliation across
  a target commit followed by a lost response or worker interruption.
- [ ] Deployment owner supplies reviewed hosting, TLS, private service boundaries,
  scoped IAM, secret injection and a tested credential-rotation procedure.
- [ ] Platform owner verifies queue URLs, region, encryption, retention, visibility,
  receive budget and DLQ access in the intended AWS account.
- [ ] Capacity owner measures normal/peak traffic and target latency, then approves
  timeout budgets, worker concurrency and target rate-limit behavior.
- [ ] Data owner approves fields, access, coordinated deletion and retention across
  captures, queue/DLQ, worker ledger, target records and backups.
- [ ] Operations owner configures source queue age/backlog, in-flight and DLQ
  monitoring, blocked outcome review and alerts before retention expiry.
- [ ] On-call owners rehearse the troubleshooting guide, restricted evidence
  collection and escalation across producer, worker, queue and target teams.
- [ ] Recovery owner rehearses consistent restore and reviewed replay while
  preserving original business keys and deduplication evidence.
- [ ] Release owner records passing validation for the exact release revision
  and completes the proof-of-concept acceptance table with customer evidence.
- [ ] Business and operations owners sign off the recovery objectives, support
  coverage, release window and rollback/reconciliation procedure.

## Handover record

| Required record | Customer entry |
|---|---|
| Business use case and approved field mapping | |
| Producer, platform, target and on-call owners | |
| Release revision and validation evidence | |
| Environment, region and approved service endpoints | |
| Credential references and rotation owner, without secret values | |
| Load, acknowledgement and queue-age acceptance thresholds | |
| Retry, retention and deduplication windows | |
| Monitoring location, escalation contacts and support coverage | |
| Restore, reconciliation, redrive and rollback approvals | |
| Acceptance date and business/operations sign-off | |

For a rollback, stop new ingress through the approved deployment procedure,
preserve queued work and all outcome evidence, and reconcile in-flight target
operations before restarting or replaying. Restoring an older ledger beside
newer target state requires authoritative reconciliation to preserve idempotency.
