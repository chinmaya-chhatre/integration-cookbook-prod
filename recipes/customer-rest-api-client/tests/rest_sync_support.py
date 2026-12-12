"""Signed sync fixtures reach real HTTP APIs and durable CRM confirmations."""

import importlib
import json
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from hookscope.main import create_app
from hookscope.rules import parse_rules
from hookscope.store import EventStore

from common import fixtures
from common.mocks.base import MockServer, Reply

RECIPE = Path(__file__).resolve().parents[1]


class SyncService(MockServer):
    def __init__(self, role, runtime, case):
        super().__init__()
        self.role = role
        self.runtime = runtime
        self.case = case
        self.settings = None

    def handle(self, method, path, headers, body):
        # The shared HTTP mock records lower-case header names.
        credentials = {
            "Authorization": headers.get("authorization", ""),
            "Idempotency-Key": headers.get("idempotency-key", ""),
        }
        parsed = urlsplit(path)
        if self.role == "source" and method == "GET" and parsed.path == "/v1/customers":
            code, result = self.runtime.dispatch(
                "source", self.settings, "GET", "/v1/customers?group=demo", credentials, body
            )
            if code != 200:
                return Reply(code, result)
            query = parse_qs(parsed.query)
            assert query["group"] == [self.case["trigger"]["account_group"]]
            assert query["limit"] == [str(self.settings.page_size)]
            assert set(query) <= {"group", "limit", "cursor"}
            cursor = query.get("cursor", [None])[0]
            page = next(page for page in self.case["pages"] if page["cursor"] == cursor)
            return Reply(200, page["response"])
        code, result = self.runtime.dispatch(self.role, self.settings, method, path, credentials, body)
        return Reply(code, result)


@pytest.fixture
def pipeline(request, tmp_path, monkeypatch):
    case_name = getattr(request, "param", "regional-accounts")
    case = json.loads((RECIPE / "fixtures" / (case_name + ".json")).read_text())
    monkeypatch.syspath_prepend(str(RECIPE))
    for line in (RECIPE / "recipe.env").read_text().splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            monkeypatch.setenv(key, value)
    runtime = importlib.import_module("bootstrap")
    executor = importlib.import_module("executor")
    settings = importlib.import_module("settings").load_settings()
    with ExitStack() as stack:
        source = stack.enter_context(SyncService("source", runtime, case))
        crm = stack.enter_context(SyncService("crm", runtime, case))
        worker = stack.enter_context(SyncService("worker", runtime, case))
        settings = replace(
            settings,
            source_origin=source.url,
            target_origin=crm.url,
            state_db=str(tmp_path / "jobs.sqlite3"),
        )
        for service in (source, crm, worker):
            service.settings = replace(settings, state_db=str(tmp_path / (service.role + ".sqlite3")))
            runtime.initialize(service.settings)
        settings = worker.settings
        rules = json.loads((RECIPE / "rules.json").read_text())
        rules["rules"][0]["target_url"] = worker.url + "/jobs"
        captures = EventStore(str(tmp_path / "captures.sqlite3"))
        outbound = stack.enter_context(httpx.Client(trust_env=False, timeout=5))
        hooks = stack.enter_context(
            TestClient(
                create_app(
                    store=captures,
                    secrets={"generic": fixtures.SECRETS["generic"]},
                    rules=parse_rules(rules),
                    http_client=outbound,
                    admin_password=None,
                )
            )
        )
        yield SimpleNamespace(
            case=case,
            source=source,
            crm=crm,
            worker=worker,
            captures=captures,
            hooks=hooks,
            http=outbound,
            executor=executor.Executor(settings),
            settings=settings,
        )


def submit(pipeline, trigger):
    signed = fixtures.generic_event(trigger)
    response = pipeline.hooks.post("/hooks/generic", content=signed.body, headers=signed.all_headers())
    assert response.status_code == 202
    assert response.json()["verification"] == "valid"
    return signed


def job_status(pipeline, job_id):
    response = pipeline.http.get(pipeline.worker.url + "/jobs/" + job_id)
    assert response.status_code == 200
    return response.json()
