"""Exercise the running local Compose stack with a signed synthetic command."""

import json
import os
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from common import fixtures


def main():
    command = fixtures.slack_slash_command(
        command="/support-status",
        text="INC-1042",
        url="http://callback:9000/commands/demo",
    )
    url = "http://127.0.0.1:8080/slack/commands"

    def send(headers):
        started = time.monotonic()
        request = Request(url, data=command.body, headers=headers)
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, response.read(), time.monotonic() - started
        except HTTPError as error:
            with error:
                return error.code, error.read(), time.monotonic() - started

    bad = {**command.all_headers(), "X-Slack-Signature": "v0=invalid"}
    assert send(bad)[0] == 403
    status, body, elapsed = send(command.all_headers())
    assert (status, body) == (200, b"")
    assert elapsed < 3
    assert send(command.all_headers())[:2] == (200, b"")
    messages = Request(
        "http://callback:9000/messages",
        headers={"Authorization": "Bearer " + os.environ["SLACK_MOCK_TOKEN"]},
    )
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        with urlopen(messages, timeout=2) as response:
            result = json.load(response)
        if result:
            break
        time.sleep(0.2)
    else:
        raise AssertionError("No delayed Slack callback arrived")
    assert result == [{"response_type": "ephemeral", "text": "INC-1042: investigation in progress"}]
    time.sleep(1)
    with urlopen(messages, timeout=2) as response:
        assert json.load(response) == result
    print(
        "Slack stack smoke passed: invalid signature rejected, durable empty acknowledgement "
        "under 3 seconds, duplicate accepted once, delayed ephemeral callback after slow lookup"
    )


if __name__ == "__main__":
    main()
