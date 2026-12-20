"""Require a signed trigger to produce a complete durable CSV report."""

import hashlib
import hmac
import json
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main():
    trigger = json.dumps(
        {"job_id": "sample-import", "upload_id": "sample", "mapping_version": "contacts-v1"}
    ).encode()
    signature = hmac.new(b"cookbook-csv-trigger-secret", trigger, hashlib.sha256).hexdigest()
    request = Request(
        "http://hookscope:8000/hooks/generic",
        data=trigger,
        headers={"Content-Type": "application/json", "X-Signature": signature},
        method="POST",
    )
    with urlopen(request, timeout=5) as response:
        assert 200 <= response.status < 300
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            with urlopen("http://localhost:8080/jobs/sample-import", timeout=5) as response:
                report = json.load(response)
            if report["status"] == "completed":
                assert report["counts"]["succeeded"] == report["total"] == 2
                assert all(row["confirmation"] for row in report["rows"])
                print("CSV import completed with two durable contact confirmations")
                return
            assert report["status"] in {"queued", "running"}, report
        except HTTPError as error:
            if error.code != 404:
                raise
        time.sleep(0.2)
    raise AssertionError("CSV import did not complete")


if __name__ == "__main__":
    main()
