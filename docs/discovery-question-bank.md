# Discovery question bank by integration type

Use this bank during discovery with the customer developer, business owner,
source owner and target owner. Start with the shared questions, then use every
section that applies to the proposed data path. A workflow can combine push
notifications, a pull for details and a batch backfill.

Ask for concrete examples and evidence. Record an unknown as an open decision
with its impact, owner and review date. An assumption needs an owner who can
confirm it before implementation or acceptance. Keep credentials and customer
payloads in approved restricted systems; use sanitized examples in meeting notes.

## Capture the discovery record

| Field | What to record |
|---|---|
| Workflow and outcome | Business action, customer impact and person who accepts the result |
| Participants | Business, source, target, operations and security contacts |
| Scope | Accounts, records, operations, environments and explicit exclusions |
| Interfaces | Push, pull and batch steps, with the owner of each boundary |
| Answers and evidence | Agreed answer, supporting contract or sanitized example and date checked |
| Open decisions | Question, impact, accountable owner and review date |
| Acceptance evidence | Observable target result, tolerated delay, error budget and test evidence |

## Questions for every integration

| Ask | Evidence to collect or decision to record |
|---|---|
| What action should happen in the target, and who needs it? What happens today when it fails? | One representative input and expected target result, business priority and acceptance owner |
| Which system is authoritative for each field? How should updates, deletes, merges and conflicting edits behave? | Field mapping, record identifiers, revision rules and excluded operations |
| What delay and error rate can the business tolerate? Is acknowledgement sufficient, or must the target effect be confirmed? | Measurable completion definition and agreed latency and reconciliation criteria |
| What are normal and peak volumes, payload sizes and burst durations? How large could an outage backlog become? | Measured traffic or a dated estimate, limits at each hop and the assumptions behind capacity planning |
| Who provisions access, owns each credential and approves its permissions? How are credentials rotated and revoked? | Identity and permission inventory, approved secret-store references and rotation owners |
| Which fields are sensitive? Where may data, rejected records, logs and backups be stored, and for how long? | Data classification, access and retention decisions for every copy |
| What makes an operation unique? Can the same identifier arrive with changed data? | Identifier scope, duplicate/conflict behavior and target idempotency contract |
| What should happen after a timeout, rate limit or outage? Who can investigate an uncertain write or authorize recovery? | Retry budget, lookup and reconciliation procedure, escalation owner and replay authority |
| How will support find one operation across systems without exposing secrets or payloads? | Correlation identifiers, sanitized evidence fields, monitoring access and escalation contacts |
| What must be proven before acceptance, and which assumptions need a real-system test? | Named success and failure scenarios, environment, evidence owner and unresolved dependencies |

## Push: webhooks and callbacks

Use these questions when another system initiates a request to your endpoint.
Distinguish receipt, durable acceptance, processing and target confirmation.

| Ask | Evidence to collect or decision to record |
|---|---|
| Which event types and accounts can send requests? How are subscriptions created, changed and disabled? | Subscription inventory, provisioning owner and scope-change procedure |
| What bytes, headers, timestamps or URL participate in signature verification? What URL does the sender see through a proxy? | Provider contract, externally visible URL and a signed synthetic fixture verified at the ingress boundary |
| How are signing secrets rotated? Can old and new credentials overlap, and how will a failed rotation be detected? | Rotation sequence, permitted overlap and verification failure alert owner |
| How quickly must the receiver respond? Which response tells the sender to stop or retry, and what does our acknowledgement prove? | Sender timeout and retry contract, acknowledgement boundary and persistence evidence |
| Can deliveries be duplicated, reordered or delayed? Is there an immutable event ID and a trustworthy record revision? | Duplicate fixture, reordered revisions and explicit deduplication and ordering rules |
| What are delivery attempt limits and retention windows? Can the sender list or replay missing events after an outage? | Retry schedule, event availability window and a tested gap-recovery procedure |
| What happens if the receiver cannot persist input or its queue is unavailable? How does it signal backpressure? | Failure response contract, capacity limits and an outage test |
| Can the target commit while its response is lost? How can an operator confirm that effect before replaying? | Target lookup and idempotency evidence, uncertain-write handling and operator authorization |
| Can operators distinguish invalid signatures, rejected content, accepted input and exhausted delivery? | Sanitized status evidence, alert thresholds and accountable service owners |

Start with the [Twilio SMS recipe](../recipes/twilio-sms-to-support-ticket/README.md)
for form bodies and externally visible URLs, the
[queue recipe](../recipes/webhook-to-queue-on-aws/README.md) for acknowledgement
boundaries, and the
[Slack command recipe](../recipes/slack-slash-command-bot/README.md) for a short
response deadline followed by asynchronous work. These demonstrations use mocks;
confirm the real sender and target contracts in an approved test environment.

## Pull: scheduled or on-demand API reads

Use these questions when your integration initiates reads from a source API.
Include downstream writes and their completion evidence in the same discovery.

