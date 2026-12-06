"""The local Slack stack keeps command acknowledgement independent of slow work."""

import importlib.util
import io
import json
import time
from pathlib import Path

import pytest
import yaml

from common import fixtures

ROOT = Path(__file__).resolve().parents[1]
RECIPE = ROOT / "recipes" / "slack-slash-command-bot"
spec = importlib.util.spec_from_file_location("slack_demo_runtime", RECIPE / "runtime.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


@pytest.fixture
def configured(tmp_path, monkeypatch):
    for line in (RECIPE / "recipe.env").read_text().splitlines():
        if line and not line.startswith("#"):
            name, value = line.split("=", 1)
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("SLACK_STATE_DB", str(tmp_path / "slack.db"))
    runtime.initialize()
    return runtime


def test_signed_form_is_committed_before_empty_acknowledgement(configured):
    command = fixtures.slack_slash_command(
        command="/support-status", text="INC-1042", url="http://callback:9000/commands/demo"
    )
    headers = command.all_headers()
    environ = {
        "PATH_INFO": "/slack/commands",
        "REQUEST_METHOD": "POST",
        "CONTENT_TYPE": command.content_type,
        "CONTENT_LENGTH": str(len(command.body)),
        "HTTP_X_SLACK_REQUEST_TIMESTAMP": headers["X-Slack-Request-Timestamp"],
        "HTTP_X_SLACK_SIGNATURE": headers["X-Slack-Signature"],
        "wsgi.input": io.BytesIO(command.body),
    }
    status = []
    started = time.monotonic()
    assert configured.application("ingress")(environ, lambda code, _: status.append(code)) == [b""]
    assert status == ["200 OK"]
    assert time.monotonic() - started < 3
    with configured.connect() as db:
        job = db.execute("SELECT * FROM jobs").fetchone()
    assert job["incident"] == "INC-1042"
    assert job["state"] == "pending"
    assert job["dispatched"] == 0


@pytest.mark.parametrize("timestamp,signature,expected", [(1000, "v0=bad", 403), (1, "v0=bad", 403)])
def test_untrusted_or_stale_commands_create_no_jobs(configured, timestamp, signature, expected):
    command = fixtures.slack_slash_command(command="/support-status", text="INC-1042", timestamp=timestamp)
    assert (
        configured.accept(command.body, {"timestamp": str(timestamp), "signature": signature}, 1000)
        == expected
    )
    with configured.connect() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


def test_job_notifications_contain_only_reference_and_use_generic_signature(configured, monkeypatch):
    command = fixtures.slack_slash_command(
        command="/support-status", text="INC-1042", url="http://callback:9000/commands/demo"
    )
    assert (
        configured.accept(
            command.body,
            {
                "timestamp": command.headers["X-Slack-Request-Timestamp"],
                "signature": command.headers["X-Slack-Signature"],
            },
            time.time(),
        )
        == 200
    )
    notifications = []
    monkeypatch.setattr(configured, "post", lambda *args: notifications.append(args) or 200)
    configured.dispatch_once()
    assert len(notifications) == 1
    url, body, headers = notifications[0]
    assert url == "http://hookscope:8000/hooks/generic"
    assert list(json.loads(body)) == ["job_id"]
    assert b"response_url" not in body and b"callback" not in body
    assert headers["X-Signature"]
    with configured.connect() as db:
        assert db.execute("SELECT dispatched FROM jobs").fetchone()[0] == 1


def test_duplicate_signed_commands_keep_one_durable_job(configured):
    command = fixtures.slack_slash_command(
        command="/support-status", text="INC-1042", url="http://callback:9000/commands/demo"
    )
    headers = {
        "timestamp": command.headers["X-Slack-Request-Timestamp"],
        "signature": command.headers["X-Slack-Signature"],
    }
    assert configured.accept(command.body, headers, time.time()) == 200
    assert configured.accept(command.body, headers, time.time()) == 200
    with configured.connect() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1


def test_unavailable_storage_cannot_acknowledge_acceptance(configured, monkeypatch):
    command = fixtures.slack_slash_command(
        command="/support-status", text="INC-1042", url="http://callback:9000/commands/demo"
    )
    monkeypatch.setenv("SLACK_STATE_DB", "/missing-parent/slack.sqlite3")
    assert (
        configured.accept(
            command.body,
            {
                "timestamp": command.headers["X-Slack-Request-Timestamp"],
                "signature": command.headers["X-Slack-Signature"],
            },
            time.time(),
        )
        == 503
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://other:9000/commands/demo",
        "http://callback:9000.evil.test/commands/demo",
        "http://user@callback:9000/commands/demo",
        "https://hooks.slack.com.evil.test/commands/demo",
        "http://callback:9000/commands/demo#secret",
    ],
)
def test_callback_policy_rejects_other_destinations(configured, url):
    assert not configured.allowed_callback(url)


def test_stack_has_durable_jobs_private_workers_and_acyclic_startup():
    services = yaml.safe_load((RECIPE / "docker-compose.yml").read_text())["services"]
    assert services["ingress"]["ports"] == ["127.0.0.1:${SLACK_PORT:-8082}:8080"]
    for name in ("worker", "dispatcher", "callback"):
        assert not services[name].get("ports")
    for name in ("ingress", "dispatcher", "worker"):
        assert services[name]["volumes"] == ["slack-jobs:/data"]
    assert services["hookscope"]["depends_on"]["worker"]["condition"] == "service_healthy"
    assert services["worker"]["depends_on"]["callback"]["condition"] == "service_healthy"
    assert not services["ingress"].get("depends_on")
    assert services["dispatcher"]["depends_on"]["hookscope"]["condition"] == "service_healthy"
    assert not (RECIPE / ".wip").exists()
    assert (RECIPE / "CUSTOMER-PACK.md").is_file()


def test_hookscope_routes_only_verified_job_notifications():
    from hookscope.rules import parse_rules

    rule = parse_rules(json.loads((RECIPE / "rules.json").read_text()))[0]
    assert rule.matches({"source": "generic", "verification": "valid", "body": '{"job_id":"demo"}'})
    for source, verification in (("slack", "valid"), ("generic", "invalid"), ("generic", "unsigned")):
        assert not rule.matches({"source": source, "verification": verification})
    assert rule.target_url == "http://worker:8080/jobs"
    assert rule.retry.attempts == 3
