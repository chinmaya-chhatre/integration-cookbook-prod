"""Command parsing and delayed-response decisions have explicit, testable contracts."""

import hashlib
import hmac
import importlib.util
import io
import json
from pathlib import Path
from urllib.parse import urlencode

import pytest

from common import signing

spec = importlib.util.spec_from_file_location("slack_command_core", Path(__file__).parents[1] / "runtime.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)

SECRET = "test-slack-secret"
NOW = 1_800_000_000
CALLBACK = "https://hooks.slack.com/commands/T0123/test/capability"


def form(**changes):
    fields = {
        "team_id": "T0123",
        "command": "/support-status",
        "text": " INC-1042 ",
        "response_url": CALLBACK,
    }
    return urlencode(fields | changes).encode()


def headers(body, timestamp=str(NOW)):
    digest = hmac.new(SECRET.encode(), b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256)
    return {"timestamp": timestamp, "signature": "v0=" + digest.hexdigest()}


def parse(body, request_headers=None, now=NOW):
    return runtime.parse_command(
        body,
        headers(body) if request_headers is None else request_headers,
        now,
        secret=SECRET,
        team_id="T0123",
        command="/support-status",
    )


def test_validated_command_has_stable_reference_and_normalized_incident():
    body = form()
    command = parse(body)
    assert command == parse(body)
    assert command["incident"] == "INC-1042"
    assert command["callback"] == CALLBACK
    assert len(command["job_id"]) == 64
    signed = signing.slack(body, SECRET, timestamp=NOW)
    assert parse(body, {"timestamp": str(NOW), "signature": signed.headers["X-Slack-Signature"]}) == command


def test_verification_uses_exact_timestamp_and_form_bytes():
    body = form()
    timestamp = "0" + str(NOW)
    assert parse(body, headers(body, timestamp))["job_id"] != parse(body)["job_id"]
    normalized_headers = headers(body)
    normalized_headers["timestamp"] = timestamp
    with pytest.raises(runtime.CommandError) as error:
        parse(body, normalized_headers)
    assert error.value.status == 403
    with pytest.raises(runtime.CommandError) as error:
        parse(body.replace(b"+INC-1042+", b"%20INC-1042%20"), headers(body))
    assert error.value.status == 403


@pytest.mark.parametrize("offset", [-301, 301])
def test_signature_freshness_rejects_past_and_future(offset):
    body = form()
    with pytest.raises(runtime.CommandError) as error:
        parse(body, headers(body, str(NOW + offset)))
    assert error.value.status == 403


@pytest.mark.parametrize("offset", [-300, 300])
def test_signature_freshness_boundary(offset):
    body = form()
    assert parse(body, headers(body, str(NOW + offset)))["incident"] == "INC-1042"


@pytest.mark.parametrize("timestamp,signature", [("", ""), ("+1800000000", ""), (str(NOW), "v0=\u00e9")])
def test_malformed_authentication_has_safe_rejection(timestamp, signature):
    with pytest.raises(runtime.CommandError) as error:
        parse(form(), {"timestamp": timestamp, "signature": signature})
    assert error.value.status == 403
    assert str(error.value) == "Command rejected"
    assert CALLBACK not in str(error.value)


@pytest.mark.parametrize(
    "body,status",
    [
        (form(team_id="T9999"), 403),
        (form(command="/other"), 403),
        (form(text="INC-1; shell"), 400),
        (form(text="INC-1234567890123"), 400),
        (form() + b"&team_id=T0123", 400),
        (form().replace(b"text=+INC-1042+", b"text=%FF"), 400),
        (form().replace(b"text=+INC-1042+&", b""), 400),
        (form() + b"&" + b"&".join(f"extra{i}=1".encode() for i in range(29)), 400),
        (b"x" * (runtime.MAX_BODY + 1), 413),
        (b"", 413),
    ],
)
def test_invalid_commands_never_produce_a_job(body, status):
    with pytest.raises(runtime.CommandError) as error:
        parse(body)
    assert error.value.status == status


def test_form_field_limit_accepts_its_boundary():
    body = form() + b"&" + b"&".join(f"extra{i}=1".encode() for i in range(28))
    assert parse(body)["incident"] == "INC-1042"


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.slack.com/commands/secret",
        "https://hooks.slack.com.evil.test/commands/secret",
        "https://hooks.slack.com/commands/secret?extra=1",
        "https://user@hooks.slack.com/commands/secret",
        "https://hooks.slack.com/commands/secret#fragment",
        "https://hooks.slack.com/commands/",
        "http://[invalid/commands/secret",
        "http://callback:9000/commands/demo",
    ],
)
def test_callback_policy_fails_closed(url):
    assert not runtime.callback_allowed(url)
    with pytest.raises(runtime.CommandError) as error:
        parse(form(response_url=url))
    assert error.value.status == 400


def test_demo_callback_requires_explicit_exact_origin():
    assert runtime.callback_allowed("http://callback:9000/commands/demo", "http://callback:9000")
    assert not runtime.callback_allowed("http://other:9000/commands/demo", "http://callback:9000")


@pytest.mark.parametrize(
    "status,expected",
    [
        (200, ("completed", 200)),
        (204, ("completed", 200)),
        (302, ("rejected", 200)),
        (403, ("rejected", 200)),
        (429, ("pending", 503)),
        (500, ("pending", 503)),
    ],
)
def test_callback_outcome_contract(status, expected):
    assert runtime.callback_outcome(status) == expected


@pytest.mark.parametrize(
    "callback_status,state,worker_status",
    [
        (204, "completed", 200),
        (429, "pending", 503),
        (403, "rejected", 200),
    ],
)
def test_worker_persists_core_decision(tmp_path, monkeypatch, callback_status, state, worker_status):
    monkeypatch.setenv("SLACK_STATE_DB", str(tmp_path / "slack.db"))
    monkeypatch.setenv("SLACK_LOOKUP_SECONDS", "0")
    runtime.initialize()
    job = parse(form())
    with runtime.connect() as db:
        db.execute(
            "INSERT INTO jobs (id, incident, callback, received) VALUES (?, ?, ?, ?)",
            (job["job_id"], job["incident"], job["callback"], NOW),
        )
    monkeypatch.setattr(runtime.time, "time", lambda: NOW)
    requests = []
    monkeypatch.setattr(runtime, "post", lambda *args: requests.append(args) or callback_status)
    assert runtime.deliver(job["job_id"]) == worker_status
    assert requests == [(CALLBACK, runtime.response_body("INC-1042"), {"Content-Type": "application/json"})]
    assert json.loads(requests[0][1]) == {
        "response_type": "ephemeral",
        "text": "INC-1042: investigation in progress",
    }
    with runtime.connect() as db:
        row = db.execute("SELECT state, attempts FROM jobs").fetchone()
    assert tuple(row) == (state, 1)


@pytest.mark.parametrize("role,path", [("worker", "/jobs"), ("callback", "/commands/demo")])
def test_service_entry_points_reject_non_object_json(role, path):
    status = []
    body = b"[]"
    environ = {
        "PATH_INFO": path,
        "REQUEST_METHOD": "POST",
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": io.BytesIO(body),
    }
    assert runtime.application(role)(environ, lambda code, _: status.append(code)) == [b""]
    assert status == ["400 Bad Request"]
