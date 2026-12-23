"""Configuration and startup contracts for the CSV importer."""

import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RECIPE = ROOT / "recipes" / "bulk-csv-import"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, RECIPE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


settings_module = load("csv_config_settings", "settings.py")


@pytest.fixture
def configured(monkeypatch):
    for line in (RECIPE / "recipe.env").read_text().splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            monkeypatch.setenv(key, value)
    return settings_module.load_settings()


@pytest.mark.parametrize(
    "key,value",
    [
        ("TARGET_ORIGIN", "http://evil.test"),
        ("TARGET_ORIGIN", "https://user:secret@crm.test"),
        ("TARGET_ORIGIN", "https://crm.test/path"),
        ("TARGET_ORIGIN", "https://crm.test?token=x"),
        ("TARGET_ORIGIN", "https://crm.test#fragment"),
        ("TARGET_ORIGIN", "https://crm.test:bad"),
        ("TARGET_ORIGIN", "https://crm.test:0"),
        ("ALLOW_LOCAL_HTTP", "yes"),
        ("TARGET_TOKEN", ""),
        ("TARGET_TOKEN", " secret "),
        ("UPLOAD_DIR", "relative"),
        ("UPLOAD_DIR", "/data/../uploads"),
        ("STATE_DB", "/uploads/state.db"),
        ("MAPPING_VERSION", "../contacts"),
        ("MAX_FILE_BYTES", "0"),
        ("MAX_ROWS", "100001"),
        ("MAX_FIELD_CHARS", "1.5"),
        ("BATCH_SIZE", "1001"),
        ("BATCH_SIZE", "0"),
        ("CONCURRENCY", "17"),
        ("MAX_ATTEMPTS", "11"),
        ("REQUEST_TIMEOUT_SECONDS", "30"),
        ("LEASE_SECONDS", "10"),
        ("JOB_TIMEOUT_SECONDS", "30"),
        ("IDEMPOTENCY_WINDOW_SECONDS", "3600"),
    ],
)
def test_invalid_configuration_fails_before_services_start(configured, monkeypatch, key, value):
    monkeypatch.setenv("CSV_" + key, value)
    with pytest.raises(ValueError):
        settings_module.load_settings()


def test_secure_origin_and_limits_and_secret_redaction(configured, monkeypatch):
    assert configured.batch_size == 50 and configured.concurrency == 1
    assert configured.max_rows == 10000
    assert configured.target_token not in repr(configured)
    monkeypatch.setenv("CSV_TARGET_ORIGIN", "https://crm.example.test")
    monkeypatch.setenv("CSV_ALLOW_LOCAL_HTTP", "false")
    assert settings_module.load_settings().target_origin == "https://crm.example.test"
    monkeypatch.setenv("CSV_CONCURRENCY", "2")
    monkeypatch.setenv("CSV_BATCH_SIZE", "1")
    with pytest.raises(ValueError):
        settings_module.load_settings()


def test_private_durable_stack_and_retry_rules():
    rule = json.loads((RECIPE / "rules.json").read_text())["rules"][0]
    assert rule["source"] == "generic" and rule["target_url"] == "http://importer:8080/jobs"
    assert rule["retry"]["attempts"] == 4
    services = yaml.safe_load((RECIPE / "docker-compose.yml").read_text())["services"]
    assert services["importer"]["volumes"] == ["csv-jobs:/data", "csv-uploads:/uploads:ro"]
    assert services["crm"]["volumes"] == ["csv-contacts:/data"]
    assert services["hookscope"]["depends_on"] == {"importer": {"condition": "service_healthy"}}
    for name in ("importer", "crm"):
        assert not services[name].get("ports")
        assert services[name]["healthcheck"]
    assert not (RECIPE / ".wip").exists()
    assert (RECIPE / "CUSTOMER-PACK.md").is_file()


def test_runtime_requires_valid_intake(configured, monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(RECIPE))
    runtime = load("csv_config_bootstrap", "bootstrap.py")
    service = runtime.Importer(replace(configured, state_db=tmp_path / "state.db"))
    assert runtime.dispatch(service, "GET", "/healthz") == (
        200,
        {"status": "ready", "executor_available": True},
    )
    with pytest.raises(runtime.ImportProblem, match="invalid_trigger"):
        runtime.dispatch(service, "POST", "/jobs", b"{}")
    assert runtime.dispatch(service, "POST", "/v1/contacts")[0] == 404
