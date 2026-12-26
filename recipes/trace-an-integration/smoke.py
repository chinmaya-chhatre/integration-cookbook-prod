"""Require signed capture, target confirmation and scraped tracing metrics."""

import base64
import json
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from common.signing import generic

OPENER = build_opener(ProxyHandler({}))


def read(url, *, data=None, headers=None):
    request = Request(url, data=data, headers=headers or {})
    try:
        with OPENER.open(request, timeout=10) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()


def main():
    status, body = read("http://tracer:8080/healthz")
    assert status == 200 and json.loads(body)["processing_available"] is True
    event = {
        "event_id": "stack-contact-1",
        "correlation_id": "stack-correlation-1",
        "event_type": "contact.upsert",
        "schema_version": 1,
        "payload": {"name": "Example", "email": "example@example.test"},
    }
    signed = generic(json.dumps(event).encode(), "cookbook-trace-trigger-secret")
    status, body = read("http://hookscope:8000/hooks/generic", data=signed.body, headers=signed.all_headers())
    assert 200 <= status < 300
    captured = json.loads(body)
    assert type(captured["id"]) is int
    for _ in range(30):
        status, body = read("http://tracer:8080/events/stack-contact-1")
        evidence = json.loads(body)
        if status == 200 and evidence.get("state") == "confirmed":
            break
        time.sleep(1)
    else:
        raise AssertionError("Signed capture did not reach a confirmed target write")
    assert evidence["correlation_id"] == event["correlation_id"]
    assert len(evidence["attempts"]) == 1
    status, body = read("http://target:9000/contacts/" + evidence["operation_key"])
    assert status == 200 and json.loads(body)["correlation_id"] == event["correlation_id"]
    status, body = read("http://tracer:8080/events", data=b"{}")
    assert status == 401
    for _ in range(30):
        status, body = read("http://prometheus:9090/api/v1/query?query=cookbook_trace_target_attempts_total")
        result = json.loads(body).get("data", {}).get("result", [])
        confirmed = [row for row in result if row["metric"].get("outcome") == "confirmed"]
        if status == 200 and confirmed and float(confirmed[0]["value"][1]) >= 1:
            break
        time.sleep(1)
    else:
        raise AssertionError("Prometheus did not scrape the confirmed target attempt")
    credentials = base64.b64encode(b"admin:cookbook-trace-grafana").decode()
    status, body = read(
        "http://grafana:3000/api/dashboards/uid/cookbook-trace",
        headers={"Authorization": "Basic " + credentials},
    )
    assert status == 200
    assert len(json.loads(body)["dashboard"]["panels"]) == 2
    print("Signed capture linked to durable target confirmation; tracing metrics and dashboard verified")


if __name__ == "__main__":
    main()
