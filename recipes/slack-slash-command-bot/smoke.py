"""Exercise the running local Compose stack with a signed synthetic command."""

import json
import os
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from common import fixtures


def main():
    incidents = ["INC-1", " INC-1042 ", "INC-123456789012"]
    commands = [
        fixtures.slack_slash_command(
            command="/support-status",
            text=incident,
            url="http://callback:9000/commands/demo",
        )
        for incident in incidents
    ]
    url = "http://127.0.0.1:8080/slack/commands"

    def send(command, headers):
        started = time.monotonic()
        request = Request(url, data=command.body, headers=headers)
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, response.read(), time.monotonic() - started
        except HTTPError as error:
            with error:
                return error.code, error.read(), time.monotonic() - started

    first = commands[0]
    bad = {**first.all_headers(), "X-Slack-Signature": "v0=invalid"}
    assert send(first, bad)[0] == 403
    for command in commands:
        status, body, elapsed = send(command, command.all_headers())
        assert (status, body) == (200, b"")
        assert elapsed < 3
    assert send(first, first.all_headers())[:2] == (200, b"")
    messages = Request(
        "http://callback:9000/messages",
        headers={"Authorization": "Bearer " + os.environ["SLACK_MOCK_TOKEN"]},
    )
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        with urlopen(messages, timeout=2) as response:
            result = json.load(response)
        if len(result) >= len(commands):
            break
        time.sleep(0.2)
    else:
        raise AssertionError("Not all delayed Slack callbacks arrived")
    expected = [
        {"response_type": "ephemeral", "text": f"{incident.strip()}: investigation in progress"}
        for incident in incidents
    ]
    assert sorted(result, key=lambda message: message["text"]) == sorted(
        expected, key=lambda message: message["text"]
    )
    time.sleep(1)
    with urlopen(messages, timeout=2) as response:
        assert json.load(response) == result
    print(
        "Slack stack smoke passed: invalid signature rejected, durable empty acknowledgement "
        "under 3 seconds for three signed fixtures, duplicate accepted once, "
        "three delayed ephemeral callbacks after slow lookups"
    )


if __name__ == "__main__":
    main()
