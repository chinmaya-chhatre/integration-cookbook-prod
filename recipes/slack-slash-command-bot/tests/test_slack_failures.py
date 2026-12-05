"""Failure scenarios exercise durable commands and bounded callback recovery over HTTP."""

import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from test_slack_happy_paths import command, runtime, send
from test_slack_happy_paths import pipeline as pipeline
from test_slack_happy_paths import services as services

from common import fixtures, signing
from common.mocks.base import MockServer, Reply


def request_status(url, body, headers):
    try:
        with urlopen(Request(url, data=body, headers=headers), timeout=3) as response:
            return response.status, response.read()
    except HTTPError as error:
        with error:
            return error.code, error.read()


def worker(services, job_id):
    return request_status(
        services["worker"] + "/jobs",
        json.dumps({"job_id": job_id}).encode(),
        {"Content-Type": "application/json"},
    )[0]


def job():
    with runtime.connect() as db:
        rows = db.execute("SELECT * FROM jobs").fetchall()
    assert len(rows) == 1
    return dict(rows[0])


class NotificationMock(MockServer):
    def handle(self, method, path, headers, body):
        return Reply(202 if (method, path) == ("POST", "/hooks/generic") else 404)


def test_concurrent_duplicate_commands_and_completed_replays_send_once(pipeline):
    request = command(pipeline, "INC-1042")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: send(pipeline, request), range(4)))
    assert (job()["state"], job()["dispatched"], job()["attempts"]) == ("pending", 0, 0)
    runtime.dispatch_once()
    send(pipeline, request)
    assert worker(pipeline, job()["id"]) == 200
    runtime.dispatch_once()
    assert (job()["state"], job()["dispatched"], job()["attempts"]) == ("completed", 1, 1)
    assert len(pipeline["notifications"]) == len(pipeline["callback"].requests) == 1


@pytest.mark.parametrize("failure", [429, 503, "network"])
def test_outbox_survives_dispatch_failure_and_a_fresh_runtime(services, monkeypatch, failure):
    send(services, command(services, "INC-1042"))
    saved = job()
    with NotificationMock() as target:
        monkeypatch.setenv("HOOKSCOPE_INTERNAL_URL", target.url)
        if failure == "network":

            def offline(*args):
                raise OSError("connection unavailable")

            with monkeypatch.context() as patch:
                patch.setattr(runtime, "post", offline)
                runtime.dispatch_once()
        else:
            target.fail_next(status=failure)
            runtime.dispatch_once()
        assert (job()["state"], job()["dispatched"], job()["attempts"]) == ("pending", 0, 0)

        # Import again with no shared module state, retaining only the SQLite file.
        spec = importlib.util.spec_from_file_location(
            "restarted_slack_worker", Path(__file__).parents[1] / "runtime.py"
        )
        restarted = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(restarted)
        restarted.initialize()
        restarted.dispatch_once()
        assert (job()["id"], job()["dispatched"]) == (saved["id"], 1)
        notification = target.handled()[0]
        assert notification.json() == {"job_id": saved["id"]}
        expected = signing.generic(notification.body, fixtures.SECRETS["generic"])
        assert notification.headers["x-signature"] == expected.all_headers()["X-Signature"]
        assert saved["callback"] not in notification.body.decode()
        assert worker(services, saved["id"]) == 200
    assert (job()["state"], job()["attempts"]) == ("completed", 1)
    assert len(services["callback"].requests) == 1


def test_lost_dispatch_acknowledgement_can_repeat_reference_without_repeating_reply(pipeline, monkeypatch):
    send(pipeline, command(pipeline, "INC-1042"))
    actual_post = runtime.post

    def lose_acknowledgement(url, body, headers):
        status = actual_post(url, body, headers)
        if url == "http://hookscope:8000/hooks/generic":
            raise OSError("acknowledgement lost after acceptance")
        return status

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "post", lose_acknowledgement)
        runtime.dispatch_once()
    assert (job()["state"], job()["dispatched"], job()["attempts"]) == ("completed", 0, 1)
    # A dispatcher can already have read the row when another dispatcher completes it.
    repeated = pipeline["notifications"][0]
    assert (
        actual_post(
            "http://hookscope:8000/hooks/generic",
            repeated,
            signing.generic(repeated, fixtures.SECRETS["generic"]).all_headers(),
        )
        == 202
    )
    assert len(pipeline["notifications"]) == 2
    assert len(pipeline["callback"].requests) == 1
    assert job()["attempts"] == 1


@pytest.mark.parametrize("status", [429, 500])
def test_hookscope_retries_explicit_callback_failure_then_completes(pipeline, status):
    pipeline["callback"].fail_next(status=status)
    send(pipeline, command(pipeline, "INC-1042"))
    runtime.dispatch_once()
    assert (job()["state"], job()["dispatched"], job()["attempts"]) == ("completed", 1, 2)
    assert len(pipeline["callback"].requests) == 2
    assert len(pipeline["callback"].handled()) == 1
    forwards = pipeline["captures"].list_forwards(1)
    assert sorted((f["attempt"], f["status_code"]) for f in forwards) == [(1, 503), (2, 200)]


@pytest.mark.parametrize("status", [403, 410])
def test_permanent_callback_rejection_stays_terminal_on_replay(pipeline, status):
    pipeline["callback"].fail_next(status=status)
    send(pipeline, command(pipeline, "INC-1042"))
    runtime.dispatch_once()
    assert (job()["state"], job()["attempts"]) == ("rejected", 1)
    assert worker(pipeline, job()["id"]) == 200
    assert len(pipeline["callback"].requests) == 1
    assert [f["status_code"] for f in pipeline["captures"].list_forwards(1)] == [200]


