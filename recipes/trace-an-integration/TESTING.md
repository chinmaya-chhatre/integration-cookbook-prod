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
