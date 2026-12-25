"""Require working monitoring and explicit unavailability of event processing."""

import base64
import json
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

OPENER = build_opener(ProxyHandler({}))


def read(url, *, data=None, headers=None):
    request = Request(url, data=data, headers=headers or {})
    try:
        with OPENER.open(request, timeout=5) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()


def main():
    status, body = read("http://tracer:8080/healthz")
    assert status == 200 and json.loads(body)["processing_available"] is False
    status, body = read("http://tracer:8080/events", data=b"{}")
    assert status == 503 and json.loads(body)["error"] == "processing_unavailable"
    assert read("http://target:9000/contacts/startup")[0] == 404
    for _ in range(30):
        status, body = read("http://prometheus:9090/api/v1/query?query=cookbook_trace_processing_available")
        result = json.loads(body).get("data", {}).get("result", [])
        if status == 200 and result:
            assert result[0]["value"][1] == "0"
            break
        time.sleep(1)
    else:
        raise AssertionError("Prometheus did not scrape the bootstrap metric")
    credentials = base64.b64encode(b"admin:cookbook-trace-grafana").decode()
    status, body = read(
        "http://grafana:3000/api/datasources/uid/cookbook-trace-prometheus",
        headers={"Authorization": "Basic " + credentials},
    )
    assert status == 200
    datasource = json.loads(body)
    assert datasource["type"] == "prometheus"
    assert datasource["url"] == "http://prometheus:9090"
    print("Tracing configuration: monitoring ready; event processing unavailable")


if __name__ == "__main__":
    main()
