"""Exercise the CSV HTTP intake and CRM with signed HookScope captures."""

import importlib.util
import json
import sys
from contextlib import ExitStack
from dataclasses import replace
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

RECIPE = Path(__file__).resolve().parents[1]


def load_module(monkeypatch, name, filename):
    spec = importlib.util.spec_from_file_location(name, RECIPE / filename)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


class CSVService(MockServer):
    def __init__(self, service, dispatch):
        super().__init__()
        self.service = service
        self.dispatch = dispatch

    def handle(self, method, path, headers, body):
        credentials = {
            "Authorization": headers.get("authorization", ""),
            "Idempotency-Key": headers.get("idempotency-key", ""),
        }
        code, result = self.dispatch(self.service, method, path, body, credentials)
        return Reply(code, result)


@pytest.fixture
def csv_pipeline(request, tmp_path, monkeypatch):
    case_name = getattr(request, "param", "contacts")
    case = json.loads((RECIPE / "fixtures" / (case_name + ".json")).read_text())
    runtime = load_module(monkeypatch, "csv_runtime", "csv_runtime.py")
    crm_module = load_module(monkeypatch, "csv_crm", "csv_crm.py")
    bootstrap = load_module(monkeypatch, "csv_pipeline_bootstrap", "bootstrap.py")
    config = load_module(monkeypatch, "csv_pipeline_settings", "settings.py")
    settings = config.Settings(
        upload_dir=tmp_path / "uploads",
        state_db=tmp_path / "jobs.db",
        target_origin="http://localhost:9000",
        target_token="csv-fixture-target-token",
        mapping_version="contacts-v1",
        max_file_bytes=100000,
        max_rows=100,
        max_field_chars=4096,
        batch_size=2,
        concurrency=1,
        max_attempts=3,
        request_timeout=2,
        job_timeout=120,
        lease_seconds=10,
        idempotency_window=300,
    )
    source = RECIPE / "fixtures" / (case_name + ".csv")
    checksum = runtime.register_upload(
        settings.upload_dir, case["trigger"]["upload_id"], source, settings.max_file_bytes
    )
    with ExitStack() as stack:
        crm = stack.enter_context(
            CSVService(crm_module.CRM(tmp_path / "crm.db", settings.target_token), bootstrap.dispatch)
        )
        settings = replace(settings, target_origin=crm.url)
        importer = runtime.Importer(settings)
        intake = stack.enter_context(CSVService(importer, bootstrap.dispatch))
        rules = json.loads((RECIPE / "rules.json").read_text())
        rules["rules"][0]["target_url"] = intake.url + "/jobs"
        captures = EventStore(str(tmp_path / "captures.db"))
        outbound = stack.enter_context(httpx.Client(trust_env=False, timeout=5))
        hooks = stack.enter_context(
            TestClient(
                create_app(
                    store=captures,
                    secrets={"generic": fixtures.SECRETS["generic"]},
                    rules=parse_rules(rules),
                    http_client=outbound,
                    admin_password=None,
                    sleep=lambda _seconds: None,
                )
            )
        )
        yield SimpleNamespace(
            case=case,
            retry_attempts=rules["rules"][0]["retry"]["attempts"],
            checksum=checksum,
            settings=settings,
            runtime=runtime,
            importer=importer,
            intake=intake,
            crm=crm,
            hooks=hooks,
            captures=captures,
            http=outbound,
        )


def submit(pipeline, trigger):
    signed = fixtures.generic_event(trigger)
    response = pipeline.hooks.post("/hooks/generic", content=signed.body, headers=signed.all_headers())
    assert response.status_code == 202
    assert response.json()["verification"] == "valid"
    assert response.json()["forwarded_to"] == ["csv-import"]
    return response.json()["id"], signed


def report(pipeline, job_id):
    response = pipeline.http.get(pipeline.intake.url + "/jobs/" + job_id)
    assert response.status_code == 200
    return response.json()


def finish(pipeline):
    # The successful fixtures fit in a bounded number of batches, without retry sleeps.
    for _ in range(pipeline.settings.max_rows + 1):
        if not pipeline.importer.tick():
            return
    pytest.fail("Import did not finish within the fixture row budget")