def test_callback_retry_budget_stops_further_posts(services):
    services["callback"].fail_next(count=3)
    send(services, command(services, "INC-1042"))
    job_id = job()["id"]
    assert [worker(services, job_id) for _ in range(3)] == [503, 503, 503]
    assert (job()["state"], job()["attempts"]) == ("pending", 3)
    assert worker(services, job_id) == 200
    assert (job()["state"], job()["attempts"]) == ("expired", 3)
    assert len(services["callback"].requests) == 3
    assert services["callback"].handled() == []


def test_expired_callback_is_never_posted_even_on_replay(services):
    send(services, command(services, "INC-1042"))
    with runtime.connect() as db:
        db.execute("UPDATE jobs SET received = ?", (time() - 1741,))
    assert worker(services, job()["id"]) == 200
    assert worker(services, job()["id"]) == 200
    assert (job()["state"], job()["attempts"]) == ("expired", 0)
    assert services["callback"].requests == []


def test_callback_expiring_during_lookup_is_checked_again(services, monkeypatch):
    send(services, command(services, "INC-1042"))
    clock = [time()]

    def expire_during_lookup(_):
        clock[0] += 1741

    monkeypatch.setattr(runtime, "time", SimpleNamespace(time=lambda: clock[0], sleep=expire_during_lookup))
    assert worker(services, job()["id"]) == 200
    assert (job()["state"], job()["attempts"]) == ("expired", 1)
    assert services["callback"].requests == []


def test_ambiguous_callback_outcome_is_not_automatically_replayed(services, monkeypatch):
    send(services, command(services, "INC-1042"))
    actual_post = runtime.post

    def callback_ack_lost(url, body, headers):
        assert actual_post(url, body, headers) == 200
        raise OSError("callback response lost after receiver accepted")

    with monkeypatch.context() as patch:
        patch.setattr(runtime, "post", callback_ack_lost)
        assert worker(services, job()["id"]) == 200
    assert (job()["state"], job()["attempts"]) == ("uncertain", 1)
    runtime.initialize()
    assert worker(services, job()["id"]) == 200
    runtime.dispatch_once()
    assert len(services["callback"].requests) == 1


def test_crash_after_claim_leaves_sending_job_for_review(services):
    send(services, command(services, "INC-1042"))
    with runtime.connect() as db:
        db.execute("UPDATE jobs SET state = 'sending', attempts = 1")
    runtime.initialize()
    assert worker(services, job()["id"]) == 503
    runtime.dispatch_once()
    assert (job()["state"], job()["attempts"]) == ("sending", 1)
    assert services["callback"].requests == []


def test_concurrent_worker_delivery_has_one_callback_claim(services, monkeypatch):
    send(services, command(services, "INC-1042"))
    entered, release = Event(), Event()

    def hold_lookup(_):
        entered.set()
        assert release.wait(timeout=5)

    monkeypatch.setattr(runtime.time, "sleep", hold_lookup)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(worker, services, job()["id"])
        try:
            assert entered.wait(timeout=2)
            assert worker(services, job()["id"]) == 503
            assert (job()["state"], job()["attempts"]) == ("sending", 1)
        finally:
            release.set()
        assert first.result(timeout=3) == 200
    assert (job()["state"], job()["attempts"]) == ("completed", 1)
    assert len(services["callback"].requests) == 1


def test_storage_lock_cannot_acknowledge_an_uncommitted_command(services):
    request = command(services, "INC-1042")
    with runtime.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        assert request_status(
            services["ingress"] + "/slack/commands", request.body, request.all_headers()
        ) == (503, b"")
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    send(services, request)
    assert job()["state"] == "pending"


def test_invalid_signature_cannot_create_work_over_http(services):
    request = command(services, "INC-1042")
    headers = request.all_headers() | {"X-Slack-Signature": "v0=" + "0" * 64}
    assert request_status(services["ingress"] + "/slack/commands", request.body, headers) == (403, b"")
    with runtime.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert services["callback"].requests == []


def test_missing_job_reference_returns_404_without_callback(services):
    assert worker(services, "a" * 64) == 404
    assert services["callback"].requests == []


def test_callback_redirect_is_rejected_without_following_location(services, monkeypatch):
    send(services, command(services, "INC-1042"))

    class RedirectMock(MockServer):
        def handle(self, method, path, headers, body):
            return Reply(302, headers={"Location": services["callback"].url + "/commands/redirected"})

    with RedirectMock() as redirect:
        monkeypatch.setenv("SLACK_DEMO_CALLBACK_ORIGIN", redirect.url)
        with runtime.connect() as db:
            db.execute("UPDATE jobs SET callback = ?", (redirect.url + "/commands/original",))
        assert worker(services, job()["id"]) == 200
        assert len(redirect.requests) == 1
    assert (job()["state"], job()["attempts"]) == ("rejected", 1)
    assert services["callback"].requests == []


def test_callback_policy_is_rechecked_before_sending(services, monkeypatch):
    send(services, command(services, "INC-1042"))
    monkeypatch.delenv("SLACK_DEMO_CALLBACK_ORIGIN")
    assert worker(services, job()["id"]) == 200
    assert (job()["state"], job()["attempts"]) == ("rejected", 1)
    assert services["callback"].requests == []
