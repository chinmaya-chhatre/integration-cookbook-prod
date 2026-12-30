# Customer handover for integration tracing

Use this pack with the producer owner, target API owner, integration operator
and security approver. The [recipe](README.md) runs signed synthetic contact
events through HookScope, a tracing handler and a local CRM-style mock, with
Prometheus and Grafana. Use the [on-call runbook](RUNBOOK.md) for investigation
and the [scenario checks](TESTING.md) for repeatable acceptance evidence.

The local stack demonstrates capture, correlation and recovery behavior.
Before using a real target, implement its authentication, confirmation and
reconciliation contracts and validate them in a customer-controlled test
environment. Assign a named owner to each open decision below.

## Discovery questions

| Area | Questions to resolve | Evidence to collect |
|---|---|---|
| Business outcome | What customer action produces an event, and what target change proves success? Who owns a disputed or delayed write? | A synthetic source envelope, expected target record and business acceptance owner |
| Identity | Who assigns immutable event IDs and stable correlation IDs? Can different operations share a correlation ID? How are corrections and revisions represented? | Agreed ID rules and examples of duplicate, conflicting and reordered events |
| Capture and forwarding | Which receiver rule sends the event to the handler? Who can inspect captures and approve re-send? | Approved route, signature secret ownership and a captured synthetic event with its forward history |
| Target contract | What response confirms the exact intended write? Can the target look up the operation key after a timeout? How long does it retain idempotency results? | Target sandbox results for repeat writes, mismatched confirmations and a lost reply, including lookup and retention guarantees |
| Retry policy | What quotas, Retry-After formats and outage windows apply? Who resolves an exhausted budget or an uncertain attempt? | Agreed timeouts, retry budget, permitted recovery actions and escalation contacts |
| State and ordering | How are handler state, backups and deployment restarts managed? Does the business require ordered revisions of one record? | Backup and restore evidence, state ownership and a documented ordering policy for the real adapter |
| Observability | Which log sink, metrics retention and alerts are available? What evidence can support see without accessing customer payloads? | A joined sample trace, dashboard access list, telemetry retention and an approved incident evidence format |
| Access and data | Who can read receiver captures, handler evidence and target data? Who rotates each credential and approves deletion? | Service access boundaries, secret rotation contacts and retention approvals with credential values kept in the secret store |

## FAQ

