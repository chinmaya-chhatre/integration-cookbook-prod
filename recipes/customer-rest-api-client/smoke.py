"""Require a signed trigger to complete a two-page customer sync."""

import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from settings import load_settings


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def request(url, body=None, headers=None):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(Request(url, data=body, headers=headers or {}), timeout=5) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        return error.code, None


def main():
    settings = load_settings()
    job_id = "config-" + uuid.uuid4().hex
    body = json.dumps({"job_id": job_id, "account_group": "demo"}).encode()
    signature = hmac.new(os.environ["HOOKSCOPE_GENERIC_SECRET"].encode(), body, hashlib.sha256).hexdigest()
    code, _ = request("http://hookscope:8000/hooks/generic", body, {"X-Signature": signature})
    assert 200 <= code < 300, code
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        code, status = request("http://worker:8080/jobs/" + job_id)
        if code == 200 and status["state"] == "completed":
            assert status["pages"] == 2 and status["contacts"] == 2 and status["executor_available"]
            break
        if code == 200 and status["state"] in {"failed", "uncertain"}:
            raise AssertionError(status["error"])
        time.sleep(0.2)
    else:
        raise AssertionError("Signed trigger did not complete its sync")

    for origin, client, secret, scope, endpoint in (
        (
            settings.source_origin,
            settings.source_client_id,
            settings.source_client_secret,
            settings.source_scope,
            "/v1/customers?group=demo",
        ),
        (
            settings.target_origin,
            settings.target_client_id,
            settings.target_client_secret,
            settings.target_scope,
            "/v1/contacts",
        ),
    ):
        basic = base64.b64encode(f"{client}:{secret}".encode()).decode()
        code, token = request(
            origin + "/oauth/token",
            urlencode(
                {
                    "grant_type": "client_credentials",
                    "scope": scope,
                }
            ).encode(),
            {"Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded"},
        )
        assert code == 200, code
        headers = {"Authorization": "Bearer " + token["access_token"]}
        if endpoint == "/v1/contacts":
            code, contacts = request(origin + endpoint, headers=headers)
            assert code == 200
            assert {item["id"] for item in contacts["items"]} == {"acct-1", "acct-2"}
        else:
            code, page = request(origin + endpoint, headers=headers)
            assert code == 200 and page["next_cursor"] == "page-two"
            code, page = request(origin + endpoint + "&cursor=page-two", headers=headers)
            assert code == 200 and page["next_cursor"] is None
    print("Sync verified: signed intake completed, two pages and two confirmed contacts")


if __name__ == "__main__":
    main()
