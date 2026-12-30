# Signed tracing scenarios

The happy-path scenarios use synthetic contact envelopes in `fixtures/`.
`new-contact.json` and `unicode-contact.json` share a customer correlation ID
while retaining distinct event, operation and attempt IDs.
`independent-contact.json` represents a separate customer flow.

Run the scenario checks from the repository root.

```sh
python -m pytest -q tests/test_trace_core.py
```

The tests sign the exact fixture bytes with the common generic signing helper
and send them through the handler's HTTP signature check to a real local target
mock. They verify each confirmed contact and its transport identifiers, stored
attempt timing and status, structured logs, and aggregate Prometheus metrics.
Reopening the state database and repeating each envelope must preserve the
confirmation without issuing another target write. Evidence and telemetry must
exclude contact payloads and credentials.

The Compose smoke check described in the recipe README additionally covers
HookScope capture and forwarding, Prometheus scraping and Grafana provisioning.

## Failure and recovery scenarios

Run the signed failure checks with the same pinned HookScope dependency used by
CI available on `PYTHONPATH`.

```sh
make test RECIPE=trace-an-integration
```

These checks send signed generic envelopes through the receiver, the handler's
HTTP signature boundary and a local CRM-style target. The retry clock advances
only inside the tracing handler, so the tests exercise retained deadlines without
waiting for wall-clock backoff.

| Scenario | Required evidence |
|---|---|
| Handler intake outage | Receiver exhausts forwarding, records a dead letter, and retains a replayable capture. Replay after recovery confirms one target write. |
| Target HTTP 429 | The persisted Retry-After deadline survives handler restart. Early replay adds no target attempt. Eligible replay uses a fresh attempt ID and the same operation key. |
| Persistent rate limit | Four target attempts exhaust the durable budget. Later capture replay preserves the failed outcome and sends no additional request. |
| Target HTTP 500 | The handler retains an uncertain attempt across restart and replay. Target investigation is required before resolving it. |
| Target commits but its reply is lost | The target has one contact while handler evidence remains uncertain. Capture replay preserves the evidence without sending another write. |
| Redirect, mismatched confirmation or unsupported Retry-After | The handler retains uncertainty and the observed HTTP status. Replay preserves the original attempt. |
| Reordered distinct events | Each immutable operation retains its own key and attempt, even when both events share a correlation ID. |
| Conflicting duplicate | Reusing an event ID with a changed envelope receives HTTP 409 and preserves the original customer identity and target contact. |

The mock stores contacts by operation key. Distinct event IDs represent independent
operations, so these scenarios make no claim about ordering revisions of a shared
customer record. Uncertain outcomes require the target lookup and reconciliation
described in the recipe README.

The lost-reply test also checks that evidence, logs and metrics exclude the
upstream exception text, contact email and target credential. The full Python
3.11 and 3.12 CI suites include these scenarios. The completed-recipe matrix also
runs this recipe's failure and recovery checks.
