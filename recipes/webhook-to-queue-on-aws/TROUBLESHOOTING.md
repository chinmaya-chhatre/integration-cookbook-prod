# Queue troubleshooting and recovery

Use this guide for the local webhook-to-queue stack. Start from the repository
root and retain the same Compose files used to start it. The public entry point
is the edge on loopback port 8082 by default. Private HookScope, bridge, target
and worker endpoints are reachable inside the Compose network.

## Collect a small diagnostic snapshot

Define a shell helper for the private stack, then inspect service state and
recent worker messages.

```sh
export HOOKSCOPE_RULES_FILE=./recipes/webhook-to-queue-on-aws/rules.json
queue_compose() {
  docker compose --project-directory . \
    -f docker-compose.base.yml \
    -f recipes/webhook-to-queue-on-aws/docker-compose.yml \
    -f recipes/webhook-to-queue-on-aws/private.yml "$@"
}
queue_compose ps
queue_compose logs --since 10m --tail 100 worker
```

These commands inspect state. Review logs locally before sharing them. Keep
bodies, signature values, credentials and receipt handles out of incident notes.
Record the time, producer event ID, capture ID, affected service and HTTP status.

Read source and dead-letter queue counters without receiving messages.

```sh
queue_compose exec -T edge python - <<'PY'
import json
from queue_recipe.queue import client

sqs = client()
attributes = [
    "ApproximateNumberOfMessages",
    "ApproximateNumberOfMessagesNotVisible",
    "ApproximateNumberOfMessagesDelayed",
    "MessageRetentionPeriod",
]
for name in ("cookbook-jobs", "cookbook-jobs-dlq"):
    url = sqs.get_queue_url(QueueName=name)["QueueUrl"]
    result = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=attributes)
    print(json.dumps({"queue": name, **result["Attributes"]}, sort_keys=True))
PY
```

Repeat a snapshot after a known interval to assess progress. Approximate counters
can lag and a zero count alone cannot prove that every business job completed.
The source's configured retention is 345600 seconds and the DLQ's is 1209600
seconds. The source redrive policy allows five receives.

Read worker outcome counts through a read-only SQLite connection.

```sh
queue_compose exec -T worker python - <<'PY'
import json
import sqlite3
from contextlib import closing

with closing(sqlite3.connect("file:/data/outcomes.db?mode=ro", uri=True, timeout=2)) as conn:
    rows = conn.execute("SELECT state, COUNT(*) FROM outcomes GROUP BY state ORDER BY state")
    print(json.dumps(dict(rows)))
PY
```

An unavailable or stopped worker must be restored before using its container
command. A missing database is an error to investigate. Avoid creating an empty
database while diagnosing a lost or incorrectly mounted volume.

## Symptoms and next checks

| Symptom | Likely cause | How to check | Fix and confirmation |
|---|---|---|---|
| Edge returns 403 with `invalid signature` | Wrong source secret, missing signature or changed signed bytes | Compare the producer's configured secret source and exact byte-signing procedure with the recipe; inspect only status and configured secret names | Correct signing and retry the original body under the same event ID; require edge 202 |
| Edge returns 400 with `invalid job` | Unsupported kind, invalid event ID, duplicate JSON keys or malformed JSON | Validate a restricted copy against the message contract in the README | Correct the producer contract; reconcile any earlier accepted identity before changing its body |
| Edge returns 413 with `body too large` | Raw body exceeds the 64 KiB application bound | Check the producer's UTF-8 byte length before sending | Reduce the job payload and coordinate its identity; require successful queue handoff |
| Edge returns 503 with `queue handoff not confirmed; retry with the same event identity` | Queue outage, failed bridge forward, history lookup failure or deadline expiry | Check service health, source queue counters and the private forward history for the returned capture when available | Restore the failed dependency, then retry identical signed bytes with the same event ID; verify the intended bridge forward succeeded |
| HookScope captured a request but the producer never saw success | Capture occurred before queue handoff was confirmed, or the response was lost | Check verification, the `queue-job` rule and the exact `http://bridge:8080/enqueue` forward result | Restore the handoff path and retry with the original identity; reconcile any already completed target job |
| Edge returned 202 but source backlog grows | Worker stopped, target unavailable or worker unable to persist outcomes | Check `queue_compose ps`, worker logs, both queue counters and ledger counts together | Restore the affected service or volume and watch backlog drain while completed outcomes increase |
| Source messages repeatedly become invisible and return | Target 408/425/429/5xx, transport timeout, incomplete completion proof or queue deletion failure | Compare successive counter snapshots with worker/target state and the original business key | Restore the target or queue access; keep the same key and confirm a committed outcome followed by deletion |
| DLQ count rises | Receive budget exhausted for retrying, invalid, blocked or conflicting work | Preserve the incident identity and review the worker outcome, target outcome and restricted envelope evidence | Resolve the cause, reconcile the target, then use the reviewed replay procedure below |
| A job has a `blocked` ledger row | Target returned a permanent response such as 400/401/409, a redirect or an unsupported 202 | Check target-side status evidence and the saved key/digest in restricted storage | Fix target configuration or the adapter contract; approve ledger remediation only after reconciliation |
| Target contains the job while the worker has no completed row | Target committed before a lost response or process interruption | Compare the exact external reference and original-body digest at the target | Restore the worker and reuse the same idempotency key; verify one durable target effect |
| Worker has a completed row but the queue retains a copy | DeleteMessage failed or another copy was queued | Compare ledger evidence and queue state over time | Restore queue deletion access; the completed duplicate can be deleted with the next current receipt without calling the target again |
| Identity conflict after a retry | Same namespace/event ID was reused with different signed bytes | Compare digests in restricted worker and target evidence | Quarantine and investigate the producer; preserve the existing outcome until the owner approves remediation |
| Services lose queue contents after LocalStack replacement | LocalStack queue storage is ephemeral in this demonstration | Check container lifecycle and whether the source still has the original jobs | Reconcile durable target/ledger evidence and recover from an authoritative source; preserve the original identity |

