"""Signed tracing pipeline using the pinned receiver and real local HTTP services."""

import importlib.util
import json
import sys
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from hookscope.main import create_app
from hookscope.rules import parse_rules
from hookscope.store import EventStore

from common import fixtures
from common.mocks.base import MockServer, Reply
from common.mocks.crm import CrmMock

RECIPE = Path(__file__).resolve().parents[1]


def load_module(monkeypatch, name, filename):
    spec = importlib.util.spec_from_file_location(name, RECIPE / filename)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


class TraceTarget(CrmMock):
    def __init__(self):
        super().__init__()
        self.next_reply = None

    def handle(self, method, path, headers, body):
        if self.next_reply is not None:
            reply, self.next_reply = self.next_reply, None
            return reply
        return super().handle(method, path, headers, body)


class TraceIntake(MockServer):
    """Allow a receiver-to-handler outage without changing the handler."""

    def __init__(self, client, origin):
        super().__init__()
        self.client, self.origin = client, origin

    def handle(self, method, path, headers, body):
        response = self.client.request(
            method,
            self.origin + path,
            content=body,
            headers={"Content-Type": "application/json", "X-Signature": headers.get("x-signature", "")},
        )
        return Reply(response.status_code, response.json())


@contextmanager
def serve_handler(runtime, tracer):
    server = runtime.ThreadingHTTPServer(("127.0.0.1", 0), runtime.Handler)
    server.tracer = tracer
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.fixture
def trace_pipeline(tmp_path, monkeypatch):
    settings = load_module(monkeypatch, "settings", "settings.py")
    core = load_module(monkeypatch, "trace_core", "trace_core.py")
    runtime = load_module(monkeypatch, "trace_failure_runtime", "bootstrap.py")
    records = []
    clock = SimpleNamespace(now=1000)
    # Only the tracing module uses this clock. Receiver and HTTP timeouts use real time.
    monkeypatch.setattr(core, "time", SimpleNamespace(time=lambda: clock.now, monotonic=core.time.monotonic))
    with ExitStack() as stack:
        target = stack.enter_context(TraceTarget())
        config = settings.Settings(
            str(tmp_path / "trace.db"),
            target.url,
            "failure-test-token",
            trigger_secret=fixtures.SECRETS["generic"],
        )
        tracer = core.Tracer(config, log=records.append)
        server = stack.enter_context(serve_handler(runtime, tracer))
        client = stack.enter_context(httpx.Client(trust_env=False, timeout=5))
        origin = f"http://127.0.0.1:{server.server_address[1]}"
        intake = stack.enter_context(TraceIntake(client, origin))
        rules = json.loads((RECIPE / "rules.json").read_text())
        rules["rules"][0]["target_url"] = intake.url + "/events"
        captures = EventStore(str(tmp_path / "captures.db"))
        hooks = stack.enter_context(
            TestClient(
                create_app(
                    store=captures,
                    secrets={"generic": fixtures.SECRETS["generic"]},
                    rules=parse_rules(rules),
                    http_client=client,
                    admin_password=None,
                    sleep=lambda _: None,
                )
            )
        )
        yield SimpleNamespace(
            core=core,
            config=config,
            server=server,
            target=target,
            intake=intake,
            captures=captures,
            hooks=hooks,
            records=records,
            clock=clock,
            attempts=rules["rules"][0]["retry"]["attempts"],
        )


def event(event_id="contact-1", correlation_id="customer-1", name="Example"):
    return {
        "event_id": event_id,
        "correlation_id": correlation_id,
        "event_type": "contact.upsert",
        "schema_version": 1,
        "payload": {"name": name, "email": "example@example.test"},
    }


def submit(pipeline, envelope):
    signed = fixtures.generic_event(envelope)
    response = pipeline.hooks.post("/hooks/generic", content=signed.body, headers=signed.all_headers())
    assert response.status_code == 202
    assert response.json()["verification"] == "valid"
    assert response.json()["forwarded_to"] == ["trace-event"]
    return response.json()["id"]


def replay(pipeline, capture_id):
    response = pipeline.hooks.post(f"/api/events/{capture_id}/forwards/trace-event/resend")
    assert response.status_code == 200
    return response.json()["status_code"]


def restart(pipeline):
    pipeline.server.tracer = pipeline.core.Tracer(pipeline.config, log=pipeline.records.append)
    return pipeline.server.tracer
