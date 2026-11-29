"""Fault injection checks durable effects across retries and process boundaries."""

import importlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
contract = importlib.import_module("queue_recipe.contract")
worker = importlib.import_module("queue_recipe.worker")
Ledger = importlib.import_module("queue_recipe.state").Ledger


def message(event_id="recovery-1", value="original", receipt="receipt-1", count=1):
    raw = json.dumps({"event_id": event_id, "kind": "support.job", "data": {"value": value}}).encode()
    return {
        "Body": contract.envelope(raw, "cookbook"),
        "ReceiptHandle": receipt,
        "Attributes": {"ApproximateReceiveCount": str(count)},
    }


class Queue:
    def __init__(self):
        self.deleted = []
        self.released = []
        self.fail_delete = False

    def delete_message(self, **kwargs):
        if self.fail_delete:
            raise OSError("deletion unavailable")
        self.deleted.append(kwargs["ReceiptHandle"])

    def change_message_visibility(self, **kwargs):
        self.released.append((kwargs["ReceiptHandle"], kwargs["VisibilityTimeout"]))


class Target:
    """A durable idempotent business system with a separate database."""

    def __init__(self, path):
        self.path = str(path)
        self.calls = []

    def __call__(self, key, payload):
        self.calls.append((key, payload))
        with Ledger(self.path).transaction() as conn:
            old = conn.execute("SELECT * FROM outcomes WHERE key = ?", (key,)).fetchone()
            if old and old["digest"] != payload["body_sha256"]:
                return httpx.Response(409)
            if not old:
                Ledger.record(conn, key, payload["body_sha256"], "completed", payload)
        return httpx.Response(200, json={"completed": True, "key": key, "digest": payload["body_sha256"]})


@pytest.mark.parametrize("failure", [429, 500, "timeout", "connection"])
def test_outage_retry_preserves_identity_and_commits_before_delete(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(worker.random, "randrange", lambda _: 0)
    path = str(tmp_path / "worker.db")
    queue = Queue()
    target = Target(tmp_path / "target.db")
    attempts = []

    def unavailable(key, payload):
        attempts.append((key, payload))
        if failure == "timeout":
            raise httpx.ReadTimeout("target deadline")
        if failure == "connection":
            raise httpx.ConnectError("target unavailable")
        return httpx.Response(failure)

    assert worker.handle_message(queue, "queue", message(), "cookbook", Ledger(path), unavailable) == "retry"
    assert queue.deleted == []
    assert queue.released == [("receipt-1", 2)]
    assert Ledger(path).jobs() == []
    assert not (tmp_path / "target.db").exists()
    retry = message(receipt="receipt-2", count=2)
    assert worker.handle_message(queue, "queue", retry, "cookbook", Ledger(path), target) == "completed"
    assert attempts == target.calls
    assert queue.deleted == ["receipt-2"]
    assert Ledger(path).jobs() == Ledger(target.path).jobs() == [target.calls[0][1]]


class ProcessCrash(BaseException):
    """Terminate the processing attempt outside normal recoverable errors."""


@pytest.mark.parametrize(
    "window", ["before-target", "lost-response", "after-target", "ledger-write", "delete"]
)
def test_crash_windows_recover_with_durable_target_deduplication(tmp_path, monkeypatch, window):
    path = str(tmp_path / "worker.db")
    ledger = Ledger(path)
    target = Target(tmp_path / "target.db")
    queue = Queue()

    def send(key, payload):
        if window == "before-target":
            raise ProcessCrash()
        result = target(key, payload)
        if window == "lost-response":
            raise httpx.ReadTimeout("response lost after commit")
        if window == "after-target":
            raise ProcessCrash()
        return result

    record = Ledger.record

    def fail_worker_commit(conn, key, digest, state, payload):
        record(conn, key, digest, state, payload)
        if conn.execute("PRAGMA database_list").fetchone()[2] == path:
            raise ProcessCrash()

    with monkeypatch.context() as patch:
        if window == "ledger-write":
            patch.setattr(Ledger, "record", staticmethod(fail_worker_commit))
        queue.fail_delete = window == "delete"
        if window == "lost-response":
            assert worker.handle_message(queue, "queue", message(), "cookbook", ledger, send) == "retry"
        else:
            error = OSError if window == "delete" else ProcessCrash
            with pytest.raises(error):
                worker.handle_message(queue, "queue", message(), "cookbook", ledger, send)
    assert queue.deleted == []
    assert len(Ledger(path).jobs()) == (1 if window == "delete" else 0)
    if window != "before-target":
        assert len(Ledger(target.path).jobs()) == 1

    # Reopen both databases to model a new process with no in-memory outcomes.
    restarted_target = Target(target.path)
    queue.fail_delete = False
    retry = message(receipt="new-receipt", count=2)
    assert (
        worker.handle_message(queue, "queue", retry, "cookbook", Ledger(path), restarted_target)
        == "completed"
    )
    assert len(restarted_target.calls) == (0 if window == "delete" else 1)
    assert queue.deleted == ["new-receipt"]
    assert len(Ledger(path).jobs()) == len(Ledger(target.path).jobs()) == 1
    assert Ledger(path).jobs() == Ledger(target.path).jobs()


def test_out_of_order_and_duplicate_queue_copies_survive_restart(tmp_path):
    path = str(tmp_path / "worker.db")
    target = Target(tmp_path / "target.db")
    queue = Queue()
    for event_id, receipt in [("job-2", "a"), ("job-1", "b"), ("job-2", "c"), ("job-1", "d")]:
        delivery = message(event_id=event_id, receipt=receipt)
        assert (
            worker.handle_message(queue, "queue", delivery, "cookbook", Ledger(path), target) == "completed"
        )
    assert [key for key, _ in target.calls] == ["cookbook:job-2", "cookbook:job-1"]
    assert queue.deleted == ["a", "b", "c", "d"]
    assert len(Ledger(path).jobs()) == len(Ledger(target.path).jobs()) == 2


def test_concurrent_duplicate_receives_have_one_target_effect(tmp_path):
    path = str(tmp_path / "worker.db")
    Ledger(path)
    target = Target(tmp_path / "target.db")
    barrier = Barrier(2)

    def deliver(receipt):
        queue = Queue()
        barrier.wait(timeout=5)
        outcome = worker.handle_message(
            queue, "queue", message(receipt=receipt), "cookbook", Ledger(path), target
        )
        return outcome, queue.deleted

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(deliver, ["one", "two"]))
    assert results == [("completed", ["one"]), ("completed", ["two"])]
    assert len(target.calls) == len(Ledger(path).jobs()) == len(Ledger(target.path).jobs()) == 1


def test_permanent_failure_and_conflicting_replay_remain_undeleted(tmp_path):
    ledger = Ledger(str(tmp_path / "worker.db"))
    queue = Queue()
    calls = []

    def reject(key, payload):
        calls.append((key, payload))
        return httpx.Response(400)

    for count in range(1, 6):
        assert (
            worker.handle_message(queue, "queue", message(count=count), "cookbook", ledger, reject)
            == "blocked"
        )
    assert len(calls) == 1
    original = ledger.jobs()
    assert (
        worker.handle_message(queue, "queue", message(value="conflict"), "cookbook", ledger, reject)
        == "conflict"
    )
    assert ledger.jobs() == original
    assert queue.deleted == []
    assert len(queue.released) == 6
