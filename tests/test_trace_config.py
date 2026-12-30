"""Configuration contracts for the integration tracing stack."""

import importlib.util
import json
import sys
import threading
from http.client import HTTPConnection
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RECIPE = ROOT / "recipes" / "trace-an-integration"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, RECIPE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


settings = load("trace_config_settings", "settings.py")
core = load("trace_core_tests", "trace_core.py")


@pytest.fixture
def configured(monkeypatch):
    for line in (RECIPE / "recipe.env").read_text().splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            monkeypatch.setenv(key, value)
    return settings.load_settings()


@pytest.mark.parametrize(
    "key,value",
    [
        ("STATE_DB", "relative.db"),
        ("STATE_DB", "/data/../state.db"),
        ("STATE_DB", "/data/"),
        ("STATE_DB", "/"),
        ("STATE_DB", "/data/state\n.db"),
        ("TARGET_ORIGIN", "http://outside.test"),
        ("TARGET_ORIGIN", "https://user:secret@target.test"),
        ("TARGET_ORIGIN", "https://target.test/path"),
        ("TARGET_ORIGIN", "https://target.test?secret=x"),
        ("TARGET_ORIGIN", "https://target.test#fragment"),
        ("TARGET_ORIGIN", "https://target.test:bad"),
        ("TARGET_ORIGIN", "https://target.test:0"),
        ("TARGET_ORIGIN", "https://target. test"),
        ("ALLOW_LOCAL_HTTP", "yes"),
        ("TARGET_TOKEN", ""),
        ("TARGET_TOKEN", " secret "),
        ("TARGET_TOKEN", "secret\nvalue"),
        ("MAX_BODY_BYTES", "0"),
        ("MAX_BODY_BYTES", "1048577"),
        ("MAX_BODY_BYTES", "1.5"),
        ("REQUEST_TIMEOUT_SECONDS", "0"),
        ("REQUEST_TIMEOUT_SECONDS", "31"),
    ],
)
def test_invalid_settings_fail_closed(configured, monkeypatch, key, value):
    monkeypatch.setenv("TRACE_" + key, value)
    with pytest.raises(ValueError):
        settings.load_settings()


def test_https_and_explicit_local_http_and_secret_redaction(configured, monkeypatch):
    assert configured.target_token not in repr(configured)
    assert configured.max_body_bytes == 65536 and configured.request_timeout == 5
    monkeypatch.setenv("TRACE_ALLOW_LOCAL_HTTP", "false")
    with pytest.raises(ValueError):
        settings.load_settings()
    monkeypatch.setenv("TRACE_TARGET_ORIGIN", "https://target.example.test")
    assert settings.load_settings().target_origin == "https://target.example.test"


def test_private_services_monitoring_and_durable_state():
    services = yaml.safe_load((RECIPE / "docker-compose.yml").read_text())["services"]
    for name in ("tracer", "target", "prometheus"):
        assert not services[name].get("ports")
        assert services[name]["healthcheck"]
    assert services["tracer"]["volumes"] == ["trace-state:/data"]
    assert services["grafana"]["ports"] == ["127.0.0.1:${TRACE_GRAFANA_PORT:-3000}:3000"]
    assert services["hookscope"]["depends_on"]["tracer"]["condition"] == "service_healthy"
    rule = json.loads((RECIPE / "rules.json").read_text())["rules"][0]
    assert rule["target_url"] == "http://tracer:8080/events"
    assert rule["retry"] == {"attempts": 4, "backoff_seconds": 1, "max_backoff_seconds": 30}
    scrape = yaml.safe_load((RECIPE / "prometheus.yml").read_text())["scrape_configs"][0]
    assert scrape["static_configs"][0]["targets"] == ["tracer:8080"]
    datasource = yaml.safe_load((RECIPE / "grafana-datasources.yml").read_text())["datasources"][0]
    assert datasource["url"] == "http://prometheus:9090"
    assert not (RECIPE / ".wip").exists()


def test_runtime_checks_readiness_and_rejects_unsigned_events(configured, monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "trace_core", core)
    monkeypatch.setitem(sys.modules, "settings", settings)
    runtime = load("trace_config_bootstrap", "bootstrap.py")
    server = runtime.ThreadingHTTPServer(("127.0.0.1", 0), runtime.Handler)
    from dataclasses import replace

    server.tracer = core.Tracer(replace(configured, state_db=str(tmp_path / "trace.db")))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = HTTPConnection(*server.server_address, timeout=2)
    try:
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read()) == {"status": "ready", "processing_available": True}
        connection.request("GET", "/metrics")
        response = connection.getresponse()
        assert response.status == 200
        assert b"cookbook_trace_processing_available 1" in response.read()
        connection.request("POST", "/events", body=b"{}")
        response = connection.getresponse()
        assert response.status == 401
        assert json.loads(response.read()) == {"error": "invalid_signature"}
        connection.request("GET", "/missing")
        response = connection.getresponse()
        assert response.status == 404
        response.read()
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_invalid_settings_prevent_listener_start(configured, monkeypatch):
    monkeypatch.setitem(sys.modules, "trace_core", core)
    monkeypatch.setitem(sys.modules, "settings", settings)
    runtime = load("trace_config_startup", "bootstrap.py")
    monkeypatch.setenv("TRACE_TARGET_TOKEN", "")

    def unexpected_listener(*args, **kwargs):
        pytest.fail("listener started before settings validation")

    monkeypatch.setattr(runtime, "ThreadingHTTPServer", unexpected_listener)
    with pytest.raises(ValueError, match="TRACE_TARGET_TOKEN"):
        runtime.main()
