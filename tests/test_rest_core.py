"""Deterministic execution and recovery contracts for the REST sync worker."""

import fcntl
import importlib
import json
import sqlite3
from dataclasses import replace
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

RECIPE = Path(__file__).resolve().parents[1] / "recipes" / "customer-rest-api-client"


@pytest.fixture
def stack(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(RECIPE))
    for line in (RECIPE / "recipe.env").read_text().splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            monkeypatch.setenv(key, value)
    monkeypatch.setenv("REST_STATE_DB", str(tmp_path / "worker.sqlite3"))
    settings = importlib.import_module("settings").load_settings()
    runtime = importlib.import_module("bootstrap")
    client = importlib.import_module("client")
    executor = importlib.import_module("executor")
    services = {
        role: replace(settings, state_db=str(tmp_path / (role + ".sqlite3"))) for role in ("source", "crm")
    }
    for cfg in [settings, *services.values()]:
        runtime.initialize(cfg)
    now, calls, sleeps = [1000.0], [], []

    def sleep(delay):
        sleeps.append(delay)
        now[0] += delay

    def transport(method, url, headers, body, timeout, maximum):
        parsed = urlsplit(url)
        role = "source" if parsed.hostname == "source" else "crm"
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        calls.append((role, method, path, dict(headers), body))
        code, value = runtime.dispatch(role, services[role], method, path, headers, body or b"")
        return client.Response(code, {}, json.dumps(value).encode())

    def accept(job_id="job-1"):
        code, _ = runtime.dispatch(
            "worker",
            settings,
            "POST",
            "/jobs",
            {},
            json.dumps({"job_id": job_id, "account_group": "demo"}).encode(),
        )
        assert code == 202

    def worker(send=transport, cfg=settings):
        return executor.Executor(cfg, client.Client(cfg, send, lambda: now[0], sleep, lambda: 0))

    return SimpleNamespace(
        settings=settings,
        services=services,
        runtime=runtime,
        client=client,
        executor=executor,
        now=now,
        calls=calls,
        sleeps=sleeps,
        transport=transport,
        accept=accept,
        worker=worker,
    )


def status(s, job_id="job-1"):
    return s.executor.job_status(s.settings, job_id)


def writes(s):
    with sqlite3.connect(s.services["crm"].state_db) as db:
        return db.execute("SELECT count(*) FROM writes").fetchone()[0]


def test_complete_two_pages_and_repeat_job_without_duplicate_effects(stack):
    s = stack
    s.accept()
    worker = s.worker()
    assert worker.run_once()
    assert status(s) == {
        "job_id": "job-1",
        "state": "completed",
        "pages": 2,
        "contacts": 2,
        "error": None,
        "executor_available": True,
    }
    s.accept()
    assert not worker.run_once()
    s.accept("job-2")
    assert s.worker().run_once()
    assert status(s, "job-2")["state"] == "completed"
    assert writes(s) == 2
    assert len([c for c in s.calls if c[1] == "POST" and c[2] == "/v1/contacts"]) == 2
    assert len([c for c in s.calls if c[2] == "/oauth/token" and c[0] == "crm"]) == 1


def test_lost_write_response_reuses_exact_key_and_payload(stack):
    s = stack
    lost = [False]

    def transport(*args):
        result = s.transport(*args)
        if args[0] == "POST" and args[1].endswith("/v1/contacts") and not lost[0]:
            lost[0] = True
            raise TimeoutError("sensitive upstream text")
        return result

    s.accept()
    assert s.worker(transport).run_once()
    assert status(s)["state"] == "completed" and writes(s) == 2
    calls = [c for c in s.calls if c[2] == "/v1/contacts"]
    assert calls[0][3]["Idempotency-Key"] == calls[1][3]["Idempotency-Key"]
    assert calls[0][4] == calls[1][4]


def test_crash_after_remote_commit_recovers_persisted_page_and_deadline(stack):
    s = stack

    def crash(*args):
        response = s.transport(*args)
        if args[1].endswith("/v1/contacts"):
            raise SystemExit("process interrupted")
        return response

    s.accept()
    with pytest.raises(SystemExit):
        s.worker(crash).run_once()
    old = s.worker().read_job("job-1")
    assert old["page"] and old["deadline"] == 1120
    s.now[0] += 10
    assert s.worker().run_once()
    assert status(s)["state"] == "completed" and writes(s) == 2
    assert s.worker().read_job("job-1")["deadline"] == old["deadline"]
    assert len([c for c in s.calls if c[0] == "source" and c[1] == "GET"]) == 2


