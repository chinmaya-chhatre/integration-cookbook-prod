"""Exercise retry, LocalStack redrive and reviewed replay in isolated demo queues."""

import json
import os
import tempfile
import time
import uuid
from pathlib import Path

import httpx
from queue_recipe.contract import envelope, target_job
from queue_recipe.queue import client
from queue_recipe.state import Ledger
from queue_recipe.worker import handle_message


def receive(sqs, url):
    result = sqs.receive_message(
        QueueUrl=url, MaxNumberOfMessages=1, WaitTimeSeconds=1, AttributeNames=["ApproximateReceiveCount"]
    )
    return result.get("Messages", [])


def run(sqs, source, dlq, path):
    event_id = "failure-smoke-" + uuid.uuid4().hex
    raw = json.dumps({"event_id": event_id, "kind": "support.job", "data": {"message": "recover"}}).encode()
    body = envelope(raw, "cookbook")
    expected = target_job(body, "cookbook")
    ledger = Ledger(path)
    attempts = []
    headers = {"Authorization": "Bearer " + os.environ["QUEUE_TARGET_TOKEN"]}
    with httpx.Client(timeout=3, trust_env=False) as http:

        def deliver(key, payload):
            attempts.append((key, payload))
            if len(attempts) <= 2:
                return httpx.Response([429, 500][len(attempts) - 1])
            return http.post(
                "http://target:8080/jobs", json=payload, headers={**headers, "Idempotency-Key": key}
            )

        # Exhaust the receive budget while the target is unavailable.
        sqs.send_message(QueueUrl=source, MessageBody=body)
        deadline = time.monotonic() + 30
        dead = []
        while time.monotonic() < deadline and not dead:
            for message in receive(sqs, source):
                outcome = handle_message(
                    sqs, source, message, "cookbook", ledger, lambda *_: httpx.Response(503)
                )
                assert outcome == "retry"
                # Accelerate visibility only in this isolated test queue.
                sqs.change_message_visibility(
                    QueueUrl=source, ReceiptHandle=message["ReceiptHandle"], VisibilityTimeout=0
                )
            dead = receive(sqs, dlq)
        assert len(dead) == 1, "exhausted work did not reach the LocalStack DLQ"
        assert dead[0]["Body"] == body
        assert ledger.jobs() == []

        # Explicit operator-reviewed replay preserves the body and business key.
        sqs.send_message(QueueUrl=source, MessageBody=dead[0]["Body"])
        sqs.delete_message(QueueUrl=dlq, ReceiptHandle=dead[0]["ReceiptHandle"])
        outcomes = []
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and len(outcomes) < 3:
            for message in receive(sqs, source):
                outcome = handle_message(sqs, source, message, "cookbook", Ledger(path), deliver)
                outcomes.append(outcome)
                if outcome == "retry":
                    sqs.change_message_visibility(
                        QueueUrl=source, ReceiptHandle=message["ReceiptHandle"], VisibilityTimeout=0
                    )
        assert outcomes == ["retry", "retry", "completed"]
        assert attempts == [(expected["external_reference"], expected)] * 3
        assert Ledger(path).jobs() == [expected]

        # A new SQS record after restart must not repeat a completed target call.
        sqs.send_message(QueueUrl=source, MessageBody=body)
        copies = receive(sqs, source)
        assert len(copies) == 1

        def no_send(*_):
            raise AssertionError("completed replay called target")

        assert handle_message(sqs, source, copies[0], "cookbook", Ledger(path), no_send) == "completed"
        response = http.get("http://target:8080/jobs", headers=headers)
        response.raise_for_status()
        assert [
            job for job in response.json() if job["external_reference"] == expected["external_reference"]
        ] == [expected]
        assert receive(sqs, source) == []
        assert receive(sqs, dlq) == []
    print(
        "LocalStack retry exhaustion, DLQ arrival, reviewed replay, "
        "target 429/500 recovery and duplicate deletion passed"
    )


def main():
    sqs = client()
    suffix = uuid.uuid4().hex
    urls = []
    try:
        dlq = sqs.create_queue(QueueName="failure-dlq-" + suffix)["QueueUrl"]
        urls.append(dlq)
        arn = sqs.get_queue_attributes(QueueUrl=dlq, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        source = sqs.create_queue(
            QueueName="failure-source-" + suffix,
            Attributes={"RedrivePolicy": json.dumps({"deadLetterTargetArn": arn, "maxReceiveCount": 3})},
        )["QueueUrl"]
        urls.append(source)
        with tempfile.TemporaryDirectory() as directory:
            run(sqs, source, dlq, str(Path(directory) / "worker.db"))
    finally:
        for url in reversed(urls):
            sqs.delete_queue(QueueUrl=url)


if __name__ == "__main__":
    main()