## Interpret actual runtime output

The worker emits this exact line when its loop catches a queue, storage or other
unexpected processing exception.

```text
worker iteration failed; message remains recoverable
```

The line deliberately omits exception text. Check service health, queue access
and the ledger mount to narrow the cause. Retryable HTTP responses handled
normally by the worker can occur without this line. Worker health reports
whether its thread is alive, so a healthy thread can still have a delivery backlog.

The ledger count query produces JSON from the stored outcomes. For a controlled
sample containing one blocked job and one completed job, its output is:

```json
{"blocked": 1, "completed": 1}
```

Only those two outcomes are persisted. Retries, invalid envelopes and conflicts
have no separate ledger state. A stable completed count with a growing queue or
DLQ count calls for queue and target investigation. A blocked count that remains
stable can accompany repeated receives because the worker suppresses further
target calls for that unchanged blocked job.

The queue snapshot prints the actual SQS attribute names. Interpret
`ApproximateNumberOfMessages` as visible backlog,
`ApproximateNumberOfMessagesNotVisible` as in-flight work, and
`ApproximateNumberOfMessagesDelayed` as delayed work. Track the source and DLQ
separately. This recipe supplies polling snapshots and a generic failure log;
configure deployment monitoring and retention alerts for a real AWS rollout.

## Reviewed replay after an outage

1. Restore the failing dependency and preserve the source body, namespace,
   event ID and original-byte digest in restricted evidence.
2. Reconcile the target's external reference and digest against the worker's
   completed or blocked outcome. Confirm whether the target already committed
   the business operation, including when its response was lost.
3. For a retryable job with no conflicting or blocked outcome, authorize replay
   of the exact envelope under the same business key. A producer retry uses the
   exact signed source bytes and the same event ID. A reviewed DLQ recovery
   enqueues the original envelope and confirms acceptance before deleting the
   DLQ copy with its current receipt handle.
4. A blocked outcome requires an explicit remediation decision. Sending it again
   leaves the blocked state in place and avoids another target call. A conflicting
   payload also requires investigation. Preserve both worker and target evidence
   while the owner decides whether the job, adapter or stored outcome needs repair.
5. Require one durable target effect, a matching completed worker outcome and
   eventual removal of the relevant queue copies. Compare before/after counts
   and keep the incident identities for reconciliation.

A process restart preserves mounted ledger and target state. It does not clear
a blocked outcome. Deleting ledger rows or volumes without reconciliation can
lose the evidence needed to distinguish unfinished work from completed effects.
Retain deduplication evidence throughout queue, DLQ and authorized replay windows.

## Reproduce the recovery checks

The deterministic failure suite covers 429/500 and transport failures, process
interruption around target/ledger commits, failed deletion, concurrent duplicates
and out-of-order independent jobs. Run it from the repository root with the
development dependencies installed.

```sh
python -m pytest recipes/webhook-to-queue-on-aws/tests/test_queue_failures.py -q
```

On the running local stack, this check creates isolated temporary queues and
writes a synthetic target job. It exhausts the receive budget, verifies DLQ
arrival, replays the reviewed envelope, recovers through injected 429/500
responses and checks duplicate deletion. It removes its temporary queues on exit.

```sh
queue_compose exec -T edge python failure_smoke.py
```

The successful check prints:

```text
LocalStack retry exhaustion, DLQ arrival, reviewed replay, target 429/500 recovery and duplicate deletion passed
```

Use the read-only snapshot commands for an incident. Reserve the recovery check
for the local demonstration environment where synthetic writes are expected.
The README describes the stack lifecycle, signed fixtures and the limits of
LocalStack persistence. [Recipe setup and contract](README.md)