@pytest.mark.parametrize(
    "case", ["invalid_record", "duplicate_page_record", "invalid_page", "page_too_large"]
)
def test_entire_page_is_validated_before_any_write(stack, case):
    s = stack
    good = {"id": "a", "revision": "1", "name": "Demo"}
    page = {"items": [good, {"id": "invalid"}], "next_cursor": None}
    if case == "duplicate_page_record":
        page["items"] = [good, good]
    if case == "invalid_page":
        del page["next_cursor"]
    if case == "page_too_large":
        page["items"] = [good] * 3

    def transport(*args):
        if args[0] == "GET":
            return s.client.Response(200, {}, json.dumps(page).encode())
        return s.transport(*args)

    s.accept()
    s.worker(transport).run_once()
    assert status(s)["state"] == "failed" and status(s)["error"] == case
    assert status(s)["pages"] == 0 and writes(s) == 0


@pytest.mark.parametrize("header,expected", [("3", 3), (formatdate(1004, usegmt=True), 4), ("bad", 1)])
def test_rate_limit_delay_seconds_date_and_fallback(stack, header, expected):
    s = stack
    limited = [False]

    def transport(*args):
        if args[0] == "GET" and not limited[0]:
            limited[0] = True
            return s.client.Response(429, {"retry-after": header}, b"{}")
        return s.transport(*args)

    s.accept()
    s.worker(transport).run_once()
    assert status(s)["state"] == "completed" and s.sleeps == [expected]


def test_server_delay_beyond_deadline_stops_without_early_retry(stack):
    s = stack

    def transport(*args):
        if args[0] == "GET":
            return s.client.Response(429, {"retry-after": "99999999999999"}, b"{}")
        return s.transport(*args)

    s.accept()
    s.worker(transport).run_once()
    assert status(s)["state"] == "failed" and status(s)["error"] == "rate_limited"
    assert not s.sleeps and not writes(s)


@pytest.mark.parametrize("always", [False, True])
def test_401_replaces_token_once_within_existing_budget(stack, always):
    s = stack
    rejected = [0]

    def transport(*args):
        if args[0] == "GET" and (always or rejected[0] == 0):
            rejected[0] += 1
            return s.client.Response(401, {}, b"{}")
        return s.transport(*args)

    s.accept()
    s.worker(transport).run_once()
    assert status(s)["state"] == ("failed" if always else "completed")
    assert rejected[0] == (2 if always else 1)
    assert len([c for c in s.calls if c[0] == "source" and c[2] == "/oauth/token"]) == 2


def test_token_cache_renews_at_safety_margin(stack):
    s = stack
    client = s.worker().client
    client.token("source", 2000)
    s.now[0] += 54
    client.token("source", 2000)
    assert len(s.calls) == 1
    s.now[0] += 1
    client.token("source", 2000)
    client.token("target", 2000)
    assert len(s.calls) == 3
    assert s.calls[1][3]["Authorization"] != s.calls[2][3]["Authorization"]


def test_pending_write_budgets_survive_repeated_process_crashes(stack):
    s = stack

    def crash(*args):
        response = s.transport(*args)
        if args[1].endswith("/v1/contacts"):
            raise SystemExit
        return response

    s.accept()
    for _ in range(s.settings.max_attempts):
        with pytest.raises(SystemExit):
            s.worker(crash).run_once()
    s.worker().run_once()
    assert status(s)["state"] == "uncertain"
    assert status(s)["error"] == "write_attempts_exhausted" and writes(s) == 1


def test_expired_job_after_crash_preserves_uncertainty_and_does_not_send(stack):
    s = stack

    def crash(*args):
        response = s.transport(*args)
        if args[1].endswith("/v1/contacts"):
            raise SystemExit
        return response

    s.accept()
    with pytest.raises(SystemExit):
        s.worker(crash).run_once()
    count = len(s.calls)
    s.now[0] += 121
    s.worker().run_once()
    assert len(s.calls) == count and status(s)["state"] == "uncertain"
    assert status(s)["error"] == "deadline_exhausted"