| Ask | Evidence to collect or decision to record |
|---|---|
| What starts a sync, how often does it run and how fresh must the target be? Can runs overlap? | Trigger owner, freshness objective, concurrency policy and behavior when a run exceeds its interval |
| Which authentication flow, scopes and account boundaries are required? How are token expiry and access revocation handled? | Approved access contract, token lifetime and renewal failure procedure |
| Does the source support full snapshots, changed-since reads or a change feed? How are deleted or merged records represented? | Read contract, initial backfill plan, deletion behavior and coverage gaps |
| How does pagination work? Can records change while pages are read, and when do cursors expire? | Real pagination examples, consistency guarantees and cursor recovery rules |
| Which timestamp, version or cursor defines a checkpoint? Are boundaries inclusive, and how are clock skew and equal timestamps handled? | Checkpoint semantics, overlap/deduplication strategy and examples around a boundary |
| When is a checkpoint advanced relative to confirmed target writes? What survives a restart in the middle of a page? | Durable state model and restart evidence showing that records are neither silently lost nor multiplied |
| Which quotas apply per application, account or endpoint? How should Retry-After, 429s and transient server errors be handled? | Quota scope, request budget, bounded retry policy and a rate-limit test |
| What happens to malformed records, expired cursors or changed schemas? Does one bad record stop the whole sync? | Rejection report, reset/backfill policy and the owner who approves destructive or broad recovery |
| How will we detect a missing record or a run that stopped making progress? Can source and target totals or versions be reconciled? | Progress markers, freshness alerts, reconciliation query and a named investigation owner |

The [REST client recipe](../recipes/customer-rest-api-client/README.md) provides
a starting point for OAuth2 client credentials, pagination, rate limits and
resume behavior. Record which of its assumptions match the customer's API.

## Batch: file imports and scheduled bulk jobs

Use these questions for bounded collections such as CSV uploads, exports or
bulk import jobs. A completed job needs a report that explains every input row
or record.

| Ask | Evidence to collect or decision to record |
|---|---|
| Who produces and submits the batch? How is a complete upload distinguished from a file still being written? | Transfer and completion contract, submission permissions and immutable upload identity |
| What schema, encoding, delimiter, headers and value limits are accepted? How are blank values, dates and time zones interpreted? | Versioned schema and sanitized valid, invalid and boundary examples |
| What are the maximum file size and row count? When must a batch finish, and can multiple batches run together? | Measured size estimates, completion window and resource/concurrency limits |
| What identifies a batch and a row? What happens if the same upload is submitted twice or replaced under the same name? | Content identity, duplicate/conflict rules and retention of accepted source bytes |
| Are updates applied per row or atomically for the whole file? Can some rows succeed while others fail? | Target transaction boundaries and the business policy for partial success |
| How are rows validated before side effects? Which failures are retryable, permanent or uncertain? | Validation rules, outcome categories and examples of the resulting report |
| When is progress saved? Can the process resume after a crash without changing already confirmed target effects? | Checkpoint and source-integrity rules, idempotency retention and a restart test |
| Can rejected rows be corrected and resubmitted separately? How are corrections linked to the original batch without repeating successful work? | Correction workflow, lineage, new-operation identity and operator approval rules |
| How are rate limits, backlog and cancellation handled? What happens to writes already in flight when a job stops? | Bounded retry/concurrency policy, cancellation semantics and uncertain-write investigation |
| Who receives the result, and how are input, confirmed, rejected and unresolved counts reconciled? | Durable report location, record-level evidence, retention policy and acceptance owner |

Use the [CSV import recipe](../recipes/bulk-csv-import/README.md) for
partial-failure reporting and resumable processing. Its mock target is a way
to explore failure behavior; verify the customer's target transaction and
idempotency guarantees separately.

## Turn answers into a design decision

After discovery, review the proposed path with the
[integration design checklist](integration-design-checklist.md).
Carry forward the agreed scope, contracts, acknowledgement boundaries,
recovery rules and acceptance evidence. Give each unresolved question an owner
and a review date; record which questions block implementation or acceptance.

For example, a push notification may contain only a customer ID, requiring a
pull for current details and a batch for historical backfill. Ask all three
sets of questions. Agree how a delayed notification interacts with a newer
snapshot, how the backfill shares target quotas with live traffic and how
duplicates are recognized across those paths.

| Open question | Impact | Owner and next evidence |
|---|---|---|
| Can an API cursor expire during the expected outage window? | A resumed pull might require a new snapshot and reconciliation | Source owner to supply the cursor contract and an expiry example |
| Does the target retain idempotency keys through the backfill window? | A recovered row could repeat a business effect | Target owner to confirm retention and demonstrate duplicate lookup |
| Does a push acknowledgement prove queue acceptance or only receipt? | The business could assume durability before it exists | Ingress owner to demonstrate the unavailable-queue response |

Use the relevant recipe's customer pack to refine integration-specific
questions and acceptance scenarios. Discovery establishes the questions and
evidence needed for a decision; mock results alone do not establish production
readiness.
