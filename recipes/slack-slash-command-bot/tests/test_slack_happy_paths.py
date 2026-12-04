"""Signed Slack forms reach durable jobs, HookScope forwarding and HTTP callbacks."""

import importlib.util
import json
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Thread
from time import monotonic
from urllib.parse import parse_qsl, urlencode
from urllib.request import Request, urlopen
from wsgiref.simple_server import make_server

import pytest

from common import fixtures, signing
from common.mocks.base import MockServer, Reply

RECIPE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("slack_happy_runtime", RECIPE / "runtime.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class CallbackMock(MockServer):
    def handle(self, method, path, headers, body):
        if method == "POST" and path.startswith("/commands/"):
            return Reply(200, text="ok")
        return Reply(404)


@contextmanager
def service(role):
    server = make_server(
        "127.0.0.1",
        0,
        runtime.application(role),
        server_class=runtime.ThreadedServer,
        handler_class=runtime.QuietHandler,
    )
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.fixture
def services(tmp_path, monkeypatch):
    for line in (RECIPE / "recipe.env").read_text().splitlines():
        if line and not line.startswith("#"):
            name, value = line.split("=", 1)
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("SLACK_STATE_DB", str(tmp_path / "commands.db"))
    monkeypatch.setenv("SLACK_LOOKUP_SECONDS", "0")
    runtime.initialize()
    with CallbackMock() as callback, service("ingress") as ingress, service("worker") as worker:
        monkeypatch.setenv("SLACK_DEMO_CALLBACK_ORIGIN", callback.url)
        yield {"callback": callback, "ingress": ingress, "worker": worker}


def command(services, incident, invocation="one"):
    request = fixtures.slack_slash_command(
        command="/support-status",
        text=incident,
        url=services["callback"].url + "/commands/" + invocation,
    )
    # User context and URL escaping remain part of the signed provider form.
    fields = dict(parse_qsl(request.body.decode(), keep_blank_values=True))
    fields.update(user_name="Renée + Support & IT", user_id="U0456", channel_id="C0789")
    return signing.slack(
        urlencode(fields).encode(),
        fixtures.SECRETS["slack"],
        timestamp=int(request.headers["X-Slack-Request-Timestamp"]),
        content_type=request.content_type,
    )


def send(services, request):
    started = monotonic()
    with urlopen(
        Request(
            services["ingress"] + "/slack/commands",
            data=request.body,
            headers=request.all_headers(),
        ),
        timeout=3,
    ) as response:
        result = response.status, response.read(), response.headers["Content-Length"]
    assert monotonic() - started < 3
    assert result == (200, b"", "0")


@pytest.fixture
def pipeline(services, tmp_path, monkeypatch):
    import httpx
    from fastapi.testclient import TestClient
    from hookscope.main import create_app
    from hookscope.rules import parse_rules
    from hookscope.store import EventStore

    data = json.loads((RECIPE / "rules.json").read_text())
    data["rules"][0]["target_url"] = services["worker"] + "/jobs"
    captured = EventStore(str(tmp_path / "captures.db"))
    with ExitStack() as stack:
        outbound = stack.enter_context(httpx.Client(trust_env=False, timeout=10))
        client = stack.enter_context(
            TestClient(
                create_app(
                    store=captured,
                    secrets={"generic": fixtures.SECRETS["generic"]},
                    rules=parse_rules(data),
                    http_client=outbound,
                    admin_password=None,
                )
            )
        )
        actual_post = runtime.post
        notifications = []

        def post(url, body, headers):
            if url != "http://hookscope:8000/hooks/generic":
                return actual_post(url, body, headers)
            notifications.append(body)
            assert headers == signing.generic(body, fixtures.SECRETS["generic"]).all_headers()
            response = client.post("/hooks/generic", content=body, headers=headers)
            assert response.status_code == 202
            assert response.json()["verification"] == "valid"
            return response.status_code

        monkeypatch.setattr(runtime, "post", post)
        yield {**services, "captures": captured, "notifications": notifications}


@pytest.mark.parametrize("incident", ["INC-1", " INC-1042 ", "INC-123456789012"])
def test_signed_form_is_durable_before_any_dispatch(services, incident):
    request = command(services, incident)
    assert b"Ren%C3%A9e" in request.body and b"%26" in request.body
    send(services, request)
    with runtime.connect() as db:
        rows = db.execute("SELECT * FROM jobs").fetchall()
    assert len(rows) == 1
    assert (rows[0]["incident"], rows[0]["state"], rows[0]["dispatched"], rows[0]["attempts"]) == (
        incident.strip(),
        "pending",
        0,
        0,
    )
    assert rows[0]["callback"] == services["callback"].url + "/commands/one"
    assert services["callback"].requests == []


@pytest.mark.parametrize("incident", ["INC-1", " INC-1042 ", "INC-123456789012"])
def test_signed_command_reaches_its_delayed_callback(pipeline, incident):
    request = command(pipeline, incident)
    send(pipeline, request)
    runtime.dispatch_once()
    with runtime.connect() as db:
        row = db.execute("SELECT * FROM jobs").fetchone()
    assert (row["state"], row["dispatched"], row["attempts"]) == ("completed", 1, 1)
    notification = {"job_id": row["id"]}
    assert [json.loads(body) for body in pipeline["notifications"]] == [notification]
    capture = pipeline["captures"].get(1)
    assert (capture["source"], capture["verification"]) == ("generic", "valid")
    assert json.loads(capture["body"]) == notification
    assert "response_url" not in capture["body"] and row["callback"] not in capture["body"]
    forwards = pipeline["captures"].list_forwards(1)
    assert [(f["rule"], f["target_url"], f["status_code"]) for f in forwards] == [
        ("slack-command-job", pipeline["worker"] + "/jobs", 200),
    ]
    callbacks = pipeline["callback"].requests
    assert len(callbacks) == 1
    assert (callbacks[0].method, callbacks[0].path) == ("POST", "/commands/one")
    assert callbacks[0].headers["content-type"] == "application/json"
    assert callbacks[0].json() == {
        "response_type": "ephemeral",
        "text": f"{incident.strip()}: investigation in progress",
    }
    assert "x-slack-signature" not in callbacks[0].headers
    assert "x-signature" not in callbacks[0].headers


def test_separate_invocations_keep_their_own_callback_capabilities(pipeline):
    send(pipeline, command(pipeline, "INC-1042", "alice"))
    send(pipeline, command(pipeline, "INC-2050", "bob"))
    runtime.dispatch_once()
    assert {r.path: r.json() for r in pipeline["callback"].requests} == {
        "/commands/alice": {"response_type": "ephemeral", "text": "INC-1042: investigation in progress"},
        "/commands/bob": {"response_type": "ephemeral", "text": "INC-2050: investigation in progress"},
    }
    with runtime.connect() as db:
        rows = db.execute("SELECT id, state, dispatched, attempts FROM jobs").fetchall()
    assert len({row["id"] for row in rows}) == 2
    assert all(tuple(row)[1:] == ("completed", 1, 1) for row in rows)


def test_lookup_longer_than_slack_deadline_runs_after_acknowledgement(pipeline, monkeypatch):
    monkeypatch.setenv("SLACK_LOOKUP_SECONDS", "3.1")
    send(pipeline, command(pipeline, "INC-1042"))
    assert pipeline["callback"].requests == []
    started = monotonic()
    runtime.dispatch_once()
    assert monotonic() - started >= 3.1
    assert len(pipeline["callback"].requests) == 1
    with runtime.connect() as db:
        assert db.execute("SELECT state FROM jobs").fetchone()[0] == "completed"