def test_changed_configuration_cannot_resume_a_running_job(stack):
    s = stack
    s.accept()
    worker = s.worker()
    with sqlite3.connect(s.settings.state_db) as db:
        db.execute("UPDATE jobs SET state='running',config_id=?", (worker.config_id,))
    s.worker(cfg=replace(s.settings, target_client_id="changed")).run_once()
    assert status(s)["error"] == "configuration_changed" and not s.calls


def test_old_intake_schema_is_migrated_without_losing_queued_job(stack, tmp_path):
    s = stack
    cfg = replace(s.settings, state_db=str(tmp_path / "old.sqlite3"))
    with sqlite3.connect(cfg.state_db) as db:
        db.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,group_name TEXT NOT NULL)")
        db.execute("INSERT INTO jobs VALUES('old','demo')")
    s.executor.initialize_store(cfg)
    s.executor.initialize_store(cfg)
    assert s.worker(cfg=cfg).run_once()
    assert s.executor.job_status(cfg, "old")["state"] == "completed"


def test_shared_volume_lock_prevents_competing_execution(stack):
    s = stack
    s.accept()
    lock_path = Path(s.settings.state_db).with_suffix(".executor.lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not s.worker().run_once() and not s.calls
    assert s.worker().run_once()


def test_repeated_cursor_stops_before_rewriting_contacts(stack):
    s = stack

    def transport(*args):
        result = s.transport(*args)
        if args[0] == "GET":
            value = json.loads(result.body)
            value["next_cursor"] = "page-two"
            return s.client.Response(200, {}, json.dumps(value).encode())
        return result

    s.accept()
    s.worker(transport).run_once()
    assert status(s)["error"] == "cursor_repeated"
    assert status(s)["pages"] == 1 and writes(s) == 1


def test_changed_payload_for_same_record_revision_is_rejected(stack):
    s = stack
    s.accept()
    s.worker().run_once()
    s.accept("job-2")

    def transport(*args):
        result = s.transport(*args)
        if args[0] == "GET":
            value = json.loads(result.body)
            value["items"][0]["name"] = "Changed"
            return s.client.Response(200, {}, json.dumps(value).encode())
        return result

    s.worker(transport).run_once()
    assert status(s, "job-2")["error"] == "operation_payload_conflict"
    assert writes(s) == 2


@pytest.mark.parametrize("code", [302, 403, 409, 503])
def test_write_failures_never_advance_page_or_store_upstream_text(stack, code):
    s = stack

    def transport(*args):
        if args[1].endswith("/v1/contacts"):
            return s.client.Response(
                code, {"location": "https://evil.test"}, b'{"secret":"raw customer data"}'
            )
        return s.transport(*args)

    s.accept()
    s.worker(transport).run_once()
    result = status(s)
    assert result["state"] == "uncertain" and result["pages"] == 0
    assert result["error"] in {"api_rejected", "api_attempts_exhausted"}
    assert "raw customer data" not in json.dumps(result) and writes(s) == 0
    assert all("evil.test" not in c[2] for c in s.calls)


def test_http_transport_reads_bounded_body_and_never_follows_redirects():
    import sys
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    sys.path.insert(0, str(RECIPE))
    try:
        client = importlib.import_module("client")
    finally:
        sys.path.pop(0)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.send_response(302 if self.path == "/redirect" else 200)
            self.send_header("Location", "/unexpected")
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        assert client.send("GET", url + "/", {}, None, 2, 100).body == b'{"ok":true}'
        assert client.send("GET", url + "/redirect", {}, None, 2, 100).status == 302
        with pytest.raises(client.SyncError, match="response_too_large"):
            client.send("GET", url + "/", {}, None, 2, 3)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_real_http_mock_stack_completes_sync_with_content_length(stack):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    s = stack
    servers, threads = [], []

    def handler(role):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def request(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                code, value = s.runtime.dispatch(
                    role, s.services[role], self.command, self.path, self.headers, body
                )
                payload = json.dumps(value).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = request
            do_POST = request

        return Handler

    try:
        for role in ("source", "crm"):
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler(role))
            servers.append(server)
            thread = Thread(target=server.serve_forever)
            thread.start()
            threads.append(thread)
        cfg = replace(
            s.settings,
            source_origin=f"http://127.0.0.1:{servers[0].server_port}",
            target_origin=f"http://127.0.0.1:{servers[1].server_port}",
        )
        s.accept()
        s.executor.Executor(cfg).run_once()
        assert status(s)["state"] == "completed" and writes(s) == 2
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join()
