# Tracing on-call runbook

Use this runbook for the local `trace-an-integration` stack described in the
[recipe README](README.md). The [signed failure scenarios](TESTING.md#failure-and-recovery-scenarios)
exercise the recovery outcomes below.

## First response

Record the affected event ID, correlation ID, HookScope capture ID and time
window. Confirm the business impact with the integration owner. An HTTP 202 from
HookScope acknowledges capture. The handler's durable `confirmed` state records
a matching target response.

Run commands from the repository root. Define a Compose helper in the current
shell so every command addresses the same stack.

```sh
trace_compose() {
  docker compose -f docker-compose.base.yml -f recipes/trace-an-integration/docker-compose.yml "$@"
}
trace_compose ps
trace_compose logs --since 15m --tail 200 tracer
```

Keep captures and target payloads in a restricted investigation location.
Handler evidence and structured target-write logs exclude contact payloads and
credentials. Receiver captures and the target mock contain customer fields.
Share identifiers, sanitized outcomes and times in incident updates.

## Follow one operation

1. Open the local HookScope dashboard on port 8000, or the configured
   `HOOKSCOPE_PORT`, using the demonstration password `cookbook-trace-admin`.
   Locate the capture and inspect its verification and forwarding history.
   The envelope's `event_id` identifies the immutable operation. Its
   `correlation_id` joins related operations.
2. Query the handler evidence using that event ID. The following read uses the
   handler's private network endpoint from inside its container. Replace the
   synthetic ID with the affected event ID.

```sh
trace_compose exec -T tracer python - contact-created-1 <<'PY'
import json
import sys
from urllib.request import ProxyHandler, build_opener

event_id = sys.argv[1]
opener = build_opener(ProxyHandler({}))
with opener.open("http://tracer:8080/events/" + event_id, timeout=10) as response:
    evidence = json.load(response)
print(json.dumps(evidence, indent=2))
PY
```

The event ID must follow the identifier contract in the README. An empty object
means the handler has no evidence for that ID. It does not prove that a request
never arrived. Signature, envelope or storage failures can occur before evidence
is created.

3. Inspect `state`, `deliveries`, `next_retry` and every attempt.
   `next_retry` is Unix time in seconds. `started_at` is UTC.
   `elapsed_seconds` uses a monotonic clock. A delivery can increase the delivery
   count without adding a target attempt.
4. Join `event_id`, `correlation_id` and `attempt_id` to the tracer logs.
   Each `stage=target_write` log records a completed target attempt.
   The operation key stays stable across retries. Each target request gets a
   fresh attempt ID. Log collection failures can leave committed evidence
   without a corresponding collected log.
5. For a disputed write, look up the target by the exact `operation_key` from
   evidence. This read prints only identity metadata, avoiding the contact body.

```sh
trace_compose exec -T tracer python - REPLACE_WITH_OPERATION_KEY <<'PY'
import json
import sys
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

opener = build_opener(ProxyHandler({}))
try:
    with opener.open("http://target:9000/contacts/" + sys.argv[1], timeout=10) as response:
        contact = json.load(response)
        print(json.dumps({key: contact.get(key) for key in ("id", "event_id", "correlation_id")}))
except HTTPError as error:
    if error.code != 404:
        raise
    print("Target contact absent in this mock instance")
PY
```

Authorized investigators must also compare the target's name and email with the
original captured envelope in a restricted view. Matching IDs alone cannot
establish that the exact contact was written. The local target stores contacts
in memory, so a restart can erase them while handler evidence remains durable.
Confirm target restart history before interpreting an absent contact.

## Choose recovery from the evidence

| Observation | Investigation and action | Expected result |
|---|---|---|
| Capture exists, no handler evidence, forward is 503 or unreachable | Check tracer readiness, service connectivity and storage permissions. Restore intake, then re-send the original capture's `trace-event` forward once. | One target attempt can confirm. Inspect evidence and forwarding history again. |
| Forward is 401 | Check the generic signature secret used by HookScope and `TRACE_TRIGGER_SECRET`. Preserve the signed body and correct the configuration before re-sending. | Valid signatures reach envelope validation. |
| Forward is 400 or 413 | Inspect the original envelope schema and byte limit. Correct the producer for future events and agree with the integration owner how to handle the rejected operation. | Repeated identical invalid input remains rejected. |
| Handler is `retryable`, latest target status is 429 | Read the persisted `next_retry` deadline and attempt count. Wait until the deadline, then re-send the original forward if receiver retries have exhausted. | A fresh target attempt uses the same operation key. Early re-send returns handler 503 and adds no target attempt. |
| Handler is `failed` after four target 429 responses | Escalate the exhausted operation to the integration and target owners with its attempt history. | Later re-send retains 409 and sends no additional target request. |
| Handler is `uncertain`, including an attempt still marked `started` | Preserve the state database and compare the captured operation with the target record. Investigate interrupted requests, lost replies, 5xx responses, redirects and mismatched confirmations. | Re-send retains 409 and adds no target write. Resolution needs a target-specific reconciliation procedure. |
| Response is `event_conflict` | Compare the submitted envelope and configured target origin with the original immutable operation. Escalate conflicting identity reuse to the producer owner. | The original evidence and target operation remain intact. |
| Handler is `confirmed` | Compare its stored confirmation with the target and downstream business evidence if impact remains. | Duplicate re-send returns the stored confirmation without another target request. |
| Response is `processing_busy` | Another process owns the shared state-file lock. Check active requests and target latency, then allow receiver retries after the current request finishes. | A subsequent delivery can obtain the lock. Persistent contention needs investigation. |
| Response is `storage_or_request_unavailable` | Check container logs, free disk space, the mounted state path and permissions. Preserve the volume while restoring service. | Re-check existing evidence before deciding whether to re-send. |

The handler allows four target attempts in total and stores retry deadlines
across restarts. It has no background retry scheduler. HookScope forwarding
attempts and handler target attempts are different counts because early or busy
deliveries can stop before a target request.

An uncertain attempt may already have committed remotely. Preserve its event ID,
operation key and original envelope during investigation. Deleting state or
assigning a new event ID can cause a second business operation. This recipe has
no reconciliation or reset endpoint. A real integration needs an approved
target lookup, idempotency retention and reconciliation procedure before an
operator resolves uncertainty.

## Re-send the original forward

After the selected recovery action permits a re-send, use the original
HookScope capture ID and the configured rule name `trace-event`.

```sh
capture_id=123
curl --fail-with-body --silent --show-error \
  -H 'Authorization: Bearer cookbook-trace-admin' \
  -X POST \
  "http://127.0.0.1:${HOOKSCOPE_PORT:-8000}/api/events/$capture_id/forwards/trace-event/resend"
```

The pinned receiver returns a JSON replay result. Inspect its `status_code`
field for the handler's HTTP status, then query handler evidence again. The
receiver API's own HTTP 200 can contain a handler 409 or 503. A transport failure
can leave that field null. Keep the original capture, event and correlation
identifiers. Avoid repeated re-sends while the retained retry deadline is still
in the future.

Check the capture's forwarding history and dead-letter list in HookScope after
the re-send. A successful receiver-to-handler delivery is confirmed end to end
only when handler evidence reports `confirmed` and the expected target record
matches. The [failure tests](TESTING.md) cover recovery and duplicate behavior
through this exact re-send endpoint.

## Missing metrics or an empty dashboard

Open Grafana on the configured `TRACE_GRAFANA_PORT` or local port 3000, sign in as
`admin` with the demonstration password `cookbook-trace-grafana`, and open
Integration tracing, dashboard UID `cookbook-trace`.

| Symptom | Check |
|---|---|
| Empty rate panels after startup | Allow multiple Prometheus scrapes and select a time range covering the event. Panels use five-minute rate windows and initially show fifteen minutes. |
| All attempt series stay zero | Inspect handler evidence. Signature rejection, early retry and lock contention create no completed target attempt. A crashed attempt can stay `started`. |
| Handler evidence exists but Prometheus has no series | Check the Prometheus service and its tracer scrape target. Inspect tracer `/metrics` from the private network. |
| Prometheus has series but Grafana is empty | Check Grafana datasource provisioning, dashboard UID and the selected time range. |
| Missing log for an existing completed attempt | Check log collection and container restart history. The durable evidence remains the processing record. |
| Readiness is green while writes fail | Inspect target connectivity, storage and attempt evidence. Handler `/healthz` and the processing-available gauge report responder availability. |

The outcome labels are `confirmed`, `retryable`, `failed` and `uncertain`.
`cookbook_trace_target_attempts_total` counts completed attempts by outcome.
The duration count and sum cover completed attempts and support a mean duration.
These aggregate series omit individual IDs. Use evidence and logs to trace an
individual operation.

For a deliberate local verification, the README's `smoke.py` command sends a
synthetic event and checks capture, target confirmation, a Prometheus scrape and
dashboard provisioning. It creates demonstration data, so use it after preserving
incident evidence and confirming that such a write is appropriate.

## Restart, preserve and hand over

Stop the stack while retaining the receiver and handler volumes with
`trace_compose down`. Restart from the repository root with
`make up RECIPE=trace-an-integration`. The target mock is in memory and loses
contacts when its process restarts. Handler evidence in the named `trace-state`
volume survives. Record these different retention boundaries in the incident.

`make down RECIPE=trace-an-integration` removes data volumes. Use it only for an
intentional disposable-demo reset after preserving any needed evidence.

Before closing or handing over the incident, record the affected IDs, time
window, customer impact, capture verification, forward responses, handler state,
retry deadline, target observations and restart history. Name the owner of every
unresolved operation and the next permitted action. Close a recovered operation
after checking its target record and durable confirmation. Keep uncertain or
exhausted operations assigned until an approved business resolution is recorded.