**Which response proves the business operation completed?** HookScope's capture
acknowledgement records receipt. Inspect the forward result and the handler's
durable `confirmed` state, then reconcile the exact contact with the target.
The receiver API can return HTTP 200 while its replay result contains a handler
409 or 503. The [runbook](RUNBOOK.md#re-send-the-original-forward) explains how
to inspect that result.

**Which ID should support use?** Start with the HookScope capture ID and the
envelope's event ID. The correlation ID joins related operations. The operation
key identifies the target write, and each target request has a fresh attempt
ID. The envelope's correlation ID is authoritative. Avoid putting names,
email addresses or credentials into IDs.

**Can we repeat an event safely?** Preserve the original event ID, canonical
envelope and target origin. A confirmed duplicate returns its stored result
without another write. Conflicting reuse returns HTTP 409. Distinct event IDs
represent distinct operations, even when they share a correlation ID. A real
target needs an agreed idempotency and lookup contract for the recovery period.

**What happens during a rate limit or outage?** The handler accepts an integer
Retry-After from 0 through 3600 seconds, waits at least one second and retains
the deadline across restarts. It allows four target attempts in total.
HookScope redelivery or an approved re-send drives eligible retries. Early
delivery adds no target attempt. The handler has no background retry scheduler.

**What if the target committed but its response was lost?** The operation
remains `uncertain`. Re-send retains that state without another target write.
The operator must compare the captured envelope, operation key and target
record. The demonstration has no reconciliation or reset endpoint. Agree on
a target-specific resolution procedure before live use, including who can
authorize a further business action.

**Does the dashboard show every customer operation?** Grafana shows aggregate
attempt rates and mean target request duration over five-minute windows.
Individual IDs stay in handler evidence and structured logs. Allow multiple
Prometheus scrapes and select a matching time window. Readiness reports
handler availability, so inspect processing outcomes to assess business health.

**What survives a restart?** Handler evidence persists in the named
`trace-state` volume. The target mock keeps contacts in memory and loses them
on restart. Stopping Compose without removing volumes preserves receiver and
handler data. Record target restart history before interpreting an absent
contact. `make down RECIPE=trace-an-integration` removes data volumes.

**What data appears in support evidence?** Handler evidence, logs and metrics
exclude contact payloads and credentials. HookScope captures and the target
mock retain customer fields. Restrict their access, agree retention and share
sanitized identifiers, times and outcomes during handover.

## Pilot acceptance

Run the README startup and smoke commands on a disposable local stack first.
The smoke check creates a synthetic contact, verifies durable confirmation,
checks a Prometheus scrape and checks the provisioned dashboard. Exercise the
failure scenarios with `make test RECIPE=trace-an-integration`. Repeat the
applicable scenarios with the real adapter in a customer-approved sandbox.

| Scenario | Acceptance evidence |
|---|---|
| One signed event | Capture verification, forward result, handler confirmation and matching target contact join through the expected IDs. Logs record the attempt and metrics include its outcome. |
| Duplicate before and after handler restart | Original envelope and operation key remain stable. The retained confirmation returns without an additional target request. Preserve handler storage during the restart. |
| Distinct reordered events | Each event has its own operation key and confirmation. Record any additional ordering requirements for revisions of the same business record. |
| Handler intake outage | Capture and dead-letter evidence remain available. After restoring intake, one approved re-send of the original forward confirms the expected target operation. |
| Target rate limit | Early delivery adds no target attempt. The retry deadline survives restart. Eligible recovery creates a fresh attempt ID with the original operation key. Four rate-limited attempts leave an assigned exhausted operation. |
| Lost reply or target 500 | Handler evidence remains uncertain across restart and replay. Target investigation identifies whether the exact write occurred, and an owner records the permitted resolution. |
| Invalid signature or conflicting duplicate | Invalid input stops at the intended boundary. Original evidence and the existing target operation remain intact. |
| Monitoring and restore | Operators can find evidence when a dashboard is empty, identify a missing scrape and recover retained handler state from the approved backup procedure. Validate the real deployment's collection and restore process separately. |

For each pilot, record the source and target environment, commit and
configuration references, expected outcome, capture and operation IDs,
observed target effect, timings, and reviewer. Agree on completion-time and
error thresholds from the customer's baseline. Keep unresolved uncertain or
exhausted operations assigned with a next action and decision owner.

## Go-live checklist

- [ ] Producer and target owners approve the envelope, field mapping, event
  identity and correlation rules, including corrections and ordering.
- [ ] The real target adapter implements authentication, exact confirmation,
  idempotency retention and lookup after ambiguous responses. Rehearse
  reconciliation and record who can approve its outcome.
- [ ] Security approves TLS, service access, signature verification, credential
  storage and rotation. Protect receiver captures, handler evidence, metrics,
  Grafana and target records according to their contents.
- [ ] Operators approve timeouts, retry limits, response handling and capacity
  against the real target's quotas. Capture retention covers the agreed
  recovery window, and idempotency retention covers possible re-send.
- [ ] Preserve and back up the receiver and handler state with tested restore
  procedures. Review the shared state-file lock and deployment topology before
  scaling. Record the target's independent persistence guarantees.
- [ ] Establish log collection, telemetry retention, dashboards and alerts
  for failed or uncertain operations and rate-limit pressure. Record
  escalation contacts and rehearse the linked on-call runbook.
- [ ] Record signed pilot evidence and get the business acceptance owner's
  approval before expanding traffic.
- [ ] Define pause and rollback criteria. On a threshold breach, pause new
  traffic, preserve captures and handler state, identify in-flight or uncertain
  writes and reconcile them with the target owner before resuming or replacing
  operations.
