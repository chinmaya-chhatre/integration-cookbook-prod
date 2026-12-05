# Troubleshooting Slack commands and delayed replies

Use this guide with the [local demonstration](README.md#2-configuration-and-local-demonstration)
and its synthetic credentials. Capture the HTTP status, service health and aggregate job
state before deciding on recovery. Treat every callback URL as a secret capability.
Keep command bodies, signing secrets, response URLs and database dumps out of support logs.

## Check service health

Run from the repository root.

```sh
docker compose -f docker-compose.base.yml -f recipes/slack-slash-command-bot/docker-compose.yml ps
curl --max-time 3 --silent --show-error --output /dev/null --write-out 'ingress HTTP %{http_code}\n' http://127.0.0.1:8082/healthz
docker compose -f docker-compose.base.yml -f recipes/slack-slash-command-bot/docker-compose.yml logs --tail 50 dispatcher worker
```

The ingress health endpoint answers HTTP 200 even if no command can be stored.
Check the command response and database counters as well. The recipe suppresses access
logs to protect callback capabilities, so an empty worker log does not prove completion.
A process traceback can identify a startup or database fault. Review logs privately
before sharing them. The configured four-second lookup runs after acknowledgement.

## Read job counters safely

This command opens the existing shared job database read-only. A missing database raises
an error instead of creating an empty replacement. Run it in `ingress`, which mounts the
job volume, after the service has initialized. The callback service has a different volume.

```sh
docker compose -f docker-compose.base.yml -f recipes/slack-slash-command-bot/docker-compose.yml exec -T ingress python - <<'PY'
import json
import os
import sqlite3
import time
from pathlib import Path

uri = Path(os.environ["SLACK_STATE_DB"]).resolve().as_uri() + "?mode=ro"
with sqlite3.connect(uri, uri=True, timeout=1) as db:
    db.execute("PRAGMA query_only=ON")
    counts = dict(db.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state"))
    pending = db.execute(
        "SELECT COUNT(*) FROM jobs WHERE state = 'pending' AND dispatched = 0"
    ).fetchone()[0]
    overdue = db.execute(
        "SELECT COUNT(*) FROM jobs WHERE state = 'pending' AND received <= ?",
        (time.time() - 1740,),
    ).fetchone()[0]
    attempts = db.execute("SELECT COALESCE(SUM(attempts), 0) FROM jobs").fetchone()[0]
print(json.dumps({
    "jobs_by_state": counts,
    "outbox_pending": pending,
    "pending_past_deadline": overdue,
    "callback_attempts": attempts,
    "review_required": counts.get("sending", 0) + counts.get("uncertain", 0),
}, sort_keys=True))
PY
```

These counters are a point-in-time diagnostic, not an exported metrics endpoint.
`outbox_pending` counts only pending jobs with an unconfirmed dispatch.
`pending_past_deadline` counts pending jobs older than the worker's 1,740-second guard.
`callback_attempts` includes claims that failed or were interrupted before a POST.
`review_required` counts `sending` and `uncertain` jobs, including an active lookup.

The following outputs were produced from an isolated synthetic command using the real
acceptance and delivery functions, with an injected callback HTTP 500. Before dispatch,
the command is durable and has made no callback attempt.

```json
{"callback_attempts": 0, "jobs_by_state": {"pending": 1}, "outbox_pending": 1, "pending_past_deadline": 0, "review_required": 0}
```

After the worker receives that reference and the callback returns HTTP 500, the worker
answers HTTP 503 and preserves pending state with one attempt. This direct worker check
does not acknowledge the outbox dispatcher.

```json
{"callback_attempts": 1, "jobs_by_state": {"pending": 1}, "outbox_pending": 1, "pending_past_deadline": 0, "review_required": 0}
```

The [failure suite](tests/test_slack_failures.py) separately verifies HookScope retries
through the worker HTTP endpoint, concurrent claims and ambiguous responses.

## Find the failing boundary

| Symptom | Likely cause | How to check | Recovery |
|---|---|---|---|
| Slack reports a timeout | Ingress, proxy or network exceeded three seconds | Measure the command acknowledgement separately from lookup time and check ingress health | Restore ingress and proxy connectivity, then submit a fresh synthetic command |
| Command HTTP 403 | Invalid or stale signature, wrong workspace or unsupported command | Compare configured workspace and command privately, check clock drift, verify exact signed form bytes | Correct the sender configuration or clock, then sign a fresh request |
| Command HTTP 400, 413 or 415 | Malformed form, invalid incident or callback, body limit, or wrong content type | Check the request contract in the recipe README | Send a bounded form-encoded command with a valid incident and approved callback |
| Command HTTP 503 | SQLite locked, unavailable or unwritable | Inspect the job volume, ownership, free space and another writer holding a transaction | Restore storage access, then retry the same signed request while its signature is fresh |
| HTTP 200 but no reply, outbox count grows | Dispatcher cannot reach or authenticate to HookScope | Check dispatcher health, HookScope health and generic-secret alignment | Restore the failed service or configuration so pending outbox work can resume |
| Job is pending and dispatched, with zero attempts | Notification was accepted but worker forwarding did not complete | Inspect the captured generic job reference and forwarding outcome in the local HookScope dashboard | Repair the worker or rule, then review a resend of that captured reference while the job remains eligible |
| Worker HTTP 503 with pending state | Callback explicitly returned 429/5xx | Compare attempt count and HookScope forwarding history | Restore callback availability and allow bounded forwarding retries |
| Worker HTTP 503 with sending state | Another worker owns the claim, or a worker stopped mid-attempt | Check whether a worker is still running and allow its lookup and HTTP timeout to finish | If state remains stuck, investigate whether the receiver acted before considering any recovery |
| Worker HTTP 200 with rejected state | Callback returned a permanent failure, redirected, or failed current destination policy | Check callback policy and private receiver evidence | Correct the integration, then use a fresh command for a new result |
| Worker HTTP 200 with uncertain state | Transport error occurred around the callback | Reconcile the receiver's visible message and any private delivery evidence | Keep automatic replay stopped until an operator resolves the outcome |
| Expired job or pending job past deadline | Callback age or three-attempt budget exhausted | Read age and attempt counters privately | Submit a fresh command after fixing the cause |
| Worker HTTP 404 | Reference is absent from this database | Check the mounted job volume and originating ingress instance | Restore the correct retained volume or investigate the lost state before creating new work |
| Callback mock's messages endpoint HTTP 403 | Missing or incorrect mock bearer token | Check synthetic configuration privately | Use the configured token without placing it in logs or screenshots |

HookScope accepts a notification before its background forwarding finishes.
`dispatched = 1` confirms notification acceptance. Business completion requires the
worker's `completed` state and receiver evidence. Restarting HookScope cannot reconstruct
a lost background task from this recipe's outbox once dispatch is confirmed.

## Review recovery before resending

1. Preserve the job volume and capture the aggregate counters. Record the affected
   internal job reference privately. Restrict database inspection to authorized operators.
2. Resolve connectivity, storage or callback errors first. A pending, undispatched job
   is eligible for the dispatcher to send again. Restarting a service retains named volumes.
3. For pending work already dispatched, inspect HookScope's forwarding history. A reviewed
   resend of the original generic reference uses the existing job, callback and limits.
   It does not renew the callback window or reset the attempt count.
4. For `sending` or `uncertain`, determine whether the receiver already displayed a result.
   If evidence is inconclusive, retain the state for review. The recipe provides no
   safe automatic reclaim or reset command for ambiguous callbacks.
5. After a fix, run a fresh synthetic smoke check and compare the expected three completed
   jobs with the counters. Existing jobs remain in the database, so compare changes
   from the earlier snapshot instead of expecting an empty history.

```sh
docker compose -f docker-compose.base.yml -f recipes/slack-slash-command-bot/docker-compose.yml restart dispatcher worker
docker compose -f docker-compose.base.yml -f recipes/slack-slash-command-bot/docker-compose.yml exec -T ingress python smoke.py
```

Only restart a worker after checking active work. An interrupted claim can remain
`sending` and require review. Avoid `make down` during an investigation because it removes
the demonstration volumes and their evidence.

## Recognize successful validation

The Compose smoke check prints this line after verifying invalid-signature rejection,
prompt durable acknowledgements, deduplication and delayed replies. It is output from
the smoke checker, not a runtime worker log.

```text
Slack stack smoke passed: invalid signature rejected, durable empty acknowledgement under 3 seconds for three signed fixtures, duplicate accepted once, three delayed ephemeral callbacks after slow lookups
```

The failure tests report a separate pytest result. Run them with the CI-pinned HookScope
source importable, as described in the [validation instructions](README.md#4-signed-command-scenarios).
A passing smoke check covers synthetic local callbacks. Customer Slack credentials,
proxy routing and real receiver access need separate deployment validation.
